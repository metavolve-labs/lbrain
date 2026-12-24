"""The heartbeat's build line carries the peak memory of its largest process, and measuring it changes no build outcome."""
import os
import re
import subprocess
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[1] / "contrib" / "hooks" / "lbrain-heartbeat.sh"


def beat(tmp_path, build, *, timeout="20", path=None, kill_after="30"):
    home = tmp_path / "home"
    (home / "epochs" / "e1").mkdir(parents=True)
    (home / "epochs" / "e1" / "brain.db").write_bytes(b"x")
    (home / "epochs" / "CURRENT").write_text("e1")
    (home / "config.toml").write_text("")
    staging = home / "capture-staging"
    staging.mkdir()
    (staging / "a.meta.json").write_text("{}")
    (staging / "a.transcript").write_text("t")
    fake = tmp_path / "lbrain"
    fake.write_text('#!/usr/bin/env bash\n[ "$1 $2" = "epoch build" ] || exit 0\n' + build + "\n")
    fake.chmod(0o755)
    watch = tmp_path / "watch"
    watch.mkdir()
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "TMPDIR": str(tmp_path), "LBRAIN_HOME": str(home), "LBRAIN_BIN": str(fake),
           "LBRAIN_WATCH_DIRS": str(watch), "LBRAIN_BUILD_LOCK": str(tmp_path / "build.lock"), "LBRAIN_BUILD_TIMEOUT": timeout}
    hook = HOOK
    if path:
        hook = tmp_path / "hook.sh"
        hook.write_text(HOOK.read_text().replace("/usr/bin/time", path).replace("--kill-after=30", f"--kill-after={kill_after}"))
    subprocess.run(["bash", str(hook), "--cron"], env=env, timeout=60, check=False, capture_output=True)
    return (home / "heartbeat.log").read_text()


needs_gnu_time = pytest.mark.skipif(
    subprocess.run("/usr/bin/time -q -f %M sh -c 'kill -9 $$'", shell=True, capture_output=True).returncode != 137, reason="no GNU time")
HOLD = "python3 -c 'import sys, time; x = bytearray(200 * 2**20); time.sleep(float(sys.argv[1]))'"


@needs_gnu_time
@pytest.mark.parametrize("build, timeout, line", [
    (f"exec {HOLD} 0", "20", r"build ok in \d+s"),
    (f"{HOLD} 0; exit 7", "20", r"BUILD FAILED rc=7 after \d+s"),
    (f"exec {HOLD} 30", "3", r"BUILD KILLED at the 3s timeout after \d+s"),
])
def test_every_build_line_carries_the_peak(tmp_path, build, timeout, line):
    log = beat(tmp_path, build, timeout=timeout)
    peak = re.search(line + r" peak_proc=(\d+)MB", log)
    assert peak, log
    assert 200 <= int(peak[1]) < 400


@needs_gnu_time
def test_the_peak_is_the_largest_process_not_the_total(tmp_path):
    log = beat(tmp_path, f"{HOLD} 2 & {HOLD} 2 & wait")
    peak = re.search(r"build ok in \d+s peak_proc=(\d+)MB", log)
    assert peak, log
    assert 200 <= int(peak[1]) < 400


def test_without_gnu_time_the_build_still_runs(tmp_path):
    log = beat(tmp_path, "exit 0", path="/nonexistent/time")
    assert re.search(r"build ok in \d+s$", log, re.M), log


def test_a_failed_build_keeps_its_exit_code(tmp_path):
    assert "BUILD FAILED rc=7" in beat(tmp_path, "exit 7")


def test_a_build_over_the_limit_is_still_called_killed(tmp_path):
    assert "BUILD KILLED at the 1s timeout" in beat(tmp_path, "exec sleep 20", timeout="1")


def test_an_old_gnu_time_does_not_turn_a_killed_build_into_a_failed_one(tmp_path):
    """GNU time before 1.9 returns the bare signal number for a killed child. The probe must reject it."""
    old = tmp_path / "old-time"
    old.write_text("""#!/usr/bin/env python3
import subprocess, sys
a = sys.argv[1:]
out = None
while a and a[0].startswith("-"):
    if a[0] == "-q": a = a[1:]
    else:
        if a[0] == "-o": out = a[1]
        a = a[2:]
rc = subprocess.call(a)
if out: open(out, "w").write("1024\\n")
sys.exit(-rc if rc < 0 else rc)
""")
    old.chmod(0o755)
    # Ignores TERM, so the timeout has to KILL it and is itself reported as killed.
    build = "trap '' TERM; end=$((SECONDS + 60)); while [ $SECONDS -lt $end ]; do sleep 0.2; done"
    assert "--kill-after=30" in HOOK.read_text()
    log = beat(tmp_path, build, timeout="1", path=str(old), kill_after="2")
    assert "BUILD KILLED at the 1s timeout" in log and "BUILD FAILED" not in log, log
