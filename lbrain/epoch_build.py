"""Atomic epoch BUILD — orchestrate build → validate → swap (design v1.4, increment 2).

The only write path into an epoch-enabled brain. Builds a complete candidate in a
staging home (LOCAL scratch when the brain home is on a slow-random-write mount —
the staged-local recovery of 2026-08-31, institutionalized), runs the import/embed
pipeline against it via the installed CLI (same code, subprocess-isolated so the
caller's module-global config paths never cross-wire), validates with gate v2, then
publishes a CHECKPOINTED SINGLE FILE via VACUUM INTO on the destination filesystem
and repoints CURRENT.

Gate v2 (panel + CSO, every check is a named incident):
  integrity_check           — structural (Lucene CheckIndex analog)
  deletion manifest         — mass-absence must NOT count as deletion (CSO v1.4
                              amendment: vanished/empty roots refuse without a
                              ledgered --confirm-source-removed; /mnt/* roots are
                              checked against /proc/mounts before absence is believed)
  embedded == chunks        — necessary, never sufficient…
  norm floor + NaN + dim    — …because zero-vector returns as "the right number of
                              zeros" (Grok G3)
  vector self-match ≈ 0     — the vector space answers about itself (vendor3)
  FTS count + token probe   — the keyword path serves (CSO D4; his phase-1 false
                              RED was an FTS-empty brain that looked structurally fine)
  identity carry-forward    — byte-identical, or refuse
  free disk ≥ candidate     — GOV.UK preflight
"""

from __future__ import annotations

import hashlib
import json
import math
import sys
import os
import re
import shutil
import socket
import sqlite3
import struct
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from .epoch import (
    BuilderBusy,
    BuilderLock,
    EpochError,
    LockLost,
    _boot_id,
    current_epoch_id,
    debris_line,
    epoch_db,
    epoch_dir,
    epochs_root,
    failed_dir,
    new_epoch_id,
    publish,
    resolve_db_path,
    stamp_staging_owner,
    unstamped_staging_count,
)
from .index import discover, is_excluded_path, source_root_present

# gate v2 source-collapse floor: a candidate keeping fewer than this fraction of a root's expected docs
# (prior epoch minus intended exclusions) is refused. Same 50% line as the prune guards.
SOURCE_COLLAPSE_FLOOR = 0.5
# 2026-11-17 (CSO condition 2): a root declared volatile (drainable, e.g. an inbox) may hold at most this share
# of the prior epoch's documents; the CCO's inbox was 13 of ~3,400 (0.4%). 5% is twelve times that.
VOLATILE_MAX_SHARE = 0.05


# ---------- helpers ----------

# Progress-driven lock heartbeats during the long in-process sqlite phases (CSO Q3 on #93).
# sqlite calls the progress handler every PROGRESS_OPCODES virtual-machine instructions of a
# statement that is actually executing, so a statement that hangs (a stalled write on 9p, a
# deadlock) stops calling it and the heartbeat stops with it. A heartbeat THREAD was ruled
# out: it keeps beating while the main thread hangs. The handler writes the lock meta at
# most once per PROGRESS_BEAT_EVERY seconds.
PROGRESS_BEAT_EVERY = 5.0
PROGRESS_OPCODES = 10_000


@contextmanager
def _heartbeat_while(con: sqlite3.Connection, lock, phase: str, report: dict, *,
                     every: float | None = None, opcodes: int | None = None,
                     clock=time.monotonic):
    """Keep `lock` alive while statements run on `con`, driven by sqlite progress.

    The handler never raises into sqlite. Its only non-zero return (which makes sqlite
    abort the statement with "interrupted") is on LockLost: a builder that lost its lock
    stops its VACUUM or integrity check at once, and the LockLost is re-raised here in
    place of sqlite's OperationalError. Any other failure to write the heartbeat is
    counted in report["progress_heartbeats"][phase + "_errors"] and the statement goes on
    (the pre-publish ownership check still stands behind it). Beats are counted in
    report["progress_heartbeats"][phase]."""
    every = PROGRESS_BEAT_EVERY if every is None else float(every)
    beats = report.setdefault("progress_heartbeats", {})
    beats.setdefault(phase, 0)
    lost: list = []
    last: list = [None]

    def _beat() -> int:
        try:
            now = clock()
            if last[0] is not None and now - last[0] < every:
                return 0
            last[0] = now
            lock.heartbeat()
            beats[phase] += 1
            return 0
        except LockLost as e:
            lost.append(e)
            return 1  # abort: the lock is not ours any more
        except Exception:
            beats[phase + "_errors"] = beats.get(phase + "_errors", 0) + 1
            return 0

    con.set_progress_handler(_beat, PROGRESS_OPCODES if opcodes is None else int(opcodes))
    try:
        yield
    except sqlite3.OperationalError:
        if lost:
            raise lost[0]
        raise
    finally:
        try:
            con.set_progress_handler(None, 0)
        except Exception:
            pass
    if lost:
        raise lost[0]


def _is_slow_home(home: Path) -> bool:
    """DrvFs heuristic: /mnt/* per-row SQLite writes hang (measured >10min vs 59s)."""
    return str(home).startswith("/mnt/")


def _mount_present(src: str) -> bool:
    """For /mnt/<x> sources: believe absence only after /proc/mounts confirms the
    mount is there (CSO v1.4: an unmounted 9p bridge presents as mass deletion)."""
    if not src.startswith("/mnt/"):
        return True
    parts = src.split("/")
    mnt = "/".join(parts[:3])  # /mnt/c
    try:
        with open("/proc/mounts", encoding="utf-8") as f:
            return any(line.split()[1] == mnt for line in f if len(line.split()) > 1)
    except OSError:
        return True  # cannot read /proc — do not invent a failure


def _sqlite_snapshot(src_db: Path, dst_db: Path) -> None:
    """Byte-consistent live copy via the backup API — NEVER a file cp (howtocorrupt
    §1.2/§1.4) and NEVER a hardlink (CSO D1: a hardlinked delta base mutates the
    retained rollback target in place)."""
    src = sqlite3.connect(str(src_db))
    dst = sqlite3.connect(str(dst_db))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def _connect_vec(db_path: Path) -> sqlite3.Connection:
    import sqlite_vec
    con = sqlite3.connect(str(db_path))
    con.row_factory = sqlite3.Row
    con.enable_load_extension(True)
    sqlite_vec.load(con)
    con.enable_load_extension(False)
    return con


def _root_matcher(sources: list[str]):
    """Longest-prefix mapping from a doc's abs_path to the CONFIGURED spelling of the source that
    holds it, judged on REAL paths both sides (2026-10-30). Compared as bytes, a row stored through a
    symlinked spelling fell outside every configured prefix: the publish line summed these per-root
    inventories and said `docs: 871` while the table held 992. Keys stay the configured spelling
    (the watermark digests and the deletion manifest are keyed by what config.toml says); matching
    uses store._norm_path, the same rule the reachability guard applies."""
    from .store import _norm_path
    roots = sorted(((str(Path(s)), _norm_path(s)) for s in sources), key=lambda t: len(t[1]), reverse=True)

    def match(ap: str) -> str | None:
        apn = _norm_path(ap)
        for key, rn in roots:
            if apn == rn or apn.startswith(rn.rstrip("/") + "/"):
                return key
        return None
    return match


def _inventory(db_path: Path, sources: list[str]) -> dict[str, dict[str, str]]:
    """{source_root: {rel_path: doc_hash}} — docs mapped to their configured source
    by longest-prefix match on the REAL abs_path (see _root_matcher)."""
    match = _root_matcher(sources)
    inv: dict[str, dict[str, str]] = {str(Path(s)): {} for s in sources}
    con = sqlite3.connect(str(db_path))
    con.row_factory = sqlite3.Row
    try:
        for r in con.execute("SELECT rel_path, abs_path, doc_hash FROM docs"):
            root = match(r["abs_path"])
            if root is not None:
                inv[root][r["rel_path"]] = r["doc_hash"]
    finally:
        con.close()
    return inv


def _inventory_abs(db_path: Path, sources: list[str]) -> dict[str, list[str]]:
    """{source_root: [abs_path, ...]}: the same longest-prefix mapping as `_inventory`, keeping each doc's STORED
    abs_path. A path is never rebuilt from root + rel_path (CSO PR #80 D1, 2026-10-16: in live epochs rel_path
    sometimes already carries the root's basename, 452 docs across five homes, so `root / rel` names a file
    that is not the doc and a marker anchored across the root boundary misses)."""
    match = _root_matcher(sources)
    inv: dict[str, list[str]] = {str(Path(s)): [] for s in sources}
    con = sqlite3.connect(str(db_path))
    try:
        for (ap,) in con.execute("SELECT abs_path FROM docs"):
            root = match(ap)
            if root is not None:
                inv[root].append(ap)
    finally:
        con.close()
    return inv


def _unscanned_count(db_path: Path, sources: list[str]) -> int:
    """How many indexed docs lie under NO configured source root (A-576).

    These are served to every query, but `epoch build` walks `sources`, so their
    content can never be refreshed and their staleness can never be detected.
    `index_currency.survey()` already names this class UNREACHABLE; this records
    the same fact INTO the epoch at build time, so the serving contract can
    report measured coverage instead of a configuration flag.

    Uses store._under_roots deliberately: on a case-insensitive filesystem a root
    spelled in different case is the same directory, and a byte comparison would
    call a reachable doc unreachable.
    """
    from .store import _norm_path, _under_roots
    roots = [_norm_path(s) for s in sources]
    con = sqlite3.connect(str(db_path))
    try:
        return sum(1 for (ap,) in con.execute("SELECT abs_path FROM docs")
                   if not _under_roots(ap, roots))
    finally:
        con.close()


