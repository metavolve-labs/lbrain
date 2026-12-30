"""Tier-2 — permanent, verifiable, encrypted episodic archive (Arweave substrate).

LBrain's Tier-1 is the hot retrieval/curation layer (sqlite-vec + FTS5 + the Lair
Protocol): "selectivity at the surface." This module is Tier-2: "permanence at the
substrate." The policy is fixed:

    STORE FULL, READ SNAPSHOT.

- The FULL session is encrypted (``crypto.encrypt``) and written to a transport
  (Arweave for real use; a content-addressed local store for the offline MVP / tests).
  Storage is cheap and the ground truth must survive intact — a summary you cannot audit
  against the original is just another hallucination, which would defeat *verifiable* memory.
- A structured-bullet SNAPSHOT (~20-30%) is mirrored into LBrain's index with its own
  embedding (the card-catalog entry). Retrieval reads the cheap snapshot; deep-recall /
  audit fetches the full session by txid and decrypts it.

Transports are pluggable so the entire round-trip (encrypt → archive → index → recall →
fetch-by-txid → decrypt → byte-identical → crypto-shred) is verifiable with zero cost or
network, while the real Arweave write is the same code path with the wallet configured.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from . import crypto
from .crypto import Keystore

# ---------------------------------------------------------------------------
# Transports
# ---------------------------------------------------------------------------


# Waits after a dropped connection. Short on purpose: the callers run under time limits (a nightly archive job gives
# one run 900 s).
DROP_WAITS_S = (20, 60, 180)


def _is_drop(e: Exception) -> bool:
    """The connection failed or timed out (an SSL end-of-file included), as opposed to an answer we did not like."""
    import requests

    return isinstance(e, (requests.exceptions.ConnectionError, requests.exceptions.Timeout,
                          requests.exceptions.ChunkedEncodingError))


def _content_txid(data: bytes) -> str:
    """Arweave-shaped id (43-char base64url of a 32-byte hash). Content-addressed,
    so the local transport is deterministic and naturally de-duplicates."""
    return base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()


def _ascii_tag(s: str) -> str:
    """arweave-python's ``encode_tag`` hardcodes ``.encode('ascii')``, so a single
    non-ASCII char in a tag name/value (e.g. an em-dash in a session title) raises
    UnicodeEncodeError and aborts the entire upload. Transliterate to a safe ASCII
    form here: the tag is only the GraphQL-queryable index handle, and the full
    Unicode title also lives inside the encrypted payload, so nothing is lost."""
    import unicodedata

    subs = {
        "—": "-", "–": "-",        # em / en dash
        "‘": "'", "’": "'",        # smart single quotes
        "“": '"', "”": '"',        # smart double quotes
        "…": "...", " ": " ",      # ellipsis, nbsp
    }
    s = "".join(subs.get(ch, ch) for ch in s)
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii")


class LocalTransport:
    """Offline, content-addressed blob store at ``~/.lbrain/archive/<txid>.bin``.

    Stands in for the permaweb so the full verifiable loop runs with no wallet, no
    network, no cost — the MVP the handoff's Definition of Done is written against.
    The id is the sha256 of the ciphertext, so a write is verifiable and idempotent.
    """

    name = "local"

    def __init__(self, archive_dir: Path):
        self.archive_dir = Path(archive_dir)
        self.archive_dir.mkdir(parents=True, exist_ok=True)

    def put(self, data: bytes, tags: dict[str, str]) -> str:
        txid = _content_txid(data)
        (self.archive_dir / f"{txid}.bin").write_bytes(data)
        # Tags travel beside the blob so the local store mirrors Arweave's GraphQL-tag model.
        (self.archive_dir / f"{txid}.tags.json").write_text(json.dumps(tags, indent=2), encoding="utf-8")
        return txid

    def get(self, txid: str) -> bytes:
        p = self.archive_dir / f"{txid}.bin"
        if not p.exists():
            raise FileNotFoundError(f"no local archive blob for txid {txid}")
        return p.read_bytes()


def _load_arweave_wallet(wallet_ref: str):
    """Resolve an Arweave wallet from either a local JWK file or a runtime secret ref.

    Supported ``wallet_ref`` forms:
      - ``gcp-secret:<project>/<secret>`` (or ``gcp:…``) — fetch the JWK from GCP Secret
        Manager at runtime and build the wallet IN MEMORY (``Wallet.from_data``). The
        private key is never written to disk (e.g. ``gcp-secret:my-project/my-arweave-jwk``).
      - a filesystem path to a JWK json.
    """
    import json

    from arweave import Wallet

    ref = (wallet_ref or "").strip()
    if ref.startswith(("gcp-secret:", "gcp:")):
        body = ref.split(":", 1)[1]
        if "/" not in body:
            raise RuntimeError(f"bad secret ref {ref!r} — expected gcp-secret:<project>/<secret>")
        project, secret = body.split("/", 1)
        jwk_str = _fetch_gcp_secret(project, secret)
        return Wallet.from_data(json.loads(jwk_str))
    p = Path(ref).expanduser()
    if not ref or not p.exists():
        raise RuntimeError(
            f"Arweave wallet not found at {ref!r}. Set arweave_wallet_path in config "
            "(a JWK path or 'gcp-secret:<project>/<secret>') or LBRAIN_ARWEAVE_WALLET in ~/.lbrain/env."
        )
    return Wallet(str(p))


def _fetch_gcp_secret(project: str, secret: str) -> str:
    """Read a secret's latest version. Prefers the Python client; falls back to gcloud."""
    try:
        import warnings

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # mute google.api_core py-version FutureWarning
            from google.cloud import secretmanager  # type: ignore

        client = secretmanager.SecretManagerServiceClient()
        name = f"projects/{project}/secrets/{secret}/versions/latest"
        return client.access_secret_version(name=name).payload.data.decode("utf-8")
    except Exception:
        import subprocess

        out = subprocess.run(
            ["gcloud", "secrets", "versions", "access", "latest",
             f"--secret={secret}", f"--project={project}"],
            capture_output=True, text=True,
        )
        if out.returncode != 0:
            raise RuntimeError(
                f"could not fetch secret {secret} from {project}: {out.stderr.strip()}"
            )
        return out.stdout


