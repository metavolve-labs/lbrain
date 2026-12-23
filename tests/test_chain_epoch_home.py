"""A growing session on an epoch-managed home, through real builds: chains form ACROSS builds, the spool drains, and
every capture rebuilds whole from the home. Real builds, real crypto, throwaway homes, synthetic text only."""
import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

pytest.importorskip("cryptography")
pytest.importorskip("sqlite_vec")

from lbrain import epoch, epoch_build                            # noqa: E402

SRC = str(Path(epoch_build.__file__).resolve().parent.parent)
SID = "synthetic-grow"


def _shim(tmp_path: Path) -> Path:
    s = tmp_path / "lbrain-under-test"
    s.write_text("#!/bin/sh\n"
                 f"exec env PYTHONPATH={SRC} {sys.executable} -c \"import sys; sys.argv=['lbrain']+sys.argv[1:]; "
                 "from lbrain.cli import main; main()\" \"$@\"\n")
    s.chmod(0o755)
    return s


def _part(i: int) -> bytes:
    return (f"## turn {i}\n" + hashlib.sha256(str(i).encode()).hexdigest() * 60 + "\n").encode()


def _home(tmp_path, monkeypatch):
    from test_epoch_build import _mk_home, _seed_legacy
    home, srcs = _mk_home(tmp_path)
    _seed_legacy(home)
    monkeypatch.setenv("LBRAIN_ARCHIVE_PASSPHRASE", "synthetic-pass")
    return home, srcs


def _stage(home: Path, payload: bytes, title: str = SID) -> None:
    from lbrain.config import Config
    from lbrain.spool import spool_capture
    c = Config(); c.db_path = home / "brain.db"
    spool_capture(c, home, payload, session_id=title, title=title, namespace="private",
                  source_path=f"/tmp/{title}.jsonl")


def _build(home, srcs, shim):
    from test_epoch_build import _cfg
    rep = epoch_build.build(home, _cfg(home, srcs), lbrain_bin=str(shim))
    assert rep["published"], rep
    return rep


def _rows(home: Path, eid: str) -> list[dict]:
    con = sqlite3.connect(f"file:{epoch.epoch_db(home, eid)}?mode=ro", uri=True); con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute("SELECT * FROM archives WHERE shredded = 0 ORDER BY archive_id")]
    finally:
        con.close()


def _payloads(home: Path) -> list[str]:
    return sorted(p.name for p in (home / "capture-staging").glob("*.transcript"))


def test_a_session_growing_across_builds_is_a_chain_and_the_spool_drains(tmp_path, monkeypatch):
    home, srcs = _home(tmp_path, monkeypatch); shim = _shim(tmp_path)
    whole, cuts, reps = b"", [], []
    for i in range(3):
        whole += _part(i) if i else b"".join(_part(100 + j) for j in range(8))
        cuts.append(whole); _stage(home, whole)
        reps.append(_build(home, srcs, shim))
    rows = _rows(home, reps[-1]["epoch_id"])
    assert [r["kind"] for r in rows] == ["anchor", "delta", "delta"]
    assert [r["n_bytes"] for r in rows] == [len(cuts[0]), len(_part(1)), len(_part(2))]
    assert _payloads(home) == [], reps[-1]["sweep"]
    assert [r["sweep"]["reclaimed"] for r in reps] == [1, 1, 1]
    from lbrain.archive.captured import _chain_bytes_from_home
    for r, cut in zip(rows, cuts):
        assert _chain_bytes_from_home(home, r["txid"], hashlib.sha256(cut).hexdigest()) == cut


def test_a_build_killed_after_a_delta_carries_it_as_a_delta(tmp_path, monkeypatch):
    home, srcs = _home(tmp_path, monkeypatch); shim = _shim(tmp_path)
    one = b"".join(_part(100 + j) for j in range(8)); two = one + _part(1)
    _stage(home, one); _build(home, srcs, shim)
    _stage(home, two)

    class Killed(BaseException):
        pass

    real = epoch_build._sweep_spool

    def sweep_then_die(*a, **k):
        real(*a, **k)
        raise Killed()

    monkeypatch.setattr(epoch_build, "_sweep_spool", sweep_then_die)
    with pytest.raises(Killed):
        _build(home, srcs, shim)
    monkeypatch.setattr(epoch_build, "_sweep_spool", real)
    from lbrain.spool import carry_files
    carries = [json.loads(p.read_text()) for p in carry_files(home)]
    assert [c["kind"] for c in carries] == ["delta"]
    rep = _build(home, srcs, shim)
    assert rep["sweep"]["carried"] == 1, rep["sweep"]
    rows = _rows(home, rep["epoch_id"])
    assert [r["kind"] for r in rows] == ["anchor", "delta"]
    assert rows[1]["prev_txid"] == rows[0]["txid"] and rows[1]["total_bytes"] == len(two)
    assert _payloads(home) == []
    # and the next capture extends the carried link
    _stage(home, two + _part(2)); rep = _build(home, srcs, shim)
    assert [r["kind"] for r in _rows(home, rep["epoch_id"])] == ["anchor", "delta", "delta"]


