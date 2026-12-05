"""A read through open_store on a legacy home whose folder exists but holds no brain.db must fail with the
reason, not create an empty database. A write (or `lbrain init`) still creates it."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from lbrain import epoch
from lbrain.store import HomeMissingError


def _cfg(home: Path):
    return SimpleNamespace(db_path=home / "brain.db", embedding_dim=8)


def test_a_read_refuses_and_creates_nothing(tmp_path, monkeypatch):
    home = tmp_path / "home"; home.mkdir()
    monkeypatch.delenv("LBRAIN_CREATE_HOME", raising=False)
    monkeypatch.setattr("lbrain.config.CONFIG_DIR", home)
    with pytest.raises(HomeMissingError):
        epoch.open_store(_cfg(home))
    assert not (home / "brain.db").exists()
    assert list(home.iterdir()) == []


def test_init_may_still_create(tmp_path, monkeypatch):
    home = tmp_path / "home"; home.mkdir()
    monkeypatch.setenv("LBRAIN_CREATE_HOME", "1")
    monkeypatch.setattr("lbrain.config.CONFIG_DIR", home)
    s = epoch.open_store(_cfg(home)); s.close()
    assert (home / "brain.db").exists()