def _source_digest(docs: dict[str, str]) -> str:
    """Content digest of one source's inventory — (rel_path, doc_hash) lines,
    sorted. Deliberately mtime-free (rescope rule 5)."""
    body = "\n".join(f"{k}\t{v}" for k, v in sorted(docs.items()))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _run_cli(args: list[str], staging_home: Path, lbrain_bin: str,
             lock=None, hb_interval: float = 10.0, extra_env: dict | None = None) -> str:
    """Run a pipeline stage in the staging home, HEARTBEATING the builder lock
    while it runs (CSO R1: a real embed runs minutes; heartbeating only between
    stages let a live builder go stale mid-stage and be seized). A LockLost from
    the heartbeat propagates and aborts the build — the R1b-correct outcome."""
    env = dict(os.environ)
    env["LBRAIN_HOME"] = str(staging_home)
    env.update(extra_env or {})
    proc = subprocess.Popen([lbrain_bin, *args], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    last_hb = time.monotonic()
    try:
        while True:
            try:
                out, err = proc.communicate(timeout=1.0)
                break
            except subprocess.TimeoutExpired:
                if lock is not None and time.monotonic() - last_hb >= hb_interval:
                    lock.heartbeat()  # LockLost aborts — never build without the lock
                    last_hb = time.monotonic()
    except BaseException:
        proc.kill()
        proc.communicate()
        raise
    if proc.returncode != 0:
        both = out + "\n" + err
        # Surface the failure line itself. A plain tail of the last 2,000 chars was filled by harmless parse
        # warnings on large corpora and cut off the real error (fortify step 14, 2026-10-16: a prune refusal
        # was invisible behind frontmatter warnings). Failure-marked lines first, then the tail.
        key = [l for l in both.splitlines() if l.lstrip().startswith(("✗", "Error", "error:", "Traceback"))
               or "refusing" in l]
        tail = ("\n".join(key[-20:]) + "\n--- tail ---\n" if key else "") + both[-1500:]
        raise EpochError(f"`lbrain {' '.join(args)}` failed in staging (rc {proc.returncode}):\n{tail}")
    return out


def _purge_source(db_path: Path, src_root: str, embedding_dim: int) -> int:
    """Remove every doc under a CONFIRMED-removed source root, full cascade."""
    from .store import Store, _norm_path, _under_roots

    store = Store(Path(db_path), embedding_dim=embedding_dim)
    try:
        roots = [_norm_path(src_root)]   # judged on real paths, like every other root test (2026-10-30)
        rels = [r["rel_path"] for r in store.db.execute(
            "SELECT rel_path, abs_path FROM docs")
            if _under_roots(r["abs_path"], roots)]
        with store.transaction():
            for rel in rels:
                store.delete_doc_chunks(rel)
                store.db.execute("DELETE FROM wikilinks WHERE src_path = ?", (rel,))
                store.db.execute("DELETE FROM supersessions WHERE src_path = ?", (rel,))
                store.db.execute("DELETE FROM claim_spans WHERE src_path = ?", (rel,))
                store.db.execute("DELETE FROM docs WHERE rel_path = ?", (rel,))
        return len(rels)
    finally:
        store.close()


# ---------- gate v2 ----------

def _rebase_sources(db_path: Path, pairs: list[tuple[str, str]]) -> dict[str, list[int]]:
    """`--rebase-source OLD=NEW`: rewrite stored absolute paths by exact prefix in the STAGING snapshot, one
    transaction, before the import. Identity (rel_path) never changes, so the import finds every row by its
    new abs_path and nothing is re-keyed or re-imported (a renamed root otherwise collides: the old file still
    exists, so resolve_rel_path disambiguates every doc as `<src_name>/<rel_path>`). Path fields only:
    docs.abs_path and the metadata path-alias list; document text that quotes a path is content, untouched."""
    from .store import PATH_ALIASES_KEY
    counts: dict[str, list[int]] = {}
    con = sqlite3.connect(str(db_path))
    try:
        with con:
            for old, new in pairs:
                n = con.execute("UPDATE docs SET abs_path = ? || substr(abs_path, ?) WHERE abs_path = ? OR "
                                "substr(abs_path, 1, ?) = ?", (new, len(old) + 1, old, len(old) + 1, old + "/")).rowcount
                m = 0
                for rel, meta in con.execute("SELECT rel_path, metadata FROM docs WHERE instr(metadata, ?) > 0",
                                             (old,)).fetchall():
                    d = json.loads(meta or "{}")
                    al = d.get(PATH_ALIASES_KEY)
                    if not isinstance(al, list):
                        continue
                    na = [new + a[len(old):] if isinstance(a, str) and (a == old or a.startswith(old + "/")) else a
                          for a in al]
                    if na != al:
                        d[PATH_ALIASES_KEY] = na
                        con.execute("UPDATE docs SET metadata = ? WHERE rel_path = ?", (json.dumps(d), rel))
                        m += 1
                counts[old] = [n, m]
    finally:
        con.close()
    return counts


def validate_candidate(
    db_path: Path,
    *,
    embedding_dim: int,
    sources: list[str],
    prior_inv: dict[str, dict[str, str]],
    confirmed_removed: set[str],
    prior_abs: dict[str, list[str]] | None = None,
    volatile: frozenset[str] | set[str] = frozenset(),
    hollow_exempt: frozenset[str] | set[str] = frozenset(),
) -> list[str]:
    """Every failure is a string naming what refused and why. Empty list = pass.

    `volatile` (2026-11-17, CSO conditions 11:02Z): roots the config declares drainable (an inbox). The hollow-root
    and source-collapse checks SKIP them with a note, but (1) a volatile root may not hold more than
    VOLATILE_MAX_SHARE of the prior epoch's documents (an exemption that could hide a real collapse is refused),
    (2) every configured source may not be volatile, and (3) per-root checks on the other roots are untouched:
    they never counted a volatile root's documents in the first place. The caller passes the set; this function
    reads no config (Config.load() has a global side effect on the exclude markers, which broke two tests when the
    first draft called it here)."""
    failures: list[str] = []
    volatile = {str(Path(v)) for v in volatile}
    if volatile:
        if volatile >= {str(Path(s)) for s in sources}:
            failures.append("volatile_sources: every configured source is listed volatile — the guards would guard "
                            "nothing; refuse (list only the drainable roots, an inbox)")
        total_prior = sum(len(d) for d in prior_inv.values())
        for v in volatile:
            held = len(prior_inv.get(v, {}))
            if total_prior and held > VOLATILE_MAX_SHARE * total_prior:
                failures.append(f"volatile_sources: {v} held {held} of {total_prior} prior docs "
                                f"({held / total_prior:.1%}), above the {VOLATILE_MAX_SHARE:.0%} share a volatile root may "
                                "have; an exemption that large could hide a real collapse; refuse")
    con = _connect_vec(db_path)
    try:
        ok = con.execute("PRAGMA integrity_check").fetchone()[0]
        if ok != "ok":
            failures.append(f"integrity_check: {ok!r}")

        docs = con.execute("SELECT COUNT(*) c FROM docs").fetchone()["c"]
        chunks = con.execute("SELECT COUNT(*) c FROM chunks").fetchone()["c"]
        vecs = con.execute("SELECT COUNT(*) c FROM vec_chunks").fetchone()["c"]
        if chunks < 1:
            failures.append(f"chunks: {chunks} (< 1)")
        if vecs != chunks:
            failures.append(f"embedded {vecs} != chunks {chunks}")

        # -- deletion manifest (CSO v1.4 amendment) --
        # Judged against the FILESYSTEM, not db diffs: a delta base can quietly
        # retain a vanished root's docs (prune's own mount-gone guard skips them),
        # which would make a db-diff check read "no deletions" while the corpus is
        # gone — mass-absence hidden by its own safety net. The test that found
        # this: test_vanished_source_root_refuses_without_confirmation.
        _volatile = volatile
        for src in (str(Path(s)) for s in sources):
            # --confirm-source-removed asserts a root
            # was REMOVED. Naming a root that is still PRESENT is refused:
            # a present root was not removed, and a hollow one is a different
            # state that no flag word covers.
            if src in confirmed_removed and source_root_present(src):
                failures.append(
                    f"deletion-manifest: --confirm-source-removed names source root {src}, "
                    "but that root is PRESENT on disk — refuse. The flag is for a root that "
                    "was removed on purpose; a present root was not removed. Check the mount, "
                    "the path and the permissions, or remove it from sources if it should no "
                    "longer be a source")
                continue
            # a configured root that exists but enumerates EMPTY is a
            # hollow root on ANY build, including the first — with no prior
            # epoch the checks below never ran and the build published zero
            # docs from it in silence. Volatile (drainable) roots are exempt.
            if (src not in confirmed_removed and src not in volatile
                    and src not in {str(Path(x)) for x in hollow_exempt}
                    and source_root_present(src) and not discover([Path(src)])):
                _prior = prior_inv.get(src, {})
                failures.append(
                    f"deletion-manifest: source root {src} enumerated EMPTY while "
                    + (f"the prior epoch held {len(_prior)} docs (decoy/hollow root)"
                       if _prior else "this build would publish 0 docs from it")
                    + " \u2014 refuse. The folder EXISTS but holds no indexable file: "
                    "check the mount, the path and the permissions first. If the root is "
                    "empty on purpose, remove it from sources")
                continue
            prior_docs = prior_inv.get(src, {})
            if not prior_docs or src in confirmed_removed:
                continue
            if not _mount_present(src):
                failures.append(
                    f"deletion-manifest: source {src} sits on a mount ABSENT from "
                    "/proc/mounts — an unmounted bridge is not a deletion")
            elif not source_root_present(src):
                failures.append(
                    f"deletion-manifest: source root {src} VANISHED while the prior epoch "
                    f"held {len(prior_docs)} docs — refuse; pass --confirm-source-removed "
                    "to assert intent")
            elif not discover([Path(src)]) and src in _volatile:
                import sys as _sys
                print(f"  note: root {src} enumerated empty; volatile (config volatile_sources), an inbox drains: not a hollow root", file=_sys.stderr)
            elif not discover([Path(src)]):
                failures.append(
                    f"deletion-manifest: source root {src} enumerated EMPTY while the prior "
                    f"epoch held {len(prior_docs)} docs (decoy/hollow root) — refuse. The folder EXISTS "
                    "but holds no indexable file: check the mount, the path and the permissions first. "
                    "If the root is empty on purpose, remove it from sources")

        # -- source collapse: the candidate against the PRIOR EPOCH, per source root (2026-10-16) --
        # CCO-REFRESH-20261016T111454: a wake build produced a candidate with 0 docs while every source root
        # was present and populated on disk; the deletion manifest above passed (it asks "is the root still
        # there", and it was) and only `chunks < 1` caught it. A PARTIAL collapse (a root that lost most of its
        # docs in the scan) would have published. This compares what the candidate holds per root with what
        # the prior epoch held there, net of docs the operator's exclude markers now remove on purpose (CCO
        # review 122655Z: an intended delist, a first build, a confirmed removal are not failures).
        # Exclusion is judged on each prior doc's STORED abs_path (`prior_abs`), never on a path rebuilt from
        # root + rel_path (CSO D1). FAIL CLOSED without `prior_abs`: the check still runs, counting EVERY prior doc as
        # expected (no exclusion credit), so a caller that omits it can get a conservative refusal, never a silent
        # pass (CSO probe P3 on the first fix, 2026-10-16). `build()` always supplies it.
        # Known limit (CSO P2): a root RENAMED in config maps its prior docs to no current root, so neither this
        # check nor the deletion manifest sees them go; the renamed-to root is judged as a first build.
        # Counted as DISTINCT REAL PATHS, not rows (2026-10-30): a prior epoch that carried spelling twins
        # (one row per symlinked spelling of the same file) would otherwise expect twice the files the root
        # holds, and the very build that collapses the twins would read as a collapse of the root.
        from .store import _norm_path as _real
        cand_inv = _inventory_abs(db_path, sources)
        for src in (str(Path(s)) for s in sources):
            if src in confirmed_removed:
                continue  # removal asserted
            if src in _volatile:
                # 2026-11-17: a drainable root (an inbox) is expected to empty; its fall is not a scan failure.
                import sys as _sys
                print(f"  note: source-collapse check skipped for volatile root {src} (config volatile_sources)", file=_sys.stderr)
                continue
            if prior_abs is not None:
                prior_n = len({_real(ap) for ap in prior_abs.get(src, [])})
                expected_n = len({_real(ap) for ap in prior_abs.get(src, []) if not is_excluded_path(Path(ap))})
            else:
                prior_n = expected_n = len(prior_inv.get(src, {}))
            if not prior_n or not expected_n:
                continue  # first build of this root, or every prior doc now excluded (an intended delist)
            kept = len({_real(ap) for ap in cand_inv.get(src, [])})
            if kept < SOURCE_COLLAPSE_FLOOR * expected_n:
                failures.append(
                    f"source-collapse: {src}: candidate holds {kept} docs vs {expected_n} expected from the "
                    f"prior epoch ({prior_n - expected_n} more now excluded by markers) — a scan that lost most "
                    "of a root is not a deletion; refuse. The root is still there: look for a failed scan "
                    "(mount, permissions, an exclude marker) before anything else")

        # -- vector sanity (Grok G3: the right number of zeros) --
        # FULL scan, not first-32 (CSO R4: the realistic embed-failure shape is
        # TAIL-shaped — rows insert in order and failures hit the end; a prefix
        # sample is blind to exactly the incident it exists to catch). At our
        # scale the full pass is cheap; correctness beats a millisecond.
        if vecs:
            stored_dim = None
            bad_norm = nan = scanned = 0
            first = None
            for r in con.execute("SELECT rowid, embedding FROM vec_chunks"):
                blob = r["embedding"]
                n = len(blob) // 4
                stored_dim = stored_dim or n
                v = struct.unpack(f"{n}f", blob)
                scanned += 1
                if any(x != x for x in v):
                    nan += 1
                if math.sqrt(sum(x * x for x in v)) < 1e-6:
                    bad_norm += 1
                if first is None:
                    first = (r["rowid"], blob)
            dim_ok = stored_dim == embedding_dim
            if not dim_ok:
                failures.append(f"vector dim {stored_dim} != configured {embedding_dim}")
            if nan:
                failures.append(f"{nan}/{scanned} vectors contain NaN")
            if bad_norm:
                failures.append(f"{bad_norm}/{scanned} vectors have ~zero norm")
            # self-match: the space must answer about itself with distance ≈ 0
            if first is not None and dim_ok and not bad_norm:
                rowid, blob = first
                try:
                    hit = con.execute(
                        "SELECT rowid, distance FROM vec_chunks WHERE embedding MATCH ? AND k = 1",
                        (blob,)).fetchone()
                except sqlite3.OperationalError:
                    hit = con.execute(
                        "SELECT rowid, distance FROM vec_chunks WHERE embedding MATCH ? "
                        "ORDER BY distance LIMIT 1", (blob,)).fetchone()
                if hit is None or hit["rowid"] != rowid or hit["distance"] > 1e-3:
                    failures.append(
                        f"vector self-match failed (got rowid {hit['rowid'] if hit else None}, "
                        f"distance {hit['distance'] if hit else 'n/a'})")

        # -- the keyword path serves (CSO D4) --
        fts = con.execute("SELECT COUNT(*) c FROM fts_chunks").fetchone()["c"]
        if fts != chunks:
            failures.append(f"fts rows {fts} != chunks {chunks}")
        if chunks:
            row = con.execute("SELECT rel_path, text FROM chunks LIMIT 1").fetchone()
            token = next((w for w in re.findall(r"[A-Za-z]{4,}", row["text"] or "")), None)
            if token:
                got = {r["rel_path"] for r in con.execute(
                    "SELECT rel_path FROM fts_chunks WHERE fts_chunks MATCH ? LIMIT 25",
                    (f'"{token}"',))}
                # CSO R3: "something returned" passes scrambled text↔doc bindings.
                # The probe asserts the DOC we took the token from is among the hits
                # (panel rule: golden queries with ASSERTED ids, not heartbeats).
                if row["rel_path"] not in got:
                    failures.append(
                        f"fts token probe {token!r} did not return its own doc "
                        f"{row['rel_path']!r} (got {sorted(got)[:3]}) — bindings suspect")
    finally:
        con.close()
    return failures


# ---------- the build ----------


def _retain_failed(staging: Path, fdir: Path) -> None:
    """Keep a refused candidate as forensics WITHOUT its wrapped archive keys (CSO P-C, 2026-09-16: a post-sweep
    staging holds ciphertext + keys together; `.failed/` is never pruned and never shredded, so keys must not land there)."""
    shutil.copytree(staging, fdir, dirs_exist_ok=True, ignore=shutil.ignore_patterns("keys"))
    k = fdir / "keys"
    if k.exists():
        shutil.rmtree(k, ignore_errors=True)


def _has_archives(db_path: Path) -> bool:
    import sqlite3
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            return bool(con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='archives'").fetchone())
        finally:
            con.close()
    except sqlite3.Error:
        return False


def _carry_archive_index(prior_db: Path, staging_db: Path) -> int:
    """Copy the Tier-2 archive index (archives rows, their FTS rows and vectors) from the prior epoch into a full-build
    candidate. Returns rows carried (0 when the prior has no archive tables). Content-addressed rows: INSERT OR IGNORE."""
    import sqlite3
    # CSO X2: a prior WITHOUT archive tables carries 0 (stated); a prior whose archive index cannot be READ aborts the
    # build -- a lost index must never look like an empty one. CSO X3/X4: the width comes from the prior's own DDL
    # and every embedded row's vector must read back, or the carry aborts; no default width, no silent drop.
    width = _archive_vec_width(prior_db)
    pc = _connect_vec(prior_db); pc.row_factory = sqlite3.Row
    try:
        has = pc.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='archives'").fetchone()
        if not has:
            return 0
        rows = [dict(r) for r in pc.execute("SELECT * FROM archives")]
        vecs = {r[0]: r[1] for r in pc.execute("SELECT rowid, embedding FROM vec_archives")} if width else {}
    except Exception as e:
        raise EpochError(f"prior archive index unreadable ({type(e).__name__}: {str(e)[:160]}); refusing to publish a candidate without it")
    finally:
        pc.close()
    if not rows:
        return 0
    embedded_ids = {r["archive_id"] for r in rows if r.get("embedded") and not r.get("shredded")}
    missing_vecs = sorted(embedded_ids - set(vecs))
    if missing_vecs:
        raise EpochError(f"prior archive index: {len(missing_vecs)} embedded row(s) have no vector in vec_archives ({missing_vecs[:5]}); refusing a carry that would lose them")
    if vecs and width and any(len(b) != width * 4 for b in vecs.values()):
        raise EpochError(f"prior archive index: vector bytes do not match the declared width {width}; refusing the carry")
    con = _connect_vec(staging_db); con.row_factory = sqlite3.Row
    try:
        from .archive.storage import ArchiveStore
        if not width:
            raise EpochError("prior archive index has rows but no vec_archives DDL width; refusing to guess a width")
        st = ArchiveStore(con, width); st.ensure_schema()
        n = 0
        for r in rows:
            cols = ", ".join(r.keys()); ph = ", ".join("?" for _ in r)
            con.execute(f"INSERT OR IGNORE INTO archives ({cols}) VALUES ({ph})", tuple(r.values()))
            aid = r["archive_id"]
            if not r.get("shredded"):
                con.execute("DELETE FROM fts_archives WHERE rowid = ?", (aid,))
                con.execute("INSERT INTO fts_archives (rowid, snapshot, title, txid) VALUES (?, ?, ?, ?)", (aid, r.get("snapshot") or "", r.get("title") or "", r.get("txid") or ""))
                if aid in vecs:
                    con.execute("DELETE FROM vec_archives WHERE rowid = ?", (aid,))
                    con.execute("INSERT INTO vec_archives (rowid, embedding) VALUES (?, ?)", (aid, vecs[aid]))
            n += 1
        # chunked archive vectors (2026-10-17): carried like the rows above, same integrity rule (every chunk row's
        # vector reads back at the declared width, or the carry aborts; no silent drop). Absent in the prior: 0.
        pc2 = _connect_vec(prior_db); pc2.row_factory = sqlite3.Row
        try:
            has_c = {r[0] for r in pc2.execute("SELECT name FROM sqlite_master WHERE name IN ('archive_chunks','vec_archive_chunks')")}
            crow = [dict(r) for r in pc2.execute("SELECT * FROM archive_chunks")] if has_c == {"archive_chunks", "vec_archive_chunks"} else []
            cvec = {r[0]: r[1] for r in pc2.execute("SELECT rowid, embedding FROM vec_archive_chunks")} if crow else {}
        except Exception as e:
            raise EpochError(f"prior archive chunk index unreadable ({type(e).__name__}: {str(e)[:160]}); refusing to publish a candidate without it")
        finally:
            pc2.close()
        shredded_ids = {r["archive_id"] for r in rows if r.get("shredded")}
        crow = [r for r in crow if r["archive_id"] not in shredded_ids]   # never carry a shredded archive's text (D1),
        if crow:                                                          # and filter BEFORE judging vectors (CSO 0419Z #4)
            missing = sorted({r["chunk_id"] for r in crow} - set(cvec))
            if missing:
                raise EpochError(f"prior archive chunk index: {len(missing)} chunk row(s) have no vector ({missing[:5]}); refusing a carry that would lose them")
            if any(len(b) != width * 4 for b in cvec.values()):
                raise EpochError(f"prior archive chunk index: vector bytes do not match the width {width}; refusing the carry")
            st._ensure_chunk_schema()
            for r in crow:
                con.execute("INSERT OR IGNORE INTO archive_chunks (chunk_id, archive_id, ord, text) VALUES (?, ?, ?, ?)",
                            (r["chunk_id"], r["archive_id"], r["ord"], r["text"]))
                con.execute("DELETE FROM vec_archive_chunks WHERE rowid = ?", (r["chunk_id"],))
                con.execute("INSERT INTO vec_archive_chunks (rowid, embedding) VALUES (?, ?)", (r["chunk_id"], cvec[r["chunk_id"]]))
        con.commit(); return n
    finally:
        con.close()


def _archive_vec_width(db: Path) -> int | None:
    """The declared width of vec_archives in a db, from its own DDL (`float[N]`); None when the table is absent."""
    import sqlite3
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        row = con.execute("SELECT sql FROM sqlite_master WHERE name='vec_archives'").fetchone()
    finally:
        con.close()
    if not row or not row[0]:
        return None
    m = re.search(r"float\[(\d+)\]", row[0])
    return int(m.group(1)) if m else None


def _shred_in_candidate(staging_db: Path, txid: str, dim: int) -> None:
    """Mark a keyless archive row shredded in the CANDIDATE db (never the published one): its ciphertext cannot be
    decrypted, so the index must stop presenting it and the capture must not skip its payload as already archived.
    `dim` is the configured embedding width (CSO X5: a width-0 vec0 table cannot be created; a --full candidate has
    no archive tables until this creates them at the real width)."""
    if not staging_db.exists():
        return
    import sqlite3
    if not isinstance(dim, int) or dim <= 0:
        raise EpochError(f"candidate shred: embedding width {dim!r} is not a positive integer; refusing to create a vec table of that width")
    con = _connect_vec(staging_db); con.row_factory = sqlite3.Row   # the archive tables need sqlite-vec loaded
    try:
        from .archive.storage import ArchiveStore
        st = ArchiveStore(con, dim); st.ensure_schema()
        if st.get_archive(txid) is not None:
            st.mark_archive_shredded(txid, purge_snapshot=True)
        con.commit()
    finally:
        con.close()


def _captures_root(home: Path, cfg) -> Path | None:
    """The same reading as `lbrain shred` (archive.captured.captures_root_for): ``config.resolve_captures_root``."""
    from .config import resolve_captures_root
    return resolve_captures_root(Path(home), getattr(cfg, "captured_snapshots_root", "") or "")


def _drop_missing_captured(db_path: Path, root: Path, embedding_dim: int,
                           removed_names: set[str] | frozenset = frozenset()) -> list[tuple[str, str]]:
    """Remove from the candidate every captured-session row under ``root`` whose document file no longer exists
    BECAUSE OF A DELIBERATE ACT: its txid is tombstoned (`lbrain shred` unlinked the twin), or the build's own writer
    removed that file this build (``removed_names``). Full cascade. Returns (rel_path, abs_path) per row dropped. A
    document that vanished for any other reason is NOT dropped here: the import and the gates judge it as usual."""
    from .store import Store, _norm_path, _under_roots

    if not Path(db_path).exists():
        return []
    from .archive.captured import is_tombstoned
    store = Store(Path(db_path), embedding_dim=embedding_dim)
    try:
        roots = [_norm_path(str(root))]
        rows = []
        for r in store.db.execute("SELECT rel_path, abs_path, metadata FROM docs"):
            if not _under_roots(r["abs_path"], roots) or os.path.exists(r["abs_path"]):
                continue
            try:
                txid = str(json.loads(r["metadata"] or "{}").get("txid") or "")
            except Exception:
                txid = ""
            if Path(r["abs_path"]).name in removed_names or is_tombstoned(Path(root), txid):
                rows.append((r["rel_path"], r["abs_path"]))
        rels = [rel for rel, _ in rows]
        with store.transaction():
            for rel in rels:
                store.delete_doc_chunks(rel)
                store.db.execute("DELETE FROM wikilinks WHERE src_path = ?", (rel,))
                store.db.execute("DELETE FROM supersessions WHERE src_path = ?", (rel,))
                store.db.execute("DELETE FROM claim_spans WHERE src_path = ?", (rel,))
                store.db.execute("DELETE FROM docs WHERE rel_path = ?", (rel,))
        return rows
    finally:
        store.close()


def _captured_docs(home: Path, cfg, db: Path, report: dict, *, phase: str, remove: bool,
                   plan: list[dict] | None = None, immutable: bool = False,
                   backfill_without_path: frozenset = frozenset()) -> dict | None:
    """Write the captured-session documents (lbrain.archive.captured). Without the archive extra there are no
    archives to publish: reported, never raised. Any other failure fails the build (staging retained)."""
    try:
        from .archive.captured import write_captured_docs
    except ImportError as e:
        report.setdefault("captured_docs", {})[phase] = {"skipped": f"archive extra unavailable: {e}"}
        return None
    rep = write_captured_docs(home, cfg, db, plan=plan, immutable=immutable, remove=remove,
                              backfill_without_path=backfill_without_path)
    report.setdefault("captured_docs", {})[phase] = rep
    return rep


# ---- a killed sweep keeps what it archived (2026-12-20, K-0725; the fault K-0720 showed) ---------------------------
# A capture archived into a candidate lived only there: its index row in the candidate's database, its ciphertext and
# wrapped key in the candidate's folders. A build killed later in the sweep lost all of it, and the next build archived
# every staged capture again from nothing (on one home six hourly builds in a row were killed at the same point).
# Now each capture is KEPT as soon as it is archived: a carry sidecar beside its spool entry (the index record), then
# its ciphertext into <home>/archive, then its wrapped key into <home>/keys, in that order. The key is the last write,
# so a wrapped key on the home that no published index names always has a carry that names it. The next build checks
# the carry against the entry and the files, and puts the record into its own candidate without archiving again.
# The entry stays STAGED throughout: receipts are still written only after publish, and the carry is removed just
# before its entry's receipt. A carry that fails any check is dropped (its key first, unless the candidate or the
# published index holds that id) and the capture is archived again as before. A carry with no staged entry is dropped
# the same way at the start of the sweep.
_TXID_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
_CARRY_SCHEMA = 2          # 2: the carry names its record's place in a chain; a schema 1 carry is a whole capture
_CARRY_READS = (1, 2)


def _beat(lock, last: list, every: float = 10.0) -> None:
    """Heartbeat the builder lock at most every ``every`` seconds. LockLost propagates: never work without the lock."""
    if lock is None:
        return
    now = time.monotonic()
    if last[0] is None or now - last[0] >= every:
        lock.heartbeat()
        last[0] = now


def _file_txid(path: Path, lock=None) -> str:
    """The local transport's id of a ciphertext file: base64url of the sha256 of its bytes, read in pieces."""
    import base64
    h = hashlib.sha256(); last = [time.monotonic()]
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block); _beat(lock, last)
    return base64.urlsafe_b64encode(h.digest()).rstrip(b"=").decode()


def _copy_whole(src: Path, dst: Path, lock=None) -> None:
    """tmp, fsync, rename: the file at ``dst`` is whole or absent, never a prefix."""
    tmp = dst.with_name(f"{dst.name}.{os.getpid()}.tmp")
    last = [time.monotonic()]
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with open(src, "rb") as fi, os.fdopen(fd, "wb") as fo:
            for block in iter(lambda: fi.read(1 << 20), b""):
                fo.write(block); _beat(lock, last)
            fo.flush(); os.fsync(fo.fileno())
        os.replace(tmp, dst)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _published_names(home: Path, txid: str) -> bool:
    """Does the PUBLISHED epoch's index hold a row with this id (served or shredded)? True also when that cannot be
    read: a key is removed only when both the candidate and the published index are known not to name it (the
    candidate is a copy of the published index today, but a key's life must not rest on that copy; CSO 2026-12-20)."""
    try:
        eid = current_epoch_id(Path(home))
        if eid is None:
            return False                      # nothing is published on this home
        db = Path(home) / "epochs" / eid / "brain.db"
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='archives'").fetchone():
                return False
            return con.execute("SELECT 1 FROM archives WHERE txid = ?", (txid,)).fetchone() is not None
        finally:
            con.close()
    except Exception:
        return True


def _drop_carry(home: Path, cpath: Path, txid: str, indexed: bool) -> None:
    """Discard a carry. Its wrapped key leaves the home FIRST, unless an index row holds that id (then the key belongs
    to that record and is not ours to remove): a key that nothing names would be a record no listing shows and no
    `lbrain shred` can reach. The ciphertext stays (additive; without its key it cannot be read)."""
    if txid and _TXID_RE.match(txid) and not indexed and not _published_names(home, txid):
        from .archive.crypto import Keystore
        kd = Path(home) / "keys"
        if kd.is_dir():
            Keystore(kd).shred(txid)
    try:
        cpath.unlink()
    except FileNotFoundError:
        pass


def _keep_swept(home: Path, staging: Path, meta: Path, m: dict, txid: str, embed_ident: str, lock=None,
                counts: dict | None = None) -> str:
    """Keep one freshly archived capture outside the candidate (carry, ciphertext, key; the key last). Returns "" when
    kept, else the reason it was not: a capture that is not kept is still swept by this build, only not carried to the
    next one. ``counts`` ({"archive", "keys"}) is raised by one per file put on the home. LockLost propagates."""
    counts = counts if counts is not None else {"archive": 0, "keys": 0}
    import base64
    from .spool import carry_path, write_carry
    try:
        if not _TXID_RE.match(txid or ""):
            return "the id is not a transaction id"
        sbin = staging / "archive" / f"{txid}.bin"; skey = staging / "keys" / f"{txid}.key"
        sdb = staging / "brain.db"
        if not (sbin.is_file() and skey.is_file() and sdb.is_file()):
            return "the candidate holds no ciphertext, key or database for it"
        con = _connect_vec(sdb)
        try:
            row = con.execute("SELECT * FROM archives WHERE txid = ? AND shredded = 0", (txid,)).fetchone()
            if row is None:
                return "the candidate has no index row for it"
            if not m.get("sha256") or row["source_hash"] != m.get("sha256"):
                return "the candidate's row is not of this payload"
            aid = row["archive_id"]
            whole = con.execute("SELECT embedding FROM vec_archives WHERE rowid = ?", (aid,)).fetchone() if row["embedded"] else None
            chunks = []
            names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE name IN ('archive_chunks','vec_archive_chunks')")}
            if names == {"archive_chunks", "vec_archive_chunks"}:
                for c in con.execute("SELECT chunk_id, text FROM archive_chunks WHERE archive_id = ? ORDER BY ord", (aid,)).fetchall():
                    v = con.execute("SELECT embedding FROM vec_archive_chunks WHERE rowid = ?", (c["chunk_id"],)).fetchone()
                    if v is None:
                        chunks = []; break     # chunks are carried whole or not at all (the build's reindex makes them)
                    chunks.append([c["text"], base64.b64encode(bytes(v[0])).decode()])
            old = carry_path(meta)
            if old.is_file():   # a carry of an earlier archiving of this entry: its key goes before the new one lands
                try:
                    old_txid = str(json.loads(old.read_text(encoding="utf-8")).get("txid") or "")
                except Exception:
                    old_txid = ""
                if old_txid != txid:
                    known = bool(old_txid) and con.execute("SELECT 1 FROM archives WHERE txid = ?", (old_txid,)).fetchone() is not None
                    _drop_carry(home, old, old_txid, known)
            carry = {"schema": _CARRY_SCHEMA, "txid": txid, "sha256": m["sha256"], "namespace": row["namespace"],
                     "title": row["title"], "snapshot": row["snapshot"], "tags": row["tags"], "n_bytes": row["n_bytes"],
                     "created": row["created"], "transport": row["transport"], "snapshot_txid": row["snapshot_txid"],
                     "kind": row["kind"] or "full", "prev_txid": row["prev_txid"], "result_hash": row["result_hash"],
                     "total_bytes": row["total_bytes"],
                     "embed": embed_ident,
                     "whole": base64.b64encode(bytes(whole[0])).decode() if whole is not None else None,
                     "chunks": chunks, "kept_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        finally:
            con.close()
        write_carry(meta, carry)                                            # 1. the carry names the id
        adir = Path(home) / "archive"; kdir = Path(home) / "keys"
        adir.mkdir(parents=True, exist_ok=True); kdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        hbin = adir / f"{txid}.bin"
        if not (hbin.is_file() and _file_txid(hbin, lock) == txid):
            _copy_whole(sbin, hbin, lock); counts["archive"] += 1           # 2. the ciphertext
        stags = staging / "archive" / f"{txid}.tags.json"
        if stags.is_file() and not (adir / stags.name).exists():
            _copy_whole(stags, adir / stags.name, lock); counts["archive"] += 1
        _copy_whole(skey, kdir / skey.name, lock); counts["keys"] += 1      # 3. the key, last
        return ""
    except LockLost:
        raise
    except Exception as e:
        return f"{type(e).__name__}: {str(e)[:200]}"


def _use_carry(home: Path, staging_db: Path, meta: Path, m: dict, dim: int, embed_ident: str, passphrase: str,
               lock=None) -> tuple[str | None, bool, str]:
    """Put a kept capture's record into the candidate from its carry. Returns (txid, already, why):
    (txid, False, "") the record was inserted; (txid, True, "") the candidate already holds exactly that record;
    (None, False, why) the carry was not used (dropped unless ``why`` says it was left), so the caller archives the
    payload as before; (None, False, "") there is no carry. LockLost propagates."""
    import base64
    from .spool import carry_path
    cp = carry_path(meta)
    if not cp.is_file():
        return None, False, ""
    if not isinstance(dim, int) or dim <= 0 or not Path(staging_db).is_file():
        return None, False, "left in place: no candidate database or no embedding width to check it against"
    from .archive import crypto
    from .archive.storage import ArchiveStore
    try:
        c = json.loads(cp.read_text(encoding="utf-8"))
        if not isinstance(c, dict):
            c = {}
    except Exception:
        c = {}
    txid = str(c.get("txid") or "")
    con = _connect_vec(Path(staging_db))
    try:
        st = ArchiveStore(con, dim)
        same_id = st.get_archive(txid) if _TXID_RE.match(txid) else None

        def drop(why: str) -> tuple[None, bool, str]:
            _drop_carry(home, cp, txid, same_id is not None)
            return None, False, why

        if c.get("schema") not in _CARRY_READS or not _TXID_RE.match(txid):
            return drop("not a carry this engine reads")
        if not m.get("sha256") or c.get("sha256") != m.get("sha256"):
            return drop("it is not of this entry's payload")
        if c.get("embed") != embed_ident:
            return drop("it was made with another embedding model or width")
        live = st.get_archive_by_source(m["sha256"])
        if live is not None and live["txid"] == txid:
            return txid, True, ""            # published already (a kill between publish and the receipt)
        if live is not None:
            return drop("the payload is already archived under another id")
        if same_id is not None:
            return drop("that record was shredded")     # never brought back by a carry
        if c.get("kind") == "delta":     # a delta is only as good as the link before it
            before = st.get_archive(str(c.get("prev_txid") or ""))
            if before is None or before["shredded"]:
                return drop("the link before it is not in the candidate")
        key_env = crypto.Keystore(Path(home) / "keys").get(txid) if (Path(home) / "keys").is_dir() else None
        if key_env is None:
            return drop("its key is not on the home")
        try:
            crypto._unwrap_dek(key_env, passphrase)
        except Exception:
            return drop("its key does not open with this passphrase")
        hbin = Path(home) / "archive" / f"{txid}.bin"
        if not hbin.is_file() or _file_txid(hbin, lock) != txid:
            return drop("its ciphertext on the home is missing or is not the bytes the id names")
        try:
            whole = base64.b64decode(c["whole"]) if c.get("whole") else None
            chunks = [(str(t), base64.b64decode(b)) for t, b in (c.get("chunks") or [])]
            tags = c.get("tags")
            tags = json.loads(tags) if isinstance(tags, str) else (tags or {})
            with st.batch():
                st.insert_archive(txid=txid, namespace=c["namespace"], title=c["title"], snapshot=c["snapshot"],
                                  tags=tags, n_bytes=int(c["n_bytes"]), created=float(c["created"]),
                                  transport=c["transport"], snapshot_txid=c.get("snapshot_txid") or "",
                                  source_hash=m["sha256"], kind=c.get("kind") or "full",
                                  prev_txid=c.get("prev_txid") or "", result_hash=c.get("result_hash") or m["sha256"],
                                  total_bytes=int(c.get("total_bytes") or c["n_bytes"]))
                if whole is not None and len(whole) == dim * 4:
                    st.write_archive_embedding(txid, whole)
                if chunks and all(len(b) == dim * 4 for _, b in chunks):
                    st.write_archive_chunks(txid, [t for t, _ in chunks], [b for _, b in chunks])
        except LockLost:
            raise
        except Exception as e:      # rolled back whole by batch(); the files it names are intact, so it is replaced
            return None, False, f"left in place: its record could not be written ({type(e).__name__}: {str(e)[:160]})"
        return txid, False, ""
    finally:
        con.close()


# ---- a shred sticks against a staged payload (2026-12-20, K-0914; CSO ruling 05:08Z, Option A) ---------------------
# The tombstone `lbrain shred` writes (<captures root>/.shredded/<txid>) is the ONE mark of the owner's intent: the row
# a shred leaves and the row the keyless-receipt heal makes are the same row, so the row cannot tell them apart. When a
# staged entry's source hash matches a candidate row (live or shredded) whose txid is tombstoned, the build archives
# nothing for it. BEFORE publish (here): the row is marked shredded in the candidate, its wrapped key leaves the home,
# and any carry of the entry is dropped (its key by the carry rule). AFTER publish (_finish_sweep): the entry gets a
# receipt marked "shredded": true and its payload is unlinked; nothing is deleted from the spool before publish but
# the carry. The key goes BEFORE publish on purpose: the owner's act is recorded already, the key's removal does not
# depend on any index, and a build that fails after the sweep leaves the next build to find the same tombstone and
# finish (the published index then still serves the row, but its record can no longer be decrypted, which is what the
# owner asked for). An entry whose payload is ALSO held by a live row that is not tombstoned (another record of the
# same bytes, not the one shredded) keeps its normal sweep: the tombstoned rows are marked and lose their keys, the
# other record is not touched. No tombstone, no change: the keyless heal above re-captures exactly as before.

def _shred_staged(home: Path, staging: Path, items: list[Path], info: dict, dim: int,
                  captures_root: Path | None) -> tuple[list[dict], set[str]]:
    """The pre-publish half of K-0914 for every staged entry that meets a tombstone. Returns (the plan entries, marked
    ``"shredded": True``, for `_finish_sweep`; the metas the rest of this sweep must not archive). An entry whose shred
    fails is named, left staged and NOT swept by this build (fail closed: archiving it would bring the record back)."""
    from .archive.captured import TOMBSTONE_DIR, is_tombstoned
    from .spool import carry_path
    out: list[dict] = []; held: set[str] = set()
    sdb = staging / "brain.db"
    if captures_root is None or not (Path(captures_root) / TOMBSTONE_DIR).is_dir() or not sdb.is_file():
        return out, held
    con = sqlite3.connect(f"file:{sdb}?mode=ro", uri=True)
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='archives'").fetchone():
            return out, held
        by_hash: dict[str, list[tuple[str, int]]] = {}
        for txid, sha, shredded in con.execute(
                "SELECT txid, source_hash, shredded FROM archives WHERE source_hash IS NOT NULL AND source_hash != '' "
                "ORDER BY created DESC, archive_id DESC"):
            if not _TXID_RE.match(str(txid or "")):
                continue                    # an id that is not a transaction id never names a tombstone or key path
            by_hash.setdefault(str(sha), []).append((str(txid), int(shredded or 0)))
    finally:
        con.close()
    from .archive.crypto import Keystore
    kdir = Path(home) / "keys"
    for meta in items:
        try:
            m = json.loads(meta.read_text(encoding="utf-8"))
            rows = by_hash.get(str(m.get("sha256") or "")) if m.get("sha256") else None
            if not rows:
                continue
            tomb = [t for t, _ in rows if is_tombstoned(Path(captures_root), t)]
            if not tomb:
                continue                                   # no tombstone: the heal and the sweep stand as today
            others = [t for t, sh in rows if not sh and t not in tomb]
            keys_removed = []
            for t in tomb:
                _shred_in_candidate(sdb, t, dim)            # the candidate stops serving it (idempotent)
                if kdir.is_dir() and Keystore(kdir).shred(t):
                    keys_removed.append(t)
            if others:
                info.setdefault("shred_tombstoned_rows_also_live_elsewhere", []).append(
                    f"{meta.name}: tombstoned {', '.join(tomb)} marked shredded; payload also held by "
                    f"{', '.join(others)} (not shredded), so the entry is swept as usual")
                continue
            cp = carry_path(meta)
            carry_note = ""
            if cp.is_file():
                try:
                    ctxid = str(json.loads(cp.read_text(encoding="utf-8")).get("txid") or "")
                except Exception:
                    ctxid = ""
                _drop_carry(home, cp, ctxid, any(ctxid == t for t, _ in rows))
                carry_note = ", its carry dropped"
            held.add(str(meta))
            out.append({"meta": str(meta), "sha256": m.get("sha256"), "bytes": int(m.get("size") or 0),
                        "txid": tomb[0], "shredded_txids": tomb, "already": False, "shredded": True,
                        "captured_at": m.get("captured_at"), "carried": False})
            info["shredded"] = info.get("shredded", 0) + 1
            info.setdefault("shredded_entries", []).append(
                f"{meta.name}: tombstoned {', '.join(tomb)}; nothing archived"
                + (f", key removed for {', '.join(keys_removed)}" if keys_removed else ", no key on the home")
                + carry_note)
        except LockLost:
            raise
        except Exception as e:
            info["shred_failed"] = info.get("shred_failed", 0) + 1
            info.setdefault("shred_failures", []).append(
                f"{meta.name}: {type(e).__name__}: {str(e)[:200]} (left staged, not swept by this build)")
            held.add(str(meta))
    return out, held


def _sweep_spool(home: Path, staging: Path, lbrain_bin: str, lock, report: dict, dim: int = 0,
                 embed_ident: str = "", captures_root: Path | None = None) -> list[dict]:
    """Archive every staged capture into the staging candidate. Returns the plan (one dict per entry, with the txid the
    capture reported) for `_finish_sweep` after publish. Skips loudly, never silently: no passphrase = nothing swept.
    Smallest payload first, and each capture is kept as it is archived (see the block above), so a build killed in
    its sweep costs the next build only the captures it had not finished.

    Entries are archived one at a time under the build lock, and each capture re-reads its session's chain head in the
    candidate (Archiver.archive_capture), so two payloads staged against one predecessor never fork the chain."""
    from .spool import staged_items, keyless_receipts, sweep_receipt_path, carry_files, CARRY_SUFFIX, META_SUFFIX
    # increment 2b (2026-09-16, found by the CTO scoping 3b): a receipt whose txid has no local key is FALSE -- the record
    # cannot be decrypted (the first live sweep left every wrapped key in the staging home). Such entries are re-staged:
    # the false receipt is removed and the keyless index row is marked shredded in the CANDIDATE so the capture does not
    # skip it as "already archived". Additive: the orphaned ciphertext stays under home/archive/.
    healed = []; heal_errors = []
    for meta, txid in keyless_receipts(home):
        try:
            _shred_in_candidate(staging / "brain.db", txid, dim)   # first: if this fails the false receipt stays
            sweep_receipt_path(meta).unlink()
            healed.append(txid)
        except Exception as e:
            heal_errors.append(f"{meta.name}: {type(e).__name__}: {str(e)[:200]}")
    if heal_errors:
        # CSO X5: a heal that fails must never become a normal-looking report; a false receipt left standing is
        # an undecryptable record presented as archived. Fail closed: the build stops here, staging is retained.
        report["sweep_heal_errors"] = heal_errors
        raise EpochError("capture-spool heal FAILED for %d false receipt(s): %s" % (len(heal_errors), "; ".join(heal_errors)[:600]))
    def _size(meta: Path) -> int:
        try:
            return int(json.loads(meta.read_text(encoding="utf-8")).get("size") or 0)
        except Exception:
            return 0
    # smallest first: a build killed inside one very large capture has by then kept every smaller one
    items = sorted(staged_items(home), key=lambda p: (_size(p), p.name))
    info: dict = {"staged": len(items), "swept": 0, "already": 0, "failed": 0, "bytes": 0, "healed_keyless": len(healed),
                  "carried": 0, "kept": 0, "kept_files": {"archive": 0, "keys": 0}}
    report["sweep"] = info
    staged_names = {p.name for p in items}
    # A carry whose entry is gone (withdrawn, the spool cleaned) or already receipted is of no use to any build. Left
    # there, its key would be a record that no listing shows and no `lbrain shred` reaches (CSO 2026-12-20). It is
    # dropped here, its key first unless the candidate or the published index names that id; each is named.
    for c in carry_files(home):
        if c.name[: -len(CARRY_SUFFIX)] + META_SUFFIX in staged_names:
            continue
        try:
            try:
                stray_txid = str(json.loads(c.read_text(encoding="utf-8")).get("txid") or "")
            except Exception:
                stray_txid = ""
            named = False
            sdb = staging / "brain.db"
            if stray_txid and sdb.is_file():
                con = sqlite3.connect(f"file:{sdb}?mode=ro", uri=True)
                try:
                    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='archives'").fetchone():
                        named = con.execute("SELECT 1 FROM archives WHERE txid = ?", (stray_txid,)).fetchone() is not None
                finally:
                    con.close()
            had_key = bool(_TXID_RE.match(stray_txid)) and (Path(home) / "keys" / f"{stray_txid}.key").is_file()
            _drop_carry(home, c, stray_txid, named)
            gone = had_key and not (Path(home) / "keys" / f"{stray_txid}.key").is_file()
            info.setdefault("stray_carries_removed", []).append(c.name + (" (its key removed)" if gone else ""))
        except LockLost:
            raise
        except Exception as e:
            info.setdefault("stray_carries_left", []).append(f"{c.name}: {type(e).__name__}: {str(e)[:120]}")
    # K-0914: a staged payload of a record its owner shredded is never archived again (see _shred_staged)
    shred_plan, held = _shred_staged(home, staging, items, info, dim, captures_root)
    if held:
        items = [p for p in items if str(p) not in held]
    if not items:
        return shred_plan
    passphrase = ""
    try:
        from .archive.cli import archive_passphrase
        passphrase = archive_passphrase() or ""
        have_pass = bool(passphrase)
    except Exception as e:  # cryptography extra absent, etc.
        have_pass = False
        info["skipped"] = f"archive extra unavailable: {e}"
    if not have_pass:
        info.setdefault("skipped", "no archive passphrase (LBRAIN_ARCHIVE_PASSPHRASE): captures stay staged")
        return shred_plan
    plan = shred_plan
    for meta in items:
        try:
            m = json.loads(meta.read_text(encoding="utf-8"))
            # a capture an earlier, killed build archived and kept: its record goes into this candidate from the carry
            try:
                txid, already, why = _use_carry(home, staging / "brain.db", meta, m, dim, embed_ident, passphrase, lock)
            except LockLost:
                raise
            except Exception as e:      # a carry that cannot even be judged never costs the entry its sweep
                txid, already, why = None, False, f"left in place: {type(e).__name__}: {str(e)[:160]}"
            carried = txid is not None
            if why:
                info.setdefault("carries_not_used", []).append(f"{meta.name}: {why}")
            if not carried:
                payload = meta.with_name(meta.name[: -len(".meta.json")] + ".transcript")
                args = ["capture", "--from-file", str(payload)]   # top-level `lbrain capture` (the `archive` command takes a SOURCE)
                if m.get("session_id"): args += ["--session-id", str(m["session_id"])]
                if m.get("title"): args += ["--title", str(m["title"])]
                if m.get("namespace"): args += ["--namespace", str(m["namespace"])]
                # the candidate holds no earlier ciphertext or keys: a capture that extends a chain looks for them here
                out = _run_cli(args, staging, lbrain_bin, lock=lock, extra_env={"LBRAIN_CHAIN_HOME": str(Path(home).resolve())})
                # txids are base64url (LocalTransport: sha256 of the ciphertext, urlsafe), not hex: match any token
                # CSO P-A/X7: the txid comes ONLY from the capture CLI's machine line `LBRAIN-TXID <id>` (its own line, printed
                # last), never from prose that a transcript title could imitate; the id must be a 43-char base64url token.
                ids = re.findall(r"^LBRAIN-TXID ([A-Za-z0-9_-]{43})$", out, flags=re.M)
                already = "already captured" in out
                if not ids:
                    info["failed"] += 1
                    info.setdefault("failures", []).append(f"{meta.name}: capture printed no LBRAIN-TXID line ({'already captured' if already else 'fresh'} branch)")
                    continue
                txid = ids[-1]
                if not already:
                    not_kept = _keep_swept(home, staging, meta, m, txid, embed_ident, lock, info["kept_files"])
                    if not_kept:
                        info.setdefault("not_kept", []).append(f"{meta.name}: {not_kept}")
                    else:
                        info["kept"] += 1
            plan.append({"meta": str(meta), "sha256": m.get("sha256"), "bytes": int(m.get("size") or 0),
                         "txid": txid, "already": already, "captured_at": m.get("captured_at"), "carried": carried})
            info["bytes"] += int(m.get("size") or 0)
            info["already" if already else "swept"] += 1
            if carried and not already:
                info["carried"] += 1
        except LockLost:
            raise                # a builder that lost its lock stops here; it was counted as one entry's failure before
        except Exception as e:   # P-B: a torn sidecar or any per-entry error is COUNTED and NAMED; the build goes on
            info["failed"] += 1
            info.setdefault("failures", []).append(f"{meta.name}: {type(e).__name__}: {str(e)[-300:]}")
    return plan


def _reclaim_verified(home: Path, plan: list[dict], report: dict) -> int:
    """Unlink a spooled payload only after the archived record round-trips: home/archive ciphertext + home/keys wrapped
    key -> decrypt with the build's passphrase -> sha256 == meta sha256. Anything short of that keeps the bytes."""
    try:
        from .archive import crypto
        from .archive.archiver import Keystore, LocalTransport
        from .archive.captured import _chain_bytes_from_home
        from .archive.cli import archive_passphrase
        pw = archive_passphrase()
    except Exception as e:
        report["sweep"].setdefault("reclaim_skipped", str(e)[:120]); return 0
    if not pw:
        report["sweep"].setdefault("reclaim_skipped", "no passphrase"); return 0
    ks = Keystore(home / "keys"); tr = LocalTransport(home / "archive"); n = 0
    for e in plan:
        meta = Path(e["meta"]); payload = meta.with_name(meta.name[: -len(".meta.json")] + ".transcript")
        try:
            key_env = ks.get(e["txid"])
            if key_env is None: continue
            # a chain link is judged by the whole session it rebuilds to, from the home's own files and keys
            data = _chain_bytes_from_home(home, e["txid"], str(e.get("sha256") or ""), pw)
            if data is None:
                data = crypto.decrypt(tr.get(e["txid"]), key_env, pw)
            if hashlib.sha256(data).hexdigest() != str(e.get("sha256") or ""): 
                report["sweep"].setdefault("reclaim_mismatch", []).append(e["txid"]); continue
            if payload.is_file():
                payload.unlink(); n += 1
        except Exception as ex:
            report["sweep"].setdefault("reclaim_errors", []).append(f"{e['txid']}: {type(ex).__name__}: {str(ex)[:120]}")
    return n


def _finish_sweep(home: Path, staging: Path, eid: str, plan: list[dict], report: dict) -> None:
    """After publish: bring the candidate's new ciphertext into the home's archive/ (content-addressed; existing files are
    left alone) and write one receipt per swept entry. Receipts are the last write, so a crash here leaves the entry
    staged; the next build finds its record already archived. A capture kept during the sweep (2026-12-20) has its
    ciphertext and key on the home already; its carry is removed here, just before its receipt."""
    from .spool import write_sweep_receipt, carry_path
    copied = {"archive": 0, "keys": 0}
    for sub in ("archive", "keys"):   # the ciphertext AND its wrapped key: a record without its key is unrecoverable
        src = staging / sub; dst = home / sub
        if src.is_dir():
            dst.mkdir(parents=True, exist_ok=True)
            for f in sorted(src.iterdir()):
                if f.is_file() and not (dst / f.name).exists():
                    shutil.copy2(f, dst / f.name); copied[sub] += 1
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    receipts = 0; keyless = []; carries_removed = 0; shredded = []
    for e in plan:
        if e.get("shredded"):
            # K-0914: the owner shredded this record; the published index now holds it shredded. The receipt says so
            # (and keyless_receipts skips it, so no heal re-stages it), then the plaintext payload goes.
            try:
                carry_path(Path(e["meta"])).unlink(); carries_removed += 1
            except FileNotFoundError:
                pass
            write_sweep_receipt(Path(e["meta"]), {"schema": 1, "epoch_id": eid, "txid": e["txid"], "shredded": True,
                                                  "shredded_txids": list(e.get("shredded_txids") or [e["txid"]]),
                                                  "bytes": e["bytes"], "sha256": e["sha256"], "swept_at": at})
            payload = Path(e["meta"]).with_name(Path(e["meta"]).name[: -len(".meta.json")] + ".transcript")
            try:
                payload.unlink()
                shredded.append(Path(e["meta"]).name)
            except FileNotFoundError:
                shredded.append(Path(e["meta"]).name + " (payload already gone)")
            continue
        # a receipt is written ONLY when the record's key is on the home: fail closed, the entry stays staged otherwise
        if not e["txid"] or not (home / "keys" / f"{e['txid']}.key").is_file():
            keyless.append(e["txid"] or Path(e["meta"]).name); continue
        # the record is in the published index now, so its carry goes, and BEFORE the receipt: a kill between the two
        # leaves a staged entry that the next build finds already archived, never a receipted entry with a stray copy
        # of its snapshot beside it
        try:
            carry_path(Path(e["meta"])).unlink(); carries_removed += 1
        except FileNotFoundError:
            pass
        write_sweep_receipt(Path(e["meta"]), {"schema": 1, "epoch_id": eid, "txid": e["txid"], "already_archived": e["already"],
                                              "bytes": e["bytes"], "sha256": e["sha256"], "swept_at": at})
        receipts += 1
    # files this build put on the home: here, and earlier as each capture was kept (the key of a kept capture is
    # already there, so the loop above finds nothing to copy for it)
    kept_files = report["sweep"].get("kept_files") or {}
    report["sweep"]["ciphertext_files_copied"] = copied["archive"] + int(kept_files.get("archive", 0))
    report["sweep"]["key_files_copied"] = copied["keys"] + int(kept_files.get("keys", 0))
    report["sweep"]["receipts"] = receipts
    report["sweep"]["carries_removed"] = carries_removed
    if shredded:
        report["sweep"]["shredded_receipts"] = shredded
    if keyless:
        report["sweep"]["no_receipt_key_missing"] = keyless
    # P-D (CSO 2026-09-16): the spool must DRAIN, not double. A receipted payload is reclaimed only after this build
    # decrypts the archived record from the HOME's own ciphertext + key and the plaintext hashes to the meta's sha256.
    # meta + receipt stay (the record of what was captured and where it went); a failed round trip keeps the payload.
    report["sweep"]["reclaimed"] = _reclaim_verified(
        home, [e for e in plan if e["txid"] and e["txid"] not in keyless and not e.get("shredded")], report)


def build(
    home: Path,
    cfg,
    *,
    delta: bool = True,
    confirm_source_removed: tuple[str, ...] = (),
    prune_unreachable: bool = False,
    confirm_delist: bool = False,
    keep: int = 3,
    max_bytes: int | None = None,
    lbrain_bin: str = "lbrain",
    scratch: Path | None = None,
    sweep: bool = True,
    config_sha: str | None = None,
    rebase_source: tuple[tuple[str, str], ...] = (),
    backfill_captures_without_path: tuple[str, ...] = (),
) -> dict:
    """Build → validate → swap. Returns a report dict; raises EpochError with the
    staging retained as .failed forensics on any gate refusal.

    ``config_sha``: the sha256 of the config.toml bytes the caller loaded ``cfg`` from (every
    CLI build path passes it, bracketed around Config.load(); UNSTABLE_CONFIG when the file
    changed under the load). When None (an in-process caller), the file is read here at entry
    and its sha is used only if the file still describes ``cfg``; otherwise UNSTABLE_CONFIG
    (CSO r2 on #89: a sha taken at entry described a config the build never loaded).
    Recorded in the manifest so a follower can tell whether this build ran on ITS config."""
    home = Path(home)
    if config_sha is None:
        config_sha = _entry_config_sha(home, cfg)
    runtime_inputs = _runtime_inputs(home)
    flags = build_flags(delta=delta, confirm_source_removed=confirm_source_removed,
                        prune_unreachable=prune_unreachable, confirm_delist=confirm_delist,
                        keep=keep, max_bytes=max_bytes, sweep=sweep)
    sources = [str(Path(s)) for s in cfg.sources]
    confirmed = {str(Path(s)) for s in confirm_source_removed}
    report: dict = {"home": str(home)}
    # 2026-11-19 (index_captured_snapshots, default OFF): the captures root is a SOURCE of this build -- in its
    # inventory, its deletion manifest, its collapse check and its coverage -- exactly when the switch is on.
    captures_on = bool(getattr(cfg, "index_captured_snapshots", False))
    captures_root = _captures_root(home, cfg)
    if captures_root is not None:   # K-0916 (CSO 06:32Z): the root this build used, named; `lbrain shred` names its own
        report["captures_root"] = os.path.abspath(str(captures_root))
    from .config import captures_root_moved_line
    moved = captures_root_moved_line(home, getattr(cfg, "captured_snapshots_root", "") or "")
    if moved:   # K-0916: a home that relied on the old (current-folder) reading is named, never moved in silence
        report["captures_root_moved"] = moved
        print(f"[lbrain] WARNING: epoch build: {moved}", file=sys.stderr)
    captures_credited: set[str] = set()       # abs paths of captured documents this build removed ON PURPOSE
    captures_credited_rel: set[str] = set()
    # the operator's explicit list of path-less sessions to backfill (empty = none: such captures stay unindexed)
    backfill_captures_without_path = frozenset(s for s in (backfill_captures_without_path or ()) if s)
    if captures_on and captures_root is not None:
        captures_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not any(os.path.realpath(s) == os.path.realpath(str(captures_root)) for s in sources):
            sources.append(str(captures_root))

    with BuilderLock(home) as lock:
        eid = new_epoch_id()
        report["epoch_id"] = eid
        # Sub-second scan start, recorded in the build manifest so a follower waiting on this build
        # (`--wait-for-builder`) can prove the scan began AFTER it was invoked; the second-resolution
        # watermark below cannot order two events inside one second.
        scan_start_ns = time.time_ns()
        scan_start = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        # staging locality (v1.1 #3 / lesson: stage local when the home is DrvFs)
        if scratch is not None:
            staging = Path(scratch) / f"epoch-{eid}"
        elif _is_slow_home(home):
            staging = Path(tempfile.mkdtemp(prefix=f"lbrain-epoch-{eid}-"))
        else:
            staging = epochs_root(home) / (eid + ".building")
        staging.mkdir(parents=True, exist_ok=True)
        stamp_staging_owner(staging)  # the prune sweep judges this dir's owner by it
        staging_db = staging / "brain.db"

        try:
            # prior state (for delta base + the deletion manifest)
            prior_db: Path | None = None
            try:
                p = resolve_db_path(home, cfg.db_path)
                prior_db = p if p.exists() and p.stat().st_size > 0 else None
            except EpochError:
                prior_db = None  # dangling CURRENT: full build, publish will heal it
            prior_inv = _inventory(prior_db, sources) if prior_db else {}
            prior_abs = _inventory_abs(prior_db, sources) if prior_db else {}

            if delta and prior_db is not None:
                _sqlite_snapshot(prior_db, staging_db)  # byte-copy, never hardlink (D1)
            rebase_map: dict[str, str] = {}
            if rebase_source:
                if not (delta and prior_db is not None):
                    raise EpochError("--rebase-source needs a delta build on a prior epoch (not --full)")
                report["rebased"] = _rebase_sources(staging_db, list(rebase_source))
                print(f"[lbrain] epoch build: rebase-source rows rewritten (abs_path, aliases): {report['rebased']}")
                # the gates judge the candidate against the REBASED prior: the renamed-to root is not a first build
                prior_inv = _inventory(staging_db, sources)
                prior_abs = _inventory_abs(staging_db, sources)
                rcon = sqlite3.connect(str(staging_db))
                try:
                    rebase_map = dict(rcon.execute("SELECT abs_path, rel_path FROM docs").fetchall())
                    rebase_prior_docs = rcon.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
                finally:
                    rcon.close()

            # staging home config = the home's, with db_path repointed
            raw_bytes = (home / "config.toml").read_bytes()
            staged_sha = hashlib.sha256(raw_bytes).hexdigest()
            raw = raw_bytes.decode("utf-8")
            raw = re.sub(r"^db_path = .*$", f'db_path = "{staging_db}"', raw, count=1, flags=re.M)
            if captures_on and captures_root is not None:
                # the staging child resolves the root from ITS home unless told; tell it (top-level key, first line)
                raw = re.sub(r"^captured_snapshots_root\s*=.*$\n?", "", raw, flags=re.M)
                raw = f"captured_snapshots_root = {json.dumps(str(captures_root))}\n" + raw
            (staging / "config.toml").write_text(raw, encoding="utf-8")
            if captures_on and captures_root is not None:
                # before the import: documents for every capture the PRIOR epoch already serves (first build after the
                # switch flips, or a root someone emptied). Additive here; removals happen after the sweep.
                _captured_docs(home, cfg, prior_db if prior_db is not None else staging_db, report,
                               phase="pre_import", remove=False)   # backfill happens once, after the sweep
                # rows whose document is gone (a `lbrain shred` unlinked its twin): dropped from the candidate HERE, by
                # name and reported, so the import's prune never counts them as a vanished-files event.
                dropped = _drop_missing_captured(staging_db, captures_root, cfg.embedding_dim)
                for rel, ap in dropped:
                    captures_credited_rel.add(rel); captures_credited.add(ap)
                    report["captured_docs"].setdefault("index_rows_dropped", []).append(rel)

            _run_cli(["import", "--prune"] + (["--prune-unreachable"] if prune_unreachable else [])
                     + (["--confirm-delist"] if confirm_delist else []),
                     staging, lbrain_bin, lock=lock)
            lock.heartbeat()
            # A CONFIRMED-removed root's docs are purged deliberately here — prune's
            # own mount-gone guard (correctly) refuses to drop them, so intent has
            # to be executed as an explicit, ledgered act, never a side effect.
            for src in confirmed:
                _purge_source(staging_db, src, cfg.embedding_dim)
            if prior_db is not None:
                _run_cli(["embed", "--reuse-from", str(prior_db)], staging, lbrain_bin, lock=lock)
            else:
                _run_cli(["embed", "--stale"], staging, lbrain_bin, lock=lock)

            # increment 2 (2026-09-16, CSO mine 2026-09-15T18:46Z: 306 MB / 29 captures staged and read by nothing):
            # sweep the home's capture spool into the CANDIDATE through the legacy `archive capture` path, which the
            # staging home takes because it carries no epochs/CURRENT. Receipts are written only after publish, so a
            # failed build leaves every entry staged. Since 2026-12-20 (K-0725) each archived capture is also KEPT as
            # the sweep goes: its record in a carry sidecar beside the spool entry, its ciphertext and wrapped key on
            # the home. The next build takes a kept capture from its carry and archives only the rest; before that a
            # failed or killed build lost the whole sweep and the next one archived every capture again.
            # P-F (CSO 2026-09-16): the archive index is not derived from sources, so a --full candidate would drop it;
            # carry the prior epoch's archive tables into the candidate before the sweep (discoverability survives).
            if prior_db is not None and not delta:
                report["archive_index_carried"] = _carry_archive_index(prior_db, staging_db)
            swept_plan = _sweep_spool(home, staging, lbrain_bin, lock, report, dim=int(getattr(cfg, "embedding_dim", 0) or 0),
                                      embed_ident="%s:%s:%s" % (getattr(cfg, "embedding_provider", ""), getattr(cfg, "embedding_model", ""),
                                                                getattr(cfg, "embedding_dim", "")),
                                      captures_root=captures_root) if sweep else []
            lock.heartbeat()
            if captures_on and captures_root is not None:
                # after the sweep: the candidate's served captures, exactly (new ones written, shredded/superseded/excluded
                # ones removed), the rows of deliberately removed documents dropped by name, then a NARROW import of
                # the reserved root (its prune scoped to that root) and an embed of the new chunks.
                rep = _captured_docs(home, cfg, staging_db, report, phase="post_sweep", remove=True, plan=swept_plan,
                                     backfill_without_path=backfill_captures_without_path)
                dropped = _drop_missing_captured(staging_db, captures_root, cfg.embedding_dim,
                                                 set((rep or {}).get("removed_files", [])))
                for rel, ap in dropped:
                    captures_credited_rel.add(rel); captures_credited.add(ap)
                    report["captured_docs"].setdefault("index_rows_dropped", []).append(rel)
                if backfill_captures_without_path:
                    got = ({b["session_id"] for b in (rep or {}).get("backfilled", [])}
                           | set((rep or {}).get("kept_backfilled_sessions", [])))
                    missing = sorted(backfill_captures_without_path - got)
                    report["captured_docs"]["backfill_expected"] = sorted(backfill_captures_without_path)
                    if missing:   # named by the operator, not found as a served path-less capture in this build
                        report["captured_docs"]["backfill_expected_not_found"] = missing
                if rep and (rep.get("written") or rep.get("removed") or dropped):
                    _run_cli(["import", "--prune", str(captures_root)], staging, lbrain_bin, lock=lock)
                    _run_cli(["embed", "--stale"], staging, lbrain_bin, lock=lock)
                    lock.heartbeat()
            elif captures_root is not None and captures_root.is_dir() and not any(
                    os.path.realpath(s) == os.path.realpath(str(captures_root)) for s in sources):
                # switch OFF after it was on (CSO defect 2): the documents stop being served (rows purged from the
                # candidate) AND the plaintext documents are deleted from disk. What remains under the root is named in
                # the report: the tombstone directory (txids of shredded records, empty files) and any file that is not
                # a captured-session document. A home that never turned it on has no root: no-op.
                n = _purge_source(staging_db, str(captures_root), cfg.embedding_dim)
                files = sorted(captures_root.glob("captured-session-*.md"))
                for f in files:
                    f.unlink()
                remains = sorted(str(p.relative_to(captures_root)) for p in captures_root.rglob("*"))
                if n or files:
                    report["captured_docs"] = {"purged_switch_off": n, "files_deleted_switch_off": len(files),
                                               "remaining_under_root": remains}
            # Chunked archive vectors (2026-10-17): every served archive gets chunk vectors, superseded/shredded ones
            # drop theirs (derived index data only). Runs in STAGING, the only write path. The chunk index is derived,
            # so a failure here is reported loudly and the build publishes; recall falls back to the single vector.
            if _has_archives(staging_db):
                try:
                    out = _run_cli(["archive-chunks-reindex"], staging, lbrain_bin, lock=lock)
                    m = re.findall(r"^ARCHIVE-CHUNKS (\{.*\})$", out, flags=re.M)
                    report["archive_chunks"] = json.loads(m[-1]) if m else {"error": "no ARCHIVE-CHUNKS line"}
                    if report["archive_chunks"].get("skipped_no_embedder"):
                        print(f"[lbrain] WARNING: epoch build: {report['archive_chunks']['skipped_no_embedder']} served "
                              "archive(s) NOT chunk-indexed: no [local] embedding extra (deep recall uses whole-snapshot "
                              "vectors for them)")
                except Exception as e:
                    report["archive_chunks"] = {"error": f"{type(e).__name__}: {str(e)[-300:]}"}
                    print(f"[lbrain] epoch build: archive chunk reindex FAILED ({report['archive_chunks']['error'][:160]}); "
                          "recall falls back to whole-snapshot vectors")
                lock.heartbeat()
            # Orphan derived-state sweep: the FIRST production build was refused by
            # the gate over 14 vectors with no chunk — historical debris the live
            # main brain had carried invisibly (an old delete path missed vec
            # rows). A candidate must be a pure function of (sources, config), so
            # orphans are swept here, counted, and reported — never tolerated by
            # loosening the gate.
            oc = _connect_vec(staging_db)
            try:
                orphans = oc.execute(
                    "SELECT COUNT(*) FROM vec_chunks WHERE rowid NOT IN "
                    "(SELECT rowid FROM chunks)").fetchone()[0]
                if orphans:
                    oc.execute("DELETE FROM vec_chunks WHERE rowid NOT IN "
                               "(SELECT rowid FROM chunks)")
                    oc.commit()
                    print(f"[lbrain] epoch build: swept {orphans} orphan vector(s) "
                          "(no owning chunk — inherited debris)")
                report["orphan_vectors_swept"] = orphans
            finally:
                oc.close()
            scan_end = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

            volatile_roots = {str(Path(v).expanduser()) for v in (getattr(cfg, "volatile_sources", []) or [])}
            _unknown_volatile = sorted(volatile_roots - {str(Path(x)) for x in sources})
            if _unknown_volatile:  # CSO follow-on 2026-11-17: a typo or a parent dir here must not pass silently
                print("[lbrain] WARNING: volatile_sources names roots that are not configured sources (ignored): "
                      + ", ".join(_unknown_volatile), file=sys.stderr)
            if captures_credited:
                # Documents this build dropped ON PURPOSE (a shred's tombstone, or the writer's own removal of a
                # superseded/excluded capture), each reported by name in report["captured_docs"], are credited as
                # intended deletions for the captures root ONLY, the way exclude markers are credited. Any other loss
                # of captured documents still meets the deletion manifest and the collapse check.
                key = str(Path(captures_root))
                if key in prior_inv:
                    prior_inv[key] = {r: h for r, h in prior_inv[key].items() if r not in captures_credited_rel}
                if prior_abs is not None and key in prior_abs:
                    prior_abs[key] = [a for a in prior_abs[key] if a not in captures_credited]
            failures = validate_candidate(
                staging_db, embedding_dim=cfg.embedding_dim, sources=sources,
                prior_inv=prior_inv, confirmed_removed=confirmed, prior_abs=prior_abs, volatile=volatile_roots,
                hollow_exempt={str(Path(captures_root))})
            if rebase_source:
                gcon = sqlite3.connect(str(staging_db))
                try:
                    cand = gcon.execute("SELECT abs_path, rel_path FROM docs").fetchall()
                finally:
                    gcon.close()
                left = sum(1 for ap, _ in cand for old, _n in rebase_source if ap == old or ap.startswith(old + "/"))
                rekeyed = sum(1 for ap, rel in cand if ap in rebase_map and rebase_map[ap] != rel)
                unscanned = _unscanned_count(staging_db, sources)
                print(f"[lbrain] epoch build: rebase gate: docs {rebase_prior_docs} -> {len(cand)}, "
                      f"left under OLD {left}, re-keyed {rekeyed}, unscanned {unscanned}")
                if left:
                    failures.append(f"rebase: {left} doc(s) still stored under an OLD prefix")
                if rekeyed:
                    failures.append(f"rebase: {rekeyed} doc(s) re-keyed (identity changed)")
                if unscanned:
                    failures.append(f"rebase: coverage_unscanned {unscanned} != 0")
                if len(cand) != rebase_prior_docs and os.environ.get("LBRAIN_REBASE_ALLOW_DOC_DELTA") != "1":
                    failures.append(f"rebase: doc count {len(cand)} != prior {rebase_prior_docs} "
                                    "(set LBRAIN_REBASE_ALLOW_DOC_DELTA=1 only for genuine source edits)")
            if failures:
                fdir = failed_dir(home, eid)
                fdir.parent.mkdir(parents=True, exist_ok=True)
                _retain_failed(staging, fdir)
                raise EpochError(
                    "gate v2 REFUSED promotion:\n  - " + "\n  - ".join(failures)
                    + f"\n  candidate retained: {fdir}")

            # watermark (mtime-free), stamped INTO the candidate before publication
            new_inv = _inventory(staging_db, sources)
            con = sqlite3.connect(str(staging_db))
            try:
                con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                            ("epoch_id", eid))
                con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                            ("watermark_scan_start", scan_start))
                con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                            ("watermark_scan_end", scan_end))
                digests = {s: _source_digest(d) for s, d in new_inv.items()}
                con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                            ("watermark_source_digests", json.dumps(digests, sort_keys=True)))
                # A-576: measured coverage, stamped into the candidate. An epoch
                # without these keys predates the measurement and the contract
                # must report coverage as unverified rather than assume zero.
                con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                            ("coverage_unscanned", str(_unscanned_count(staging_db, sources))))
                con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                            ("coverage_checked_at", scan_end))
                con.commit()
                # publication: checkpointed SINGLE FILE on the destination fs (panel #1)
                dest = epoch_db(home, eid)
                dest.parent.mkdir(parents=True, exist_ok=True)
                with _heartbeat_while(con, lock, "vacuum_into", report):
                    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    con.execute("PRAGMA journal_mode=DELETE")
                    con.execute("VACUUM INTO ?", (str(dest),))
            except LockLost:
                # Deposed mid-VACUUM: the partial file is this build's own, unpublished epoch
                # dir (the epoch id is unique to this process), so remove it rather than leave
                # a half-written epoch for list_epochs to count.
                if current_epoch_id(home) != eid:
                    shutil.rmtree(epoch_dir(home, eid), ignore_errors=True)
                raise
            finally:
                con.close()

            # post-vacuum re-check: VACUUM INTO interrupted = corrupt, so prove it.
            # Compare the published file against the CANDIDATE's own counts — the
            # first main-brain pilot build failed here because this line compared
            # against the source-mapped inventory instead, and a real brain holds
            # docs (abstractions, historical roots) outside source prefixes.
            scon = sqlite3.connect(str(staging_db))
            try:
                staging_docs = scon.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
            finally:
                scon.close()
            vcon = sqlite3.connect(str(dest))
            try:
                with _heartbeat_while(vcon, lock, "integrity_check", report):
                    if vcon.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                        raise EpochError(f"published file failed integrity_check: {dest}")
                    published_docs = vcon.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
                if published_docs != staging_docs:
                    raise EpochError(
                        f"published doc count {published_docs} != candidate {staging_docs}: {dest}")
            except LockLost:
                vcon.close()  # same cleanup as a LockLost during VACUUM INTO above
                if current_epoch_id(home) != eid:
                    shutil.rmtree(epoch_dir(home, eid), ignore_errors=True)
                raise
            finally:
                vcon.close()

            # identity carry-forward, byte-identical (gate rule)
            ident = home / "identity.json"
            if ident.exists():
                shutil.copy2(ident, epoch_dir(home, eid) / "identity.json")

            (epoch_dir(home, eid) / "build-manifest.json").write_text(json.dumps({
                "epoch_id": eid, "scan_start": scan_start, "scan_start_ns": scan_start_ns,
                "scan_end": scan_end,
                "delta": bool(delta and prior_db is not None),
                "prior_db": str(prior_db) if prior_db else None,
                # `docs` is the candidate's own `SELECT COUNT(*) FROM docs`: the number the published file was
                # just verified against, and what `lbrain stats` will answer. The per-source sum is kept beside
                # it; the two differ only when rows lie under no configured root (coverage_unscanned), never
                # because of how a root was spelled (2026-10-30: `docs: 871` printed against a 992-row table).
                "docs": staging_docs,
                "docs_in_sources": sum(len(d) for d in new_inv.values()),
                "source_digests": {s: _source_digest(d) for s, d in new_inv.items()},
                "confirmed_removed": sorted(confirmed),
                # 2026-11-17 (CSO condition 3): which guard exemptions this build used, and what the root held
                "volatile_sources": sorted(volatile_roots),
                "volatile_skipped": {v: {"prior_docs": len(prior_inv.get(v, {})), "candidate_docs": len(new_inv.get(v, {}))}
                                     for v in sorted(volatile_roots) if v in prior_inv or v in new_inv},
                # what a `--wait-for-builder` follower must match before adopting this epoch
                # (CSO review of #89, D1-D3): the requested flags, the config it was loaded
                # from AND the config its import child actually read, and where it ran.
                "build_flags": flags,
                "config_sha256": config_sha,
                "config_sha256_staged": staged_sha,
                "builder_host": socket.gethostname(),
                "builder_boot_id": _boot_id(),
                # env-derived embedding inputs and the engine (names only for credentials)
                "runtime_inputs": runtime_inputs,
                "runtime_fingerprint": _fingerprint(runtime_inputs),
            }, indent=2) + "\n", encoding="utf-8")

            # Ownership check before the swap: the gate above runs in-process with no
            # heartbeat (VACUUM INTO and integrity_check beat by sqlite progress); a builder
            # that lost the lock must abort here (LockLost), never publish and then prune under a lock it no longer holds (2026-10-18).
            lock.heartbeat()
            caveat = publish(home, eid)
            if swept_plan:
                _finish_sweep(home, staging, eid, swept_plan, report)
            # A-592: the marker is written only after the swap succeeded, beside config.toml, outside the
            # tree it describes; a crash between swap and marker leaves today's (unmarked, served) state.
            try:
                from . import __version__ as _v
            except Exception:
                _v = "unknown"
            from .epoch import write_marker
            write_marker(home, eid, str(_v))
            report.update({"published": True, "docs": staging_docs,
                           "docs_in_sources": sum(len(d) for d in new_inv.values()),
                           "durability_caveat": caveat, "scan_start": scan_start,
                           "scan_end": scan_end})
            # prune runs INSIDE the lock (CSO R8): rmtree must never race a live
            # build's staging, and lock-held is what makes .building orphan-sweep safe.
            from .epoch import prune
            report["pruned"] = prune(home, keep=keep, max_bytes=max_bytes, lock=lock)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    return report


