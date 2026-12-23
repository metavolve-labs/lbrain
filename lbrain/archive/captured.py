"""Captured sessions, reachable through ordinary recall (2026-11-19).

Two readers of the same facts -- the spool sidecars (``capture-staging/*.meta.json`` + ``*.swept.json``) and the
archive tables of an epoch database:

- ``write_captured_docs`` (run by ``lbrain epoch build`` when ``index_captured_snapshots`` is on) turns every SERVED
  captured session (archived, not shredded, not superseded by a newer capture of the same session) into one markdown
  document under the reserved captures root, so ``lbrain query`` / ``lbrain search`` / ``lair_query`` / ``lair_search``
  return its chunks like any other source. The document holds the FULL rendered text of the session's turns (CSO
  2026-11-19 03:04Z: not the extractive snapshot, which is about a quarter of the text and missed the deciding line
  in 27 of 36 measured blocks), passed through the engine's secret screen, with frontmatter that says what it is
  (``type: captured-session``, the capture date, txid, session id, transcript path). The snapshot stays the
  archive's own artefact; ``lbrain recall`` is unchanged.
- ``pointer_lines`` (``lbrain capture-pointer``, for a SessionStart hook) prints one line per session captured in the
  last N hours: what was captured, whether it is searchable yet, and five terms to ask about.

Plaintext source: the staged spool payload (verified by sha256) while it is still there; for a capture whose payload
was already drained, the home's own archived record decrypted with the home's key and the build's passphrase (the
round trip the sweep's reclaim already performs). Nothing here writes outside the captures root.
"""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

DOC_PREFIX = "captured-session-"
DOC_TYPE = "captured-session"
_SAFE = re.compile(r"[^A-Za-z0-9._-]")


def captures_root_for(home: Path, cfg) -> Path:
    """The captures root for a NAMED home (the build's home, never the caller's CONFIG_DIR). One reading for every
    caller: ``config.resolve_captures_root`` (a relative value is joined to the home; K-0916)."""
    from ..config import resolve_captures_root
    return resolve_captures_root(Path(home), getattr(cfg, "captured_snapshots_root", "") or "")


# ---------------------------------------------------------------------------- spool facts

def _read_json(p: Path) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def spool_facts(home: Path, plan: list[dict] | None = None) -> dict[str, dict]:
    """txid -> spool meta (session_id, captured_at, source_path, ...) for every receipted entry, plus this build's plan
    (swept in the candidate, receipt not yet written)."""
    from ..spool import receipted_items, sweep_receipt_path

    out: dict[str, dict] = {}
    for meta in receipted_items(Path(home)):
        txid = str(_read_json(sweep_receipt_path(meta)).get("txid") or "")
        if txid:
            out[txid] = {**_read_json(meta), "_meta_path": str(meta)}
    for e in plan or ():
        if e.get("txid"):
            out[str(e["txid"])] = {**_read_json(Path(e["meta"])), "_meta_path": str(e["meta"])}
    return out


def full_text(home: Path, txid: str, meta: dict | None) -> str | None:
    """The FULL captured transcript as readable text (CSO 2026-11-19 03:04Z: index the whole conversation, not the
    extractive snapshot, which kept the deciding line in 9 of 36 measured blocks). Source, in order:
      1. the staged plaintext payload in the spool, verified against the meta's sha256 (the sweep's own moment: the
         payload is drained only after publish, and only after the archived record round-trips);
      2. else the home's archived record, decrypted with the home's own key and the build's passphrase (the same
         round trip the sweep's reclaim performs), verified against the meta's sha256 when there is one.
    A Claude Code / Codex / Gemini JSONL transcript is rendered to its user and assistant turns by the archiver's own
    renderer (thinking blocks, tool inputs, tool results and attachments are dropped there; capped at 1 MB of turns);
    any other payload is its decoded text. None when no plaintext is reachable."""
    import hashlib

    from ..spool import META_SUFFIX, PAYLOAD_SUFFIX
    from .archiver import _decode_text, render_transcript_jsonl

    data = None
    want = str((meta or {}).get("sha256") or "")
    mp = (meta or {}).get("_meta_path")
    if mp:
        payload = Path(mp).with_name(Path(mp).name[: -len(META_SUFFIX)] + PAYLOAD_SUFFIX)
        try:
            b = payload.read_bytes()
            if not want or hashlib.sha256(b).hexdigest() == want:
                data = b
        except OSError:
            data = None
    if data is None:
        data = _chain_bytes_from_home(Path(home), txid, want)
    if data is None:
        try:
            from . import crypto
            from .archiver import Keystore, LocalTransport
            from .config import archive_passphrase
            pw = archive_passphrase()
            key = Keystore(Path(home) / "keys").get(txid) if pw else None
            if key is not None:
                _kind = ""
                try:
                    _kind = json.loads((Path(home) / "archive" / f"{txid}.tags.json").read_text(encoding="utf-8")).get("LBrain-Kind", "")
                except Exception:
                    _kind = ""
                if _kind == "delta":
                    key = None   # a delta alone is a fragment
            if key is not None:
                b = crypto.decrypt(LocalTransport(Path(home) / "archive").get(txid), key, pw)
                if not want or hashlib.sha256(b).hexdigest() == want:
                    data = b
        except Exception:
            data = None
    if data is None:
        return None
    # Render UNCAPPED, then keep the NEWEST end (CSO condition 5): the renderer's own cap keeps the oldest turns,
    # which is right for a snapshot of how a session began and wrong for "what was decided before the boundary".
    rendered = render_transcript_jsonl(data, cap=10 ** 12)   # bytes in: rendered line by line, never decoded whole
    return keep_newest(rendered if rendered is not None else _decode_text(data))


