"""The capture pointer on a home with no epochs (2026-12-06).

Found by rendering what a harness sends to a model after a compaction: on a home made by the documented install
(``lbrain init``: no epochs), ``lbrain capture`` archives directly and never stages, the pointer read only the staging
spool, and so the SessionStart hook printed nothing although the capture existed. The pointer now reads that home's own
archive table. These tests pin: the legacy line appears; an epoch home is unchanged; stale, shredded and out-of-home
records give no line; one line per session; the list is bounded; a secret in a snapshot is never printed.
"""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from lbrain.archive.captured import LEGACY_POINTER_MAX, pointer_lines

from test_captured_sessions_reachable import PLANTED, _captured_home, _home, _run, _transcript


def _legacy_captured_home(tmp_path, name="home"):
    """A home with NO epochs and one session captured through the real CLI (it archives directly)."""
    home = _home(tmp_path, False, name)
    t = tmp_path / "transcript.jsonl"
    if not t.exists():
        t = _transcript(tmp_path)
    _run(tmp_path, home, "capture", "--from-file", str(t), "--session-id", "sess-quokka-0001", "--quiet")
    assert not (home / "epochs").exists() and not (home / "capture-staging").exists()   # the premise: legacy, no spool
    return home


def _cfg(home):
    return SimpleNamespace(db_path=str(Path(home) / "brain.db"), captured_snapshots_root="")


