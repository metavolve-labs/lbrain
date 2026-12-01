"""Dial-in v0: interview prompt, templates, manifest, drift.

All tests run under the autouse isolate_lbrain_home fixture; dialin resolves
CONFIG_DIR late (never at import), so the manifest lands in the tmp home.
"""

from __future__ import annotations

from pathlib import Path

from click.testing import CliRunner

from lbrain import dialin
from lbrain.cli import main


# --------------------------------------------------------------------------- #
# Interview prompt                                                             #
# --------------------------------------------------------------------------- #

def test_prompt_carries_all_nine_questions_and_the_receipt():
    for anchor in ("SOURCES", "EMBEDDINGS", "RECALL-FIRST HOOK", "AUTO RE-SYNC",
                   "AGENT MEMORY", "CORE MEMORY", "MCP", "SECRET HYGIENE",
                   "HISTORY IMPORT", "RECEIPT"):
        assert anchor in dialin.INTERVIEW_PROMPT, f"missing: {anchor}"


def test_prompt_binds_the_agent_to_additive_and_recorded_steps():
    assert "ADDITIVE steps only" in dialin.INTERVIEW_PROMPT
    assert "lbrain setup record" in dialin.INTERVIEW_PROMPT
    # identity is offered last and never gates the free path
    assert "never a gate" in dialin.INTERVIEW_PROMPT


def test_bare_setup_command_prints_the_interview():
    res = CliRunner().invoke(main, ["setup"])
    assert res.exit_code == 0
    assert "LBRAIN DIAL-IN" in res.output
    assert "SECRET HYGIENE" in res.output


# --------------------------------------------------------------------------- #
# Templates                                                                    #
# --------------------------------------------------------------------------- #

def test_templates_written_executable_and_warn_by_default(tmp_path):
    written = dialin.write_templates(tmp_path / "hooks")
    names = {p.name for p in written}
    assert {"lbrain-recall-first.sh", "lbrain-autosync.sh",
            "claude-code-settings-snippet.json", "README.md"} <= names
    recall = (tmp_path / "hooks" / "lbrain-recall-first.sh")
    assert recall.stat().st_mode & 0o111, "hook must be executable"
    body = recall.read_text(encoding="utf-8")
    # nudge posture is the DEFAULT; blocking is the opt-in — decision #1,
    # onboarding lair 2026-08-09
    assert 'MODE_DEFAULT=warn' in body and 'LBRAIN_FIRST_MODE:-$MODE_DEFAULT' in body
    assert "__LBRAIN_SOURCE_DIRS__" in body  # placeholder must survive verbatim


def test_templates_cli_points_at_the_placeholder(tmp_path):
    res = CliRunner().invoke(main, ["setup", "templates", "--dir", str(tmp_path / "h")])
    assert res.exit_code == 0
    assert "__LBRAIN_SOURCE_DIRS__" in res.output
    snippet = (tmp_path / "h" / "claude-code-settings-snippet.json").read_text()
    assert str(tmp_path / "h") in snippet  # snippet references its own dir


# --------------------------------------------------------------------------- #
# Manifest                                                                     #
# --------------------------------------------------------------------------- #

def test_record_roundtrip_and_idempotence(tmp_path):
    hook = tmp_path / "a-hook.sh"
    hook.write_text("#!/bin/sh\n")
    assert dialin.record_step("hook", "recall-first hook",
                              path=str(hook), undo=f"rm {hook}") is True
    assert dialin.record_step("hook", "recall-first hook",
                              path=str(hook), undo=f"rm {hook}") is False
    entries = dialin.read_manifest()
    assert len(entries) == 1
    e = entries[0]
    assert e["kind"] == "hook" and e["path"] == str(hook)
    assert e["undo"] == f"rm {hook}"
    assert dialin.manifest_path().read_text(encoding="utf-8").startswith(
        "# LBrain setup manifest")


def test_record_rejects_unknown_kind():
    import pytest
    with pytest.raises(ValueError):
        dialin.record_step("gadget", "nope")