# ---------- single-flight wake refresh (`epoch build --wait-for-builder`) ----------

def _lock_holder(home: Path) -> dict:
    """What the builder lock says right now, read without acquiring it.
    {"held": False} when no lock directory exists; otherwise pid/host and heartbeat age
    (age None = the holder is mid-acquire, which BuilderLock treats as LIVE)."""
    lock = BuilderLock(home)
    if not lock.dir.exists():
        return {"held": False}
    out: dict = {"held": True, "pid": None, "host": None, "age": lock._meta_age(),
                 "stale": lock.holder_is_stale()}
    try:
        m = json.loads(lock.meta.read_text(encoding="utf-8"))
        out["pid"], out["host"] = m.get("pid"), m.get("host")
    except Exception:
        pass
    return out


UNSTABLE_CONFIG = "unstable"


def _config_file_sha(home: Path) -> str:
    """sha256 of the home's config.toml bytes ("" when unreadable)."""
    try:
        return hashlib.sha256((Path(home) / "config.toml").read_bytes()).hexdigest()
    except OSError:
        return ""


config_sha = _config_file_sha   # public name; build() has a parameter of the same name


def _norm_cfg_value(key: str, v):
    if key == "sources":
        return [str(Path(str(x)).expanduser()) for x in (v or [])]
    if key == "db_path":
        return str(Path(str(v)).expanduser())
    if isinstance(v, (list, tuple)):
        return [str(x) for x in v]
    return v


