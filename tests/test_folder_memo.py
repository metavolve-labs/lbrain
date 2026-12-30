"""A scan looks each folder up once (K-1010); discover()'s guard against links that lead out of a source still holds."""
from __future__ import annotations

import importlib
import os
import shutil
import sqlite3
from pathlib import Path

import pytest
from click.testing import CliRunner

from lbrain.cli import main
from lbrain.folder_memo import FolderMemo
from lbrain.index import discover

pytestmark = pytest.mark.skipif(os.name != "posix", reason="the memo only answers on POSIX")


@pytest.fixture
def tree(tmp_path):
    src, out = tmp_path / "src", tmp_path / "outside"
    (src / "a").mkdir(parents=True); out.mkdir()
    (src / "a" / "1-plain.md").write_text("# plain\n"); (out / "private.md").write_text("# private\n")
    return src, out


def names(paths): return [p.name for p in paths]


def test_a_link_leading_out_is_refused_beside_a_plain_file(tree, capsys):
    src, out = tree
    (src / "a" / "2-link.md").symlink_to(out / "private.md")     # sorts after the plain file: its folder is remembered by then
    assert names(discover([src])) == ["1-plain.md"]
    err = capsys.readouterr().err
    assert "2-link.md: resolves outside its source root" in err


def test_a_link_inside_the_source_is_kept_and_a_broken_one_and_a_loop_are_skipped(tree):
    src, _ = tree
    (src / "a" / "2-inside.md").symlink_to(src / "a" / "1-plain.md")
    (src / "a" / "3-broken.md").symlink_to(src / "nowhere.md")
    (src / "a" / "4-loop.md").symlink_to(src / "a" / "5-loop.md"); (src / "a" / "5-loop.md").symlink_to(src / "a" / "4-loop.md")
    assert names(discover([src])) == ["1-plain.md", "2-inside.md"]


def test_a_source_that_is_itself_a_link(tree, tmp_path):
    src, _ = tree
    link = tmp_path / "link"; link.symlink_to(src)
    assert discover([link]) == [link / "a" / "1-plain.md"]
    assert FolderMemo().realpath(link / "a" / "1-plain.md") == str(src / "a" / "1-plain.md")


def test_a_folder_swapped_between_two_scans_is_refused_by_the_second(tree, monkeypatch, capsys):
    """Fails if resolved folders outlive a scan (a module-level cache): the old answer says the file is still inside.

    rglob does not enter a linked folder, so the listing is fixed here: the case is a file listed under a folder that is
    a link out by the time it is resolved, and discover()'s own check has to refuse it."""
    src, out = tree
    p = src / "a" / "1-plain.md"
    monkeypatch.setattr(Path, "rglob", lambda self, pattern: iter([p]))
    assert discover([src]) == [p]
    shutil.rmtree(src / "a"); (out / "1-plain.md").write_text("# private twin\n"); (src / "a").symlink_to(out)
    assert discover([src]) == []
    assert "1-plain.md: resolves outside its source root" in capsys.readouterr().err


def test_two_imports_in_one_process_do_not_share_folders(tree, tmp_path, monkeypatch):
    """The same through the CLI, with nothing faked: the source is a link that is pointed at another folder between two
    imports. A folder remembered from the first would put every file outside the source, and refuse them all."""
    src, _ = tree
    new = tmp_path / "new"; (new / "a").mkdir(parents=True); (new / "a" / "1-plain.md").write_text("# moved\n")
    link = tmp_path / "link"; link.symlink_to(src)
    home = tmp_path / "h"; home.mkdir()
    (home / "config.toml").write_text(f'embedding_provider = "local"\nsources = ["{link}"]\n')
    monkeypatch.setenv("LBRAIN_HOME", str(home))
    import lbrain.config
    importlib.reload(lbrain.config)

    def imported():
        r = CliRunner().invoke(main, ["import"])
        assert r.exit_code == 0, r.output
        assert "1 markdown files" in r.output, r.output
        return sqlite3.connect(next(home.glob("*.db"))).execute("SELECT abs_path, title FROM docs").fetchall()

    assert imported() == [(str(src / "a" / "1-plain.md"), "plain")]
    link.unlink(); link.symlink_to(new)
    assert (str(new / "a" / "1-plain.md"), "moved") in imported()


def test_the_answer_is_always_realpaths(tree, tmp_path, monkeypatch):
    src, out = tree
    (src / "ln").symlink_to(out); (src / "a" / "up.md").symlink_to("../a/1-plain.md"); (src / "dead").symlink_to(src / "nope")
    (src / "l1").symlink_to(src / "l2"); (src / "l2").symlink_to(src / "l1"); (src / "a" / "café ☕.md").write_text("x")
    monkeypatch.chdir(src)
    s = str(src)
    shapes = [s + t for t in ("", "/", "/a", "/a/", "/a/1-plain.md", "/a/up.md", "/a/./1-plain.md", "/a/../a/1-plain.md", "//a/1-plain.md",
                              "/ln/private.md", "/ln/../a/1-plain.md", "/dead", "/dead/x.md", "/nope/x.md", "/a/nope.md", "/l1", "/l1/x.md",
                              "/a/1-plain.md/x", "/a/café ☕.md")]
    shapes += ["/", "//", "a/1-plain.md", "", ".", "/" + s, Path(s) / "a" / "up.md"]
    memo = FolderMemo()
    for _ in range(2):          # the second round is answered from memory
        for p in shapes:
            assert memo.realpath(p) == os.path.realpath(p), p


def test_a_missing_folder_is_not_remembered(tree):
    src, _ = tree
    memo, p = FolderMemo(), src / "later" / "x.md"
    memo.realpath(p); assert str(src / "later") not in memo._real
    (src / "later").symlink_to(src / "a")
    assert memo.realpath(p) == str(src / "a" / "x.md")


def test_a_folder_is_looked_up_once(tree, monkeypatch):
    src, _ = tree
    for i in range(50): (src / "a" / f"n{i:02d}.md").write_text(f"# {i}\n")
    full, calls = os.path.realpath, []
    monkeypatch.setattr(os.path, "realpath", lambda p, **k: (calls.append(str(p)), full(p, **k))[1])
    memo = FolderMemo()
    for p in sorted((src / "a").glob("*.md")): memo.realpath(p)
    assert calls == [str(src / "a")]
