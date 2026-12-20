"""K-0915 (2026-12-20): an in-process write-gate refusal inside a test lands in the test's own folder and never in
the user's real `~/.lbrain-refusals.log` (conftest `_refusal_log_in_the_test_folder`)."""
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from lbrain.write_gates import WriteGateError, check_write_target


def _state(p: Path):
    try:
        st = p.stat()
    except FileNotFoundError:
        return None
    return (st.st_size, st.st_mtime_ns)


def test_an_in_process_refusal_lands_in_the_test_folder_and_not_in_the_real_log(tmp_path, monkeypatch,
                                                                                  _refusal_log_in_the_test_folder):
    monkeypatch.delenv("LBRAIN_SEAT", raising=False)
    real_log = Path(os.path.expanduser("~")) / ".lbrain-refusals.log"   # the process HOME, unpatched
    before = _state(real_log)
    home = tmp_path / "named"; home.mkdir()
    with pytest.raises(WriteGateError):
        check_write_target(SimpleNamespace(db_path=tmp_path / "foreign" / "brain.db"), home)
    assert _state(real_log) == before                                   # size and mtime unchanged (or still absent)
    log = _refusal_log_in_the_test_folder
    assert log.is_file() and str(home.resolve()) in log.read_text(encoding="utf-8") and "REFUSED write" in log.read_text()


def test_a_test_that_points_home_elsewhere_keeps_its_own_log(tmp_path, monkeypatch, _refusal_log_in_the_test_folder):
    monkeypatch.delenv("LBRAIN_SEAT", raising=False)
    mine = tmp_path / "userhome"; mine.mkdir()
    monkeypatch.setenv("HOME", str(mine))
    with pytest.raises(WriteGateError):
        check_write_target(SimpleNamespace(db_path=tmp_path / "foreign" / "brain.db"), mine)
    assert (mine / ".lbrain-refusals.log").is_file() and not _refusal_log_in_the_test_folder.exists()
