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


def test_an_immutable_open_of_a_missing_database_creates_no_file(tmp_path):
    """`file:<path>?immutable=1` alone CREATES an empty file when the path is absent (sqlite's default mode is
    read-write-create); the identity command's coverage read did exactly that on a new home. With mode=ro it fails."""
    import sqlite3
    from lbrain.store import Store
    db = tmp_path / "epochs" / "brain.db"
    db.parent.mkdir()
    with pytest.raises(sqlite3.OperationalError):
        Store(db, embedding_dim=8, immutable=True)
    assert not db.exists()


def test_whoami_on_a_home_with_no_database_says_so_and_creates_nothing(tmp_path):
    import os, subprocess, sys
    home = tmp_path / "home"; home.mkdir()
    env = {k: v for k, v in os.environ.items() if k != "LBRAIN_CREATE_HOME"}
    env["LBRAIN_HOME"] = str(home)
    r = subprocess.run([sys.executable, "-c", "import sys;from lbrain.cli import main;sys.argv=['lbrain','whoami'];main()"],
                       env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-400:]
    assert "refusing to create one on a read" in r.stdout
    assert "Traceback" not in r.stdout + r.stderr
    assert not (home / "brain.db").exists()
