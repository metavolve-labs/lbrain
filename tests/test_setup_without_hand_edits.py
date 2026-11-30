"""A stranger's agent must be able to finish set-up by RUNNING COMMANDS, never by
hand-editing a file outside the project.

Measured 2026-11-30 on a clean account: to leave one folder out, the agent had to
read the engine's source to find `exclude_path_markers`, then edit config.toml;
and the hook templates carried a placeholder it had to edit too. Its own harness
refused both edits outside the project, so the user made them by hand.
"""

from __future__ import annotations

import json
import subprocess
import time

import pytest
from click.testing import CliRunner

from lbrain import dialin
from lbrain.cli import main


def _init(*args):
    return CliRunner().invoke(main, ["init", "--yes", *args], catch_exceptions=False)


def test_init_exclude_leaves_the_path_out_of_import(tmp_path):
    proj = tmp_path / "proj"; (proj / "docs").mkdir(parents=True); (proj / "secrets").mkdir()
    (proj / "docs" / "a.md").write_text("# a\n\nDeploys use the flag --safe.\n")
    (proj / "secrets" / "keys.md").write_text("# keys\n\nAPI_TOKEN=sk-test-FAKE-PLANTED\n")
    res = _init("--source", str(proj), "--exclude", str(proj / "secrets"))
    assert res.exit_code == 0, res.output
    assert "left out" in res.output and str(proj / "secrets") in res.output

    from lbrain.config import Config
    cfg = Config.load()
    marker = str((proj / "secrets").resolve()) + "/"
    assert marker in cfg.exclude_path_markers
    assert marker in cfg.capture_keep_out, "a captured session about that folder must stay out too"

    imp = CliRunner().invoke(main, ["import"], catch_exceptions=False)
    assert imp.exit_code == 0, imp.output
    out = CliRunner().invoke(main, ["search", "PLANTED"], catch_exceptions=False).output
    assert "sk-test-FAKE" not in out


def test_init_exclude_is_repeatable_and_not_duplicated(tmp_path):
    proj = tmp_path / "p"; (proj / "x").mkdir(parents=True); (proj / "y").mkdir()
    assert _init("--source", str(proj), "--exclude", str(proj / "x"), "--exclude", str(proj / "y")).exit_code == 0
    assert _init("--exclude", str(proj / "x")).exit_code == 0          # run again: no second copy
    from lbrain.config import Config
    m = Config.load().exclude_path_markers
    assert m.count(str((proj / "x").resolve()) + "/") == 1 and len(m) == 2


def test_init_exclude_refuses_a_path_outside_every_source(tmp_path):
    """An exclusion is a substring marker. One that names nothing inside a source is a
    typo the user would otherwise trust."""
    proj = tmp_path / "p"; proj.mkdir(); other = tmp_path / "elsewhere"; other.mkdir()
    res = CliRunner().invoke(main, ["init", "--yes", "--source", str(proj), "--exclude", str(other)])
    assert res.exit_code != 0
    assert "not inside" in res.output


def test_templates_come_ready_when_the_sources_are_known(tmp_path):
    proj = tmp_path / "my proj (v2)"; proj.mkdir()
    assert _init("--source", str(proj)).exit_code == 0
    res = CliRunner().invoke(main, ["setup", "templates", "--dir", str(tmp_path / "h")], catch_exceptions=False)
    assert res.exit_code == 0, res.output
    for n in ("lbrain-recall-first.sh", "lbrain-autosync.sh"):
        body = (tmp_path / "h" / n).read_text()
        code = [l for l in body.splitlines() if "grep -qE" in l and "__LBRAIN_SOURCE_DIRS__" in l]
        assert not code, f"{n} still carries the placeholder on a code line: {code}"
    assert "ready to wire in" in res.output


def test_ready_autosync_fires_inside_the_source_only(tmp_path):
    """The filled pattern is the source's own path, escaped: brackets and spaces in a
    folder name match literally, and a look-alike sibling does not match."""
    proj = tmp_path / "my proj (v2)"; proj.mkdir()
    assert _init("--source", str(proj)).exit_code == 0
    log = tmp_path / "calls.log"
    fake = tmp_path / "bin" / "lbrain"; fake.parent.mkdir()
    fake.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\n'); fake.chmod(0o755)
    dialin.write_templates(tmp_path / "h", engine=fake, sources=[proj])
    hook = tmp_path / "h" / "lbrain-autosync.sh"
    home = dialin._config_dir()
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "LBRAIN_HOME": str(home)}

    def fire(path):
        subprocess.run([str(hook)], input=json.dumps({"tool_input": {"file_path": str(path)}}),
                       text=True, env=env, check=True)

    fire(tmp_path / "my proj -v2- other" / "a.md"); fire(tmp_path / "my projX(v2)" / "a.md")
    fire(tmp_path / "my proj (v2)-private" / "a.md")
    time.sleep(1.0)
    assert not log.exists(), "a look-alike path fired the hook"
    fire(proj / "notes" / "a.md")
    for _ in range(50):
        if log.exists() and "embed" in log.read_text():
            break
        time.sleep(0.1)
    assert log.exists() and "import" in log.read_text()


