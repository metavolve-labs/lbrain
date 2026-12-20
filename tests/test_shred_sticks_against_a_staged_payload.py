"""A shred sticks against a staged payload (2026-12-20, K-0914; CSO ruling 05:08Z, Option A).

The row a shred leaves and the row the keyless-receipt heal makes are the same row, so the engine reads the owner's
intent from the tombstone `lbrain shred` writes (<captures root>/.shredded/<txid>) and from nothing else.

  T1  `shred_twin` writes the tombstone ALWAYS: the captures root and its .shredded folder are created 0700 when they
      do not exist, the file holds the txid and a time only, and a home the write gates refuse gets nothing
  T2  the four-step case (a build publishes, a kill comes before the receipt, the owner shreds, the next build runs),
      with the key left on the home and with the key removed by hand: no live row, no key, no carry, a receipt marked
      shredded, no payload, nothing archived; the receipt is never re-staged by the heal at the build after
  T3  the heal path with a tombstone: a receipted record whose key was shredded by hand and whose payload is still
      staged is NOT re-captured under a new key (before K-0914 it was: the shred did not stick)
  T4  no tombstone for that record: the keyless heal re-captures exactly as before (S7), even with other tombstones
      in the folder
  T5  a tombstone for a txid that matches no row changes nothing
  T6  a payload also held by a live record that is not tombstoned keeps its normal sweep; the tombstoned row is marked
  T7  a shred that fails is named, and the entry is left staged and NOT archived (fail closed)
  T8  with no archive passphrase the shred still sticks (it needs no decrypt); the rest stays staged
  T9  end to end through `build()` and the real `lbrain shred` CLI on an epoch home; the root a shred creates does not
      turn the captured-documents feature on and the build reports nothing about it
  T10 a shred refused by a write gate says nothing was removed and names the gate (W1, W2), and removes nothing
  T11 shred names another live, untombstoned record of the same bytes (epoch home through the CLI; legacy and epoch
      home through the function), and a failed lookup never fails the shred
  T12 a row whose txid is not a transaction id ("../x") is skipped by the sweep's shred: no tombstone or key path read
  T13 shred and the build name the same captures root for the same config (default, custom absolute, "~", relative),
      and a shred sticks on a home with a custom root
  T14 (K-0916) a relative root: a shred run from one folder and a build run from another leave ONE tombstone, under
      the home, and the build reads it; the build names the existing folder the old reading gave
  T15 (K-0916) one reading for shred, build and Config from any folder; the moved line fires only when the old
      reading is an existing, other folder, and the shred command prints it
  T16 (K-0916, CSO 06:32Z) shred and the build each NAME the absolute root they used: with a "~" root under two HOMEs
      the two names differ and each is printed (shred in its lines, the build in its report and its command output)
"""
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from lbrain import epoch_build as eb
from lbrain.spool import (META_SUFFIX, PAYLOAD_SUFFIX, carry_files, carry_path, keyless_receipts, staged_count,
                          staging_dir, sweep_receipt_path, swept_items, write_sweep_receipt)

pytest.importorskip("cryptography")
pytest.importorskip("sqlite_vec")

from lbrain.archive import crypto                                # noqa: E402
from lbrain.archive.archiver import LocalTransport              # noqa: E402
from lbrain.archive.captured import TOMBSTONE_DIR, shred_twin   # noqa: E402
from lbrain.archive.storage import ArchiveStore                 # noqa: E402

DIM = 4
IDENT = "local:test-model:4"
REPO = Path(__file__).resolve().parents[1]


class Killed(BaseException):
    """Stands for the kill: not an Exception, so nothing in the build can count it and go on."""


def _vec(x: float) -> bytes:
    import struct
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


def _payload(meta: Path) -> Path:
    return meta.with_name(meta.name[: -len(META_SUFFIX)] + PAYLOAD_SUFFIX)


def _candidate(tmp_path: Path, name: str, copy_of: Path | None = None) -> Path:
    s = tmp_path / name; s.mkdir()
    if copy_of is not None:
        shutil.copy2(copy_of, s / "brain.db")       # a delta build: the candidate starts as the published index
    else:
        eb._connect_vec(s / "brain.db").close()
    return s


def _capture(staging: Path, args: list[str]) -> str:
    """`lbrain capture --from-file` in small, as in test_killed_sweep_keeps_what_it_archived: skip a payload already
    archived (live row), else encrypt, store, write the key, the row and its vectors."""
    path = Path(args[args.index("--from-file") + 1]); title = args[args.index("--title") + 1]
    data = path.read_bytes(); src = hashlib.sha256(data).hexdigest()
    con = eb._connect_vec(staging / "brain.db")
    try:
        st = ArchiveStore(con, DIM)
        have = st.get_archive_by_source(src)
        if have is not None:
            return f"· already captured: {title}\nLBRAIN-TXID {have['txid']}\n"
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


