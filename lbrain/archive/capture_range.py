"""Opt-in exact range, not a new preview, archive, embedding or decryption route.

The caller supplies an already authorized binary JSONL stream. Consume ONLY the
captured prefix. Never follow source_path or return any text on a hash mismatch.
Byte ranges include all original events; the output projects visible turns only.
"""
import hashlib
import json
from pathlib import Path

from .captured import _keep_out
from .exact_boundary import _object
from ..identity import redact_secrets
from ..index import is_excluded_path


_MAX_LINE = 16 * 1024 * 1024
_MAX_VISIBLE = 8 * 1024 * 1024


def _visible(row, codex, session):
    if codex:
        if row.get("type") != "response_item":
            return ""
        msg = row.get("payload")
        if not isinstance(msg, dict) or msg.get("type") != "message":
            return ""
        role = msg.get("role")
        allowed = ("input_text", "output_text", "text")
    else:
        role = row.get("type")
        if role not in ("user", "assistant"):
            return ""
        if row.get("sessionId") != session:
            raise ValueError("foreign session")
        if row.get("isCompactSummary") or row.get("isMeta") or row.get("isSidechain"):
            return ""
        msg = row.get("message")
        if not isinstance(msg, dict) or msg.get("role", role) != role:
            return ""
        allowed = ("text",)
    if role not in ("user", "assistant"):
        return ""
    blocks = msg.get("content")
    if not codex and isinstance(blocks, str):
        blocks = [{"type": "text", "text": blocks}]
    if not isinstance(blocks, list):
        return ""
    parts = []
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") not in allowed:
            continue
        text = block.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        if codex and text.strip().startswith(("# AGENTS.md instructions for ", "<environment_context>")):
            continue
        parts.append(text)
    return "## " + role + "\n" + "\n".join(parts) if parts else ""


def _project(stream, size, record, earlier):
    session = record["session_id"]
    total = hashlib.sha256()
    interval = hashlib.sha256()
    end = start = chars = 0
    codex = None
    turns = []
    while end < size:
        line = stream.readline(min(size-end, _MAX_LINE + 1))
        if not line or len(line) > _MAX_LINE or not line.endswith(b"\n"):
            return None
        end += len(line)
        total.update(line)
        interval.update(line)
        if not line.strip():
            continue
        row = json.loads(line.decode("utf-8"))
        if not isinstance(row, dict):
            return None
        kind = row.get("type")
        if codex is None:
            codex = kind == "session_meta"
            if codex:
                head = row.get("payload")
                if not isinstance(head, dict) or head.get("id") != session:
                    return None
                continue
        if kind == "session_meta" or row.get("sessionId", session) != session:
            return None
        if kind == "compacted" or (kind == "system" and row.get("subtype") == "compact_boundary"):
            if codex != (kind == "compacted") or row.get("isSidechain"):
                return None
            start, interval, chars, turns = end, hashlib.sha256(), 0, []
            continue
        piece = _visible(row, codex, session)
        if piece:
            chars += len(piece) + 2
            if chars <= _MAX_VISIBLE:
                turns.append(piece)
    if total.hexdigest() != record["sha256"] or not turns or chars > _MAX_VISIBLE:
        return None
    if not start and earlier:  # no defensible previous boundary
        return None
    body = redact_secrets("\n\n".join(turns))
    body = "".join(c for c in body if c in "\n\t" or (ord(c) >= 32 and ord(c) != 127))
    if not body.strip() or any(line.lstrip().startswith(("LBRAIN-BOUNDARY ", "LBRAIN-CAPTURE "))
                               for line in body.splitlines()):
        return None
    body.encode("utf-8")  # reject invalid surrogate escapes before any output
    return dict(record, schema="boundary-v1", start_byte=start, end_byte=end,
                range_sha256=interval.hexdigest(), snapshot=body,
                projection="visible-redacted", origin="marker" if start else "first-known")


def project(db, home, cfg, record, stream):
    """Requires a resolved, unshredded exact lookup. No topic/preview fallback."""
    sid = record["session_id"]
    matching = []
    earlier = False
    for path in (home / "capture-staging").glob("*.meta.json"):
        meta = _object(path)
        if meta.get("session_id") != sid:
            continue
        at = meta.get("captured_at")
        if not isinstance(at, str):
            return None
        if at == record["captured_at"]:
            matching.append(meta)
        elif at < record["captured_at"]:
            earlier = True
    if len(matching) != 1 or matching[0].get("sha256") != record["sha256"]:
        return None
    meta = matching[0]
    source = meta.get("source_path")
    if (not isinstance(source, str) or not Path(source).is_absolute()
            or _keep_out(cfg, sid, source) or is_excluded_path(Path(source))
            or any(m and m in source for m in cfg.exclude_path_markers)):
        return None
    cols = {r[1] for r in db.execute("PRAGMA table_info(archives)")}
    size = "CASE WHEN total_bytes > 0 THEN total_bytes ELSE n_bytes END" if "total_bytes" in cols else "n_bytes"
    row = db.execute(f"SELECT {size}, tags FROM archives WHERE txid=? AND source_hash=? AND shredded=0",
                     (record["txid"], record["sha256"])).fetchone()
    if not row or type(row[0]) is not int or row[0] <= 0 or row[0] != meta.get("size"):
        return None
    try:
        tags = json.loads(row[1])
        if not isinstance(tags, dict) or tags.get("LBrain-SessionId") != sid:
            return None
        return _project(stream, row[0], record, earlier)
    except (OSError, ValueError, RecursionError, TypeError):
        return None


_PAGE = 8192


def response(record, page=None):
    """One receipt line; optionally exactly one UTF-8 page without a trailing delimiter.

    start_byte/end_byte are archived JSONL offsets. Page offsets address the
    separate visible projection. Both are zero-based, half-open. Page numbers
    begin at 1. A split inside a code point backs up at most three bytes.
    """
    meta = record.copy()
    body = meta.pop("snapshot")
    data = body.encode("utf-8")
    pages = (len(data) + _PAGE - 1) // _PAGE
    meta.update(snapshot_chars=len(body), snapshot_bytes=len(data),
                snapshot_sha256=hashlib.sha256(data).hexdigest(), pages=pages)
    piece = b""
    if page is not None:
        if not 1 <= page <= pages:
            return None

        def edge(n):
            pos = min(n * _PAGE, len(data))
            while pos < len(data) and data[pos] & 0xC0 == 0x80:
                pos -= 1
            return pos

        lo, hi = edge(page - 1), edge(page)
        piece = data[lo:hi]
        meta.update(page=page, page_start_byte=lo, page_end_byte=hi,
                    page_sha256=hashlib.sha256(piece).hexdigest())
    return b"LBRAIN-BOUNDARY " + json.dumps(meta, sort_keys=True).encode("ascii") + b"\n" + piece