def test_a_delta_whose_earlier_file_is_gone_from_the_home_is_followed_by_an_anchor(tmp_path, monkeypatch):
    home, srcs = _home(tmp_path, monkeypatch); shim = _shim(tmp_path)
    whole = b"".join(_part(100 + j) for j in range(8))
    _stage(home, whole); rep = _build(home, srcs, shim)
    (home / "archive" / f"{_rows(home, rep['epoch_id'])[0]['txid']}.bin").unlink()
    whole += _part(1); _stage(home, whole); rep = _build(home, srcs, shim)
    assert [r["kind"] for r in _rows(home, rep["epoch_id"])] == ["anchor", "anchor"]
    assert _payloads(home) == []


def test_the_exact_lookup_finds_a_delta_by_the_hash_of_the_whole_session(tmp_path, monkeypatch):
    from lbrain.archive.exact_boundary import lookup
    home, srcs = _home(tmp_path, monkeypatch); shim = _shim(tmp_path)
    one = b"".join(_part(100 + j) for j in range(8)); two = one + _part(1)
    for cut in (one, two):
        _stage(home, cut); rep = _build(home, srcs, shim)
    sha = hashlib.sha256(two).hexdigest()
    meta = next(m for m in (json.loads(p.read_text()) for p in (home / "capture-staging").glob("*.meta.json"))
                if m["sha256"] == sha)
    con = sqlite3.connect(f"file:{epoch.epoch_db(home, rep['epoch_id'])}?mode=ro", uri=True)
    try:
        got = lookup(con, home, SID, meta["captured_at"], sha)
    finally:
        con.close()
    assert got and got["txid"] == _rows(home, rep["epoch_id"])[-1]["txid"]


def _index(tmp_path, chain_columns: bool):
    from types import SimpleNamespace
    con = sqlite3.connect(tmp_path / "i.db"); con.row_factory = sqlite3.Row
    extra = ", kind TEXT DEFAULT 'full', prev_txid TEXT DEFAULT ''" if chain_columns else ""
    con.execute("CREATE TABLE archives (archive_id INTEGER PRIMARY KEY, txid TEXT, title TEXT, namespace TEXT, "
                f"n_bytes INTEGER, created REAL, embedded INTEGER, shredded INTEGER DEFAULT 0{extra})")
    return con, SimpleNamespace(db=con)


def test_an_index_written_before_chains_is_read_as_it_is(tmp_path):
    from lbrain.archive.storage import ArchiveStore
    con, ns = _index(tmp_path, chain_columns=False)
    con.executemany("INSERT INTO archives VALUES (?, ?, 's', 'p', ?, ?, 1, 0)", [(1, "a", 10, 1.0), (2, "b", 20, 2.0)])
    assert ArchiveStore.superseded_ids(ns) == {1}
    assert ArchiveStore.get_archive(ns, "b")["kind"] == "full"
    assert ArchiveStore.session_records(ns, "s", "p")[0]["prev_txid"] == ""


def test_an_unindexed_chain_head_does_not_hide_the_indexed_link_behind_it(tmp_path):
    from types import SimpleNamespace

    from lbrain.archive.storage import ArchiveStore
    con, ns = _index(tmp_path, chain_columns=True)
    ns.has_chunk_tables = lambda: False
    con.executemany("INSERT INTO archives VALUES (?, ?, 's', 'p', ?, ?, ?, 0, ?, ?)",
                    [(1, "w", 90, 1.0, 1, "full", ""), (2, "a", 100, 2.0, 1, "anchor", ""),
                     (3, "d1", 5, 3.0, 1, "delta", "a"), (4, "d2", 5, 4.0, 0, "delta", "d1")])
    assert ArchiveStore._supersession(ns, "record") == ({1, 2, 3}, {})
    assert ArchiveStore._supersession(ns, "vector") == ({1, 2, 4}, {3: 4})