@pytest.fixture
def pw(monkeypatch):
    import lbrain.archive.cli as acli
    monkeypatch.setattr(acli, "archive_passphrase", lambda: "pw")
    monkeypatch.delenv("LBRAIN_SEAT", raising=False)
    return acli


def _sweep(home, staging, monkeypatch, calls, captures_root=None):
    def run(args, staging_home, lbrain_bin, lock=None, **kw):
        calls.append(Path(args[args.index("--from-file") + 1]).name)
        return _capture(staging_home, args)
    monkeypatch.setattr(eb, "_run_cli", run)
    report: dict = {}
    plan = eb._sweep_spool(home, staging, "lbrain", None, report, dim=DIM, embed_ident=IDENT,
                           captures_root=captures_root if captures_root is not None else home / "captures")
    return plan, report


def _cfg(home: Path):
    return SimpleNamespace(captured_snapshots_root="", db_path=home / "brain.db")


def _publish(home: Path, db: Path, eid: str) -> None:
    d = home / "epochs" / eid; d.mkdir(parents=True)
    shutil.copy2(db, d / "brain.db"); (home / "epochs" / "CURRENT").write_text(eid)


def _row(db: Path, txid: str):
    con = eb._connect_vec(db)
    try:
        return con.execute("SELECT shredded, snapshot FROM archives WHERE txid = ?", (txid,)).fetchone()
    finally:
        con.close()


def _live(db: Path) -> list[str]:
    con = eb._connect_vec(db)
    try:
        return [r[0] for r in con.execute("SELECT txid FROM archives WHERE shredded = 0")]
    finally:
        con.close()


def _files(d: Path) -> list[str]:
    return sorted(p.name for p in d.iterdir()) if d.is_dir() else []


# ------------------------------------------------------------------------------------------------------------- T1

def test_t1_shred_twin_writes_the_tombstone_always_and_never_past_a_refusing_gate(tmp_path, monkeypatch):
    monkeypatch.delenv("LBRAIN_SEAT", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))          # a refusal is logged to ~/.lbrain-refusals.log: keep it here
    home = tmp_path / "home"; home.mkdir()
    txid = "T" * 43
    assert not (home / "captures").exists()
    assert shred_twin(home, _cfg(home), txid) == []
    root = home / "captures"; t = root / TOMBSTONE_DIR / txid
    assert t.is_file()
    assert stat.S_IMODE(root.stat().st_mode) == 0o700 and stat.S_IMODE(t.parent.stat().st_mode) == 0o700
    body = json.loads(t.read_text())
    assert set(body) == {"txid", "shredded_at"} and body["txid"] == txid      # the id and a time, nothing else
    first = t.read_bytes()
    shred_twin(home, _cfg(home), txid)
    assert t.read_bytes() == first                                            # a second shred leaves it as it was

    # W1 refuses (the config names another home's database): no folder, no tombstone
    other = tmp_path / "other"; other.mkdir()
    from lbrain.write_gates import WriteGateError
    with pytest.raises(WriteGateError):
        shred_twin(other, SimpleNamespace(captured_snapshots_root="", db_path=home / "brain.db"), txid)
    assert list(other.iterdir()) == []
    with pytest.raises(ValueError):
        shred_twin(home, _cfg(home), "../escape")


# ------------------------------------------------------------------------------------------------------------- T2

def _published_and_killed_before_the_receipt(tmp_path, monkeypatch, data=b"the session the owner shreds"):
    """Step 1 of the four: a build sweeps one capture (kept: carry, ciphertext, key on the home) and publishes; the
    kill comes before _finish_sweep, so there is no receipt."""
    home = tmp_path / "home"; home.mkdir()
    (meta,) = _stage(home, [data])
    a = _candidate(tmp_path, "building-a")
    plan, _ = _sweep(home, a, monkeypatch, [])
    txid = plan[0]["txid"]
    _publish(home, a / "brain.db", "E1")
    assert carry_path(meta).is_file() and (home / "keys" / f"{txid}.key").is_file() and swept_items(home) == []
    return home, meta, txid


