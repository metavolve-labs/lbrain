"""Hollow source root: regression cases A-E plus two hollow-root tests.

C: --confirm-source-removed naming a PRESENT root is refused.
D: the hollow refusal never invites that flag.
B (the harm) is C applied to a hollow root; E (a truly removed root)
keeps working with the flag.
"""
from pathlib import Path
import shutil

import pytest

from lbrain import epoch, epoch_build
from test_epoch_build import _mk_home, _cfg, _seed_legacy


def _hollowed(tmp_path):
    home, srcs = _mk_home(tmp_path, n_sources=2)
    _seed_legacy(home)
    r1 = epoch_build.build(home, _cfg(home, srcs))
    assert r1["published"], r1
    for f in Path(srcs[1]).glob("*.md"):
        f.unlink()
    return home, srcs


def test_A_hollow_refused(tmp_path):
    home, srcs = _hollowed(tmp_path)
    with pytest.raises(epoch.EpochError, match="enumerated EMPTY"):
        epoch_build.build(home, _cfg(home, srcs))


def test_D_hollow_refusal_does_not_invite_the_flag(tmp_path):
    home, srcs = _hollowed(tmp_path)
    with pytest.raises(epoch.EpochError) as ei:
        epoch_build.build(home, _cfg(home, srcs))
    assert "--confirm-source-removed" not in str(ei.value)


def test_B_and_C_flag_on_a_present_hollow_root_is_refused(tmp_path):
    home, srcs = _hollowed(tmp_path)
    with pytest.raises(epoch.EpochError, match="PRESENT"):
        epoch_build.build(home, _cfg(home, srcs),
                          confirm_source_removed=(srcs[1],))
    assert epoch.current_epoch_id(home) is not None  # prior epoch still live


def test_C_flag_on_a_present_populated_root_is_refused(tmp_path):
    home, srcs = _mk_home(tmp_path, n_sources=2)
    _seed_legacy(home)
    assert epoch_build.build(home, _cfg(home, srcs))["published"]
    with pytest.raises(epoch.EpochError, match="PRESENT"):
        epoch_build.build(home, _cfg(home, srcs),
                          confirm_source_removed=(srcs[1],))


def test_E_removed_root_refused_then_published_with_the_flag(tmp_path):
    home, srcs = _mk_home(tmp_path, n_sources=2)
    _seed_legacy(home)
    assert epoch_build.build(home, _cfg(home, srcs))["published"]
    shutil.rmtree(srcs[1])
    with pytest.raises(epoch.EpochError, match="VANISHED"):
        epoch_build.build(home, _cfg(home, srcs))
    r = epoch_build.build(home, _cfg(home, srcs),
                          confirm_source_removed=(srcs[1],))
    assert r["published"] and r["docs"] == 2


def test_second_build_refuses_hollowed_root(tmp_path):
    home, srcs = _hollowed(tmp_path)
    with pytest.raises(epoch.EpochError, match="EMPTY"):
        epoch_build.build(home, _cfg(home, srcs))


def test_first_build_refuses_empty_root(tmp_path):
    home, srcs = _mk_home(tmp_path, n_sources=2)
    for f in Path(srcs[1]).glob("*.md"):
        f.unlink()
    _seed_legacy(home)
    with pytest.raises(epoch.EpochError, match="enumerated EMPTY"):
        epoch_build.build(home, _cfg(home, srcs))
