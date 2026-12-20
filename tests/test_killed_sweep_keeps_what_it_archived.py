"""A killed sweep keeps what it archived (2026-12-20, K-0725; the fault K-0720 showed).

On one home six hourly builds in a row were killed inside the capture sweep, and each next build archived every staged
capture again from nothing: what a sweep archives lived only in the build's candidate. These tests pin the repair:

  K1  a build killed inside its third capture has kept the first two (carry, ciphertext, key on the home; no receipt);
      the next sweep archives only the third, its candidate holds all three records with the kept vectors and chunks,
      and after publish every entry is receipted, every carry is gone and every payload is reclaimed by a real decrypt
  K2  the sweep takes the smallest payload first
  K3  a carry that fails a check is dropped, its key leaves the home, and the capture is archived again
      (another payload's carry; damaged ciphertext; another embedding model; a key the passphrase does not open)
  K4  a kill between publish and the receipt: the record is in the index already, nothing is archived again, the key
      stays, the carry goes with the receipt
  K5  a carry never brings back a shredded record
  K6  a builder that lost its lock stops the sweep (it was counted as one entry's failure before)
  K7  a carry with no staged entry is removed, and its key with it unless the candidate or the published index names it
  K11 a dropped carry never takes a key the published index names, even when the candidate does not hold that row
  K8  a capture the candidate holds no files for is swept as before, only not kept
  K10 a carry that cannot be judged (its check raises) costs the entry nothing: it is archived as before
  K9  the key is the last write: a kill before it leaves a carry and no key, and the next build drops that carry and
      archives again; a kill inside a copy leaves no part of a file

The capture command is replaced by a small real one: it encrypts with the archive's own crypto, stores through the
local transport and the keystore, and writes the row, the whole vector and two chunk vectors through ArchiveStore.
"""
import hashlib
import json
import struct
from pathlib import Path

import pytest

from lbrain import epoch_build as eb
from lbrain.spool import (CARRY_SUFFIX, META_SUFFIX, PAYLOAD_SUFFIX, carry_files, carry_path, staged_count,
                          staging_dir, sweep_receipt_path, swept_items)

pytest.importorskip("cryptography")
pytest.importorskip("sqlite_vec")

from lbrain.archive import crypto                                # noqa: E402
from lbrain.archive.archiver import LocalTransport              # noqa: E402
from lbrain.archive.storage import ArchiveStore                 # noqa: E402

DIM = 4
IDENT = "local:test-model:4"


class Killed(BaseException):
    """Stands for the kill: not an Exception, so nothing in the sweep can count it and go on."""


def _vec(x: float) -> bytes:
    return struct.pack("4f", x, 0.0, 0.0, 1.0)


def _stage(home: Path, payloads: list[bytes]) -> list[Path]:
    d = staging_dir(home); d.mkdir(parents=True, exist_ok=True)
    metas = []
    for i, data in enumerate(payloads):
        digest = hashlib.sha256(data).hexdigest(); stem = digest[:32]
        (d / f"{stem}{PAYLOAD_SUFFIX}").write_bytes(data)
        p = d / f"{stem}{META_SUFFIX}"
        p.write_text(json.dumps({"schema": 1, "sha256": digest, "size": len(data), "session_id": f"sid-{i}",
                                 "title": f"t{i}", "namespace": None, "captured_at": "2026-12-20T04:00:00Z"}))
        metas.append(p)
    return metas


def _candidate(tmp_path: Path, name: str) -> Path:
    s = tmp_path / name; s.mkdir()
    eb._connect_vec(s / "brain.db").close()
    return s


def _capture(staging: Path, args: list[str]) -> str:
    """What `lbrain capture --from-file` does in a candidate, in small: skip a payload already archived, else encrypt,
    store, write the key, the row, the whole vector and two chunks. Prints the machine line the sweep reads."""
    path = Path(args[args.index("--from-file") + 1]); title = args[args.index("--title") + 1]
    data = path.read_bytes(); src = hashlib.sha256(data).hexdigest()
    con = eb._connect_vec(staging / "brain.db")
    try:
        st = ArchiveStore(con, DIM)
        have = st.get_archive_by_source(src)
        if have is not None:
            return f"· already captured: {title} ({have['txid'][:16]}…)\nLBRAIN-TXID {have['txid']}\n"
        payload_env, key_env = crypto.encrypt(data, "pw")
        txid = LocalTransport(staging / "archive").put(payload_env, {"LBrain-Title": title})
        crypto.Keystore(staging / "keys").put(txid, key_env)
        with st.batch():
            st.insert_archive(txid=txid, namespace="private", title=title, snapshot=f"snapshot of {title}",
                              tags={"LBrain-Title": title}, n_bytes=len(data), created=1766200000.0,
                              transport="local", source_hash=src)
            st.write_archive_embedding(txid, _vec(1.0))
            st.write_archive_chunks(txid, [f"{title} chunk 0", f"{title} chunk 1"], [_vec(2.0), _vec(3.0)])
        return f"✓ Captured '{title}' → local\nLBRAIN-TXID {txid}\n"
    finally:
        con.close()


