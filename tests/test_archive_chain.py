"""Anchor-and-delta chains against the REAL archive code (adoption candidate,
2026-12-10, Medic seat on Muse). Synthetic sessions only. The five failure
cases from the design, each through Archiver.archive_capture /
retrieve_chain — real crypto.encrypt, real keystore, local transport."""
import hashlib

from lbrain.archive.archiver import Archiver
from lbrain.store import Store

from test_archive import PASS, _FakeEmbedder, _cfg

TITLE = "synthetic chain session"


def _lines(start, n):
    return "".join(f"## turn {i}\n{'x' * 40} decision {i}\n" for i in range(start, start + n)).encode()


def _arc(tmp_path, monkeypatch):
    cfg, _ = _cfg(tmp_path, monkeypatch)
    store = Store(tmp_path / "brain.db", embedding_dim=cfg.embedding_dim)
    return Archiver(cfg, store, _FakeEmbedder(cfg.embedding_dim)), store


def _grow(arc, upto, step=10):
    """Capture the session at 0..upto in steps; returns the whole bytes."""
    whole = b""
    n = 0
    while n < upto:
        whole += _lines(n, step)
        arc.archive_capture(whole, title=TITLE, passphrase=PASS, force_extractive=True)
        n += step
    return whole


def test_first_chain_through_real_crypto(tmp_path, monkeypatch):
    arc, store = _arc(tmp_path, monkeypatch)
    whole = _grow(arc, 50)
    rows = arc.astore.session_records(TITLE, "private")
    kinds = [r["kind"] for r in rows]
    assert kinds[0] == "anchor" and "delta" in kinds
    data, rep = arc.retrieve_chain(rows[-1]["txid"], PASS)
    assert data == whole and rep["complete"]
    # stored payload bytes are far below storing every capture whole
    stored = sum(r["n_bytes"] for r in rows)
    full = sum(len(_lines(0, n)) for n in (10, 20, 30, 40, 50))
    assert stored < full // 2
    store.close()


def test_rewritten_session_anchors(tmp_path, monkeypatch):
    arc, store = _arc(tmp_path, monkeypatch)
    _grow(arc, 30)
    rewritten = _lines(0, 30).replace(b"turn", b"XXXX")
    res = arc.archive_capture(rewritten, title=TITLE, passphrase=PASS, force_extractive=True)
    row = arc.astore.get_archive(res.txid)
    assert row["kind"] == "anchor"
    data, rep = arc.retrieve_chain(res.txid, PASS)
    assert data == rewritten and rep["complete"]
    store.close()


def test_lost_middle_delta_stops_and_next_capture_heals(tmp_path, monkeypatch):
    arc, store = _arc(tmp_path, monkeypatch)
    whole = _grow(arc, 40)
    rows = arc.astore.session_records(TITLE, "private")
    middle = rows[1]
    # lose the middle link's payload blob (the local transport file)
    blob = list(arc.transport.archive_dir.glob(f"{middle['txid']}.bin"))
    assert blob and blob[0].unlink() is None
    data, rep = arc.retrieve_chain(rows[-1]["txid"], PASS)
    assert not rep["complete"] and rep["stopped_at"]
    assert data == _lines(0, 10)          # up to the last complete link
    res = arc.archive_capture(whole, title=TITLE, passphrase=PASS, force_extractive=True)
    assert arc.astore.get_archive(res.txid)["kind"] == "anchor"
    data, rep = arc.retrieve_chain(res.txid, PASS)
    assert data == whole and rep["complete"]
    store.close()


def test_two_captures_on_one_predecessor_do_not_fork(tmp_path, monkeypatch):
    arc, store = _arc(tmp_path, monkeypatch)
    base = _lines(0, 20)
    arc.archive_capture(base, title=TITLE, passphrase=PASS, force_extractive=True)
    grown = base + _lines(20, 20)
    # both racers staged the same grown content against the same predecessor;
    # archived one after the other (the sweep's order), neither may fork
    r1 = arc.archive_capture(grown, title=TITLE, passphrase=PASS, force_extractive=True)
    r2 = arc.archive_capture(grown, title=TITLE, passphrase=PASS, force_extractive=True)
    assert r2.skipped or r2.txid == r1.txid
    rows = [r for r in arc.astore.session_records(TITLE, "private") if r["kind"] in ("anchor", "delta")]
    prevs = [r["prev_txid"] for r in rows if r["kind"] == "delta"]
    assert len(prevs) == len(set(prevs)) or len(rows) <= 2
    data, rep = arc.retrieve_chain(rows[-1]["txid"], PASS)
    assert data == grown and rep["complete"]
    store.close()


