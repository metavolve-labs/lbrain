"""scripts/check_ip_deny.py with a made-up list: a listed path and a listed identifier fail (either spelling of - and _,
any case) and are reported by entry number only; a clean tree passes; an empty or short list fails closed; a built
wheel and sdist are read member by member."""
import importlib.util
import io
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("check_ip_deny", ROOT / "scripts" / "check_ip_deny.py")
deny = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deny)

LIST = """\
# a made-up list for the tests
[paths]
**/zz-forbidden-dir/**
**/*zz-forbidden-example*
[content]
zz-forbidden-marker
zz-[0-9a-f]{4}-id
"""


def _entries(text=LIST, floor="1"):
    return deny.load_list({deny.ENV: text, deny.MIN_ENV: floor})[0]


def _repo(tmp_path, files):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for rel, data in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    return deny.check(_entries(), deny.tree_items(str(tmp_path)))


def test_a_clean_tree_passes(tmp_path):
    assert _repo(tmp_path, {"lbrain/search.py": b"def search(q):\n    return []\n", "README.md": b"# engine\n"}) == []


def test_a_listed_path_fails_by_entry_number(tmp_path):
    assert _repo(tmp_path, {"hooks/ZZ_Forbidden_Example.py": b"x = 1\n"}) == ["hooks/ZZ_Forbidden_Example.py: matches deny entry #2"]
    assert _repo(tmp_path / "b", {"lib/zz-forbidden-dir/x.py": b"\n"}) == ["lib/zz-forbidden-dir/x.py: matches deny entry #1"]


def test_a_listed_identifier_fails_in_either_spelling_and_the_entry_is_never_printed(tmp_path):
    out = _repo(tmp_path, {"lbrain/x.py": b"FLAG = 'ZZ_FORBIDDEN_MARKER'\nid = 'zz-a1b2-id'\n"})
    assert out == ["lbrain/x.py: matches deny entry #3", "lbrain/x.py: matches deny entry #4"]
    assert not any("marker" in line for line in out)


@pytest.mark.parametrize("text, floor, why", [
    ("", "1", "is empty"),
    ("   \n# only a comment\n", "1", "fewer than the floor"),
    (LIST, "30", "fewer than the floor of 30"),
    ("zz-forbidden-marker\n", "1", "before any"),
    ("[content]\n(unclosed\n", "1", "not a valid pattern"),
])
def test_an_unusable_list_fails_closed(text, floor, why):
    with pytest.raises(deny.ListError, match=why):
        _entries(text, floor)


def test_main_exits_2_without_a_list(monkeypatch, capsys):
    monkeypatch.delenv(deny.ENV, raising=False)
    assert deny.main([]) == 2
    assert "did not reach this run" in capsys.readouterr().err


def test_a_built_wheel_and_sdist_are_read_member_by_member(tmp_path):
    whl = tmp_path / "x-1-py3-none-any.whl"
    with zipfile.ZipFile(whl, "w") as z:
        z.writestr("lbrain/ok.py", "x = 1\n")
        z.writestr("lbrain/zz_forbidden_example.py", "x = 2\n")
    assert deny.check(_entries(), deny.dist_items(str(whl))) == ["lbrain/zz_forbidden_example.py: matches deny entry #2"]
    sd = tmp_path / "x-1.tar.gz"
    with tarfile.open(sd, "w:gz") as t:
        body = b"see zz-forbidden-marker\n"
        info = tarfile.TarInfo("x-1/lbrain/ok.py"); info.size = len(body)
        t.addfile(info, io.BytesIO(body))
    assert deny.check(_entries(), deny.dist_items(str(sd))) == ["lbrain/ok.py: matches deny entry #3"]
