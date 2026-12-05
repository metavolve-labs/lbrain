"""A READ of the archive index must not change the database.

ArchiveStore ran its CREATE TABLE / CREATE VIRTUAL TABLE script in __init__, so `lbrain archives`, an archive
recall and the MCP recall tool each wrote schema into a brain that had never archived anything. A read that
finds no archive tables answers "nothing archived"; only a write path creates them."""
import sqlite3

import pytest

from lbrain.store import Store
from lbrain.archive.storage import ArchiveStore


def _schema(db: sqlite3.Connection) -> list:
    return sorted((r[0], r[1]) for r in db.execute("SELECT type, name FROM sqlite_master"))


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("LBRAIN_CREATE_HOME", "1")
    s = Store(tmp_path / "home" / "brain.db", embedding_dim=8)
    yield s
    s.close()


def test_a_read_only_archive_store_leaves_the_schema_alone(store):
    before = _schema(store.db)
    a = ArchiveStore(store.db, store.embedding_dim, write=False)
    assert a.list_archives() == []
    assert a.list_archives(namespace="x") == []
    assert a.search_archives(b"\x00" * 32, k=3) == []
    assert _schema(store.db) == before


def test_the_default_still_creates_the_tables_for_writers(store):
    ArchiveStore(store.db, store.embedding_dim)
    names = {n for _, n in _schema(store.db)}
    assert {"archives", "fts_archives"} <= names


def test_a_read_only_store_reads_what_a_writer_stored(store):
    w = ArchiveStore(store.db, store.embedding_dim)
    w.insert_archive(txid="t1", namespace="n", title="T", snapshot="hello", tags="", n_bytes=5, created=1.0, transport="local")
    store.db.commit()
    r = ArchiveStore(store.db, store.embedding_dim, write=False)
    assert [row["txid"] for row in r.list_archives()] == ["t1"]