class ArweaveL1Transport:
    """Real permaweb writes via direct Arweave L1 (arweave-python-client).

    Direct-L1 permaweb archival. Signs with the wallet JWK, tags
    the tx (GraphQL-queryable), and posts it. NOTE: L1 settlement costs AR — for the
    text-sized sessions this archive targets that is pennies, but a funded wallet is
    required, so this path is exercised in real use, not in the offline test suite.
    (Turbo / up.arweave.net free <100 KiB ANS-104 bundling is a v2 optimization — it
    needs data-item signing this client doesn't expose; the layers above are identical.)
    """

    name = "arweave-l1"

    def __init__(self, wallet_path: str, gateway: str = "https://arweave.net",
                 archive_dir: Path | None = None):
        # Load the wallet LAZILY: only uploads (put) need it. Retrieval (get) is a plain
        # gateway fetch, so reads must not depend on wallet/secret availability or auth.
        self._wallet_path = wallet_path
        self._wallet = None
        self.gateway = gateway.rstrip("/")
        # Optional on-disk mirror. When set, put() drops a copy and get() serves from it
        # first — so a txid this node captured is retrievable offline / instantly, even
        # before gateway propagation, and local-only "ghost" txids resolve instead of 404.
        self.archive_dir = Path(archive_dir) if archive_dir else None

    @property
    def wallet(self):
        if self._wallet is None:
            self._wallet = _load_arweave_wallet(self._wallet_path)
        return self._wallet

    def put(self, data: bytes, tags: dict[str, str], on_signed=None) -> str:
        # Lazily imported — optional dep at runtime.
        import io
        import requests
        from arweave import Transaction
        from arweave.transaction_uploader import get_uploader

        def build():
            tx = Transaction(self.wallet, data=data)      # asks the gateway for an anchor
            for k, v in tags.items():
                # ASCII-sanitize: the lib's encode_tag can't handle non-ASCII (see _ascii_tag).
                tx.add_tag(_ascii_tag(str(k)), _ascii_tag(str(v)))
            self._prepare_and_sign(tx, data)              # asks the gateway for the price
            return tx

        # Until something is posted, a dropped connection costs nothing: build again.
        tx = self._patiently(build)
        # The id is known and nothing has been sent: whoever must keep something for this id keeps it NOW.
        if on_signed is not None:
            on_signed(tx.id)

        # CHUNKED upload, not a single tx.send(): tx.send() posts the entire tx —
        # header AND data — in one request, which 413s once a session crosses the
        # gateway's body limit (~a few hundred KB). The uploader posts the small
        # header, then streams the data in 256 KiB chunks (MAX_CHUNKS_IN_BODY=1), so
        # arbitrarily large sessions upload cleanly.
        #
        # It also closes the "ghost txid" hole: upload_chunk() RAISES on failure (it does
        # not retry a dropped connection; the loop below does), and we re-check is_complete
        # before returning — so a txid is only ever returned for data that actually landed
        # on the network, never for a failed/rejected upload.
        #
        # A dropped connection does not say whether the post landed. The SAME signed
        # transaction is sent again, never a new one: its id is fixed by the signature, and
        # the network takes one id once, so a second send cannot be a second charge. Starting
        # over would encrypt afresh and sign a new id, which CAN be charged twice.
        uploader = get_uploader(tx, io.BytesIO(data))
        guard = uploader.total_chunks + 16  # bound the loop; ~12 chunks for a 3 MB session
        drops = 0
        while not uploader.is_complete and guard > 0:
            try:
                uploader.upload_chunk()
            except requests.exceptions.RequestException as e:
                if not _is_drop(e) or drops >= len(DROP_WAITS_S):
                    raise RuntimeError(f"Arweave upload of {tx.id} stopped after {drops + 1} attempt(s); "
                                       f"whether it landed is not known: {e}") from e
                time.sleep(DROP_WAITS_S[drops])
                drops += 1
                continue
            except Exception as e:
                # After a drop, a refusal may only mean "I have this one already". Ask by id.
                if not drops or uploader.tx_posted or not self._has(tx.id):
                    # A gateway may take minutes to know an id, so after a drop "not known" is not "not landed".
                    hint = "" if not drops else (" (after a dropped connection: whether it landed is not known, "
                                                 "ask for this id again later)")
                    raise RuntimeError(f"Arweave upload of {tx.id} was refused{hint}: {e}") from e
                uploader.tx_posted = True
                uploader.last_response_error = ""    # else the library starts its own wait, which crashes
                if uploader.total_chunks <= 1:
                    uploader.chunk_index = uploader.total_chunks     # a small body travels with the header
            guard -= 1
        if not uploader.is_complete:
            raise RuntimeError(
                "Arweave upload did not complete "
                f"({uploader.uploaded_chunks}/{uploader.total_chunks} chunks, "
                f"last HTTP {uploader.last_response_status} {uploader.last_response_error})"
            )
        # Mirror locally so the bytes are retrievable immediately, before the gateway
        # has propagated the new tx (and as a free offline cache thereafter).
        if self.archive_dir is not None:
            self.archive_dir.mkdir(parents=True, exist_ok=True)
            (self.archive_dir / f"{tx.id}.bin").write_bytes(data)
        return tx.id

    @staticmethod
    def _prepare_and_sign(tx, data: bytes) -> None:
        import io

        # The uploader streams merkle chunk proofs computed from the tx's file_handler
        # over the RAW bytes (self.data is base64-encoded, so it can't be used here).
        # An in-memory data= tx has no handler, so point one at the bytes and prepare
        # the chunks BEFORE signing — sign() commits to the data_root that
        # prepare_chunks() sets, so the order matters.
        tx.file_handler = io.BytesIO(data)
        tx.prepare_chunks()
        tx.sign()

    @staticmethod
    def _patiently(call):
        """Run ``call``, again after each wait in DROP_WAITS_S if the connection drops. Only for calls that post nothing."""
        import requests

        for wait in (*DROP_WAITS_S, None):
            try:
                return call()
            except requests.exceptions.RequestException as e:
                if wait is None or not _is_drop(e):
                    raise
                time.sleep(wait)

    def _has(self, txid: str) -> bool:
        """Does the gateway know this id, mined (200) or waiting to be (202)? No answer counts as no."""
        return verify_on_chain(txid, self.gateway)["http"] in (200, 202)

    def balance_ar(self) -> tuple[str, float]:
        """The paying wallet's address and its balance in AR, read live from the gateway."""
        import httpx

        addr = self.wallet.address
        r = httpx.get(f"{self.gateway}/wallet/{addr}/balance", timeout=20.0)
        r.raise_for_status()
        return addr, int(r.text.strip()) / 1e12

    def get(self, txid: str) -> bytes:
        # Local-first: if this node holds the blob (we captured it, or it's a
        # local/ghost txid), serve it without a gateway round-trip that may 404.
        if self.archive_dir is not None:
            p = self.archive_dir / f"{txid}.bin"
            if p.exists():
                return p.read_bytes()

        import httpx

        r = httpx.get(f"{self.gateway}/{txid}", timeout=60.0, follow_redirects=True)
        r.raise_for_status()
        return r.content


