"""A capture that is cut off must not leave a half-written archive row (2026-12-06).

Seen in a render of a headless harness: the SessionEnd capture hook is cancelled at exit, and a brain was left holding
two captures of one session two seconds apart: a complete one, and a LARGER one with no chunks and no vector, which the
supersession rule (largest snapshot of a session wins) then served instead of the complete one.

Cause: the archiver committed the row, then computed the embeddings (the slow part: seconds for a local model), then
committed the vector, then the chunks. A process that dies in the slow part leaves the row and nothing else.

These tests simulate the death with a BaseException raised by the embedder (``except Exception`` does not catch it, as
it would not catch a kill)."""
from __future__ import annotations

import sqlite3
import struct

import pytest

from lbrain import epoch_build as eb
from lbrain.archive.archiver import Archiver, LocalTransport
from lbrain.archive.storage import ArchiveStore
from lbrain.store import Store

DIM = 8


class _Embedder:
    def __init__(self, die=False): self.die = die
    def _v(self): return struct.pack(f"{DIM}f", *([0.1] * DIM))
    def embed_one(self, text):
        if self.die: raise SystemExit("killed while embedding")
        return self._v()
    def embed(self, texts):
        if self.die: raise SystemExit("killed while embedding")
        return [self._v() for _ in texts]
    def close(self): pass


def _store(tmp_path):
    """What the capture command hands the archiver: the core store's connection and dimension."""
    from types import SimpleNamespace
    db = tmp_path / "brain.db"
    Store(db, embedding_dim=DIM).close()
    con = eb._connect_vec(db); con.row_factory = sqlite3.Row
    return SimpleNamespace(db=con, embedding_dim=DIM), con


def _cfg(tmp_path):
    from types import SimpleNamespace
    return SimpleNamespace(archive_namespace="private", embedding_provider="local", embedding_dim=DIM)


def _rows(con):
    has = con.execute("SELECT 1 FROM sqlite_master WHERE name = 'archive_chunks'").fetchone()
    return [(r["title"], r["n_bytes"], r["embedded"],
             con.execute("SELECT COUNT(*) FROM archive_chunks WHERE archive_id = ?", (r["archive_id"],)).fetchone()[0] if has else 0)
            for r in con.execute("SELECT * FROM archives ORDER BY archive_id").fetchall()]


def _archiver(tmp_path, st, embedder):
    return Archiver(_cfg(tmp_path), st, embedder, transport=LocalTransport(tmp_path / "archive"))


def _archive(tmp_path, st, text, die=False, archiver=None):
    a = archiver or _archiver(tmp_path, st, _Embedder(die))
    return a.archive(text.encode(), title="sess-1", passphrase="p" * 16, extra_tags={"LBrain-SessionId": "sess-1"},
                     skip_if_exists=True, force_extractive=True)


def test_a_complete_capture_has_its_row_vector_and_chunks(tmp_path):
    st, con = _store(tmp_path)
    _archive(tmp_path, st, "user: ship the quokka migration on tuesday\n" * 30)
    assert len(_rows(con)) == 1
    title, _, embedded, n_chunks = _rows(con)[0]
    assert embedded == 1 and n_chunks >= 1


def _fts(con, word):
    return [r[0] for r in con.execute("SELECT txid FROM fts_archives WHERE fts_archives MATCH ?", (word,)).fetchall()]


def _id(con, txid):
    return con.execute("SELECT archive_id FROM archives WHERE txid = ?", (txid,)).fetchone()[0]


QVEC = _Embedder()._v()
# The same session, grown. The new line leads because the extractive snapshot keeps the opening of the text.
SECOND = "user: and the numbat rollout on friday\n" * 31 + "user: ship the quokka migration on tuesday\n" * 30