def _runner(calls: list, kill_at: int | None = None):
    def run(args, staging_home, lbrain_bin, lock=None, **kw):
        calls.append(Path(args[args.index("--from-file") + 1]).name)
        if kill_at is not None and len(calls) == kill_at:
            raise Killed()
        return _capture(staging_home, args)
    return run


def _rows(staging: Path) -> dict:
    con = eb._connect_vec(staging / "brain.db")
    try:
        out = {}
        for r in con.execute("SELECT * FROM archives WHERE shredded = 0").fetchall():
            whole = con.execute("SELECT embedding FROM vec_archives WHERE rowid = ?", (r["archive_id"],)).fetchone()
            chunks = [(c["text"], bytes(con.execute("SELECT embedding FROM vec_archive_chunks WHERE rowid = ?",
                                                    (c["chunk_id"],)).fetchone()[0]))
                      for c in con.execute("SELECT chunk_id, text FROM archive_chunks WHERE archive_id = ? ORDER BY ord",
                                           (r["archive_id"],)).fetchall()]
            out[r["source_hash"]] = {"txid": r["txid"], "title": r["title"], "snapshot": r["snapshot"],
                                     "embedded": r["embedded"], "whole": bytes(whole[0]) if whole else None,
                                     "chunks": chunks}
        return out
    finally:
        con.close()


@pytest.fixture
def pw(monkeypatch):
    import lbrain.archive.cli as acli
    monkeypatch.setattr(acli, "archive_passphrase", lambda: "pw")
    return acli


def _sweep(home, staging, monkeypatch, calls, kill_at=None, ident=IDENT):
    monkeypatch.setattr(eb, "_run_cli", _runner(calls, kill_at))
    report: dict = {}
    plan = eb._sweep_spool(home, staging, "lbrain", None, report, dim=DIM, embed_ident=ident)
    return plan, report["sweep"]


def test_k1_a_killed_sweep_keeps_what_it_finished_and_the_next_build_archives_only_the_rest(tmp_path, monkeypatch, pw):
    home = tmp_path / "home"
    metas = _stage(home, [b"a" * 10, b"b" * 20, b"c" * 30])
    a = _candidate(tmp_path, "building-a")
    calls: list = []
    monkeypatch.setattr(eb, "_run_cli", _runner(calls, kill_at=3))
    with pytest.raises(Killed):
        eb._sweep_spool(home, a, "lbrain", None, {}, dim=DIM, embed_ident=IDENT)
    assert len(calls) == 3
    kept = _rows(a)                                             # what the killed candidate held: two records
    assert len(kept) == 2
    assert [c.name for c in carry_files(home)] == sorted(carry_path(m).name for m in metas[:2])
    for m in metas[:2]:
        c = json.loads(carry_path(m).read_text()); txid = c["txid"]
        assert c["sha256"] == json.loads(m.read_text())["sha256"]
        assert (home / "archive" / f"{txid}.bin").read_bytes() == (a / "archive" / f"{txid}.bin").read_bytes()
        assert (home / "keys" / f"{txid}.key").read_bytes() == (a / "keys" / f"{txid}.key").read_bytes()
    assert staged_count(home) == 3 and swept_items(home) == []   # kept is not receipted: all three are still staged

    b = _candidate(tmp_path, "building-b")                      # the next build: a new candidate, the old one is gone
    calls2: list = []
    plan, sw = _sweep(home, b, monkeypatch, calls2)
    assert calls2 == [metas[2].name[: -len(META_SUFFIX)] + PAYLOAD_SUFFIX]   # only the capture the kill interrupted
    assert (sw["staged"], sw["swept"], sw["already"], sw["failed"], sw["carried"], sw["kept"]) == (3, 3, 0, 0, 2, 1)
    assert [e["carried"] for e in plan] == [True, True, False]
    now = _rows(b)
    assert len(now) == 3
    for src, rec in kept.items():                               # the kept records, as the killed build wrote them
        assert now[src] == rec and rec["embedded"] == 1 and len(rec["chunks"]) == 2

    report = {"sweep": sw}
    eb._finish_sweep(home, b, "E2", plan, report)
    assert sw["receipts"] == 3 and sw["carries_removed"] == 3 and carry_files(home) == []
    assert staged_count(home) == 0 and len(swept_items(home)) == 3
    assert sw["reclaimed"] == 3 and "reclaim_mismatch" not in sw and "reclaim_errors" not in sw   # each decrypts to its payload
    for m in metas:
        assert json.loads(sweep_receipt_path(m).read_text())["already_archived"] is False


