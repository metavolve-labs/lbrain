"""Resolve a staged capture's exact receipt against a reader-pinned epoch."""
import json
import re
import sqlite3


def _object(path):
    if path.is_symlink():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def lookup(db, home, session, at, sha256):
    """Never substitute a semantic neighbour, a short prefix or a prior cut."""
    if not session or not re.fullmatch(r"[0-9a-f]{64}", sha256):
        return None
    if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", at):
        return None
    staging = home / "capture-staging"
    if staging.is_symlink():
        return None
    txids = set()
    for path in staging.glob("*.meta.json"):
        meta = _object(path)
        if (meta.get("session_id"), meta.get("captured_at"), meta.get("sha256")) != (session, at, sha256):
            continue
        receipt = _object(path.with_name(path.name[:-len(".meta.json")] + ".swept.json"))
        txid = receipt.get("txid")
        if not isinstance(txid, str) or not txid:
            return None
        txids.add(txid)
    if len(txids) != 1:
        return None
    txid = txids.pop()
    try:
        row = db.execute("SELECT snapshot FROM archives WHERE txid=? AND source_hash=? AND shredded=0",
                         (txid, sha256)).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table: archives" in str(exc):
            return None
        raise
    if not row or not isinstance(row[0], str) or not row[0].strip():
        return None
    return dict(schema="capture-v1", session_id=session, captured_at=at,
                sha256=sha256, txid=txid, snapshot=row[0])


def render(record):
    """The first line identifies the returned snapshot even when the client clips its tail."""
    import hashlib

    meta = record.copy()
    body = meta.pop("snapshot")
    meta.update(snapshot_chars=len(body),
                snapshot_sha256=hashlib.sha256(body.encode("utf-8")).hexdigest())
    return "LBRAIN-CAPTURE " + json.dumps(meta, sort_keys=True) + "\n" + body