@pytest.mark.parametrize("key_by_hand", [False, True], ids=["key-left", "key-removed-by-hand"])
def test_t2_the_four_step_case_ends_with_no_live_row_no_key_a_shredded_receipt_and_no_payload(
        tmp_path, monkeypatch, pw, key_by_hand):
    home, meta, txid = _published_and_killed_before_the_receipt(tmp_path, monkeypatch)
    archive_before = _files(home / "archive")
    # step 3: the owner shreds. On an epoch home the key shred is refused; the tombstone is written.
    shred_twin(home, _cfg(home), txid)
    if key_by_hand:
        (home / "keys" / f"{txid}.key").unlink()
    # step 4: the next build
    b = _candidate(tmp_path, "building-b", copy_of=home / "epochs" / "E1" / "brain.db")
    calls: list = []
    plan, report = _sweep(home, b, monkeypatch, calls)
    sw = report["sweep"]
    assert calls == []                                                        # nothing archived
    assert [(e["txid"], e["shredded"]) for e in plan] == [(txid, True)]
    assert sw["shredded"] == 1 and sw["shredded_entries"][0].startswith(meta.name)
    assert ("key removed for" in sw["shredded_entries"][0]) is (not key_by_hand)
    assert sw["swept"] == 0 and sw["already"] == 0 and sw.get("carries_not_used") is None
    row = _row(b / "brain.db", txid)
    assert row["shredded"] == 1 and row["snapshot"] != "snapshot of t0" and _live(b / "brain.db") == []
    assert not (home / "keys" / f"{txid}.key").exists() and carry_files(home) == []
    assert _payload(meta).is_file() and not sweep_receipt_path(meta).exists()   # nothing leaves the spool before publish

    _publish(home, b / "brain.db", "E2")
    eb._finish_sweep(home, b, "E2", plan, report)
    r = json.loads(sweep_receipt_path(meta).read_text())
    assert r["shredded"] is True and r["txid"] == txid and r["epoch_id"] == "E2" and "title" not in r
    assert not _payload(meta).exists() and staged_count(home) == 0
    assert sw["shredded_receipts"] == [meta.name] and sw["receipts"] == 0 and sw["reclaimed"] == 0
    assert _files(home / "archive") == archive_before and _files(home / "keys") == []   # nothing new on the home
    assert keyless_receipts(home) == []                                       # point 3: never re-staged

    # and the build after: no heal, nothing archived, the row stays shredded
    c = _candidate(tmp_path, "building-c", copy_of=home / "epochs" / "E2" / "brain.db")
    calls2: list = []
    plan2, report2 = _sweep(home, c, monkeypatch, calls2)
    assert calls2 == [] and plan2 == [] and report2["sweep"]["healed_keyless"] == 0
    assert json.loads(sweep_receipt_path(meta).read_text())["shredded"] is True and _live(c / "brain.db") == []


# ------------------------------------------------------------------------------------------------------------- T3

def test_t3_a_keyless_receipt_with_a_tombstone_is_not_recaptured_under_a_new_key(tmp_path, monkeypatch, pw):
    """The owner followed the old route (`shred -u` the key, then build) but left the payload staged. Before K-0914 the
    heal marked the row shredded and the payload was archived again under a new key."""
    home, meta, txid = _published_and_killed_before_the_receipt(tmp_path, monkeypatch)
    carry_path(meta).unlink()
    write_sweep_receipt(meta, {"schema": 1, "epoch_id": "E1", "txid": txid, "already_archived": False,
                               "bytes": 1, "sha256": json.loads(meta.read_text())["sha256"], "swept_at": "x"})
    shred_twin(home, _cfg(home), txid)
    (home / "keys" / f"{txid}.key").unlink()
    assert keyless_receipts(home) == [(meta, txid)]
    b = _candidate(tmp_path, "building-b", copy_of=home / "epochs" / "E1" / "brain.db")
    calls: list = []
    plan, report = _sweep(home, b, monkeypatch, calls)
    assert report["sweep"]["healed_keyless"] == 1                           # the heal ran as before ...
    assert calls == [] and [e["shredded"] for e in plan] == [True]           # ... and the payload was NOT re-captured
    eb._finish_sweep(home, b, "E2", plan, report)
    assert json.loads(sweep_receipt_path(meta).read_text())["shredded"] is True and not _payload(meta).exists()
    assert _files(home / "keys") == [] and keyless_receipts(home) == []


# ------------------------------------------------------------------------------------------------------------- T4

def test_t4_no_tombstone_for_the_record_the_keyless_heal_recaptures_as_before(tmp_path, monkeypatch, pw):
    home, meta, txid = _published_and_killed_before_the_receipt(tmp_path, monkeypatch)
    carry_path(meta).unlink()
    write_sweep_receipt(meta, {"schema": 1, "epoch_id": "E1", "txid": txid, "already_archived": False,
                               "bytes": 1, "sha256": json.loads(meta.read_text())["sha256"], "swept_at": "x"})
    (home / "keys" / f"{txid}.key").unlink()                                 # the key lost by accident
    shred_twin(home, _cfg(home), "Z" * 43)                                   # someone else's tombstone is there
    b = _candidate(tmp_path, "building-b", copy_of=home / "epochs" / "E1" / "brain.db")
    calls: list = []
    plan, report = _sweep(home, b, monkeypatch, calls)
    sw = report["sweep"]
    assert sw["healed_keyless"] == 1 and len(calls) == 1 and sw["swept"] == 1 and "shredded" not in sw
    assert plan[0]["txid"] != txid and not plan[0].get("shredded")
    eb._finish_sweep(home, b, "E2", plan, report)
    r = json.loads(sweep_receipt_path(meta).read_text())
    assert r["txid"] == plan[0]["txid"] and "shredded" not in r and sw["reclaimed"] == 1