def test_a_source_path_with_a_quote_is_refused_not_pasted_into_a_shell_script(tmp_path):
    with pytest.raises(ValueError):
        dialin.write_templates(tmp_path / "h", sources=[tmp_path / "it's mine"])


# --- the security read of 2026-11-30: a "left out" line that was not true -------------

def test_init_exclude_refuses_a_path_that_does_not_exist(tmp_path):
    """A misspelt path (`secret` for `secrets`) exited 0 and printed "left out"."""
    proj = tmp_path / "p"; (proj / "secrets").mkdir(parents=True)
    (proj / "secrets" / "k.md").write_text("# k\n\nAPI_TOKEN=sk-test-FAKE-PLANTED\n")
    res = CliRunner().invoke(main, ["init", "--yes", "--source", str(proj), "--exclude", str(proj / "secret")])
    assert res.exit_code != 0
    assert "does not exist" in res.output and "left out:" not in res.output
    from lbrain.config import CONFIG_PATH
    assert (not CONFIG_PATH.exists()) or "secret" not in CONFIG_PATH.read_text(), "a refused exclusion was written"


def test_the_left_out_line_reports_how_many_files_it_removed(tmp_path):
    proj = tmp_path / "p"; (proj / "docs").mkdir(parents=True); (proj / "secrets" / "deep").mkdir(parents=True)
    (proj / "docs" / "a.md").write_text("# a\n\nfine\n")
    (proj / "secrets" / "k.md").write_text("# k\n\nx\n"); (proj / "secrets" / "deep" / "j.md").write_text("# j\n\ny\n")
    res = _init("--source", str(proj), "--exclude", str(proj / "secrets"))
    assert res.exit_code == 0, res.output
    assert "2 file(s) removed from what would be indexed" in res.output


def test_init_refuses_when_files_under_the_exclusion_would_still_be_indexed(tmp_path, monkeypatch):
    """The line is made true before it is printed: if the importer would still take a
    file under the excluded path (whatever the cause), init refuses and writes nothing."""
    from lbrain import index
    proj = tmp_path / "p"; (proj / "secrets").mkdir(parents=True)
    (proj / "secrets" / "k.md").write_text("# k\n\nAPI_TOKEN=sk-test-FAKE-PLANTED\n")
    monkeypatch.setattr(index, "is_excluded_path", lambda p: False)      # an exclusion that does not bite
    res = CliRunner().invoke(main, ["init", "--yes", "--source", str(proj), "--exclude", str(proj / "secrets")])
    assert res.exit_code != 0
    assert "would STILL be indexed" in res.output and "left out:" not in res.output


def _case_insensitive(d) -> bool:
    (d / "CaseProbe").mkdir()
    return (d / "caseprobe").exists()


def test_exclude_typed_with_a_different_capital_still_leaves_the_folder_out(tmp_path):
    """On a case-insensitive disk (a Windows drive seen from Linux) `--exclude .../Secrets`
    for a folder `secrets` printed "left out" and the planted key came back from search."""
    if not _case_insensitive(tmp_path):
        pytest.skip("tmp_path fs is case-sensitive; pass --basetemp on DrvFs/APFS")
    proj = tmp_path / "p"; (proj / "docs").mkdir(parents=True); (proj / "secrets").mkdir()
    (proj / "docs" / "a.md").write_text("# a\n\nfine\n")
    (proj / "secrets" / "k.md").write_text("# k\n\nAPI_TOKEN=sk-test-FAKE-PLANTED\n")
    res = _init("--source", str(proj), "--exclude", str(proj / "Secrets"))
    assert res.exit_code == 0, res.output
    assert "1 file(s) removed" in res.output
    assert CliRunner().invoke(main, ["import"], catch_exceptions=False).exit_code == 0
    assert "sk-test-FAKE" not in CliRunner().invoke(main, ["search", "PLANTED"], catch_exceptions=False).output


def test_a_ready_hook_does_not_tell_its_reader_to_edit_it(tmp_path):
    proj = tmp_path / "p"; proj.mkdir()
    dialin.write_templates(tmp_path / "h", sources=[proj])
    for n in ("lbrain-recall-first.sh", "lbrain-autosync.sh"):
        body = (tmp_path / "h" / n).read_text()
        assert "__LBRAIN_SOURCE_DIRS__" not in body and "Nothing here needs editing" in body or "filled in by" in body