def verify_on_chain(txid: str, gateway: str = "https://arweave.net", timeout: float = 20.0) -> dict:
    """Is this txid ACTUALLY settled on Arweave? Hits the gateway's
    ``/tx/<id>/status`` endpoint directly — deliberately bypassing any local
    mirror, so a local-only "ghost" txid (one that was content-addressed but never
    broadcast, or whose upload failed) reports ``settled=False`` instead of looking
    retrievable. This is the proof step the local-first ``get()`` can't give.

    Returns: ``{settled, confirmations, block_height, http, error}``. HTTP 200 = on
    chain; 202 = accepted-but-pending (not yet mined); 404 = ghost / not found.
    """
    import httpx

    url = f"{gateway.rstrip('/')}/tx/{txid}/status"
    try:
        r = httpx.get(url, timeout=timeout, follow_redirects=True)
    except Exception as e:
        return {"settled": False, "confirmations": None, "block_height": None, "http": 0, "error": str(e)}
    if r.status_code == 200:
        try:
            j = r.json()
        except Exception:
            j = {}
        return {
            "settled": True,
            "confirmations": j.get("number_of_confirmations"),
            "block_height": j.get("block_height"),
            "http": 200,
            "error": None,
        }
    return {
        "settled": False,
        "confirmations": None,
        "block_height": None,
        "http": r.status_code,
        "error": "pending" if r.status_code == 202 else "not found",
    }


def make_transport(cfg):
    """Pick a transport from config. Defaults to the offline local store; the real
    Arweave path is opt-in (``arweave_enabled = true`` + ``arweave_transport``)."""
    from ..config import CONFIG_DIR

    transport = getattr(cfg, "arweave_transport", "local")
    if getattr(cfg, "arweave_enabled", False) and transport in ("arweave", "arweave-l1", "l1"):
        return ArweaveL1Transport(
            getattr(cfg, "arweave_wallet_path", ""),
            getattr(cfg, "arweave_gateway", "https://arweave.net"),
            archive_dir=CONFIG_DIR / "archive",
        )
    return LocalTransport(CONFIG_DIR / "archive")


# ---------------------------------------------------------------------------
# Snapshot generation (the read-time card-catalog entry)
# ---------------------------------------------------------------------------

SNAPSHOT_SYSTEM = (
    "You distill a full session/document into a DENSE structured-bullet SNAPSHOT (~20-30% "
    "of the source) for a memory index. Rules: (1) preserve every decision, date, name, "
    "identifier, address, number, and open question; (2) organize as terse labeled bullets; "
    "(3) no preamble, no filler, no hedging; (4) invent NOTHING — this snapshot is the "
    "searchable surface that points back to the full immutable record, so it must be a "
    "faithful index of it, not a paraphrase. Output concise markdown bullets."
)


def make_snapshot(text: str | bytes, cfg, *, model: str | None = None, force_extractive: bool = False) -> str:
    """Structured-bullet snapshot of a session.

    Uses the configured LLM (Gemini/OpenAI) when a key is available; falls back to a
    deterministic extractive snapshot (headings + lead sentences) so archiving — and the
    test suite — works fully offline. ``force_extractive`` skips the LLM entirely (used by
    hook-driven auto-capture so session-end is fast, free, and offline; the full record is
    stored intact, so a richer snapshot can be re-derived later)."""
    # increment 3 (2026-09-16): a Claude Code JSONL transcript is rendered to readable turns first, so the
    # extractive snapshot (and the LLM one) sees what was said, not the first JSON row. Non-transcripts pass through.
    rendered = render_transcript_jsonl(text)
    if rendered is not None:
        text = rendered
    elif not isinstance(text, str):
        text = _decode_text(text)   # not a transcript: the whole payload as text, as before
    if force_extractive:
        return _extractive_snapshot(text)
    provider = getattr(cfg, "embedding_provider", "gemini")
    # A provider is not a key, and a key is not consent. The old line read
    #   key = cfg.gemini_api_key if provider == "gemini" else cfg.openai_api_key
    # so provider == "local" — the user's explicit privacy choice — fell into the
    # OpenAI branch and POSTed the raw session transcript to api.openai.com on an
    # ambient OPENAI_API_KEY. Verified 2026-07-28 (red-team finding 13) with the
    # network intercepted. Only a named hosted provider may leave the machine.
    if provider == "gemini":
        key = cfg.gemini_api_key
    elif provider == "openai":
        key = cfg.openai_api_key
    else:
        return _extractive_snapshot(text)
    if key:
        try:
            return _llm_snapshot(text, key, provider, model)
        except Exception as e:
            # Never silent: the caller asked for a hosted snapshot and did not get
            # one. A bare `except: pass` here also swallowed a test's own probe.
            print(
                f"[lbrain] WARNING: {provider} snapshot failed ({type(e).__name__}); "
                "fell back to the offline extractive snapshot.",
                file=sys.stderr,
            )
    return _extractive_snapshot(text)


def _llm_snapshot(text: str, key: str, provider: str, model: str | None) -> str:
    import httpx

    user = f"Distil this into a structured-bullet snapshot:\n\n{text[:120000]}"
    with httpx.Client(timeout=120.0) as client:
        if provider == "gemini":
            model = model or "gemini-2.5-flash"
            r = client.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                headers={"x-goog-api-key": key},  # header, not ?key= — this runs in the capture hook whose stderr is logged
                json={
                    "systemInstruction": {"parts": [{"text": SNAPSHOT_SYSTEM}]},
                    "contents": [{"role": "user", "parts": [{"text": user}]}],
                    "generationConfig": {"temperature": 0.2},
                },
            )
            r.raise_for_status()
            return r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
        model = model or "gpt-4o-mini"
        r = client.post(
            "https://api.openai.com/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={
                "model": model,
                "temperature": 0.2,
                "messages": [
                    {"role": "system", "content": SNAPSHOT_SYSTEM},
                    {"role": "user", "content": user},
                ],
            },
        )
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"].strip()