# ---- repeats, late captures, erasing: on a home without builds and through real builds ---------------------------

def _run(shim, home, *args):
    import os
    import subprocess
    p = subprocess.run([str(shim), *args], env={**os.environ, "LBRAIN_HOME": str(home)}, capture_output=True, text=True)
    return p.returncode, p.stdout + p.stderr


def _served(home, eid):
    from lbrain.archive.captured import served_archives
    ids = {a["txid"] for a in served_archives(epoch.epoch_db(home, eid), immutable=True)}
    return [r["total_bytes"] for r in _rows(home, eid) if r["txid"] in ids]


def _base() -> bytes:
    return b"".join(_part(100 + j) for j in range(8))


def test_a_repeat_of_an_older_state_is_not_stored_again(tmp_path, monkeypatch):
    from test_archive import PASS
    from test_archive_chain import TITLE, _arc, _lines
    arc, store = _arc(tmp_path, monkeypatch); a, b = _lines(0, 20), _lines(0, 40)
    legacy = _lines(0, 10)
    arc.archive(legacy, title=TITLE, passphrase=PASS, force_extractive=True)
    for p in (a, b):
        arc.archive_capture(p, title=TITLE, passphrase=PASS, force_extractive=True)
    before = len(arc.astore.session_records(TITLE, "private"))
    for p in (a, legacy, b):
        assert arc.archive_capture(p, title=TITLE, passphrase=PASS, force_extractive=True).skipped
    rows = arc.astore.session_records(TITLE, "private")
    assert len(rows) == before
    assert [r["total_bytes"] for r in rows if r["archive_id"] not in arc.astore.superseded_ids()] == [len(b)]
    store.close()


def test_a_late_older_state_is_kept_whole_and_never_served_across_builds(tmp_path, monkeypatch):
    home, srcs = _home(tmp_path, monkeypatch); shim = _shim(tmp_path)
    one = _base(); three = one + _part(1) + _part(2); late = one + _part(1)
    for cut in (one, three, late):
        _stage(home, cut); rep = _build(home, srcs, shim)
    rows = _rows(home, rep["epoch_id"])
    assert [r["kind"] for r in rows] == ["anchor", "delta", "full"]
    assert _served(home, rep["epoch_id"]) == [len(three)]
    assert _payloads(home) == []
    _stage(home, three + _part(3)); rep = _build(home, srcs, shim)      # the chain goes on from its head
    assert [r["kind"] for r in _rows(home, rep["epoch_id"])] == ["anchor", "delta", "full", "delta"]
    assert _served(home, rep["epoch_id"]) == [len(three) + len(_part(3))]


def test_a_rewritten_shorter_session_is_served_across_builds(tmp_path, monkeypatch):
    home, srcs = _home(tmp_path, monkeypatch); shim = _shim(tmp_path)
    new = _part(50) + _part(51)
    for cut in (_base(), new):
        _stage(home, cut); rep = _build(home, srcs, shim)
    assert [r["kind"] for r in _rows(home, rep["epoch_id"])] == ["anchor", "anchor"]
    assert _served(home, rep["epoch_id"]) == [len(new)]


def test_shredding_a_needed_link_on_an_epoch_home_is_refused_before_anything_changes(tmp_path, monkeypatch):
    home, srcs = _home(tmp_path, monkeypatch); shim = _shim(tmp_path)
    for cut in (_base(), _base() + _part(1)):
        _stage(home, cut); rep = _build(home, srcs, shim)
    first = _rows(home, rep["epoch_id"])[0]["txid"]
    rc, out = _run(shim, home, "shred", "--txid", first, "--yes")
    assert rc == 1 and "predecessor" in out and "shred -u" not in out
    assert (home / "keys" / f"{first}.key").is_file()
    assert not list(home.rglob(f".shredded/{first}"))


