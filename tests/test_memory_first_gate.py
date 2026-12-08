"""Memory first: the hook must see the reads an agent actually makes.

Measured 2026-11-30 in a founder's own test: asked "Which flag do deploys use?",
the agent answered with its Read tool and a `cat`. The shipped recall hook was wired
on Bash only and fired on grep/rg/ag/ack only, so nothing reminded it, and nothing
could have blocked it, even in block mode. The answer came from a file whose decision
a later note had superseded.
"""

from __future__ import annotations

import json
import os
import subprocess
import time

import pytest

from lbrain import dialin


@pytest.fixture
def gate(tmp_path):
    """A project (the indexed source), a brain home, and the ready hook in block mode."""
    proj = tmp_path / "proj"; (proj / "docs").mkdir(parents=True)
    (proj / "README.md").write_text("# readme\n\nDeploys use --fast.\n")
    (proj / "docs" / "deploys.md").write_text("# deploys\n\nSuperseded: use --safe.\n")
    other = tmp_path / "elsewhere"; other.mkdir(); (other / "x.md").write_text("x\n")
    (proj / "secrets").mkdir(); (proj / "secrets" / "keys.md").write_text("k\n")
    (proj / ".claude").mkdir(); (proj / ".claude" / "settings.json").write_text("{}\n")
    (proj / ".mcp.json").write_text("{}\n")
    for i in range(12):
        (proj / "docs" / f"n{i}.md").write_text(f"note {i}\n")
    home = tmp_path / "brain"; home.mkdir(); (home / "brain.db").write_bytes(b"x" * 64)
    fake = tmp_path / "bin" / "lbrain"; fake.parent.mkdir(); fake.write_text("#!/bin/sh\nexit 0\n"); fake.chmod(0o755)
    dialin.write_templates(tmp_path / "h", engine=fake, sources=[proj], recall_mode="block",
                           left_out=[str(proj / "secrets") + "/"])
    hook = tmp_path / "h" / "lbrain-recall-first.sh"
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path), "LBRAIN_HOME": str(home)}

    def fire(tool, tool_input, *, arg=None, session="s1", cwd=None, extra_env=None):
        payload = {"tool_name": tool, "tool_input": tool_input, "session_id": session, "cwd": str(cwd or proj)}
        r = subprocess.run([str(hook)] + ([arg] if arg else []), input=json.dumps(payload), text=True,
                           capture_output=True, env={**env, **(extra_env or {})})
        return r.returncode, r.stderr

    return type("G", (), {"fire": staticmethod(fire), "proj": proj, "other": other, "home": home, "hook": hook})


def test_a_read_tool_under_the_source_is_blocked_before_any_consult(gate):
    rc, err = gate.fire("Read", {"file_path": str(gate.proj / "README.md")})
    assert rc == 2 and "memory first" in err and "query" in err


def test_grep_and_glob_tools_are_seen_with_and_without_a_path(gate):
    assert gate.fire("Grep", {"pattern": "fast", "path": str(gate.proj / "docs")})[0] == 2
    assert gate.fire("Grep", {"pattern": "fast"})[0] == 2            # no path: the working directory
    assert gate.fire("Glob", {"pattern": "**/*.md"}, session="g2")[0] == 2


def test_a_shell_cat_of_a_relative_file_is_blocked(gate):
    assert gate.fire("Bash", {"command": "cat README.md"})[0] == 2
    assert gate.fire("Bash", {"command": f"head -n 5 {gate.proj}/docs/deploys.md"})[0] == 2
    assert gate.fire("Bash", {"command": "grep -r fast docs"})[0] == 2


def test_reads_outside_the_source_are_never_touched(gate):
    assert gate.fire("Read", {"file_path": str(gate.other / "x.md")})[0] == 0
    assert gate.fire("Bash", {"command": f"cat {gate.other}/x.md"})[0] == 0
    assert gate.fire("Bash", {"command": "cat /etc/hostname"})[0] == 0       # in the project, reading elsewhere
    assert gate.fire("Grep", {"pattern": "x", "path": str(gate.other)})[0] == 0
    sibling = gate.proj.parent / "proj-private"; sibling.mkdir(); (sibling / "a.md").write_text("a\n")
    assert gate.fire("Read", {"file_path": str(sibling / "a.md")})[0] == 0, "a look-alike sibling folder matched"


def test_writes_and_other_shell_commands_are_never_touched(gate):
    assert gate.fire("Write", {"file_path": str(gate.proj / "new.md"), "content": "x"})[0] == 0
    assert gate.fire("Edit", {"file_path": str(gate.proj / "README.md")})[0] == 0
    assert gate.fire("Bash", {"command": "git status"})[0] == 0
    assert gate.fire("Bash", {"command": "python3 build.py"})[0] == 0