# ---- version 3 (CSO 2026-12-06T21:13Z): the record first; the vectors second and whole; supersession per route -------
def test_a_sole_capture_killed_while_embedding_is_still_stored_and_found_by_text(tmp_path):
    """A headless session with no compaction has ONE capture, the session-end one the harness cancels. It must not be
    lost: the row, the text index and the payload are there; only its vectors wait."""
    st, con = _store(tmp_path)
    with pytest.raises(SystemExit):
        _archive(tmp_path, st, "user: ship the quokka migration on tuesday\n" * 30, die=True)
    con.rollback()                                               # what a dead process leaves: nothing uncommitted
    other = sqlite3.connect(tmp_path / "brain.db")               # and what another process then sees
    assert other.execute("SELECT COUNT(*), SUM(embedded) FROM archives").fetchone() == (1, 0)
    txid = other.execute("SELECT txid FROM archives").fetchone()[0]
    assert [r[0] for r in other.execute("SELECT txid FROM fts_archives WHERE fts_archives MATCH 'quokka'")] == [txid]
    other.close()
    assert (tmp_path / "archive" / f"{txid}.bin").exists()       # the payload a later `retrieve` returns
    assert _rows(con)[0][2:] == (0, 0)                           # no vector, no chunks: the index part did not happen


def test_control_the_same_sole_capture_not_killed_has_its_vectors(tmp_path):
    st, con = _store(tmp_path)
    res = _archive(tmp_path, st, "user: ship the quokka migration on tuesday\n" * 30)
    assert _rows(con)[0][2] == 1 and _rows(con)[0][3] >= 1 and _fts(con, "quokka") == [res.txid]


def _first_then_killed_second(tmp_path):
    st, con = _store(tmp_path)
    first = _archive(tmp_path, st, "user: ship the quokka migration on tuesday\n" * 30)
    with pytest.raises(SystemExit):
        _archive(tmp_path, st, SECOND, die=True)
    con.rollback()
    second = con.execute("SELECT txid FROM archives ORDER BY archive_id DESC LIMIT 1").fetchone()[0]
    assert second != first.txid
    return st, con, first.txid, second


def test_two_captures_second_killed_vector_recall_serves_the_first_labelled_and_text_finds_the_second(tmp_path):
    st, con, first, second = _first_then_killed_second(tmp_path)
    a = ArchiveStore(con, DIM)
    assert a.superseded_ids() == {_id(con, first)}               # the record route: the larger capture IS the session's record
    assert a.superseded_ids(route="vector") == {_id(con, second)}  # the vector route: a record with no vectors displaces nothing
    hits = a.search_archives(QVEC, k=5)
    assert [h["txid"] for h in hits] == [first] and hits[0]["newer_txid"] == second    # served, and says it is not the newest
    assert _fts(con, "numbat") == [second]                       # text search finds what only the second holds


def test_control_two_complete_captures_vector_recall_serves_the_second_unlabelled(tmp_path):
    st, con = _store(tmp_path)
    first = _archive(tmp_path, st, "user: ship the quokka migration on tuesday\n" * 30)
    second = _archive(tmp_path, st, SECOND)
    a = ArchiveStore(con, DIM)
    assert a.superseded_ids() == a.superseded_ids(route="vector") == {_id(con, first.txid)}
    hits = a.search_archives(QVEC, k=5)
    assert [h["txid"] for h in hits] == [second.txid] and hits[0]["newer_txid"] is None


def test_after_a_reindex_the_second_is_served_and_the_firsts_chunks_are_gone(tmp_path):
    from lbrain.archive.storage import reindex_chunks
    st, con, first, second = _first_then_killed_second(tmp_path)
    assert _counts(con, _id(con, first))[0] >= 1
    rep = reindex_chunks(ArchiveStore(con, DIM), _Embedder().embed)
    assert rep["chunked"] == 1 and rep["dropped_archives"] == 1 and rep["failed"] == 0
    assert _counts(con, _id(con, first)) == (0, 0)               # dropped only AFTER the second had its own
    n, v = _counts(con, _id(con, second)); assert n >= 1 and n == v
    hits = ArchiveStore(con, DIM).search_archives(QVEC, k=5)
    assert [h["txid"] for h in hits] == [second] and hits[0]["newer_txid"] is None