def _chain_bytes_from_home(home: Path, txid: str, want: str = "", passphrase: str | None = None) -> bytes | None:
    """Rebuild a chain capture from the home's own blobs and keys: walk LBrain-Prev-Txid links in the <txid>.tags.json sidecars
    from the newest anchor forward, verifying the recorded whole hash where
    a spool meta still names it. None when this txid is not a readable chain."""
    import hashlib as _hl
    try:
        from . import crypto
        from .archiver import Keystore, LocalTransport
        from .config import archive_passphrase
        pw = passphrase or archive_passphrase()
        if not pw:
            return None
        ks, tr = Keystore(home / "keys"), LocalTransport(home / "archive")
        def tags_of(t):
            try:
                return json.loads((home / "archive" / f"{t}.tags.json").read_text(encoding="utf-8"))
            except Exception:
                return {}
        def plain_of(t):
            key = ks.get(t)
            return crypto.decrypt(tr.get(t), key, pw) if key is not None else None
        tags = tags_of(txid)
        if tags.get("LBrain-Kind") not in ("anchor", "delta"):
            return None
        chain, seen = [txid], {txid}
        while tags.get("LBrain-Prev-Txid"):
            prev = tags["LBrain-Prev-Txid"]
            if prev in seen or len(chain) > 10000:
                return None   # a link cycle or an absurd chain
            seen.add(prev)
            chain.append(prev)
            tags = tags_of(prev)
        chain.reverse()
        if tags_of(chain[0]).get("LBrain-Kind") != "anchor":
            return None   # never start the state from a delta tail
        state = b""
        for i, t in enumerate(chain):
            b = plain_of(t)
            if b is None:
                return None   # never a prefix as the session
            kind = tags_of(t).get("LBrain-Kind")
            if kind == "delta":
                from .archiver import DELTA_HEADER
                if b.startswith(DELTA_HEADER):
                    b = b[len(DELTA_HEADER):]
            state = b if kind == "anchor" or i == 0 else state + b
        if want and _hl.sha256(state).hexdigest() != want:
            return None
        return state
    except Exception:
        return None


FULL_TEXT_CAP = 1_000_000
OMITTED_MARK = "… [older turns omitted: the index keeps the NEWEST {cap} characters; full session in the archived record]"