def test_a_consult_through_the_tool_opens_the_gate_for_that_session_only(gate):
    read = ("Read", {"file_path": str(gate.proj / "README.md")})
    assert gate.fire(*read)[0] == 2
    assert gate.fire("mcp__lbrain__lair_query", {"query": "which flag"}, arg="stamp")[0] == 0
    assert gate.fire(*read)[0] == 0, "the consult did not open the gate"
    assert gate.fire("Bash", {"command": "cat docs/n1.md"})[0] == 0
    assert gate.fire("Read", {"file_path": str(gate.proj / "docs" / "n2.md")}, session="another")[0] == 2, \
        "one session's consult opened another's gate"
    assert (gate.home / ".recall-stamp-s1").read_bytes() == b"", "the stamp must hold a time and nothing else"


def test_a_consult_through_the_command_line_opens_it_too(gate):
    assert gate.fire("Bash", {"command": "/x/venv/bin/lbrain query 'which flag do deploys use'"}, arg="stamp")[0] == 0
    rc, err = gate.fire("Read", {"file_path": str(gate.proj / "README.md")})
    assert rc == 0 and err == "", "an open gate must be silent"
    # a command that only mentions the word is not a consult
    assert gate.fire("Bash", {"command": "echo lbrain is nice"}, arg="stamp", session="s9")[0] == 0
    assert gate.fire("Read", {"file_path": str(gate.proj / "README.md")}, session="s9")[0] == 2


def test_the_consult_goes_stale(gate):
    gate.fire("mcp__lbrain__lair_search", {"query": "--safe"}, arg="stamp")
    stamp = gate.home / ".recall-stamp-s1"
    assert stamp.exists()
    old = time.time() - 31 * 60; os.utime(stamp, (old, old))
    assert gate.fire("Read", {"file_path": str(gate.proj / "README.md")})[0] == 2
    rc, err = gate.fire("Read", {"file_path": str(gate.proj / "docs" / "n3.md")}, extra_env={"LBRAIN_FIRST_WINDOW_MIN": "60"})
    assert rc == 0 and err == ""


def test_the_escape_needs_words_not_a_bare_one(gate):
    assert gate.fire("Bash", {"command": "LBRAIN_OK=1 cat README.md"})[0] == 2
    rc, err = gate.fire("Bash", {"command": 'LBRAIN_OK="which flag do deploys use" cat docs/n4.md'})
    assert rc == 0 and err == ""


def test_warn_is_the_default_and_the_environment_overrides_the_file(gate, tmp_path):
    dialin.write_templates(tmp_path / "w", engine=tmp_path / "bin" / "lbrain", sources=[gate.proj])   # default: warn
    hook = tmp_path / "w" / "lbrain-recall-first.sh"
    payload = json.dumps({"tool_name": "Read", "tool_input": {"file_path": str(gate.proj / "README.md")},
                          "session_id": "w1", "cwd": str(gate.proj)})
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path), "LBRAIN_HOME": str(gate.home)}
    r = subprocess.run([str(hook)], input=payload, text=True, capture_output=True, env=env)
    assert r.returncode == 0 and "memory first" in r.stderr, "warn mode must remind and let the read run"
    r = subprocess.run([str(hook)], input=payload, text=True, capture_output=True, env={**env, "LBRAIN_FIRST_MODE": "block"})
    assert r.returncode == 2
    rc, err = gate.fire("Read", {"file_path": str(gate.proj / "docs" / "n5.md")}, extra_env={"LBRAIN_FIRST_MODE": "warn"})
    assert rc == 0 and "memory first" in err


def test_no_brain_home_means_no_stamp_is_created(gate, tmp_path):
    gone = tmp_path / "no-such-home"
    gate.fire("mcp__lbrain__lair_query", {"query": "q"}, arg="stamp", extra_env={"LBRAIN_HOME": str(gone)})
    assert not gone.exists()


def test_garbage_input_never_blocks(gate):
    for raw in ("", "not json", "[]", '{"tool_name": "Read"}', '{"tool_name": "Read", "tool_input": "x"}'):
        r = subprocess.run([str(gate.hook)], input=raw, text=True, capture_output=True,
                           env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(gate.home.parent),
                                "LBRAIN_HOME": str(gate.home)})
        assert r.returncode == 0, raw


