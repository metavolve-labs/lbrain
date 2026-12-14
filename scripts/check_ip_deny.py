#!/usr/bin/env python3
"""check_ip_deny.py: refuses files and identifiers on the maintainers' private deny list.

The list is not in this repository. It arrives in the environment variable IP_DENY_LIST (CI passes a repository
secret), one entry per line, in two sections:

    [paths]       glob patterns for file and folder names: "**/NAME/**" is a folder named NAME anywhere,
                  "**/PATTERN" is any path part (a folder or the file name) matching PATTERN
    [content]     regular expressions searched in each file's text

Blank lines and lines starting with "#" are ignored. Matching is case-insensitive, and "-" and "_" count as the same
character, in the entries and in what they are matched against. A hit prints the file and the entry's number, never
the entry itself.

The check fails closed: no list, or fewer entries than IP_DENY_MIN_ENTRIES (default 1), is a failure, not a pass.
It prints the sha256 of the list it received, so a maintainer can compare it with the private copy.

Usage:
  scripts/check_ip_deny.py                      the tracked tree (git ls-files): paths and contents
  scripts/check_ip_deny.py --dist FILE...       built wheels (.whl) and sdists (.tar.gz): member names and contents
Exit 0 clean, 1 a hit, 2 no usable list, a usage error or an unreadable file.
"""
from __future__ import annotations

import fnmatch
import hashlib
import os
import re
import subprocess
import sys
import tarfile
import zipfile

ENV = "IP_DENY_LIST"
MIN_ENV = "IP_DENY_MIN_ENTRIES"


class ListError(ValueError):
    pass


def norm(s: str) -> str:
    return s.lower().replace("_", "-")


def parse(text: str) -> list:
    """The list as numbered entries: (number, "path" | "content", glob string | compiled pattern)."""
    entries, section = [], None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower() in ("[paths]", "[content]"):
            section = line.lower()[1:-1]
            continue
        if section is None:
            raise ListError("an entry before any [paths] or [content] section")
        n = len(entries) + 1
        if section == "paths":
            entries.append((n, "path", norm(line)))
        else:
            try:
                entries.append((n, "content", re.compile(norm(line))))
            except re.error:
                raise ListError(f"deny entry #{n} is not a valid pattern") from None
    return entries


def load_list(env=os.environ) -> tuple:
    text = env.get(ENV) or ""
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if not text.strip():
        raise ListError(f"{ENV} is empty: the deny list did not reach this run")
    entries = parse(text)
    try:
        floor = max(int(env.get(MIN_ENV) or "1"), 1)
    except ValueError:
        raise ListError(f"{MIN_ENV} is not a whole number") from None
    if len(entries) < floor:
        raise ListError(f"the deny list has {len(entries)} entries, fewer than the floor of {floor}")
    return entries, digest


def _path_hit(glob: str, path: str) -> bool:
    parts = norm(path).split("/")
    if glob.startswith("**/") and glob.endswith("/**"):
        return glob[3:-3] in parts[:-1]
    pat = glob[3:] if glob.startswith("**/") else glob
    return any(fnmatch.fnmatchcase(part, pat) for part in parts)


def check(entries, items) -> list:
    """items: (path relative to the package or repo root, bytes). One line per hit: the file and the entry number."""
    out = []
    for path, data in items:
        text = None
        for n, kind, e in entries:
            if kind == "path":
                hit = _path_hit(e, path)
            else:
                if text is None:
                    text = norm(data.decode("utf-8", "replace"))
                hit = e.search(text) is not None
            if hit:
                out.append(f"{path}: matches deny entry #{n}")
    return out


def tree_items(root: str):
    names = subprocess.run(["git", "-C", root, "ls-files", "-z"], capture_output=True, check=True).stdout.split(b"\0")
    for n in names:
        if not n:
            continue
        rel = n.decode()
        full = os.path.join(root, rel)
        if os.path.islink(full) or not os.path.isfile(full):
            yield rel, b""
            continue
        with open(full, "rb") as f:
            yield rel, f.read()


def dist_items(path: str):
    if path.endswith(".whl"):
        with zipfile.ZipFile(path) as z:
            for info in z.infolist():
                if not info.is_dir():
                    yield info.filename, z.read(info)
    elif path.endswith((".tar.gz", ".tgz")):
        with tarfile.open(path, "r:gz") as t:
            for m in t.getmembers():
                rel = m.name.split("/", 1)[1] if "/" in m.name else m.name   # an sdist's first part is name-version/
                yield rel, (t.extractfile(m).read() if m.isfile() else b"")
    else:
        raise ValueError(f"{path}: not a .whl or .tar.gz")


def main(argv: list) -> int:
    try:
        entries, digest = load_list()
    except ListError as e:
        print(f"⛔ deny list: {e}", file=sys.stderr)
        return 2
    print(f"deny list: {len(entries)} entries, sha256 {digest}")
    try:
        if argv[:1] == ["--dist"] and len(argv) > 1:
            found = []
            for f in argv[1:]:
                found += [f"{os.path.basename(f)}: {x}" for x in check(entries, dist_items(f))]
            what = "built distributions " + ", ".join(os.path.basename(f) for f in argv[1:])
        elif not argv:
            root = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=True).stdout.strip()
            found = check(entries, tree_items(root))
            what = "tracked tree"
        else:
            print(__doc__, file=sys.stderr)
            return 2
    except (OSError, ValueError, subprocess.CalledProcessError, tarfile.TarError, zipfile.BadZipFile) as e:
        print(f"⛔ deny list: could not read: {e}", file=sys.stderr)
        return 2
    if found:
        print("⛔ deny list: files on the maintainers' deny list:", file=sys.stderr)
        for line in found:
            print("  " + line, file=sys.stderr)
        return 1
    print(f"✓ deny list clean ({what}).")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
