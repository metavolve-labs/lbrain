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