def test_the_snippet_wires_both_halves(tmp_path):
    dialin.write_templates(tmp_path / "h")
    s = json.loads((tmp_path / "h" / "claude-code-settings-snippet.json").read_text())
    pre = s["hooks"]["PreToolUse"][0]
    assert pre["matcher"] == "Bash|Read|Grep|Glob"
    posts = {p["matcher"]: p["hooks"][0]["command"] for p in s["hooks"]["PostToolUse"]}
    assert posts["Bash|mcp__lbrain__.*"].endswith("lbrain-recall-first.sh stamp")
    assert posts["Write|Edit"].endswith("lbrain-autosync.sh")


def test_an_unknown_mode_is_refused(tmp_path):
    with pytest.raises(ValueError):
        dialin.write_templates(tmp_path / "h", recall_mode="strict")


# --- the security read of 2026-12-01: what the gate must never block -------------------

def test_a_left_out_path_is_never_gated(gate):
    """The memory cannot answer for a folder the person left out; sending the agent there is a dead end."""
    assert gate.fire("Read", {"file_path": str(gate.proj / "secrets" / "keys.md")})[0] == 0
    assert gate.fire("Bash", {"command": "cat secrets/keys.md"})[0] == 0
    assert gate.fire("Grep", {"pattern": "k", "path": str(gate.proj / "secrets")})[0] == 0
    (gate.proj / "secrets-notes").mkdir(); (gate.proj / "secrets-notes" / "a.md").write_text("a\n")
    assert gate.fire("Read", {"file_path": str(gate.proj / "secrets-notes" / "a.md")})[0] == 2, \
        "a folder that only starts like the left-out one was let through"


def test_the_gates_own_files_and_the_agents_settings_are_never_gated(gate):
    """A person must always be able to read and remove the gate."""
    assert gate.fire("Read", {"file_path": str(gate.hook)})[0] == 0
    assert gate.fire("Read", {"file_path": str(gate.home / "config.toml")})[0] == 0
    assert gate.fire("Read", {"file_path": str(gate.proj / ".claude" / "settings.json")})[0] == 0
    assert gate.fire("Bash", {"command": "cat .mcp.json"})[0] == 0
    assert gate.fire("Bash", {"command": "cat .claude/settings.json"})[0] == 0


def test_a_missing_or_unbuilt_memory_opens_the_gate_and_says_so(gate, tmp_path):
    read = ("Read", {"file_path": str(gate.proj / "README.md")})
    rc, err = gate.fire(*read, extra_env={"LBRAIN_HOME": str(tmp_path / "no-home")})
    assert rc == 0 and "missing or not built" in err
    empty = tmp_path / "empty-home"; empty.mkdir()
    rc, err = gate.fire(*read, extra_env={"LBRAIN_HOME": str(empty)})
    assert rc == 0 and "missing or not built" in err
    (empty / "brain.db").write_bytes(b"")                       # a zero-byte file is not a built memory
    assert gate.fire(*read, extra_env={"LBRAIN_HOME": str(empty)})[0] == 0
    dialin.write_templates(tmp_path / "noeng", engine=tmp_path / "bin" / "absent", sources=[gate.proj], recall_mode="block")
    r = subprocess.run([str(tmp_path / "noeng" / "lbrain-recall-first.sh")],
                       input=json.dumps({"tool_name": "Read", "tool_input": {"file_path": str(gate.proj / "README.md")},
                                         "session_id": "e1", "cwd": str(gate.proj)}),
                       text=True, capture_output=True,
                       env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "LBRAIN_HOME": str(gate.home)})
    assert r.returncode == 0 and "missing or not built" in r.stderr, "no engine on this machine must open the gate"


def test_the_same_path_is_refused_once_then_only_reminded(gate):
    read = ("Read", {"file_path": str(gate.proj / "README.md")})
    assert gate.fire(*read)[0] == 2
    rc, err = gate.fire(*read)
    assert rc == 0 and "memory first" in err, "one nudge, not a wall"
    assert gate.fire("Read", {"file_path": str(gate.proj / "docs" / "n6.md")})[0] == 2, "a different path is its own first time"
    kept = (gate.home / ".recall-refused-s1").read_text()
    assert "README" not in kept and str(gate.proj) not in kept, "the refused list must hold hashes, never paths"