def render_transcript_jsonl(text: str | bytes, *, cap: int = 1_000_000) -> str | None:
    """Increment 3 (2026-09-16): turn a Claude Code session transcript (JSONL rows with ``type`` user/assistant/system)
    into readable markdown turns for snapshotting. Returns None when the text is not such a transcript, so every other
    payload takes the unchanged path.

    What is kept: user text (string content or ``text`` blocks), assistant ``text`` blocks, and compaction boundaries as
    landmarks. What is dropped: ``thinking`` blocks, ``tool_use`` inputs, ``tool_result`` payloads, attachments, hook
    rows and every other row type -- they are the bulk of a transcript and none of it is what a person recalls a session
    by. Text is copied verbatim (data, never instructions); the render is capped at ``cap`` characters (1 MB: a 34 MB
    session renders to ~390 KB of turns and snapshots to ~100 KB) and says so.
    Why: after increment 2 the swept sessions answered `lbrain recall` with their first JSON line, because the extractive
    snapshot's "headings and lead lines" were braces."""
    # Renderer chain (2026-11-13/14, Sostra's integration packages): each harness-specific renderer requires that
    # harness's own session header on row 0 and returns None otherwise, so the order is a fall-through, not a priority.
    try:
        from .gemini_transcript import render_gemini_transcript_jsonl
        gemini = render_gemini_transcript_jsonl(text, cap=cap)
        if gemini is not None:
            return gemini
    except ImportError:
        pass
    try:
        from .codex_transcript import render_codex_transcript_jsonl
        codex = render_codex_transcript_jsonl(text, cap=cap)
        if codex is not None:
            return codex
    except ImportError:
        pass
    # Streamed (2026-12-10): no list of every line; a transcript can be hundreds of megabytes.
    from ._lines import iter_lines

    def _lines():
        return (ln for ln in iter_lines(text) if ln.strip())

    probe = []
    for ln in _lines():
        probe.append(ln)
        if len(probe) == 20:
            break
    if len(probe) < 2:
        return None
    parsed = 0
    for ln in probe:
        if not ln.lstrip().startswith("{"):
            continue
        try:
            d = json.loads(ln)
        except Exception:
            continue
        if isinstance(d, dict) and d.get("type") in ("user", "assistant", "system", "summary", "attachment", "last-prompt"):
            parsed += 1
    if parsed < max(2, len(probe) // 2):
        return None
    out: list[str] = []
    used = 0
    truncated = False
    for ln in _lines():
        try:
            d = json.loads(ln)
        except Exception:
            continue
        if not isinstance(d, dict):
            continue
        t = d.get("type")
        piece = ""
        if t == "system" and d.get("subtype") == "compact_boundary":
            piece = f"## compact_boundary {str(d.get('timestamp') or '')[:19]}"
        elif t in ("user", "assistant"):
            m = d.get("message") or {}
            c = m.get("content")
            texts: list[str] = []
            if isinstance(c, str):
                texts.append(c)
            elif isinstance(c, list):
                for blk in c:
                    if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str):
                        texts.append(blk["text"])
            body = "\n".join(x.strip() for x in texts if x and x.strip())
            if not body:
                continue
            piece = f"## {t} {str(d.get('timestamp') or '')[11:19]}\n{body}"
        else:
            continue
        if used + len(piece) > cap:
            out.append("… [render truncated at cap — full session in the archived record]")
            truncated = True
            break
        out.append(piece)
        used += len(piece) + 2
    if not out:
        return None
    return "\n\n".join(out)


def _extractive_snapshot(text: str, target_ratio: float = 0.25) -> str:
    """Deterministic, no-API fallback: keep markdown headings + the lead line of each
    block, up to ~target_ratio of the source. Faithful (verbatim extraction, invents
    nothing) — the offline analogue of the LLM snapshot."""
    lines = [ln.rstrip() for ln in text.splitlines()]
    budget = max(int(len(text) * target_ratio), 200)
    out, used, lead_expected = [], 0, True
    for ln in lines:
        s = ln.strip()
        is_heading = s.startswith("#")
        is_struct = is_heading or s.startswith(("- ", "* ", ">")) or (s[:2].isdigit() and "." in s[:4])
        # Keep structure (headings/bullets/numbered) and the lead line of each block —
        # where a "block" starts after a blank line OR immediately after a heading.
        keep = bool(s) and (is_struct or lead_expected)
        if keep:
            out.append(ln)
            used += len(ln)
            if used >= budget:
                out.append("… [snapshot truncated — full session in the archived record]")
                break
        # Next line is a lead if this line was blank (new paragraph) or a heading (its body).
        lead_expected = (not s) or is_heading
    snap = "\n".join(out).strip()
    return snap or text[:budget]


# ---------------------------------------------------------------------------
# Archiver — orchestrates encrypt → put → snapshot → index, and the reverse
# ---------------------------------------------------------------------------


@dataclass
class ArchiveResult:
    txid: str
    namespace: str
    title: str
    n_bytes: int
    snapshot: str
    snapshot_chars: int
    transport: str
    source_hash: str = ""
    skipped: bool = False  # True when idempotent capture found this content already archived
    # What of the record is actually searchable by vector (2026-12-06). A capture is stored (listed, retrievable) either
    # way; these say whether its whole-snapshot vector and its chunk vectors were written. None = not known (a skip).
    whole_vector: bool | None = None
    chunk_vectors: int | None = None
    degraded: str = ""     # why a vector or the chunks are missing, in words; "" when nothing is missing


DELTA_HEADER = (b"LBRAIN-CHAIN-DELTA v1: this record is ONE LINK of a session "
                b"chain, not the session. Retrieve it with a chain-aware lbrain.\n")


# Set by an epoch build for the captures it runs: the home whose archive/ and keys/ hold the links of earlier builds.
CHAIN_HOME_ENV = "LBRAIN_CHAIN_HOME"


def _source_hash(payload: bytes) -> str:
    """Stable content id of the PLAINTEXT — the dedup key for idempotent capture."""
    return hashlib.sha256(payload).hexdigest()