# ------------------------------------------------------------------------------------------------------------- T5

def test_t5_a_tombstone_that_matches_no_row_changes_nothing(tmp_path, monkeypatch, pw):
    home, meta, txid = _published_and_killed_before_the_receipt(tmp_path, monkeypatch)
    shred_twin(home, _cfg(home), "N" * 43)                                   # no row carries this id
    b = _candidate(tmp_path, "building-b", copy_of=home / "epochs" / "E1" / "brain.db")
    calls: list = []
    plan, report = _sweep(home, b, monkeypatch, calls)
    sw = report["sweep"]
    assert "shredded" not in sw and "shred_failures" not in sw
    assert [(e["txid"], e["already"], e["carried"]) for e in plan] == [(txid, True, True)]   # as K4: already archived
    assert _live(b / "brain.db") == [txid] and (home / "keys" / f"{txid}.key").is_file()
    eb._finish_sweep(home, b, "E2", plan, report)
    assert json.loads(sweep_receipt_path(meta).read_text())["already_archived"] is True and sw["reclaimed"] == 1


# ------------------------------------------------------------------------------------------------------------- T6

def test_t6_a_payload_also_held_by_a_live_untombstoned_record_is_swept_as_usual(tmp_path, monkeypatch, pw):
    home, meta, txid = _published_and_killed_before_the_receipt(tmp_path, monkeypatch)
    b = _candidate(tmp_path, "building-b", copy_of=home / "epochs" / "E1" / "brain.db")
    # a second record of the same bytes, older and shredded by its owner (tombstoned)
    con = eb._connect_vec(b / "brain.db")
    st = ArchiveStore(con, DIM)
    old = "O" * 43
    st.insert_archive(txid=old, namespace="private", title="t0", snapshot="old", tags={}, n_bytes=1, created=1.0,
                      transport="local", source_hash=json.loads(meta.read_text())["sha256"])
    con.commit(); con.close()
    shred_twin(home, _cfg(home), old)
    calls: list = []
    plan, report = _sweep(home, b, monkeypatch, calls)
    sw = report["sweep"]
    assert _row(b / "brain.db", old)["shredded"] == 1                        # the tombstoned record is marked
    assert txid in sw["shred_tombstoned_rows_also_live_elsewhere"][0] and "shredded" not in sw
    assert [(e["txid"], e["already"]) for e in plan] == [(txid, True)] and calls == []
    assert (home / "keys" / f"{txid}.key").is_file() and _live(b / "brain.db") == [txid]


# ------------------------------------------------------------------------------------------------------------- T7

def test_t7_a_shred_that_fails_leaves_the_entry_staged_and_unarchived(tmp_path, monkeypatch, pw):
    home, meta, txid = _published_and_killed_before_the_receipt(tmp_path, monkeypatch)
    shred_twin(home, _cfg(home), txid)
    def broken(*a, **k):
        raise OSError("the candidate could not be written")
    monkeypatch.setattr(eb, "_shred_in_candidate", broken)
    b = _candidate(tmp_path, "building-b", copy_of=home / "epochs" / "E1" / "brain.db")
    calls: list = []
    plan, report = _sweep(home, b, monkeypatch, calls)
    sw = report["sweep"]
    assert plan == [] and calls == [] and sw["shred_failed"] == 1
    assert sw["shred_failures"][0].startswith(meta.name) and "not swept" in sw["shred_failures"][0]
    assert _payload(meta).is_file() and carry_path(meta).is_file() and staged_count(home) == 1


# ------------------------------------------------------------------------------------------------------------- T8

def test_t8_with_no_passphrase_the_shred_still_sticks_and_the_rest_stays_staged(tmp_path, monkeypatch, pw):
    home, meta, txid = _published_and_killed_before_the_receipt(tmp_path, monkeypatch)
    (other,) = _stage(home, [b"another capture, not shredded"])
    shred_twin(home, _cfg(home), txid)
    monkeypatch.setattr(pw, "archive_passphrase", lambda: "")
    b = _candidate(tmp_path, "building-b", copy_of=home / "epochs" / "E1" / "brain.db")
    calls: list = []
    plan, report = _sweep(home, b, monkeypatch, calls)
    assert [e["meta"] for e in plan] == [str(meta)] and calls == [] and "no archive passphrase" in report["sweep"]["skipped"]
    eb._finish_sweep(home, b, "E2", plan, report)
    assert not _payload(meta).exists() and _payload(other).is_file() and staged_count(home) == 1


# ------------------------------------------------------------------------------------------------------------- T9

def _bin(tmp_path):
    b = tmp_path / "lbrain-bin"
    b.write_text(f"#!/bin/bash\nexec env PYTHONPATH={REPO} {sys.executable} -m lbrain.cli \"$@\"\n"); b.chmod(0o755)
    return str(b)