def test_a_reindex_with_no_embedder_leaves_the_firsts_chunks(tmp_path):
    from lbrain.archive.storage import reindex_chunks
    st, con, first, second = _first_then_killed_second(tmp_path)
    before = _counts(con, _id(con, first))
    rep = reindex_chunks(ArchiveStore(con, DIM), None)
    assert rep["skipped_no_embedder"] == 1 and rep["dropped_archives"] == 0 and rep["dropped_chunks"] == 0
    assert _counts(con, _id(con, first)) == before and before[0] >= 1
    hits = ArchiveStore(con, DIM).search_archives(QVEC, k=5)
    assert [h["txid"] for h in hits] == [first] and hits[0]["newer_txid"] == second


def test_a_reindex_whose_embedder_fails_drops_nothing(tmp_path):
    from lbrain.archive.storage import reindex_chunks
    st, con, first, second = _first_then_killed_second(tmp_path)
    before = _counts(con, _id(con, first))
    def bad(texts): raise RuntimeError("model unavailable")
    rep = reindex_chunks(ArchiveStore(con, DIM), bad)
    assert rep["failed"] == 1 and rep["chunked"] == 0 and rep["dropped_archives"] == 0
    assert _counts(con, _id(con, first)) == before and _counts(con, _id(con, second)) == (0, 0)


def test_a_reindex_still_drops_the_chunks_of_a_shredded_archive_with_no_embedder(tmp_path):
    """The privacy half needs no embedder. (A shred already removes them; this is the reindex's own guarantee, shown
    on chunk rows put back by hand.)"""
    from lbrain.archive.storage import reindex_chunks
    st, con = _store(tmp_path)
    res = _archive(tmp_path, st, "user: ship the quokka migration on tuesday\n" * 30)
    aid = _id(con, res.txid)
    con.execute("UPDATE archives SET shredded = 1 WHERE archive_id = ?", (aid,)); con.commit()
    assert _counts(con, aid)[0] >= 1
    rep = reindex_chunks(ArchiveStore(con, DIM), None)
    assert rep["dropped_archives"] == 1 and _counts(con, aid) == (0, 0)


def test_an_error_that_is_not_a_storage_error_in_an_index_write_is_rolled_back_whole_and_reported(tmp_path, two_chunks):
    """_optional catches Exception, not only sqlite3.Error: a ValueError from the chunk writer after its first insert
    must not commit that insert, and must not be reported as a complete capture."""
    st, con = _store(tmp_path)
    a = _archiver(tmp_path, st, _Embedder())
    real = a.astore.write_archive_chunks
    def half(txid, chunks, blobs):
        real(txid, chunks[:1], blobs[:1])
        raise ValueError("not a storage error")
    a.astore.write_archive_chunks = half
    res = _archive(tmp_path, st, _two_chunk_text(), archiver=a)
    assert _counts(con, _id(con, res.txid)) == (0, 0)
    assert res.chunk_vectors == 0 and "chunk vectors: it failed (ValueError)" in res.degraded and res.whole_vector is True
    other = sqlite3.connect(tmp_path / "brain.db")
    has = other.execute("SELECT 1 FROM sqlite_master WHERE name = 'archive_chunks'").fetchone()
    assert not has or other.execute("SELECT COUNT(*) FROM archive_chunks").fetchone()[0] == 0
    other.close()


def test_the_record_is_visible_before_its_vectors_and_the_vectors_are_one_transaction(tmp_path):
    """At the moment the chunks are being written another connection already sees the record (committed first), and
    sees it WITHOUT a vector: the whole vector, written just before in the same transaction, is not visible alone."""
    st, con = _store(tmp_path)
    seen = []
    a = _archiver(tmp_path, st, _Embedder())
    real = a.astore.write_archive_chunks
    def spy(txid, chunks, blobs):
        other = sqlite3.connect(tmp_path / "brain.db")
        seen.append(other.execute("SELECT COUNT(*), SUM(embedded) FROM archives").fetchone()); other.close()
        return real(txid, chunks, blobs)
    a.astore.write_archive_chunks = spy
    _archive(tmp_path, st, "user: ship the quokka migration on tuesday\n" * 30, archiver=a)
    assert seen == [(1, 0)]
    assert _rows(con)[0][2] == 1 and _rows(con)[0][3] >= 1       # and afterwards all of it is


