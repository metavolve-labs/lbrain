"""`capture --remote` asks for a permanent copy. It uploads the whole session once, says where a copy already is, and never
reports success when no copy was made. The remote is a stand-in; nothing leaves the machine."""
import re

import pytest
from click.testing import CliRunner
from lbrain.archive import archiver as am
from lbrain.archive import cli as ac
from lbrain.archive.storage import ArchiveStore
from lbrain.store import Store
from test_archive import PASS, _cfg

A = b"## turn 1\nhello there\n" * 20
B = A + b"## turn 2\nmore\n" * 20


class Home:
    def __init__(self, tmp_path, monkeypatch, remote):
        self.path = tmp_path
        self.cfg, _ = _cfg(tmp_path, monkeypatch)
        self.sent = sent = []

        class Remote(am.LocalTransport):
            name = "arweave-l1"

            def put(self, data, tags):
                sent.append(tags)
                return super().put(data, tags)

        monkeypatch.setattr(ac, "CONFIG_DIR", tmp_path)
        monkeypatch.setattr(ac.Config, "load", classmethod(lambda cls: self.cfg))
        monkeypatch.setattr(ac, "archive_passphrase", lambda: PASS)
        monkeypatch.setattr(ac, "_open", lambda cfg, write=False: self.store())
        if remote:
            monkeypatch.setattr(am, "make_transport", lambda cfg: Remote(tmp_path / "archive"))

    def store(self):
        return Store(self.path / "brain.db", embedding_dim=self.cfg.embedding_dim)

    def capture(self, data, *flags):
        f = self.path / "s.jsonl"
        f.write_bytes(data)
        return CliRunner().invoke(ac.capture, ["--from-file", str(f), "--session-id", "s", "--namespace", "private", *flags])

    def records(self):
        """Every record as (kind, transport, whole size, served, txid), after proving that each one rebuilds."""
        store = self.store()
        try:
            arch = ArchiveStore(store.db, self.cfg.embedding_dim)
            reader = am.Archiver(self.cfg, store, None, transport=am.LocalTransport(self.path / "archive"))
            hidden = arch.superseded_ids()
            rows = arch.session_records("s", "private")
            for r in rows:
                assert reader.retrieve_chain(r["txid"], PASS)[1]["complete"]
            return [(r["kind"], r["transport"], r["total_bytes"] or r["n_bytes"], r["archive_id"] not in hidden, r["txid"])
                    for r in rows]
        finally:
            store.close()


def _named(result):
    return re.search(r"LBRAIN-TXID (\S+)", result.output)[1]


def test_a_session_held_only_here_is_uploaded_whole_and_only_once(tmp_path, monkeypatch):
    home = Home(tmp_path, monkeypatch, remote=True)
    assert home.capture(A).exit_code == 0 and home.capture(B).exit_code == 0
    first = home.capture(B, "--remote")
    assert first.exit_code == 0 and [t["LBrain-Kind"] for t in home.sent] == ["full"]
    again = home.capture(B, "--remote")
    assert again.exit_code == 0 and len(home.sent) == 1 and "already on arweave-l1" in again.output
    rows = home.records()
    assert [r[:2] for r in rows] == [("anchor", "local"), ("delta", "local"), ("full", "arweave-l1")]
    assert _named(first) == _named(again) == rows[-1][4]
    assert [r[2] for r in rows if r[3]] == [len(B)]
    # The local chain goes on where it was.
    assert home.capture(B).exit_code == 0 and len(home.records()) == 3
    assert home.capture(B + A).exit_code == 0
    rows = home.records()
    assert rows[-1][:2] == ("delta", "local") and [r[2] for r in rows if r[3]] == [len(B + A)]


def test_a_shredded_remote_record_is_not_a_copy(tmp_path, monkeypatch):
    home = Home(tmp_path, monkeypatch, remote=True)
    txid = _named(home.capture(A, "--remote"))
    store = home.store()
    store.db.execute("UPDATE archives SET shredded = 1 WHERE txid = ?", (txid,))
    store.db.commit()
    store.close()
    assert home.capture(A, "--remote").exit_code == 0 and len(home.sent) == 2


@pytest.mark.parametrize("held", [False, True])
def test_without_a_remote_it_refuses_and_stores_nothing(tmp_path, monkeypatch, held):
    home = Home(tmp_path, monkeypatch, remote=False)
    if held:
        assert home.capture(A).exit_code == 0
    before = home.records()
    r = home.capture(A, "--remote")
    assert r.exit_code == 2 and "no remote transport is configured" in r.output and home.records() == before