def test_t9_end_to_end_build_kill_shred_cli_build(tmp_path, monkeypatch):
    from lbrain.config import Config
    home = tmp_path / "lbrain-home"; src = tmp_path / "src"; src.mkdir(); home.mkdir(exist_ok=True)   # conftest's home
    (src / "a.md").write_text("# doc\n\nhello shred e2e\n")
    (home / "config.toml").write_text(f'db_path = "{home}/brain.db"\nembedding_provider = "local"\nembedding_dim = 384\n'
                                      f'sources = [\n  "{src}",\n]\n')
    assert os.environ["LBRAIN_HOME"] == str(home); monkeypatch.setenv("LBRAIN_ARCHIVE_PASSPHRASE", "e2e-pass")
    monkeypatch.delenv("LBRAIN_SEAT", raising=False)
    payload = b'{"type": "user", "message": {"content": "the line the owner shreds"}}\n'
    d = staging_dir(home); d.mkdir(parents=True)
    h = hashlib.sha256(payload).hexdigest(); meta = d / f"{h[:32]}{META_SUFFIX}"
    (d / f"{h[:32]}{PAYLOAD_SUFFIX}").write_bytes(payload)
    meta.write_text(json.dumps({"schema": 1, "sha256": h, "size": len(payload), "session_id": "sess-s",
                                "title": "sess-s", "namespace": None, "captured_at": "2026-12-20T05:00:00Z"}))

    def killed(*a, **k):
        raise Killed()
    monkeypatch.setattr(eb, "_finish_sweep", killed)                        # 1-2: publish, then the kill
    with pytest.raises(Killed):
        eb.build(home, Config.load(), lbrain_bin=_bin(tmp_path), keep=5, delta=False)
    monkeypatch.setattr(eb, "_finish_sweep", _real_finish)
    e1 = (home / "epochs" / "CURRENT").read_text().strip()
    (txid,) = _live(home / "epochs" / e1 / "brain.db")
    assert not sweep_receipt_path(meta).exists() and (home / "keys" / f"{txid}.key").is_file()
    assert not (home / "captures").exists()

    # 3: the owner shreds through the real CLI; on an epoch home the key shred is refused (non-zero)
    env = {**os.environ, "LBRAIN_HOME": str(home)}
    out = subprocess.run([_bin(tmp_path), "shred", "--txid", txid, "--yes"], env=env, capture_output=True, text=True)
    text = out.stdout + out.stderr
    assert out.returncode != 0, text
    assert (home / "captures" / TOMBSTONE_DIR / txid).is_file()
    assert f"payload is still staged as {meta.name}" in text and "run: lbrain epoch build" in text, text
    assert (home / "keys" / f"{txid}.key").is_file()                        # refused: the key is still there

    # 4: the next build
    archive_before = _files(home / "archive")
    rep = eb.build(home, Config.load(), lbrain_bin=_bin(tmp_path), keep=5, delta=True)
    sw = rep["sweep"]
    assert rep["published"] and sw["shredded"] == 1 and sw["swept"] == 0 and sw["shredded_receipts"] == [meta.name], sw
    e2 = (home / "epochs" / "CURRENT").read_text().strip()
    assert e2 != e1 and _live(home / "epochs" / e2 / "brain.db") == []
    assert _row(home / "epochs" / e2 / "brain.db", txid)["shredded"] == 1
    assert _files(home / "keys") == [] and carry_files(home) == [] and staged_count(home) == 0
    assert json.loads(sweep_receipt_path(meta).read_text())["shredded"] is True and not _payload(meta).exists()
    assert _files(home / "archive") == archive_before                       # nothing new archived
    # the root the shred created is not a source and the switch-off branch reports nothing about it
    assert "captured_docs" not in rep
    assert str(home / "captures") not in [str(s) for s in Config.load().sources]
    assert _files(home / "captures") == [TOMBSTONE_DIR]


_real_finish = eb._finish_sweep


# ------------------------------------------------------------------------------------------------------------ T10

@pytest.mark.parametrize("gate", ["W1", "W2"])
def test_t10_a_gate_refused_shred_says_nothing_was_removed_and_names_the_gate(tmp_path, monkeypatch, gate):
    home = tmp_path / "lbrain-home"; home.mkdir(exist_ok=True)
    doc = home / "captures" / "captured-session-s.md"; doc.parent.mkdir()
    txid = "R" * 43
    doc.write_text(f'---\ntxid: "{txid}"\n---\nthe text\n')
    import site
    # HOME here keeps the refusal log (~/.lbrain-refusals.log) in the test folder; the user site stays importable
    env = {**os.environ, "LBRAIN_HOME": str(home), "HOME": str(tmp_path),
           "PYTHONPATH": os.pathsep.join([str(REPO), site.getusersitepackages()])}
    env.pop("LBRAIN_SEAT", None)
    if gate == "W1":
        (home / "config.toml").write_text(f'db_path = "{tmp_path / "foreign" / "brain.db"}"\n')
        want = "refused by write gate W1 (home coherence)"
    else:
        (home / "config.toml").write_text(f'db_path = "{home / "brain.db"}"\n')
        env["LBRAIN_SEAT"] = ""
        want = "refused by write gate W2 (seat identity)"
    out = subprocess.run([sys.executable, "-m", "lbrain.cli", "shred", "--txid", txid, "--yes"], env=env,
                         capture_output=True, text=True)
    text = out.stdout + out.stderr
    assert out.returncode == 2, text
    assert (tmp_path / ".lbrain-refusals.log").is_file()
    assert want in text and "nothing was removed: the plaintext document and the record remain" in text, text
    assert doc.is_file() and not (home / "captures" / TOMBSTONE_DIR).exists()