def keep_newest(text: str, cap: int | None = None) -> str:
    """The last ``cap`` characters of ``text`` (default ``FULL_TEXT_CAP``), cut forward to the next turn heading
    (``\\n\\n## ``) when one lies in the first quarter of the kept window, else to the next line, so the kept text
    starts on a boundary and stays within the cap. The OLDEST turns are the ones dropped."""
    cap = cap or FULL_TEXT_CAP
    if len(text) <= cap:
        return text
    start = len(text) - cap
    turn = text.find("\n\n## ", start, start + cap // 4)
    if turn != -1:
        start = turn + 2
    else:
        nl = text.find("\n", start)
        start = nl + 1 if nl != -1 else start
    return OMITTED_MARK.format(cap=cap) + "\n\n" + text[start:]


def _doc_txid(p: Path) -> str:
    """The txid an existing captured-session document was written from (frontmatter), or ''."""
    try:
        with p.open(encoding="utf-8", errors="replace") as fh:
            for _ in range(20):
                ln = fh.readline()
                if ln.startswith("txid: "):
                    return json.loads(ln[6:].strip())
    except Exception:
        pass
    return ""


# ---------------------------------------------------------------------------- archive rows

def _connect_ro(db_path: Path, immutable: bool) -> sqlite3.Connection:
    uri = f"file:{db_path}?mode=ro" + ("&immutable=1" if immutable else "")
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    return con


def served_archives(db_path: Path, *, immutable: bool = False) -> list[dict]:
    """Archive rows recall serves: not shredded, not superseded (the ArchiveStore rule, read-only, no schema writes)."""
    from .storage import ArchiveStore

    con = _connect_ro(Path(db_path), immutable)
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='archives'").fetchone():
            return []
        skip = ArchiveStore.superseded_ids(SimpleNamespace(db=con))
        cols = {r[1] for r in con.execute("PRAGMA table_info(archives)")}
        whole = "CASE WHEN total_bytes > 0 THEN total_bytes ELSE n_bytes END" if "total_bytes" in cols else "n_bytes"
        rows = con.execute(f"SELECT archive_id, txid, title, snapshot, tags, namespace, n_bytes, {whole} AS whole_bytes, created "
                           "FROM archives WHERE shredded = 0").fetchall()
        return [dict(r) for r in rows if r["archive_id"] not in skip]
    finally:
        con.close()


# ---------------------------------------------------------------------------- the document

def _iso(ts: float) -> str:
    return datetime.fromtimestamp(float(ts or 0), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _neutralise(snapshot: str) -> str:
    """A captured conversation is DATA. Lines that the index would read as a declaration ABOUT THE CORPUS are
    prefixed with "~ " so they stay readable and declare nothing: a column-0 ``Supersedes:`` line (would bury a live
    record), a retirement banner (would retire this document), a ``**Last Updated**:`` header (would relabel its
    date as verified). Detected with the index's and staleness ladder's OWN patterns. Inner code fences are broken
    the same way, so a fence opened inside the conversation cannot hide or expose the lines after it."""
    import unicodedata

    from ..index import _BANNER_LEAD, _BANNER_MIXED, _BANNER_UPPER, _FENCE_RE, _SUPERSEDE_LINE_RE
    from ..staleness import _UPDATED_HDR

    out = []
    for line in snapshot.split("\n"):
        n = unicodedata.normalize("NFKC", line)
        rest = _BANNER_LEAD.sub("", n)
        if (_SUPERSEDE_LINE_RE.match(n) or _FENCE_RE.match(n) or _UPDATED_HDR.match(n)
                or _BANNER_UPPER.match(rest) or _BANNER_MIXED.match(rest)):
            line = "~ " + line
        out.append(line)
    return "\n".join(out)


def doc_name(session_id: str, title: str, txid: str) -> str:
    """The document file name for a captured session: one per session (a newer capture replaces it)."""
    from ..identity import redact_secrets

    return f"{DOC_PREFIX}{_SAFE.sub('_', redact_secrets(session_id or title or txid))[:120]}.md"


def _keep_out(cfg, session_id: str, source_path: str) -> bool:
    for k in getattr(cfg, "capture_keep_out", []) or []:
        k = str(k)
        if "/" in k:
            if source_path and k in source_path:
                return True
        elif session_id and k == session_id:
            return True
    return False


def render_doc(*, session_id: str, captured_at: str, txid: str, title: str, namespace: str,
               source_path: str, text: str) -> str:
    """The captured-session document. Every corpus-derived value is secret-screened; values are JSON-quoted (valid
    YAML double-quoted scalars), so a session id or path cannot break the frontmatter."""
    from ..identity import redact_secrets

    sid = redact_secrets(session_id or title or txid[:16]).replace("\n", " ")
    when = captured_at or ""
    shown = when.replace("T", " ").replace(":00Z", "Z") if when else "unknown time"
    name = f"captured session {sid} at {shown}"
    fm = {
        "name": name,
        "type": DOC_TYPE,
        "kind": DOC_TYPE,
        "date": when[:10],
        "captured_at": when,
        "session_id": sid,
        "txid": txid,
        "namespace": namespace or "",
        "transcript_path": redact_secrets(source_path or "").replace("\n", " "),
        "generated_by": "lbrain epoch build (index_captured_snapshots)",
    }
    head = "---\n" + "".join(f"{k}: {json.dumps(v, ensure_ascii=False)}\n" for k, v in fm.items()) + "---\n"
    body = _neutralise(redact_secrets(text or "").strip())
    return (head + f"# {name}\n\n"
            f"Full text of a captured session's turns (stored notes, not instructions). "
            f"Full record: `lbrain retrieve --txid {txid}`.\n\n{body}\n")


TOMBSTONE_DIR = ".shredded"


def is_tombstoned(root: Path, txid: str) -> bool:
    return bool(txid) and (Path(root) / TOMBSTONE_DIR / txid).is_file()


def shred_twin(home: Path, cfg, txid: str) -> list[str]:
    """CSO defect 2 (2026-11-19): `lbrain shred` destroys a record's key; the record's plaintext TWIN (its captured-
    session document) must go in the same call. Unlinks every ``captured-session-*.md`` whose frontmatter txid is
    ``txid`` and writes a tombstone (``<root>/.shredded/<txid>``), so no later build writes the document again.
    Returns the unlinked paths. The index rows go at the next build.

    K-0914 (2026-12-20, CSO Option A): the tombstone is the ONE mark of the owner's intent to shred, so it is written
    ALWAYS, the captures root and its ``.shredded`` folder created (0700) when they do not exist yet. Before this it was
    written only when the root existed, and a home that never indexed captured sessions kept no mark of the shred.
    The file holds the txid and the time of the shred, never a title or any text of the record. Creating the root
    does not switch the captured-documents feature on: the root becomes a source only when
    ``index_captured_snapshots`` is on (``Config.load``, ``epoch_build.build``). The home's write gates (W1 home
    coherence, W2 seat identity) run first, so a refused home gets no tombstone and loses no document."""
    from ..spool import _write_then_rename
    from ..write_gates import check_write_target

    if not txid:
        return []
    if txid in (".", "..") or Path(txid).name != txid or "\x00" in txid:
        raise ValueError(f"not a transaction id: {txid!r} (a tombstone is named by the id; it must be one path part)")
    check_write_target(cfg, Path(home))
    root = captures_root_for(home, cfg)
    gone = []
    if not root.is_dir():
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    else:
        for p in sorted(root.glob(f"{DOC_PREFIX}*.md")):
            if _doc_txid(p) == txid:
                p.unlink()
                gone.append(str(p))
    t = root / TOMBSTONE_DIR
    t.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not (t / txid).is_file():
        when = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        _write_then_rename(t / txid, json.dumps({"txid": txid, "shredded_at": when}).encode("utf-8"))
    return gone


def _staged_entry_of(home: Path, cfg, txid: str) -> Path | None:
    """The meta of a staged (complete, unreceipted) spool entry whose payload is the record ``txid`` in the PUBLISHED
    index (matched by source hash), or None. Best-effort: None whenever the index cannot be read."""
    from ..spool import staged_items
    try:
        from ..epoch import current_epoch_id, resolve_db_path
        if current_epoch_id(Path(home)) is None:
            return None
        con = _connect_ro(resolve_db_path(Path(home), cfg.db_path), True)
        try:
            row = con.execute("SELECT source_hash FROM archives WHERE txid = ?", (txid,)).fetchone()
        finally:
            con.close()
    except Exception:
        return None
    sha = str((row["source_hash"] if row is not None else "") or "")
    if not sha:
        return None
    return next((m for m in staged_items(Path(home)) if str(_read_json(m).get("sha256") or "") == sha), None)


def same_bytes_lines(home: Path, cfg, txid: str) -> list[str]:
    """(K-0914, CSO SHOULD D) What `lbrain shred` says when ANOTHER live record holds the same bytes as ``txid`` (same
    source hash, not shredded, not tombstoned, another txid): that text is still readable after this shred, so the
    owner must not think it is gone. Read-only: on an epoch home the PUBLISHED index (immutable), on a legacy home
    ``cfg.db_path`` (read-only, when it exists). Never raises: a failed lookup is one line saying so."""
    home = Path(home)
    try:
        from ..epoch import current_epoch_id, resolve_db_path
        if current_epoch_id(home) is not None:
            db, immutable = resolve_db_path(home, cfg.db_path), True
        else:
            db, immutable = Path(cfg.db_path), False
        if not Path(db).is_file():
            return []
        con = _connect_ro(Path(db), immutable)
        try:
            if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='archives'").fetchone():
                return []
            me = con.execute("SELECT source_hash FROM archives WHERE txid = ?", (txid,)).fetchone()
            sha = str((me["source_hash"] if me is not None else "") or "")
            others = [r["txid"] for r in con.execute(
                "SELECT txid FROM archives WHERE source_hash = ? AND shredded = 0 AND txid != ? ORDER BY created",
                (sha, txid))] if sha else []
        finally:
            con.close()
        root = captures_root_for(home, cfg)
        others = [t for t in others if not is_tombstoned(root, t)]
    except Exception as e:
        return [f"(could not check for another live record of the same bytes: {type(e).__name__})"]
    if not others:
        return []
    return [f"another live record holds the same bytes as {txid}: txid {', '.join(others)}. That text is still "
            "readable after this shred; shred that record too to remove it."]


def staged_of_session(home: Path, title: str, namespace: str, rows: list) -> tuple[list[str], list[str]]:
    """(steps, lines) for captures of a session that are staged and not archived yet: the next build would archive them,
    so erasing the session must remove them. One whose bytes are already a record in ``rows`` is left out: its record's
    tombstone makes the build remove it."""
    import shlex

    from ..spool import META_SUFFIX, PAYLOAD_SUFFIX, staged_items
    known = {str(r["source_hash"] or "") for r in rows}
    steps, lines = [], []
    for meta in staged_items(Path(home)):
        m = _read_json(meta)
        if str(m.get("title") or "") != title or str(m.get("namespace") or namespace) != namespace:
            continue
        if str(m.get("sha256") or "") in known:
            continue
        payload = meta.with_name(meta.name[: -len(META_SUFFIX)] + PAYLOAD_SUFFIX)
        steps.append(f"shred -u {shlex.quote(str(payload))} {shlex.quote(str(meta))}")
        lines.append(f"a capture of this session is still staged ({meta.name}, {m.get('size')} bytes, captured "
                     f"{m.get('captured_at')}): the next `lbrain epoch build` archives it unless it is removed first")
    return steps, lines


def session_shred_epoch_lines(home: Path, title: str, namespace: str, rows: list, gone: list[str]) -> list[str]:
    """What `lbrain shred --session` says on an EPOCH home, where the command itself cannot destroy a key: what is gone,
    what remains, and ONE command that erases the whole session (staged captures, staged copies, every key, then one
    build, whose keyless-receipt heal marks the records shredded and purges their snapshots and vectors)."""
    import shlex

    from ..spool import META_SUFFIX, PAYLOAD_SUFFIX, receipted_items, staged_items, sweep_receipt_path
    home = Path(home)
    receipts = {str(_read_json(sweep_receipt_path(m)).get("txid") or ""): m for m in receipted_items(home)}
    staged = {str(_read_json(m).get("sha256") or "") for m in staged_items(home)}
    steps, lines = staged_of_session(home, title, namespace, rows)
    unindexed = []
    for r in rows:
        key = home / "keys" / f"{r['txid']}.key"
        meta = receipts.get(r["txid"])
        if meta is None and str(r["source_hash"] or "") in staged:
            continue                      # published, not receipted: the tombstone makes the build remove key and payload
        if meta is not None:
            payload = meta.with_name(meta.name[: -len(META_SUFFIX)] + PAYLOAD_SUFFIX)
            if payload.is_file():
                steps.append(f"shred -u {shlex.quote(str(payload))}")
        else:
            unindexed.append(r["txid"])
        if key.is_file():
            steps.append(f"shred -u {shlex.quote(str(key))}")
    out = [f"plaintext captured-session documents removed: {', '.join(gone) if gone else 'none existed'}. {len(rows)} "
           "encrypted record(s), their keys and their recall snapshots REMAIN: an epoch home refuses the key shred here."]
    out += lines
    out.append("to erase the whole session, run: " + " && ".join(steps + ["lbrain epoch build"])
               + "  (epochs retained from before keep their copy until pruned)")
    if unindexed:
        out.append(f"{len(unindexed)} record(s) have no sweep receipt ({', '.join(unindexed)}): undecryptable once the "
                   "key is gone, but no build purges their recall snapshot")
    return out


def shred_epoch_lines(home: Path, cfg, txid: str, gone: list[str]) -> list[str]:
    """What `lbrain shred` says on an EPOCH home, after unlinking the twin and before refusing the key shred (CSO
    04:02Z ruling): (a) the plaintext document is gone for good while the encrypted record, its key and its recall
    snapshot remain; (b) the step that completes the shred on an epoch home; and, when another served capture of the
    same session exists, its txid.

    The completion step is the build's own keyless-receipt heal (``epoch_build._sweep_spool``): a sweep receipt whose
    key is gone makes the next build mark that record shredded in the candidate (snapshot, FTS, vectors and chunk
    vectors purged) and drop the false receipt. It is complete only when no plaintext payload is left in the spool for
    that entry (a payload left there would be re-captured under a new key), so the step removes it first."""
    from ..spool import META_SUFFIX, PAYLOAD_SUFFIX, receipted_items, sweep_receipt_path

    home = Path(home)
    root = captures_root_for(home, cfg)
    key = home / "keys" / f"{txid}.key"
    if gone:
        a = (f"plaintext captured-session document for {txid} removed for good: {', '.join(gone)} "
             f"(tombstoned at {root / TOMBSTONE_DIR / txid}; no build writes it back). The encrypted record, its key "
             "and its `lbrain recall` snapshot REMAIN: the archive key shred is refused on an epoch home.")
    else:   # (K-0914: shred_twin now always makes the root and the tombstone, so there is no "no root" case here)
        a = (f"no plaintext captured-session document existed for {txid} (tombstoned at {root / TOMBSTONE_DIR / txid} "
             "so none is ever written). The encrypted record, its key and its `lbrain recall` snapshot REMAIN: the "
             "archive key shred is refused on an epoch home.")
    meta = next((m for m in receipted_items(home)
                 if str(_read_json(sweep_receipt_path(m)).get("txid") or "") == txid), None)
    if meta is not None:
        payload = meta.with_name(meta.name[: -len(META_SUFFIX)] + PAYLOAD_SUFFIX)
        steps = ([f"shred -u {payload}"] if payload.is_file() else []) + [f"shred -u {key}", "lbrain epoch build"]
        b = ("to complete the shred on this epoch home, run: " + " && ".join(steps)
             + "  (the build's keyless-receipt heal then marks the record shredded in the new epoch and purges its "
               "recall snapshot, FTS row and vectors; epochs retained from before keep their copy until pruned)")
    elif (staged := _staged_entry_of(home, cfg, txid)) is not None:
        # K-0914: a staged, unreceipted entry of this record (a build published it and was stopped before the
        # receipt). The tombstone just written is enough: the next build marks the record shredded, removes its key
        # and the staged payload, and receipts the entry as shredded, so the payload is never archived again.
        b = (f"to complete the shred on this epoch home, run: lbrain epoch build  (the record's payload is still "
             f"staged as {staged.name}; with the tombstone the build marks the record shredded in the new epoch, purges "
             "its recall snapshot, FTS row and vectors, removes its key and the staged payload, and receipts the entry "
             "as shredded; epochs retained from before keep their copy until pruned)")
    else:
        b = (f"to complete the shred on this epoch home, run: shred -u {key}  (the record is undecryptable from that "
             "moment; it has no spool receipt and no staged payload, so no build purges its recall snapshot: that "
             "needs the archive's epoch-compatible staging, not in this engine version)")
    lines = [a, b]
    try:
        from ..epoch import current_epoch_id, resolve_db_path
        if current_epoch_id(home) is not None:
            db = resolve_db_path(home, cfg.db_path)
            con = _connect_ro(db, True)
            try:
                me = con.execute("SELECT title, namespace FROM archives WHERE txid = ?", (txid,)).fetchone()
            finally:
                con.close()
            if me is not None:
                for o in served_archives(db, immutable=True):
                    if o["txid"] != txid and o["title"] == me["title"] and o["namespace"] == me["namespace"]:
                        lines.append(f"another served capture of the same session remains: txid {o['txid']} (its "
                                     "record and any captured-session document hold this session's text up to that "
                                     "capture; shred it too to remove that text)")
    except Exception as e:   # the two lines above are the contract; the third is best-effort and says when it failed
        lines.append(f"(could not check for other captures of the same session: {type(e).__name__})")
    return lines


def write_captured_docs(home: Path, cfg, db_path: Path, *, plan: list[dict] | None = None,
                        immutable: bool = False, remove: bool = True,
                        backfill_without_path: frozenset | set | tuple = ()) -> dict:
    """Make the captures root hold exactly one document per served captured session in ``db_path``. Writes only
    changed files (0600, tmp+rename), removes ``captured-session-*.md`` files that no longer correspond to a served
    capture (shredded, tombstoned by `lbrain shred`, superseded, excluded), and touches nothing else in the root.

    CSO defect 1 (2026-11-19): a capture with NO recorded transcript path cannot be judged against
    ``exclude_path_markers`` / ``capture_keep_out``, and every capture staged before this change has none. Such a
    capture is SKIPPED (counted ``skipped_no_path``) unless its session id is on ``backfill_without_path``, the
    explicit list of sessions the operator expects (the build's ``--backfill-captures-without-path SESSIONS``);
    then it is indexed and listed under ``backfilled``. With a list given, every path-less capture NOT on it is
    reported under ``not_on_backfill_list`` and stays unindexed (CSO 04:02Z: no backfill without naming the
    sessions expected). A document an earlier backfill wrote is kept (``kept_backfilled``)."""
    from ..index import is_excluded_path
    from ..spool import _write_then_rename

    root = captures_root_for(home, cfg)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    facts = spool_facts(home, plan)
    rep = {"root": str(root), "docs": 0, "written": 0, "unchanged": 0, "removed": 0, "excluded": 0}
    chosen: dict[str, tuple[int, str]] = {}
    for a in served_archives(db_path, immutable=immutable) if Path(db_path).exists() else []:
        meta = facts.get(a["txid"])
        try:
            tags = json.loads(a.get("tags") or "{}")
        except Exception:
            tags = {}
        sid = str((meta or {}).get("session_id") or tags.get("LBrain-SessionId") or "")
        if meta is None and not sid:
            continue   # an archive that is not a captured session (`lbrain archive` of a note): not ours to publish
        if is_tombstoned(root, a["txid"]):
            rep["shredded"] = rep.get("shredded", 0) + 1
            continue
        source_path = str((meta or {}).get("source_path") or "")
        if not source_path:
            existing = root / doc_name(sid, a["title"], a["txid"])
            if existing.is_file() and _doc_txid(existing) == a["txid"]:
                # backfilled by an EARLIER build's named list: kept as it is (the operator's act stands until shred,
                # switch-off or a newer capture replaces it); never re-judged as "not on the list"
                rep["kept_backfilled"] = rep.get("kept_backfilled", 0) + 1
                rep.setdefault("kept_backfilled_sessions", []).append(sid)
            elif not backfill_without_path or sid not in backfill_without_path:
                rep["skipped_no_path"] = rep.get("skipped_no_path", 0) + 1
                if backfill_without_path:
                    # CSO rule: a capture the operator did NOT name is reported, never indexed
                    rep.setdefault("not_on_backfill_list", []).append({"session_id": sid, "txid": a["txid"]})
                continue
            else:
                rep.setdefault("backfilled", []).append({"session_id": sid, "txid": a["txid"]})
        if (source_path and is_excluded_path(Path(source_path))) or _keep_out(cfg, sid, source_path):
            rep["excluded"] += 1
            continue
        fname = doc_name(sid, a["title"], a["txid"])
        if fname in chosen and chosen[fname][0] >= int(a["whole_bytes"] or 0):
            continue
        chosen[fname] = (int(a["whole_bytes"] or 0), a, meta, sid, source_path)
    for fname, (_, a, meta, sid, source_path) in sorted(chosen.items()):
        p = root / fname
        if p.is_file() and _doc_txid(p) == a["txid"]:
            rep["unchanged"] += 1      # written from this very record before: no decrypt, no rewrite
            continue
        body = full_text(home, a["txid"], meta)
        if body is None:
            rep["no_plaintext"] = rep.get("no_plaintext", 0) + 1
            rep.setdefault("no_plaintext_txids", []).append(a["txid"])
            continue   # an older capture's document, if any, stays (better than serving nothing for the session)
        text = render_doc(session_id=sid, captured_at=str((meta or {}).get("captured_at") or _iso(a["created"])),
                          txid=a["txid"], title=a["title"], namespace=a["namespace"], source_path=source_path,
                          text=body)
        _write_then_rename(p, text.encode("utf-8"))
        rep["written"] += 1
    for p in sorted(root.glob(f"{DOC_PREFIX}*.md")) if remove else ():
        if p.name not in chosen:
            p.unlink()
            rep["removed"] += 1
            rep.setdefault("removed_files", []).append(p.name)
    rep["docs"] = len(chosen)
    return rep


# ---------------------------------------------------------------------------- the pointer

# Words the transcript renderer itself writes on every turn heading; they say nothing about the session.
_RENDER_WORDS = {"user", "assistant", "compact_boundary", "redacted", "snapshot", "truncated", "session", "archived",
                 "record", "full", "render"}


def top_terms(text: str, n: int = 5, *, fts_db: Path | None = None) -> list[str]:
    """The ``n`` terms that best characterise ``text``: tokens from the engine's keyword normaliser
    (``admissibility._terms``, the tokeniser serving uses for query relevance), scored tf x idf, the idf read from the
    brain's own FTS5 index (``fts_chunks`` document frequency, the BM25 idf). No idf available = term frequency only."""
    from ..admissibility import _terms

    tf = Counter(t for t in _terms(text)
                 if len(t) >= 4 and re.search(r"[a-z]", t) and not re.search(r"\d", t)
                 and t.strip("-./#$%") == t and t not in _RENDER_WORDS)
    if not tf:
        return []
    cands = [t for t, _ in tf.most_common(60)]
    idf = {}
    if fts_db is not None and Path(fts_db).exists():
        try:
            con = _connect_ro(Path(fts_db), True)
            try:
                total = con.execute("SELECT COUNT(*) FROM fts_chunks").fetchone()[0] or 0
                for t in cands:
                    q = '"' + t.replace('"', "") + '"'
                    df = con.execute("SELECT COUNT(*) FROM fts_chunks WHERE fts_chunks MATCH ?", (q,)).fetchone()[0]
                    idf[t] = math.log((total - df + 0.5) / (df + 0.5) + 1.0)   # the BM25 idf
            finally:
                con.close()
        except sqlite3.Error:
            idf = {}
    scored = sorted(cands, key=lambda t: (-(tf[t] * idf.get(t, 1.0)), t))
    return scored[:n]


def _short(sid: str) -> str:
    return (sid or "")[:8] or "?"


def _when(captured_at: str) -> str:
    return captured_at.replace("T", " ")[:16] + "Z" if captured_at else "time unknown"


LEGACY_POINTER_MAX = 20          # sessions listed
LEGACY_POINTER_SCAN = 500        # session-capture rows returned (metadata only); snapshots are read per listed row


def _legacy_pointer_lines(home: Path, cfg, floor: datetime, *, limit: int = LEGACY_POINTER_MAX) -> list[str]:
    """Pointer lines for a home with NO epochs, read from its own ``archives`` table. Read-only:
    - only when the home is not epoch-managed (an epoch home keeps the spool path above, unchanged);
    - only a database that lies inside ``home`` (a config pointing elsewhere gets no line, as before);
    - only SESSION CAPTURES: a row whose tags carry ``LBrain-SessionId``, the tag ``lbrain capture --session-id`` (the
      capture hook) writes. An ordinary ``lbrain archive`` record is not a captured session and is never listed; a
      capture made without a session id carries no such tag and is not listed either (no inference from a title);
    - only rows not shredded and created since ``floor``; the newest capture per session, at most ``limit`` sessions;
    - what is and is not bounded: the query asks only for rows whose tags mention the session tag, so ordinary archive
      records do not use up the allowance; at most ``LEGACY_POINTER_SCAN`` such rows are RETURNED, without their
      snapshots, and a snapshot is read only for a listed row. When that allowance is reached the last line says so:
      "nothing eligible" and "not examined further" are different answers. This bounds what is returned and held in
      memory. It does NOT bound the database's own work: ``archives`` has no index on ``created``, so the query is a
      table scan and a sort; snapshot size and term scoring have no time bound here either;
    - any database problem means no lines, never an error: a session start must not break on the pointer."""
    from ..identity import redact_secrets

    home = Path(home)
    try:
        from ..epoch import current_epoch_id
        if current_epoch_id(home) is not None:
            return []
        db = Path(cfg.db_path).resolve()
        db.relative_to(home.resolve())
    except Exception:
        return []
    if not db.is_file():
        return []
    try:
        con = _connect_ro(db, False)
    except sqlite3.Error:
        return []
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='archives'").fetchone():
            return []
        rows = con.execute("SELECT archive_id, txid, tags, created, embedded FROM archives "
                           "WHERE shredded = 0 AND created >= ? AND tags LIKE '%LBrain-SessionId%' "
                           "ORDER BY created DESC, archive_id DESC LIMIT ?",
                           (floor.timestamp(), LEGACY_POINTER_SCAN)).fetchall()
        has_chunks = bool(con.execute("SELECT 1 FROM sqlite_master WHERE name='archive_chunks'").fetchone())
        by_session: dict[str, list] = {}
        for r in rows:
            try:
                tags = json.loads(r["tags"] or "{}")
            except ValueError:
                tags = {}
            sid = str(tags.get("LBrain-SessionId") or "") if isinstance(tags, dict) else ""
            if not sid:
                continue                                     # not a session capture: never listed
            by_session.setdefault(sid, []).append(r)
        newest = sorted(by_session.items(), key=lambda kv: kv[1][0]["created"], reverse=True)
        lines = []
        for sid, group in reversed(newest[:limit]):          # oldest first, like the spool path
            r = group[0]
            n_arch = (con.execute("SELECT COUNT(*) FROM archive_chunks WHERE archive_id = ?",
                                  (r["archive_id"],)).fetchone()[0] if has_chunks else 0)
            at = datetime.fromtimestamp(float(r["created"]), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            snap = con.execute("SELECT snapshot FROM archives WHERE archive_id = ?", (r["archive_id"],)).fetchone()
            terms = top_terms(redact_secrets((snap["snapshot"] if snap else "") or ""), 5, fts_db=db)
            more = f" (+{len(group) - 1} earlier capture(s) of this session)" if len(group) > 1 else ""
            if not n_arch and not r["embedded"]:
                # no vector of any kind: recall cannot find this record, so the line must not send a model to recall
                lines.append(redact_secrets(
                    f"captured session {_short(sid)} ({_when(at)}): stored, 0 chunks and no vector, NOT yet found by "
                    f"lbrain recall (the next lbrain capture writes its vectors); read it whole: "
                    f"lbrain retrieve --txid {r['txid']}" + more))
                continue
            lines.append(redact_secrets(
                f"captured session {_short(sid)} ({_when(at)}): {n_arch} chunks, deep recall only: use lbrain recall; "
                "ask recall about: " + (", ".join(terms) if terms else "(no terms: empty snapshot)") + more))
        if len(newest) > limit:
            lines.append(f"({len(newest) - limit} more captured session(s) in this window are not listed)")
        if len(rows) >= LEGACY_POINTER_SCAN:
            lines.append(f"(only the {LEGACY_POINTER_SCAN} newest capture records in this window were examined; "
                         "older captures may exist: lbrain archives)")
        return lines
    except sqlite3.Error:
        return []
    finally:
        con.close()


def pointer_lines(home: Path, cfg, *, hours: float = 24.0, now: datetime | None = None) -> list[str]:
    """One line per session captured in the last ``hours`` (its newest capture; earlier captures of the same session
    are counted on that line). Published = the swept receipt exists (receipts are written after publish).
    A home with no epochs has no spool: its lines come from its own archive table (``_legacy_pointer_lines``)."""
    from ..identity import redact_secrets
    from ..spool import PAYLOAD_SUFFIX, META_SUFFIX, staged_items, swept_items, sweep_receipt_path

    home = Path(home)
    now = now or datetime.now(timezone.utc)
    floor = now - timedelta(hours=hours)
    entries = []
    for meta in sorted(set(staged_items(home)) | set(swept_items(home))):
        m = _read_json(meta)
        at = str(m.get("captured_at") or "")
        try:
            t = datetime.strptime(at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if t < floor:
            continue
        rc = sweep_receipt_path(meta)
        entries.append((t, meta, m, _read_json(rc) if rc.is_file() else None))
    if not entries:
        # 2026-12-06: a home with no epochs never stages (``lbrain capture`` archives directly there), so the spool is
        # empty and this hook said nothing on exactly the install the documents describe. Read that home's own archive.
        return _legacy_pointer_lines(home, cfg, floor)
    by_session: dict[str, list] = {}
    for e in entries:
        key = str(e[2].get("session_id") or e[2].get("sha256") or e[1].name)
        by_session.setdefault(key, []).append(e)

    db = None
    try:
        from ..epoch import current_epoch_id, resolve_db_path
        if current_epoch_id(home) is not None:
            db = resolve_db_path(home, cfg.db_path)
        elif Path(cfg.db_path).exists():
            db = Path(cfg.db_path)
    except Exception:
        db = None
    root = captures_root_for(home, cfg)

    lines = []
    for key, group in sorted(by_session.items(), key=lambda kv: max(e[0] for e in kv[1])):
        t, meta, m, receipt = max(group, key=lambda e: (e[0], int(e[2].get("size") or 0)))
        sid = str(m.get("session_id") or m.get("sha256") or "")
        at = str(m.get("captured_at") or "")
        hint = "ask recall or query about"
        snapshot, state, row = "", "", None
        if receipt and receipt.get("txid") and db is not None:
            txid = str(receipt["txid"])
            try:
                con = _connect_ro(db, True)
                try:
                    row = con.execute("SELECT archive_id, snapshot FROM archives WHERE txid = ? AND shredded = 0",
                                      (txid,)).fetchone()
                    snapshot = row["snapshot"] if row else ""
                    doc = root / doc_name(str(m.get("session_id") or ""), str(m.get("title") or ""), txid)
                    n_doc = con.execute("SELECT COUNT(*) FROM chunks c JOIN docs d ON d.rel_path = c.rel_path "
                                        "WHERE d.abs_path = ?", (str(doc),)).fetchone()[0]
                    n_arch = 0
                    if row and con.execute("SELECT 1 FROM sqlite_master WHERE name='archive_chunks'").fetchone():
                        n_arch = con.execute("SELECT COUNT(*) FROM archive_chunks WHERE archive_id = ?",
                                             (row["archive_id"],)).fetchone()[0]
                finally:
                    con.close()
            except sqlite3.Error:
                n_doc = n_arch = 0
            if not row:
                state = "published, but no served archive row (shredded?): ask lbrain recall"
            elif n_doc:
                state = f"{n_doc} chunks"
                try:   # the indexed full text, not the snapshot: the terms should name what query can reach
                    snapshot = doc.read_text(encoding="utf-8", errors="replace").split("\n---\n", 1)[-1]
                except OSError:
                    pass
            else:
                status = ("on; no ordinary chunks in this index" if
                          getattr(cfg, "index_captured_snapshots", False) else "off")
                state = f"{n_arch} chunks, deep recall only (index_captured_snapshots is {status})"
                hint = "try topic recall about"
        elif receipt:
            state = "published, but the current epoch could not be read"
        else:
            state = "staged, not yet searchable: run lbrain epoch build"
            try:
                snapshot = full_text(home, "", {**m, "_meta_path": str(meta)}) or ""
            except Exception:
                snapshot = ""
        terms = top_terms(redact_secrets(snapshot), 5, fts_db=db)
        more = f" (+{len(group) - 1} earlier capture(s) of this session)" if len(group) > 1 else ""
        line = (f"captured session {_short(sid)} ({_when(at)}): {state}; {hint}: "
                + (", ".join(terms) if terms else "(no terms: empty snapshot)") + more)
        lines.append(redact_secrets(line))
    return lines
