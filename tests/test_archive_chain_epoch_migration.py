"""Moving a home to capture chains and back. The last release without chains writes an archive; a real epoch build by this
tree migrates it; that older release must still open, read and write the published index. A person who rolls back
depends on it. The older engine is exported from its release tag into the test's own folder."""
import json
import pathlib
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from lbrain import epoch, epoch_build

sys.path.insert(0, str(Path(__file__).parent))
BASELINE_TAG = "v0.1.14"   # the last release whose archives table has no chain columns
ADOPTION = str(pathlib.Path(__file__).resolve().parents[1])


@pytest.fixture
def baseline(tmp_path):
    """The older engine's package, exported from its tag. Without the tag a shallow clone skips; CI must fail, because
    this is the only test of a roll-back and a skip there would look green."""
    out = tmp_path / "baseline"
    out.mkdir()
    tar = subprocess.run(["git", "-C", ADOPTION, "archive", BASELINE_TAG, "lbrain"], capture_output=True)
    if tar.returncode != 0:
        why = f"cannot export {BASELINE_TAG}: {tar.stderr.decode(errors='replace').strip()[-300:]}"
        if os.environ.get("CI"):
            pytest.fail(why + " (the CI checkout needs the full history: fetch-depth: 0)")
        pytest.skip(why + " (run `git fetch --tags`)")
    subprocess.run(["tar", "-x", "-C", str(out)], input=tar.stdout, check=True)
    return out


def _run(pythonpath, code, env_extra=None):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(pythonpath)
    env.update(env_extra or {})
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120, cwd=str(pythonpath))
    assert p.returncode == 0, p.stderr[-2000:]
    return p.stdout


def test_epoch_build_migrates_staging_and_old_engine_opens_the_publish(tmp_path, monkeypatch, baseline):
    from test_epoch_build import _mk_home, _cfg, _seed_legacy
    home, srcs = _mk_home(tmp_path)
    _seed_legacy(home)
    root_db = home / "brain.db"

    # 1) the OLD engine writes the legacy archive (no chain columns exist)
    out = _run(baseline, f"""
import sqlite3, sqlite_vec
from lbrain.archive.storage import ArchiveStore
con = sqlite3.connect({str(root_db)!r}); con.row_factory = sqlite3.Row
con.enable_load_extension(True); sqlite_vec.load(con)
st = ArchiveStore(con)
st.insert_archive(txid="legacy-tx", namespace="private", title="legacy session",
                  snapshot="legacy snapshot", tags=[], n_bytes=10, created=1.0,
                  transport="local")
con.commit()
print([r[1] for r in con.execute("PRAGMA table_info(archives)")])
""")
    assert "kind" not in out, f"baseline unexpectedly has chain columns: {out}"

    # 2) a staged synthetic capture, so the sweep opens the archive store on
    #    the candidate (passphrase by env, as the hook would have it)
    monkeypatch.setenv("LBRAIN_ARCHIVE_PASSPHRASE", "synthetic-pass")
    from lbrain.spool import spool_capture
    from lbrain.config import Config as _Cfg
    _scfg = _Cfg(); _scfg.db_path = home / "brain.db"
    spool_capture(_scfg, home, b"## turn 1\nsynthetic\n", session_id="synthetic-f7",
                  title="synthetic-f7", namespace="private",
                  source_path="/tmp/synthetic-f7.jsonl")

    # 3) the patched engine builds; its staging subprocesses run the patched
    #    code through a shim binary, never the installed one
    shim = tmp_path / "lbrain-patched"
    shim.write_text(
        "#!/bin/sh\n"
        f"exec env PYTHONPATH={ADOPTION} {sys.executable} -c \"import sys; "
        "sys.argv=['lbrain']+sys.argv[1:]; from lbrain.cli import main; main()\" \"$@\"\n")
    shim.chmod(0o755)
    report = epoch_build.build(home, _cfg(home, srcs), lbrain_bin=str(shim))
    assert report["published"], report
    published = epoch.epoch_db(home, report["epoch_id"])
    cols = [r[1] for r in sqlite3.connect(str(published)).execute("PRAGMA table_info(archives)")]
    assert {"kind", "prev_txid", "result_hash", "total_bytes"} <= set(cols), cols

    # 4) the UNPATCHED engine opens the published epoch and reads/writes the
    #    old way (its INSERT names only the old columns; defaults carry rest)
    out = _run(baseline, f"""
import sqlite3, sqlite_vec
from lbrain.archive.storage import ArchiveStore
con = sqlite3.connect({str(published)!r}); con.row_factory = sqlite3.Row
con.enable_load_extension(True); sqlite_vec.load(con)
st = ArchiveStore(con)
row = st.get_archive("legacy-tx")
assert row is not None and row["title"] == "legacy session", row
st.insert_archive(txid="old-engine-tx", namespace="private", title="written by old engine",
                  snapshot="snap", tags=[], n_bytes=4, created=2.0, transport="local")
con.commit()
print("old engine ok")
""")
    assert "old engine ok" in out


def test_session_shred_on_an_epoch_home_takes_the_twin(tmp_path, monkeypatch):
    """`shred --session` on a home with epoch builds also removes the plaintext copy under captures/."""
    import json as _json
    from click.testing import CliRunner
    from lbrain.archive import cli as archive_cli
    from lbrain.archive.archiver import Archiver
    from lbrain.store import Store
    from test_epoch_build import _mk_home, _cfg, _seed_legacy
    home, srcs = _mk_home(tmp_path)
    _seed_legacy(home)
    monkeypatch.setenv("LBRAIN_ARCHIVE_PASSPHRASE", "synthetic-pass")
    from lbrain.spool import spool_capture
    from lbrain.config import Config as _Cfg
    _scfg = _Cfg(); _scfg.db_path = home / "brain.db"
    spool_capture(_scfg, home, b"## turn 1\nsynthetic epoch session\n",
                  session_id="synthetic-f7", title="synthetic-f7",
                  namespace="private", source_path="/tmp/synthetic-f7.jsonl")
    shim = tmp_path / "lbrain-patched"
    shim.write_text(
        "#!/bin/sh\n"
        f"exec env PYTHONPATH={ADOPTION} {sys.executable} -c \"import sys; "
        "sys.argv=['lbrain']+sys.argv[1:]; from lbrain.cli import main; main()\" \"$@\"\n")
    shim.chmod(0o755)
    report = epoch_build.build(home, _cfg(home, srcs), lbrain_bin=str(shim))
    assert report["published"], report
    published = epoch.epoch_db(home, report["epoch_id"])
    con = sqlite3.connect(str(published)); con.row_factory = sqlite3.Row
    rows = con.execute("SELECT txid FROM archives WHERE title='synthetic-f7'").fetchall()
    con.close()
    assert rows, "the sweep did not archive the staged capture"
    (home / "captures").mkdir(exist_ok=True)
    twin = home / "captures" / "captured-session-synthetic-f7.md"
    twin.write_text(f"---\ntxid: {_json.dumps(rows[-1]['txid'])}\n---\n\nFULL RENDERED TRANSCRIPT\n",
                    encoding="utf-8")
    monkeypatch.setattr(archive_cli, "CONFIG_DIR", home)
    import lbrain.config as _cfgmod
    monkeypatch.setattr(_cfgmod, "CONFIG_DIR", home)
    monkeypatch.setattr(_cfgmod, "CONFIG_PATH", home / "config.toml")   # the write guard reads db_path from it
    r = CliRunner().invoke(archive_cli.shred,
                           ["--session", "synthetic-f7", "--yes", "--namespace", "private"])
    assert not twin.exists(), f"the twin survived on an epoch home: {r.output}"
