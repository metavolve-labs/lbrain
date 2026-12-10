"""Line iteration over a transcript payload without materialising a second copy of it.

A session transcript can be hundreds of megabytes. ``payload.decode()`` of one that holds any non-ASCII character costs
four bytes per character, and ``text.splitlines()`` then costs the same again: a 724 MB transcript peaked at 6.7 GB in
the renderers. ``iter_lines`` yields the same lines ``text.splitlines()`` would, one at a time, from ``bytes`` (decoded
per line) or from ``str``.
"""
from __future__ import annotations

import io
from typing import Iterator


def iter_lines(src: str | bytes | bytearray | memoryview) -> Iterator[str]:
    """Yield the lines of ``src`` exactly as ``decoded_text.splitlines()`` would.

    Bytes are split on ``\\n`` first (a UTF-8 continuation byte is never 0x0A, so decoding per line equals decoding the
    whole), then each decoded piece goes through ``str.splitlines`` so the other line boundaries it honours (``\\r``,
    form feed, U+2028 and the rest) split the same way as before. Invalid UTF-8 is replaced, as ``_decode_text`` does.
    """
    if isinstance(src, str):
        pos, n = 0, len(src)
        while pos < n:           # no StringIO here: it would copy the whole string
            j = src.find("\n", pos)
            end = n if j == -1 else j + 1
            yield from src[pos:end].splitlines()
            pos = end
        return
    for raw in io.BytesIO(src):
        try:
            piece = raw.decode("utf-8")
        except UnicodeDecodeError:
            piece = raw.decode("utf-8", errors="replace")
        yield from piece.splitlines()