def test_missing_key_for_a_predecessor_degrades_to_the_anchor(tmp_path, monkeypatch):
    arc, store = _arc(tmp_path, monkeypatch)
    whole = _grow(arc, 30)
    rows = arc.astore.session_records(TITLE, "private")
    delta = next(r for r in rows if r["kind"] == "delta")
    assert arc.keystore.shred(delta["txid"])   # the predecessor's key is gone
    data, rep = arc.retrieve_chain(rows[-1]["txid"], PASS)
    assert data == _lines(0, 10) and not rep["complete"]
    res = arc.archive_capture(whole, title=TITLE, passphrase=PASS, force_extractive=True)
    assert arc.astore.get_archive(res.txid)["kind"] == "anchor"
    data, rep = arc.retrieve_chain(res.txid, PASS)
    assert data == whole and rep["complete"]
    store.close()


def test_legacy_full_capture_still_reads_and_is_not_a_chain(tmp_path, monkeypatch):
    arc, store = _arc(tmp_path, monkeypatch)
    payload = _lines(0, 25)
    res = arc.archive(payload, title="legacy session", passphrase=PASS)
    assert arc.retrieve(res.txid, PASS) == payload
    data, rep = arc.retrieve_chain(res.txid, PASS)
    assert data == payload and rep["complete"]
    store.close()


# ---- item 0 findings (CTO 2026-12-10T10:40Z), each proven then fixed -------

def test_capture_never_decrypts_its_predecessor(tmp_path, monkeypatch):
    # finding 2: capture hashes the prefix; recovery decrypts, capture must not
    arc, store = _arc(tmp_path, monkeypatch)
    _grow(arc, 30)
    def boom(*a, **k):
        raise AssertionError("capture decrypted its predecessor")
    monkeypatch.setattr(arc, "retrieve", boom)
    monkeypatch.setattr(arc, "retrieve_chain", boom)
    whole = _lines(0, 40)
    res = arc.archive_capture(whole, title=TITLE, passphrase=PASS, force_extractive=True)
    assert arc.astore.get_archive(res.txid)["kind"] == "delta"
    store.close()


def test_chain_retrieval_never_touches_legacy_wholes(tmp_path, monkeypatch):
    # finding 1: legacy rows beside a chain are not walked or decrypted
    arc, store = _arc(tmp_path, monkeypatch)
    legacy = arc.archive(_lines(0, 90), title=TITLE, passphrase=PASS, force_extractive=True)
    blob = arc.transport.archive_dir / f"{legacy.txid}.bin"
    blob.write_bytes(b"corrupted legacy blob")
    whole = _grow(arc, 30)
    rows = arc.astore.session_records(TITLE, "private")
    data, rep = arc.retrieve_chain(rows[-1]["txid"], PASS)
    assert data == whole and rep["complete"]
    store.close()


def test_chain_head_supersedes_legacy_rows_for_serving(tmp_path, monkeypatch):
    # finding 5: one served record per session, the chain head
    arc, store = _arc(tmp_path, monkeypatch)
    arc.archive(_lines(0, 90), title=TITLE, passphrase=PASS, force_extractive=True)

    def served():
        rows = arc.astore.session_records(TITLE, "private")
        got = [r for r in rows if r["archive_id"] not in arc.astore.superseded_ids()]
        assert len(got) == 1
        return got[0]["txid"], rows[-1]["txid"], rows[-1]["kind"]

    for payload in (_lines(500, 10),                          # rewritten and shorter: the older, larger whole gives way
                    _lines(500, 20)):                         # and the chain goes on
        arc.archive_capture(payload, title=TITLE, passphrase=PASS, force_extractive=True)
        now, last, kind = served()
        assert now == last and kind in ("anchor", "delta")
    store.close()


def test_shredding_a_load_bearing_link_is_refused(tmp_path, monkeypatch):
    # finding 6: shred means the whole chain or from the head backwards
    import pytest
    from lbrain.archive import crypto
    arc, store = _arc(tmp_path, monkeypatch)
    _grow(arc, 30)
    rows = arc.astore.session_records(TITLE, "private")
    with pytest.raises(crypto.CryptoError):
        arc.shred(rows[0]["txid"])
    assert arc.shred(rows[-1]["txid"]) is True   # the head shreds as before
    store.close()


def test_captured_chain_with_a_missing_key_is_none_not_a_prefix(tmp_path, monkeypatch):
    # finding 4: no degraded prefix presented as the session
    from lbrain.archive.captured import full_text
    arc, store = _arc(tmp_path, monkeypatch)
    whole = _grow(arc, 30)
    rows = arc.astore.session_records(TITLE, "private")
    arc.keystore.shred(rows[1]["txid"])
    store.close()
    home = tmp_path / "lbrain_home"
    assert full_text(home, rows[-1]["txid"], {}) is None