# ------------------------------------------------------------------------------------------------------------ T11

def _two_records_of_the_same_bytes(db: Path, *txids: str, sha: str = "s" * 64) -> None:
    con = eb._connect_vec(db)
    st = ArchiveStore(con, DIM); st.ensure_schema()
    for i, t in enumerate(txids):
        st.insert_archive(txid=t, namespace="private", title=f"t{i}", snapshot="x", tags={}, n_bytes=1,
                          created=float(i), transport="local", source_hash=sha)
    con.commit(); con.close()


def test_t11_shred_names_another_live_record_of_the_same_bytes(tmp_path, monkeypatch):
    from lbrain.archive.captured import same_bytes_lines
    monkeypatch.delenv("LBRAIN_SEAT", raising=False)
    a, b, c = "A" * 43, "B" * 43, "C" * 43
    # legacy home: the function reads cfg.db_path read-only
    leg = tmp_path / "legacy"; leg.mkdir()
    _two_records_of_the_same_bytes(leg / "brain.db", a, b, c)
    shred_twin(leg, _cfg(leg), c)                                            # c is shredded by its owner: not named
    (line,) = same_bytes_lines(leg, _cfg(leg), a)
    assert f"txid {b}." in line and c not in line.split("txid ", 1)[1] and "still readable" in line
    assert same_bytes_lines(leg, _cfg(leg), "N" * 43) == []                  # a txid with no row: nothing to say
    # a lookup that fails is one line, never an exception
    (tmp_path / "broken").mkdir(); (tmp_path / "broken" / "brain.db").write_bytes(b"not a database")
    (bad,) = same_bytes_lines(tmp_path / "broken", _cfg(tmp_path / "broken"), a)
    assert bad.startswith("(could not check for another live record of the same bytes")

    # epoch home, through the real CLI: the published index is read (immutable); the key shred is refused as before
    home = tmp_path / "lbrain-home"; home.mkdir(exist_ok=True)
    (home / "config.toml").write_text(f'db_path = "{home / "brain.db"}"\n')
    d = home / "epochs" / "E1"; d.mkdir(parents=True)
    _two_records_of_the_same_bytes(d / "brain.db", a, b)
    (home / "epochs" / "CURRENT").write_text("E1")
    assert same_bytes_lines(home, _cfg(home), a) != []
    env = {**os.environ, "LBRAIN_HOME": str(home)}
    out = subprocess.run([_bin(tmp_path), "shred", "--txid", a, "--yes"], env=env, capture_output=True, text=True)
    text = out.stdout + out.stderr
    assert f"another live record holds the same bytes as {a}: txid {b}." in " ".join(text.split()), text


# ------------------------------------------------------------------------------------------------------------ T12

def test_t12_a_row_txid_that_is_not_a_transaction_id_is_skipped(tmp_path, monkeypatch, pw):
    home = tmp_path / "home"; home.mkdir()
    (meta,) = _stage(home, [b"a payload with an odd row"])
    b = _candidate(tmp_path, "building-b")
    _two_records_of_the_same_bytes(b / "brain.db", "../x", sha=json.loads(meta.read_text())["sha256"])
    root = home / "captures"; (root / TOMBSTONE_DIR).mkdir(parents=True)
    (root / "x").write_text("")                                             # where .shredded/../x would point
    (home / "keys").mkdir(); (home / "x.key").write_text("not ours")         # where keys/../x.key would point
    calls: list = []
    plan, report = _sweep(home, b, monkeypatch, calls)
    sw = report["sweep"]
    assert "shredded" not in sw and "shred_failures" not in sw and "shred_failed" not in sw
    assert (home / "x.key").read_text() == "not ours" and _row(b / "brain.db", "../x")["shredded"] == 0


# ------------------------------------------------------------------------------------------------------------ T13

@pytest.mark.parametrize("root", ["", "ABS", "~/custom-caps", "rel/caps"])
def test_t13_shred_and_the_build_name_the_same_captures_root(tmp_path, monkeypatch, root):
    from lbrain.archive.captured import captures_root_for
    monkeypatch.setenv("HOME", str(tmp_path / "userhome")); monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    value = str(tmp_path / "elsewhere" / "caps") if root == "ABS" else root
    cfg = SimpleNamespace(captured_snapshots_root=value, db_path=home / "brain.db")
    assert captures_root_for(home, cfg) == eb._captures_root(home, cfg)
    if root == "":
        assert eb._captures_root(home, cfg) == home / "captures"


