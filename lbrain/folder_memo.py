"""os.path.realpath for one scan, looking each FOLDER up once (K-1010).

An import asked for the real path of every file about five times, and each answer walked the whole path from the root:
209,862 lstat calls for 5,554 files, 94 of 125 s, on a corpus that sits on a WSL drive mount.

The rules (security ruling 2026-12-30), which keep discover()'s guard against a link that leads out of its source:
  - the memory lives in ONE object, made at the start of a scan and dropped at its end. Never keep one in a module or on
    a long-lived object: a folder swapped for a link between two scans must be seen by the second;
  - the file itself is looked at every time. A link is resolved in full, every time;
  - anything unusual (an error, a folder that is not there, a path not in plain absolute form) gets the full lookup,
    and that answer is not remembered;
  - only for scanning and for the identity of documents. Not for write gates, shred, capture, prune or home checks.
The answer is always the one os.path.realpath gives."""
from __future__ import annotations

import os
import stat


class FolderMemo:
    def __init__(self) -> None:
        self._real: dict[str, str] = {}

    def realpath(self, path) -> str:
        p = os.fspath(path)
        # Windows resolves short names and letter case in the last part too; only the POSIX rule is known to match here.
        if (os.name != "posix" or not isinstance(p, str) or not p.startswith("/") or p.startswith("//")
                or p == "/" or os.path.normpath(p) != p):
            return os.path.realpath(p)
        folder, name = os.path.split(p)
        try:
            real = self._real.get(folder)
            if real is None:
                real = os.path.realpath(folder)
                if not stat.S_ISDIR(os.lstat(real).st_mode):
                    return os.path.realpath(p)
                self._real[folder] = real
            full = os.path.join(real, name)
            if stat.S_ISLNK(os.lstat(full).st_mode):
                return os.path.realpath(p)
        except (OSError, ValueError):
            return os.path.realpath(p)
        return full
