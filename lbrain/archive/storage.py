"""Archive storage layer — the Tier-2 tables and their queries.

Lives in the optional archive subpackage, not core ``store.py``: the core retrieval
engine has no knowledge of archives. ``ArchiveStore`` is a thin behavior wrapper over
the core Store's *existing* sqlite connection (one writer, one WAL), and creates its
own tables lazily the first time the archive layer is used.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3

# Card-catalog mirror of permanent encrypted episodic records, plus its own vec/FTS.
# Siloed from the main retrieval path; reached only via deep-recall.
_ARCHIVE_SCHEMA = """
CREATE TABLE IF NOT EXISTS archives (
    archive_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    txid          TEXT NOT NULL UNIQUE,
    snapshot_txid TEXT NOT NULL DEFAULT '',
    namespace     TEXT NOT NULL DEFAULT 'private',
    title         TEXT NOT NULL DEFAULT '',
    snapshot      TEXT NOT NULL DEFAULT '',
    tags          TEXT NOT NULL DEFAULT '{}',
    n_bytes       INTEGER NOT NULL DEFAULT 0,
    created       REAL NOT NULL DEFAULT 0,
    transport     TEXT NOT NULL DEFAULT 'local',
    source_hash   TEXT NOT NULL DEFAULT '',
    kind          TEXT NOT NULL DEFAULT 'full',
    prev_txid     TEXT NOT NULL DEFAULT '',
    result_hash   TEXT NOT NULL DEFAULT '',
    shredded      INTEGER NOT NULL DEFAULT 0,
    embedded      INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_archives_source ON archives(source_hash);
"""


# A session capture is an anchor (the whole session) or a delta (the bytes appended since the link before it). Any other
# row is "full": one whole capture that belongs to no chain.
CHAIN_KINDS = ("anchor", "delta")
_CHAIN_DEFAULTS = {"kind": "full", "prev_txid": "", "result_hash": "", "total_bytes": 0}


def _with_chain_fields(row) -> dict | None:
    """The row as a dict with the chain columns present: an index written before chains existed does not have them."""
    if row is None:
        return None
    out = {**_CHAIN_DEFAULTS, **dict(row)}
    out["kind"] = out["kind"] or "full"
    return out


def _served_chain(links: list) -> list:
    """The links of one session's served chain, head first: of the chains it has, the one whose anchor is newest."""
    by_txid = {r["txid"]: r for r in links}
    pointed = {r["prev_txid"] for r in links if r["prev_txid"]}
    paths = []
    for head in [r for r in links if r["txid"] not in pointed] or links[-1:]:
        path, seen, cur = [], set(), head
        while cur is not None and cur["txid"] not in seen:
            seen.add(cur["txid"]); path.append(cur)
            cur = by_txid.get(cur["prev_txid"]) if cur["prev_txid"] else None
        paths.append(path)
    return max(paths, key=lambda p: (p[-1]["created"], p[-1]["archive_id"], p[0]["created"], p[0]["archive_id"]))


def whole_size(row) -> int:
    """Bytes of the whole session a record stands for (a delta's ``n_bytes`` is only its own fragment)."""
    return int(row["total_bytes"] or row["n_bytes"] or 0)


def _serving_order(rows: list) -> list:
    """One session's records, the one to serve first and then what stands in for it when it has no vectors.

    Whole captures alone: the largest first, since a transcript only grows. With a chain: its head, then the links
    behind it. A whole capture goes before the chain only when it was written AFTER the chain head and is LARGER than
    the session that head rebuilds to (an engine without chains wrote it, or it was archived by hand); a chain that
    later grows past it is served again. Every other whole capture stands behind the chain."""
    def by_size(r):
        return whole_size(r), r["created"], r["archive_id"]

    whole = sorted((r for r in rows if (r["kind"] or "full") not in CHAIN_KINDS), key=by_size, reverse=True)
    links = [r for r in rows if (r["kind"] or "full") in CHAIN_KINDS]
    if not links:
        return whole
    path = _served_chain(links); head = path[0]
    newer = [r for r in whole if whole_size(r) > whole_size(head)
             and (r["created"], r["archive_id"]) > (head["created"], head["archive_id"])]
    first = {r["archive_id"] for r in newer}
    return newer + path + [r for r in whole if r["archive_id"] not in first]


class ArchiveStore:
    """Tier-2 archive tables + queries over a shared sqlite connection."""

    def __init__(self, db: sqlite3.Connection, embedding_dim: int = 1536, write: bool = True):
        """``write=False`` is the READ surface (listing, recall): it creates nothing. A brain that never archived
        has no archive tables, and a read of it answers "nothing archived" instead of writing schema into it."""
        self.db = db
        self.embedding_dim = embedding_dim
        if write:
            self.ensure_schema()

    def has_archive_tables(self) -> bool:
        return self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='archives'").fetchone() is not None

    def ensure_schema(self) -> None:
        self.db.executescript(_ARCHIVE_SCHEMA)
        # Idempotent migration for DBs created before source_hash existed.
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(archives)")}
        if cols and "source_hash" not in cols:
            self.db.execute("ALTER TABLE archives ADD COLUMN source_hash TEXT NOT NULL DEFAULT ''")
            self.db.execute("CREATE INDEX IF NOT EXISTS idx_archives_source ON archives(source_hash)")
        # Chain columns: pre-chain rows default
        # to kind='full' and stay readable with no conversion (see migration note).
        for col in ("kind", "prev_txid", "result_hash"):
            if cols and col not in cols:
                try:
                    self.db.execute(f"ALTER TABLE archives ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
                    if col == "kind":
                        self.db.execute("UPDATE archives SET kind = 'full' WHERE kind = ''")
                except Exception as e:
                    if "readonly" not in str(e) and "read-only" not in str(e):
                        raise
                    # read-only publish (epoch home): the build migrates staging instead
        if cols and "total_bytes" not in cols:
            # On an epoch-managed home the published brain is opened read-only;
            # a migration there must not fail the open. The
            # epoch build's staging candidate is writable and is where this
            # runs; a published table already carries the columns from there.
            try:
                self.db.execute("ALTER TABLE archives ADD COLUMN total_bytes INTEGER NOT NULL DEFAULT 0")
            except Exception as e:
                if "readonly" not in str(e) and "read-only" not in str(e):
                    raise
        self.db.execute(
            f"CREATE VIRTUAL TABLE IF NOT EXISTS vec_archives USING vec0(embedding float[{self.embedding_dim}])"
        )
        self.db.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS fts_archives USING fts5("
            "snapshot, title UNINDEXED, txid UNINDEXED, tokenize='porter unicode61')"
        )
        self.db.commit()

    def remote_copy(self, source_hash: str):
        """The live record of this exact content stored whole somewhere other than this machine, or None."""
        return self.db.execute(
            "SELECT * FROM archives WHERE source_hash = ? AND shredded = 0 AND transport != 'local' "
            "AND COALESCE(kind, 'full') != 'delta' LIMIT 1", (source_hash,)).fetchone()

    def get_archive_by_source(self, source_hash: str):
        """Find a live (non-shredded) archive by the stable hash of its PLAINTEXT
        content. Ciphertext is non-deterministic (random DEK/nonce per encrypt), so
        idempotent capture must dedup on the source hash, not the txid."""
        if not source_hash:
            return None
        return self.db.execute(
            "SELECT * FROM archives WHERE source_hash = ? AND shredded = 0 LIMIT 1",
            (source_hash,),
        ).fetchone()

    # ---- one capture, one transaction (2026-12-06) -----------------------------------------------------------
    # A capture writes a row, its whole-snapshot vector and its chunk vectors. Each used to commit by itself, so a
    # process that died between them left a row with no vector and no chunks, and the supersession rule (largest
    # snapshot of a session wins) then served that half-written row instead of the complete earlier one.
    _in_batch = False

    def _commit(self) -> None:
        if not self._in_batch:
            self.db.commit()

    @contextlib.contextmanager
    def batch(self):
        """Hold insert_archive / write_archive_embedding / write_archive_chunks in ONE transaction: all of it commits
        at the end, or none of it does."""
        self._in_batch = True
        try:
            # An explicit BEGIN: without it a SAVEPOINT opened first would itself start the transaction, and releasing
            # it would COMMIT, so the first optional write would be visible before the rest (measured 2026-12-06).
            if not self.db.in_transaction:
                self.db.execute("BEGIN")
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        finally:
            self._in_batch = False

    def insert_archive(self, *, txid, namespace, title, snapshot, tags, n_bytes,
                       created, transport, snapshot_txid="", source_hash="",
                       kind="full", prev_txid="", result_hash="", total_bytes=0) -> int:
        """Mirror a permanent archive's snapshot into the index (the card-catalog
        entry). Idempotent on txid — re-archiving identical content updates in place."""
        cur = self.db.execute(
            "INSERT INTO archives (txid, snapshot_txid, namespace, title, snapshot, tags, "
            "n_bytes, created, transport, source_hash, kind, prev_txid, result_hash, total_bytes) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(txid) DO UPDATE SET snapshot=excluded.snapshot, title=excluded.title, "
            "tags=excluded.tags, namespace=excluded.namespace, snapshot_txid=excluded.snapshot_txid, "
            "source_hash=excluded.source_hash, kind=excluded.kind, prev_txid=excluded.prev_txid, "
            "result_hash=excluded.result_hash, total_bytes=excluded.total_bytes, shredded=0, embedded=0",
            (txid, snapshot_txid, namespace, title, snapshot,
             json.dumps(tags), n_bytes, created, transport, source_hash,
             kind, prev_txid, result_hash, total_bytes),
        )
        # Refresh the FTS row for this txid.
        self.db.execute("DELETE FROM fts_archives WHERE txid = ?", (txid,))
        self.db.execute(
            "INSERT INTO fts_archives (rowid, snapshot, title, txid) VALUES "
            "((SELECT archive_id FROM archives WHERE txid = ?), ?, ?, ?)",
            (txid, snapshot, title, txid),
        )
        self._commit()
        return cur.lastrowid or self.db.execute(
            "SELECT archive_id FROM archives WHERE txid = ?", (txid,)
        ).fetchone()["archive_id"]

    def write_archive_embedding(self, txid: str, blob: bytes) -> None:
        row = self.db.execute(
            "SELECT archive_id FROM archives WHERE txid = ?", (txid,)
        ).fetchone()
        if not row:
            return
        aid = row["archive_id"]
        self.db.execute("DELETE FROM vec_archives WHERE rowid = ?", (aid,))
        self.db.execute("INSERT INTO vec_archives (rowid, embedding) VALUES (?, ?)", (aid, blob))
        self.db.execute("UPDATE archives SET embedded = 1 WHERE archive_id = ?", (aid,))
        self._commit()

    def superseded_ids(self, route: str = "record") -> set[int]:
        """Archive rows superseded by a NEWER snapshot of the same session, not shredded, same namespace.

        A session is captured whole at every SessionEnd and boundary, so one session becomes many archives
        (measured on a live home: 104 archives were 8 sessions). A transcript only grows, so the largest snapshot
        of a title (the session id) is its newest; every smaller one is superseded. NON-DESTRUCTIVE: superseded
        rows stay in the table and stay retrievable by txid; recall just stops serving them. Shredding them is a
        separate, explicit decision. Ties in size keep the most recently created row.

        ``route`` (2026-12-06): supersession is per route. ``"record"`` is the rule above, for listing and text
        search: the largest capture is the session's record whether or not it has vectors. ``"vector"`` is for vector
        recall and for dropping derived chunks: a capture with NO vector and NO chunks (its embedding was cut off, or
        no embedder was there) cannot displace one that has them, so the keeper is the largest INDEXED capture of the
        session; when none is indexed it is the largest, as on the record route.

        Chain records (kind anchor/delta) are not ordered by size, because a delta is small by design. A session that
        has a chain is served by its chain HEAD: the last link of the chain whose anchor is newest. Every other row of
        that session (older anchors, links behind the head, whole captures) is superseded FOR SERVING ONLY; chain
        retrieval still walks them by txid. The one exception, a newer and larger whole capture, is in _serving_order. The vector route applies the same guard as above: when
        the head has no vectors, the newest indexed link behind it is served, else the largest indexed whole capture."""
        if route not in ("record", "vector"):
            raise ValueError(f"superseded_ids: route is 'record' or 'vector', not {route!r}")
        return ArchiveStore._supersession(self, route)[0]   # by class: read paths pass a bare namespace holding .db

    def _supersession(self, route: str) -> tuple[set[int], dict[int, int]]:
        """(superseded ids, {vector keeper id: record keeper id} for each session whose vector keeper is NOT its newest
        capture). The second is empty on the record route."""
        # A published index written before chains existed is read as it is: it has no kind or prev_txid to select.
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(archives)")}
        chain_cols = "kind, prev_txid" if {"kind", "prev_txid"} <= cols else "'full' AS kind, '' AS prev_txid"
        chain_cols += ", total_bytes" if "total_bytes" in cols else ", 0 AS total_bytes"
        rows = self.db.execute(
            f"SELECT archive_id, txid, title, namespace, n_bytes, created, embedded, {chain_cols} FROM archives "
            "WHERE shredded = 0 AND title != ''"
        ).fetchall()
        chunked = ArchiveStore.chunked_archive_ids(self) if route == "vector" else set()

        def indexed(r) -> bool:
            return bool(r["embedded"]) or r["archive_id"] in chunked

        sessions: dict[tuple[str, str], list] = {}
        for r in rows:
            sessions.setdefault((r["title"], r["namespace"]), []).append(r)
        record, vector = {}, {}
        for key, group in sessions.items():
            order = _serving_order(group)
            record[key] = order[0]["archive_id"]
            if route == "vector":
                near = next((r["archive_id"] for r in order if indexed(r)), None)
                if near is not None:
                    vector[key] = near
        keep, behind = set(), {}
        for key, newest in record.items():
            served = vector.get(key, newest)
            keep.add(served)
            if served != newest:
                behind[served] = newest
        return {r["archive_id"] for r in rows if r["archive_id"] not in keep}, behind

    # ---- chunked archive vectors (2026-10-17) ------------------------------------------------------------------
    # One vector per archive embeds only what the embedder reads of the snapshot: for a 512-token model that is the
    # OPENING of a multi-MB session, so deep recall could only ever match how a session began (measured on a live
    # home: three snapshots of one session tied at the same distance, previewing its first user line). Each snapshot
    # is also split into overlapping chunks, each with its own vector; recall takes an archive's best chunk.
    # The chunk tables are created ONLY on write paths: recall opens epoch databases immutable, and an older epoch
    # without these tables must keep serving (it falls back to the single vector).

    def _ensure_chunk_schema(self) -> None:
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS archive_chunks ("
            " chunk_id INTEGER PRIMARY KEY AUTOINCREMENT, archive_id INTEGER NOT NULL, ord INTEGER NOT NULL,"
            " text TEXT NOT NULL, UNIQUE(archive_id, ord))"
        )
        self.db.execute(
            f"CREATE VIRTUAL TABLE IF NOT EXISTS vec_archive_chunks USING vec0(embedding float[{self.embedding_dim}])"
        )

    def has_chunk_tables(self) -> bool:
        names = {r[0] for r in self.db.execute(
            "SELECT name FROM sqlite_master WHERE name IN ('archive_chunks', 'vec_archive_chunks')")}
        return names == {"archive_chunks", "vec_archive_chunks"}

    def chunked_archive_ids(self) -> set[int]:
        if not self.has_chunk_tables():
            return set()
        return {r[0] for r in self.db.execute("SELECT DISTINCT archive_id FROM archive_chunks")}

    def write_archive_chunks(self, txid: str, texts: list[str], blobs: list[bytes]) -> int:
        """Replace an archive's chunks (text + vector each). Returns the number written."""
        if len(texts) != len(blobs):
            raise ValueError(f"write_archive_chunks: {len(texts)} texts vs {len(blobs)} vectors")
        row = self.db.execute("SELECT archive_id FROM archives WHERE txid = ?", (txid,)).fetchone()
        if not row:
            return 0
        aid = row[0]
        self._ensure_chunk_schema()
        old = [r[0] for r in self.db.execute("SELECT chunk_id FROM archive_chunks WHERE archive_id = ?", (aid,))]
        for cid in old:
            self.db.execute("DELETE FROM vec_archive_chunks WHERE rowid = ?", (cid,))
        self.db.execute("DELETE FROM archive_chunks WHERE archive_id = ?", (aid,))
        for i, (t, b) in enumerate(zip(texts, blobs)):
            cur = self.db.execute("INSERT INTO archive_chunks (archive_id, ord, text) VALUES (?, ?, ?)", (aid, i, t))
            self.db.execute("INSERT INTO vec_archive_chunks (rowid, embedding) VALUES (?, ?)", (cur.lastrowid, b))
        self._commit()
        return len(texts)

    def search_archives(self, q_vec: bytes, k: int = 5, namespace: str | None = None,
                        include_superseded: bool = False) -> list:
        """Semantic recall over archive snapshots (the read surface of Tier-2).
        Shredded archives are excluded — the snapshot survives but the record is gone. Superseded snapshots (an
        older, smaller capture of a session that has a newer one) are excluded unless ``include_superseded``, so a
        session that was captured N times occupies one result, not N.
        Supersession here is the VECTOR route: a newer capture with no vectors does not hide an indexed one; the indexed
        one is returned with ``newer_txid`` set (None otherwise), so a caller can say it is not the newest.
        Each archive is scored by its BEST vector: the whole-snapshot vector, or any of its chunk vectors when it
        has them; the preview (``snapshot`` in the result) is the best-matching chunk's text when a chunk won."""
        if not self.has_archive_tables():
            return []
        skip, behind = (set(), {}) if include_superseded else self._supersession("vector")
        pool = max(k * 3, 15) + len(skip)
        best: dict[int, tuple[float, str | None]] = {}
        for r in self.db.execute(
            "SELECT v.rowid AS aid, vec_distance_cosine(v.embedding, ?) AS dist FROM vec_archives v "
            "WHERE v.embedding MATCH ? AND k = ? ORDER BY dist", (q_vec, q_vec, pool)
        ):
            best[r[0]] = min(best.get(r[0], (r[1], None)), (r[1], None), key=lambda x: x[0])
        if self.has_chunk_tables():
            chunk_pool = pool * 8
            for r in self.db.execute(
                "SELECT c.archive_id, vec_distance_cosine(v.embedding, ?) AS dist, c.text "
                "FROM vec_archive_chunks v JOIN archive_chunks c ON c.chunk_id = v.rowid "
                "WHERE v.embedding MATCH ? AND k = ? ORDER BY dist", (q_vec, q_vec, chunk_pool)
            ):
                if r[0] not in best or r[1] < best[r[0]][0]:
                    best[r[0]] = (r[1], r[2])
        out = []
        for aid, (dist, chunk_text) in sorted(best.items(), key=lambda kv: kv[1][0]):
            if aid in skip:
                continue
            a = self.db.execute(
                "SELECT archive_id, txid, title, snapshot, namespace, created, n_bytes, shredded, transport "
                "FROM archives WHERE archive_id = ?", (aid,)
            ).fetchone()
            if a is None or a["shredded"]:
                continue
            if namespace and a["namespace"] != namespace:
                continue
            row = dict(a)
            row["dist"] = dist
            if chunk_text is not None:
                row["snapshot"] = chunk_text
            # The session has a newer capture whose vectors are not written yet: this one is served in its place on
            # the vector route, and says so. ``newer_txid`` is the session's record (text search and listing serve it).
            row["newer_txid"] = None
            if aid in behind:
                n = self.db.execute("SELECT txid FROM archives WHERE archive_id = ?", (behind[aid],)).fetchone()
                row["newer_txid"] = n[0] if n else None
            out.append(row)
            if len(out) >= k:
                break
        return out

    def session_records(self, title: str, namespace: str) -> list:
        """Every live row of one session (chain links and whole captures), oldest first."""
        return [_with_chain_fields(r) for r in self.db.execute(
            "SELECT * FROM archives WHERE title = ? AND namespace = ? AND shredded = 0 "
            "ORDER BY created, archive_id", (title, namespace))]

    def served_record(self, title: str, namespace: str) -> dict | None:
        """The record this session is served from (the record route of ``superseded_ids``), or None."""
        rows = ArchiveStore.session_records(self, title, namespace)
        return _serving_order(rows)[0] if rows else None

    def load_bearing(self, txid: str) -> str:
        """Why this record must not be shredded alone ("" when it may be): a later link of its session needs it."""
        row = ArchiveStore.get_archive(self, txid)
        if row is None or not row["title"]:
            return ""
        later = [r for r in ArchiveStore.session_records(self, row["title"], row["namespace"]) if r["prev_txid"] == txid]
        if not later:
            return ""
        return (f"{txid} is the predecessor of {len(later)} later chain link(s); without it every later capture of the "
                "session becomes unreadable. To erase the session: lbrain shred --session \"<title>\". To erase links "
                "only, shred from the head backwards.")

    def get_archive(self, txid: str):
        return _with_chain_fields(self.db.execute("SELECT * FROM archives WHERE txid = ?", (txid,)).fetchone())

    def mark_archive_shredded(self, txid: str, purge_snapshot: bool = True) -> None:
        """Mark an archive crypto-shredded (its key has been destroyed).

        With ``purge_snapshot`` (the default — "hard" shred), also erase the local
        cleartext snapshot and its FTS + vector rows, so NOTHING readable about the
        record survives locally — only an audit stub (txid, title label, dates, the
        shredded flag). Otherwise ("soft" shred) the snapshot is kept for browsing
        while the on-chain payload is already unrecoverable (key gone)."""
        row = self.db.execute(
            "SELECT archive_id FROM archives WHERE txid = ?", (txid,)
        ).fetchone()
        if not row:
            return
        aid = row["archive_id"]
        self.db.execute("DELETE FROM vec_archives WHERE rowid = ?", (aid,))
        # chunk text and vectors are derived from the snapshot: ANY shred removes them (a hard shred promises nothing
        # readable survives locally; a soft shred is unsearchable like its whole-snapshot vector). CSO PR #83 D1.
        if self.has_chunk_tables():
            for (cid,) in self.db.execute("SELECT chunk_id FROM archive_chunks WHERE archive_id = ?", (aid,)).fetchall():
                self.db.execute("DELETE FROM vec_archive_chunks WHERE rowid = ?", (cid,))
            self.db.execute("DELETE FROM archive_chunks WHERE archive_id = ?", (aid,))
        if purge_snapshot:
            self.db.execute("DELETE FROM fts_archives WHERE rowid = ?", (aid,))
            self.db.execute(
                "UPDATE archives SET shredded = 1, embedded = 0, snapshot = '', tags = '{}' "
                "WHERE archive_id = ?",
                (aid,),
            )
        else:
            self.db.execute("UPDATE archives SET shredded = 1 WHERE archive_id = ?", (aid,))
        self.db.commit()

    def list_archives(self, namespace: str | None = None) -> list:
        if not self.has_archive_tables():
            return []
        if namespace:
            return self.db.execute(
                "SELECT txid, title, namespace, n_bytes, created, shredded, transport "
                "FROM archives WHERE namespace = ? ORDER BY created DESC", (namespace,)
            ).fetchall()
        return self.db.execute(
            "SELECT txid, title, namespace, n_bytes, created, shredded, transport "
            "FROM archives ORDER BY created DESC"
        ).fetchall()

    def listing_notes(self, rows, archive_dir=None) -> dict:
        """What a listing must say about each row so it does not overstate what is there (CSO, 2026-11-20: her
        listing still showed 109 snapshots whose payload files she had removed, each printed like a live one).
        Returns {txid: [labels]}. Two labels, both read-only facts:
          - "superseded": a larger (newer) snapshot of the same session exists; recall serves that one, not this.
          - "payload file gone": a local-transport row whose <archive_dir>/<txid>.bin is not on disk, so
            `retrieve` cannot return it. The row's indexed text, if any, is unaffected.
        Nothing is changed or removed: this is the non-destructive counterpart of `superseded_ids`."""
        from pathlib import Path
        sup_txids = set()
        sup = self.superseded_ids()
        if sup:
            q = "SELECT txid FROM archives WHERE archive_id IN (%s)" % ",".join("?" * len(sup))
            sup_txids = {r["txid"] for r in self.db.execute(q, tuple(sup)).fetchall()}
        out = {}
        for r in rows:
            labels = []
            if r["txid"] in sup_txids:
                labels.append("superseded")
            if archive_dir is not None and r["transport"] == "local" and not r["shredded"] \
                    and not (Path(archive_dir) / f"{r['txid']}.bin").exists():
                labels.append("payload file gone")
            out[r["txid"]] = labels
        return out

    def count_live(self) -> int:
        return self.db.execute(
            "SELECT COUNT(*) AS n FROM archives WHERE shredded = 0"
        ).fetchone()["n"]


def chunk_snapshot(text: str, size: int = 1800, overlap: int = 200) -> list[str]:
    """Deterministic overlapping windows over a snapshot. About 1,800 chars stays inside a 512-token embedder's reach.
    A chunk ENDS at the last newline in its second half, else the last space there (never mid-word when a boundary
    exists). The next chunk STARTS inside the overlap at a line start, else a word start (CSO 0419Z: a newline that
    is only the previous chunk's own terminator does not count), else exactly where the previous chunk ended."""
    text = text or ""
    if len(text) <= size:
        return [text] if text.strip() else []
    out, i = [], 0
    while i < len(text):
        end = min(i + size, len(text))
        if end < len(text):
            nl = text.rfind("\n", i + size // 2, end)
            if nl != -1:
                end = nl + 1                        # keep the newline: a chunk ends between lines
            else:
                sp = text.rfind(" ", i + size // 2, end)
                if sp != -1:
                    end = sp + 1                    # no line break: end between words
        piece = text[i:end]
        if piece.strip():
            out.append(piece)
        if end >= len(text):
            break
        lo = max(end - overlap, i + 1)
        nl2 = text.find("\n", lo, end - 1)         # a line start INSIDE the overlap (not the chunk's own terminator)
        if nl2 != -1:
            i = nl2 + 1
        else:
            sp2 = text.find(" ", lo, end - 1)
            i = sp2 + 1 if sp2 != -1 else end       # a word start, else no overlap rather than a mid-word start
    return out


def reindex_chunks(astore: "ArchiveStore", embed) -> dict:
    """Bring the chunk index to the minimal state: every SERVED archive (not shredded, the session's record) has chunk
    vectors; no shredded archive keeps any, and no archive superseded ON THE VECTOR ROUTE keeps any (chunks are
    derived index data, never the record: the snapshot and the ciphertext stay). ``embed`` is ``list[str] ->
    list[bytes]``, or None when no embedder is available.

    BUILD BEFORE DROP (2026-12-06): the served archives are chunked first, each one whole in its own transaction; only
    then are chunks dropped, and only from archives the vector route no longer serves. So an older capture keeps its
    chunks until the newer one has its own: with no embedder, or when a build fails, nothing a recall is being served
    from is dropped. Chunks of a shredded archive are dropped regardless (the privacy half needs no embedder).
    Returns counts."""
    served = {r[0]: r[1] for r in astore.db.execute(
        "SELECT archive_id, snapshot FROM archives WHERE shredded = 0")}
    for aid in astore.superseded_ids():
        served.pop(aid, None)
    have = astore.chunked_archive_ids()
    rep = {"served": len(served), "chunked": 0, "chunks": 0, "dropped_archives": 0, "dropped_chunks": 0,
           "skipped_no_embedder": 0, "failed": 0}

    def drop(aid):
        ids = [r[0] for r in astore.db.execute("SELECT chunk_id FROM archive_chunks WHERE archive_id = ?", (aid,))]
        for cid in ids:
            astore.db.execute("DELETE FROM vec_archive_chunks WHERE rowid = ?", (cid,))
        astore.db.execute("DELETE FROM archive_chunks WHERE archive_id = ?", (aid,))
        rep["dropped_archives"] += 1; rep["dropped_chunks"] += len(ids)

    # 1. build: every served archive that lacks chunks
    for aid, snap in sorted(served.items()):
        if aid in have:
            continue
        chunks = chunk_snapshot(snap)
        if not chunks:
            continue
        if embed is None:
            rep["skipped_no_embedder"] += 1
            continue
        txid = astore.db.execute("SELECT txid FROM archives WHERE archive_id = ?", (aid,)).fetchone()[0]
        try:
            vecs = embed(chunks)
            with astore.batch():
                rep["chunks"] += astore.write_archive_chunks(txid, chunks, vecs)
            rep["chunked"] += 1
        except Exception:
            rep["failed"] += 1                                    # this archive stays unchunked; what served before it stays
    # 2. drop: shredded leftovers always; superseded ones only where the vector route has moved on
    live = {r[0] for r in astore.db.execute("SELECT archive_id FROM archives WHERE shredded = 0")}
    gone = astore.superseded_ids(route="vector")
    for aid in sorted(astore.chunked_archive_ids()):
        if aid not in live or aid in gone:
            drop(aid)
    astore.db.commit()
    return rep
