"""The transcript renderers read a payload line by line.

A 724 MB session transcript peaked at 6.7 GB in the renderers (the payload decoded whole, split into a list of lines, and
every parsed row kept), so its capture was throttled to a stop under a 3 GB service memory ceiling and each hourly build
of that home was killed at its timeout. These tests pin the two things the change must hold: the output is the same
whether the payload arrives as ``str`` or as ``bytes``, and rendering ``bytes`` does not allocate another copy of it.
"""
from __future__ import annotations

import json
import tracemalloc

import pytest

from lbrain.archive._lines import iter_lines
from lbrain.archive.archiver import _decode_text, make_snapshot, render_transcript_jsonl
from lbrain.archive.codex_transcript import render_codex_transcript_jsonl
from lbrain.archive.gemini_transcript import render_gemini_transcript_jsonl


def _jsonl(rows, sep="\n"):
    return sep.join(json.dumps(r, ensure_ascii=False) for r in rows) + sep


def _claude(n=40, filler=0):
    rows = []
    for i in range(n):
        rows.append({"type": "user", "timestamp": f"2026-01-01T00:00:{i % 60:02d}Z",
                     "message": {"role": "user", "content": f"question {i} — naïve café ✓"}})
        rows.append({"type": "assistant", "timestamp": f"2026-01-01T00:01:{i % 60:02d}Z",
                     "message": {"content": [{"type": "thinking", "thinking": "x" * filler},
                                             {"type": "text", "text": f"answer {i}\nsecond line"}]}})
        if i == 5:
            rows.append({"type": "system", "subtype": "compact_boundary", "timestamp": "2026-01-01T00:05:00Z"})
    return rows


def _codex(n=40, filler=0):
    rows = [{"type": "session_meta", "payload": {"id": "s-1"}}]
    for i in range(n):
        rows.append({"type": "response_item", "timestamp": f"2026-01-01T00:00:{i % 60:02d}Z",
                     "payload": {"type": "message", "role": "user",
                                 "content": [{"type": "input_text", "text": f"ask {i} ✓"}]}})
        rows.append({"type": "response_item", "payload": {"type": "function_call_output", "output": "y" * filler}})
        rows.append({"type": "response_item", "timestamp": f"2026-01-01T00:01:{i % 60:02d}Z",
                     "payload": {"type": "message", "role": "assistant",
                                 "content": [{"type": "output_text", "text": f"reply {i}"}]}})
    rows.append({"type": "compacted", "timestamp": "2026-01-01T00:09:00Z"})
    return rows


def _gemini(n=40):
    rows = [{"sessionId": "g-1", "projectHash": "abc", "startTime": "2026-01-01T00:00:00Z"}]
    for i in range(n):
        rows.append({"type": "user", "timestamp": f"2026-01-01T00:00:{i % 60:02d}Z", "content": f"prompt {i} é"})
        rows.append({"type": "info", "content": "status"})
        rows.append({"type": "gemini", "timestamp": f"2026-01-01T00:01:{i % 60:02d}Z",
                     "content": [{"text": f"response {i}"}]})
    return rows


@pytest.mark.parametrize("text", [
    "", "\n", "a", "a\n", "a\nb", "a\r\nb\r\n", "a\n\n\nb", "a\rb\nc", "a\x0cb\nc d\ne\x85f", "tail without newline\n\nlast",
])
def test_iter_lines_equals_splitlines_for_str_and_bytes(text):
    assert list(iter_lines(text)) == text.splitlines()
    assert list(iter_lines(text.encode("utf-8"))) == text.splitlines()


def test_iter_lines_replaces_invalid_utf8_as_the_whole_decode_does():
    raw = b'{"a": "ok"}\n{"b": "\xff\xfe broken"}\r\nlast \xe2\x9c'
    assert list(iter_lines(raw)) == _decode_text(raw).splitlines()


@pytest.mark.parametrize("rows, sep", [
    (_claude(), "\n"), (_claude(), "\r\n"), (_codex(), "\n"), (_codex(), "\n\n"), (_gemini(), "\n"),
])
@pytest.mark.parametrize("cap", [300, 1_000_000, 10 ** 12])
def test_render_is_the_same_from_str_and_from_bytes(rows, sep, cap):
    text = _jsonl(rows, sep)
    from_str = render_transcript_jsonl(text, cap=cap)
    assert from_str is not None
    assert render_transcript_jsonl(text.encode("utf-8"), cap=cap) == from_str


def test_each_renderer_still_refuses_what_is_not_its_own():
    claude, codex, gemini = (_jsonl(r).encode() for r in (_claude(), _codex(), _gemini()))
    assert render_codex_transcript_jsonl(claude) is None and render_gemini_transcript_jsonl(claude) is None
    assert render_gemini_transcript_jsonl(codex) is None and render_codex_transcript_jsonl(gemini) is None
    assert render_codex_transcript_jsonl(codex).startswith("## user")
    assert render_gemini_transcript_jsonl(gemini).startswith("## user")
    # a header with no turn after it is not a transcript
    assert render_codex_transcript_jsonl(_jsonl(_codex(0)[:1]).encode()) is None
    assert render_gemini_transcript_jsonl(_jsonl(_gemini(0)).encode()) is None
    for plain in (b"", b"\n\n", b"just a note\nwith two lines\n", b'{"type": "user"}\n'):
        assert render_transcript_jsonl(plain) is None


def test_make_snapshot_takes_bytes_and_a_non_transcript_passes_through_as_text():
    class Cfg:
        embedding_provider = "local"
    note = "# Heading\n\nA plain note — not a transcript.\n\n## Next\n\nMore words here.\n"
    assert make_snapshot(note.encode("utf-8"), Cfg()) == make_snapshot(note, Cfg())
    text = _jsonl(_claude())
    assert make_snapshot(text.encode("utf-8"), Cfg(), force_extractive=True) == make_snapshot(text, Cfg(), force_extractive=True)


@pytest.mark.parametrize("rows", [_claude(60, filler=200_000), _codex(60, filler=200_000)])
def test_rendering_bytes_does_not_allocate_another_copy_of_the_payload(rows):
    """~12 MB of rows whose bulk is dropped by the render (thinking, tool output). Before the change the peak was
    several times the payload (a decoded copy, a list of lines, every parsed row). Line by line it stays near one row."""
    payload = _jsonl(rows).encode("utf-8")
    assert len(payload) > 10_000_000
    tracemalloc.start()
    try:
        out = render_transcript_jsonl(payload)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert out is not None
    assert peak < len(payload) // 4, f"peak {peak} for a payload of {len(payload)}"
