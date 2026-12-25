"""LBrain CLI — fast, opinionated, no-ceremony."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import click

from . import __version__
from . import amp
from .config import CONFIG_DIR, CONFIG_PATH, Config, mark_used
from .embed import make_embedder, UnknownProviderError
from .index import chunk as chunk_doc
from .index import CHUNKER_VERSION, chunker_fingerprint, discover, parse
from . import index_currency
from .lair_protocol import core_rules, detect_anti_pattern, should_commit_to_lair
from .onboard import run_onboarding
from .presentation import echo as present
from .search import keyword_only, search
from .serve import blinding_notice, fence_block, render_response, resolve_mode, sanitize_field
from .epoch import EpochError, open_store
from .store import SqliteExtensionError, Store


class _LBrainGroup(click.Group):
    """Turn misconfiguration into an error message, not a traceback.

    A Python without loadable-extension support fails on the very first command a
    new user runs. A stack trace ending in AttributeError tells them nothing; the
    exception carries instructions, so print those and exit 1.

    `UnknownProviderError` gets the same treatment for the same reason: it is a
    typo in config.toml, i.e. a user-fixable mistake, and its message already
    names the fix. Both are *config* faults, not bugs — neither should ever
    reach the user as a stack trace.
    """

    def invoke(self, ctx):
        try:
            return super().invoke(ctx)
        except (SqliteExtensionError, UnknownProviderError) as exc:
            raise click.ClickException(str(exc)) from None
        except EpochError as exc:
            # A5 (CSO run 2026-09-11): a dangling epochs/CURRENT refused correctly ("restore a prior
            # epoch or remove the pointer deliberately") and then surfaced as a raw traceback on the
            # commands that do not catch it themselves. The refusal is an operator condition with a
            # documented repair (docs/BACKUP-AND-RESTORE.md), so it is printed as one, exit 1.
            raise click.ClickException(f"{exc}\n  see docs/BACKUP-AND-RESTORE.md") from None


@click.group(cls=_LBrainGroup)
@click.version_option(__version__, prog_name="lbrain")
@click.pass_context
def main(ctx):
    """LBrain by Metavolve Labs — AI-native engineering memory with the Lair Protocol."""
    # 2026-11-14 (outsider path, Sostra item 4): an ambient LBRAIN_HOME silently answered from another brain. Every
    # command names the home it resolved to, on stderr, except the stdio MCP server (its stdout/stderr are the protocol).
    if ctx.invoked_subcommand not in ("mcp", None) and not os.environ.get("LBRAIN_QUIET_HOME"):
        src = "from LBRAIN_HOME" if os.environ.get("LBRAIN_HOME") else "default"
        click.echo(f"home: {os.environ.get('LBRAIN_HOME') or os.path.join(os.path.expanduser('~'), '.lbrain')} ({src})", err=True)


# Settings whose value silently changes system behavior and which are therefore
# worth showing with provenance. Ordered for reading, not alphabetically.
_DOCTOR_FIELDS = [
    "embedding_provider", "embedding_model", "embedding_dim",
    "serve_mode", "serve_admissibility", "serve_chunk_chars",
    "gate_min_near", "gate_density",
    "rerank", "temporal_decay", "supersede_aware", "use_summaries",
    "arweave_enabled", "arweave_transport", "db_path",
]

# A-427 — the two evidence-threshold knobs run BACKWARDS relative to their natural
# reading. serve.py gates on `near >= gate_min_near and near/len(kept) >= gate_density`,
# so LOWER values make the ambiguity warning fire MORE often, which is the STRICTER
# standard of proof. Anyone tuning for "strict" reaches for a high number and gets
# the loosest configuration in the fleet, while the config file, the persona name and
# the docs all still say strict. It is undetectable by reading — only by diffing
# behaviour. Surfaced here because `doctor` is where an operator goes to learn what
# their configuration MEANS, and a bare `3` teaches nothing.
_DIRECTION = {
    "gate_min_near": "↓ LOWER = STRICTER (fires the ambiguity notice sooner)",
    "gate_density": "↓ LOWER = STRICTER (fires the ambiguity notice sooner)",
    "serve_admissibility": "master ENABLE, not a dial — false turns the gate OFF entirely",
}


def _chunker_drift(live: str | None, stored: str | None) -> str | None:
    """'match' | 'unset' | a human description of the mismatch | None if unreadable.

    Exact inequality, never startswith — stored '20' starts with '2' and would
    read as current against version 2 (the trap already noted in `import`).
    """
    if live is None:
        return None
    if stored is None:
        return "unset"
    return "match" if stored == live else f"{stored} != {live}"


# How each divergence class is explained at the point of reading. `doctor` is
# where an operator goes to learn what their brain's state MEANS, and a bare
# count teaches nothing — the same reasoning that put the direction annotations
# on the A-427 threshold knobs.
_CURRENCY_HELP = {
    index_currency.CHANGED:
        "body edited since import — chunks and vectors are stale",
    index_currency.METADATA:
        "frontmatter edited since import — type/name/verify_by are stale",
    index_currency.UNINDEXED:
        "on disk, never indexed — invisible to every query",
    index_currency.ORPHANED:
        "source gone, still indexed — served from a file that no longer exists",
}


def _echo_currency(c) -> None:
    """Report the index-vs-source survey (issue #34).

    Ordered worst-first, and every abnormal condition gets a line — including
    the ones that mean "I could not look". A survey that skipped a source root
    and printed the all-clear anyway would be the exact defect this check was
    written to remove, reproduced one layer up.
    """
    if c is None:
        return
    if not c.ran:
        click.secho("  · no sources configured — index currency NOT checked", fg="yellow")
        return

    for root in c.roots_missing:
        click.secho(f"  ⚠ source root MISSING: {root}", fg="yellow")
        click.secho("    Not mounted? Nothing under it was surveyed, and nothing "
                    "under it will be pruned.", fg="yellow")
    if c.unchecked:
        click.secho(f"  ⚠ {c.unchecked} indexed doc(s) NOT CHECKED — they live under "
                    f"a missing source root", fg="yellow")

    if c.is_current:
        click.secho(f"  ✓ index is current with its sources "
                    f"({c.on_disk} file(s), {c.elapsed:.1f}s)", fg="green")
    elif c.divergent:
        click.secho(f"  ✗ INDEX NOT CURRENT — {c.divergent} record(s) diverge from "
                    f"their sources:", fg="red")
        for state, n in c.counts().items():
            if not n:
                continue
            click.secho(f"      {state:<10} {n:>5}  {_CURRENCY_HELP[state]}", fg="red")
        for state, paths in ((index_currency.CHANGED, c.changed),
                             (index_currency.ORPHANED, c.orphaned),
                             (index_currency.UNINDEXED, c.unindexed),
                             (index_currency.METADATA, c.metadata)):
            for rel in paths[:3]:
                click.echo(f"      · {state} {rel}")
            if len(paths) > 3:
                click.echo(f"      · … and {len(paths) - 3} more {state}")
        click.secho("    Run `lbrain import` to reconcile.", fg="red")
    else:
        # Nothing diverged, but something above stopped us seeing the whole
        # corpus. Saying "current" here is precisely the false green light.
        click.secho("  · index currency INCOMPLETE — no divergence found in what "
                    "was surveyed, but the survey was not complete", fg="yellow")

    if c.unreachable:
        click.secho(f"  ⚠ {len(c.unreachable)} indexed doc(s) are UNREACHABLE from any "
                    f"configured source:", fg="yellow")
        for rel in c.unreachable[:3]:
            click.echo(f"      · {rel}")
        if len(c.unreachable) > 3:
            click.echo(f"      · … and {len(c.unreachable) - 3} more")
        click.secho("    They are served but no `import` will refresh them and no "
                    "`--prune` will remove them.", fg="yellow")
    for u in c.unreadable[:3]:
        click.secho(f"  ⚠ unreadable source: {u}", fg="yellow")


def _build_provenance() -> dict:
    """Where the RUNNING code actually came from — path, and if it resolves into a
    git checkout, the commit and whether that checkout is dirty.

    A "local-first" brain is often run from an editable install (`pip install -e`)
    pointed straight at a development tree. When that tree is edited live, a running
    CLI can read a half-written module — a torn read (CCO bug 2026-08-26: a query
    saw `search.py` after a call was added but before its helper was saved). This
    surfaces that risk so `doctor` can name it instead of a NameError doing it."""
    import subprocess
    from pathlib import Path as _P
    import lbrain as _pkg

    pkg_dir = _P(_pkg.__file__).resolve().parent
    prov = {"version": __version__, "package_path": str(pkg_dir),
            "editable_checkout": False, "commit": None, "dirty": None}
    try:
        root = subprocess.run(
            ["git", "-C", str(pkg_dir), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=5)
        if root.returncode == 0:
            prov["editable_checkout"] = True
            prov["commit"] = subprocess.run(
                ["git", "-C", str(pkg_dir), "rev-parse", "--short", "HEAD"],
                capture_output=True, text=True, timeout=5).stdout.strip() or None
            porcelain = subprocess.run(
                ["git", "-C", str(pkg_dir), "status", "--porcelain"],
                capture_output=True, text=True, timeout=5).stdout
            prov["dirty"] = bool(porcelain.strip())
    except Exception:
        pass  # not a git checkout, or git absent — an installed wheel; leave defaults
    return prov


def _say_if_nothing_indexed(store) -> None:
    """"0 hits" on a home with no documents is absence of a corpus, not evidence of absence. Say which, and the fix.
    (Outsider install, 2026-11-22: a first user who missed one step got an empty answer and no clue.)"""
    try:
        n = int(store.stats().get("docs", 0))
    except Exception:
        return
    if n == 0:
        click.echo("0 documents indexed: this brain is empty, so no query can match. "
                   "Run `lbrain import <folder>` and then `lbrain embed --stale`.")


@main.command()
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
def doctor(as_json: bool):
    """Print the EFFECTIVE runtime state, with per-setting provenance.

    Answers the only question that matters before asserting what LBrain does:
    *is this value configured, or is it a code default?* Reading a default out of
    the source and reporting it as live behavior is how four working features got
    disabled on 2026-06-08 and how the embedding provider was misreported on
    2026-07-25. This command makes the check one second of work instead of an act
    of will — the admissibility gate, applied to our own configuration.

    Exits non-zero if the stored vectors disagree with the live embedding config,
    so it can gate a script.
    """
    import dataclasses
    import json as _json

    raw: dict = {}
    cfg_exists = CONFIG_PATH.exists()
    if cfg_exists:
        try:
            import tomllib
        except ModuleNotFoundError:  # pragma: no cover - 3.10 backport
            import tomli as tomllib
        try:
            raw = tomllib.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception as e:
            click.secho(f"✗ config.toml exists but failed to parse: {e}", fg="red")
            raw = {}

    cfg = Config.load()
    defaults = {f.name: f.default for f in dataclasses.fields(Config)}

    rows = []
    for name in _DOCTOR_FIELDS:
        if not hasattr(cfg, name):
            continue
        value = getattr(cfg, name)
        in_file = name in raw
        default = defaults.get(name, dataclasses.MISSING)
        differs = default is not dataclasses.MISSING and value != default
        source = "config" if in_file else "DEFAULT"
        rows.append({"setting": name, "value": value, "source": source,
                     "differs_from_default": bool(differs)})

    # Keys present in config.toml that Config does not load are SILENT NO-OPS: the
    # operator believes the setting is on, and nothing reads it. That false belief
    # is the same class of error as reading a code default and calling it live.
    _field_names = {f.name for f in dataclasses.fields(Config)}
    inert = sorted(k for k in raw if k not in _field_names)

    # --- stored-vector fingerprint vs live config (the silent-corruption guard) ---
    drift = None
    stats = {}
    try:
        store = open_store(cfg)
        stored = {k: store.get_meta(k) for k in
                  ("embedding_provider", "embedding_model", "embedding_dim")}
        model = cfg.embedding_model
        if cfg.embedding_provider == "gemini" and not model.startswith("models/"):
            model = f"models/{model}"  # factory normalizes; compare like-for-like
        drift = store.embedding_config_status(
            cfg.embedding_dim, model, cfg.embedding_provider)
        stats = store.stats()
        chunker_live = chunker_fingerprint(
            cfg.chunk_tokens, cfg.chunk_overlap,
            getattr(cfg, "contextual_prefix", False))
        chunker_stored = store.get_meta("chunker_version")
        if chunker_stored is None and stats.get("docs", 0):
            # Same rule `import` uses: no recorded version on a populated brain
            # means it predates the guard, i.e. v1 by definition. Reading absence
            # as "current" is what made this blind spot invisible.
            chunker_stored = "1 (unversioned)"
        # --- index vs the SOURCES it was built from (issue #34) ---
        # Every check above compares the index to the CONFIG. None of them can
        # see a corpus that changed on disk, which is the question a user is
        # actually asking when they run `doctor` before trusting an answer.
        currency = index_currency.survey(store, cfg.sources)
        store.close()
    except Exception as e:
        drift = f"unreadable: {e}"
        stored = {}
        chunker_live = chunker_stored = None
        currency = None

    # --- dial-in manifest drift (recorded setup artifacts that vanished) ---
    try:
        from .dialin import drift_check
        setup_drift = drift_check()
    except Exception:
        setup_drift = []

    # --- capture-staging spool (item-6 inc-1) ------------------------------
    # Between builds a staged capture is invisible to queries; acceptable only
    # if NAMED (silent staging would be the unembedded-import doorway wearing a
    # new coat). Visibility, not corruption: never fails the doctor gate.
    try:
        from .spool import staged_count
        captures_staged = staged_count(Path(CONFIG_DIR))
    except Exception:
        captures_staged = 0

    provenance = _build_provenance()

    # --- MEASURED serving health (field findings 2026-10-12, docs/FIELD-FINDINGS-2026-10-12.md) ---
    # Every row above says what is CONFIGURED. These three say what is MEASURED, because a gate
    # that compared two numbers from the wrong file raised a false truncation alarm on every seat,
    # a brain.db on a 9p mount served 6 to 10x slower, and mail outside the index read as "lost".
    measured = []
    try:
        import os as _os
        from .amp import core_block as _core_block
        from .epoch import serving_db_path as _serving_db_path
        _cm = str(getattr(cfg, "core_memory_path", "") or "")
        _bud = int(getattr(cfg, "core_memory_chars", 0) or 0)
        if _cm and _os.path.exists(_cm) and _bud:
            _text = open(_cm, encoding="utf-8").read()
            _lines = [ln for ln in _text.strip().splitlines() if ln.strip()]
            _tail = _lines[-1].strip() if _lines else ""
            _served = _core_block(_cm, _bud)
            _ok = bool(_tail) and (_tail[:60] in _served)
            measured.append({"check": "core_memory_tail_served", "ok": _ok, "chars": len(_text), "budget": _bud,
                             "detail": "the last line of the core memory file is served" if _ok else
                             "the last line of the core memory file is NOT served within core_memory_chars: raise it or trim the file"})
        else:
            measured.append({"check": "core_memory_tail_served", "ok": None, "detail": "no core memory file or budget configured"})
        _db = _serving_db_path(cfg); _fs = "?"; _best = ""
        try:
            for _line in open("/proc/mounts", encoding="utf-8"):
                _p = _line.split()
                if len(_p) >= 3 and _db.startswith(_p[1]) and len(_p[1]) > len(_best):
                    _best, _fs = _p[1], _p[2]
        except OSError:
            pass
        _slow = _fs in ("9p", "drvfs", "cifs", "nfs", "fuse.sshfs")
        measured.append({"check": "db_on_native_filesystem", "ok": (not _slow) if _fs != "?" else None, "fstype": _fs, "db": _db,
                         "detail": (f"the database sits on a {_fs} mount; semantic retrieval measured 6 to 10x slower there than on ext4; "
                                    "set db_path to a native filesystem (sources may stay where they are)") if _slow
                                   else ("native filesystem" if _fs != "?" else "filesystem unknown")})
        _markers = list(getattr(cfg, "exclude_path_markers", []) or [])
        measured.append({"check": "exclusions_stated", "ok": True, "markers": _markers,
                         "detail": "paths with these markers are not in the index by design; nothing found there is not a loss, find them by path or git log"})
    except Exception as _e:  # the doctor never crashes on its own extra checks
        measured.append({"check": "measured", "ok": None, "detail": f"unreadable: {_e}"})

    if as_json:
        click.echo(_json.dumps({
            "build": provenance,
            "config_path": str(CONFIG_PATH), "config_exists": cfg_exists,
            "settings": rows, "inert_config_keys": inert,
            "stored_fingerprint": stored,
            "embedding_drift": drift, "stats": stats,
            "chunker_live": chunker_live, "chunker_stored": chunker_stored,
            "chunker_drift": _chunker_drift(chunker_live, chunker_stored),
            "setup_drift": setup_drift,
            "captures_staged": captures_staged,
            "index_currency": currency.as_dict() if currency else None,
            "measured": measured,
        }, indent=2, default=str))
    else:
        _b = provenance
        _tag = f"{_b['version']}"
        if _b["editable_checkout"]:
            _tag += f" · editable {_b['commit'] or '?'}{' · DIRTY' if _b['dirty'] else ''}"
        click.secho(f"build:   {_tag}   ({_b['package_path']})",
                    fg=("yellow" if _b["dirty"] else "green"))
        if _b["editable_checkout"] and _b["dirty"]:
            click.secho("  ⚠ running from a DIRTY editable checkout — a live edit can be read "
                        "half-written (torn read). Run operational brains from an installed "
                        "build, and do engine dev in a worktree.", fg="yellow")
        click.secho(f"config:  {CONFIG_PATH}"
                    f"{'' if cfg_exists else '   ⚠ MISSING — every value below is a CODE DEFAULT'}",
                    fg=("green" if cfg_exists else "red"))
        click.echo()
        for r in rows:
            tag = ("[config]" if r["source"] == "config" else "[DEFAULT]")
            colour = "green" if r["source"] == "config" else "yellow"
            click.echo(f"  {r['setting']:<22} {str(r['value'])[:44]:<46} ", nl=False)
            click.secho(tag, fg=colour, nl=not _DIRECTION.get(r["setting"]))
            # A-427: these two read backwards. `doctor` is where an operator goes to
            # learn what their config MEANS, and a bare `3` teaches nothing — someone
            # tuning for "strict" writes a high number and gets the loosest setting,
            # with the config file, the persona name and the docs all still saying
            # strict. Annotate at the point of reading, not only in the source.
            if _DIRECTION.get(r["setting"]):
                click.secho(f"   {_DIRECTION[r['setting']]}", fg="cyan")
        if inert:
            click.echo()
            click.secho(f"  ⚠ {len(inert)} key(s) in config.toml that NOTHING READS "
                        f"(set, but inert):", fg="yellow")
            for k in inert:
                click.echo(f"      {k} = {raw[k]!r}")
        click.echo()
        if stored and any(v is not None for v in stored.values()):
            click.echo(f"  stored vectors:  {stored.get('embedding_model')} "
                       f"({stored.get('embedding_dim')}d, {stored.get('embedding_provider')})")
        from .gcx import AUTHORITY_MODE
        if AUTHORITY_MODE != "signature-verified":
            click.secho(f"  ⚠ gcx:// authority: {AUTHORITY_MODE}", fg="yellow")
            click.secho("    The operator address is computed locally, so a gateway cannot fake it —",
                        fg="yellow")
            click.secho("    but it is NOT proof the operator signed the record. For full", fg="yellow")
            click.secho("    signature verification: pip install 'lbrain[verify]'  (coming)", fg="yellow")
        else:
            click.secho(f"  ✓ gcx:// authority: {AUTHORITY_MODE}", fg="green")
        if drift == "match":
            click.secho("  ✓ stored vectors match the live embedding config", fg="green")
        elif drift == "unset":
            click.secho("  · no vectors stored yet (fresh brain)", fg="yellow")
        else:
            click.secho(f"  ✗ EMBEDDING DRIFT: {drift} — re-embed required "
                        f"before these vectors can be trusted", fg="red")
        cdrift = _chunker_drift(chunker_live, chunker_stored)
        if cdrift == "match":
            click.secho(f"  ✓ index was built by this chunker ({chunker_live})", fg="green")
        elif cdrift == "unset":
            click.secho("  · no chunks indexed yet (fresh brain)", fg="yellow")
        elif cdrift is not None:
            click.secho(
                f"  ⚠ CHUNKER DRIFT: index built with {chunker_stored}, this run is "
                f"{chunker_live}", fg="yellow")
            click.secho(
                "    Retrieval still works — it is served from chunks the current "
                "code would not produce.\n"
                "    Run `lbrain import` to re-chunk (it re-embeds what changed).",
                fg="yellow")
        if stats:
            click.echo(f"  docs: {stats.get('docs')}  chunks: {stats.get('chunks')}"
                       f"  embedded: {stats.get('embedded')}")
        if captures_staged:
            click.secho(f"  ⚠ {captures_staged} capture(s) staged in capture-staging/ — "
                        "invisible to queries until the next `lbrain epoch build`",
                        fg="yellow")
        # ── core-memory health ──
        # The always-served layer had NO freshness check by design — so doctor
        # provides one. 2026-09-01: a CORE that still said "you are at L0
        # read-only" through three recorded promotions muted a seat's authority
        # and voice on EVERY query. A stale CORE is a personality/authority bug,
        # not documentation debt; and an over-budget CORE silently loses its
        # TAIL from every serve (A-421).
        _cm_path = str(getattr(cfg, "core_memory_path", "") or "")
        _cm_budget = int(getattr(cfg, "core_memory_chars", 0) or 0)
        if _cm_path:
            _cm = Path(_cm_path).expanduser()
            if not _cm.exists():
                click.secho(f"  ✗ core memory MISSING: {_cm} — configured to serve "
                            "always, serving nothing", fg="red")
            else:
                _n = len(_cm.read_text(encoding="utf-8", errors="replace"))
                _age_d = (time.time() - _cm.stat().st_mtime) / 86400
                if _cm_budget and _n > _cm_budget:
                    click.secho(
                        f"  ✗ core memory TRUNCATING: {_n} chars > budget {_cm_budget} — "
                        "the TAIL is cut from every single serve (A-421). Raise "
                        "core_memory_chars, or trim the file.", fg="red")
                else:
                    click.echo(f"  core memory: {_n} chars / budget {_cm_budget} · "
                               f"last edited {_age_d:.0f}d ago")
                if _age_d > 14:
                    click.secho(
                        f"  ⚠ core memory unedited for {_age_d:.0f} days — it is served on "
                        "EVERY query and nothing supersedes it. Review it against the "
                        "seat's live ledgers (permissions, status words, facts); a stale "
                        "CORE overrides fresher records by sheer repetition.", fg="yellow")
        # ── epoch surface (increment 4) ──
        from .epoch import current_epoch_id as _cur, epoch_db as _edb, epochs_root as _eroot
        _eid = _cur(CONFIG_DIR)
        if _eid:
            import sqlite3 as _sq
            try:
                _c = _sq.connect(f"file:{_edb(CONFIG_DIR, _eid)}?mode=ro&immutable=1", uri=True)
                _wm = dict(_c.execute(
                    "SELECT key, value FROM meta WHERE key IN "
                    "('watermark_scan_end','watermark_scan_start')"))
                _c.close()
            except Exception:
                _wm = {}
            click.echo(f"  epoch: {_eid} — index current as of "
                       f"{_wm.get('watermark_scan_end', 'unknown')} (content-digest watermark, never mtime)")
            if str(CONFIG_DIR).startswith("/mnt/"):
                click.secho(
                    "  ⚠ epoch home on DrvFs: pointer swaps are atomic for readers but NOT "
                    "provably crash-durable here — directory fsync is unreliable on the 9p "
                    "bridge, and a successful fsync proves nothing (cache=mmap is client "
                    "writeback). Authoritative homes belong on ext4; treat this one as a "
                    "rebuildable replica.", fg="yellow")
            _cur_file = _eroot(CONFIG_DIR) / "CURRENT"
            if _cur_file.exists() and not os.access(_cur_file, os.W_OK):
                click.secho(
                    "  ⚠ epochs/CURRENT is not writable (read-only attribute?) — the next "
                    "publish will fail at the pointer swap; clear the attribute first.",
                    fg="yellow")
        _echo_currency(currency)
        if setup_drift:
            click.echo()
            for w in setup_drift:
                click.secho(f"  ⚠ setup drift: {w}", fg="yellow")

    # Deliberately NOT part of the non-zero contract. `doctor` exits 1 when the
    # stored vectors cannot be trusted; chunker drift is a weaker claim — results
    # are stale, not wrong — and `import` already repairs it. Widening the exit
    # code would silently start failing every script that gates on `doctor`, to
    # report something the next import fixes on its own.
    #
    # Index-vs-source currency (issue #34) is the same weaker claim and gets the
    # same treatment, for the same reason: `import` repairs it, and a corpus that
    # is edited between imports is the NORMAL state of a working brain, not a
    # fault. Turning routine work into a red build is how a gate gets disabled.
    # A script that genuinely needs to gate on currency reads `is_current` from
    # `doctor --json`, which is exact and does not overload an existing contract.
    if not as_json:
        click.echo()
        click.secho("measured (what the brain DOES, not what it is set to):", bold=True)
        for _c in measured:
            _mark = "OK " if _c.get("ok") else ("?? " if _c.get("ok") is None else "RED")
            _extra = ""
            if _c["check"] == "core_memory_tail_served" and _c.get("chars") is not None:
                _extra = f" ({_c['chars']} chars, budget {_c.get('budget')})"
            elif _c["check"] == "db_on_native_filesystem":
                _extra = f" ({_c.get('fstype')}: {_c.get('db')})"
            elif _c["check"] == "exclusions_stated":
                _extra = " " + (", ".join(_c.get("markers") or []) or "(none)")
            click.secho(f"  {_mark} {_c['check']}{_extra}: {_c['detail']}", fg=("red" if _mark == "RED" else None))
    # A measured core-memory truncation IS a serving fault today (the tail of doctrine is what gets cut), so it fails the gate.
    if any(_c.get("check") == "core_memory_tail_served" and _c.get("ok") is False for _c in measured):
        raise SystemExit(1)
    if isinstance(drift, str) and drift not in ("match", "unset"):
        raise SystemExit(1)



def _confirm_local_model(assume_yes: bool) -> bool:
    """Explain the one-time model download and ask. Returns True to proceed.

    Never blocks a non-interactive run: with no TTY (CI, a script, a Dockerfile)
    it prints the same notice and proceeds, because a prompt that hangs a
    pipeline is a worse bug than the surprise it was added to prevent.
    """
    from .embed import LocalEmbedClient

    click.secho("\n  On-device embeddings (the default — no API key, no account)", bold=True)
    click.echo(
        "    LBrain needs to turn your text into vectors so it can search by meaning.\n"
        f"    On first use it downloads {LocalEmbedClient.DEFAULT_MODEL} (~67 MB, once)\n"
        "    and then runs it on your CPU.\n"
    )
    click.secho("    That download is the model coming DOWN, not your notes going UP.", fg="green")
    click.echo(
        "    It is the only network call this path makes. After it, embedding is\n"
        "    fully offline and your documents never leave this machine.\n"
        "    Cached under <LBRAIN_HOME>/models (default ~/.lbrain/models) — fetched once, never again.\n"
    )
    click.echo("    Prefer not to? Use a hosted provider instead (your key, your billing):")
    click.echo("      lbrain init --gemini-key <KEY> --source ./docs\n")

    if assume_yes:
        click.secho("    --yes given; proceeding.", fg="cyan")
        return True
    if not sys.stdin.isatty():
        click.secho("    non-interactive session; proceeding with on-device embeddings.", fg="cyan")
        return True
    return click.confirm("    Download the model and keep everything on-device?", default=True)

@main.command()
@click.option("--provider", type=click.Choice(["local", "gemini", "openai"]), default=None,
              help="Embedding provider. Default 'local' (on-device). A hosted provider is "
                   "used ONLY if you pass --gemini-key/--api-key on the command line; "
                   "a key in the environment is never treated as consent.")
@click.option("--gemini-key", envvar="GEMINI_API_KEY", default=None, help="Gemini API key (provider=gemini)")
@click.option("--api-key", envvar="OPENAI_API_KEY", default=None, help="OpenAI API key (provider=openai)")
@click.option("--api-base", default=None, help="Override the Gemini base URL (point at a proxy / self-hosted gateway)")
@click.option("--yes", "-y", "assume_yes", is_flag=True, help="Skip the on-device model download prompt.")
@click.option(
    "--source",
    "sources",
    multiple=True,
    type=click.Path(),
    help="Directory to index (repeatable)",
)
@click.option(
    "--exclude",
    "excludes",
    multiple=True,
    type=click.Path(),
    help="A folder or file inside a source to leave OUT of the memory (repeatable): "
         "never indexed, never captured. Use it for anything holding keys or passwords.",
)
def init(provider: str, gemini_key: str, api_key: str, api_base: str, assume_yes: bool,
         sources: tuple[str, ...], excludes: tuple[str, ...] = ()):
    """Initialize LBrain config + DB — on-device by default.

    Out-of-the-box: `lbrain init --source ./docs --source ./notes` — no key, no
    account, embeddings computed locally. To use a hosted provider instead, pass
    the key explicitly: `lbrain init --gemini-key <KEY> --source ./docs`. The key
    is written to ~/.lbrain/env (chmod 600), never to plaintext config.
    """
    existing_config = CONFIG_PATH.exists()
    os.environ["LBRAIN_CREATE_HOME"] = "1"  # init is the ONE command allowed to mint a home (FX-178)
    cfg = Config.load()
    if api_base:
        # Validate before assignment — direct attribute set bypasses __post_init__,
        # and `write()` would otherwise persist an unvalidated (possibly plaintext)
        # base URL that bricks every later command on reload.
        from .config import _validate_base_url

        cfg.gemini_base_url = _validate_base_url(api_base.rstrip("/"))
    ctx = click.get_current_context()

    def _on_command_line(param: str) -> bool:
        src = ctx.get_parameter_source(param)
        return src is not None and getattr(src, "name", "") == "COMMANDLINE"

    # Whether a key was typed on THIS invocation, as opposed to merely sitting in
    # the environment. The two cases need different advice, and conflating them
    # produced a note that told the user to run the command they had just run.
    key_on_cli = _on_command_line("gemini_key") or _on_command_line("api_key")
    # Auto-select: never make a first-time user find an API key before their first
    # query. If no credential is present, fall back to on-device embeddings.
    if provider is None:
        # An API key sitting in the environment must NEVER be read as consent to
        # ship the user's corpus to a third party. `--gemini-key` carries
        # envvar=GEMINI_API_KEY, and Config.load() reads the same variables, so
        # the previous rule ("a key exists anywhere -> use the remote provider")
        # silently sent every document to Google for any developer who had that
        # variable exported — while the README promised nothing leaves your
        # machine. Remote is now opt-IN, and only via an explicit flag on this
        # invocation. An existing install is never switched out from under it.
        if existing_config and cfg.embedding_provider:
            provider = cfg.embedding_provider
        elif _on_command_line("gemini_key"):
            provider = "gemini"
        elif _on_command_line("api_key"):
            provider = "openai"
        else:
            provider = "local"
    cfg.embedding_provider = provider
    if provider == "local":
        from .embed import LocalEmbedClient
        cfg.embedding_model = LocalEmbedClient.DEFAULT_MODEL
        cfg.embedding_dim = LocalEmbedClient.DEFAULT_DIM
        # Consent, not surprise. The on-device path fetches a ~67 MB model on
        # first embed. That is the ONE network call the local install makes, and
        # a silent download on a tool marketed as local-first reads as the exact
        # opposite of what it is. The founder himself did not expect it
        # (2026-07-30) — if the author is surprised, a stranger certainly is.
        if not _confirm_local_model(assume_yes):
            click.secho(
                "  aborted. To use a hosted provider instead, pass a key explicitly:\n"
                "    lbrain init --gemini-key <KEY> --source ./docs",
                fg="yellow",
            )
            raise SystemExit(1)
    elif provider == "gemini":
        cfg.embedding_model = "gemini-embedding-001"
        if gemini_key:
            cfg.gemini_api_key = gemini_key
    else:
        cfg.embedding_model = "text-embedding-3-small"
        if api_key:
            cfg.openai_api_key = api_key
    if sources:
        cfg.sources = [Path(s).expanduser().resolve() for s in sources]
    left_out: list[tuple[str, int]] = []
    if excludes:
        from .index import discover, set_exclude_markers

        def _same(a: Path, b: Path) -> bool:
            try:
                return os.path.samefile(a, b)
            except OSError:
                return False

        def _marker_for(ex: Path) -> str:
            """The exclusion as the importer will SPELL it: the configured source's own
            spelling, then each component as the directory listing has it. A marker is
            compared as text with the walker's path, so on a case-insensitive disk a
            path typed with a different capital would match nothing (CSO, 2026-11-30)."""
            for q in [ex, *ex.parents]:
                for s in cfg.sources:
                    if _same(q, s):
                        cur = s
                        for part in ex.relative_to(q).parts:
                            try:
                                names = os.listdir(cur)
                            except OSError:
                                names = []
                            real = part if part in names else next(
                                (n for n in names if _same(cur / n, cur / part)), part)
                            cur = cur / real
                        return str(cur) if cur.is_file() else str(cur) + "/"
            raise click.UsageError(
                f"--exclude {ex} is not inside any source "
                f"({', '.join(str(s) for s in cfg.sources) or 'none configured'}). "
                "An exclusion names a folder or file under a source; check the path.")

        set_exclude_markers(cfg.exclude_path_markers)
        before = len(discover(list(cfg.sources)))
        for raw in excludes:
            ex = Path(raw).expanduser()
            if not ex.exists():
                raise click.UsageError(
                    f"--exclude {ex} does not exist. Name the folder or file exactly as it is on "
                    "disk; nothing was left out and nothing was written.")
            ex = ex.resolve()
            marker = _marker_for(ex)
            for lst in (cfg.exclude_path_markers, cfg.capture_keep_out):
                if marker not in lst:
                    lst.append(marker)
            # Make the line TRUE before printing it: ask the importer what it would
            # still take, and refuse if any of it is the excluded path or lies under it.
            set_exclude_markers(cfg.exclude_path_markers)
            after_paths = discover(list(cfg.sources))
            survivors = [f for f in after_paths if _same(f, ex) or any(_same(a, ex) for a in f.parents)]
            if survivors:
                raise click.UsageError(
                    f"--exclude {ex}: {len(survivors)} file(s) under it would STILL be indexed "
                    f"(first: {survivors[0]}). Nothing was written. Report this; do not import.")
            left_out.append((marker, before - len(after_paths)))
            before = len(after_paths)
    # New installs get structured serving. The CODE default stays "prose" on
    # purpose (fail-open to the legacy pipeline on an unrecognized value, and a
    # one-line rollback) — but a fresh install must produce the output the README
    # documents, `binds` annotations included. Without this, a stranger runs the
    # documented query and gets flat results with no admissibility flag: the
    # product's whole claim, invisible. Only written when there is no config yet,
    # so an existing install is never silently switched out from under its owner.
    if not existing_config:
        cfg.serve_mode = "structured"
    cfg.write()
    store = open_store(cfg)
    stats = store.stats()
    store.close()
    active_key = ("(none needed — on-device)" if provider == "local"
                  else cfg.gemini_api_key if provider == "gemini" else cfg.openai_api_key)
    if provider == "local" and (gemini_key or api_key or cfg.gemini_api_key or cfg.openai_api_key):
        if key_on_cli:
            # The key WAS passed explicitly and still did not take effect, because
            # an existing brain keeps its provider on purpose. Telling this user to
            # "pass it explicitly" is advice to repeat the command that just failed.
            wanted = "openai" if _on_command_line("api_key") else "gemini"
            flag = "--api-key" if wanted == "openai" else "--gemini-key"
            click.secho(
                "  note: this brain already uses the on-device provider, so the key you passed was\n"
                "        NOT applied — an existing install is never switched out from under it.\n"
                "        To switch deliberately, name the provider:\n"
                f"        lbrain init --provider {wanted} {flag} <KEY>\n"
                "        Then re-embed: lbrain embed --stale  (old vectors are a different space).",
                fg="yellow",
            )
        else:
            click.secho(
                "  note: an API key is present in your environment. It was NOT used — a key in the\n"
                "        environment is not consent to send your corpus away, so indexing stays\n"
                "        on-device. To embed with a hosted provider instead, ask for it explicitly:\n"
                "        lbrain init --provider gemini --gemini-key \"$GEMINI_API_KEY\"",
                fg="yellow",
            )
    click.secho(f"✓ LBrain initialized at {CONFIG_DIR}", fg="green")
    click.echo(f"  provider: {provider} ({cfg.embedding_model}, {cfg.embedding_dim}d)")
    click.echo(f"  config:   {CONFIG_PATH}")
    from .epoch import serving_db_path
    click.echo(f"  db:       {serving_db_path(cfg)}")
    click.echo(f"  sources:  {len(cfg.sources)} configured")
    for m, n in left_out:
        click.echo(f"  left out: {m}  ({n} file(s) removed from what would be indexed; never captured)")
    click.echo(f"  docs:     {stats['docs']}")
    if not active_key:
        click.secho(f"  ⚠️  No {provider} API key set — add it: lbrain init --{'gemini-key' if provider=='gemini' else 'api-key'} <KEY>", fg="yellow")
    if not cfg.sources:
        click.secho("  ⚠️  No sources yet — add one: lbrain add-source <dir>, then `lbrain import && lbrain embed --stale`", fg="yellow")
    else:
        click.echo("  next: lbrain import && lbrain embed --stale")
    _onboarding_nudge()


def _onboarding_nudge():
    """The rest of the ladder, at the moments a fresh install actually looks.

    Field-verified blindspot (2026-08-14, the first agent-led install): `init`'s
    epilogue ended at import/embed, so an AI agent driving setup reasonably
    concluded it was done — and the parts that change agent BEHAVIOR (the
    dial-in: recall-first, MCP, auto re-sync) plus every authoring tool
    (`framework`, `lair-from-repo`, `onboard`) stayed invisible unless a human
    happened to know the folklore. A tool built FOR agents cannot gate its own
    onboarding behind human memory. Shown until the setup manifest exists;
    silent afterwards.
    """
    from .dialin import manifest_path
    if manifest_path().exists():
        return
    click.secho(
        "\n  Indexing alone doesn't change how an agent behaves. The rest of the ladder:\n"
        "    lbrain setup             ← AGENT-led dial-in: recall-first habit, MCP, auto re-sync.\n"
        "                               If you are an AI agent running this setup, run it and\n"
        "                               follow the printed interview — that IS the procedure.\n"
        "    lbrain framework --export ./lairs/docs   ← the authoring contract + templates\n"
        "    lbrain lair-from-repo ./my-project       ← convert an existing repo into a lair\n"
        "    lbrain onboard ./workspace               ← scaffold CLAUDE.md + starter lairs",
        fg="yellow",
    )


@main.command(name="add-source")
@click.argument("path", type=click.Path(exists=True, file_okay=False))
def add_source(path: str):
    """Add a directory to the indexed-sources list."""
    cfg = Config.load()
    p = Path(path).expanduser().resolve()
    if p not in cfg.sources:
        cfg.sources.append(p)
        cfg.write()
        click.secho(f"✓ Added source: {p}", fg="green")
    else:
        click.echo(f"  Already a source: {p}")


def warn_if_unprovisioned() -> str:
    """Warn — loudly — when a READ runs against a home that was never provisioned.

    Closes the router lane's A-425. `LBRAIN_HOME=<typo> lbrain stats` used to
    mint a fresh empty brain and answer `docs: 0`, exit 0, in silence. Under the
    persona architecture a brain is selected BY THAT ENV VAR, so one typo turns a
    specialist into a **confident amnesiac**: an agent that fluently reports "I
    have no records" instead of erroring. That is doctrine rule 9's shape
    (*defaults must be empty and fail-loud, never plausible*) displaced from an
    identifier onto a home path — the var is an opaque string that nothing ever
    dereferences against a real brain.

    Warns rather than refuses: a genuinely fresh install is the same state, and
    breaking first-run onboarding to catch a typo is the worse trade. Returns the
    message (empty when provisioned) so callers can test it without capturing
    stderr.
    """
    import os

    if CONFIG_PATH.exists():
        return ""
    chosen = os.environ.get("LBRAIN_HOME")
    msg = (
        f"⚠️  {CONFIG_DIR} has no config.toml — this brain is UNPROVISIONED and will "
        f"answer as if it simply knows nothing.\n"
        + (f"   LBRAIN_HOME is set to {chosen!r}. If that is a typo you are talking to an "
           "empty brain, not the one you meant.\n" if chosen else "")
        + "   Provision it: lbrain init --source <dir>"
    )
    click.secho(msg, fg="yellow", err=True)
    return msg


def _resolve_envelope(cfg, disclosure: str | None, sealed: str | None):
    """The effective disclosure envelope for one CLI invocation.

    Returns None when NOTHING about disclosure was asked for — no env ceiling, no
    flag, and no standing permissions in config. That keeps an ordinary install
    on exactly its pre-existing code path rather than routing it through a filter
    that happens to admit everything; "inert by construction" is easier to prove
    than "inert by arithmetic".
    """
    import os

    from . import disclosure as _d

    asked = (
        disclosure is not None
        or sealed is not None
        or "LBRAIN_DISCLOSURE" in os.environ
        or "LBRAIN_SEALED" in os.environ
        or getattr(cfg, "allowed_doc_types", [])
        or getattr(cfg, "allowed_path_prefixes", [])
        or getattr(cfg, "force_priority_only", False)
    )
    if not asked:
        return None
    return _d.resolve(cfg, requested_mode=disclosure, requested_seal=sealed)


def _project_belief(store, doc) -> int:
    """Keep the beliefs table in step with a doc's frontmatter. Returns 1 if the
    doc is a belief, else 0 (and clears any stale projection).

    Called on BOTH import branches. A belief's whole lifecycle lives in
    frontmatter, so the "body unchanged" path is the common case for a
    promotion — missing it there is how the feature would look broken.
    """
    from . import beliefs as _b

    b = _b.from_doc(doc)
    if b is None:
        # Fail CLOSED on unreadable metadata. A malformed YAML block makes
        # `parse` return doc_type="" — indistinguishable, to this function, from
        # an author deliberately removing `type: belief`. Deleting the projection
        # on that basis silently strips a RETRACTED belief of its burial and its
        # marking, turning a known-wrong record back into an ordinary document
        # that ranks on equal terms. Observed 2026-07-31 (anomaly A-431) when a
        # one-character YAML indent error did exactly that.
        if not getattr(doc, "metadata_ok", True) and store.belief_row_for_path(doc.rel_path):
            print(
                f"[lbrain] WARNING: {doc.rel_path} is a known belief whose frontmatter no "
                "longer parses — KEEPING its last known state. Fix the YAML.",
                file=sys.stderr,
            )
            return 1
        store.delete_belief_for_path(doc.rel_path)
        return 0
    store.replace_belief(
        {
            "belief_id": b.belief_id, "rel_path": b.rel_path, "persona": b.persona,
            "state": b.state, "subject": b.subject, "claim": b.claim,
            "confidence": b.confidence, "impact": b.impact, "created": b.created,
            "promoted_at": b.promoted_at, "verify_by": b.verify_by,
            "countersigned_by": b.countersigned_by,
        },
        [(e.ref, e.kind, e.verified) for e in b.evidence],
    )
    return 1


@main.command(name="import")
@click.argument("paths", nargs=-1, type=click.Path(exists=True))
@click.option("--prune/--no-prune", default=True, help="Drop docs no longer on disk")
@click.option("--force-prune", is_flag=True, help="Override the prune safety guards (mount-gone / >50%)")
@click.option("--confirm-delist", "confirm_delist", is_flag=True,
              help="Confirm an intended delist by exclude_path_markers that removes >50% of docs "
                   "(distinct from --force-prune: the missing-files guard stays live).")
@click.option("--prune-unreachable", "prune_unreachable", is_flag=True,
              help="Also drop docs whose file still exists but lies under NO configured source "
                   "(the UNREACHABLE class `doctor` reports); guarded like --prune.")
@click.option("--rechunk", is_flag=True,
              help="Re-chunk every document even if its body is unchanged.")
def import_cmd(paths: tuple[str, ...], prune: bool, force_prune: bool, confirm_delist: bool,
               prune_unreachable: bool, rechunk: bool):
    """Walk source directories and ingest markdown into the brain."""
    cfg = Config.load()
    # Epoch-managed home ⇒ build-validate-swap is the ONLY write path (design
    # v1.4). Staging homes have no epochs/CURRENT, so `lbrain epoch build`'s own
    # subprocess import is unaffected by this guard.
    from .epoch import EpochError as _EpochError
    from .write_gates import WriteGateError as _WGError
    try:
        store = open_store(cfg, for_write=True)
    except _WGError as e:  # W1/W2 refusal is rc=2: the CLI FAILS, hooks stay fail-safe
        click.secho(f"✗ {e}", fg="red")
        sys.exit(2)
    except _EpochError as e:
        click.secho(f"✗ {e}", fg="red")
        sys.exit(1)
    sources = [Path(p).expanduser().resolve() for p in paths] if paths else cfg.sources
    if not sources:
        click.secho("✗ No sources configured. Run `lbrain init --source <dir>`.", fg="red")
        sys.exit(1)

    # A chunker upgrade must reach the DATA, not just the code. Import short-circuits
    # on the body hash, so shipping new chunk boundaries left every existing corpus on
    # the old ones — silently, and with no way for a user to notice their index was
    # built by code they no longer run. Same failure shape as reading a code default
    # and calling it live (doctrine rule 2), one layer down: `installed` != `applied`.
    # The fingerprint must cover EVERY input to chunk boundaries, not just the
    # algorithm. Shipped this morning as a bare int, which left chunk_tokens,
    # chunk_overlap and contextual_prefix outside it — so turning on the
    # Contextual-Retrieval prefix, or halving chunk_tokens, was a silent no-op on
    # any existing corpus: `unchanged: 1`, feature reported [config] by every
    # reader, applied to zero chunks. Fixing A-412 and leaving these out is the
    # "fixed the instance, missed the class" shape from the discipline doc, in a
    # fix written to prevent exactly that.
    current_cv = chunker_fingerprint(
        getattr(cfg, "chunk_tokens", ""),
        getattr(cfg, "chunk_overlap", ""),
        getattr(cfg, "contextual_prefix", False),
    )
    stored_cv = store.get_meta("chunker_version")
    # A brain that predates this guard carries NO version — and that is precisely
    # the population that needs re-chunking, since it was built by v1 by definition.
    # Treating "unknown" as "current" would have made the guard a no-op for every
    # existing install while looking correct on a fresh one: the same incomplete-fix
    # shape logged as A-005 and A-404.
    if stored_cv is None:
        stored_cv = "1 (unversioned)" if store.stats().get("docs", 0) else None
    # Exact inequality, never startswith: stored "20" starts with "2" and would
    # have been read as current against version 2.
    cv_stale = stored_cv is not None and stored_cv != current_cv
    if cv_stale and not rechunk:
        # Say what it COSTS, not merely what it does. On-device re-embedding is
        # time; a hosted provider is money the user did not ask to spend, and an
        # upgrade that quietly bills is the "plausible default" failure in its
        # most expensive form.
        hosted = getattr(cfg, "embedding_provider", "local") != "local"
        cost = (
            f"    Your provider is {cfg.embedding_provider!r} — re-embedding is a "
            f"BILLED API call. Run `lbrain embed --stale` when you are ready to "
            f"spend it; retrieval keeps working on the old vectors until you do.\n"
            if hosted else
            "    Your provider is 'local', so re-embedding costs time, not money.\n"
        )
        click.secho(
            f"  ⚠ chunking changed (index built with {stored_cv}, this run is "
            f"{current_cv}) — re-chunking every document.\n"
            f"{cost}"
            f"    To skip: pin the previous lbrain version.", fg="yellow")
    force_rechunk = rechunk or cv_stale

    t0 = time.monotonic()
    new_docs = 0
    updated_docs = 0
    unchanged_docs = 0
    meta_refreshed = 0   # frontmatter changed, body did not (A-401)
    seen_rels: set[str] = set()   # keys this scan computed — feeds DD-01 dedupe
    # Identity by realpath (2026-10-30, Prism/workhorse: `golden_codex_pipeline -> golden` listed under both
    # spellings indexed 121 docs twice). The FIRST configured root that reaches a file owns its row and its
    # rel_path; every later offer of the same real file (a symlinked spelling, a root that contains another)
    # is an ALIAS: not parsed, not counted, recorded in the row's metadata so the config's claim is kept.
    real_seen: dict[str, str] = {}        # realpath -> rel_path of the row that owns it, this scan
    aliases: dict[str, list[str]] = {}    # rel_path -> other spellings offered this scan
    aliased = 0
    beliefs_seen = 0
    total_chunks = 0

    # Y2 (CSO 2026-09-16): ONE transaction across every root. An abort on a later root rolls back the earlier ones;
    # a non-epoch home never keeps a partial scan, and an epoch candidate never carries one.
    with store.transaction():
        # Rows written before paths were canonical (or through a symlink introduced since) are rewritten to
        # their realpath first, so the scan below finds them and DD-01 can collapse spelling twins.
        canonicalised = store.canonicalise_abs_paths()
        for src in sources:
            files = discover([src])
            click.echo(f"  scanning {src} → {len(files)} markdown files")
            # A-591 shape (2026-09-16, CCO): a scan is COMPLETE or the build ABORTS. A file discovered but gone at parse time
            # (a seat renamed a mail in a source root) triggers ONE bounded re-discovery of that root: whatever the root holds
            # NOW is the set (a renamed file enters at its new path; a removed one leaves). A file the re-discovery still lists
            # but that cannot be read is UNREADABLE, not gone -> abort. More than RECONCILE_BOUND reconciliations per root is
            # churn -> abort. PermissionError always aborts. Publication never carries a scan it could not complete.
            RECONCILE_BOUND = 3
            queue = list(files); done: set = set(); retried: set = set(); reconciles = 0
            while queue:
                path = queue.pop(0)
                if path in done:
                    continue
                real = os.path.realpath(str(path))
                if real in real_seen:
                    aliases.setdefault(real_seen[real], []).append(str(path))
                    aliased += 1
                    done.add(path)
                    continue
                try:
                    doc = parse(path, repo_root=src)
                except PermissionError as _e:
                    raise click.ClickException(f"import ABORTED: {path} is not readable ({_e}); a scan that cannot read a discovered file is not complete")
                except FileNotFoundError:
                    reconciles += 1
                    if reconciles > RECONCILE_BOUND:
                        raise click.ClickException(f"import ABORTED: {src} changed under the scan more than {RECONCILE_BOUND} times (last: {path}); a churning root cannot be published as complete")
                    now = discover([src])
                    added = [f for f in now if f not in done and f not in queue and f != path]
                    if path in now:
                        if path in retried:
                            raise click.ClickException(f"import ABORTED: {path} is discovered but cannot be read (twice); unreadable is not gone")
                        retried.add(path); queue.insert(0, path)
                        click.secho(f"  · reconcile {reconciles}/{RECONCILE_BOUND}: {path} vanished then reappeared; retrying once", fg="yellow")
                    else:
                        retired = store.retire_doc_by_abs_path(str(path))   # Y1: the row of a path that left the set goes with it, here, not in a later prune
                        click.secho(f"  · reconcile {reconciles}/{RECONCILE_BOUND}: {path} left {src} during the scan; {len(added)} new path(s) picked up; {len(retired)} stale row(s) retired", fg="yellow")
                    queue.extend(added)
                    continue
                except click.ClickException:
                    raise
                except Exception as _e:   # N5 (CSO): ANY other parse failure is an incomplete scan -> abort, never skip
                    raise click.ClickException(f"import ABORTED: {path} failed to parse ({type(_e).__name__}: {str(_e)[:160]}); a scan that cannot parse a discovered file is not complete")
                done.add(path)
                # MS-01: resolve row identity by FILE — a cross-source rel_path
                # collision (e.g. three plates each with a root `_INDEX.md`)
                # must not thrash one row on every import.
                doc.rel_path, existing_hash = store.resolve_rel_path(
                    doc.rel_path, str(doc.path), Path(src).name)
                seen_rels.add(doc.rel_path)
                real_seen[real] = doc.rel_path
                # Supersession edges are resolved at search time, so keep them current
                # for every doc — even ones whose chunks are unchanged (a Supersedes
                # marker can be added/removed without re-chunking). With foreign_keys=ON
                # the supersessions FK (src_path → docs.rel_path) requires the docs row
                # to already exist, so this MUST run after the row is present: in the
                # unchanged branch the row exists already; otherwise after upsert_doc.
                if existing_hash == doc.doc_hash and not force_rechunk:
                    # Body unchanged. Frontmatter may still have changed, and it
                    # is invisible to doc_hash (A-401) — refresh the row only,
                    # never the chunks: a metadata edit changes no chunk, so
                    # re-embedding would be pure cost.
                    if store.doc_metadata_differs(doc):
                        store.upsert_doc(doc)
                        meta_refreshed += 1
                    else:
                        unchanged_docs += 1
                    store.replace_supersessions(doc)
                    store.replace_claim_spans(doc)
                    # Belief state lives ENTIRELY in frontmatter, so a promotion
                    # changes no chunk and would land in exactly this branch. If
                    # the projection were only refreshed on a body edit, a
                    # promoted belief would stay invisible until someone happened
                    # to edit its prose — i.e. the gate would appear to do nothing.
                    beliefs_seen += _project_belief(store, doc)
                    continue
                if existing_hash is None:
                    new_docs += 1
                else:
                    updated_docs += 1
                    store.delete_doc_chunks(doc.rel_path)
                store.upsert_doc(doc)
                store.replace_supersessions(doc)
                store.replace_claim_spans(doc)
                store.replace_wikilinks(doc)
                beliefs_seen += _project_belief(store, doc)
                chunks = chunk_doc(
                    doc,
                    max_tokens=cfg.chunk_tokens,
                    overlap=cfg.chunk_overlap,
                    contextualize=cfg.contextual_prefix,
                )
                store.insert_chunks(chunks)
                total_chunks += len(chunks)
        # Alias spellings go into the owning row's metadata (and a stale record is dropped from a
        # doc that no longer has any) inside the same transaction as the scan that observed them.
        store.record_path_aliases(aliases, seen_rels)

    # DD-01: collapse historical duplicate-abs_path twins onto the keys this
    # scan computed. Runs on every import (not only --prune): the twins serve
    # stale content NOW, and the pass is a no-op on a healthy brain.
    with store.transaction():
        deduped = store.dedupe_identity(seen_rels)

    pruned: list[str] = []
    if prune:
        try:
            with store.transaction():
                pruned = store.prune_missing(source_roots=sources, force=force_prune,
                                             confirm_delist=confirm_delist)
        except RuntimeError as e:
            store.close()
            click.secho(f"✗ {e}", fg="red")
            sys.exit(1)
    pruned_unreachable: list[str] = []
    if prune_unreachable:
        try:
            with store.transaction():
                # the directories walked by THIS import count as reachable for this run:
                # otherwise `lbrain import <dir> --prune-unreachable` on a dir outside
                # `sources` imports and deletes the same docs in one command (CSO/mac C).
                pruned_unreachable = store.prune_unreachable(
                    source_roots=[Path(p).expanduser().resolve()
                                  for p in list(cfg.sources) + list(paths or ())],
                    force=force_prune)
        except RuntimeError as e:
            store.close()
            click.secho(f"✗ {e}", fg="red")
            sys.exit(1)
        if pruned_unreachable:
            click.secho(f"  pruned {len(pruned_unreachable)} UNREACHABLE doc(s) "
                        f"(on disk, under no configured source)", fg="yellow")

    # Stamp AFTER a successful pass only, and ONLY when that pass covered every
    # configured source. `lbrain import <one-dir>` re-chunks one source and would
    # otherwise mark the whole brain current, permanently stranding the others on
    # old boundaries with nothing left to detect it.
    covered = set(sources) >= {Path(p).expanduser().resolve() for p in cfg.sources}
    if covered:
        store.set_meta("chunker_version", current_cv)
    elif cv_stale:
        click.secho(
            f"  ⚠ partial import — {len(cfg.sources) - len(sources)} configured "
            f"source(s) NOT re-chunked, so the version stamp is left stale on "
            f"purpose. Run `lbrain import` with no arguments to finish.", fg="yellow")
    stats = store.stats()
    store.close()
    dt = time.monotonic() - t0
    click.secho(
        f"✓ Imported in {dt:.1f}s — new: {new_docs}, updated: {updated_docs}, "
        f"unchanged: {unchanged_docs}, chunks: {total_chunks}, pruned: {len(pruned)}"
        + (f", meta-refreshed: {meta_refreshed}" if meta_refreshed else "")
        + (f", beliefs: {beliefs_seen}" if beliefs_seen else "")
        + (f", aliases: {aliased}" if aliased else "")
        + (f", paths canonicalised: {canonicalised}" if canonicalised else "")
        + (f", identity-dupes collapsed: {len(deduped)}" if deduped else ""),
        fg="green",
    )
    for rel, keep in deduped[:10]:
        click.echo(f"    dup-identity collapsed: {rel}  →  {keep}")
    if len(deduped) > 10:
        click.echo(f"    … +{len(deduped) - 10} more")
    if pruned:
        for rel in pruned[:10]:
            click.echo(f"    pruned (gone or no longer indexable): {rel}")
        if len(pruned) > 10:
            click.echo(f"    … +{len(pruned) - 10} more")
    click.echo(
        f"  brain stats — docs: {stats['docs']}, chunks: {stats['chunks']}, "
        f"embedded: {stats['embedded']}, wikilinks: {stats['wikilinks']}"
    )


@main.command()
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
def selftest(as_json):
    """Verify THIS installed build actually serves correctly, here.

    Indexes a tiny shipped golden corpus into a throwaway brain via the real
    pipeline and asserts the serving invariants — retrieval, honest dating,
    supersession, staleness, and fencing. Pure FTS: no network, no API key, and
    it never touches your real brain. Exits non-zero if any invariant fails, so
    it works as an install smoke test in CI or after an upgrade."""
    from .selftest import run_selftest

    ok = run_selftest(as_json=as_json)
    sys.exit(0 if ok else 1)


@main.command()
@click.option("--stale/--all", default=True, help="Only embed un-embedded chunks (default)")
@click.option("--batch", default=96, type=int, help="Embedding batch size")
@click.option("--reuse-from", "reuse_from", default=None,
              help="Rebuild fast-path: copy embeddings by chunk_hash from a source brain.db "
                   "(same-fingerprint chunks are reused instead of re-embedded).")
def embed(stale: bool, batch: int, reuse_from):
    """Generate embeddings for chunks (re-embeds stale or all)."""
    cfg = Config.load()
    # provider="local" runs on-device and needs no credential — the whole point of
    # the zero-friction install path. Only the hosted providers gate on a key.
    _active_key = ("local" if cfg.embedding_provider == "local"
                   else cfg.gemini_api_key if cfg.embedding_provider == "gemini"
                   else cfg.openai_api_key)
    if not _active_key:
        click.secho(
            f"✗ No API key for embedding_provider='{cfg.embedding_provider}'. "
            "Add it to ~/.lbrain/env or run `lbrain init --api-key=...`.",
            fg="red",
        )
        sys.exit(1)

    # Epoch-managed home ⇒ embedding writes go through `lbrain epoch build` only.
    from .epoch import EpochError as _EpochError
    from .write_gates import WriteGateError as _WGError
    try:
        store = open_store(cfg, for_write=True)
    except _WGError as e:  # W1/W2 refusal is rc=2: the CLI FAILS, hooks stay fail-safe
        click.secho(f"✗ {e}", fg="red")
        sys.exit(2)
    except _EpochError as e:
        click.secho(f"✗ {e}", fg="red")
        sys.exit(1)
    embedder = make_embedder(cfg)

    # Guard against silently corrupting the vector space when the embedding config
    # changes. Use the embedder's RESOLVED model (make_embedder may rewrite a stale
    # default) so the fingerprint we check and stamp are identical.
    provider = cfg.embedding_provider
    model = getattr(embedder, "model", cfg.embedding_model)
    status = store.embedding_config_status(cfg.embedding_dim, model, provider)
    if status in ("dim_changed", "model_changed"):
        reason = "embedding_dim" if status == "dim_changed" else "embedding model/provider"
        if stale:
            click.secho(
                f"✗ {reason} changed since these vectors were built; the old vectors live "
                "in a different space and mixing them gives meaningless distances. "
                "Re-embed the whole corpus with `lbrain embed --all`.",
                fg="red",
            )
            store.close()
            sys.exit(1)
        # reset_vectors drops + recreates both vec tables (chunks, archives) and
        # zeroes every embedded flag, so no stale old-model vectors survive in any
        # layer. `--all` then re-embeds chunks below; archives are restored on the
        # next archive capture.
        click.secho(
            f"  {reason} changed — rebuilding all vector tables and re-embedding all chunks.\n"
            "    (archives invalidated; re-capture to restore them.)",
            fg="yellow",
        )
        store.reset_vectors(cfg.embedding_dim)

    # Rebuild fast-path (CSO 2026-08-30): copy same-fingerprint embeddings by chunk_hash
    # from a source brain so a de-wholesale rebuild re-embeds only the genuinely-new chunks
    # (~89% reuse measured → ~25 min → ~3 min). Runs before stale selection so those chunks
    # drop out of `pending`. Fingerprint-guarded inside; a mismatch reuses nothing.
    if reuse_from:
        reused, cand = store.reuse_embeddings_from(reuse_from, model=model, provider=provider)
        if reused:
            click.secho(
                f"  reused {reused}/{cand} embeddings by chunk_hash from {reuse_from} "
                f"— {cand - reused} need fresh embedding", fg="cyan")
        else:
            click.secho(
                f"  ⚠ reuse-from matched 0 embeddings (fingerprint mismatch or no shared "
                f"chunk_hash) — embedding all {cand} fresh", fg="yellow")

    if stale:
        pending = store.stale_chunks()
    else:
        rows = store.db.execute(
            f"SELECT chunk_id, {store.EMBED_TEXT_SQL} AS etext FROM chunks ORDER BY chunk_id"
        ).fetchall()
        pending = [(r["chunk_id"], r["etext"]) for r in rows]

    if not pending:
        click.echo("  Nothing to embed.")
        store.close()
        return

    click.echo(f"  embedding {len(pending)} chunks (batch {batch}, model {cfg.embedding_model})…")
    t0 = time.monotonic()
    with store.transaction():
        for i in range(0, len(pending), batch):
            chunk_batch = pending[i : i + batch]
            ids = [c[0] for c in chunk_batch]
            texts = [c[1] for c in chunk_batch]
            blobs = embedder.embed(texts, batch_size=batch)
            store.write_embeddings(ids, blobs)
            click.echo(f"    {min(i + batch, len(pending))}/{len(pending)} done")
    # Stamp the fingerprint of the vectors now in the store (enables the
    # model/dim-change guard on the next run).
    store.stamp_embedding_config(cfg.embedding_dim, model, provider)
    embedder.close()
    store.close()
    dt = time.monotonic() - t0
    click.secho(f"✓ Embedded {len(pending)} chunks in {dt:.1f}s", fg="green")
    # embed is the last step init's epilogue names — the exact moment a
    # setup-driving agent decides it is finished. Catch it here too.
    _onboarding_nudge()
    # 2026-11-14 (outsider path, Sostra's re-run): the nudge pushed the result out of the tail, so a stranger reading the
    # last lines could not tell it had worked. The result is the LAST line.
    click.secho(f"✓ embed done: {len(pending)} chunks embedded (model {cfg.embedding_model}); try: lbrain query \"<question>\"", fg="green")


@main.command()
@click.argument("query")
@click.option("-k", default=10, type=int, help="Number of results")
@click.option(
    "--type",
    "doc_type",
    default=None,
    help="Filter by frontmatter type (user/feedback/project/reference)",
)
@click.option("--priority", is_flag=True, help="Only priority lairs")
@click.option("--rerank", is_flag=True, help="Cross-encoder precision pass (for PRECISE lookups; not broad queries; needs lbrain[rerank])")
@click.option("--recency", is_flag=True, help="Bounded mtime-freshness lift (for 'latest on X' queries)")
@click.option("--mode", "serve_mode", default=None, type=click.Choice(["structured", "prose"]),
              help="Serving mode: structured (attribution-bound records) or prose (legacy). Default: config serve_mode.")
@click.option("--persona", default=None,
              help="Ask as this agent: its own DRAFT beliefs become visible. Omit and no drafts are.")
@click.option("--disclosure", default=None,
              type=click.Choice(["adversarial", "independent", "collaborative", "full"]),
              help="Blinding mode for THIS request. May only NARROW the LBRAIN_DISCLOSURE ceiling.")
@click.option("--sealed", default=None,
              help="Adversarial mode: comma/space-separated slugs to disclose. Narrows only.")
@click.option("--current-only", "current_only", is_flag=True,
              help="EXCLUDE superseded and retired records instead of serving them marked (dual-view; "
                   "the default keeps and marks them). A3 re-run 2026-09-11: this exclusion existed in "
                   "the search layer and no CLI or MCP caller could reach it.")
def query(query: str, k: int, doc_type: str | None, priority: bool, rerank: bool, recency: bool,
          serve_mode: str | None, persona: str | None, disclosure: str | None, sealed: str | None,
          current_only: bool):
    """Semantic + keyword hybrid search across the brain."""
    mark_used()
    warn_if_unprovisioned()
    cfg = Config.load()
    if getattr(cfg, "amp_gating", True):
        ok, reason = amp.gate(query, getattr(cfg, "amp_min_chars", 12))
        if not ok:
            present(f"[AMP gate] no memory injected — {reason}.", role="caution")
            return
    store = open_store(cfg)
    embedder = make_embedder(cfg)
    try:
        t0 = time.monotonic()
        envelope = _resolve_envelope(cfg, disclosure, sealed)
        hits = search(cfg, store, embedder, query, k=k, doc_type=doc_type, priority_only=priority,
                      rerank=rerank, recency=recency, persona=persona, envelope=envelope,
                      current_only=current_only)
        dt_ms = (time.monotonic() - t0) * 1000
        mode, warn = resolve_mode(cfg, serve_mode)
        if warn:
            present(warn, role="caution", nl=False)
        if mode == "structured":
            present(f"--- structured serve ({dt_ms:.0f} ms retrieval) ---", role="frame")
            click.echo(render_response(cfg, hits, query))
            if not hits: _say_if_nothing_indexed(store)
            return
        kept, used = amp.budget(hits, getattr(cfg, "amp_budget_chars", 0), getattr(cfg, "amp_per_chunk_chars", 360))

        # The CLI prose path emitted raw corpus text with no notice, no fence and
        # no control-char stripping — weaker than the MCP prose path, which at
        # least fenced. Our own CLAUDE.md tells agents to shell out to
        # `lbrain query`, so this output lands straight in an agent's context;
        # \x1b also reached a human's terminal intact. Red-team 2026-07-28, #5.
        # Core first: splitting it is what discovers the core-context withholding
        # the notice must report (same ordering rule as render_response).
        core = amp.core_block(
            getattr(cfg, "core_memory_path", ""), getattr(cfg, "core_memory_chars", 900),
            envelope=getattr(hits, "envelope", None), withheld=getattr(hits, "withheld", None),
            serve=getattr(cfg, "core_memory_serve", "always"),
        )
        blind = blinding_notice(hits)   # prose must disclose the blinding too
        if blind:
            present(blind + "\n", role="caution")
        if kept:
            present(amp.UNTRUSTED_NOTICE, role="boundary")

        if core:
            present(fence_block(core.strip()), role="memory")

        label = f"{len(kept)} of {len(hits)} hits, AMP-budgeted" if len(kept) < len(hits) else f"{len(hits)} hits"
        present(f"--- {label} ({dt_ms:.0f} ms) ---\n", role="frame")
        if not hits: _say_if_nothing_indexed(store)
        for i, h in enumerate(kept, 1):
            prefix = "★" if h.is_priority else " "
            present(f"{prefix} [{i}] {sanitize_field(h.title, 120)}  ({h.score:.3f})", role="title")
            click.echo(f"   {sanitize_field(h.rel_path, 160)} :: chunk {h.chunk_idx}")
            if h.doc_type:
                click.echo(f"   type={sanitize_field(h.doc_type, 32)}  v={h.vector_score:.2f}  kw={h.keyword_score:.2f}  boosts={h.boosts}")
            text_preview = h.text.strip()[:getattr(cfg, "amp_per_chunk_chars", 360)]
            click.echo(fence_block(text_preview) + "\n")

        if getattr(cfg, "amp_provenance", True):
            present(amp.provenance(kept, len(hits), used, getattr(cfg, "amp_budget_chars", 0)), role="frame")
    finally:
        embedder.close()
        store.close()


@main.command()
@click.argument("query")
@click.option("-k", default=10, type=int)
@click.option("--persona", default=None,
              help="Ask as this agent: its own DRAFT beliefs become visible. Omit and no drafts are.")
@click.option("--disclosure", default=None,
              type=click.Choice(["adversarial", "independent", "collaborative", "full"]),
              help="Blinding mode for THIS request. May only NARROW the LBRAIN_DISCLOSURE ceiling.")
@click.option("--sealed", default=None, help="Adversarial mode: slugs to disclose. Narrows only.")
@click.option("--current-only", "current_only", is_flag=True,
              help="EXCLUDE superseded and retired records instead of serving them marked.")
def search_cmd(query: str, k: int, persona: str | None, disclosure: str | None, sealed: str | None,
               current_only: bool):
    """Exact-keyword search (FTS5 only, no embeddings, no API call)."""
    mark_used()
    warn_if_unprovisioned()
    cfg = Config.load()
    store = open_store(cfg)
    try:
        t0 = time.monotonic()
        hits = keyword_only(store, query, k=k, persona=persona,
                            envelope=_resolve_envelope(cfg, disclosure, sealed),
                            current_only=current_only)
        dt_ms = (time.monotonic() - t0) * 1000
        mode, warn = resolve_mode(cfg, None)
        if warn:
            present(warn, role="caution", nl=False)
        if mode == "structured":
            present(f"--- structured serve ({dt_ms:.0f} ms) ---", role="frame")
            click.echo(render_response(cfg, hits, query, admissibility_on=False,
                                       include_core=False, include_provenance=False,
                                       hits_label="keyword hits"))
            if not hits: _say_if_nothing_indexed(store)
            return
        blind = blinding_notice(hits)
        if blind:
            present(blind + "\n", role="caution")
        if hits:
            present(amp.UNTRUSTED_NOTICE, role="boundary")
        present(f"--- {len(hits)} keyword hits ({dt_ms:.0f} ms) ---\n", role="frame")
        if not hits: _say_if_nothing_indexed(store)
        for i, h in enumerate(hits, 1):
            present(f"  [{i}] {sanitize_field(h.title, 120)}", role="title")
            click.echo(f"   {sanitize_field(h.rel_path, 160)} :: chunk {h.chunk_idx}")
            click.echo(fence_block(h.text.strip()[:240]) + "\n")
    finally:
        store.close()


main.add_command(search_cmd, name="search")


@main.command()
def stats():
    """Show brain statistics."""
    warn_if_unprovisioned()  # `lbrain stats` is where A-425 was observed
    cfg = Config.load()
    store = open_store(cfg)
    s = store.stats()
    watermark = epoch_line = ""
    if getattr(store, "immutable", False):
        row = dict(store.db.execute(
            "SELECT key, value FROM meta WHERE key IN ('epoch_id','watermark_scan_end')"))
        epoch_line = row.get("epoch_id", getattr(store, "epoch_id", ""))
        watermark = row.get("watermark_scan_end", "")
    store.close()
    click.echo(f"docs:           {s['docs']}")
    click.echo(f"chunks:         {s['chunks']}")
    click.echo(f"embedded:       {s['embedded']}")
    click.echo(f"  → coverage:   {s['embedded'] / max(s['chunks'], 1) * 100:.1f}%")
    click.echo(f"priority docs:  {s['priority_docs']}")
    _vol = list(getattr(Config.load(), "volatile_sources", []) or [])
    if _vol:  # guard exemptions are visible wherever sources are (CSO condition 3, 2026-11-17)
        click.echo(f"volatile roots: {len(_vol)} (collapse/hollow checks skipped): " + ", ".join(str(v) for v in _vol))  # Paths since a243f8d (CCO 09:50Z)
    click.echo(f"wikilinks:      {s['wikilinks']}")
    click.echo(f"tier-2 archives:{s.get('archives', 0):>3}")
    if epoch_line:
        # The freshness watermark, printed on the tin (design v1.4 §4): content-
        # digest-derived at build time, never an mtime.
        click.echo(f"epoch:          {epoch_line}")
        click.echo(f"  → index current as of: {watermark or 'unknown'}")


@main.command()
@click.option("--format", "fmt", type=click.Choice(["prometheus", "json"]),
              default="prometheus", show_default=True, help="Output format.")
@click.option("--no-currency", is_flag=True,
              help="Store-only gauges; skip the source-currency + embedding-drift scan.")
def metrics(fmt: str, no_currency: bool):
    """Export brain health as scrapeable metrics (Prometheus text, or JSON).

    Read-only. Store-only gauges always emit; the currency + embedding-drift
    gauges add the configured sources — skip them with --no-currency for a fast,
    source-free scrape. Pipe it to a node_exporter textfile collector, or curl it
    from a sidecar: a local-first brain gets observability without running a server.
    """
    from . import telemetry

    warn_if_unprovisioned()
    cfg = Config.load()
    store = open_store(cfg)
    try:
        m = telemetry.collect_metrics(store, None if no_currency else cfg)
    finally:
        store.close()
    if fmt == "json":
        import json as _json

        click.echo(_json.dumps({"version": __version__, "metrics": m}, indent=2))
    else:
        click.echo(telemetry.render_prometheus(m), nl=False)


@main.command(name="commit-check")
@click.argument("text", required=False)
@click.option("--file", "from_file", type=click.Path(exists=True), help="Read text from file")
def commit_check(text: str | None, from_file: str | None):
    """Check whether a piece of text should be committed to a lair/memory entry."""
    if from_file:
        text = Path(from_file).read_text(encoding="utf-8")
    if not text:
        click.echo("Paste text and press Ctrl-D:")
        text = sys.stdin.read()

    sug = should_commit_to_lair(text)
    click.echo(f"should_commit:   {sug.should_commit}")
    click.echo(f"confidence:      {sug.confidence:.2f}")
    click.echo(f"suggested_type:  {sug.suggested_type}")
    click.echo(f"suggested_slug:  {sug.suggested_slug}")
    click.echo(f"reasoning:       {sug.reasoning}")


@main.command(name="check-action")
@click.argument("action_text")
@click.option("-k", default=8, type=int, help="Feedback hits to cross-check against")
def check_action(action_text: str, k: int):
    """Cross-check a proposed action against saved feedback rules (anti-pattern detector)."""
    cfg = Config.load()
    warn_if_unprovisioned()  # "no conflicts" from an EMPTY brain is a green light
    store = open_store(cfg)
    embedder = make_embedder(cfg)
    # Same omission as the MCP twin: this was the one retrieval path with no
    # envelope, so a standing permission scope did not apply to the tool called
    # immediately before an irreversible action.
    hits = search(cfg, store, embedder, action_text, k=k, doc_type="feedback",
                  envelope=_resolve_envelope(cfg, None, None))
    _n = blinding_notice(hits)
    if _n:
        click.echo(_n)
    rules = list(hits) + core_rules(getattr(cfg, "core_memory_path", ""))
    warnings = detect_anti_pattern(action_text, rules)
    if not warnings:
        click.secho("✓ No conflicts with saved feedback rules.", fg="green")
    else:
        click.secho(f"⚠️  {len(warnings)} potential conflict(s) detected:", fg="yellow")
        for w in warnings:
            click.echo(f"  {w}")
    embedder.close()
    store.close()


@main.command()
@click.argument("target_dir", type=click.Path())
def onboard(target_dir: str):
    """Interactive onboarding — scaffolds CLAUDE.md + starter lairs."""
    run_onboarding(Path(target_dir).expanduser().resolve())


@main.group(invoke_without_command=True)
@click.pass_context
def setup(ctx):
    """The dial-in — one-time, AGENT-led setup.

    Bare `lbrain setup` prints the interview instruction: hand it to (or run it
    as) the user's AI agent, which asks nine defaulted questions and performs
    only the additive steps, recording each in ~/.lbrain/setup-manifest.md.
    `init` gets keys; `onboard` scaffolds lairs; THIS wires the harness — the
    recall-first habit, auto re-sync, MCP, memory placement.
    """
    if ctx.invoked_subcommand is None:
        from .dialin import INTERVIEW_PROMPT
        click.echo(INTERVIEW_PROMPT)


@setup.command("templates")
@click.option("--dir", "target_dir", type=click.Path(file_okay=False),
              default=None,
              help="Where to write the hook + harness templates. "
                   "[default: <brain home>-hooks, beside the memory, never inside your project]")
@click.option("--source", "sources", multiple=True, type=click.Path(),
              help="A directory the hooks watch (repeatable). "
                   "[default: the sources `lbrain init` configured]")
@click.option("--recall-first", "recall_mode", type=click.Choice(["warn", "block"]), default="warn",
              show_default=True,
              help="The memory-first hook's default: warn reminds and lets the read run; block refuses a read "
                   "under the indexed folders until the memory has been asked in this session.")
def setup_templates(target_dir: str | None, sources: tuple[str, ...] = (), recall_mode: str = "warn"):
    """Write hook templates (recall-first, autosync) + harness snippets.

    With the sources known (from --source, or from `lbrain init`) the hooks are
    written READY: nothing in them needs editing by hand.
    """
    from .dialin import default_templates_dir, write_templates
    target = Path(target_dir).expanduser().resolve() if target_dir else default_templates_dir()
    src = [Path(s).expanduser().resolve() for s in sources]
    left_out: list[str] = []
    if CONFIG_PATH.exists():
        _cfg = Config.load()
        if not src:
            src = list(_cfg.sources)
        left_out = list(_cfg.exclude_path_markers)
    try:
        written = write_templates(target, sources=src or None, recall_mode=recall_mode, left_out=left_out)
    except ValueError as e:
        raise click.UsageError(str(e))
    for p in written:
        click.echo(f"  wrote {p}")
    if src:
        click.secho(f"  ✓ hooks watch {len(src)} source folder(s); ready to wire in "
                    "(see README.md there)", fg="green")
        click.echo(f"  memory-first hook: {recall_mode}"
                   + (" (a read under the indexed folders is refused until the memory has been asked)"
                      if recall_mode == "block" else " (a reminder; the read still runs)"))
    else:
        click.secho("  → no sources known: edit __LBRAIN_SOURCE_DIRS__ in both hooks before "
                    "wiring them in, or re-run with --source DIR", fg="yellow")


@setup.command("record")
@click.argument("kind")
@click.argument("desc")
@click.option("--path", "path_", default=None, help="Artifact installed (file path).")
@click.option("--undo", default=None, help="Exact command that reverses this step.")
def setup_record(kind: str, desc: str, path_: str | None, undo: str | None):
    """Record a performed setup step in the manifest (idempotent)."""
    from .dialin import record_step
    try:
        added = record_step(kind, desc, path=path_, undo=undo)
    except ValueError as e:
        raise click.ClickException(str(e))
    click.echo("recorded" if added else "already recorded — skipped (idempotent)")


@setup.command("status")
def setup_status():
    """Show everything the dial-in installed, and any drift."""
    from .dialin import drift_check, manifest_path, read_manifest
    entries = read_manifest()
    if not entries:
        click.echo(f"no dial-in manifest at {manifest_path()} — run `lbrain setup`")
        return
    for e in entries:
        click.echo(f"  [{e['kind']:<6}] {e['desc']}"
                   f"{'' if e['path'] == '-' else '  → ' + e['path']}")
        click.echo(f"           undo: {e['undo']}")
    warnings = drift_check()
    if warnings:
        click.echo()
        for w in warnings:
            click.secho(f"  ⚠ {w}", fg="yellow")
    else:
        click.secho(f"\n  ✓ all {len(entries)} recorded artifacts present", fg="green")


@main.command()
@click.argument("name", required=False)
@click.option("--export", "export_dir", type=click.Path(file_okay=False),
              help="Write every framework doc into DIR.")
def framework(name: str | None, export_dir: str | None):
    """Read the lair authoring framework — how to write a corpus worth ranking.

    \b
    lbrain framework                       list the docs
    lbrain framework AUTHORING_DISCIPLINE  print one
    lbrain framework --export ./lairs      write them all out

    Ranking quality is bounded by corpus quality. These ship with the tool because
    an engine without its authoring contract is half a product (A-408).
    """
    from .framework import DOCS, path, read

    if export_dir:
        dest = Path(export_dir).expanduser().resolve()
        dest.mkdir(parents=True, exist_ok=True)
        for doc in DOCS:
            (dest / f"{doc}.md").write_text(read(doc), encoding="utf-8")
        click.secho(f"✓ wrote {len(DOCS)} framework docs to {dest}", fg="green")
        return
    if name:
        key = name.removesuffix(".md").upper()
        try:
            click.echo(read(key))
        except FileNotFoundError as e:
            click.secho(f"✗ {e}", fg="red")
            sys.exit(1)
        return
    click.secho("Lair authoring framework", bold=True)
    click.echo()
    for doc, blurb in DOCS.items():
        click.secho(f"  {doc:<24}", fg="cyan", nl=False)
        click.echo(blurb)
    click.echo()
    click.echo("  lbrain framework <NAME>          print one")
    click.echo("  lbrain framework --export <DIR>  write them all out")


@main.group(invoke_without_command=True)
@click.pass_context
def module(ctx):
    """Role scaffolding for a corpus — questions, not answers.

    \b
    lbrain module list                  what is available
    lbrain module show <name>           what it contains
    lbrain module add <name> --dest D   write its questions into your corpus
    lbrain module validate <path>       check one before shipping it

    A module ships QUESTIONS. The records that matter are the ones you write
    answering them — those are `evidence: observed`, and they outrank the
    questions from the moment they exist. A module may not ship an `observed`
    record: its author has witnessed nothing at your organisation.
    """
    if ctx.invoked_subcommand is None:
        ctx.invoke(module_list)


@module.command("list")
def module_list():
    """List available modules."""
    from .modules import discover

    mods = discover()
    if not mods:
        click.echo("no modules available")
        return
    click.secho("Modules", bold=True)
    click.echo()
    for m in mods:
        click.secho(f"  {m.name:<22}", fg="cyan", nl=False)
        click.echo(f"{m.description}")
        click.echo(f"  {'':<22}v{m.version} · authored {m.authored} · "
                   f"{len(m.questions)} question record(s)")
    click.echo()
    click.echo("  lbrain module show <name>")


@module.command("show")
@click.argument("name")
def module_show(name: str):
    """Show what a module contains."""
    from .modules import get

    try:
        m = get(name)
    except ValueError as e:
        raise click.ClickException(str(e))
    click.secho(f"{m.title}  ({m.name} v{m.version})", bold=True)
    click.echo(f"  {m.description}")
    click.echo(f"  authored {m.authored}")
    if m.doc_types:
        click.echo(f"  record types: {', '.join(m.doc_types)}")
    if m.staleness_days:
        click.echo(f"  default staleness: {m.staleness_days}d")
    click.echo()
    for q in m.questions:
        click.echo(f"  questions/{q.name}")
    click.echo()
    click.echo(f"  lbrain module add {m.name} --dest ./lairs")


@module.command("validate")
@click.argument("path", type=click.Path(exists=True, file_okay=False))
def module_validate(path: str):
    """Check a module before shipping it. Exits non-zero if it must not ship."""
    from .modules import validate

    problems = validate(Path(path))
    if not problems:
        click.secho("✓ clean", fg="green")
        return
    for w in problems:
        click.secho(f"  ✗ {w}", fg="red")
    raise SystemExit(1)


@module.command("add")
@click.argument("name")
@click.option("--dest", type=click.Path(file_okay=False), default="./lairs",
              show_default=True, help="Where to write the module's records.")
def module_add(name: str, dest: str):
    """Write a module's question records into your corpus."""
    from .modules import get, install

    try:
        m = get(name)
        written = install(m, Path(dest).expanduser().resolve())
    except ValueError as e:
        raise click.ClickException(str(e))
    if not written:
        click.secho(f"  {m.name} already present in {dest} — nothing overwritten",
                    fg="yellow")
    for w in written:
        click.echo(f"  wrote {w}")
    click.echo()
    click.echo("Next:")
    click.echo(f"  1. lbrain import {dest} && lbrain embed --stale")
    click.echo("  2. work through the questions — your answers are the corpus")


@main.command()
@click.option(
    "--transport",
    default="stdio",
    type=click.Choice(["stdio", "sse", "streamable-http"]),
    help="MCP transport. stdio for Claude Code, streamable-http for remote/container agents.",
)
@click.option("--host", default="127.0.0.1", help="Bind host for HTTP transports.")
@click.option("--port", default=7370, type=int, help="Bind port for HTTP transports.")
def mcp(transport: str, host: str, port: int):
    """Start the MCP server.

    \b
    stdio              — for Claude Code subprocess (default, spawned via mcp-launcher).
    streamable-http    — for remote autonomous agents (containerized deployments).
    sse                — legacy SSE transport.
    """
    warn_if_unprovisioned()  # A-425: an MCP server on an empty home is a confident amnesiac
    from .mcp_server import serve

    serve(transport=transport, host=host, port=port)


@main.command(name="lair-from-repo")
@click.argument("repo_path", type=click.Path(exists=True))
@click.option("--dest", default=None, help="Lairs dir (default: first configured source)")
@click.option("--name", default=None, help="Override the lair title")
@click.option("--priority", type=click.Choice(["CRITICAL", "HIGH", "MEDIUM", "LOW"], case_sensitive=False), default=None)
@click.option("--model", default="gemini-2.5-flash", help="Gemini model for the fill")
@click.option("--dry-run", is_flag=True, help="Print the lair to stdout; write nothing")
@click.option("--no-embed", is_flag=True, help="Skip the index re-sync after writing")
def lair_from_repo_cmd(repo_path, dest, name, priority, model, dry_run, no_embed):
    """Convert a code repo + its README/CLAUDE.md into a filled LAIR.md.

    Deterministic harvest + Python-resolved Status/Priority + Gemini fill + linter.
    """
    from .lair_from_repo import run_from_repo
    run_from_repo(repo_path, dest, name, priority, model, dry_run, no_embed, echo=click.echo)


@main.command()
@click.argument("text", required=False)
@click.option("--from-file", type=click.Path(exists=True), default=None, help="Read the work text from a file")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output (for the calling agent)")
def suggest(text, from_file, as_json):
    """Subtle prompt: should recent work be recorded? Suggests CREATE vs AMEND.

    Built for an in-terminal agent to call at a natural breakpoint (end of a task /
    session), then *offer* the result to the user. It NEVER writes — it only suggests,
    so the human stays in the loop. Discipline-builder: the more you say yes, the
    sharper your memory gets.
    """
    import json as _json
    import re as _re
    if from_file:
        text = Path(from_file).read_text(encoding="utf-8", errors="replace")
    elif not text:
        text = "" if sys.stdin.isatty() else sys.stdin.read()
    text = (text or "").strip()
    if not text:
        click.echo("  (no input text — pass TEXT, --from-file, or pipe via stdin)")
        return
    s = should_commit_to_lair(text)
    out = {"should_commit": s.should_commit, "confidence": round(s.confidence, 2),
           "type": s.suggested_type, "slug": s.suggested_slug, "reasoning": s.reasoning,
           "action": None, "target": None}
    if s.should_commit:
        cfg = Config.load()
        store = open_store(cfg)
        hits = []
        try:
            hits = search(cfg, store, make_embedder(cfg), text, k=3)
        except Exception:
            pass
        finally:
            store.close()
        slug_words = set(_re.findall(r"[a-z0-9]{4,}", s.suggested_slug.lower()))
        amend = None
        for h in hits:
            hay = set(_re.findall(r"[a-z0-9]{4,}", (h.rel_path + " " + (h.title or "")).lower()))
            if slug_words and len(slug_words & hay) >= 2:
                amend = h.rel_path
                break
        if amend:
            out["action"], out["target"] = "amend", amend
        else:
            out["action"], out["target"] = "create", f"{s.suggested_type}-{s.suggested_slug}.md"
    if as_json:
        click.echo(_json.dumps(out))
        return
    if not s.should_commit:
        click.echo(f"  ⬜ Probably not worth recording (confidence {s.confidence:.2f}). {s.reasoning}")
        return
    click.secho(f"  💡 Worth remembering — {s.suggested_type}, confidence {s.confidence:.2f}.", fg="cyan")
    click.echo(f"     {s.reasoning}")
    if out["action"] == "amend":
        click.echo(f"     Looks like it belongs in an existing note: {out['target']}")
        click.echo(f"     → Ask the user; on yes, append the note to that file, then `lbrain import && lbrain embed --stale`.")
    else:
        click.echo(f"     Suggest a new {s.suggested_type} memory: {out['target']}")
        click.echo(f"     → Ask the user; on yes: lbrain remember \"<the fact>\" --write")


@main.command()
@click.argument("text")
@click.option("--write", is_flag=True, help="Write a memory stub if worth committing")
def remember(text: str, write: bool):
    """Quick-capture: should this be remembered? (runs the commit-check primitive).

    With --write, drafts a memory/<slug>.md stub in the memory source dir.
    """
    s = should_commit_to_lair(text)
    mark = "✅ commit" if s.should_commit else "⬜ skip"
    click.echo(f"  {mark}  confidence={s.confidence:.2f}  type={s.suggested_type}  slug={s.suggested_slug}")
    click.echo(f"  reasoning: {s.reasoning}")
    if not write:
        return
    if not s.should_commit:
        click.secho("  not committing (should_commit=false); use the lair editor manually if you disagree.", fg="yellow")
        return
    cfg = Config.load()
    mem_dir = next((p for p in cfg.sources if "memory" in str(p).lower()), cfg.sources[0] if cfg.sources else Path.cwd())
    import datetime as _dt
    out = Path(mem_dir) / f"{s.suggested_type}-{s.suggested_slug}-{_dt.date.today().isoformat()}.md"
    body = (
        f"---\nname: {s.suggested_slug}\n"
        f"description: {text[:120].strip()}\n"
        f"metadata:\n  type: {s.suggested_type}\n  sfmp:\n    generated: true\n"
        f"    confidence: {s.confidence:.2f}\n    trigger: explicit\n---\n\n{text.strip()}\n"
    )
    out.write_text(body, encoding="utf-8")
    click.echo(f"  ✍️  wrote {out}  (run `lbrain import {mem_dir} && lbrain embed --stale` to index)")


@main.command()
@click.option("--threshold", default=0.92, help="Cosine similarity threshold for clustering (0.0 to 1.0)")
@click.option("--model", default=None, help="Gemini model for synthesis (default: models/gemini-3.1-pro)")
@click.option("--limit", default=0, help="Synthesize at most N new clusters this run (0 = no limit)")
@click.option("--dry-run", is_flag=True, help="Cluster and report only — no API calls, no files written")
def consolidate(threshold: float, model: str, limit: int, dry_run: bool):
    """Cluster related chunks and synthesize dense abstraction memories (GATED).

    Output goes to ~/.lbrain/abstractions/ — NOT a source tree, so nothing
    enters retrieval automatically. To serve abstractions (after measuring),
    add that directory to `sources` in config.toml, then import + embed.
    Idempotent: re-runs skip clusters that already have an abstraction file.
    """
    from .consolidate import ABSTRACTIONS_DIR, DEFAULT_MODEL, run_consolidation
    cfg = Config.load()
    store = _writer_store(
        cfg, "consolidate",
        extra="(consolidate would also write abstraction .md files with no index entry "
              "until the next build — they self-heal at build time, but say so is the rule)")
    try:
        generated, skipped, total = run_consolidation(
            cfg, store,
            threshold=threshold,
            model=model or DEFAULT_MODEL,
            limit=limit,
            dry_run=dry_run,
        )
    finally:
        store.close()
    if dry_run:
        click.echo(f"  ✓ Dry run: {total} clusters; {skipped} already synthesized, {total - skipped} would be new.")
    else:
        click.echo(f"  ✓ Consolidation complete: {generated} new, {skipped} skipped (existing), {total} clusters total.")
        click.echo(f"  Output: {ABSTRACTIONS_DIR}  (gated — measure via A/B before adding to sources)")


# ---------------------------------------------------------------------------
# Optional Tier-2 archive commands — registered only if the archive extra is
# installed (importing lbrain.archive.cli requires `cryptography`). Without it,
# the archive/capture/recall/retrieve/shred/archive-status/archives commands
# simply do not appear and the core CLI runs unchanged.
# ---------------------------------------------------------------------------
from .plugins import load as _load_plugins

_load_plugins(main)


@main.command()
@click.option("--since", default=0, show_default=True,
              help="Only show claims unverified for at least N days. Default 0 — see below.")
@click.option("--all", "show_all", is_flag=True, help="Do not truncate the ranked list.")
@click.option("--path", "path_prefix", default="", help="Restrict to paths starting with this.")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
def stale(since: int, show_all: bool, path_prefix: str, as_json: bool):
    """Find records asserting an OPEN state that nobody has re-verified.

    LBrain knows when a record was written. It cannot know whether the claim
    inside it is still true — that ground truth lives at a registry, a
    counterparty, or in someone's head. This command does the half a local
    engine honestly can: it finds claims that have a shelf life, prints how long
    since anyone stood behind them, and leaves the judgement to you.

    On the default of --since 0: the case that motivated this command went false
    in EIGHTEEN DAYS. Every age threshold tested suppressed it. Age is
    information to report, not a gate to pass.

    Exits non-zero only on the DECIDABLE section, so it can gate a
    pre-publication script without heuristics ever breaking a build.
    """
    import datetime
    import json as _json
    from .staleness import (claim_date, days_since, expired, is_excluded,
                            open_claims, volatility)

    cfg = Config.load()
    today = datetime.date.today()
    decidable, ranked = [], []
    scanned = excluded = undated = 0

    for src in cfg.sources:
        root = Path(src)
        if not root.exists():
            continue
        # A single-file source root is its own root (rglob on a file yields nothing).
        file_root = root.is_file()
        for f in ([root] if file_root and root.suffix == ".md" else
                  [] if file_root else sorted(root.rglob("*.md"))):
            rel = f.name if file_root else str(f.relative_to(root))
            if is_excluded(rel) or (path_prefix and not rel.startswith(path_prefix)):
                excluded += 1
                continue
            try:
                text = f.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            scanned += 1
            mtime = datetime.datetime.fromtimestamp(f.stat().st_mtime, datetime.timezone.utc).date().isoformat()  # UTC frame, see serve.record_date
            label, date = claim_date(text, rel, mtime)
            if label in ("file-dated", ""):
                undated += 1
            exp = expired(text, today)
            if exp:
                decidable.append({"path": rel, "reason": f"verify_by {exp} passed",
                                  "days": days_since(exp, today)})
            if volatility(text) != "open":
                continue
            age = days_since(date, today)
            if age is None or age < since:
                continue
            ranked.append({"path": rel, "days": age, "label": label, "date": date,
                           "claims": open_claims(text)})

    ranked.sort(key=lambda r: -r["days"])
    pct = round(undated * 100 / scanned) if scanned else 0

    if as_json:
        click.echo(_json.dumps({"today": today.isoformat(), "scanned": scanned,
                                "excluded": excluded, "decidable": decidable,
                                "unverified_open": ranked,
                                "no_verification_date": undated,
                                "blind_spot_pct": pct}, indent=2))
    else:
        click.secho(f"Verification audit — {scanned} docs scanned · "
                    f"{excluded} archived/skipped · today {today}", fg="cyan")
        click.echo()
        if decidable:
            click.secho(f"PROVABLY STALE ({len(decidable)})", fg="red", bold=True)
            for d in decidable:
                click.echo(f"  EXPIRED  {d['path']}")
                click.echo(f"           {d['reason']} — {d['days']}d ago")
            click.echo()
        click.secho(f"UNVERIFIED OPEN CLAIMS ({len(ranked)} docs, oldest first)",
                    fg="yellow", bold=True)
        for r in (ranked if show_all else ranked[:20]):
            click.echo(f"  {r['days']:>5}d  {r['label']:<10} {r['path']}")
            for c in r["claims"][:2]:
                click.echo(f"          ↳ {c}")
        if not show_all and len(ranked) > 20:
            click.echo(f"  … {len(ranked) - 20} more (--all)")
        click.echo()
        # Mandatory. The single most dangerous reading of this tool is
        # "not listed = verified". It must state its own coverage every run.
        click.secho("BLIND SPOT", fg="yellow", bold=True)
        click.echo(f"  {undated} of {scanned} docs ({pct}%) carry no verification date, so they are")
        click.echo("  ranked on filename or mtime — when the file was WRITTEN, not when the claim")
        click.echo("  was CHECKED. Absence from this list is NOT evidence a record is current.")

    if decidable:
        raise SystemExit(1)

@main.command()
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
def whoami(as_json: bool):
    """Report who this brain is and what it is trusted for.

    Answers, in one place, the question an agent should be able to ask before it
    relies on retrieved records: what am I reading, how does it serve, and does
    it carry any credential beyond its own say-so.

    An unregistered brain is a normal, fully-functional state — not an error.
    """
    import json as _json

    from .identity import describe, read_counts
    from .config import CONFIG_DIR, CONFIG_PATH

    # FX-178 residue (Sostra 2026-11-17T05:19Z): a home that does not exist is not "a local brain, fully
    # functional"; it is nothing. Say so and exit 2, in both forms, before any describe() runs.
    # "Missing" is the store's definition (2026-11-18): the home DIRECTORY is absent. A directory with no
    # config.toml is a home on defaults, as it always was; refusing it broke the default-home surface tests.
    if not CONFIG_DIR.exists():
        missing = str(CONFIG_DIR)
        if as_json:
            click.echo(_json.dumps({"error": "home missing", "path": missing,
                                    "note": "no brain here; run `lbrain init` or set LBRAIN_HOME to an existing home"}, indent=2))
        else:
            click.secho(f"  home missing: {missing}", fg="red", bold=True)
            click.echo("  no brain here; run `lbrain init` or set LBRAIN_HOME to an existing home")
        raise SystemExit(2)

    cfg = Config.load()
    stats, counts_error = read_counts(cfg)

    info = describe(cfg, stats, counts_error=counts_error)
    if as_json:
        click.echo(_json.dumps(info, indent=2, default=str))
        return

    ident = info["identity"]
    if ident["registered"]:
        click.secho(f"  {ident['gcx']}", fg="green", bold=True)
        click.echo(f"  address:      {ident['address']}")
        chk = ident.get("chain_check") or {}
        selfsaid = chk.get("state") != "verified now"
        mark = "  (self-asserted, unchecked)" if selfsaid else ""
        creds = ", ".join(ident["credentials"]) or "none yet"
        click.echo(f"  credentials:  {creds}{mark if ident['credentials'] else ''}")
        if ident["trust_score"] is not None:
            click.echo(f"  trust score:  {ident['trust_score']}{mark}")
        if ident.get("issuer"):
            click.echo(f"  issuer:       {ident['issuer']}{mark}")
        _st = chk.get("state") or "claimed, evidence not reachable"
        click.secho(f"  verification: {_st}", fg=("green" if _st == "verified now" else ("red" if _st == "FAILS" else "yellow")))
        if chk.get("detail"):
            click.echo(f"                {chk['detail']}")
        if selfsaid and ident.get("note"):
            click.secho(f"  {ident['note']}", fg="yellow")
    else:
        click.secho("  no ecosystem identity", fg="yellow")
        click.echo(f"  {ident['note']}")

    b, s = info["brain"], info["serving_contract"]
    click.echo()
    click.secho("  brain", fg="cyan")
    click.echo(f"    db:       {b['db']}")
    if b.get("counts_unknown"):
        click.secho(f"    indexed:  unknown ({b['counts_unknown']})", fg="yellow")
    else:
        click.echo(f"    indexed:  {b['docs']} docs · {b['chunks']} chunks · {b['embedded']} embedded")
    click.echo(f"    sources:  {len(b['sources'])} configured")
    click.echo()
    click.secho("  serving contract", fg="cyan")
    click.echo(f"    mode:       {s['mode']}  (provider: {s['provider']})")
    click.echo(f"    attributed: {s['attribution']}")
    # A-576(a) residual 1 (CSO, 2026-09-12T20:45Z): this line rendered only the
    # boolean, so the coverage qualifier existed in the structured output and was
    # SILENT on the surface every seat actually reads at wake — a pre-key epoch
    # printed a bare "marked inline" and an incomplete-coverage epoch printed a
    # bare "NOT marked" with no count and no reason. An honest gap that only
    # appears in a channel nobody reads is not an honest gap.
    _cov = s.get("coverage")
    if isinstance(_cov, dict):
        _n = _cov.get("unscanned_docs")
        _q = ("coverage verified: every indexed doc is under a configured source root"
              if _n == 0 else
              f"{_n} indexed doc(s) under NO configured source root — served, never "
              f"rescanned, staleness undetectable")
    elif isinstance(_cov, str) and _cov:
        _q = "coverage UNVERIFIED — this epoch predates the measurement; rebuild to measure"
    else:
        _q = "coverage not reported by this brain"
    click.echo(f"    staleness:  {'marked inline' if s['staleness_marked'] else 'NOT marked'}"
               f"  ({_q})")
    click.echo(f"    untrusted:  retrieved text is fenced as data, never instructions")

    # CSO follow-ups on #93: the builder lock and leftover staging, on the surface a seat
    # reads at wake. Legacy homes have no builder section.
    bld = info.get("builder")
    if isinstance(bld, dict):
        click.echo()
        click.secho("  builder", fg="cyan")
        if bld.get("error"):
            click.secho(f"    unknown ({bld['error']})", fg="yellow")
        else:
            lk = bld.get("lock")
            if lk:
                click.secho(f"    {lk['line']}",
                            fg=("green" if lk.get("state") == "live" else "yellow"))
            else:
                click.echo("    no builder lock held")
            if bld.get("debris_note"):
                click.secho(f"    {bld['debris_note']}", fg="yellow")

    # A-585 part 2: the vintage belongs on the surface a receipt is actually read from.
    # The runtime block shipped in describe() and was rendered on no RECEIPT surface -- visible
    # only behind --json, which no receipt route uses, and absent from a pinned MCP server's
    # lair_whoami. (An earlier version of this comment said "rendered NOWHERE", which was a
    # scope-limited negative stated as an absolute: engine_stamp() lives in amp.py, which no
    # server was stale on, so the vintage HAS ridden the [AMP] footer of every structured serve
    # all along -- and on 2026-09-13T16:32Z that footer produced the first live catch, a seat's
    # own server self-reporting 5b7ca5a, seven commits and one ranking fix behind HEAD. The
    # instrument was working on the serve path and blind on the receipt path; this closes the
    # second.)
    rt = info.get("runtime") or {}
    if rt:
        _started = rt.get("started") or "unknown"
        click.echo()
        click.secho("  this process", fg="cyan")
        click.echo(f"    engine:   {rt.get('engine', 'unknown')}")
        click.echo(f"    started:  {_started}"
                   f"{'  (start time unavailable)' if _started == 'unknown' else ''}")
        click.secho("    a fix committed after 'started' is NOT in this process, however "
                    "current the tree is", fg="yellow")


@main.command()
@click.option("--name", required=True, help="The gcx:// label you own (without the scheme), e.g. jarvis")
@click.option("--address", required=True, help="The wallet/key address that owns the name")
@click.option("--issuer", default="", help="Who attested this identity (e.g. gcx-registrar) — never yourself, for authority")
@click.option("--credential", "credentials", multiple=True, help="A verified credential type (repeatable)")
@click.option("--trust-score", type=float, default=None, help="Last known bureau trust score, if any")
@click.option("--force", is_flag=True, help="Overwrite an existing identity")
def register(name, address, issuer, credentials, trust_score, force):
    """Bind this brain to its ecosystem identity — a gcx:// name it owns.

    Persists the identity to ~/.lbrain/identity.json (0600). After this, `lbrain whoami`
    and the MCP `lair_whoami` report this brain AS the gcx:// identity. Identity accretes
    onto an anonymous install; it never gates one — an unregistered brain stays fully functional.
    Typically run with the name + owning address returned by a gcx:// name purchase.
    """
    import re
    from datetime import date

    from .identity import Identity, IDENTITY_PATH

    # A gcx:// name is a PATH, not a flat label (#16). The C-suite template is
    # `gcx://metavolvelabs/csuite/<role>/<chosen-name>`, which the old single-segment
    # rule rejected outright — the naming scheme could not bind its own identities.
    #
    # Case is PRESERVED. The old rule lowercased the whole name, but the scheme is
    # case-insensitive only in its SCHEME part: `gcx.parse()` "case-normalizes the
    # scheme only" and the spec's path grammar is case-sensitive. Lowercasing meant
    # registering `…/Touchstone` silently stored a DIFFERENT identifier, which would
    # not match a chain record minted with capitals. Silent corruption at exactly the
    # moment an identity is bound.
    #
    # Charset follows the spec (`unreserved` per RFC 3986 §2.3) so this and the
    # resolver accept the same names rather than two rules that drift.
    label = name.strip()
    if label[:6].lower() == "gcx://":
        label = label[6:]
    label = label.strip("/")
    segments = label.split("/") if label else []
    _SEG = re.compile(r"[A-Za-z0-9._~-]{1,63}")
    if not segments or any(
        not _SEG.fullmatch(seg) or seg.startswith("-") or seg.endswith("-")
        for seg in segments
    ):
        raise click.ClickException(
            "Invalid gcx name. Each path segment: 1-63 chars from A-Z a-z 0-9 . _ ~ -, "
            "no leading/trailing hyphen. Example: "
            "gcx://metavolvelabs/csuite/cso/touchstone"
        )
    label = "/".join(segments)

    existing = Identity.load()
    if existing and not force:
        raise click.ClickException(f"This brain already has an identity ({existing.gcx}). Use --force to replace it.")

    ident = Identity(
        name=label,
        address=address.strip(),
        credentials=list(credentials),
        trust_score=trust_score,
        registered_at=date.today().isoformat(),
        issuer=issuer.strip(),
    )
    ident.save()
    click.secho(f"  registered: {ident.gcx}", fg="green", bold=True)
    click.echo(f"  address:     {ident.address}")
    if ident.credentials:
        click.echo(f"  credentials: {', '.join(ident.credentials)}")
    click.echo(f"  saved to {IDENTITY_PATH} (0600)")
    click.echo("  run `lbrain whoami` to see it.")


@main.command()
@click.argument("name")
@click.option("--gateway", default=None, help="Arweave gateway (default arweave.net; point at your own).")
@click.option("--graphql", default=None, help="GraphQL endpoint for name lookup.")
@click.option("--out", type=click.Path(), default=None, help="Write the record to a file.")
@click.option("--quiet", is_flag=True, help="Print only the content (pipe-friendly).")
def resolve(name: str, gateway: str, graphql: str, out: str, quiet: bool):
    """Resolve a gcx:// name to its permanent record and verify it.

    \b
      lbrain resolve gcx://rfc/793

    `gcx` and `aet` are IANA-registered URI schemes. The verification hash comes
    from an on-chain tag written at mint time — not from this package and not
    from our servers — so the check does not require trusting us.

    Exits non-zero if the record cannot be verified, so it can gate a script.
    """
    from .gcx import GATEWAY, GRAPHQL, ResolveError
    from .gcx import resolve as _resolve

    try:
        r = _resolve(name, gateway=gateway or GATEWAY, graphql=graphql or GRAPHQL)
    except ResolveError as e:
        click.secho(f"✗ {e}", fg="red")
        raise SystemExit(1)

    # Check BEFORE emitting. Writing bytes and reporting the failure afterwards
    # is not a refusal — a shell redirect has already captured them (G2).
    if (out or quiet) and not r.verified:
        click.secho(f"✗ {r.name}: {r.status} — refusing to emit unverified bytes", fg="red", err=True)
        raise SystemExit(1)

    if out:
        Path(out).write_bytes(r.content)

    if quiet:
        click.echo(r.content.decode("utf-8", errors="replace"), nl=False)
        raise SystemExit(0)

    ok = r.verified
    click.secho(f"  {r.name}", fg="cyan", bold=True)
    click.echo(f"    txid:     {r.txid}")
    if r.tags.get("Title"):
        click.echo(f"    title:    {r.tags['Title']}")
    click.echo(f"    bytes:    {len(r.raw_content):,}")
    click.echo(f"    expected: {r.expected_sha256 or '(none recorded on-chain)'}")
    click.echo(f"    actual:   {r.actual_sha256}")
    click.secho(f"    {r.status}", fg=("green" if ok else "red"), bold=True)
    if ok and r.authority_mode and r.authority_mode != "signature-verified":
        click.secho(f"    ⚠ authority is {r.authority_mode} — the operator address was computed",
                    fg="yellow")
        click.secho("      locally (a gateway cannot fake it), but the signature was not checked.",
                    fg="yellow")
    click.echo(f"    gateway:  {r.gateway}")
    if not out:
        click.echo()
        if ok:
            head = r.content.decode("utf-8", errors="replace").strip().splitlines()[:4]
            for ln in head:
                click.echo(f"    │ {ln[:96]}")
            click.echo(f"    │ … ({len(r.raw_content):,} bytes — use --out FILE or --quiet)")
        else:
            # No preview of bytes that failed verification. A four-line excerpt is
            # still content, and a reader who has just been told HASH MISMATCH will
            # read it anyway. Report the size; withhold the substance.
            click.secho(f"    │ (preview withheld — {len(r.raw_content):,} bytes did not verify)",
                        fg="yellow")
    raise SystemExit(0 if ok else 1)


# ==========================================================================
# beliefs — per-agent memory that accumulates without contaminating shared truth
# ==========================================================================


def _beliefs_dir(cfg) -> Path:
    d = getattr(cfg, "beliefs_dir", "") or ""
    return Path(d).expanduser() if d else (CONFIG_DIR / "beliefs")


def _belief_path(cfg, store, slug: str) -> Path | None:
    """Absolute path of a belief's source FILE.

    Resolved through the docs table (abs_path) rather than reconstructed from
    the beliefs dir: a belief may legitimately live anywhere in the corpus, and
    guessing its location would edit the wrong file — or none — while reporting
    success.
    """
    row = store.belief_row(slug)
    if row is None:
        return None
    d = store.db.execute(
        "SELECT abs_path FROM docs WHERE rel_path = ?", (row["rel_path"],)
    ).fetchone()
    return Path(d["abs_path"]) if d else None


def _rewrite_frontmatter(path: Path, updates: dict) -> None:
    """Apply frontmatter changes in place, preserving the body byte-for-byte.

    The FILE is the source of truth (corpus hierarchy: sources authoritative,
    index derivative), so every state transition must land here. Writing only
    the DB projection would produce a promotion that vanishes on the next
    `lbrain import` — a change that looks applied and is not.
    """
    import frontmatter

    post = frontmatter.load(str(path))
    for k, v in updates.items():
        if v is None:
            post.metadata.pop(k, None)
        else:
            post.metadata[k] = v
    path.write_text(frontmatter.dumps(post) + "\n", encoding="utf-8")


def _open_store(cfg):
    return open_store(cfg)


def _writer_store(cfg, cmd: str, extra: str = ""):
    """Open for WRITE with the curated epoch refusal (CSO AMBER-2: a raw
    'readonly database' traceback is safe but rude; refuse up front, in words)."""
    from .epoch import EpochError as _EpochError
    from .write_gates import WriteGateError as _WGError
    try:
        return open_store(cfg, for_write=True)
    except _WGError as e:  # W1/W2 refusal is rc=2: the CLI FAILS, hooks stay fail-safe
        click.secho(f"✗ {e}", fg="red")
        sys.exit(2)
    except _EpochError:
        click.secho(
            f"✗ `{cmd}` writes to the brain, and this home is epoch-managed — "
            "build→validate→swap is the only write path. Make the change in the "
            "SOURCE files and run `lbrain epoch build`." + (f" {extra}" if extra else ""),
            fg="red")
        sys.exit(1)


@main.group()
def belief():
    """Per-agent beliefs: draft in private, promote through a gate, retract without deleting."""
    warn_if_unprovisioned()


@belief.command(name="new")
@click.argument("slug")
@click.option("--persona", required=True, help="Which agent is claiming this.")
@click.option("--subject", required=True, help="Topic key — drives contradiction detection (G5).")
@click.option("--claim", required=True, help="The claim, in one sentence.")
@click.option("--evidence", multiple=True,
              help="A citation. Repeatable. [[slug]] for corpus, https://… for external.")
@click.option("--confidence", type=click.Choice(["low", "medium", "high"]), default="medium")
@click.option("--impact", type=click.Choice(["observation", "analysis", "action"]), default="analysis")
@click.option("--verify-by", default="", help="ISO date this claim should be re-checked.")
def belief_new(slug, persona, subject, claim, evidence, confidence, impact, verify_by):
    """Write a new DRAFT belief. Private to its persona until it passes the gate."""
    cfg = Config.load()
    d = _beliefs_dir(cfg) / persona
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{slug}.md"
    if path.exists():
        click.secho(f"✗ {path} already exists — edit it, or supersede it with a new slug.", fg="red")
        sys.exit(1)

    import datetime

    lines = [
        "---", f"name: {slug}", "type: belief", f"persona: {persona}",
        "state: draft", f"subject: {subject}", f"claim: {claim!r}",
        f"confidence: {confidence}", f"impact: {impact}",
        f"created: {datetime.date.today().isoformat()}",
    ]
    if verify_by:
        lines.append(f"verify_by: {verify_by}")
    lines.append("evidence:")
    for e in evidence:
        lines.append(f"  - {e!r}")
    lines += ["---", "", f"# {slug}", "", claim, ""]
    path.write_text("\n".join(lines), encoding="utf-8")
    click.secho(f"✓ draft belief written: {path}", fg="green")
    if not evidence:
        click.secho("  ⚠️  no evidence cited — this cannot pass G1/G6 until it has some.", fg="yellow")

    # Do NOT auto-append to cfg.sources. Rewriting a live brain's source list
    # without being asked is the 2026-07-27 incident; warn instead.
    covered = any(str(path.resolve()).startswith(str(Path(s).resolve())) for s in cfg.sources)
    if not covered:
        click.secho(
            f"  ⚠️  {d} is not an indexed source — this belief is invisible to retrieval.\n"
            f"     Run: lbrain add-source {_beliefs_dir(cfg)} && lbrain import && lbrain embed --stale",
            fg="yellow",
        )
    else:
        click.echo("  next: lbrain import && lbrain embed --stale")


@belief.command(name="list")
@click.option("--persona", default=None, help="Only this agent's beliefs.")
@click.option("--state", default=None,
              type=click.Choice(["draft", "promoted", "retracted", "needs_review"]))
def belief_list(persona, state):
    """List beliefs and their lifecycle state."""
    cfg = Config.load()
    store = _open_store(cfg)
    try:
        rows = [
            r for r in store.belief_rows()
            if (persona is None or r["persona"] == persona)
            and (state is None or r["state"] == state)
        ]
        if not rows:
            click.echo("  (no beliefs)")
            return
        for r in rows:
            colour = {"draft": "yellow", "promoted": "green",
                      "retracted": "red", "needs_review": "magenta"}.get(r["state"], "white")
            click.secho(f"  {r['state']:<13}", fg=colour, nl=False)
            click.echo(
                f"{r['belief_id']}  [{r['persona'] or '?'}]  subject={r['subject'] or '-'}"
            )
    finally:
        store.close()


@belief.command(name="gate")
@click.argument("slug")
def belief_gate(slug):
    """Run the promotion gate WITHOUT promoting. Prints every check and its reason."""
    from . import beliefs as _b

    cfg = Config.load()
    store = _writer_store(cfg, "belief gate")
    try:
        view = _b.StoreCorpusView(store)
        b = view.beliefs.get(slug)
        if b is None:
            click.secho(f"✗ no belief '{slug}' in the brain (did you `lbrain import`?)", fg="red")
            sys.exit(1)
        res = _b.gate(b, view)
        for c in res.checks:
            click.secho(f"  {'PASS' if c.passed else 'FAIL'}  {c.code:<4}", 
                        fg=("green" if c.passed else "red"), nl=False)
            click.echo(c.detail)
        click.echo(f"  roots={len(res.roots)}  depth={'-' if res.depth is None else res.depth}")
        click.secho(
            "  → PROMOTABLE" if res.passed else "  → BLOCKED",
            fg=("green" if res.passed else "red"), bold=True,
        )
        sys.exit(0 if res.passed else 1)
    finally:
        store.close()


@belief.command(name="promote")
@click.argument("slug")
def belief_promote(slug):
    """Promote a draft into shared truth — only if all gate checks pass."""
    import datetime

    from . import beliefs as _b

    cfg = Config.load()
    store = _writer_store(cfg, "belief promote")
    try:
        view = _b.StoreCorpusView(store)
        b = view.beliefs.get(slug)
        if b is None:
            click.secho(f"✗ no belief '{slug}' in the brain.", fg="red")
            sys.exit(1)
        if b.state == _b.STATE_PROMOTED:
            click.echo(f"  already promoted ({b.promoted_at or 'date not recorded'})")
            return
        res = _b.gate(b, view)
        if not res.passed:
            click.secho(f"✗ {slug} is not promotable:", fg="red")
            for c in res.failures:
                click.echo(f"    {c.code}  {c.detail}")
            sys.exit(1)
        path = _belief_path(cfg, store, slug)
        if path is None or not path.exists():
            click.secho(f"✗ source file for '{slug}' is missing — cannot record the promotion.", fg="red")
            sys.exit(1)
        today = datetime.date.today().isoformat()
        _rewrite_frontmatter(path, {"state": _b.STATE_PROMOTED, "promoted_at": today})
        with store.transaction():
            store.set_belief_state(slug, _b.STATE_PROMOTED, today)
        click.secho(f"✓ promoted {slug} — {len(res.roots)} distinct root(s), depth {res.depth}", fg="green")
        click.echo(f"  file updated: {path}")
    finally:
        store.close()


@belief.command(name="retract")
@click.argument("slug")
@click.option("--reason", required=True, help="Why it was wrong. This is the negative example — say it plainly.")
def belief_retract(slug, reason):
    """Withdraw a belief. It stays retrievable and buried; dependants are flagged for review."""
    import datetime

    from . import beliefs as _b

    cfg = Config.load()
    store = _writer_store(cfg, "belief retract")
    try:
        view = _b.StoreCorpusView(store)
        b = view.beliefs.get(slug)
        if b is None:
            click.secho(f"✗ no belief '{slug}' in the brain.", fg="red")
            sys.exit(1)
        today = datetime.date.today().isoformat()
        path = _belief_path(cfg, store, slug)
        if path is None or not path.exists():
            click.secho(f"✗ source file for '{slug}' is missing — cannot record the retraction.", fg="red")
            sys.exit(1)
        _rewrite_frontmatter(
            path, {"state": _b.STATE_RETRACTED, "retracted_at": today, "retracted_because": reason}
        )
        targets = _b.cascade_targets(slug, view.beliefs.values())
        with store.transaction():
            store.set_belief_state(slug, _b.STATE_RETRACTED, b.promoted_at)
            for t in targets:
                tp = _belief_path(cfg, store, t)
                if tp and tp.exists():
                    _rewrite_frontmatter(
                        tp, {"state": _b.STATE_NEEDS_REVIEW, "review_because": f"rests on retracted {slug}"}
                    )
                store.set_belief_state(t, _b.STATE_NEEDS_REVIEW, "")
        click.secho(f"✓ retracted {slug} — kept and buried, not deleted.", fg="yellow")
        # Cascade REPAIR, not cascade delete: flagging is reversible, auto-retracting
        # a graph is not (doctrine rule 7). The list is the finding; a human decides.
        if targets:
            click.secho(f"  {len(targets)} dependant belief(s) flagged needs_review:", fg="magenta")
            for t in targets:
                click.echo(f"    {t}")
        else:
            click.echo("  nothing else rested on it.")
    finally:
        store.close()


@main.group()
def epoch():
    """Atomic epochs — build → validate → swap as the only write path.

    Design: ATOMIC-EPOCHS-DESIGN-2026-08-31.md v1.4. Opt-in per home; a home with
    no epochs/CURRENT behaves exactly as before."""


@main.command("prune-unreachable")
@click.option("--yes", is_flag=True, help="Apply. Without it this is a dry run that lists the rows.")
@click.option("--force", is_flag=True, help="Override the >50%-of-corpus refusal.")
def prune_unreachable_cmd(yes, force):
    """List (default) or drop indexed docs that still exist on disk but lie under NO
    configured source — rows no import refreshes and no --prune removes.

    Epoch homes: use `lbrain epoch build --prune-unreachable` (the only write path)."""
    from .epoch import EpochError, open_store
    cfg = Config.load()
    roots = [Path(p).expanduser().resolve() for p in cfg.sources]
    try:
        store = open_store(cfg, for_write=yes)   # an epoch home refuses the write: build is the only write path
    except EpochError as e:
        click.secho(f"✗ {e}", fg="red")
        click.secho("  use `lbrain epoch build --prune-unreachable`", fg="yellow")
        sys.exit(2)
    try:
        rows = store.prune_unreachable(source_roots=roots, force=force, dry_run=True)
    except RuntimeError as e:
        store.close()
        click.secho(f"✗ {e}", fg="red")
        sys.exit(1)
    if not rows:
        click.secho("  ✓ no unreachable docs", fg="green")
        store.close()
        return
    click.secho(f"  {len(rows)} UNREACHABLE doc(s) (on disk, under no configured source):", fg="yellow")
    for rel in rows[:10]:
        click.echo(f"      · {rel}")
    if len(rows) > 10:
        click.echo(f"      · … and {len(rows) - 10} more")
    total = store.db.execute("SELECT COUNT(*) FROM docs").fetchone()[0] or 0
    over = total and len(rows) / total > 0.5
    if over:
        click.secho(f"  ⚠ that is {len(rows)}/{total} of the corpus (>50%): check `sources` in "
                    "config.toml first; --yes will refuse without --force", fg="yellow")
    if not yes:
        click.secho("  dry run — re-run with --yes to drop them", fg="yellow")
        store.close()
        return
    try:
        with store.transaction():
            done = store.prune_unreachable(source_roots=roots, force=force)
    except RuntimeError as e:
        store.close()
        click.secho(f"✗ {e}", fg="red")
        sys.exit(1)
    store.close()
    click.secho(f"  pruned {len(done)} unreachable doc(s)", fg="yellow")


@epoch.command("build")
@click.option("--full", is_flag=True, help="Fresh build (default is delta from the current epoch).")
@click.option("--confirm-source-removed", multiple=True,
              help="Assert that this source root was REMOVED on purpose — without it, a "
                   "vanished or hollow root refuses promotion (mass-absence is not deletion).")
@click.option("--prune-unreachable", "prune_unreachable", is_flag=True,
              help="Drop docs that still exist on disk but lie under no configured source (guarded).")
@click.option("--confirm-delist", "confirm_delist", is_flag=True,
              help="Confirm an intended exclude_path_markers delist of >50% of docs (passed to the staging import).")
@click.option("--keep", default=3, show_default=True,
              help="PRIOR epochs to retain, not counting CURRENT (never removed), leased epochs or "
                   ".failed forensics: --keep 2 leaves CURRENT plus two.")
@click.option("--max-bytes", default=None, type=int, help="Byte cap across retained epochs.")
@click.option("--no-sweep", "no_sweep", is_flag=True,
              help="Leave capture-staging/ untouched (default: staged captures are archived into the new epoch; increment 2).")
@click.option("--rebase-source", "rebase_source", multiple=True, metavar="OLD=NEW",
              help="Repeatable. A source root MOVED: rewrite stored abs paths OLD->NEW in the staging snapshot "
                   "before import, so no doc is re-keyed; gated (no row left under OLD, none re-keyed, 0 unscanned).")
@click.option("--wait-for-builder", "wait_for_builder", type=float, default=None, metavar="SECONDS",
              help="If a LIVE builder holds the lock, wait up to SECONDS for it instead of failing. When it "
                   "publishes an epoch whose scan began after this command started, exit 0 on that epoch "
                   "without a second build; otherwise build. A stale lock is taken over as without the flag.")
@click.option("--backfill-captures-without-path", "backfill_captures_without_path", default=None,
              metavar="SESSIONS",
              help="index_captured_snapshots only: ALSO index the NAMED captured sessions that carry no recorded "
                   "transcript path (every capture staged before 2026-11-19; they cannot be judged against "
                   "exclude_path_markers / capture_keep_out). SESSIONS is required: comma-separated session ids, or "
                   "@FILE with one id per line. A path-less capture not on the list is reported, never indexed; a "
                   "listed session not found is reported too.")
def epoch_build_cmd(full, confirm_source_removed, prune_unreachable, confirm_delist, keep, max_bytes, no_sweep,
                    wait_for_builder, rebase_source, backfill_captures_without_path):
    """Build a candidate, run gate v2, publish atomically (and sweep the capture spool into it)."""
    import time as _time

    from .epoch import BuilderBusy, EpochError
    from .epoch_build import UNSTABLE_CONFIG, build, build_single_flight, config_sha

    invoked_ns = _time.time_ns()
    # The config this command LOADED, bracketed on EVERY build path (a plain build is the
    # heartbeat's form and becomes some follower's leader): a write landing during
    # Config.load() makes the sha UNSTABLE, which no follower can match (CSO #89 r1 D2, r2 D1).
    sha_before = config_sha(CONFIG_DIR)
    cfg = Config.load()
    sha_after = config_sha(CONFIG_DIR)
    kw = dict(delta=not full, confirm_source_removed=confirm_source_removed,
              prune_unreachable=prune_unreachable, confirm_delist=confirm_delist,
              keep=keep, max_bytes=max_bytes, sweep=not no_sweep,
              config_sha=sha_before if sha_before == sha_after else UNSTABLE_CONFIG)
    if rebase_source:
        pairs = [tuple(str(Path(x).expanduser()) for x in r.split("=", 1)) for r in rebase_source if "=" in r]
        if len(pairs) != len(rebase_source) or wait_for_builder is not None:
            click.secho("✗ --rebase-source takes OLD=NEW and cannot be combined with --wait-for-builder", fg="red")
            sys.exit(2)
        kw["rebase_source"] = tuple(pairs)
    if backfill_captures_without_path is not None:
        spec = backfill_captures_without_path.strip()
        if spec.startswith("@"):
            try:
                raw_ids = Path(spec[1:]).expanduser().read_text(encoding="utf-8").splitlines()
            except OSError as e:
                click.secho(f"✗ --backfill-captures-without-path: cannot read {spec[1:]}: {e}", fg="red")
                sys.exit(2)
        else:
            raw_ids = spec.split(",")
        ids = tuple(sorted({x.strip() for x in raw_ids if x.strip() and not x.strip().startswith("#")}))
        if not ids:   # CSO 04:02Z: no backfill without naming the sessions expected
            click.secho("✗ --backfill-captures-without-path needs the sessions you expect: comma-separated session "
                        "ids or @FILE (one id per line); refusing to backfill an unnamed set", fg="red")
            sys.exit(2)
        if wait_for_builder is not None:   # a follower could be satisfied by a build that did NOT backfill
            click.secho("✗ --backfill-captures-without-path cannot be combined with --wait-for-builder", fg="red")
            sys.exit(2)
        kw["backfill_captures_without_path"] = ids
    try:
        if wait_for_builder is None:
            report = build(CONFIG_DIR, cfg, **kw)
        else:
            report = build_single_flight(CONFIG_DIR, cfg, wait=wait_for_builder, invoked_ns=invoked_ns,
                                         echo=click.echo, **kw)
    except BuilderBusy as e:
        click.secho(f"✗ {e}", fg="yellow")
        sys.exit(3)
    except EpochError as e:
        click.secho(f"✗ {e}", fg="red")
        sys.exit(1)
    if report.get("followed"):
        click.secho(
            f"✓ epoch {report['epoch_id']} SATISFIED this build: published by builder pid "
            f"{report.get('leader_pid') or '?'}, scan {report['scan_start']} to {report['scan_end']} "
            f"began after this command started; no second build", fg="green")
        return
    click.secho(
        f"✓ epoch {report['epoch_id']} PUBLISHED — docs: {report['docs']}, "
        f"scan {report['scan_start']} → {report['scan_end']}"
        + (f", pruned: {len(report['pruned'])}" if report.get("pruned") else ""),
        fg="green")
    if report.get("durability_caveat"):
        click.secho(f"  ⚠ {report['durability_caveat']}", fg="yellow")
    sw = report.get("sweep")
    if sw:
        if sw.get("skipped"):
            click.secho(f"  ⚠ capture spool NOT swept: {sw['skipped']} ({sw['staged']} staged)", fg="yellow")
        else:
            click.echo(f"  capture spool: {sw['swept']} archived, {sw['already']} already archived, {sw['failed']} failed, "
                       f"{sw['bytes']} bytes; {sw.get('receipts', 0)} receipt(s), {sw.get('ciphertext_files_copied', 0)} ciphertext file(s) copied")
            for f in sw.get("failures", []):
                click.secho(f"    ✗ {f}", fg="red")
    if report.get("captures_root"):   # K-0916: the root this build read (shred tombstones, captured documents)
        click.echo(f"  captures root: {report['captures_root']}")
    cdocs = report.get("captured_docs")
    if cdocs:   # index_captured_snapshots: what the build wrote, skipped, backfilled, dropped or deleted, by name
        import json as _json
        click.echo("  captured-session documents: " + _json.dumps(cdocs, sort_keys=True))


@epoch.command("status")
def epoch_status_cmd():
    """Current epoch, retained epochs, and the freshness watermark."""
    import sqlite3 as _sq

    from .epoch import current_epoch_id, epoch_db, leased_epochs, list_epochs

    cur = current_epoch_id(CONFIG_DIR)
    if cur is None:
        from .epoch import home_shape, EPOCH_TREE_MISSING, MARKER_NAME, read_marker
        from .config import CONFIG_DIR as _cd
        if home_shape(Path(_cd)) == EPOCH_TREE_MISSING:
            m = read_marker(Path(_cd))
            click.secho(f"✗ epochs/ is MISSING on an epoch-managed home ({MARKER_NAME}: last published "
                        f"{m.get('last_epoch_id', '?')} at {m.get('last_published_at', '?')}) — reads and writes refuse; "
                        f"Route 1: scripts/lbrain-restore.sh <backup>; Route 2: lbrain epoch build", fg="red")
        else:
            click.echo("legacy layout — no epoch marker; history unknown (no epoch has been published for this home, "
                       "or the marker was removed deliberately)")
        return
    click.echo(f"CURRENT: {cur}")
    con = _sq.connect(str(epoch_db(CONFIG_DIR, cur)))
    try:
        meta = dict(con.execute(
            "SELECT key, value FROM meta WHERE key IN "
            "('watermark_scan_start','watermark_scan_end','epoch_id')"))
    finally:
        con.close()
    click.echo(f"  index current as of: {meta.get('watermark_scan_end', 'unknown')}")
    leased = leased_epochs(CONFIG_DIR)
    for e in list_epochs(CONFIG_DIR):
        marks = ("*" if e == cur else " ") + ("L" if e in leased else " ")
        click.echo(f"  {marks} {e}")


@epoch.command("prune")
# A5 (CSO run 2026-09-11): the help said only "[default: 3]" and an operator following it would expect
# --keep 2 to leave two directories; it leaves three, because keep counts PRIOR epochs. Say so.
@click.option("--keep", default=3, show_default=True,
              help="PRIOR epochs to retain, not counting CURRENT (never removed), leased epochs or "
                   ".failed forensics: --keep 2 leaves CURRENT plus two.")
@click.option("--max-bytes", default=None, type=int, help="Byte cap across retained epochs.")
def epoch_prune_cmd(keep, max_bytes):
    """Remove old epochs (never CURRENT, leased, or .failed forensics)."""
    from .epoch import BuilderBusy, prune

    try:
        removed = prune(CONFIG_DIR, keep=keep, max_bytes=max_bytes)
    except BuilderBusy as e:
        click.secho(f"✗ prune refused: {e} (a build is live — rmtree never races it)", fg="yellow")
        sys.exit(3)
    click.echo(f"pruned: {len(removed)}" + (f" — {', '.join(removed)}" if removed else ""))


@main.command(name="capture-orphans")
@click.option("--claude-config-dir", "claude_dirs", multiple=True, type=click.Path(),
              help="A Claude Code config dir THIS seat uses (repeatable). Only declared locations are scanned.")
@click.option("--codex-home", "codex_homes", multiple=True, type=click.Path(), help="A Codex home this seat uses.")
@click.option("--grok-home", "grok_homes", multiple=True, type=click.Path(), help="A Grok home this seat uses.")
@click.option("--dry-run", is_flag=True, help="Report what would be staged; stage nothing.")
@click.option("--since", "since", default=None,
              help="UTC cutoff (YYYY-MM-DDTHH:MMZ or epoch seconds): skip transcripts last written before it. Launchers "
                   "pass the wiring date so a first launch does not sweep a seat's whole history into its brain.")
def capture_orphans_cmd(claude_dirs, codex_homes, grok_homes, dry_run, since):
    """Kill survival (b): stage this seat's transcripts that never reached the spool (a hard kill skips
    SessionEnd). Run from the launcher BEFORE the session starts; the next `epoch build` sweeps them.
    Exit 4, loudly, when captures are staged but this home has no archive passphrase: staged is not
    recovered, because without the passphrase the sweep never reaches the brain (CSO plan §4.7)."""
    from .archive.config import archive_passphrase
    from .orphans import recover
    from .spool import staged_count

    if not (claude_dirs or codex_homes or grok_homes):
        click.secho("✗ capture-orphans: no location declared (refusing to guess a seat's transcripts)", fg="red")
        sys.exit(2)
    home = Path(CONFIG_DIR)
    since_ts = None
    if since:
        import datetime as _dt
        try:
            since_ts = float(since)
        except ValueError:
            try:
                since_ts = _dt.datetime.strptime(since, "%Y-%m-%dT%H:%MZ").replace(tzinfo=_dt.timezone.utc).timestamp()
            except ValueError:
                click.secho(f"✗ capture-orphans: --since {since!r} is neither YYYY-MM-DDTHH:MMZ nor epoch seconds", fg="red")
                sys.exit(2)
    rep = recover(Config.load(), home, claude_dirs=claude_dirs, codex_homes=codex_homes,
                  grok_homes=grok_homes, dry_run=dry_run, since=since_ts)
    verb = "would stage" if dry_run else "staged"
    click.echo(f"capture-orphans: found {rep.found} · {verb} {len(rep.staged)} · already known {rep.known} · "
               f"older form (skipped) {rep.older} · before cutoff {rep.before_cutoff} · kept out {rep.kept_out} · live (skipped) {len(rep.live)} · "
               f"errors {len(rep.errors)}")
    for e in rep.errors:
        click.secho(f"  ✗ {e}", fg="red")
    n = staged_count(home)
    try:
        has_pass = bool(archive_passphrase())
    except Exception:
        has_pass = False
    if n and not has_pass:
        click.secho(f"✗ {n} capture(s) staged at {home} but NO archive passphrase: they will not reach the brain. "
                    "Set LBRAIN_ARCHIVE_PASSPHRASE in <home>/env.", fg="red")
        sys.exit(4)
    sys.exit(1 if rep.errors else 0)


# The `python -m lbrain.cli` entry point. MUST stay the last statement in this
# file: it used to sit mid-module (line 943 at d58b45f), so main() was dispatched
# before the rest of the file had been executed and EVERY command defined below it
# was silently absent — `whoami`, `resolve`, the archive group and (as written)
# `belief`. `lbrain <cmd>` worked, `python -m lbrain.cli <cmd>` answered "No such
# command", which reads as a missing feature rather than a loading order. Anomaly
# A-430; guarded by tests/test_beliefs.py::test_every_command_is_reachable_via_python_m.
if __name__ == "__main__":
    main()