def test_t13_a_shred_sticks_on_a_home_with_a_custom_captures_root(tmp_path, monkeypatch, pw):
    home, meta, txid = _published_and_killed_before_the_receipt(tmp_path, monkeypatch)
    cfg = SimpleNamespace(captured_snapshots_root=str(tmp_path / "custom" / "caps"), db_path=home / "brain.db")
    shred_twin(home, cfg, txid)
    assert (tmp_path / "custom" / "caps" / TOMBSTONE_DIR / txid).is_file() and not (home / "captures").exists()
    b = _candidate(tmp_path, "building-b", copy_of=home / "epochs" / "E1" / "brain.db")
    calls: list = []
    plan, report = _sweep(home, b, monkeypatch, calls, captures_root=eb._captures_root(home, cfg))
    assert calls == [] and [e["shredded"] for e in plan] == [True] and _live(b / "brain.db") == []
    assert not (home / "keys" / f"{txid}.key").exists()


# ------------------------------------------------------------------------------------------------------------ T14
# K-0916 (CSO 2026-12-20T05:55Z): a relative captured_snapshots_root is joined to the HOME, never the current folder.

def test_t14_a_relative_root_shred_from_one_folder_and_build_from_another_leave_one_tombstone_the_build_reads(
        tmp_path, monkeypatch):
    from lbrain.config import Config
    home = tmp_path / "lbrain-home"; src = tmp_path / "src"; src.mkdir(); home.mkdir(exist_ok=True)
    (src / "a.md").write_text("# doc\n\nhello relative root\n")
    (home / "config.toml").write_text(f'db_path = "{home}/brain.db"\nembedding_provider = "local"\nembedding_dim = 384\n'
                                      f'captured_snapshots_root = "caps"\nsources = [\n  "{src}",\n]\n')
    monkeypatch.setenv("LBRAIN_ARCHIVE_PASSPHRASE", "e2e-pass"); monkeypatch.delenv("LBRAIN_SEAT", raising=False)
    shred_dir = tmp_path / "where-shred-ran"; build_dir = tmp_path / "where-build-ran"
    shred_dir.mkdir(); build_dir.mkdir()
    (build_dir / "caps").mkdir()                     # the OLD reading from the build's folder: an existing, other folder
    (meta,) = _stage(home, [b'{"type": "user", "message": {"content": "relative root line"}}\n'])
    monkeypatch.chdir(build_dir)
    monkeypatch.setattr(eb, "_finish_sweep", lambda *a, **k: (_ for _ in ()).throw(Killed()))
    with pytest.raises(Killed):
        eb.build(home, Config.load(), lbrain_bin=_bin(tmp_path), keep=5, delta=False)
    monkeypatch.setattr(eb, "_finish_sweep", _real_finish)
    (txid,) = _live(home / "epochs" / (home / "epochs" / "CURRENT").read_text().strip() / "brain.db")

    out = subprocess.run([_bin(tmp_path), "shred", "--txid", txid, "--yes"], cwd=shred_dir,
                         env={**os.environ, "LBRAIN_HOME": str(home)}, capture_output=True, text=True)
    text = out.stdout + out.stderr
    assert "is relative: it now names" not in text, text          # no old folder where the shred ran: no line
    found = sorted(p for p in tmp_path.rglob(txid) if p.parent.name == TOMBSTONE_DIR)
    assert found == [home / "caps" / TOMBSTONE_DIR / txid]           # ONE tombstone, under the home
    assert f"captures root: {home / 'caps'} " in " ".join(text.split()), text   # the shred names the root it used

    rep = eb.build(home, Config.load(), lbrain_bin=_bin(tmp_path), keep=5, delta=True)
    sw = rep["sweep"]
    assert rep["published"] and sw["shredded"] == 1 and sw["swept"] == 0, sw   # the build read that tombstone
    assert not _payload(meta).exists() and json.loads(sweep_receipt_path(meta).read_text())["shredded"] is True
    assert rep["captures_root"] == str(home / "caps")                  # the build names the root it used: the same one
    moved = rep["captures_root_moved"]                                 # and named the folder the old reading gave
    assert str(home / "caps") in moved and str(build_dir / "caps") in moved
    assert list((build_dir / "caps").iterdir()) == []                  # nothing was written there


# ------------------------------------------------------------------------------------------------------------ T15