def test_drift_flags_vanished_artifacts_only(tmp_path):
    kept = tmp_path / "kept.sh"
    kept.write_text("#!/bin/sh\n")
    gone = tmp_path / "gone.sh"
    gone.write_text("#!/bin/sh\n")
    dialin.record_step("hook", "kept hook", path=str(kept), undo="rm kept")
    dialin.record_step("hook", "doomed hook", path=str(gone), undo="rm gone")
    dialin.record_step("other", "pathless step")  # path '-' never drifts
    assert dialin.drift_check() == []
    gone.unlink()
    warnings = dialin.drift_check()
    assert len(warnings) == 1 and "gone.sh" in warnings[0]


def test_status_cli_shows_entries_and_drift(tmp_path):
    runner = CliRunner()
    res = runner.invoke(main, ["setup", "status"])
    assert "no dial-in manifest" in res.output

    hook = tmp_path / "h.sh"
    hook.write_text("#!/bin/sh\n")
    runner.invoke(main, ["setup", "record", "hook", "test hook",
                         "--path", str(hook), "--undo", f"rm {hook}"])
    res = runner.invoke(main, ["setup", "status"])
    assert res.exit_code == 0 and "test hook" in res.output
    assert "artifacts present" in res.output

    hook.unlink()
    res = runner.invoke(main, ["setup", "status"])
    assert "GONE" in res.output


def test_doctor_surfaces_setup_drift(tmp_path):
    hook = tmp_path / "h.sh"
    hook.write_text("#!/bin/sh\n")
    dialin.record_step("hook", "doctor-visible hook", path=str(hook), undo="rm")
    hook.unlink()
    res = CliRunner().invoke(main, ["doctor", "--json"])
    import json
    payload = json.loads(res.stdout)
    assert any("doctor-visible hook" in w for w in payload["setup_drift"])


# --------------------------------------------------------------------------- #
# 2026-11-30: two findings from a security read of the dial-in                 #
# --------------------------------------------------------------------------- #

def test_interview_does_not_offer_a_secret_scan_the_engine_does_not_have():
    """Question 8 asked "Enable the secret scan on import?" with a default of yes.
    No such scan exists: a user who says yes believes their notes are screened."""
    p = dialin.INTERVIEW_PROMPT
    assert "Enable the secret scan" not in p
    assert "does NOT scan" in p            # the true sentence, said plainly
    assert "SERVED to whatever queries" in p


def _run_autosync(tmp_path, edited_file: str, source_pattern: str):
    """Run the autosync template with a fake `lbrain` on PATH that logs its arguments."""
    import json, os, subprocess, time
    bindir = tmp_path / "bin"; bindir.mkdir()
    log = tmp_path / "calls.log"
    fake = bindir / "lbrain"
    fake.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\n'); fake.chmod(0o755)
    hook = tmp_path / "lbrain-autosync.sh"
    hook.write_text(dialin.HOOK_AUTOSYNC.replace("__LBRAIN_SOURCE_DIRS__", source_pattern)); hook.chmod(0o755)
    home = tmp_path / "home"; (home / ".lbrain").mkdir(parents=True, exist_ok=True)   # a brain home exists
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(home), "LBRAIN_HOME": str(home / ".lbrain"),
           "TMPDIR": str(tmp_path)}
    subprocess.run([str(hook)], input=json.dumps({"tool_input": {"file_path": edited_file}}),
                   text=True, env=env, check=True)
    for _ in range(50):                      # the hook works in the background
        if log.exists() and "embed" in log.read_text(): break
        time.sleep(0.1)
    return log.read_text() if log.exists() else "", env, hook


def test_autosync_never_imports_a_path_only_the_configured_sources(tmp_path):
    """The template ran `lbrain import "$(dirname "$FILE")"`: an edit to
    /elsewhere/docs-private/x.md, with a source named docs, indexed a folder the
    user never chose. The hook re-syncs the CONFIGURED sources and nothing else."""
    outside = tmp_path / "elsewhere" / "docs-private"; outside.mkdir(parents=True)
    calls, _, _ = _run_autosync(tmp_path, str(outside / "x.md"), "docs")
    lines = [l.strip() for l in calls.splitlines() if l.strip()]
    assert "import" in lines, calls          # a bare `lbrain import`: no path argument
    assert not any(l.startswith("import ") for l in lines), calls
    assert str(outside) not in calls