def _entry_config_sha(home: Path, cfg) -> str:
    """sha256 of config.toml read now, IF the file still describes the loaded ``cfg`` (every
    key the file sets that ``cfg`` also carries compares equal); otherwise UNSTABLE_CONFIG.
    Used only when a caller did not pass the sha of the bytes it loaded."""
    try:
        from .config import tomllib
        data = (Path(home) / "config.toml").read_bytes()
        parsed = tomllib.loads(data.decode("utf-8"))
    except Exception:
        return UNSTABLE_CONFIG
    for key, val in parsed.items():
        if hasattr(cfg, key) and _norm_cfg_value(key, getattr(cfg, key)) != _norm_cfg_value(key, val):
            return UNSTABLE_CONFIG
    return hashlib.sha256(data).hexdigest()


# Environment variables that change what an embed produces or which provider answers.
# Credentials are recorded by NAME (present or not), never by value.
_RUNTIME_VALUE_VARS = ("GEMINI_BASE_URL",)
_RUNTIME_NAME_VARS = ("OPENAI_API_KEY", "GEMINI_API_KEY", "GEMINI_3_API_KEY", "LBRAIN_ARWEAVE_WALLET")


def _url_display(value: str) -> str:
    """A URL with its userinfo, query and fragment removed (scheme, host, port, path kept);
    "" for anything that does not parse as scheme://host. Nothing that can carry a
    credential (`?key=...`, `user:<pass>@`) survives."""
    from urllib.parse import urlsplit
    try:
        u = urlsplit(value)
        host = u.hostname or ""
        port = u.port
    except ValueError:
        return ""
    if not u.scheme or not host:
        return ""
    if ":" in host:
        host = f"[{host}]"
    return f"{u.scheme}://{host}{f':{port}' if port else ''}{u.path}"