def test_k2_smallest_payload_first(tmp_path, monkeypatch, pw):
    home = tmp_path / "home"
    metas = _stage(home, [b"x" * 300, b"y" * 5, b"z" * 40])
    by_size = [m.name[: -len(META_SUFFIX)] + PAYLOAD_SUFFIX for m in (metas[1], metas[2], metas[0])]
    calls: list = []
    _sweep(home, _candidate(tmp_path, "s"), monkeypatch, calls)
    assert calls == by_size


def _one_kept(tmp_path, monkeypatch):
    home = tmp_path / "home"
    metas = _stage(home, [b"only one capture"])
    a = _candidate(tmp_path, "building-a")
    plan, sw = _sweep(home, a, monkeypatch, [])
    assert sw["kept"] == 1 and carry_path(metas[0]).is_file()
    return home, metas[0], a, plan[0]["txid"]


@pytest.mark.parametrize("damage, words", [
    ("other_payload", "not of this entry's payload"),
    ("ciphertext", "ciphertext on the home"),
    ("embedding", "another embedding model"),
    ("passphrase", "does not open with this passphrase"),
])
def test_k3_a_carry_that_fails_a_check_is_dropped_with_its_key_and_the_capture_is_archived_again(
        tmp_path, monkeypatch, pw, damage, words):
    home, meta, _, old = _one_kept(tmp_path, monkeypatch)
    ident = IDENT
    if damage == "other_payload":
        c = json.loads(carry_path(meta).read_text()); c["sha256"] = "0" * 64
        carry_path(meta).write_text(json.dumps(c))
    elif damage == "ciphertext":
        (home / "archive" / f"{old}.bin").write_bytes(b"not the bytes the id names")
    elif damage == "embedding":
        ident = "local:another-model:4"
    b = _candidate(tmp_path, "building-b")
    calls: list = []
    monkeypatch.setattr(eb, "_run_cli", _runner(calls))
    if damage == "passphrase":
        # the sweep is given another passphrase than the one the kept key was wrapped with
        monkeypatch.setattr(pw, "archive_passphrase", lambda: "another passphrase")
    report: dict = {}
    plan = eb._sweep_spool(home, b, "lbrain", None, report, dim=DIM, embed_ident=ident)
    sw = report["sweep"]
    assert len(calls) == 1 and sw["carried"] == 0 and sw["swept"] == 1            # archived again, as before the repair
    assert words in sw["carries_not_used"][0] and sw["carries_not_used"][0].startswith(meta.name)
    new = plan[0]["txid"]
    assert new != old and not (home / "keys" / f"{old}.key").exists()            # the old key left the home
    assert json.loads(carry_path(meta).read_text())["txid"] == new               # and the new capture is kept in its place
    assert (home / "keys" / f"{new}.key").is_file() and (home / "archive" / f"{new}.bin").is_file()
    assert [k.name for k in (home / "keys").iterdir()] == [f"{new}.key"]


def test_k4_a_kill_between_publish_and_the_receipt_archives_nothing_again(tmp_path, monkeypatch, pw):
    import shutil
    home, meta, a, txid = _one_kept(tmp_path, monkeypatch)
    b = tmp_path / "building-b"; b.mkdir()
    shutil.copy2(a / "brain.db", b / "brain.db")                # the published index already holds the record
    calls: list = []
    plan, sw = _sweep(home, b, monkeypatch, calls)
    assert calls == [] and plan[0]["txid"] == txid and plan[0]["already"] is True and plan[0]["carried"] is True
    assert (sw["swept"], sw["already"], sw["carried"]) == (0, 1, 0)
    assert (home / "keys" / f"{txid}.key").is_file() and carry_path(meta).is_file()
    report = {"sweep": sw}
    eb._finish_sweep(home, b, "E3", plan, report)
    assert not carry_path(meta).exists() and json.loads(sweep_receipt_path(meta).read_text())["already_archived"] is True
    assert sw["reclaimed"] == 1