def test_the_one_command_a_session_shred_prints_erases_it_all(tmp_path, monkeypatch):
    import re
    import subprocess
    home, srcs = _home(tmp_path, monkeypatch); shim = _shim(tmp_path)
    for cut in (_base(), _base() + _part(1)):
        _stage(home, cut); rep = _build(home, srcs, shim)
    rows = _rows(home, rep["epoch_id"])
    _stage(home, _base() + _part(1) + _part(2))
    _stage(home, _part(70), title="another session")
    rc, out = _run(shim, home, "shred", "--session", SID, "--namespace", "private", "--yes")
    assert rc != 0 and out.count("to erase the whole session, run:") == 1 and "still staged" in out
    cmd = re.search(r"run: (.*?) && lbrain epoch build", out).group(1)
    subprocess.run(["sh", "-ec", cmd], check=True)
    rep = _build(home, srcs, shim)
    assert not [r for r in rows if (home / "keys" / f"{r['txid']}.key").exists()]
    left = _rows(home, rep["epoch_id"])
    assert [r["title"] for r in left] == ["another session"]


def test_retrieve_of_a_broken_chain_fails_unless_a_part_is_asked_for(tmp_path, monkeypatch):
    home, srcs = _home(tmp_path, monkeypatch); shim = _shim(tmp_path)
    for cut in (_base(), _base() + _part(1)):
        _stage(home, cut); rep = _build(home, srcs, shim)
    last = _rows(home, rep["epoch_id"])[1]["txid"]
    out = tmp_path / "o.bin"
    assert _run(shim, home, "retrieve", "--txid", last, "--out", str(out))[0] == 0
    assert out.read_bytes() == _base() + _part(1)
    out.unlink(); (home / "archive" / f"{last}.bin").unlink()
    rc, _ = _run(shim, home, "retrieve", "--txid", last, "--out", str(out))
    assert rc == 1 and not out.exists()
    rc, _ = _run(shim, home, "retrieve", "--txid", last, "--out", str(out), "--partial")
    assert rc == 0 and out.read_bytes() == _base()


# ---- what a session is served from when whole captures and a chain are mixed ------------------------------------

def _mix(tmp_path, monkeypatch, steps):
    """Run (kind, turns) steps on a home without builds: "c" a capture, "w" a whole archive as an older engine writes."""
    from test_archive import PASS
    from test_archive_chain import TITLE, _arc, _lines
    arc, store = _arc(tmp_path, monkeypatch)
    for k, n in steps:
        if k == "c":
            arc.archive_capture(_lines(0, n), title=TITLE, passphrase=PASS, force_extractive=True)
        else:
            arc.archive(_lines(0, n), title=TITLE, passphrase=PASS, force_extractive=True)
    rows = arc.astore.session_records(TITLE, "private")
    out = {}
    for route in ("record", "vector"):
        sup = arc.astore.superseded_ids(route)
        out[route] = [r["total_bytes"] for r in rows if r["archive_id"] not in sup]
    assert out["record"] == out["vector"]
    assert arc.astore.served_record(TITLE, "private")["total_bytes"] == out["record"][0]
    store.close()
    return out["record"], [r["kind"] for r in rows], lambda n: len(_lines(0, n))


@pytest.mark.parametrize("steps,serves,kinds", [
    ([("c", 20), ("w", 60)], 60, ["anchor", "full"]),                              # a newer, larger whole
    ([("c", 20), ("c", 40), ("w", 30)], 40, ["anchor", "delta", "full"]),          # a late, smaller whole
    ([("w", 60), ("c", 20)], 60, ["full", "full"]),                                # the upgrade: a late first capture
    ([("w", 60), ("c", 70)], 70, ["full", "anchor"]),                              # the upgrade: an ordinary one
    ([("c", 20), ("w", 40), ("c", 60)], 60, ["anchor", "full", "delta"]),          # the chain goes past the whole
    ([("c", 20), ("w", 60), ("c", 40)], 60, ["anchor", "full", "full"]),           # late: past the head, not the whole
])
def test_the_newest_text_is_served_when_whole_captures_and_a_chain_are_mixed(tmp_path, monkeypatch, steps, serves, kinds):
    got, have, size = _mix(tmp_path, monkeypatch, steps)
    assert got == [size(serves)] and have == kinds


def test_a_passphrase_change_starts_a_new_chain_that_the_new_passphrase_rebuilds(tmp_path, monkeypatch):
    from test_archive import PASS
    from test_archive_chain import TITLE, _arc, _lines
    arc, store = _arc(tmp_path, monkeypatch)
    arc.archive_capture(_lines(0, 20), title=TITLE, passphrase=PASS, force_extractive=True)
    for n in (40, 60):
        res = arc.archive_capture(_lines(0, n), title=TITLE, passphrase="another-pass", force_extractive=True)
    assert [r["kind"] for r in arc.astore.session_records(TITLE, "private")] == ["anchor", "anchor", "delta"]
    data, rep = arc.retrieve_chain(res.txid, "another-pass")
    assert rep["complete"] and data == _lines(0, 60)
    store.close()