def test_an_embedder_that_fails_ordinarily_still_captures_as_before(tmp_path):
    """Embedding stays best-effort for ordinary errors: the snapshot is still stored and text-searchable."""
    st, con = _store(tmp_path)
    class _Bad(_Embedder):
        def embed_one(self, text): raise RuntimeError("model unavailable")
        def embed(self, texts): raise RuntimeError("model unavailable")
    a = _archiver(tmp_path, st, _Bad())
    a.archive(b"user: ship the quokka migration on tuesday\n" * 30, title="sess-1", passphrase="p" * 16, force_extractive=True)
    assert len(_rows(con)) == 1 and _rows(con)[0][2:] == (0, 0)
    assert con.execute("SELECT COUNT(*) FROM fts_archives WHERE fts_archives MATCH 'quokka'").fetchone()[0] == 1


# ---- version 2 (CVO 2026-12-06): a failure INSIDE the storage writes -------------------------------------------------

def _two_chunk_text(n=1):
    return ("user: ship the quokka migration on tuesday and tell the wombat team\n" * 60) * n     # > one 1,800-char chunk


def _counts(con, archive_id):
    rows = con.execute("SELECT rowid FROM archive_chunks WHERE archive_id = ?", (archive_id,)).fetchall() \
        if con.execute("SELECT 1 FROM sqlite_master WHERE name = 'archive_chunks'").fetchone() else []
    vecs = sum(con.execute("SELECT COUNT(*) FROM vec_archive_chunks WHERE rowid = ?", (r[0],)).fetchone()[0] for r in rows)
    return len(rows), vecs


class _BadSecondChunk(_Embedder):
    """A valid first chunk vector and a malformed second one: the vector table refuses the second insert."""
    def embed(self, texts):
        out = [self._v() for _ in texts]
        if len(out) > 1: out[1] = b"not-a-vector"
        return out