def _env_value_record(value: str) -> dict:
    """What the manifest stores for an env-derived setting: a scrubbed display form and the
    sha256 of the FULL value. Equality is judged on the sha, so a change hidden from the
    display (another ?key=) still fails a follow; the raw value is never written (CSO round 3
    on #89: a base URL can carry a credential)."""
    if not value:
        return {"display": "", "sha256": ""}
    return {"display": _url_display(value), "sha256": hashlib.sha256(value.encode("utf-8")).hexdigest()}


def _runtime_inputs(home: Path) -> dict:
    """The effective NON-SECRET inputs outside config.toml (CSO r2 on #89, D2): env-derived
    embedding settings as a scrubbed display plus a sha256 (never the raw value), provider
    credentials by name only, whether the home's env file exists, and the engine."""
    try:
        from . import __version__ as ver
    except Exception:
        ver = "unknown"
    try:
        from .amp import engine_stamp
        stamp = engine_stamp()
    except Exception:
        stamp = "unknown"
    return {
        "env_values": {k: _env_value_record(os.environ.get(k, "")) for k in _RUNTIME_VALUE_VARS},
        "credential_names": sorted(k for k in _RUNTIME_NAME_VARS if os.environ.get(k)),
        "env_file_present": (Path(home) / "env").exists(),
        "engine_version": str(ver),
        "engine_stamp": str(stamp),
    }


