"""Hollow source root: the regression fixture of 2026-11-27, as run for the rework.

The original fixture with two changes: the strict-xfail markers on C and D are
plain tests now, and A and B, which pinned the old behaviour, are rewritten to
the fixed behaviour (superseded by C and D; expected, not a regression). E is
the unchanged control.
"""
import sys, shutil
from pathlib import Path
import pytest
sys.path.insert(0, str(Path(__file__).parent))
from test_epoch_build import _mk_home, _seed_legacy, _cfg   # read-only reuse
from lbrain import epoch_build

def _hollow(srcs):
    for f in Path(srcs[1]).glob("*.md"): f.unlink()

def test_A_hollow_refusal_offers_only_mount_check_or_delist(tmp_path):
    home, srcs = _mk_home(tmp_path, n_sources=2); _seed_legacy(home); epoch_build.build(home, _cfg(home, srcs))
    _hollow(srcs)
    with pytest.raises(epoch_build.EpochError) as e:
        epoch_build.build(home, _cfg(home, srcs))
    assert "enumerated EMPTY" in str(e.value)
    assert "check the mount, the path and the permissions" in str(e.value)

def test_B_flag_on_hollow_root_no_longer_publishes_without_it(tmp_path):
    home, srcs = _mk_home(tmp_path, n_sources=2); _seed_legacy(home); first = epoch_build.build(home, _cfg(home, srcs))
    _hollow(srcs)
    with pytest.raises(epoch_build.EpochError):
        epoch_build.build(home, _cfg(home, srcs), confirm_source_removed=(srcs[1],))

def test_C_expected_flag_refused_for_a_present_root(tmp_path):
    home, srcs = _mk_home(tmp_path, n_sources=2); _seed_legacy(home); epoch_build.build(home, _cfg(home, srcs))
    _hollow(srcs)
    with pytest.raises(epoch_build.EpochError) as e:
        epoch_build.build(home, _cfg(home, srcs), confirm_source_removed=(srcs[1],))
    # Also wanted: say WHY (the root still exists, so it was not
    # removed), not merely the generic EMPTY refusal.
    assert "PRESENT" in str(e.value) and "was not removed" in str(e.value)

def test_D_expected_hollow_message_does_not_invite_flag(tmp_path):
    home, srcs = _mk_home(tmp_path, n_sources=2); _seed_legacy(home); epoch_build.build(home, _cfg(home, srcs))
    _hollow(srcs)
    with pytest.raises(epoch_build.EpochError) as e:
        epoch_build.build(home, _cfg(home, srcs))
    assert "--confirm-source-removed" not in str(e.value)

def test_E_control_removed_root_with_flag_publishes(tmp_path):
    home, srcs = _mk_home(tmp_path, n_sources=2); _seed_legacy(home); epoch_build.build(home, _cfg(home, srcs))
    shutil.rmtree(srcs[1])
    with pytest.raises(epoch_build.EpochError, match="VANISHED"):
        epoch_build.build(home, _cfg(home, srcs))
    r = epoch_build.build(home, _cfg(home, srcs), confirm_source_removed=(srcs[1],))
    assert r["published"]