def test_t15_the_moved_line_fires_only_for_an_existing_other_folder(tmp_path, monkeypatch):
    from lbrain import config
    from lbrain.archive.captured import captures_root_for
    home = tmp_path / "home"; home.mkdir()
    elsewhere = tmp_path / "elsewhere"; elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    cfg = SimpleNamespace(captured_snapshots_root="caps", db_path=home / "brain.db")
    # one reading everywhere, from any folder: shred, build and Config
    assert captures_root_for(home, cfg) == eb._captures_root(home, cfg) == home / "caps"
    monkeypatch.setattr(config, "CONFIG_DIR", home)
    assert config.Config(captured_snapshots_root="caps").captures_root() == home / "caps"
    assert config.captures_root_moved_line(home, "caps") is None        # the old folder does not exist
    (elsewhere / "caps").mkdir()
    line = config.captures_root_moved_line(home, "caps")
    assert line and str(home / "caps") in line and str(elsewhere / "caps") in line
    monkeypatch.chdir(home)                                               # the old and new reading are one folder
    (home / "caps").mkdir()
    assert config.captures_root_moved_line(home, "caps") is None
    monkeypatch.chdir(elsewhere)
    for value in ("", str(elsewhere / "caps")):                          # empty, or absolute: nothing to say
        assert config.captures_root_moved_line(home, value) is None

    # the shred command prints it (in its own folder, where the old reading exists)
    h2 = tmp_path / "lbrain-home"; h2.mkdir(exist_ok=True)
    (h2 / "config.toml").write_text(f'db_path = "{h2 / "brain.db"}"\ncaptured_snapshots_root = "caps"\n')
    out = subprocess.run([_bin(tmp_path), "shred", "--txid", "Q" * 43, "--yes"], cwd=elsewhere,
                         env={**os.environ, "LBRAIN_HOME": str(h2)}, capture_output=True, text=True)
    text = " ".join((out.stdout + out.stderr).split())
    assert f"now names {h2 / 'caps'}" in text and f"not {elsewhere / 'caps'}" in text, text
    assert (h2 / "caps" / TOMBSTONE_DIR / ("Q" * 43)).is_file() and list((elsewhere / "caps").iterdir()) == []


# ------------------------------------------------------------------------------------------------------------ T16
# K-0916 (CSO 2026-12-20T06:32Z): "~" is left as it is (it follows the HOME of the process that reads it), so a shred
# and a build under two HOMEs read two roots. Each NAMES the absolute root it used, so that shows on the first run.

def test_t16_shred_and_the_build_each_name_the_root_they_used_so_two_homes_show(tmp_path, monkeypatch):
    import site
    from click.testing import CliRunner
    from lbrain import cli as lcli
    from lbrain.config import Config
    usersite = site.getusersitepackages()                        # read BEFORE any HOME change
    home = tmp_path / "lbrain-home"; src = tmp_path / "src"; src.mkdir(); home.mkdir(exist_ok=True)
    (src / "a.md").write_text("# doc\n\nhello two homes\n")
    (home / "config.toml").write_text(f'db_path = "{home}/brain.db"\nembedding_provider = "local"\nembedding_dim = 384\n'
                                      f'captured_snapshots_root = "~/caps"\nsources = [\n  "{src}",\n]\n')
    monkeypatch.setenv("LBRAIN_ARCHIVE_PASSPHRASE", "e2e-pass"); monkeypatch.delenv("LBRAIN_SEAT", raising=False)
    a = tmp_path / "home-a"; b = tmp_path / "home-b"; a.mkdir(); b.mkdir()
    pypath = os.pathsep.join([str(REPO), usersite])
    stage_bin = tmp_path / "lbrain-bin-usersite"                 # the stage children keep the user site under HOME=b
    stage_bin.write_text(f"#!/bin/bash\nexec env PYTHONPATH={pypath} {sys.executable} -m lbrain.cli \"$@\"\n")
    stage_bin.chmod(0o755)

    # the shred, under HOME=a, by the real command: it names a/caps and its tombstone is there
    txid = "Q" * 43
    out = subprocess.run([sys.executable, "-m", "lbrain.cli", "shred", "--txid", txid, "--yes"], cwd=tmp_path,
                         env={**os.environ, "LBRAIN_HOME": str(home), "HOME": str(a), "PYTHONPATH": pypath},
                         capture_output=True, text=True)
    text = " ".join((out.stdout + out.stderr).split())
    assert f"captures root: {a / 'caps'} (the tombstone for {txid} is under it)" in text, text
    assert (a / "caps" / TOMBSTONE_DIR / txid).is_file()

    # the build, under HOME=b: its report names b/caps, an absolute path that is not the shred's
    monkeypatch.setenv("HOME", str(b))
    rep = eb.build(home, Config.load(), lbrain_bin=str(stage_bin), keep=5, delta=False)
    assert rep["published"] and rep["captures_root"] == str(b / "caps") != str(a / "caps")
    assert os.path.isabs(rep["captures_root"]) and "captures_root_moved" not in rep

    # and the build COMMAND prints what the report names
    monkeypatch.setattr(eb, "build", lambda *args, **kw: dict(rep))
    res = CliRunner().invoke(lcli.main, ["epoch", "build"])
    assert res.exit_code == 0 and f"captures root: {b / 'caps'}" in res.output, res.output