def test_k5_a_carry_never_brings_back_a_shredded_record(tmp_path, monkeypatch, pw):
    import shutil
    home, meta, a, txid = _one_kept(tmp_path, monkeypatch)
    b = tmp_path / "building-b"; b.mkdir()
    shutil.copy2(a / "brain.db", b / "brain.db")
    con = eb._connect_vec(b / "brain.db")
    ArchiveStore(con, DIM).mark_archive_shredded(txid, purge_snapshot=True); con.commit(); con.close()
    calls: list = []
    plan, sw = _sweep(home, b, monkeypatch, calls)
    assert "shredded" in sw["carries_not_used"][0] and sw["carried"] == 0
    con = eb._connect_vec(b / "brain.db")
    row = con.execute("SELECT shredded, snapshot FROM archives WHERE txid = ?", (txid,)).fetchone(); con.close()
    assert row["shredded"] == 1 and row["snapshot"] != f"snapshot of t0"         # the shredded row is as the shred left it
    assert (home / "keys" / f"{txid}.key").is_file()   # a key an index row names is not the carry's to remove
    assert len(calls) == 1 and plan[0]["txid"] != txid                           # the staged payload is archived as before


def test_k6_a_builder_that_lost_its_lock_stops_the_sweep(tmp_path, monkeypatch, pw):
    home = tmp_path / "home"; _stage(home, [b"one", b"two two"])
    def lost(*a, **k):
        raise eb.LockLost("the lock was seized")
    monkeypatch.setattr(eb, "_run_cli", lost)
    with pytest.raises(eb.LockLost):
        eb._sweep_spool(home, _candidate(tmp_path, "s"), "lbrain", None, {}, dim=DIM, embed_ident=IDENT)


def _publish(home: Path, db: Path, eid: str = "E1") -> None:
    import shutil
    d = home / "epochs" / eid; d.mkdir(parents=True)
    shutil.copy2(db, d / "brain.db"); (home / "epochs" / "CURRENT").write_text(eid)


def test_k7_a_carry_with_no_staged_entry_is_removed_and_its_key_with_it_unless_an_index_names_it(tmp_path, monkeypatch, pw):
    """CSO 2026-12-20: a stray carry's key would be a record no listing shows and no shred reaches."""
    home, meta, a, txid = _one_kept(tmp_path, monkeypatch)
    payload = meta.with_name(meta.name[: -len(META_SUFFIX)] + PAYLOAD_SUFFIX)
    payload.unlink(); meta.unlink()                              # the entry is withdrawn; its carry and key are left
    _stage(home, [b"another staged capture"])
    plan, sw = _sweep(home, _candidate(tmp_path, "building-b"), monkeypatch, [])
    assert sw["stray_carries_removed"] == [carry_path(meta).name + " (its key removed)"] and len(plan) == 1
    assert not carry_path(meta).exists() and not (home / "keys" / f"{txid}.key").exists()

    # the same, but the PUBLISHED index names that id: the carry goes, the key is that record's and stays
    home2 = tmp_path / "second"; (tmp_path / "x").mkdir()
    monkeypatch.chdir(tmp_path)
    metas = _stage(home2, [b"a capture that was published"])
    a2 = _candidate(tmp_path / "x", "building-a")
    plan2, _ = _sweep(home2, a2, monkeypatch, [])
    _publish(home2, a2 / "brain.db")
    metas[0].with_name(metas[0].name[: -len(META_SUFFIX)] + PAYLOAD_SUFFIX).unlink(); metas[0].unlink()
    _, sw2 = _sweep(home2, _candidate(tmp_path / "x", "building-b"), monkeypatch, [])   # an EMPTY candidate
    assert sw2["stray_carries_removed"] == [carry_path(metas[0]).name]
    assert (home2 / "keys" / f"{plan2[0]['txid']}.key").is_file() and not carry_path(metas[0]).exists()