def test_an_old_engine_still_opens_a_migrated_table(tmp_path, monkeypatch):
    # finding 7 (second half): the baseline INSERT/SELECT run on a new table
    import sqlite3
    arc, store = _arc(tmp_path, monkeypatch)
    _grow(arc, 20)
    db_path = str(tmp_path / "brain.db")
    store.close()
    db = sqlite3.connect(db_path)
    db.execute(
        "INSERT INTO archives (txid, snapshot_txid, namespace, title, snapshot, tags, "
        "n_bytes, created, transport, source_hash) VALUES ('oldtx', '', 'private', 't', "
        "'snap', '[]', 3, 1.0, 'local', 'h')")
    db.commit()
    row = db.execute("SELECT txid, title FROM archives WHERE txid = 'oldtx'").fetchone()
    assert row == ("oldtx", "t")
    cols = {r[1] for r in db.execute("PRAGMA table_info(archives)")}
    assert {"kind", "prev_txid", "result_hash", "total_bytes"} <= cols
    db.close()


# ---- CSO probes of 2026-12-10T10:59Z, turned into passing tests -------------

def test_session_shred_erases_every_link(tmp_path, monkeypatch):
    arc, store = _arc(tmp_path, monkeypatch)
    _grow(arc, 40)
    n = arc.shred_session(TITLE, "private")
    rows = arc.astore.session_records(TITLE, "private")
    assert n >= 4 and rows == []
    store.close()


def test_full_text_after_anchor_key_loss_is_none_not_a_fragment(tmp_path, monkeypatch):
    from lbrain.archive.captured import full_text
    arc, store = _arc(tmp_path, monkeypatch)
    _grow(arc, 30)
    monkeypatch.setenv("LBRAIN_ARCHIVE_PASSPHRASE", PASS)
    rows = arc.astore.session_records(TITLE, "private")
    anchor = [r for r in rows if r["kind"] == "anchor"][-1]
    arc.keystore.shred(anchor["txid"])
    store.close()
    home = tmp_path / "lbrain_home"
    assert full_text(home, rows[-1]["txid"], None) is None


def test_tag_cycle_returns_instead_of_hanging(tmp_path, monkeypatch):
    import json as _json
    from lbrain.archive import captured
    home = tmp_path / "h"
    (home / "archive").mkdir(parents=True); (home / "keys").mkdir()
    monkeypatch.setenv("LBRAIN_ARCHIVE_PASSPHRASE", PASS)
    for a, b in (("t1", "t2"), ("t2", "t1")):
        (home / "archive" / f"{a}.tags.json").write_text(
            _json.dumps({"LBrain-Kind": "delta", "LBrain-Prev-Txid": b}))
    assert captured._chain_bytes_from_home(home, "t1") is None


def test_delta_payload_opens_with_the_mixed_fleet_header(tmp_path, monkeypatch):
    arc, store = _arc(tmp_path, monkeypatch)
    _grow(arc, 20)
    rows = arc.astore.session_records(TITLE, "private")
    delta = next(r for r in rows if r["kind"] == "delta")
    # what an old engine sees when it decrypts the link alone:
    from lbrain.archive.archiver import DELTA_HEADER
    raw_key = arc.keystore.get(delta["txid"])
    from lbrain.archive import crypto
    blob = arc.transport.get(delta["txid"])
    plain = crypto.decrypt(blob, raw_key, PASS)
    assert plain.startswith(DELTA_HEADER)
    # and the chain-aware path strips it again:
    data, rep = arc.retrieve_chain(rows[-1]["txid"], PASS)
    assert rep["complete"] and not data.startswith(DELTA_HEADER)
    store.close()


def test_session_shred_via_cli_removes_the_captured_document(tmp_path, monkeypatch):
    # CSO round 2: --session must take the plaintext twin in the same call
    import json
    from click.testing import CliRunner
    from lbrain.archive import cli as archive_cli
    from test_archive import _cfg as _cfg2
    cfg, _ = _cfg2(tmp_path, monkeypatch)
    home = tmp_path / "lbrain_home"
    home.mkdir(parents=True, exist_ok=True)
    store = Store(home / "brain.db", embedding_dim=cfg.embedding_dim)
    arc = Archiver(cfg, store, _FakeEmbedder(cfg.embedding_dim))
    whole = b""
    for n in range(0, 30, 10):
        whole += _lines(n, 10)
        arc.archive_capture(whole, title=TITLE, passphrase=PASS, force_extractive=True)
    rows = arc.astore.session_records(TITLE, "private")
    store.db.commit(); store.db.close()
    (home / "captures").mkdir(exist_ok=True)
    twin = home / "captures" / "captured-session-synthetic.md"
    twin.write_text(f"---\ntxid: {json.dumps(rows[-1]['txid'])}\n---\n\nFULL RENDERED TRANSCRIPT\n", encoding="utf-8")
    monkeypatch.setattr(archive_cli, "CONFIG_DIR", home)
    r = CliRunner().invoke(archive_cli.shred,
                           ["--session", TITLE, "--yes", "--namespace", "private"])
    assert r.exit_code == 0, r.output
    assert f"{len(rows)} record(s)" in r.output
    assert not twin.exists(), "the twin survived --session"
    store2 = Store(home / "brain.db", embedding_dim=cfg.embedding_dim)
    arc2 = Archiver(cfg, store2, _FakeEmbedder(cfg.embedding_dim))
    assert arc2.astore.session_records(TITLE, "private") == []
    store2.close()