def test_autosync_lock_lives_in_the_brain_home_and_a_stale_one_is_cleared(tmp_path):
    """The lock was a folder in the temp dir; a killed run left it behind and
    re-sync then silently never ran again."""
    import os, time
    assert "TMPDIR" not in dialin.HOOK_AUTOSYNC
    home = tmp_path / "home"; (home / ".lbrain").mkdir(parents=True)
    stale = home / ".lbrain" / "autosync.lock"; stale.mkdir()
    old = time.time() - 3600; os.utime(stale, (old, old))
    calls, _, _ = _run_autosync(tmp_path, str(tmp_path / "docs" / "a.md"), "docs")
    assert "import" in calls, "a stale lock must not stop re-sync for ever"


def test_autosync_never_recreates_a_brain_home_the_user_deleted(tmp_path):
    """Deleting the brain's folder deletes the memory. A hook still installed must
    not bring the folder back at the next edit: only `init` creates a home."""
    import json, subprocess, time
    bindir = tmp_path / "bin"; bindir.mkdir()
    log = tmp_path / "calls.log"
    fake = bindir / "lbrain"; fake.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\n'); fake.chmod(0o755)
    hook = tmp_path / "lbrain-autosync.sh"
    hook.write_text(dialin.HOOK_AUTOSYNC.replace("__LBRAIN_SOURCE_DIRS__", "docs")); hook.chmod(0o755)
    gone = tmp_path / "home" / ".lbrain"                       # never created
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(tmp_path / "home"), "LBRAIN_HOME": str(gone)}
    subprocess.run([str(hook)], input=json.dumps({"tool_input": {"file_path": str(tmp_path / "docs" / "a.md")}}),
                   text=True, env=env, check=True)
    time.sleep(1.0)
    assert not gone.exists(), "the hook re-created a deleted brain home"
    assert not log.exists(), "the hook called lbrain with no brain home present"


# --------------------------------------------------------------------------- #
# 2026-11-30: found by a stranger's agent running the dial-in on a clean account #
# --------------------------------------------------------------------------- #

def test_templates_default_dir_is_beside_the_brain_home_not_in_the_project(tmp_path, monkeypatch):
    """The default was ./lbrain-hooks: inside the project the user had just indexed,
    so `doctor` reported the index not current and the templates' README was
    imported as one of the user's notes at the next sync."""
    proj = tmp_path / "proj"; proj.mkdir()
    monkeypatch.chdir(proj)
    res = CliRunner().invoke(main, ["setup", "templates"])
    assert res.exit_code == 0, res.output
    assert not (proj / "lbrain-hooks").exists(), "templates were written into the project"
    home = dialin._config_dir()
    hooks = home.parent / (home.name + "-hooks")
    assert (hooks / "lbrain-autosync.sh").exists()
    # not inside the memory either: deleting the memory must not leave the
    # agent's settings pointing at hook files that vanished with it
    assert home not in hooks.parents


def test_written_hooks_call_the_engine_by_absolute_path(tmp_path):
    """The hooks called a bare `lbrain`. With the engine in its own environment
    (the normal install) that is not on a hook's PATH and re-sync silently did nothing."""
    import json, subprocess, time
    eng = tmp_path / "env with space" / "bin"; eng.mkdir(parents=True)
    log = tmp_path / "calls.log"
    fake = eng / "lbrain"; fake.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\n'); fake.chmod(0o755)
    written = dialin.write_templates(tmp_path / "hooks", engine=fake)
    hook = tmp_path / "hooks" / "lbrain-autosync.sh"
    body = hook.read_text()
    assert "__LBRAIN_BIN__" not in body and str(fake) in body
    hook.write_text(body.replace("__LBRAIN_SOURCE_DIRS__", "docs"))
    home = tmp_path / "home"; (home / ".lbrain").mkdir(parents=True)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "LBRAIN_HOME": str(home / ".lbrain")}  # no lbrain on PATH
    subprocess.run([str(hook)], input=json.dumps({"tool_input": {"file_path": str(tmp_path / "docs" / "a.md")}}),
                   text=True, env=env, check=True)
    for _ in range(50):
        if log.exists() and "embed" in log.read_text(): break
        time.sleep(0.1)
    assert log.exists() and "import" in log.read_text(), "the hook did not reach the engine"
    assert str(fake) in (tmp_path / "hooks" / "lbrain-recall-first.sh").read_text()