def test_k11_a_dropped_carry_keeps_a_key_the_published_index_names_even_when_the_candidate_does_not(tmp_path, monkeypatch, pw):
    """CSO 2026-12-20: a kill after publish, then the embedding model changed. The record is live and published; the
    candidate here does not hold it. Its key must stay."""
    home, meta, a, txid = _one_kept(tmp_path, monkeypatch)
    _publish(home, a / "brain.db")                               # published, killed before the receipt
    calls: list = []
    plan, sw = _sweep(home, _candidate(tmp_path, "building-b"), monkeypatch, calls, ident="local:another-model:4")
    assert "another embedding model" in sw["carries_not_used"][0]
    assert (home / "keys" / f"{txid}.key").is_file()             # the published record can still be read
    assert crypto.decrypt((home / "archive" / f"{txid}.bin").read_bytes(), (home / "keys" / f"{txid}.key").read_bytes(), "pw") \
        == b"only one capture"


def test_k8_a_capture_the_candidate_holds_no_files_for_is_swept_but_not_kept(tmp_path, monkeypatch, pw):
    home = tmp_path / "home"; metas = _stage(home, [b"a capture"])
    monkeypatch.setattr(eb, "_run_cli", lambda *a, **k: f"✓ Captured 't0' → local\nLBRAIN-TXID {'N' * 43}\n")
    report: dict = {}
    plan = eb._sweep_spool(home, _candidate(tmp_path, "s"), "lbrain", None, report, dim=DIM, embed_ident=IDENT)
    sw = report["sweep"]
    assert plan[0]["txid"] == "N" * 43 and (sw["swept"], sw["kept"]) == (1, 0)
    assert sw["not_kept"][0].startswith(metas[0].name) and carry_files(home) == []
    assert not (home / "keys").exists() and not (home / "archive").exists()


def test_k9_the_key_is_the_last_write_and_a_kill_before_it_leaves_no_key_and_no_part_file(tmp_path, monkeypatch, pw):
    home = tmp_path / "home"; metas = _stage(home, [b"killed while it was being kept"])
    real = eb._copy_whole
    def copy(src, dst, lock=None):
        if Path(dst).parent.name == "keys":
            raise Killed()
        return real(src, dst, lock)
    monkeypatch.setattr(eb, "_copy_whole", copy)
    monkeypatch.setattr(eb, "_run_cli", _runner([]))
    with pytest.raises(Killed):
        eb._sweep_spool(home, _candidate(tmp_path, "building-a"), "lbrain", None, {}, dim=DIM, embed_ident=IDENT)
    old = json.loads(carry_path(metas[0]).read_text())["txid"]           # the carry was written first
    assert (home / "archive" / f"{old}.bin").is_file() and list((home / "keys").iterdir()) == []
    monkeypatch.setattr(eb, "_copy_whole", real)
    calls: list = []
    plan, sw = _sweep(home, _candidate(tmp_path, "building-b"), monkeypatch, calls)
    assert len(calls) == 1 and "its key is not on the home" in sw["carries_not_used"][0] and sw["kept"] == 1
    assert [k.name for k in (home / "keys").iterdir()] == [f"{plan[0]['txid']}.key"]

    # a kill inside a copy: the part file is removed, nothing stands under the final name
    src = tmp_path / "src.bin"; src.write_bytes(b"x" * (3 << 20)); dst = tmp_path / "out" / "dst.bin"; dst.parent.mkdir()
    class Lock:
        def heartbeat(self):
            raise Killed()
    monkeypatch.setattr(eb.time, "monotonic", iter(range(0, 10_000, 100)).__next__)   # every block is "10 s later"
    with pytest.raises(Killed):
        eb._copy_whole(src, dst, Lock())
    assert list(dst.parent.iterdir()) == []


def test_k10_a_carry_that_cannot_be_judged_never_costs_the_entry_its_sweep(tmp_path, monkeypatch, pw):
    home, meta, _, old = _one_kept(tmp_path, monkeypatch)
    def broken(*a, **k):
        raise OSError("the candidate could not be opened")
    monkeypatch.setattr(eb, "_use_carry", broken)
    calls: list = []
    plan, sw = _sweep(home, _candidate(tmp_path, "building-b"), monkeypatch, calls)
    assert len(calls) == 1 and (sw["swept"], sw["failed"], sw["carried"]) == (1, 0, 0)
    assert "left in place: OSError" in sw["carries_not_used"][0]
    assert not (home / "keys" / f"{old}.key").exists()      # the new capture replaced the old carry, and its key went first
    assert json.loads(carry_path(meta).read_text())["txid"] == plan[0]["txid"] != old
