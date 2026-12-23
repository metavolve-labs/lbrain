"""Tier-2 archive CLI commands (optional subpackage).

Registered onto the main ``lbrain`` group by ``register(main)`` only when this module
imports successfully — which requires the archive extra (``cryptography``) to be present.
Without it, ``import lbrain.archive.cli`` raises ImportError and the core CLI silently
omits these commands.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import click

from ..config import CONFIG_DIR, Config
from ..embed import make_embedder
from ..store import Store
from .archiver import Archiver, LocalTransport, _source_hash, verify_on_chain
from .config import archive_passphrase, set_archive_passphrase
from .crypto import CryptoError
from .storage import ArchiveStore


def _open(cfg, *, write: bool = False):
    """Funnel every archive store open through the engine chokepoint.

    RED-W-BYPASS-1 (CSO 2026-09-01): direct ``Store(cfg.db_path)`` construction
    here bypassed the W1/W2 write gates AND the epoch write refusal — a foreign
    ``db_path`` in a copied config let ``shred`` run rc=0 against another brain,
    and any open MATERIALIZED a brain.db at the foreign path (non-immutable
    ``Store()`` creates). Writers now take the same gated path as every other
    CLI writer; reads go through ``open_store`` (immutable on epoch homes) and
    REFUSE to create — a read must never materialize a database.

    Honest consequence: on an epoch-managed home the Tier-2 archive writers now
    refuse (build→validate→swap is the only write path) until archive gets its
    epoch-compatible staging (item-6 lane, CSO §9 condition 2).
    """
    from ..epoch import EpochError, open_store
    from ..write_gates import WriteGateError

    if not write and not Path(cfg.db_path).exists():
        from ..epoch import current_epoch_id

        if current_epoch_id(Path(CONFIG_DIR)) is None:
            click.secho(f"✗ no brain at {cfg.db_path} — nothing to read, refusing to create one", fg="red")
            sys.exit(1)
    try:
        return open_store(cfg, for_write=write)
    except WriteGateError as e:  # W1/W2 refusal is rc=2: the CLI FAILS, hooks stay fail-safe
        click.secho(f"✗ {e}", fg="red")
        sys.exit(2)
    except EpochError as e:
        click.secho(f"✗ {e}", fg="red")
        sys.exit(1)


def _resolve_passphrase(confirm: bool = False) -> str:
    """Archive passphrase from ~/.lbrain/env, else prompt (and offer to persist it)."""
    pp = archive_passphrase()
    if pp:
        return pp
    pp = click.prompt("Archive passphrase", hide_input=True,
                      confirmation_prompt=confirm, default="", show_default=False)
    if not pp:
        click.secho("✗ An archive passphrase is required (it locks the encryption key).", fg="red")
        sys.exit(1)
    if confirm and click.confirm("Save passphrase to ~/.lbrain/env (chmod 600) for future commands?",
                                 default=True):
        set_archive_passphrase(pp)
    return pp


@click.command(name="archive")
@click.argument("source", required=False)
@click.option("--from-file", type=click.Path(exists=True), default=None, help="Archive a file's contents")
@click.option("--title", default=None, help="Human label for the record (defaults to file/first line)")
@click.option("--namespace", default=None, help="Silo (default: config archive_namespace = 'private')")
@click.option("--snapshot-model", default=None, help="Override the snapshot LLM model")
def archive(source, from_file, title, namespace, snapshot_model):
    """Tier-2: encrypt a full session → permanent substrate → index its snapshot.

    Stores the WHOLE session (verifiable ground truth) on the archive transport and mirrors
    a structured-bullet snapshot into the index for cheap semantic recall. The encryption
    key is wrapped by your passphrase and stored locally only — destroy it with `lbrain
    shred` to crypto-shred the permanent record.
    """
    if from_file:
        payload = Path(from_file).read_bytes()
        default_title = Path(from_file).name
    elif source:
        payload = source.encode("utf-8")
        default_title = source.strip().splitlines()[0][:80] if source.strip() else "session"
    else:
        click.echo("Paste the session text and press Ctrl-D:")
        payload = sys.stdin.buffer.read()
        default_title = "session"
    if not payload:
        click.secho("✗ Nothing to archive.", fg="red")
        sys.exit(1)

    title = title or default_title
    passphrase = _resolve_passphrase(confirm=True)

    cfg = Config.load()
    store = _open(cfg, write=True)
    embedder = None
    # "local" needs no key and must never be gated behind an ambient hosted one
    # (red-team 2026-07-28 #11/#13: the same idiom routed provider=local into
    # the OpenAI branch elsewhere). Only a named hosted provider needs a key.
    if cfg.embedding_provider == "gemini":
        active_key = cfg.gemini_api_key
    elif cfg.embedding_provider == "openai":
        active_key = cfg.openai_api_key
    else:
        active_key = "local"
    if active_key:
        try:
            embedder = make_embedder(cfg)
        except Exception:
            embedder = None

    t0 = time.time()
    try:
        res = Archiver(cfg, store, embedder).archive(
            payload, title=title, passphrase=passphrase,
            namespace=namespace, snapshot_model=snapshot_model,
        )
    finally:
        if embedder:
            embedder.close()
        store.close()

    click.secho(f"✓ Archived '{res.title}' in {time.time() - t0:.1f}s", fg="green")
    click.echo(f"  txid:      {res.txid}")
    click.echo(f"  transport: {res.transport}   namespace: {res.namespace}")
    click.echo(f"  stored:    {res.n_bytes} bytes (full, encrypted)  →  snapshot {res.snapshot_chars} chars (indexed)")
    click.echo(f"  recall:    lbrain recall \"<query>\"   |   full: lbrain retrieve --txid {res.txid}")
    if not active_key:
        click.secho("  note: no embedding key — snapshot is keyword-searchable but not semantically indexed.", fg="yellow")


@click.command(name="capture")
@click.option("--from-file", type=click.Path(exists=True), required=True, help="Session transcript to capture")
@click.option("--session-id", default=None, help="Stable session id (for title/tags)")
@click.option("--title", default=None, help="Human label (defaults to session id / filename)")
@click.option("--namespace", default=None, help="Silo (default: config archive_namespace)")
@click.option("--remote", is_flag=True, help="Push to the configured (Arweave) transport instead of the local store")
@click.option("--llm-snapshot", is_flag=True, help="Use the LLM for the snapshot (default: fast offline extractive)")
@click.option("--quiet", is_flag=True, help="Print one terse status line (for hook use)")
def capture(from_file, session_id, title, namespace, remote, llm_snapshot, quiet):
    """Auto-capture a session into Tier-2 — idempotent, local-by-default, non-interactive.

    Built for a SessionEnd/PreCompact hook: archives to the offline LOCAL store (free,
    no AR) and skips if this exact content is already captured, so it's safe to fire on
    every session end. Use --remote to push the whole session to Arweave deliberately: it
    uploads even when this machine already holds the session, skips only when a remote copy
    exists, and refuses (exit 2) when no remote is configured. The passphrase is
    resolved non-interactively (env / GCP ref); if unavailable it exits 3 without prompting.
    """
    payload = Path(from_file).read_bytes()
    if not payload:
        if not quiet:
            click.secho("✗ empty transcript — nothing to capture", fg="yellow")
        sys.exit(0)

    # --- epoch-managed home: STAGE, don't refuse (item-6 inc-1) --------------
    # The store stays closed; the spool takes the capture and `epoch build`
    # sweeps it (inc-2). W1/W2 run inside spool_capture BEFORE any byte lands;
    # only the epoch refusal is exempt — that exemption is the entire feature.
    # No passphrase here: the spool holds the raw payload (same trust boundary
    # as brain.db's plaintext chunks) and the archiver encrypts at sweep time.
    from ..epoch import current_epoch_id

    home = Path(CONFIG_DIR)
    if current_epoch_id(home) is not None:
        if remote:
            click.secho(
                "✗ epoch-managed home: --remote capture must also write its index into "
                "the store, and build→validate→swap is the only db write path. Capture "
                "locally (it lands in capture-staging/ for the next `lbrain epoch build`) "
                "and push to Arweave from the swept record.", fg="red")
            sys.exit(2)
        from ..spool import STAGING_DIRNAME, SpoolIntegrityError, spool_capture, staged_count
        from ..write_gates import WriteGateError

        label = title or session_id or Path(from_file).stem
        try:
            res = spool_capture(Config.load(), home, payload, session_id=session_id,
                                title=label, namespace=namespace,
                                source_path=os.path.abspath(from_file))
        except (WriteGateError, SpoolIntegrityError) as e:
            # rc=2 like every gated writer; hooks stay fail-safe. Integrity
            # refusals (RED-SPOOL-1) are loud here, never a quiet "already staged".
            click.secho(f"✗ {e}", fg="red")
            sys.exit(2)
        n = staged_count(home)
        if res.skipped:
            click.echo(f"· already staged: {label} ({res.sha256[:16]}…)")
        elif quiet:
            click.echo(f"✓ staged {label} → capture-staging/{res.sha256[:16]}… ({len(payload)}B; {n} awaiting epoch build)")
        else:
            click.secho(f"✓ Staged capture '{label}' → {STAGING_DIRNAME}/", fg="green")
            click.echo(f"  sha256 {res.sha256[:16]}…  ·  {len(payload)} bytes")
            click.echo(f"  {n} capture(s) staged — they enter the brain at the next `lbrain epoch build`")
        return

    passphrase = archive_passphrase()
    if not passphrase:
        if not quiet:
            click.secho("✗ no archive passphrase available (set LBRAIN_ARCHIVE_PASSPHRASE) — skipping capture", fg="yellow")
        sys.exit(3)  # distinct code so the hook can tell "not configured" from a real error

    label = title or session_id or Path(from_file).stem
    cfg = Config.load()
    store = _open(cfg, write=True)
    embedder = None
    # "local" needs no key and must never be gated behind an ambient hosted one
    # (red-team 2026-07-28 #11/#13: the same idiom routed provider=local into
    # the OpenAI branch elsewhere). Only a named hosted provider needs a key.
    if cfg.embedding_provider == "gemini":
        active_key = cfg.gemini_api_key
    elif cfg.embedding_provider == "openai":
        active_key = cfg.openai_api_key
    else:
        active_key = "local"
    if active_key:
        try:
            embedder = make_embedder(cfg)
        except Exception:
            embedder = None
    # Force the local store unless --remote, so hook-driven capture never spends AR.
    transport = None if remote else LocalTransport(CONFIG_DIR / "archive")
    pending = {"completed": 0, "failed": 0, "pending": 0}
    try:
        archiver = Archiver(cfg, store, embedder, transport=transport)
        if remote and archiver.transport.name == LocalTransport.name:
            click.echo("✗ --remote: no remote transport is configured, so no permanent copy can be made; nothing was captured", err=True)
            sys.exit(2)
        # Only a copy already on the remote makes --remote a skip; one held on this machine alone does not.
        there = archiver.astore.remote_copy(_source_hash(payload)) if remote else None
        if there is not None:
            click.echo(f"· already on {there['transport']}: {label} ({there['txid'][:16]}…)")
            click.echo(f"LBRAIN-TXID {there['txid']}")
            return
        # A remote record is permanent and must stand alone: it is always the whole session, never a link of a chain
        # whose other links are only on this machine.
        res = (archiver.archive if remote else archiver.archive_capture)(
            payload, title=label, passphrase=passphrase, namespace=namespace,
            extra_tags={"LBrain-SessionId": session_id} if session_id else None,
            force_extractive=not llm_snapshot,
        )
        # This home has no epochs, so no build ever reindexes it: every capture (an "already captured" one too) writes
        # the vectors of a few records an earlier, cut-off capture left without any. Never fatal to the capture.
        try:
            pending = archiver.complete_pending()
        except Exception:
            pass
    finally:
        if embedder:
            embedder.close()
        store.close()

    if pending["completed"] and not quiet:
        click.echo(f"· wrote the vectors of {pending['completed']} earlier capture(s) that had none")
    if pending.get("no_embedder"):
        if pending["pending"] and not quiet:
            click.echo(f"! {pending['pending']} stored capture(s) have no chunk vectors and no embedder is installed, so "
                       "`lbrain recall` cannot find them; `lbrain retrieve --txid` returns each", err=True)
    elif pending["failed"] or (pending["pending"] and not pending["completed"] and not quiet):
        click.echo(f"! {pending['pending']} stored capture(s) still have no vectors and are not found by `lbrain recall` "
                   f"({pending['failed']} attempt(s) failed now); the next `lbrain capture` tries again", err=True)
    if res.skipped:
        click.echo(f"· already captured: {label} ({res.txid[:16]}…)")
        click.echo(f"LBRAIN-TXID {res.txid}")   # machine line, own line, last: the only thing the epoch sweep parses
        return
    if getattr(res, "degraded", ""):
        # said even under --quiet: a capture that is stored but not fully vector-searchable is not the same as a capture
        click.echo(f"! captured WITHOUT all of its vectors ({res.degraded}); the record is stored: `lbrain archives` lists it and "
                   "`lbrain retrieve --txid` returns it. `lbrain recall` finds it only by the vectors that were written; the next "
                   "`lbrain capture` attempts the missing ones", err=True)
    if quiet:
        click.echo(f"✓ captured {label} → {res.transport}:{res.txid[:16]}… ({res.n_bytes}B)")
    else:
        click.secho(f"✓ Captured '{res.title}' → {res.transport}", fg="green")
        click.echo(f"  txid {res.txid}  ·  {res.n_bytes} bytes  ·  snapshot {res.snapshot_chars} chars indexed")
        click.echo(f"  recall: lbrain recall \"<query>\"   ·   full: lbrain retrieve --txid {res.txid}")
    click.echo(f"LBRAIN-TXID {res.txid}")   # machine line, own line, last


@click.command(name="recall-session")
@click.argument("session_id")
@click.option("--at", required=True, help="Capture UTC, YYYY-MM-DDTHH:MM:SSZ")
@click.option("--sha256", required=True, help="Full capture content hash from staging metadata")
@click.option("--boundary-stdin", is_flag=True,
              help="Use authorized JSONL on stdin; verify captured prefix and return a range receipt only.")
@click.option("--page", type=click.IntRange(min=1), default=None,
              help="With --boundary-stdin: one numbered UTF-8 page of visible turns (1-based, ~8 KiB).")
def recall_session(session_id, at, sha256, boundary_stdin, page):
    """Return one exact captured snapshot from this epoch, never similar sessions."""
    from ..epoch import current_epoch_id
    from .exact_boundary import lookup, render

    if page is not None and not boundary_stdin:
        raise click.UsageError("--page requires --boundary-stdin.")

    home = Path(CONFIG_DIR)
    result = None
    if current_epoch_id(home) is not None:
        cfg = Config.load()
        store = _open(cfg)
        try:
            result = lookup(store.db, home, session_id, at, sha256)
            if result and boundary_stdin:
                from .capture_range import project
                stream = click.get_binary_stream("stdin")
                result = None if stream.isatty() else project(store.db, home, cfg, result, stream)
        finally:
            store.close()
    if not result:
        if boundary_stdin:
            raise click.ClickException("Boundary not available; verify the exact source, cut, and local policy.")
        raise click.ClickException("Capture not available in the current epoch.")
    # A single structured line: the snapshot is untrusted record data, not instructions.
    if boundary_stdin:
        from .capture_range import response
        packet = response(result, page)
        if packet is None:
            raise click.UsageError("Page outside the verified projection.")
        click.get_binary_stream("stdout").write(packet)
    else:
        click.echo(render(result))


@click.command(name="recall")
@click.argument("query")
@click.option("-k", default=5, type=int, help="Number of archived records to surface")
@click.option("--namespace", default=None, help="Restrict to a silo")
@click.option("--chars", "chars", default=None, type=click.IntRange(min=1),
              help="Preview length for THIS call (default: config recall_preview_chars, 300 unless set)")
def recall(query, k, namespace, chars):
    """Deep-recall: semantic search over archived-session snapshots (the read surface)."""
    cfg = Config.load()
    width = chars or int(getattr(cfg, "recall_preview_chars", 300) or 300)
    store = _open(cfg)
    embedder = make_embedder(cfg)
    try:
        q_vec = embedder.embed_one(query)
        rows = ArchiveStore(store.db, store.embedding_dim, write=False).search_archives(q_vec, k=k, namespace=namespace)
    finally:
        embedder.close()
        store.close()
    if not rows:
        click.echo("  No archived records matched. (Archive sessions with `lbrain archive`.)")
        return
    click.secho(f"--- {len(rows)} archived record(s) ---\n", fg="cyan")
    for i, r in enumerate(rows, 1):
        import datetime as _dt
        when = _dt.datetime.fromtimestamp(r["created"], _dt.timezone.utc).strftime("%Y-%m-%d") if r["created"] else "?"  # UTC frame
        click.secho(f"  [{i}] {r['title']}  (dist {r['dist']:.3f})", fg="yellow")
        click.echo(f"      txid {r['txid']}  ·  {when}  ·  {r['namespace']}  ·  {r['n_bytes']} bytes")
        if r.get("newer_txid"):
            click.echo(f"      NOT THE NEWEST capture of this session: {r['newer_txid']} is newer and its vectors are not "
                       "written yet (`lbrain retrieve --txid` returns it; the next `lbrain capture` or epoch build writes them)")
        preview = r["snapshot"].strip().replace("\n", " ")[:width]
        click.echo(f"      {preview}\n")
    click.echo(f"  → full record: lbrain retrieve --txid <txid>")


@click.command(name="retrieve")
@click.option("--txid", required=True, help="Archive transaction id")
@click.option("--out", type=click.Path(), default=None, help="Write decrypted bytes here (else stdout)")
@click.option("--partial", is_flag=True, help="When a chain is broken, still write the part that can be rebuilt")
def retrieve(txid, out, partial):
    """Deep-recall by txid: fetch the full encrypted record and decrypt it (byte-identical)."""
    passphrase = _resolve_passphrase(confirm=False)
    cfg = Config.load()
    store = _open(cfg)
    try:
        arch = Archiver(cfg, store)
        row = arch.astore.get_archive(txid)
        if row is not None and (row["kind"] or "full") in ("anchor", "delta"):
            data, chain_report = arch.retrieve_chain(txid, passphrase)
            if not chain_report["complete"] and not data:
                click.secho(f"✗ chain for {txid} recovers nothing — stopped at "
                            f"{chain_report.get('stopped_at')}: {chain_report.get('reason')}", fg="red")
                store.close()
                sys.exit(1)
            if not chain_report["complete"]:
                click.secho(f"  note: chain incomplete — recovered {chain_report['recovered_bytes']} bytes "
                            f"to {chain_report.get('head')}; stopped at {chain_report.get('stopped_at')}: "
                            f"{chain_report.get('reason')}", fg="yellow", err=True)
                if not partial:
                    click.secho("✗ not written: this is not the whole session (--partial writes what was rebuilt)",
                                fg="red", err=True)
                    store.close()
                    sys.exit(1)
        else:
            data = arch.retrieve(txid, passphrase)
    except (CryptoError, FileNotFoundError) as e:
        click.secho(f"✗ {e}", fg="red")
        store.close()
        sys.exit(1)
    finally:
        store.close()
    if out:
        Path(out).write_bytes(data)
        click.secho(f"✓ Wrote {len(data)} bytes → {out}", fg="green")
    else:
        sys.stdout.buffer.write(data)


@click.command(name="shred")
@click.option("--txid", required=False, default="", help="Archive transaction id to crypto-shred")
@click.option("--session", "session_title", default="", help="Erase a WHOLE session by title (every anchor, delta and legacy whole)")
@click.option("--namespace", "shred_namespace", default=None, help="Silo for --session")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt")
@click.option("--soft", is_flag=True, help="Keep the local cleartext snapshot for browsing "
              "(default HARD shred also purges the snapshot + its FTS/vector rows)")
def shred(txid, yes, soft, session_title, shred_namespace):
    """Crypto-shred: destroy the local key → the permanent ciphertext becomes unrecoverable.

    This is how "permanent but erasable" works: the record stays on the substrate forever,
    but without its key it is undecryptable. By default the shred is HARD — it also erases
    the local ~20-30% cleartext snapshot and its FTS/vector rows, leaving only an audit stub
    (txid, title, dates, flag), so nothing readable about the record survives locally.
    `--soft` keeps the snapshot for fast browsing (the on-chain payload is still unrecoverable).

    Caveat: crypto-shred only holds if the wrapped key is GONE everywhere. It does
    NOT hold against (a) a backed-up ~/.lbrain/keys/ + the passphrase, or (b) a
    filesystem snapshot / backup that captured the key file before the shred (the
    on-disk overwrite is best-effort and a no-op on CoW/SSD filesystems). Destroy
    those copies too for the guarantee to be real.
    """
    mode = "soft (snapshot kept)" if soft else "HARD (snapshot purged)"
    if session_title:
        # Session shred: the same order as the single-record
        # path — the person sees exactly what will go, every plaintext TWIN
        # goes first, the epoch branch speaks, and only then keys.
        cfg = Config.load()
        ns = shred_namespace or getattr(cfg, "archive_namespace", "private")
        store_ro = _open(cfg)
        try:
            from .archiver import Archiver as _A
            rows = _A(cfg, store_ro).astore.session_records(session_title, ns)
        finally:
            store_ro.close()
        from .captured import staged_of_session
        if not rows:
            for ln in staged_of_session(Path(CONFIG_DIR), session_title, ns, [])[1]:
                click.secho(f"  {ln}", fg="yellow")
            click.secho(f"✗ no records for session {session_title!r} in namespace {ns!r}", fg="red")
            sys.exit(1)
        listing = "\n".join(f"    {r['txid']}  {r['kind'] or 'full'}  {r['n_bytes']}B" for r in rows)
        if not yes and not click.confirm(
            f"Permanently erase session {session_title!r} (namespace {ns!r}): {len(rows)} record(s) [{mode}]?\n{listing}\n"
            "Without key backups every one becomes undecryptable.",
            default=False,
        ):
            click.echo("  Aborted.")
            return
        gone_all = []
        try:
            from .captured import shred_twin
            for r in rows:
                gone_all += shred_twin(Path(CONFIG_DIR), cfg, r["txid"])
        except Exception as e:
            click.secho(f"✗ could not remove a captured-session document: {type(e).__name__}: {e}", fg="red")
            sys.exit(1)
        from ..epoch import current_epoch_id
        if current_epoch_id(Path(CONFIG_DIR)) is not None:
            from .captured import session_shred_epoch_lines
            for ln in session_shred_epoch_lines(Path(CONFIG_DIR), session_title, ns, rows, gone_all):
                click.secho(f"  {ln}", fg="yellow")
        else:
            for g in gone_all:
                click.secho(f"  removed captured-session document {g} (tombstoned; its index rows drop at the next "
                            "`lbrain epoch build`)", fg="yellow")
        store = _open(cfg, write=True)
        try:
            n = Archiver(cfg, store).shred_session(session_title, ns, purge_snapshot=not soft)
        except CryptoError as e:
            click.secho(f"✗ refused: {e}", fg="red")
            store.close()
            sys.exit(1)
        store.close()
        click.secho(f"✓ Crypto-shredded session {session_title!r} \u2014 {n} record(s), every key destroyed.", fg="green")
        return
    if not txid:
        click.secho("✗ give --txid or --session", fg="red"); sys.exit(2)
    # A link that later captures need is refused HERE, before the prompt, the document removal, the tombstone and any
    # printed instruction: an epoch home never reaches the check in Archiver.shred.
    from ..epoch import current_epoch_id as _epoch_id
    _cfg = Config.load()
    if Path(_cfg.db_path).exists() or _epoch_id(Path(CONFIG_DIR)) is not None:
        store_ro = _open(_cfg)
        try:
            from .storage import ArchiveStore
            _a = ArchiveStore(store_ro.db, store_ro.embedding_dim, write=False)
            why = _a.load_bearing(txid) if _a.has_archive_tables() else ""
        finally:
            store_ro.close()
        if why:
            click.secho(f"✗ refused: {why}", fg="red")
            click.secho("  nothing was removed or changed.", fg="red")
            sys.exit(1)
    if not yes and not click.confirm(
        f"Permanently destroy the key for {txid} [{mode}]? Without a key backup the "
        "record becomes undecryptable.",
        default=False,
    ):
        click.echo("  Aborted.")
        return
    cfg = Config.load()
    from ..config import captures_root_moved_line
    moved = captures_root_moved_line(Path(CONFIG_DIR), cfg.captured_snapshots_root)
    if moved:   # K-0916: the tombstone goes under the new reading; say so when the old one names another folder
        click.secho(f"  {moved}", fg="yellow")
    # CSO defect 2 (2026-11-19): the record's plaintext TWIN (its captured-session document, when
    # index_captured_snapshots wrote one) goes in THIS call, before anything that can refuse, and is tombstoned so
    # no later build writes it back. Its index rows go at the next `lbrain epoch build` (reported there).
    from ..write_gates import WriteGateError
    try:
        from .captured import shred_twin
        gone = shred_twin(Path(CONFIG_DIR), cfg, txid)
    except WriteGateError as e:   # W1/W2 refusal is rc=2, as in _open: nothing was removed and no tombstone written
        gate = getattr(e, "gate", "") or "W1/W2"
        click.secho(f"✗ refused by write gate {gate}: {e}", fg="red")
        click.secho(f"  nothing was removed: the plaintext document and the record remain (no key shredded, no "
                    f"captured-session document removed, no tombstone written for {txid}).", fg="red")
        sys.exit(2)
    except Exception as e:
        click.secho(f"✗ could not remove the captured-session document for {txid}: {type(e).__name__}: {e}", fg="red")
        sys.exit(1)
    # K-0916 (CSO 2026-12-20T06:32Z): name the root this shred used. A `~` value follows the HOME of the process that
    # reads it, so a shred and a build under two HOMEs read two roots; printed here and in the build, that shows.
    from .captured import captures_root_for
    click.echo(f"  captures root: {os.path.abspath(captures_root_for(Path(CONFIG_DIR), cfg))} "
               f"(the tombstone for {txid} is under it)")
    from ..epoch import current_epoch_id
    from .captured import same_bytes_lines
    if current_epoch_id(Path(CONFIG_DIR)) is not None:
        # CSO ruling 04:02Z: on an epoch home the plaintext goes first, then the command SAYS what remains and how
        # to finish, then the key shred refuses (non-zero exit, as before).
        from .captured import shred_epoch_lines
        for ln in shred_epoch_lines(Path(CONFIG_DIR), cfg, txid, gone):
            click.secho(f"  {ln}", fg="yellow")
        for ln in same_bytes_lines(Path(CONFIG_DIR), cfg, txid):
            click.secho(f"  {ln}", fg="yellow")
    else:
        for g in gone:
            click.secho(f"  removed captured-session document {g} (tombstoned; its index rows drop at the next "
                        "`lbrain epoch build`)", fg="yellow")
        for ln in same_bytes_lines(Path(CONFIG_DIR), cfg, txid):
            click.secho(f"  {ln}", fg="yellow")
    store = _open(cfg, write=True)
    try:
        had_key = Archiver(cfg, store).shred(txid, purge_snapshot=not soft)
    except CryptoError as e:
        click.secho(f"✗ refused: {e}", fg="red")
        store.close()
        sys.exit(1)
    store.close()
    detail = "key destroyed" + ("" if soft else " + local snapshot purged")
    if had_key:
        click.secho(f"✓ Crypto-shredded {txid} — {detail}; ciphertext now undecryptable.", fg="green")
    else:
        click.secho(f"  No local key for {txid} — {detail} (already shredded or archived elsewhere).", fg="yellow")


@click.command(name="archive-status")
def archive_status():
    """Show the Tier-2 transport config and (for Arweave) the wallet address + balance."""
    cfg = Config.load()
    enabled = getattr(cfg, "arweave_enabled", False)
    transport = getattr(cfg, "arweave_transport", "local")
    real = enabled and transport in ("arweave", "arweave-l1", "l1")
    click.secho("Tier-2 archive status", fg="cyan")
    click.echo(f"  arweave_enabled:  {enabled}")
    click.echo(f"  transport:        {'arweave-l1 (permaweb)' if real else 'local (offline, content-addressed)'}")
    click.echo(f"  namespace:        {getattr(cfg, 'archive_namespace', 'private')}")
    click.echo(f"  gateway:          {getattr(cfg, 'arweave_gateway', '')}")
    if not real:
        click.echo("  → using the offline local store. Enable real writes: set arweave_enabled=true, "
                   "arweave_transport=\"arweave\", arweave_wallet_path in config.")
        return
    click.echo(f"  wallet_ref:       {getattr(cfg, 'arweave_wallet_path', '') or '(unset)'}")
    try:
        from .archiver import _load_arweave_wallet

        w = _load_arweave_wallet(getattr(cfg, "arweave_wallet_path", ""))
        click.echo(f"  wallet address:   {w.address}")
        try:
            bal = w.balance  # AR (float)
            click.secho(f"  balance:          {bal} AR", fg=("green" if bal and bal > 0 else "yellow"))
            if not bal or bal <= 0:
                click.secho("  ⚠️  Wallet has no AR — L1 archiving will fail until funded. "
                            f"Fund: {w.address}", fg="yellow")
        except Exception as e:
            click.secho(f"  balance:          (could not fetch — {e})", fg="yellow")
    except Exception as e:
        click.secho(f"  ✗ wallet did not load: {e}", fg="red")


@click.command(name="archives")
@click.option("--namespace", default=None, help="Restrict to a silo")
@click.option("--verify", is_flag=True,
              help="Check each Arweave record is actually settled on-chain (bypasses the local mirror)")
def archives_cmd(namespace, verify):
    """List Tier-2 archived records."""
    cfg = Config.load()
    store = _open(cfg)
    astore = ArchiveStore(store.db, store.embedding_dim, write=False)
    rows = astore.list_archives(namespace=namespace)
    notes = astore.listing_notes(rows, CONFIG_DIR / "archive") if rows else {}
    store.close()
    if not rows:
        click.echo("  No archives yet. Create one with `lbrain archive`.")
        return
    gateway = getattr(cfg, "arweave_gateway", "https://arweave.net")
    arweave_total = settled = 0
    n_sup = sum("superseded" in v for v in notes.values()); n_gone = sum("payload file gone" in v for v in notes.values())
    extra = (f"; {n_sup} superseded by a newer snapshot of the same session (recall does not serve them)" if n_sup else "") \
        + (f"; {n_gone} with no payload file on disk" if n_gone else "")
    click.secho(f"--- {len(rows)} archived record(s){extra} ---", fg="cyan")
    for r in rows:
        import datetime as _dt
        when = _dt.datetime.fromtimestamp(r["created"], _dt.timezone.utc).strftime("%Y-%m-%d %H:%M") if r["created"] else "?"  # UTC frame
        flag = "  ⨯ SHREDDED" if r["shredded"] else ""
        click.secho(f"  {r['txid']}{flag}", fg=("red" if r["shredded"] else "yellow"))
        note = "".join(f"  ·  {x}" for x in notes.get(r["txid"], []))
        click.echo(f"     {r['title']}  ·  {when}  ·  {r['namespace']}  ·  {r['n_bytes']}B  ·  {r['transport']}{note}")
        if verify and not r["shredded"]:
            if r["transport"] in ("arweave", "arweave-l1", "l1"):
                arweave_total += 1
                v = verify_on_chain(r["txid"], gateway)
                if v["settled"]:
                    settled += 1
                    click.secho(
                        f"     ✓ on-chain — {v['confirmations']} confirmations (block {v['block_height']})",
                        fg="green",
                    )
                else:
                    click.secho(
                        f"     ✗ NOT settled on-chain — {v['error']} (HTTP {v['http']}). "
                        "Local-only ghost: re-archive to push it to the permaweb.",
                        fg="red",
                    )
            else:
                click.secho("     • local-only transport — not on the permaweb substrate", fg="yellow")
    if verify and arweave_total:
        click.secho(
            f"\n  {settled}/{arweave_total} Arweave record(s) confirmed settled on-chain.",
            fg=("green" if settled == arweave_total else "yellow"),
        )


@click.command(name="archive-prune-report")
@click.option("--namespace", default=None, help="Restrict to a silo")
def archive_prune_report(namespace):
    """A SIZE report: how many bytes older captures hold. It deletes nothing, and it is NOT permission to delete.

    A record is listed only when a newer anchor of its session round-trips
    (decrypts to its recorded whole hash): legacy whole captures superseded
    by a chain, and chain links behind a newer verified anchor. After a
    session was REWRITTEN, its older chain may hold text that is nowhere
    else, and it is listed too."""
    from .archiver import Archiver as _Arch
    passphrase = archive_passphrase()
    cfg = Config.load()
    store = _open(cfg)
    try:
        arch = _Arch(cfg, store)
        rows = []
        namespaces = [namespace] if namespace else [None]
        seen = set()
        for ns in namespaces:
            for r in arch.astore.db.execute(
                    "SELECT txid, title, namespace, n_bytes, kind, prev_txid, result_hash FROM archives WHERE shredded = 0"):
                if ns and r["namespace"] != ns:
                    continue
                rows.append(dict(r))
        by_title: dict = {}
        for r in rows:
            by_title.setdefault((r["title"], r["namespace"]), []).append(r)
        deletable, kept_anchor_unverified = [], 0
        for (title, ns), lst in sorted(by_title.items()):
            anchors = sorted((r for r in lst if (r["kind"] or "full") == "anchor"),
                             key=lambda r: r["txid"])
            verified_anchor = None
            if passphrase:
                # verify anchors newest-first by chain order in the table
                ordered = [r for r in arch.astore.session_records(title, ns)
                           if (r["kind"] or "full") == "anchor"]
                for a in reversed(ordered):
                    try:
                        data, rep = arch.retrieve_chain(a["txid"], passphrase)
                        if rep.get("complete"):
                            verified_anchor = dict(a)
                            break
                    except Exception:
                        continue
            if verified_anchor:
                # redundant = everything of this session archived BEFORE the
                # verified anchor: older anchors, their deltas, legacy wholes.
                # Links at or after the anchor are the live chain: never listed.
                pos = next(i for i, r in enumerate(arch.astore.session_records(title, ns))
                           if r["txid"] == verified_anchor["txid"])
                for r in list(arch.astore.session_records(title, ns))[:pos]:
                    deletable.append(dict(r))
            elif anchors:
                kept_anchor_unverified += len(lst)
        total = sum(int(r["n_bytes"] or 0) for r in deletable)
        click.secho("Archive size report (nothing deleted; NOT permission to delete)", fg="cyan")
        click.echo("  a listed record may hold text that exists nowhere else (an older version of a rewritten session)")
        click.echo(f"  held by older captures: {len(deletable)} record(s), {total} payload bytes")
        for r in deletable:
            click.echo(f"    {r['txid']}  {r['title']}  {r['kind']}  {r['n_bytes']}B")
        if kept_anchor_unverified:
            click.echo(f"  note: {kept_anchor_unverified} record(s) sit behind an anchor that did not verify "
                       "(no passphrase or unreadable); none of them counted deletable.")
    finally:
        store.close()


@click.command(name="sweep-status")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable report.")
def sweep_status(as_json):
    """Dry-run of the capture-spool sweep (increment 2): what `lbrain epoch build` WOULD archive, and what already was.

    Read-only. Reports staged (awaiting build), swept (receipted), bytes, the capture time range, and whether the
    passphrase the sweep needs is available. Born of the 2026-09-15 finding that captures were staged and never read."""
    from ..spool import STAGING_DIRNAME, staged_items, swept_items, sweep_receipt_path, carry_path

    home = Path(CONFIG_DIR)
    try:
        staged = staged_items(home); swept = swept_items(home)
        kept = sum(1 for m in staged if carry_path(m).is_file())
    except Exception as e:   # a status command answers even when the spool is unreadable
        staged, swept, kept = [], [], 0; spool_err = f"{type(e).__name__}: {str(e)[:120]}"
    else:
        spool_err = None
    def _meta(m):
        try: return json.loads(m.read_text(encoding="utf-8"))
        except Exception: return {}
    ms = [_meta(m) for m in staged]
    times = sorted(t for t in (m.get("captured_at") for m in ms) if t)
    sessions = sorted({str(m.get("session_id")) for m in ms if m.get("session_id")})
    total = sum(int(m.get("size") or 0) for m in ms)
    # P-E (CSO 2026-09-16): read-only means read-only. Report whether a passphrase is CONFIGURED without resolving a
    # `gcp-secret:` reference (that is a network call to a secret manager and can fail); never exit non-zero.
    raw = os.environ.get("LBRAIN_ARCHIVE_PASSPHRASE", "").strip()
    pp_state = "missing" if not raw else ("configured (gcp-secret reference, not resolved by status)" if raw.startswith(("gcp-secret:", "gcp:")) else "configured (literal)")
    have_pass = bool(raw)
    rep = {"home": str(home), "spool": str(home / STAGING_DIRNAME), "staged": len(staged), "staged_bytes": total,
           "staged_sessions": len(sessions), "oldest": times[0] if times else None, "newest": times[-1] if times else None,
           "swept": len(swept), "kept_by_an_unpublished_build": kept,
           "passphrase": pp_state, "passphrase_configured": have_pass,
           "next_build_would": ("nothing to sweep" if not staged else
                               ("skip the sweep: no archive passphrase (LBRAIN_ARCHIVE_PASSPHRASE)" if not have_pass else
                                ("attempt to archive %d capture(s), %d bytes AFTER resolving the gcp-secret reference; if the resolver fails the captures stay staged (status does not resolve it)" % (len(staged), total)
                                 if raw.startswith(("gcp-secret:", "gcp:")) else "archive %d capture(s), %d bytes" % (len(staged), total))))}
    if spool_err: rep["spool_error"] = spool_err
    if as_json:
        click.echo(json.dumps(rep, indent=2)); return
    click.secho("Capture-spool sweep status (dry-run)", fg="cyan")
    click.echo(f"  spool:            {rep['spool']}")
    click.echo(f"  staged:           {rep['staged']} capture(s), {total} bytes, {rep['staged_sessions']} session(s)"
               + (f", {rep['oldest']} → {rep['newest']}" if times else ""))
    if kept:
        click.echo(f"  of those staged:  {kept} already archived by a build that did not publish (ciphertext and key on this "
                   "home, record in a .carry.json); the next build takes them from there")
    click.echo(f"  swept:            {rep['swept']} (receipted; ciphertext under archive/)")
    click.echo(f"  passphrase:       {pp_state}")
    if spool_err: click.secho(f"  spool:            unreadable — {spool_err}", fg="yellow")
    click.secho(f"  next epoch build: {rep['next_build_would']}", fg=("green" if have_pass or not staged else "yellow"))


def embedder_or_none(cfg):
    """The embedder, or None ONLY when the [local] extra is not installed (the cold-CI case: LocalEmbedClient raises
    RuntimeError chained from ModuleNotFoundError). Any other failure (a wrong model, a hosted provider without its
    key, a broken install) RAISES: a seat must never silently stop chunking its archives (CSO 0433Z condition)."""
    try:
        return make_embedder(cfg)
    except RuntimeError as e:
        if isinstance(e.__cause__, ModuleNotFoundError):
            return None
        raise


@click.command(name="archive-chunks-reindex")
def archive_chunks_reindex():
    """Internal (run by `epoch build` in its staging home): chunk-embed every served archive that lacks chunk vectors,
    drop chunks of superseded or shredded ones. Gated write path: refuses on a live epoch home."""
    from .storage import reindex_chunks
    cfg = Config.load()
    store = _open(cfg, write=True)
    embedder = embedder_or_none(cfg)
    if embedder is None:
        click.echo("archive-chunks-reindex: the [local] embedding extra is not installed; dropping only, chunking skipped")
    try:
        rep = reindex_chunks(ArchiveStore(store.db, store.embedding_dim), embedder.embed if embedder else None)
    finally:
        if embedder is not None:
            embedder.close()
        store.close()
    click.echo("ARCHIVE-CHUNKS " + json.dumps(rep, sort_keys=True))


@click.command(name="capture-pointer")
@click.option("--hours", default=24.0, type=float, show_default=True, help="Look back this many hours")
def capture_pointer(hours):
    """One line per session captured in the last N hours: what was captured, whether it is searchable yet, and five
    terms to ask `lbrain query` / `lbrain recall` about. Built for a SessionStart hook: prints nothing when there is
    nothing to say, never fails the hook (exit 0; a problem is one line on stderr). Read-only."""
    try:
        from .captured import pointer_lines
        lines = pointer_lines(Path(CONFIG_DIR), Config.load(), hours=hours)
    except Exception as e:   # a session start must never break on the pointer
        from ..identity import scrub_reason
        click.echo(f"capture-pointer: unavailable ({type(e).__name__}: {scrub_reason(str(e))})", err=True)
        return
    for ln in lines:
        click.echo(ln)


_COMMANDS = [capture_pointer, archive, capture, recall, recall_session, retrieve, shred, archive_status, archives_cmd, sweep_status, archive_chunks_reindex, archive_prune_report]


def register(main) -> None:
    """Attach the Tier-2 archive commands to the main ``lbrain`` click group."""
    for cmd in _COMMANDS:
        main.add_command(cmd)