def _add_row(home, sid, created, *, shredded=0, snapshot="quokka migration notes about the tuesday release", embedded=1):
    con = sqlite3.connect(Path(home) / "brain.db")
    con.execute("INSERT INTO archives (txid, title, snapshot, tags, n_bytes, created, transport, shredded, embedded) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (f"tx-{sid}-{created}", sid, snapshot, json.dumps({"LBrain-SessionId": sid}), 10, created, "local", shredded, embedded))
    con.commit(); con.close()


def test_legacy_home_the_cli_prints_one_line_for_the_captured_session(tmp_path):
    home = _legacy_captured_home(tmp_path)
    out = _run(tmp_path, home, "capture-pointer").stdout.strip().splitlines()
    out = [l for l in out if l.startswith("captured session")]
    assert len(out) == 1, out
    assert "captured session sess-quo" in out[0] and "deep recall only: use lbrain recall" in out[0]
    assert "ask recall about:" in out[0] and PLANTED not in out[0]


def test_legacy_home_reading_the_pointer_creates_nothing_but_sqlites_own_sidecars(tmp_path):
    """The read opens the live database read-only. It must NOT be opened immutable: a capture just written may still be
    in the write-ahead log, and an immutable read would miss it. So SQLite may create its -shm / -wal sidecars; nothing
    else may appear, and the archive table must be untouched."""
    home = _legacy_captured_home(tmp_path)
    sidecars = {"brain.db-shm", "brain.db-wal"}
    before = {p.name for p in home.iterdir()} - sidecars
    n_before = sqlite3.connect(home / "brain.db").execute("SELECT COUNT(*), MAX(created) FROM archives").fetchone()
    out = _run(tmp_path, home, "capture-pointer").stdout
    assert "captured session" in out                                 # the read happened
    assert {p.name for p in home.iterdir()} - sidecars == before
    assert sqlite3.connect(home / "brain.db").execute("SELECT COUNT(*), MAX(created) FROM archives").fetchone() == n_before


def test_epoch_home_is_unchanged_one_line_from_the_spool(tmp_path, monkeypatch):
    home = _captured_home(tmp_path, monkeypatch, on=False)          # staged, not yet swept
    lines = pointer_lines(home, _cfg(home))
    assert len(lines) == 1 and "staged, not yet searchable: run lbrain epoch build" in lines[0]


def test_stale_capture_gives_no_line(tmp_path):
    home = _legacy_captured_home(tmp_path)
    assert pointer_lines(home, _cfg(home)) != []
    assert pointer_lines(home, _cfg(home), now=datetime.now(timezone.utc) + timedelta(hours=48)) == []


def test_shredded_capture_gives_no_line(tmp_path):
    home = _legacy_captured_home(tmp_path)
    assert pointer_lines(home, _cfg(home)) != []                    # the control: it speaks before the shred
    con = sqlite3.connect(home / "brain.db"); con.execute("UPDATE archives SET shredded = 1"); con.commit(); con.close()
    assert pointer_lines(home, _cfg(home)) == []


def test_a_database_outside_the_named_home_gives_no_line(tmp_path):
    other = _legacy_captured_home(tmp_path, "other")
    empty = tmp_path / "empty"; empty.mkdir()
    assert pointer_lines(empty, _cfg(other)) == []                  # config points at another home's database
    assert pointer_lines(other, _cfg(other)) != []                  # the control: that home itself does speak


def test_one_line_per_session_newest_capture_and_the_earlier_ones_counted(tmp_path):
    home = _legacy_captured_home(tmp_path)
    now = time.time()
    _add_row(home, "sess-quokka-0001", now + 5)                     # a second, newer capture of the same session
    _add_row(home, "sess-wombat-0002", now + 6)
    lines = pointer_lines(home, _cfg(home), now=datetime.now(timezone.utc) + timedelta(minutes=1))
    assert len(lines) == 2
    assert "sess-quo" in lines[0] and "(+1 earlier capture(s) of this session)" in lines[0]
    assert "sess-wom" in lines[1] and "earlier capture" not in lines[1]     # oldest first, newest last


def test_the_list_is_bounded_and_says_what_it_left_out(tmp_path):
    home = _legacy_captured_home(tmp_path)
    now = time.time()
    for i in range(LEGACY_POINTER_MAX + 4):
        _add_row(home, f"s{i:03d}-session", now + 10 + i)
    lines = pointer_lines(home, _cfg(home), now=datetime.now(timezone.utc) + timedelta(minutes=5))
    assert len(lines) == LEGACY_POINTER_MAX + 1
    assert lines[-1] == "(5 more captured session(s) in this window are not listed)"
    assert "s023-ses" in lines[-2]                                  # the newest session is the last one listed


def test_a_secret_in_a_snapshot_is_never_printed(tmp_path):
    home = _legacy_captured_home(tmp_path)
    _add_row(home, "sess-leak-0003", time.time() + 5, snapshot=f"token {PLANTED} token {PLANTED} token {PLANTED}")
    lines = pointer_lines(home, _cfg(home), now=datetime.now(timezone.utc) + timedelta(minutes=1))
    assert len(lines) == 2 and all(PLANTED not in l for l in lines)


def test_an_ordinary_archive_record_is_never_listed_as_a_captured_session(tmp_path):
    """CVO 2026-12-06: the first version listed every archive row, so an ordinary `lbrain archive` record was announced
    at session start as a captured session, with its snapshot terms. Only a row tagged with a session id is a capture."""
    home = _legacy_captured_home(tmp_path)
    con = sqlite3.connect(home / "brain.db")
    for i, tags in enumerate(("{}", json.dumps({"LBrain-Title": "ordinary-reference"}), "not json", json.dumps({"LBrain-SessionId": ""}))):
        con.execute("INSERT INTO archives (txid, title, snapshot, tags, n_bytes, created, transport) VALUES (?,?,?,?,?,?,?)",
                    (f"tx-ordinary-{i}", "ordinary-reference", "zebra giraffe okapi reference material", tags, 10, time.time() + 5 + i, "local"))
    con.commit(); con.close()
    lines = pointer_lines(home, _cfg(home), now=datetime.now(timezone.utc) + timedelta(minutes=1))
    assert len(lines) == 1 and "sess-quo" in lines[0]                 # the tagged capture, and only it
    assert not any("ordinary" in l or "zebra" in l or "okapi" in l for l in lines)


def test_only_untagged_rows_means_no_line_at_all(tmp_path):
    home = _legacy_captured_home(tmp_path)
    con = sqlite3.connect(home / "brain.db"); con.execute("UPDATE archives SET tags = '{}'"); con.commit(); con.close()
    assert pointer_lines(home, _cfg(home)) == []


def test_the_scan_is_bounded_snapshots_are_not_read_for_unlisted_rows(tmp_path, monkeypatch):
    from lbrain.archive import captured
    home = _legacy_captured_home(tmp_path)
    monkeypatch.setattr(captured, "LEGACY_POINTER_SCAN", 3)
    now = time.time()
    for i in range(6):
        _add_row(home, f"s{i:03d}-session", now + 10 + i)
    lines = pointer_lines(home, _cfg(home), now=datetime.now(timezone.utc) + timedelta(minutes=5))
    assert len(lines) == 4 and "s005-ses" in lines[-2] and "s003-ses" in lines[0]      # the three newest rows only
    assert lines[-1] == "(only the 3 newest capture records in this window were examined; older captures may exist: lbrain archives)"


def test_below_the_allowance_there_is_no_examined_notice(tmp_path):
    home = _legacy_captured_home(tmp_path)
    lines = pointer_lines(home, _cfg(home))
    assert len(lines) == 1 and "examined" not in lines[0]


def test_ordinary_archives_newer_than_a_capture_do_not_hide_it(tmp_path):
    """CVO 2026-12-06: with the row allowance applied to every archive row, a tagged capture followed by more newer
    ordinary archives than the allowance gave no line and no sign that the read had stopped."""
    from lbrain.archive.captured import LEGACY_POINTER_SCAN
    home = _legacy_captured_home(tmp_path)
    con = sqlite3.connect(home / "brain.db"); now = time.time()
    con.executemany("INSERT INTO archives (txid, title, snapshot, tags, n_bytes, created, transport) VALUES (?,?,?,?,?,?,?)",
                    [(f"tx-ord-{i}", "ordinary", "zebra okapi", "{}", 1, now + 1 + i * 0.001, "local") for i in range(LEGACY_POINTER_SCAN + 1)])
    con.commit(); con.close()
    lines = pointer_lines(home, _cfg(home), now=datetime.now(timezone.utc) + timedelta(minutes=1))
    assert len(lines) == 1 and "sess-quo" in lines[0] and "zebra" not in lines[0]


def test_a_broken_database_gives_no_line_and_no_error(tmp_path):
    home = tmp_path / "broken"; home.mkdir()
    (home / "brain.db").write_bytes(b"this is not a database")
    assert pointer_lines(home, _cfg(home)) == []


def test_a_record_with_no_vector_and_no_chunks_is_not_sent_to_recall(tmp_path):
    """Recall cannot find a record that has no vector of any kind (a capture cut off while embedding). The line must
    say so and name the command that does return it. Control: the same row WITH a vector keeps the recall wording."""
    home = _legacy_captured_home(tmp_path, "h2")
    _add_row(home, "sess-cutoff-0002", time.time(), embedded=0)
    _add_row(home, "sess-whole-00003", time.time() - 5, embedded=1)
    lines = [l for l in pointer_lines(home, _cfg(home)) if l.startswith("captured session")]
    cut = [l for l in lines if "sess-cut" in l]; whole = [l for l in lines if "sess-who" in l]
    assert len(cut) == 1 and len(whole) == 1, lines
    assert "NOT yet found by lbrain recall" in cut[0] and "lbrain retrieve --txid tx-sess-cutoff-0002" in cut[0]
    assert "use lbrain recall" not in cut[0]
    assert "use lbrain recall" in whole[0] and "NOT yet found" not in whole[0]


def test_end_to_end_the_next_capture_of_another_session_completes_a_record_left_without_vectors(tmp_path):
    """Through the real command line, on a home with no epochs. A captured session is put in the state a cut-off
    capture leaves (no vector flag, no chunks); the pointer says recall cannot find it; a capture of ANOTHER session
    completes it; the pointer then sends a model to recall again."""
    home = _legacy_captured_home(tmp_path, "h3")
    con = sqlite3.connect(Path(home) / "brain.db")
    aid, = con.execute("SELECT archive_id FROM archives").fetchone()
    con.execute("DELETE FROM archive_chunks WHERE archive_id = ?", (aid,))
    con.execute("UPDATE archives SET embedded = 0 WHERE archive_id = ?", (aid,)); con.commit(); con.close()
    line = [l for l in pointer_lines(home, _cfg(home)) if "sess-quo" in l]
    assert len(line) == 1 and "NOT yet found by lbrain recall" in line[0]
    other = tmp_path / "other.jsonl"
    other.write_text("\n".join(json.dumps({"type": "user", "timestamp": f"2026-11-19T10:{i:02d}:00Z",
                     "message": {"content": f"A different session, turn {i}, about the bilby audit."}}) for i in range(30)) + "\n")
    out = _run(tmp_path, home, "capture", "--from-file", str(other), "--session-id", "sess-bilby-0002")
    assert "wrote the vectors of 1 earlier capture(s)" in out.stdout, out.stdout + out.stderr
    con = sqlite3.connect(Path(home) / "brain.db")
    assert con.execute("SELECT embedded FROM archives WHERE archive_id = ?", (aid,)).fetchone()[0] == 1
    assert con.execute("SELECT COUNT(*) FROM archive_chunks WHERE archive_id = ?", (aid,)).fetchone()[0] >= 1
    con.close()
    line = [l for l in pointer_lines(home, _cfg(home)) if "sess-quo" in l]
    assert len(line) == 1 and "use lbrain recall" in line[0] and "NOT yet found" not in line[0]


def test_end_to_end_an_already_captured_capture_also_completes_its_own_record(tmp_path):
    """The 'already captured' path (the same transcript captured again) returns early for the record itself; it must
    still write the vectors that record was left without."""
    home = _legacy_captured_home(tmp_path, "h4")
    con = sqlite3.connect(Path(home) / "brain.db")
    aid, = con.execute("SELECT archive_id FROM archives").fetchone()
    con.execute("DELETE FROM archive_chunks WHERE archive_id = ?", (aid,))
    con.execute("UPDATE archives SET embedded = 0 WHERE archive_id = ?", (aid,)); con.commit(); con.close()
    out = _run(tmp_path, home, "capture", "--from-file", str(tmp_path / "transcript.jsonl"), "--session-id", "sess-quokka-0001")
    assert "already captured" in out.stdout and "wrote the vectors of 1 earlier capture(s)" in out.stdout, out.stdout + out.stderr
    con = sqlite3.connect(Path(home) / "brain.db")
    assert con.execute("SELECT COUNT(*), SUM(embedded) FROM archives").fetchone() == (1, 1)
    assert con.execute("SELECT COUNT(*) FROM archive_chunks WHERE archive_id = ?", (aid,)).fetchone()[0] >= 1
    con.close()
