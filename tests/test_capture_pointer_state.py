"""Use only a synthetic sweep, no local profile, provider or rebuild."""
import json
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from lbrain.archive import captured
from lbrain import spool


@pytest.mark.parametrize("on,served,expect", [
    (False, False, "index_captured_snapshots is off)"),
    (True, False, "index_captured_snapshots is on; no ordinary chunks in this index"),
    (True, True, "1 chunks; ask recall or query about:"),
    (False, True, "1 chunks; ask recall or query about:"),
])
def test_pointer_describes_evidence(tmp_path, monkeypatch, on, served, expect):
    cfg = SimpleNamespace(db_path=tmp_path/"brain.db", index_captured_snapshots=on,
                          captured_snapshots_root="")
    meta = tmp_path/"one.meta.json"
    meta.write_text(json.dumps(dict(session_id="example", captured_at="2026-01-01T00:00:00Z")))
    spool.sweep_receipt_path(meta).write_text(json.dumps(dict(txid="tx")))
    monkeypatch.setattr(spool, "swept_items", lambda _: [meta])
    monkeypatch.setattr(spool, "staged_items", lambda _: [])
    monkeypatch.setattr(captured, "top_terms", lambda *a, **k: ["term"])
    db = sqlite3.connect(cfg.db_path)
    db.executescript("""
        CREATE TABLE archives(archive_id, txid, shredded, snapshot);
        INSERT INTO archives VALUES (1,'tx',0,'note');
        CREATE TABLE docs(abs_path, rel_path);
        CREATE TABLE chunks(rel_path);
    """)
    if served:
        path = captured.captures_root_for(tmp_path, cfg)/captured.doc_name("example", "", "tx")
        db.execute("INSERT INTO docs VALUES (?, 'one')", (str(path),))
        db.execute("INSERT INTO chunks VALUES ('one')")
    db.commit()
    db.close()
    line, = captured.pointer_lines(tmp_path, cfg, now=datetime(2026,1,1,tzinfo=timezone.utc))
    assert expect in line
    assert ("ask recall or query" in line) == served
    assert ("deep recall only" in line) != served