def test_a_remote_capture_after_a_local_one_uploads_the_whole_session(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from lbrain.archive import archiver as am
    from lbrain.archive import cli as ac
    from test_archive import PASS, _cfg
    cfg, _ = _cfg(tmp_path, monkeypatch)
    sent = []

    class Remote(am.LocalTransport):
        name = "arweave"

        def put(self, data, tags):
            sent.append(tags)
            return super().put(data, tags)

    monkeypatch.setattr(ac, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(ac.Config, "load", classmethod(lambda cls: cfg))
    monkeypatch.setattr(ac, "archive_passphrase", lambda: PASS)
    monkeypatch.setattr(am, "make_transport", lambda c: Remote(tmp_path / "remote"))
    from lbrain.store import Store
    monkeypatch.setattr(ac, "_open", lambda c, write=False: Store(tmp_path / "brain.db", embedding_dim=c.embedding_dim))
    f = tmp_path / "s.jsonl"
    whole = _base()
    for data, extra in ((whole, []), (whole + _part(1), []), (whole + _part(1) + _part(2), ["--remote"])):
        f.write_bytes(data)
        r = CliRunner().invoke(ac.capture, ["--from-file", str(f), "--session-id", "s", "--namespace", "private", *extra])
        assert r.exit_code == 0, r.output
    assert [t["LBrain-Kind"] for t in sent] == ["full"] and "LBrain-Prev-Txid" not in sent[0]
    # The same bytes again: they are on the remote already, which is a plain skip.
    r = CliRunner().invoke(ac.capture, ["--from-file", str(f), "--session-id", "s", "--namespace", "private", "--remote"])
    assert r.exit_code == 0 and "already captured" in r.output and len(sent) == 1
    # Bytes held only on this machine: nothing is uploaded, and the command says so and fails.
    g = tmp_path / "t.jsonl"
    g.write_bytes(_base() + _part(7))
    args = ["--from-file", str(g), "--session-id", "t", "--namespace", "private"]
    assert CliRunner().invoke(ac.capture, args).exit_code == 0
    r = CliRunner().invoke(ac.capture, [*args, "--remote"])
    assert r.exit_code == 1 and "NOT uploaded" in r.output and len(sent) == 1
    store = Store(tmp_path / "brain.db", embedding_dim=cfg.embedding_dim)
    rows = am.ArchiveStore(store.db, cfg.embedding_dim).session_records("s", "private") if hasattr(am, "ArchiveStore") else None
    if rows is None:
        from lbrain.archive.storage import ArchiveStore
        rows = ArchiveStore(store.db, cfg.embedding_dim).session_records("s", "private")
    assert [r["kind"] for r in rows] == ["anchor", "delta", "full"] and rows[-1]["n_bytes"] == len(f.read_bytes())
    store.close()


def test_a_broken_chain_names_the_link_that_is_missing(tmp_path, monkeypatch):
    from test_archive import PASS
    from test_archive_chain import TITLE, _arc, _grow
    arc, store = _arc(tmp_path, monkeypatch); _grow(arc, 40)
    rows = arc.astore.session_records(TITLE, "private")
    (arc.transport.archive_dir / f"{rows[1]['txid']}.bin").unlink()
    assert arc.retrieve_chain(rows[-1]["txid"], PASS)[1]["stopped_at"] == rows[1]["txid"]
    store.close()


def test_the_upgrade_of_an_epoch_home_keeps_serving_its_whole_capture_over_a_late_one(tmp_path, monkeypatch):
    home, srcs = _home(tmp_path, monkeypatch); shim = _shim(tmp_path)
    old = tmp_path / "older-engine"
    old.write_text(shim.read_text().replace("from lbrain.cli import main;",
                   "import lbrain.archive.archiver as a; A=a.Archiver; "
                   "A.archive_capture=lambda self, p, **k: A.archive(self, p, skip_if_exists=True, **k); "
                   "from lbrain.cli import main;"))
    old.chmod(0o755)
    whole = _base() + _part(1)
    _stage(home, whole); _build(home, srcs, old)
    _stage(home, _base()); rep = _build(home, srcs, shim)
    assert [r["kind"] for r in _rows(home, rep["epoch_id"])] == ["full", "full"]
    assert _served(home, rep["epoch_id"]) == [len(whole)] and _payloads(home) == []