def test_the_refusal_names_the_off_switch_and_echoes_nothing_from_the_call(gate):
    evil = gate.proj / "docs" / "$(touch pwned) `id` ;rm -rf ~ <b>x<b>.md"
    evil.write_text("x\n")
    rc, err = gate.fire("Read", {"file_path": str(evil)})
    assert rc == 2
    assert "LBRAIN_FIRST_MODE=warn" in err and "--recall-first warn" in err
    assert "pwned" not in err and "<b>" not in err and str(gate.proj) not in err
    assert not (gate.proj / "pwned").exists() and not (gate.proj.parent / "pwned").exists()
    rc, err = gate.fire("Bash", {"command": 'cat README.md; echo "$(touch pwned2)"'}, session="x2")
    assert "pwned2" not in err and not (gate.proj / "pwned2").exists()


def test_templates_write_the_left_out_list(tmp_path):
    out = dialin.write_templates(tmp_path / "h", left_out=["/a/b/secrets/", "relative/ignored"])
    lo = tmp_path / "h" / "lbrain-left-out.txt"
    assert lo in out and lo.read_text() == "/a/b/secrets/\n"
    dialin.write_templates(tmp_path / "h")
    assert lo.read_text() == "", "a re-run with nothing left out must not keep a stale list"


def test_the_hooks_embedded_code_compiles():
    """A broken escape in the template makes the hook exit 0 on everything: silent, and no gate at all."""
    h = dialin.HOOK_RECALL_FIRST
    a = h.index("<<'LBRAIN_HOOK_PY'"); a = h.index("\n", a) + 1; b = h.index("\nLBRAIN_HOOK_PY", a)
    compile(h[a:b], "hook-python", "exec")


def test_after_three_refusals_with_no_consult_the_session_only_reminds(gate):
    """A hook cannot tell whether anybody is there. Three refusals unanswered is the bound that needs no signal."""
    for i in range(3):
        assert gate.fire("Read", {"file_path": str(gate.proj / "docs" / f"n{i}.md")}, session="t3")[0] == 2
    rc, err = gate.fire("Read", {"file_path": str(gate.proj / "docs" / "n7.md")}, session="t3")
    assert rc == 0 and "memory first" in err
    assert gate.fire("Read", {"file_path": str(gate.proj / "docs" / "n8.md")}, session="other")[0] == 2, \
        "the bound is per session"


def test_a_reminder_reaches_the_model_on_the_channel_a_harness_hands_it(gate):
    """Measured 2026-12-03 on Claude Code and 2026-12-07 on Codex CLI: with exit 0 the stderr reminder reaches
    no request the model sees. Warn mode must also print ONE JSON document on stdout carrying additionalContext
    (the form both harnesses place beside the tool call), decide no permission, and echo nothing from the call."""
    payload = {"tool_name": "Read", "tool_input": {"file_path": str(gate.proj / "docs" / "n7.md")},
               "session_id": "w1", "cwd": str(gate.proj)}
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(gate.home.parent), "LBRAIN_HOME": str(gate.home),
           "LBRAIN_FIRST_MODE": "warn"}
    r = subprocess.run([str(gate.hook)], input=json.dumps(payload), text=True, capture_output=True, env=env)
    assert r.returncode == 0 and "memory first" in r.stderr            # the person at the terminal still sees it
    hso = json.loads(r.stdout)["hookSpecificOutput"]                    # stdout is exactly one JSON document
    assert hso["hookEventName"] == "PreToolUse" and "permissionDecision" not in hso
    ctx = hso["additionalContext"]
    assert "query" in ctx and "search" in ctx and "LBRAIN_OK=" in ctx and len(ctx) < 1500
    assert "n7.md" not in ctx and str(gate.proj) not in ctx              # nothing from the call


def test_a_block_prints_no_json_and_a_stamp_or_an_open_gate_prints_nothing(gate):
    payload = {"tool_name": "Read", "tool_input": {"file_path": str(gate.proj / "README.md")}, "session_id": "b1", "cwd": str(gate.proj)}
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(gate.home.parent), "LBRAIN_HOME": str(gate.home)}
    r = subprocess.run([str(gate.hook)], input=json.dumps(payload), text=True, capture_output=True, env=env)
    assert r.returncode == 2 and r.stdout == ""                          # block: the stderr text is the channel
    consult = {"tool_name": "mcp__lbrain__lair_query", "tool_input": {"query": "deploy flag"}, "session_id": "b1", "cwd": str(gate.proj)}
    s = subprocess.run([str(gate.hook), "stamp"], input=json.dumps(consult), text=True, capture_output=True, env=env)
    assert s.returncode == 0 and s.stdout == ""                          # the PostToolUse half never speaks (no second reminder)
    again = subprocess.run([str(gate.hook)], input=json.dumps(payload), text=True, capture_output=True,
                           env={**env, "LBRAIN_FIRST_MODE": "warn"})
    assert again.returncode == 0 and again.stdout == ""                  # asked already: nothing to say
