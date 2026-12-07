"""The heartbeat's box build lock: a beat may wait for it (LBRAIN_BUILD_LOCK_WAIT), and by default does not.

The heartbeat takes one box-wide lock before an epoch build. It used `flock -n` (try once, defer), which lets
a home that builds often starve every other home on the box. The line is now
`flock -w "${LBRAIN_BUILD_LOCK_WAIT:-0}" 9`. These tests pin three things:

1. the script takes the lock through that expression and no longer through `flock -n`;
2. unset or 0 behaves as before: a held lock is refused at once;
3. a positive wait takes the lock when the holder lets go inside the wait, and gives up when it does not.

2 and 3 run the same expression the script runs, against a real lock held by another process.
"""
from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "contrib" / "hooks" / "lbrain-heartbeat.sh"
LOCK_LINE = 'flock -w "${LBRAIN_BUILD_LOCK_WAIT:-0}" 9'

pytestmark = pytest.mark.skipif(shutil.which("flock") is None, reason="flock(1) is not installed")


def _hold(lock: Path, seconds: float) -> subprocess.Popen:
    """Hold the lock in another process for `seconds`; return once it is held."""
    ready = lock.with_suffix(".held")
    p = subprocess.Popen(
        ["bash", "-c", f'exec 9>"{lock}"; flock 9; : >"{ready}"; sleep {seconds}'])
    deadline = time.time() + 5
    while not ready.exists():
        assert time.time() < deadline, "the holder never took the lock"
        time.sleep(0.02)
    return p


def _try(lock: Path, wait: str | None) -> tuple[int, float]:
    """Run the script's own lock expression; return (exit status, seconds it took)."""
    env_line = "" if wait is None else f"LBRAIN_BUILD_LOCK_WAIT={wait}; "
    t0 = time.time()
    rc = subprocess.run(["bash", "-c", f'{env_line}exec 9>"{lock}"; {LOCK_LINE}'], timeout=30).returncode
    return rc, time.time() - t0


def test_the_script_takes_the_lock_through_the_settable_wait():
    text = SCRIPT.read_text()
    assert LOCK_LINE in text
    assert "flock -n 9" not in text


@pytest.mark.parametrize("wait", [None, "0"])
def test_default_is_one_try_and_a_held_lock_is_refused_at_once(tmp_path, wait):
    lock = tmp_path / "epoch-build.lock"
    holder = _hold(lock, 3)
    try:
        rc, took = _try(lock, wait)
    finally:
        holder.kill()
        holder.wait()
    assert rc != 0
    assert took < 1.5


def test_a_free_lock_is_taken_with_or_without_a_wait(tmp_path):
    lock = tmp_path / "epoch-build.lock"
    assert _try(lock, None)[0] == 0
    assert _try(lock, "5")[0] == 0


def test_a_wait_takes_the_lock_when_the_holder_lets_go_inside_it(tmp_path):
    lock = tmp_path / "epoch-build.lock"
    holder = _hold(lock, 1)
    try:
        rc, took = _try(lock, "10")
    finally:
        holder.wait()
    assert rc == 0
    assert took < 8


def test_a_wait_gives_up_when_the_holder_outlasts_it(tmp_path):
    lock = tmp_path / "epoch-build.lock"
    holder = _hold(lock, 6)
    try:
        rc, took = _try(lock, "1")
    finally:
        holder.kill()
        holder.wait()
    assert rc != 0
    assert 0.8 < took < 4