def _fingerprint(inputs: dict) -> str:
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode("utf-8")).hexdigest()


def runtime_fingerprint(home: Path) -> str:
    return _fingerprint(_runtime_inputs(home))


def build_flags(*, delta: bool = True, confirm_source_removed=(), prune_unreachable: bool = False,
                confirm_delist: bool = False, keep: int = 3, max_bytes: int | None = None,
                sweep: bool = True) -> dict:
    """The requested build flags, canonical and JSON-stable (defaults = build()'s defaults).
    `delta` is what was ASKED (not --full), not whether a prior epoch existed."""
    return {"delta": bool(delta),
            "confirm_source_removed": sorted(str(Path(s)) for s in (confirm_source_removed or ())),
            "prune_unreachable": bool(prune_unreachable), "confirm_delist": bool(confirm_delist),
            "keep": int(keep), "max_bytes": None if max_bytes is None else int(max_bytes),
            "sweep": bool(sweep)}


def satisfying_epoch(home: Path, invoked_ns: int, prior_eid: str | None, *,
                     flags: dict, config_sha: str, runtime: str) -> dict | None:
    """The CURRENT epoch, if it can stand in for a build this invocation would have run:
    it is NEW (not the epoch that was CURRENT when this invocation began), it is CURRENT
    (publication happens only after gate v2 passed), its db exists and names itself, and
    its scan provably STARTED AFTER this invocation began. Returns None otherwise.

    Scan order uses the manifest's `scan_start_ns`; an epoch built before that field
    existed falls back to the second-resolution `scan_start`, accepted only when its
    second is strictly later than the invocation (a same-second scan cannot be ordered,
    so it does not count).

    And it must be the build this invocation would have run (CSO review of #89): the same
    requested `flags`, built from the same config (`config_sha` equals both the config the
    leader loaded and the config its import read; an UNSTABLE or unreadable config never
    matches), on this host in this boot (scan order is a wall-clock comparison, meaningful
    only on one clock). A manifest that predates any of these fields never counts."""
    import calendar
    eid = current_epoch_id(home)
    if eid is None or eid == prior_eid:
        return None
    try:
        man = json.loads((epoch_dir(home, eid) / "build-manifest.json").read_text(encoding="utf-8"))
    except Exception:
        return None
    if man.get("epoch_id") != eid:
        return None
    if man.get("build_flags") != json.loads(json.dumps(flags)):
        return None
    if (not config_sha or config_sha == UNSTABLE_CONFIG
            or man.get("config_sha256") != config_sha or man.get("config_sha256_staged") != config_sha):
        return None
    if not runtime or man.get("runtime_fingerprint") != runtime:
        return None
    boot = _boot_id()
    if man.get("builder_host") != socket.gethostname() or not boot or man.get("builder_boot_id") != boot:
        return None
    ns = man.get("scan_start_ns")
    if isinstance(ns, int):
        after = ns > invoked_ns
    else:
        try:
            sec = calendar.timegm(time.strptime(str(man.get("scan_start")), "%Y-%m-%dT%H:%M:%SZ"))
        except (TypeError, ValueError):
            return None
        after = sec * 1_000_000_000 > invoked_ns  # integers: a float divide loses the nanoseconds
    if not after:
        return None
    db = epoch_db(home, eid)
    if not db.is_file():
        return None
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True)
        try:
            meta = dict(con.execute(
                "SELECT key, value FROM meta WHERE key IN ('epoch_id','watermark_scan_end')"))
        finally:
            con.close()
    except sqlite3.Error:
        return None
    if meta.get("epoch_id") != eid or not meta.get("watermark_scan_end"):
        return None
    return {"epoch_id": eid, "scan_start": man.get("scan_start"), "scan_end": man.get("scan_end"),
            "docs": man.get("docs")}


