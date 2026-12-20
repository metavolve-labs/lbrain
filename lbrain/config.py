"""Config — single source of truth, lives at ~/.lbrain/config.toml."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

try:
    import tomllib  # Python 3.11+
except ImportError:
    import tomli as tomllib  # Python 3.10 backport

CONFIG_DIR = Path(os.environ.get("LBRAIN_HOME", Path.home() / ".lbrain"))
CONFIG_PATH = CONFIG_DIR / "config.toml"


def mark_used() -> None:
    """Touch <home>/last-used: this brain was asked something just now. The refresh heartbeat reads it so a brain nobody
    has asked since its last build is not rebuilt (2026-11-23: idle seats' brains were rebuilt every hour). Never raises."""
    try:
        (CONFIG_DIR / "last-used").touch()
    except OSError:
        pass
ENV_PATH = CONFIG_DIR / "env"
DB_PATH = CONFIG_DIR / "brain.db"


def _toml_str(value) -> str:
    """Serialize a value as a TOML *basic string*, escaping what TOML treats as
    special. Never build a config line by raw f-string interpolation.

    The 2026-07-28 red-team (finding 15) found `f'db_path = "{self.db_path}"'`
    emitted `db_path = "C:\\Users\\me\\.lbrain\\brain.db"` on Windows, where `\\U`
    opens an 8-hex-digit unicode escape. `write()` reported success and every
    later command died in `Config.load()` on TOMLDecodeError — i.e. 100% of
    native Windows installs were bricked by their own `lbrain init`.

    A directory name containing a quote or newline was also a config-injection
    primitive; both are escapes here, not structure.
    """
    s = str(value)
    out = ['"']
    for ch in s:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ch < " " or ch == "\x7f":
            out.append(f"\\u{ord(ch):04X}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _validate_base_url(url: str) -> str:
    """Embeddings (and their text + key) must go over TLS to a real host. Reject a
    poisoned/plaintext ``gemini_base_url`` that would exfiltrate to http:// or a
    schemeless target — but allow http://localhost for local proxy development."""
    p = urlparse(url or "")
    if p.scheme == "https" and p.hostname:
        return url
    if p.scheme == "http" and p.hostname in ("localhost", "127.0.0.1", "::1"):
        return url
    raise ValueError(
        f"gemini_base_url must be https:// (or http://localhost for dev) — got {url!r}"
    )


def _load_env_file() -> None:
    """Load ~/.lbrain/env into os.environ if present. Called at module import time
    so subprocess launches (MCP server) inherit credentials without shell sourcing."""
    if not ENV_PATH.exists():
        return
    try:
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v
    except Exception:
        pass


def _write_env_var(key: str, value: str) -> None:
    """Upsert KEY=value into ~/.lbrain/env with 0600 perms (the secret store).
    Keeps credentials out of the world-readable config.toml.

    The secret bytes are written through a file descriptor opened O_CREAT with mode
    0600 *up front* (and via a same-dir temp file + atomic os.replace), so the secret
    never exists on disk under the process umask (commonly 0644 = world-readable)
    even for the instant between create and a later chmod. Closes the TOCTOU window
    where another local user could read the file during that gap."""
    existed = CONFIG_DIR.is_dir()
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if not existed:
        # A home this call just made is private from the start. An EXISTING home keeps the mode and the POSIX ACL
        # mask its owner set: chmod rewrites the mask, and setting an archive passphrase on a shared home cut the
        # trading services and two seats off Tally's brain for about a minute (workhorse, 2026-11-20T22:14Z; the
        # same fault Identity.save had until 2026-11-15). The env file itself is created 0600 below, so the secret
        # is never readable through a wider home.
        try:
            CONFIG_DIR.chmod(0o700)
        except OSError:
            pass
    lines, found = [], False
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith(f"{key}="):
                lines.append(f"{key}={value}")
                found = True
            else:
                lines.append(line)
    if not found:
        lines.append(f"{key}={value}")
    body = ("\n".join(lines) + "\n").encode("utf-8")

    tmp = ENV_PATH.with_name(ENV_PATH.name + ".tmp")
    try:
        # O_CREAT with 0600 means the file is private from the moment it exists.
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, body)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(tmp, 0o600)  # belt-and-suspenders if umask widened the create mode
        os.replace(tmp, ENV_PATH)  # atomic swap — readers see old or new, never partial
    except OSError as e:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        # Don't crash, but DON'T stay silent — the documented 600 guarantee did not
        # hold (e.g. a filesystem that ignores Unix perms), so the secret may be
        # world-readable. The operator needs to know.
        print(
            f"[lbrain] WARNING: could not securely write {ENV_PATH} ({e}); "
            "the secret file may be readable by other users on this filesystem.",
            file=sys.stderr,
        )


_load_env_file()


# NOTE: archive passphrase resolution (archive_passphrase / set_archive_passphrase)
# lives in the optional subpackage at lbrain.archive.config — the core config layer
# has no archive-specific behavior. The arweave_* fields below are passive data the
# archive layer reads (kept here so Config.write persists them round-trip).


def _preview_chars(v) -> int:
    """recall_preview_chars: a positive int; anything else falls back to 300 (the pre-knob behaviour)."""
    try:
        n = int(v)
    except (TypeError, ValueError):
        return 300
    return n if n > 0 else 300


def _same_dir(a: Path, b: Path) -> bool:
    try:
        return os.path.realpath(str(a)) == os.path.realpath(str(b))
    except OSError:
        return str(a) == str(b)


def resolve_captures_root(home: Path, value: str | os.PathLike | None) -> Path:
    """THE reading of ``captured_snapshots_root`` (K-0916, CSO 2026-12-20T05:55Z): every reader (shred, the epoch
    build, Config) calls this, so they name the same folder from any working directory. Empty: ``<home>/captures``.
    ``~`` is expanded as before (it follows the HOME of the process that reads it). A value that is still relative
    after that is joined to the HOME, never to the current folder: before this a shred and a build run from two
    different folders wrote and read two different roots, and the shred did not stick."""
    v = str(value or "")
    if not v:
        return Path(home) / "captures"
    p = Path(v).expanduser()
    return p if p.is_absolute() else Path(home) / p


def captures_root_old_reading(home: Path, value: str | os.PathLike | None) -> Path | None:
    """The folder the OLD reading of a relative ``captured_snapshots_root`` (joined to the current folder) gives, when
    it is an EXISTING folder and not the one ``resolve_captures_root`` gives now; else None. A home that relied on the
    old reading is named (one line, by the caller), never moved in silence."""
    v = str(value or "")
    if not v:
        return None
    p = Path(v).expanduser()
    if p.is_absolute():
        return None
    old = Path.cwd() / p
    try:
        if not old.is_dir() or old.resolve() == resolve_captures_root(home, v).resolve():
            return None
    except OSError:
        return None
    return old


def captures_root_moved_line(home: Path, value: str | os.PathLike | None) -> str | None:
    old = captures_root_old_reading(home, value)
    if old is None:
        return None
    return (f"captured_snapshots_root = {str(value)!r} is relative: it now names {resolve_captures_root(home, value)} "
            f"(joined to the home), not {old} (joined to the current folder, the reading before this engine version); "
            "move that folder's contents, or set an absolute path, if this home used it")


@dataclass
class Config:
    sources: list[Path] = field(default_factory=list)
    # ⚠️ This is the LAST-RESORT value for a config.toml that OMITS the key entirely.
    # It is NOT the product default: `lbrain init` writes "local" (see :277), and
    # on-device is what README.md:30 promises and what a new install gets.
    #
    # Why it stays "gemini" rather than flipping to "local": this field only binds
    # when the key is missing, and anyone in that state embedded their corpus under
    # this same fallback — at 1536 dimensions. Flipping the default to "local" (384)
    # would silently re-point them at an incompatible vector space and quietly
    # corrupt every search result, which is the A-405 dimension-mismatch failure.
    # A safe flip needs a dimension check + a re-embed prompt, not a constant edit.
    #
    # The genuinely dangerous half of this — an UNRECOGNISED value resolving to a
    # hosted provider — is fixed in embed.make_embedder, which now fails closed.
    embedding_provider: str = "gemini"  # fallback only — init writes "local" | "openai"
    openai_api_key: str = ""
    gemini_api_key: str = ""
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta"  # override → proxy/self-host
    embedding_model: str = "gemini-embedding-001"
    embedding_dim: int = 1536
    chunk_tokens: int = 512
    chunk_overlap: int = 64
    priority_boost: float = 1.3
    rrf_k: int = 60  # Reciprocal Rank Fusion smoothing constant (higher = flatter)
    keyword_decisive_tau: float = 0.0  # PHASE 1b (#61): if BM25 top-1/top-2 margin >= tau, the keyword top-1 takes fused position 1. 0.0 = off (pure RRF).
    contextual_prefix: bool = False  # prepend doc macro-context to each chunk's embed/FTS text
    # --- AMP (Augmented Memory Protocol) injection layer — gating, budgeting, provenance ---
    amp_gating: bool = True  # skip injection for trivial/low-signal queries (Gate 1)
    amp_min_chars: int = 3  # gate only empty/near-empty queries (content-driven, not length)
    amp_budget_chars: int = 6000  # injection budget (~1.5k tokens); 0 = unbudgeted
    amp_per_chunk_chars: int = 360  # max preview chars per injected hit
    amp_provenance: bool = True  # append an auditable injection-metadata footer
    # --- core memory (Letta-style always-on context) ---
    core_memory_path: str = ""  # markdown file injected ahead of every query (empty = off)
    core_memory_chars: int = 900  # budget for the always-on core block
    # "always" (default) re-serves the full block on every call; "session" serves it once
    # per process, then a one-line marker (full re-serve on file edit + periodic refresh).
    # Default stays "always" until the session mode has its own answer-presence A/B.
    core_memory_serve: str = "always"
    # --- supersession-aware retrieval (Zep-inspired) — bury superseded, surface live truth ---
    supersede_aware: bool = True  # de-rank docs another doc explicitly supersedes
    supersede_penalty: float = 0.25  # multiplicative score penalty for a superseded doc
    # --- consolidation serving (measured 2026-07-11: uncapped abstractions at ~46%
    #     corpus share cost recency −0.083 MRR and evicted gold docs; low density is net-safe) ---
    abstraction_topk_cap: int = 2  # max abstraction chunks in the final top-k (-1 = uncapped)
    abstraction_recency_guard: bool = True  # temporal queries: source docs outrank abstractions
    # --- binding-aware serving (2026-07-24, docs/DESIGN-binding-aware-serving.md) ---
    # Was "prose" pending the answer-presence A/B. That A/B has since been run
    # (prose 5/8 reachable answers, structured 8/8) and structured has served the
    # live brain since 2026-07-24 — so the measurement the old default was waiting
    # on now exists, and "measured-useful" is satisfied. Prose is also the weaker
    # containment path (red-team 2026-07-28, #4/#5), so a fresh install should not
    # land on it by default. Rollback remains `serve_mode = "prose"` in config.toml
    # or --mode prose per call.
    serve_mode: str = "structured"  # "structured" (attribution-bound records) | "prose" (legacy)
    serve_chunk_chars: int = 700  # structured per-record excerpt budget (prose keeps amp_per_chunk_chars)
    # ⚠️ THE NEXT THREE KEYS RUN BACKWARDS FROM HOW EVERY READER GUESSES (A-427).
    #
    #   serve.py: gate = ... and near >= gate_min_near and near/len(kept) >= gate_density
    #
    # so LOWER gate_min_near / gate_density  ⇒  the ambiguity notice fires MORE
    # often  ⇒  a STRICTER standard of proof. HIGHER values ⇒ looser.
    #
    # This matters beyond tidiness: these are the entire evidence-threshold
    # differentiator for the Agent-X persona tier. An author writing the intuitive
    # "the CTO is strict, so give it high thresholds" produces the LOOSEST persona
    # in the fleet while the persona name, the config and the docs all say strict —
    # differentiation that reads as real and measures as absent, which is §3's
    # "Claude with a funny accent" arriving through the config file.
    #
    # serve_admissibility is a MASTER ENABLE, not a dial: false ⇒ `question` is
    # False ⇒ the gate never runs at all. And serve_mode = "prose" ignores all
    # three (pinned by test_serve.py::test_prose_mode_ignores_admissibility_knobs).
    serve_admissibility: bool = True  # master ENABLE for binds/near-miss + the ambiguity gate
    gate_min_near: int = 3  # ambiguity gate floor: min near-miss records served. LOWER = STRICTER
    gate_density: float = 0.5  # min near-miss fraction of served records. LOWER = STRICTER
    # Serve-time perishability marker. `lbrain stale` finds these only when
    # someone remembers to run it; this annotates them at the point of USE.
    # Not age-gated (staleness.py: "age is information to report, not a gate to
    # pass"); safe because the emphasis detector fires on ~1% of chunks.
    serve_staleness: bool = True
    # --- per-agent beliefs (lbrain/beliefs.py) ---
    # Where `lbrain belief new` writes drafts. Empty = <LBRAIN_HOME>/beliefs.
    # A local directory, so an empty default wires no external side effect
    # (contrast doctrine rule 9, which governs external identifiers). It is NOT
    # auto-added to `sources`: silently repointing a live brain's source list is
    # precisely the mutation the 2026-07-27 incident and conftest's tripwire
    # exist to prevent, so the CLI warns and the operator adds it.
    beliefs_dir: str = ""
    # --- disclosure control (lbrain/disclosure.py — Agent-X LAIR §3 / §6.2) ---
    # STANDING per-persona scope. Provisioned in this persona's config by the
    # router; a call may NARROW these but never widen them (closes A-428, whose
    # finding was that doc_type/priority_only existed only as call-time
    # parameters the calling model chose for itself). Empty = no restriction,
    # which is the pre-existing behaviour.
    allowed_doc_types: list[str] = field(default_factory=list)
    allowed_path_prefixes: list[str] = field(default_factory=list)  # rel_path prefixes
    # Path substrings that are NOT indexable (delisted, never erased): e.g. "/_archive/".
    # Empty by default — an exclusion that ships as a default is an ambient default.
    # Applied at discover() for import, currency AND the epoch deletion manifest.
    exclude_path_markers: list[str] = field(default_factory=list)
    # 2026-11-17 (CTO, FX: CCO epochs refused since 11-17T00:53Z): roots whose document count may legitimately fall
    # toward zero between builds (a mail INBOX drains as mail is claimed). The epoch gate's source-collapse check
    # skips these roots with a note instead of refusing promotion. Default empty: every other root is still guarded.
    volatile_sources: list[Path] = field(default_factory=list)
    # 2026-11-17 (CSO read-time identity design): where whoami looks for the member and chain records it verifies NOW;
    # empty = the lbrain-teams/records checkout beside the engine, if any. Never a trust anchor: the keys are pinned in code.
    estate_records_dir: str = ""
    # 2026-11-18 (C-Suite generic drive, founder's decision 18:46Z): a home may pin ITS OWN trust anchor. Empty = the Metavolve root,
    # intermediate and org keys pinned in chaincheck.py. A founder's drive sets these at first boot to the founder's own
    # root; nothing else in the engine changes. Hex ed25519 public keys; estate_org_public_hex is "org=hex" (one org).
    estate_root_public_hex: str = ""
    estate_intermediate_public_hex: str = ""
    estate_org_public_hex: str = ""
    # Transcripts `capture-orphans` must NEVER stage, whatever their mtime: an exact session id, or (an entry
    # containing "/") a substring of the transcript's path. Empty by default. An exclusion is a decision
    # recorded by name, never a side effect of a timestamp (CSO, PR #84 review).
    capture_keep_out: list[str] = field(default_factory=list)
    # Where `-retired-` / `-archived-` / `-superseded-` path markers count: "path" (every
    # segment, filename included; default, unchanged) or "dirs" (directories only). Fortify A11.
    retired_marker_scope: str = "path"
    # Fortify step 2 (A13): read a line-initial SUPERSEDED / RETIRED / ARCHIVED banner in a
    # document's first 15 lines as self-retirement ("IN PART" and its kin flag only). Off = today.
    banner_retirement: bool = False
    # Fortify step 2b: the keyword path multiplies a retired/superseded hit's score by this
    # (1.0 = today, flag only) and, when successor_pull_in is on, serves the named successor's
    # best chunk beside it (edge or named successor only; at most one per retired hit).
    keyword_supersede_penalty: float = 1.0
    successor_pull_in: bool = False
    force_priority_only: bool = False
    # Class assumed for a document with no `disclosure:` frontmatter. Empty means
    # UNCLASSIFIED, and every blinding mode withholds unclassified material — so
    # the fail-closed posture is the default and declaring a corpus-wide default
    # is an explicit, recorded act (`default-value` ≠ `configured-on`).
    disclosure_default: str = ""
    # --- Tier 2: permanent verifiable archive (Arweave substrate) ---
    arweave_enabled: bool = False  # opt-in to real permaweb writes (else offline local store)
    arweave_transport: str = "local"  # "local" (offline, content-addressed) | "arweave"/"l1"
    arweave_wallet_path: str = ""  # JWK path; secret routed to ~/.lbrain/env, not plaintext
    arweave_gateway: str = "https://arweave.net"  # fetch/GraphQL gateway
    turbo_endpoint: str = "https://turbo.ardrive.io"  # ar.io Turbo (v2 bundled uploads)
    # Float guard: after each permaweb write, read the paying wallet's balance; below this
    # many AR, warn on stderr and run the alert command. 0 = off. Never moves funds: a top-up
    # is a person's decision. Default empty (an alert route is an external side effect).
    arweave_float_min_ar: float = 0.0
    arweave_float_alert_cmd: str = ""
    archive_namespace: str = "private"  # default silo: private working/research memory
    # 2026-11-19 (capture reachable through ordinary recall). OFF by default: when ON, `lbrain epoch build` writes each
    # served captured session's full turn text (secret-screened) as a markdown document under `captured_snapshots_root`
    # (empty = <home>/captures) and that root is served as an ordinary source, so `lbrain query` / `lbrain search`
    # return captured-session chunks. OFF = nothing is written and the source list is exactly what config.toml says.
    # The documents hold the FULL text of each session's turns (not the snapshot), secret-screened. ON puts the seat's
    # own session text in the seat's own index (0600 files, 0700 root, the index's permissions). On a REMOTE embedding
    # provider (gemini / openai) ON also SENDS that screened whole-session text to the provider to be embedded.
    # Captures with no recorded transcript path are skipped unless `epoch build --backfill-captures-without-path`.
    # A home shared by several people should keep this OFF: ordinary recall has no per-owner filter.
    index_captured_snapshots: bool = False
    captured_snapshots_root: str = ""
    # How many characters of the best-matching snapshot chunk `lbrain recall` and `lair_deep_recall` show (and the
    # prose-mode `lair_search` preview). 300 = the behaviour before the knob existed.
    recall_preview_chars: int = 300
    db_path: Path = field(default_factory=lambda: DB_PATH)

    def captures_root(self) -> Path:
        """The reserved source root for captured-session snapshot documents (of the home this config was loaded
        from, CONFIG_DIR; resolved by ``resolve_captures_root`` like every other reader)."""
        return resolve_captures_root(CONFIG_DIR, self.captured_snapshots_root)

    def __post_init__(self):
        # Validate on every construction — catches a poisoned GEMINI_BASE_URL env
        # var or config value before it can redirect embeddings off-TLS.
        self.gemini_base_url = _validate_base_url(self.gemini_base_url)

    @classmethod
    def load(cls) -> "Config":
        if not CONFIG_PATH.exists():
            # No config on disk = no provider has been CHOSEN. The old branch here
            # returned provider="gemini" (the dataclass default) with both keys
            # harvested from the environment, so `lbrain import ~/notes && lbrain
            # embed --stale` — the README's own step 3, runnable without `init` —
            # shipped the corpus to Google on a key the user never pointed at
            # LBrain. Verified 2026-07-28 (red-team finding 12).
            #
            # Provider selection comes from config.toml, written by an explicit
            # `init`, and nowhere else. Unconfigured falls back to on-device.
            #
            # The model/dim must move WITH the provider: make_embedder passes
            # cfg.embedding_dim straight through, and the dataclass default (1536,
            # gemini-embedding-001) would hand the 384-dim local model a hosted
            # vector width. LocalEmbedClient guards the stale model NAME but not
            # the dim.
            from .embed import LocalEmbedClient

            from .index import (set_banner_retirement, set_exclude_markers,
                                set_keyword_supersession, set_retired_marker_scope)
            set_exclude_markers(())
            set_retired_marker_scope("path")
            set_banner_retirement(False)
            set_keyword_supersession(1.0, False)
            return cls(
                embedding_provider="local",
                embedding_model=LocalEmbedClient.DEFAULT_MODEL,
                embedding_dim=LocalEmbedClient.DEFAULT_DIM,
                gemini_base_url=os.environ.get("GEMINI_BASE_URL", cls.gemini_base_url),
            )
        raw = tomllib.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        from .index import (set_banner_retirement, set_exclude_markers,
                            set_keyword_supersession, set_retired_marker_scope)
        set_exclude_markers(list(raw.get("exclude_path_markers", []) or []))
        set_retired_marker_scope(raw.get("retired_marker_scope", cls.retired_marker_scope))
        set_banner_retirement(raw.get("banner_retirement", cls.banner_retirement))
        set_keyword_supersession(raw.get("keyword_supersede_penalty", cls.keyword_supersede_penalty),
                                 raw.get("successor_pull_in", cls.successor_pull_in))
        sources = [Path(s).expanduser() for s in raw.get("sources", [])]
        api_key = raw.get("openai_api_key") or os.environ.get("OPENAI_API_KEY", "")
        gemini_key = (
            raw.get("gemini_api_key")
            or os.environ.get("GEMINI_API_KEY")
            or os.environ.get("GEMINI_3_API_KEY", "")
        )
        cfg = cls(
            sources=sources,
            embedding_provider=raw.get("embedding_provider", cls.embedding_provider),
            openai_api_key=api_key,
            gemini_api_key=gemini_key,
            gemini_base_url=raw.get("gemini_base_url")
            or os.environ.get("GEMINI_BASE_URL")
            or cls.gemini_base_url,
            embedding_model=raw.get("embedding_model", cls.embedding_model),
            embedding_dim=raw.get("embedding_dim", cls.embedding_dim),
            chunk_tokens=raw.get("chunk_tokens", cls.chunk_tokens),
            chunk_overlap=raw.get("chunk_overlap", cls.chunk_overlap),
            priority_boost=raw.get("priority_boost", cls.priority_boost),
            rrf_k=raw.get("rrf_k", cls.rrf_k),
            keyword_decisive_tau=float(raw.get("keyword_decisive_tau", cls.keyword_decisive_tau) or 0.0),
            contextual_prefix=raw.get("contextual_prefix", cls.contextual_prefix),
            amp_gating=raw.get("amp_gating", cls.amp_gating),
            amp_min_chars=raw.get("amp_min_chars", cls.amp_min_chars),
            amp_budget_chars=raw.get("amp_budget_chars", cls.amp_budget_chars),
            amp_per_chunk_chars=raw.get("amp_per_chunk_chars", cls.amp_per_chunk_chars),
            amp_provenance=raw.get("amp_provenance", cls.amp_provenance),
            core_memory_path=raw.get("core_memory_path", cls.core_memory_path),
            core_memory_chars=raw.get("core_memory_chars", cls.core_memory_chars),
            core_memory_serve=raw.get("core_memory_serve", cls.core_memory_serve),
            supersede_aware=raw.get("supersede_aware", cls.supersede_aware),
            supersede_penalty=raw.get("supersede_penalty", cls.supersede_penalty),
            abstraction_topk_cap=raw.get("abstraction_topk_cap", cls.abstraction_topk_cap),
            abstraction_recency_guard=raw.get("abstraction_recency_guard", cls.abstraction_recency_guard),
            serve_mode=raw.get("serve_mode", cls.serve_mode),
            serve_chunk_chars=raw.get("serve_chunk_chars", cls.serve_chunk_chars),
            serve_admissibility=raw.get("serve_admissibility", cls.serve_admissibility),
            gate_min_near=raw.get("gate_min_near", cls.gate_min_near),
            gate_density=raw.get("gate_density", cls.gate_density),
            serve_staleness=raw.get("serve_staleness", cls.serve_staleness),
            beliefs_dir=raw.get("beliefs_dir", cls.beliefs_dir),
            allowed_doc_types=list(raw.get("allowed_doc_types", []) or []),
            allowed_path_prefixes=list(raw.get("allowed_path_prefixes", []) or []),
            exclude_path_markers=list(raw.get("exclude_path_markers", []) or []),
            volatile_sources=[Path(x) for x in (raw.get("volatile_sources", []) or [])],
            estate_records_dir=str(raw.get("estate_records_dir", "") or ""),
            estate_root_public_hex=str(raw.get("estate_root_public_hex", "") or ""),
            estate_intermediate_public_hex=str(raw.get("estate_intermediate_public_hex", "") or ""),
            estate_org_public_hex=str(raw.get("estate_org_public_hex", "") or ""),
            capture_keep_out=list(raw.get("capture_keep_out", []) or []),
            retired_marker_scope=raw.get("retired_marker_scope", cls.retired_marker_scope),
            banner_retirement=raw.get("banner_retirement", cls.banner_retirement) is True,
            keyword_supersede_penalty=raw.get("keyword_supersede_penalty", cls.keyword_supersede_penalty),
            successor_pull_in=raw.get("successor_pull_in", cls.successor_pull_in) is True,
            force_priority_only=raw.get("force_priority_only", cls.force_priority_only),
            disclosure_default=raw.get("disclosure_default", cls.disclosure_default),
            arweave_enabled=raw.get("arweave_enabled", cls.arweave_enabled),
            arweave_transport=raw.get("arweave_transport", cls.arweave_transport),
            arweave_wallet_path=raw.get("arweave_wallet_path")
            or os.environ.get("LBRAIN_ARWEAVE_WALLET", cls.arweave_wallet_path),
            arweave_gateway=raw.get("arweave_gateway", cls.arweave_gateway),
            turbo_endpoint=raw.get("turbo_endpoint", cls.turbo_endpoint),
            arweave_float_min_ar=float(raw.get("arweave_float_min_ar", cls.arweave_float_min_ar)),
            arweave_float_alert_cmd=raw.get("arweave_float_alert_cmd", cls.arweave_float_alert_cmd),
            archive_namespace=raw.get("archive_namespace", cls.archive_namespace),
            index_captured_snapshots=raw.get("index_captured_snapshots", cls.index_captured_snapshots) is True,
            captured_snapshots_root=str(raw.get("captured_snapshots_root", "") or ""),
            recall_preview_chars=_preview_chars(raw.get("recall_preview_chars", cls.recall_preview_chars)),
            db_path=Path(raw["db_path"]).expanduser() if "db_path" in raw else DB_PATH,
        )
        # The captures root joins the served sources ONLY when the switch is on AND the directory exists (the epoch
        # build creates it). An absent root is never added: prune's mount-gone guard would otherwise skip every prune.
        if cfg.index_captured_snapshots:
            root = cfg.captures_root()
            if root.is_dir() and not any(_same_dir(root, s) for s in cfg.sources):
                cfg.sources.append(root)
                # Not a dataclass field (the write/load round-trip gate covers fields): the sources the engine added
                # at load, which write() must never persist as operator sources.
                cfg.implicit_sources = [root]
        return cfg

    def write(self) -> None:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        q = _toml_str
        lines = [
            f"embedding_provider = {q(self.embedding_provider)}",
            'openai_api_key = ""  # secret lives in ~/.lbrain/env (chmod 600), never here',
            'gemini_api_key = ""  # secret lives in ~/.lbrain/env (chmod 600), never here',
            f"gemini_base_url = {q(self.gemini_base_url)}",
            f"embedding_model = {q(self.embedding_model)}",
            f"embedding_dim = {self.embedding_dim}",
            f"chunk_tokens = {self.chunk_tokens}",
            f"chunk_overlap = {self.chunk_overlap}",
            f"priority_boost = {self.priority_boost}",
            f"rrf_k = {self.rrf_k}",
            f"keyword_decisive_tau = {float(self.keyword_decisive_tau)}",
            f"contextual_prefix = {str(self.contextual_prefix).lower()}",
            f"amp_gating = {str(self.amp_gating).lower()}",
            f"amp_min_chars = {self.amp_min_chars}",
            f"amp_budget_chars = {self.amp_budget_chars}",
            f"amp_per_chunk_chars = {self.amp_per_chunk_chars}",
            f"amp_provenance = {str(self.amp_provenance).lower()}",
            f"core_memory_path = {q(self.core_memory_path)}",
            f"core_memory_chars = {self.core_memory_chars}",
            f"core_memory_serve = {q(self.core_memory_serve)}",
            f"supersede_aware = {str(self.supersede_aware).lower()}",
            f"supersede_penalty = {self.supersede_penalty}",
            # NOTE: write() must emit every field load() reads — the 2026-07-24
            # red-team found abstraction_* loaded but not persisted (a rollback
            # written to config could be silently resurrected by any cfg.write()).
            # Guarded by tests/test_config_roundtrip.py.
            f"abstraction_topk_cap = {self.abstraction_topk_cap}",
            f"abstraction_recency_guard = {str(self.abstraction_recency_guard).lower()}",
            f"serve_mode = {q(self.serve_mode)}",
            f"serve_chunk_chars = {self.serve_chunk_chars}",
            f"serve_admissibility = {str(self.serve_admissibility).lower()}",
            f"gate_min_near = {self.gate_min_near}",
            f"gate_density = {self.gate_density}",
            f"serve_staleness = {str(self.serve_staleness).lower()}",
            f"beliefs_dir = {q(self.beliefs_dir)}",
            "allowed_doc_types = [" + ", ".join(q(x) for x in self.allowed_doc_types) + "]",
            "allowed_path_prefixes = ["
            + ", ".join(q(x) for x in self.allowed_path_prefixes) + "]",
            "exclude_path_markers = ["
            + ", ".join(q(x) for x in self.exclude_path_markers) + "]",
            "volatile_sources = [" + ", ".join(q(x) for x in self.volatile_sources) + "]",
            f"estate_records_dir = {q(self.estate_records_dir)}",
            f"estate_root_public_hex = {q(self.estate_root_public_hex)}",
            f"estate_intermediate_public_hex = {q(self.estate_intermediate_public_hex)}",
            f"estate_org_public_hex = {q(self.estate_org_public_hex)}",
            "capture_keep_out = [" + ", ".join(q(x) for x in self.capture_keep_out) + "]",
            f"retired_marker_scope = {q(self.retired_marker_scope)}",
            f"banner_retirement = {str(self.banner_retirement).lower()}",
            f"keyword_supersede_penalty = {float(self.keyword_supersede_penalty)}",
            f"successor_pull_in = {str(self.successor_pull_in).lower()}",
            f"force_priority_only = {str(self.force_priority_only).lower()}",
            f"disclosure_default = {q(self.disclosure_default)}",
            f"arweave_enabled = {str(self.arweave_enabled).lower()}",
            f"arweave_transport = {q(self.arweave_transport)}",
            f"arweave_wallet_path = {q(self.arweave_wallet_path)}",
            f"arweave_gateway = {q(self.arweave_gateway)}",
            f"turbo_endpoint = {q(self.turbo_endpoint)}",
            f"arweave_float_min_ar = {float(self.arweave_float_min_ar)}",
            f"arweave_float_alert_cmd = {q(self.arweave_float_alert_cmd)}",
            f"archive_namespace = {q(self.archive_namespace)}",
            f"index_captured_snapshots = {str(self.index_captured_snapshots).lower()}",
            f"captured_snapshots_root = {q(self.captured_snapshots_root)}",
            f"recall_preview_chars = {int(self.recall_preview_chars)}",
            f"db_path = {q(self.db_path)}",
            "sources = [",
        ]
        for s in self.sources:
            if s in getattr(self, "implicit_sources", ()):
                continue   # engine-added at load (the captures root): never persisted as an operator source
            lines.append(f"  {q(s)},")
        lines.append("]")
        CONFIG_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
        try:
            CONFIG_PATH.chmod(0o600)
        except OSError as e:
            print(f"[lbrain] WARNING: could not chmod 600 {CONFIG_PATH} ({e}).", file=sys.stderr)
        # The secret never goes into the (potentially world-readable) config above.
        # Persist it to ~/.lbrain/env (chmod 600); _load_env_file() reads it at import.
        if self.openai_api_key:
            _write_env_var("OPENAI_API_KEY", self.openai_api_key)
        if self.gemini_api_key:
            _write_env_var("GEMINI_API_KEY", self.gemini_api_key)