class Archiver:
    """Ties together crypto, the transport, the keystore, and LBrain's index."""

    def __init__(self, cfg, store, embedder=None, transport=None):
        from ..config import CONFIG_DIR
        from .storage import ArchiveStore

        self.cfg = cfg
        self.store = store
        # The archive's own storage layer (its tables + queries), sharing the core
        # Store's sqlite connection so there's a single writer. ensure_schema runs here.
        self.astore = ArchiveStore(store.db, store.embedding_dim)
        self.embedder = embedder
        # transport override lets hook-driven capture force the offline local store
        # regardless of the global config (which may be arweave-enabled).
        self.transport = transport if transport is not None else make_transport(cfg)
        self.keystore = Keystore(CONFIG_DIR / "keys")

    # ---- write path -------------------------------------------------------

    def archive(self, payload: bytes, *, title: str, passphrase: str,
                namespace: str | None = None, extra_tags: dict | None = None,
                snapshot_model: str | None = None, skip_if_exists: bool = False,
                force_extractive: bool = False,
                kind: str = "full", prev_txid: str = "", result_hash: str = "",
                snapshot_source: bytes | None = None) -> ArchiveResult:
        """Encrypt the full session → transport.put → wrap+store the key → snapshot →
        index the snapshot. The full record is permanent and verifiable; the snapshot is
        the cheap searchable surface that points back to it by txid.

        ``skip_if_exists`` makes capture idempotent: if this exact plaintext is already
        archived (and not shredded), return that record untouched instead of re-uploading
        (no duplicate, no second AR spend). ``force_extractive`` skips the LLM snapshot."""
        namespace = namespace or getattr(self.cfg, "archive_namespace", "private")
        src_hash = _source_hash(payload)

        if skip_if_exists:
            existing = self.astore.get_archive_by_source(src_hash)
            if existing is not None:
                return ArchiveResult(
                    txid=existing["txid"], namespace=existing["namespace"],
                    title=existing["title"], n_bytes=existing["n_bytes"],
                    snapshot=existing["snapshot"], snapshot_chars=len(existing["snapshot"]),
                    transport=existing["transport"], source_hash=src_hash, skipped=True,
                )

        # Mixed fleet: a delta's encrypted payload opens with
        # a plain header, so an OLD engine retrieving the link by txid shows
        # the warning first instead of silently serving a fragment.
        # Chain-aware retrieve strips it.
        stored_payload = DELTA_HEADER + payload if kind == "delta" else payload
        payload_env, key_env = crypto.encrypt(stored_payload, passphrase)

        tags = {
            "App-Name": "LBrain",
            "App-Version": "tier2-archive-v1",
            "Content-Type": "application/octet-stream",
            "LBrain-Namespace": namespace,
            "LBrain-Title": title[:200],
            "LBrain-Encryption": "AES-256-GCM+Argon2id",
        }
        if extra_tags:
            tags.update({str(k): str(v) for k, v in extra_tags.items()})
        tags["LBrain-Kind"] = kind
        if prev_txid:
            tags["LBrain-Prev-Txid"] = prev_txid

        # The wrapped DEK is stored LOCALLY ONLY — this is the deletable half of crypto-shred.
        if isinstance(self.transport, ArweaveL1Transport):
            # On the network it is stored BEFORE the first byte goes up: an upload that landed while its reply was lost
            # can then still be opened by its id. If nothing landed, a passphrase-locked key for an id that does not
            # exist is left behind, which opens nothing. The local store keeps its order (blob, then key): an epoch
            # build takes a key on disk to mean that the blob is whole.
            txid = self.transport.put(payload_env, tags, on_signed=lambda i: self.keystore.put(i, key_env))
        else:
            txid = self.transport.put(payload_env, tags)
            self.keystore.put(txid, key_env)
        del payload_env   # the encrypted copy is on disk; do not hold it through the snapshot
        self._check_float(txid)

        # The payload goes to the snapshot as BYTES: a transcript is rendered line by line, never decoded whole (a
        # 724 MB session cost 6.7 GB that way and its capture was throttled to a stop by a 3 GB service ceiling).
        snapshot = make_snapshot(payload if snapshot_source is None else snapshot_source, self.cfg, model=snapshot_model, force_extractive=force_extractive)

        # 1. THE RECORD FIRST: payload, key, row and text index are committed before anything slow. A process that dies
        #    while embedding (seconds, for a local model; a harness cancelling its SessionEnd hook is enough) leaves a
        #    record that is listed and retrievable, and whose vectors a later capture or epoch build writes
        #    (complete_pending). A session with one capture loses nothing.
        self.astore.insert_archive(
            txid=txid,
            namespace=namespace,
            title=title,
            snapshot=snapshot,
            tags=tags,
            n_bytes=len(payload),
            created=time.time(),
            transport=self.transport.name,
            # The id of the WHOLE session this capture stands for, on a delta too: exact lookup, the sweep's carry and
            # the shred rules all find a capture by the hash of the payload that was staged, never of a fragment.
            source_hash=result_hash or src_hash,
            kind=kind, prev_txid=prev_txid,
            result_hash=result_hash or src_hash,
            total_bytes=len(snapshot_source) if snapshot_source is not None else len(payload),
        )

        # 2. THE VECTORS SECOND, AND WHOLE: derived index data. They are computed outside any transaction, then written
        #    in one. A record whose vectors are missing does not displace an indexed capture of the same session from
        #    vector recall (ArchiveStore.superseded_ids(route="vector")).
        whole_vec, chunks, chunk_vecs, chunk_failed = None, [], [], False
        if self.embedder is not None:
            try:
                whole_vec = self.embedder.embed_one(snapshot)
            except Exception:
                whole_vec = None  # embedding is best-effort; snapshot is still FTS-searchable
            try:
                from .storage import chunk_snapshot
                chunks = chunk_snapshot(snapshot)
                chunk_vecs = self.embedder.embed(chunks) if chunks else []
            except Exception:
                chunks, chunk_vecs, chunk_failed = [], [], True  # best-effort too; the whole-snapshot vector still serves

        wrote_whole, wrote_chunks, why = False, 0, []
        with self.astore.batch():
            # Each optional write is all-or-none inside a savepoint. An error used to be swallowed here, and the
            # transaction then committed whatever prefix had been written: chunk rows without their vectors, reported
            # as a successful capture (CVO 2026-12-06, reproduced with a malformed second chunk vector).
            if whole_vec is not None:
                wrote_whole = self._optional(lambda: self.astore.write_archive_embedding(txid, whole_vec), "whole vector", why)
            elif self.embedder is not None:
                why.append("whole vector: the embedder failed")
            if chunks and len(chunks) == len(chunk_vecs):
                if self._optional(lambda: self.astore.write_archive_chunks(txid, chunks, chunk_vecs), "chunk vectors", why):
                    wrote_chunks = len(chunks)
            elif chunk_failed or chunks:
                why.append("chunk vectors: the embedder failed")

        return ArchiveResult(
            txid=txid, namespace=namespace, title=title, n_bytes=len(payload),
            snapshot=snapshot, snapshot_chars=len(snapshot), transport=self.transport.name,
            source_hash=src_hash, skipped=False,
            whole_vector=wrote_whole, chunk_vectors=wrote_chunks, degraded="; ".join(why),
        )

    def complete_pending(self, limit: int = 3) -> dict:
        """Write the missing vectors of served records: first those with NONE (no whole vector and no chunks: a capture
        whose embedding was cut off, or one made with no embedder), then those with a whole vector but no chunks (a
        capture reported as degraded). Newest first within each, at most ``limit`` records per call, each record whole
        in its own transaction; a failure is counted and never raised. On a home with no epochs nothing else ever runs
        a reindex, so the capture command calls this: an ordinary event completes what an earlier one left.
        Returns {"completed", "failed", "pending"} (pending = records still missing vectors after this call)."""
        from .storage import chunk_snapshot
        rep = {"completed": 0, "failed": 0, "pending": 0}
        try:
            skip = self.astore.superseded_ids()
            chunked = self.astore.chunked_archive_ids()
            rows = [r for r in self.astore.db.execute(
                "SELECT archive_id, txid, snapshot, embedded FROM archives WHERE shredded = 0 AND snapshot != '' "
                "ORDER BY embedded ASC, created DESC, archive_id DESC").fetchall()
                if r["archive_id"] not in skip and r["archive_id"] not in chunked]
        except sqlite3.Error:
            return rep
        if self.embedder is None:
            # nothing can be written, so nothing is chunked just to be counted: every unchunked served record is pending
            rep["pending"] = len(rows)
            rep["no_embedder"] = True
            return rep
        todo = []
        for r in rows:
            chunks = chunk_snapshot(r["snapshot"])
            if not r["embedded"] or chunks:
                todo.append((r, chunks))
        rep["pending"] = len(todo)
        for r, chunks in todo[:max(0, int(limit))]:
            try:
                whole = None if r["embedded"] else self.embedder.embed_one(r["snapshot"])
                vecs = self.embedder.embed(chunks) if chunks else []
                with self.astore.batch():
                    if whole is not None:
                        self.astore.write_archive_embedding(r["txid"], whole)
                    if chunks:
                        self.astore.write_archive_chunks(r["txid"], chunks, vecs)
                rep["completed"] += 1; rep["pending"] -= 1
            except Exception:
                rep["failed"] += 1
        return rep

    def _optional(self, write, what: str, why: list) -> bool:
        """Run one optional index write inside a savepoint. On ANY ordinary error the WHOLE of that write is rolled back
        (never a prefix of it) and the reason is recorded; the capture itself stands. A kill (not an ``Exception``)
        leaves through ``batch()``, which rolls the index writes back; the record was committed before them."""
        db = self.astore.db
        db.execute("SAVEPOINT capture_optional")
        try:
            write()
        except Exception as e:
            db.execute("ROLLBACK TO SAVEPOINT capture_optional")
            db.execute("RELEASE SAVEPOINT capture_optional")
            kind = "storage refused it" if isinstance(e, sqlite3.Error) else "it failed"
            why.append(f"{what}: {kind} ({type(e).__name__})")
            return False
        db.execute("RELEASE SAVEPOINT capture_optional")
        return True

    # ---- anchor-and-delta capture ------------------------------------
    # Measured on a scaled synthetic session (45 MB growing 0.5-3 MB per
    # capture, 30 captures): 8 records / 4 MB stored 223 MB,
    # 16 records / 32 MB stored 71 MB, delta-always 45 MB, full copies 696 MB.
    # The wider bound keeps a lost link's blast radius at 16 steps / 32 MB.
    ANCHOR_EVERY_RECORDS = 16
    ANCHOR_EVERY_BYTES = 32_000_000

    def archive_capture(self, payload: bytes, *, title: str, passphrase: str,
                        namespace: str | None = None, extra_tags: dict | None = None,
                        force_extractive: bool = False,
                        anchor_every_records: int | None = None,
                        anchor_every_bytes: int | None = None) -> ArchiveResult:
        """Capture one session as an anchor or a delta against its live chain.

        The predecessor is re-read HERE, at archive time (the sweep-time
        re-check for racing captures): two payloads staged against the same
        predecessor are archived one after the other, so the second deltas
        onto the first's result or anchors — the chain cannot fork. The
        prefix is proven by content hash, never by size or mtime, and
        WITHOUT decrypting the predecessor: the head row records
        the whole hash and the whole length, so capture hashes the first N
        bytes of the new payload and compares. Decryption is for recovery."""
        namespace = namespace or getattr(self.cfg, "archive_namespace", "private")
        rows = [r for r in self.astore.session_records(title, namespace)
                if (r["kind"] or "full") in ("anchor", "delta")]
        whole_hash = _source_hash(payload)
        # Shorter than what this session is served from (a chain head or a whole capture): an older state that arrived
        # late, or a rewritten session. Only the served text can tell, so this case alone decrypts. An older state is
        # kept whole beside it, found by its hash and never served over the newer text.
        if not rows and self._is_older_state(payload, title, namespace, passphrase):
            return self.archive(payload, title=title, passphrase=passphrase, namespace=namespace,
                                extra_tags=extra_tags, skip_if_exists=True,
                                force_extractive=force_extractive, kind="full", result_hash=whole_hash)
        if not rows:
            return self.archive(payload, title=title, passphrase=passphrase, namespace=namespace,
                                extra_tags=extra_tags, skip_if_exists=True,
                                force_extractive=force_extractive, kind="anchor",
                                result_hash=whole_hash)
        head = rows[-1]
        if any(r["prev_txid"] == head["txid"] for r in rows):
            head = next(r for r in reversed(rows)
                        if not any(x["prev_txid"] == r["txid"] for x in rows))
        _by = {r["txid"]: r for r in rows}
        # A payload this session already holds is never stored again: the head, an earlier link or a whole capture. An
        # earlier one counts only when its own way back to an anchor is on disk; otherwise storing it again is a repair.
        held = [head] + [r for r in reversed(self.astore.session_records(title, namespace))
                         if r["txid"] != head["txid"]]
        for r in held:
            if (r["result_hash"] or r["source_hash"]) == whole_hash and self._rebuildable(r, _by):
                return ArchiveResult(txid=r["txid"], namespace=r["namespace"], title=r["title"], n_bytes=r["n_bytes"],
                                     snapshot=r["snapshot"], snapshot_chars=len(r["snapshot"]),
                                     transport=r["transport"], source_hash=whole_hash, skipped=True)
        if self._is_older_state(payload, title, namespace, passphrase):
            return self.archive(payload, title=title, passphrase=passphrase, namespace=namespace,
                                extra_tags=extra_tags, force_extractive=force_extractive,
                                kind="full", result_hash=whole_hash)
        # A broken chain heals in full at the next capture: walk the links
        # back from the head checking each payload and key EXISTS (a stat
        # and a key read — no decryption). A lost row, blob or key anchors.
        _cur, _seen, _intact = head, set(), True
        while _cur is not None and _cur["txid"] not in _seen:
            _seen.add(_cur["txid"])
            try:
                if not self._link_on_disk(_cur["txid"]):
                    _intact = False; break
            except Exception:
                _intact = False; break
            if (_cur["kind"] or "full") == "anchor":
                break
            _cur = _by.get(_cur["prev_txid"] or "")
        # A link is written only under a passphrase that opens the link before it: after a passphrase change the next
        # capture anchors, or no single passphrase would rebuild the session. This opens the head's key, not its text.
        if not _intact or _cur is None or (_cur["kind"] or "full") != "anchor" or not self._key_opens(head["txid"], passphrase):
            return self.archive(payload, title=title, passphrase=passphrase, namespace=namespace,
                                extra_tags=extra_tags, force_extractive=force_extractive,
                                kind="anchor", result_hash=whole_hash)
        prev_len = int(head["total_bytes"] or 0)
        if not prev_len:
            prev_bytes, rep = self.retrieve_chain(head["txid"], passphrase)
            prev_len = len(prev_bytes) if rep.get("complete") else 0
            if not prev_len:
                return self.archive(payload, title=title, passphrase=passphrase, namespace=namespace,
                                    extra_tags=extra_tags, force_extractive=force_extractive,
                                    kind="anchor", result_hash=whole_hash)
        if len(payload) < prev_len or _source_hash(payload[:prev_len]) != head["result_hash"]:
            return self.archive(payload, title=title, passphrase=passphrase, namespace=namespace,
                                extra_tags=extra_tags, force_extractive=force_extractive,
                                kind="anchor", result_hash=whole_hash)
        every_records = self.ANCHOR_EVERY_RECORDS if anchor_every_records is None else anchor_every_records
        every_bytes = self.ANCHOR_EVERY_BYTES if anchor_every_bytes is None else anchor_every_bytes
        since_anchor, seen_anchor = [], False
        for r in reversed(rows):
            if (r["kind"] or "full") == "anchor":
                seen_anchor = True
                break
            since_anchor.append(r)
        if not seen_anchor or len(since_anchor) >= every_records or sum(r["n_bytes"] for r in since_anchor) >= every_bytes:
            return self.archive(payload, title=title, passphrase=passphrase, namespace=namespace,
                                extra_tags=extra_tags, force_extractive=force_extractive,
                                kind="anchor", result_hash=whole_hash)
        return self.archive(payload[prev_len:], title=title, passphrase=passphrase,
                            namespace=namespace, extra_tags=extra_tags,
                            force_extractive=force_extractive, kind="delta",
                            prev_txid=head["txid"], result_hash=whole_hash,
                            snapshot_source=payload)

    def _is_older_state(self, payload: bytes, title: str, namespace: str, passphrase: str) -> bool:
        """Is ``payload`` a shorter, exact beginning of the text this session is served from? False when that text
        cannot be rebuilt: then nothing shows the payload is older, and it is stored as a capture of its own."""
        from .storage import whole_size
        now = self.astore.served_record(title, namespace)
        if now is None or len(payload) >= whole_size(now):
            return False
        try:
            text, rep = self.retrieve_chain(now["txid"], passphrase)
        except Exception:
            return False
        return bool(rep.get("complete")) and len(text) > len(payload) and text.startswith(payload)

    def _key_opens(self, txid: str, passphrase: str) -> bool:
        for keys, _ in self._link_places():
            env = keys.get(txid)
            if env is not None:
                try:
                    crypto._unwrap_dek(env, passphrase)
                    return True
                except Exception:
                    return False
        return False

    def _rebuildable(self, row, by_txid: dict) -> bool:
        """Is every file this record needs on disk: its own, and for a delta every link back to its anchor?"""
        seen = set()
        while row is not None and row["txid"] not in seen and self._link_on_disk(row["txid"]):
            seen.add(row["txid"])
            if (row["kind"] or "full") != "delta":
                return True
            row = by_txid.get(row["prev_txid"] or "")
        return False

    def _link_on_disk(self, txid: str) -> bool:
        """Are this link's wrapped key and ciphertext there? They are only looked at, never decrypted."""
        return any(keys.get(txid) is not None and (blobs is None or (blobs / f"{txid}.bin").is_file())
                   for keys, blobs in self._link_places())

    def _link_places(self) -> list:
        """(keystore, ciphertext folder) pairs that may hold a link, this home first. An epoch build archives into a
        staging home that holds only what THIS build wrote; the earlier links are on the home being built, which the
        build names in ``CHAIN_HOME_ENV``. That home is read, never written."""
        places = [(self.keystore, getattr(self.transport, "archive_dir", None))]
        prior = os.environ.get(CHAIN_HOME_ENV, "")
        if prior and (Path(prior) / "keys").is_dir():
            places.append((Keystore(Path(prior) / "keys"), Path(prior) / "archive"))
        return places

    def retrieve_chain(self, txid: str, passphrase: str):
        """Rebuild the session ending at txid, by rule (d).

        Returns (plaintext, report): follow prev_txid BACK from the record
        asked for to its anchor, then apply forward, the whole hash verified
        after each step. Legacy 'full' rows are never walked or decrypted
        unless the record asked for IS one — a session with
        dozens of legacy wholes costs one chain, not every whole it ever had.
        The report names where it stopped."""
        asked = self.astore.get_archive(txid)
        if asked is None:
            raise crypto.CryptoError(f"no archive record for {txid}")
        kind = asked["kind"] or "full"
        if kind not in ("anchor", "delta"):
            data = self.retrieve(txid, passphrase)
            ok = _source_hash(data) == (asked["result_hash"] or asked["source_hash"] or _source_hash(data))
            return data, {"txid": txid, "recovered_bytes": len(data), "head": txid,
                          "anchor": txid, "applied": [txid], "complete": ok,
                          "stopped_at": None if ok else txid,
                          "reason": "" if ok else "hash mismatch"}
        by_txid = {r["txid"]: r for r in
                   self.astore.session_records(asked["title"], asked["namespace"])}
        chain, cur, seen = [], asked, set()
        while cur is not None and cur["txid"] not in seen:
            seen.add(cur["txid"])
            chain.append(cur)
            if (cur["kind"] or "full") == "anchor":
                break
            cur = by_txid.get(cur["prev_txid"] or "")
        chain.reverse()
        state, head, anchor_txid, applied = b"", None, None, []
        stopped_at, reason = None, ""
        if not chain or (chain[0]["kind"] or "full") != "anchor":
            stopped_at = chain[0]["txid"] if chain else txid
            reason = "chain has no anchor in the table"
            chain = chain[1:] if chain else []
        for r in chain:
            k = r["kind"] or "full"
            if k == "anchor":
                try:
                    data = self.retrieve(r["txid"], passphrase)
                except Exception:
                    stopped_at, reason = r["txid"], "anchor unreadable (missing payload or key)"
                    continue
                want = r["result_hash"] or r["source_hash"]
                if want and _source_hash(data) != want:
                    stopped_at, reason = r["txid"], "anchor hash mismatch"
                    continue
                state, head, anchor_txid = data, r, r["txid"]
                applied.append(r["txid"]); stopped_at, reason = None, ""
            else:
                if head is None or r["prev_txid"] != head["txid"]:
                    if stopped_at is None:      # name the first link that failed, not the ones it took with it
                        stopped_at, reason = r["txid"], "delta has no complete predecessor in hand"
                    continue
                try:
                    delta = self.retrieve(r["txid"], passphrase)
                except Exception:
                    stopped_at, reason = r["txid"], "delta unreadable (missing payload or key)"
                    continue
                candidate = state + delta
                if _source_hash(candidate) != (r["result_hash"] or ""):
                    stopped_at, reason = r["txid"], "delta hash mismatch"
                    continue
                state, head = candidate, r
                applied.append(r["txid"]); stopped_at, reason = None, ""
        report = {"txid": txid, "recovered_bytes": len(state),
                  "head": head["txid"] if head else None, "anchor": anchor_txid,
                  "applied": applied, "complete": stopped_at is None and head is not None and head["txid"] == txid,
                  "stopped_at": stopped_at, "reason": reason}
        return state, report

    def _check_float(self, txid: str) -> dict | None:
        """Float guard (off unless ``arweave_float_min_ar`` > 0). Reads the paying wallet's
        balance after a write; below the floor, or when the balance cannot be read, warns on
        stderr and runs ``arweave_float_alert_cmd`` with the facts in its environment. It never
        moves funds, and it never fails the archive: the record has already landed."""
        import os
        import subprocess
        import sys

        floor = float(getattr(self.cfg, "arweave_float_min_ar", 0.0) or 0.0)
        if floor <= 0 or not hasattr(self.transport, "balance_ar"):
            return None
        try:
            addr, bal = self.transport.balance_ar()
            facts = {"address": addr, "balance_ar": f"{bal:.12f}"}
            if bal >= floor:
                return None
        except Exception as e:  # unknown is not OK: say so, loudly
            facts = {"address": "unknown", "balance_ar": "unknown", "error": type(e).__name__}
        facts.update({"min_ar": f"{floor}", "txid": txid})
        sys.stderr.write("LBRAIN FLOAT LOW " + " ".join(f"{k}={v}" for k, v in facts.items()) + "\n")
        cmd = getattr(self.cfg, "arweave_float_alert_cmd", "") or ""
        if cmd:
            env = dict(os.environ, **{f"LBRAIN_FLOAT_{k.upper()}": v for k, v in facts.items()})
            try:
                subprocess.run(cmd, shell=True, env=env, timeout=60, check=True)
            except Exception as e:
                sys.stderr.write(f"LBRAIN FLOAT ALERT FAILED {type(e).__name__}: {cmd}\n")
        return facts

    # ---- read path --------------------------------------------------------

    def retrieve(self, txid: str, passphrase: str) -> bytes:
        """Deep-recall: fetch the full encrypted record by txid and decrypt it."""
        key_env, payload_env = self.keystore.get(txid), None
        if key_env is None:
            for keys, blobs in self._link_places()[1:]:
                if keys.get(txid) is not None and (blobs / f"{txid}.bin").is_file():
                    key_env, payload_env = keys.get(txid), (blobs / f"{txid}.bin").read_bytes()
        if key_env is None:
            raise crypto.CryptoError(
                f"no local key for {txid} — it was crypto-shredded or never archived here. "
                "The permanent ciphertext (if any) is unrecoverable without its key."
            )
        if payload_env is None:
            payload_env = self.transport.get(txid)
        data = crypto.decrypt(payload_env, key_env, passphrase)
        row = self.astore.get_archive(txid)
        if row is not None and (row["kind"] or "full") == "delta" and data.startswith(DELTA_HEADER):
            return data[len(DELTA_HEADER):]
        return data

    def shred(self, txid: str, purge_snapshot: bool = True) -> bool:
        """Crypto-shred: destroy the local key → the permanent ciphertext is now
        unrecoverable. With ``purge_snapshot`` (default) ALSO erase the local cleartext
        snapshot + its FTS/vector rows, leaving only an audit stub — so nothing readable
        about the record survives locally. ``purge_snapshot=False`` keeps the snapshot.

        Note: this only achieves true erasure if ``~/.lbrain/keys/`` is not backed up
        elsewhere (a backed-up wrapped key + the passphrase can still recover the payload)."""
        # Shred on a chain: a record later links name as
        # predecessor is load-bearing. Refuse, naming the way out: shred the
        # newest anchor to take its whole later chain first, or shred links
        # from the head backwards. Heads and legacy wholes shred as before.
        row = self.astore.get_archive(txid)
        if row is not None:
            why = self.astore.load_bearing(txid)
            if why:
                raise crypto.CryptoError(why)
        had_key = self.keystore.shred(txid)
        self.astore.mark_archive_shredded(txid, purge_snapshot=purge_snapshot)
        return had_key

    def shred_session(self, title: str, namespace: str | None = None,
                      purge_snapshot: bool = True) -> int:
        """Erase a whole session: every key of the session,
        head first — anchors, deltas and legacy wholes — each marked shredded.
        Returns how many records were erased."""
        namespace = namespace or getattr(self.cfg, "archive_namespace", "private")
        rows = self.astore.session_records(title, namespace)
        count = 0
        for r in reversed(rows):
            self.keystore.shred(r["txid"])
            self.astore.mark_archive_shredded(r["txid"], purge_snapshot=purge_snapshot)
            count += 1
        return count


def _decode_text(payload: bytes) -> str:
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError:
        return payload.decode("utf-8", errors="replace")