def build_single_flight(home: Path, cfg, *, wait: float, invoked_ns: int,
                        poll: float = 1.0, say_every: float = 10.0, echo=print, **build_kw) -> dict:
    """`epoch build --wait-for-builder WAIT`: when a LIVE builder holds the lock, wait for it
    (bounded) instead of failing closed, and do not build twice for one wake.

    - The lock is free, or stale: `build()` runs exactly as without the flag (stale takeover
      is BuilderLock's existing handling, untouched).
    - A live builder holds it: wait, saying who holds it, until the lock is released, its
      heartbeat goes stale, or WAIT seconds pass.
    - After a release: if the epoch now CURRENT satisfies this invocation
      (`satisfying_epoch`), return it WITHOUT building ({"followed": True, ...}); otherwise
      (the builder failed, or its scan began before this invocation) build.
    - Timeout: one last acquire attempt; a still-live holder raises the existing BuilderBusy.
    """
    home = Path(home)
    prior_eid = current_epoch_id(home)
    if build_kw.get("config_sha") is None:
        build_kw["config_sha"] = _entry_config_sha(home, cfg)
    my_sha = build_kw["config_sha"]
    my_runtime = runtime_fingerprint(home)
    my_flags = build_flags(**{k: v for k, v in build_kw.items()
                              if k in ("delta", "confirm_source_removed", "prune_unreachable",
                                       "confirm_delist", "keep", "max_bytes", "sweep")})
    deadline = time.monotonic() + max(0.0, float(wait))
    last_said = None
    leader_pid = None
    while True:
        try:
            return build(home, cfg, **build_kw)
        except BuilderBusy:
            pass
        # A live builder holds the lock: wait for it to finish, die, or the deadline.
        while True:
            h = _lock_holder(home)
            if not h["held"]:
                break
            if h.get("pid") is not None:
                leader_pid = h["pid"]
            age = h["age"]
            if h.get("stale"):
                break  # stale (old heartbeat, holder not provably alive): build() takes it over
            now = time.monotonic()
            if now >= deadline:
                return build(home, cfg, **build_kw)  # one last attempt; busy => existing error
            if last_said is None or now - last_said >= say_every:
                beat = "acquiring" if age is None else f"heartbeat {age:.0f}s ago"
                if age is not None and age > BuilderLock(home).stale_after and h.get("stale") is False:
                    # CSO Q2 on #93: alert only, never a ceiling (the in-process gate legitimately
                    # runs minutes with no heartbeat); an operator decides on a kill.
                    beat = f"live, no heartbeat {age / 60:.0f} min"
                echo(f"  waiting for builder pid {h.get('pid') or '?'} on {h.get('host') or '?'} "
                     f"({beat}); up to {max(0.0, deadline - now):.0f}s more")
                if last_said is None:
                    # once per wait: leftover unstamped staging (a count; never swept here)
                    n_debris = unstamped_staging_count(home)
                    if n_debris:
                        echo(f"  note: {debris_line(n_debris)}")
                last_said = now
            time.sleep(min(poll, max(0.0, deadline - now)))
        sat = satisfying_epoch(home, invoked_ns, prior_eid, flags=my_flags, config_sha=my_sha,
                                runtime=my_runtime)
        if sat is not None:
            sat.update({"followed": True, "leader_pid": leader_pid})
            return sat
        # The builder failed, or published a scan that began before this invocation: build.
