"""One session that only grows, captured in random order: on time, late, repeated, or whole as an engine without chains
writes it. After every step the largest state captured so far is the one served, on both routes; a repeat stores nothing;
at the end every record rebuilds to exactly the state it stands for."""
import hashlib
import random

import pytest
from test_archive import PASS
from test_archive_chain import TITLE, _arc, _lines


@pytest.mark.parametrize("seed", range(20))
def test_the_largest_state_is_served_whatever_the_order(tmp_path, monkeypatch, seed):
    rnd = random.Random(seed)
    arc, store = _arc(tmp_path, monkeypatch)
    seen, log = [], []
    try:
        for _ in range(rnd.randint(4, 9)):
            n, whole = rnd.choice(range(5, 55, 5)), rnd.random() < 0.25
            log.append((n, whole))
            before = len(arc.astore.session_records(TITLE, "private"))
            if whole:
                arc.archive(_lines(0, n), title=TITLE, passphrase=PASS, force_extractive=True, skip_if_exists=True)
            else:
                r = arc.archive_capture(_lines(0, n), title=TITLE, passphrase=PASS, force_extractive=True,
                                        anchor_every_records=2)
                if n in seen:
                    assert r.skipped and len(arc.astore.session_records(TITLE, "private")) == before, log
            seen.append(n)
            rows = arc.astore.session_records(TITLE, "private")
            for route in ("record", "vector"):
                hidden = arc.astore.superseded_ids(route)
                served = [r["total_bytes"] or r["n_bytes"] for r in rows if r["archive_id"] not in hidden]
                assert served == [len(_lines(0, max(seen)))], (route, log)
        for r in rows:
            data, report = arc.retrieve_chain(r["txid"], PASS)
            assert report["complete"] and hashlib.sha256(data).hexdigest() == r["source_hash"], log
    finally:
        store.close()
