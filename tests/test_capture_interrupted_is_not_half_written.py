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


def test_a_capture_killed_while_embedding_leaves_no_row_and_does_not_displace_the_complete_one(tmp_path):
    st, con = _store(tmp_path)
    _archive(tmp_path, st, "user: ship the quokka migration on tuesday\n" * 30)
    before = _rows(con)
    with pytest.raises(SystemExit):
        _archive(tmp_path, st, "user: ship the quokka migration on tuesday\n" * 60, die=True)   # the same session, grown
    con.rollback()                                               # what a dead process leaves: nothing uncommitted
    assert _rows(con) == before                                  # no half-written second row
    assert ArchiveStore(con, DIM).superseded_ids() == set()      # the complete capture is still the one served


def test_the_row_its_vector_and_its_chunks_are_one_transaction(tmp_path):
    """Even with the vectors computed first, a death between the three writes must not show a partial record to
    another connection: nothing is visible until all three are in."""
    st, con = _store(tmp_path)
    seen = []
    a = _archiver(tmp_path, st, _Embedder())
    real = a.astore.write_archive_chunks
    def spy(txid, chunks, blobs):
        other = sqlite3.connect(tmp_path / "brain.db")
        seen.append(other.execute("SELECT COUNT(*) FROM archives").fetchone()[0]); other.close()
        return real(txid, chunks, blobs)
    a.astore.write_archive_chunks = spy
    _archive(tmp_path, st, "user: ship the quokka migration on tuesday\n" * 30, archiver=a)
    assert seen == [0]                                           # at the moment chunks are written, no row is visible yet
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