@pytest.fixture
def two_chunks(monkeypatch):
    """The extractive snapshot of a short test session is one chunk. Force two, so a prefix of them is possible."""
    from lbrain.archive import storage
    monkeypatch.setattr(storage, "chunk_snapshot", lambda text, **kw: [text[: len(text) // 2], text[len(text) // 2:]] if text.strip() else [])


def test_a_storage_error_in_the_chunk_writes_never_commits_a_prefix_of_them(tmp_path, two_chunks):
    st, con = _store(tmp_path)
    first = _archive(tmp_path, st, _two_chunk_text())
    a = _archiver(tmp_path, st, _BadSecondChunk())
    res = _archive(tmp_path, st, _two_chunk_text(2), archiver=a)                 # the same session, grown
    new_id = con.execute("SELECT archive_id FROM archives WHERE txid = ?", (res.txid,)).fetchone()[0]
    assert _counts(con, new_id) == (0, 0)                                        # not "2 chunk rows, 1 vector"
    assert first.degraded == "" and first.whole_vector is True and first.chunk_vectors == 2
    assert res.chunk_vectors == 0 and "chunk vectors: storage refused it" in res.degraded
    assert res.whole_vector is True                                              # the other optional write stood
    old_id = con.execute("SELECT archive_id FROM archives WHERE txid = ?", (first.txid,)).fetchone()[0]
    rows, vecs = _counts(con, old_id)
    assert (rows, vecs) == (2, 2)                                                # the earlier capture is untouched


def test_a_kill_during_the_chunk_writes_keeps_the_record_and_rolls_the_index_writes_back_whole(tmp_path, two_chunks):
    st, con = _store(tmp_path)
    first = _archive(tmp_path, st, _two_chunk_text())
    a = _archiver(tmp_path, st, _Embedder())
    real = a.astore.write_archive_chunks
    def die(txid, chunks, blobs):
        real(txid, chunks[:1], blobs[:1])
        raise SystemExit("killed while writing chunks")
    a.astore.write_archive_chunks = die
    with pytest.raises(SystemExit):
        _archive(tmp_path, st, _two_chunk_text(2), archiver=a)
    other = sqlite3.connect(tmp_path / "brain.db")
    assert other.execute("SELECT COUNT(*) FROM archives").fetchone()[0] == 2          # the record stands
    new_id, emb = other.execute("SELECT archive_id, embedded FROM archives ORDER BY archive_id DESC LIMIT 1").fetchone()
    other.close()
    assert emb == 0 and _counts(con, new_id) == (0, 0)                                # no vector alone, no chunk prefix
    store = ArchiveStore(con, DIM)
    assert store.superseded_ids(route="vector") == {new_id}                           # vector recall still serves the first
    assert [h["txid"] for h in store.search_archives(QVEC, k=5)] == [first.txid]


def test_an_ordinary_embedder_failure_is_reported_as_degraded_not_as_complete(tmp_path, two_chunks):
    st, con = _store(tmp_path)
    class _Bad(_Embedder):
        def embed_one(self, text): raise RuntimeError("model unavailable")
        def embed(self, texts): raise RuntimeError("model unavailable")
    res = _archive(tmp_path, st, _two_chunk_text(), archiver=_archiver(tmp_path, st, _Bad()))
    assert res.whole_vector is False and res.chunk_vectors == 0
    assert "whole vector: the embedder failed" in res.degraded and "chunk vectors: the embedder failed" in res.degraded


def test_no_embedder_configured_is_not_called_degraded(tmp_path):
    st, con = _store(tmp_path)
    res = _archive(tmp_path, st, _two_chunk_text(), archiver=_archiver(tmp_path, st, None))
    assert res.degraded == "" and res.whole_vector is False and res.chunk_vectors == 0


# ---- the capture COMMAND says so, even under --quiet -----------------------------------------------------------------

def test_the_capture_command_prints_the_degraded_line_under_quiet(tmp_path, monkeypatch):
    from click.testing import CliRunner
    from lbrain import config as config_mod
    from lbrain.archive import cli as acli

    home = config_mod.CONFIG_DIR
    (home / "config.toml").write_text(f'db_path = "{home}/brain.db"\nembedding_provider = "local"\nembedding_dim = {DIM}\n')
    monkeypatch.setenv("LBRAIN_ARCHIVE_PASSPHRASE", "captured-test-pass")

    class _Bad(_Embedder):
        def embed_one(self, text): raise RuntimeError("model unavailable")
        def embed(self, texts): raise RuntimeError("model unavailable")
    monkeypatch.setattr(acli, "make_embedder", lambda cfg: _Bad())
    t = tmp_path / "t.jsonl"
    t.write_text('{"type":"user","timestamp":"2026-11-18T09:00:01Z","message":{"content":"ship the quokka migration on tuesday"}}\n' * 20)
    try:
        r = CliRunner(mix_stderr=False).invoke(acli.capture, ["--from-file", str(t), "--session-id", "sess-cli-1", "--quiet"])
        err = r.stderr
    except TypeError:                                             # a click without mix_stderr: stderr is in output
        r = CliRunner().invoke(acli.capture, ["--from-file", str(t), "--session-id", "sess-cli-1", "--quiet"])
        err = r.output
    assert r.exit_code == 0, r.output
    assert "captured WITHOUT all of its vectors" in err and "the embedder failed" in err
    assert "✓ captured sess-cli-1" in r.output and "LBRAIN-TXID " in r.output      # the machine line is still last and intact
    assert r.output.strip().splitlines()[-1].startswith("LBRAIN-TXID ")


# ---- round 4 (CSO 2026-12-06T22:26Z): on a home with no epochs nothing runs a reindex, so a capture completes ----------
def _other(tmp_path, st, embedder):
    a = _archiver(tmp_path, st, embedder)
    a.archive(b"user: an unrelated session about the bilby audit\n" * 30, title="sess-2", passphrase="p" * 16,
              extra_tags={"LBrain-SessionId": "sess-2"}, skip_if_exists=True, force_extractive=True)
    return a


def test_a_cut_off_sole_capture_gets_its_vectors_at_the_next_capture_of_any_session(tmp_path):
    st, con = _store(tmp_path)
    with pytest.raises(SystemExit):
        _archive(tmp_path, st, "user: ship the quokka migration on tuesday\n" * 30, die=True)
    con.rollback()
    first = con.execute("SELECT txid FROM archives").fetchone()[0]
    a = _other(tmp_path, st, _Embedder())
    rep = a.complete_pending()
    assert rep == {"completed": 1, "failed": 0, "pending": 0}
    n, v = _counts(con, _id(con, first)); assert n >= 1 and n == v
    assert first in [h["txid"] for h in ArchiveStore(con, DIM).search_archives(QVEC, k=5)]     # vector recall finds it now


def test_control_without_the_completing_step_vector_recall_never_finds_it(tmp_path):
    st, con = _store(tmp_path)
    with pytest.raises(SystemExit):
        _archive(tmp_path, st, "user: ship the quokka migration on tuesday\n" * 30, die=True)
    con.rollback()
    first = con.execute("SELECT txid FROM archives").fetchone()[0]
    _other(tmp_path, st, _Embedder())                            # another session captured, no completing step
    assert _counts(con, _id(con, first)) == (0, 0)
    assert first not in [h["txid"] for h in ArchiveStore(con, DIM).search_archives(QVEC, k=5)]


def test_completing_is_bounded_newest_first_and_a_failure_is_counted_not_raised(tmp_path):
    st, con = _store(tmp_path)
    a = _archiver(tmp_path, st, None)                            # five sessions captured with no embedder
    for i in range(5):
        a.archive((f"user: session {i} about the wallaby ledger\n" * 30).encode(), title=f"s{i}", passphrase="p" * 16,
                  extra_tags={"LBrain-SessionId": f"s{i}"}, force_extractive=True)
    import lbrain.archive.storage as _st
    real, calls = _st.chunk_snapshot, []
    _st.chunk_snapshot = lambda *a_, **k_: calls.append(1) or real(*a_, **k_)
    try:                                                         # no embedder: counted WITHOUT chunking, and said so
        assert a.complete_pending() == {"completed": 0, "failed": 0, "pending": 5, "no_embedder": True}
    finally:
        _st.chunk_snapshot = real
    assert calls == []
    b = _archiver(tmp_path, st, _Embedder())
    assert b.complete_pending(limit=3) == {"completed": 3, "failed": 0, "pending": 2}
    done = [r["title"] for r in con.execute("SELECT title FROM archives WHERE embedded = 1 ORDER BY created")]
    assert done == ["s2", "s3", "s4"]                            # the newest three
    class _Bad(_Embedder):
        def embed(self, texts): raise RuntimeError("model unavailable")
    c = _archiver(tmp_path, st, _Bad())
    assert c.complete_pending() == {"completed": 0, "failed": 2, "pending": 2}
    assert con.execute("SELECT COUNT(*) FROM archives WHERE embedded = 1").fetchone()[0] == 3   # no whole vector written alone


def test_completing_gives_chunks_to_a_record_that_has_only_its_whole_vector(tmp_path):
    st, con = _store(tmp_path)
    class _NoChunks(_Embedder):
        def embed(self, texts): raise RuntimeError("model unavailable")
    res = _archive(tmp_path, st, "user: ship the quokka migration on tuesday\n" * 30, archiver=_archiver(tmp_path, st, _NoChunks()))
    assert res.whole_vector is True and res.chunk_vectors == 0
    assert _archiver(tmp_path, st, _Embedder()).complete_pending() == {"completed": 1, "failed": 0, "pending": 0}
    n, v = _counts(con, _id(con, res.txid)); assert n >= 1 and n == v


def test_completing_never_touches_a_superseded_or_shredded_record(tmp_path):
    st, con, first, second = _first_then_killed_second(tmp_path)
    con.execute("UPDATE archives SET shredded = 1 WHERE txid = ?", (second,)); con.commit()
    assert _archiver(tmp_path, st, _Embedder()).complete_pending()["completed"] == 0
    assert _counts(con, _id(con, second)) == (0, 0)


def test_the_capture_command_runs_the_completing_step_and_its_words_name_real_commands():
    import inspect
    from lbrain.archive import cli, mcp
    src = inspect.getsource(cli) + inspect.getsource(mcp)
    assert "complete_pending()" in inspect.getsource(cli.capture.callback)
    assert "text-searchable" not in src and "text search finds" not in src
    for cmd in ("archives", "retrieve", "recall", "capture"):    # every command the new words name exists
        assert any(getattr(c, "name", "") == cmd for c in vars(cli).values()), cmd
