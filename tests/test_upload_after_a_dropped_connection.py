"""An archive upload survives a dropped connection without ever posting a second transaction.

2026-12-11 and 2026-12-29: one SSL end-of-file cost a night of a seat's records. The real arweave library runs here against
a listener on this machine that takes the request and then closes the connection, before or after it has kept the post.
"""
import http.server
import json
import threading

import pytest

pytest.importorskip("arweave")
from arweave import arweave_lib  # noqa: E402

from lbrain.archive import archiver as a  # noqa: E402


class Gateway:
    """Takes ids once, as the network does. ``script`` holds one word per POST; after it runs out every POST is 'ok'."""

    def __init__(self, posts=(), gets=()):
        self.posts, self.gets = list(posts), list(gets)
        self.sent, self.landed, self.chunks = [], set(), []
        me = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def answer(self, code, body=""):
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body.encode())

            def do_GET(self):
                if self.path.endswith("/status"):
                    ok = self.path.split("/")[2] in me.landed
                    return self.answer(202 if ok else 404)
                if me.gets and me.gets.pop(0) == "drop":
                    return self.connection.close()
                self.answer(200, "A" * 64 if "anchor" in self.path else "1000")

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                word = me.posts.pop(0) if me.posts else "ok"
                if self.path == "/chunk":
                    if word == "drop":
                        return self.connection.close()
                    me.chunks.append(int(body["offset"]))
                    return self.answer(200, "{}")
                me.sent.append(body["id"])
                if word == "drop":
                    return self.connection.close()
                if word == "keep-then-drop":
                    me.landed.add(body["id"])
                    return self.connection.close()
                if word == "refuse" or (word == "400-if-known" and body["id"] in me.landed):
                    return self.answer(400, '{"error": "no"}')
                known = body["id"] in me.landed
                me.landed.add(body["id"])
                self.answer(208 if known else 200, "{}")

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.handle_error = lambda *_: None
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()


@pytest.fixture(scope="module")
def jwk():
    from cryptography.hazmat.primitives.asymmetric import rsa
    from jose import jwk as j
    from cryptography.hazmat.primitives import serialization as s

    pem = rsa.generate_private_key(65537, 2048).private_bytes(s.Encoding.PEM, s.PrivateFormat.PKCS8, s.NoEncryption())
    return {k: (v.decode() if isinstance(v, bytes) else v) for k, v in j.construct(pem, "RS256").to_dict().items()}


@pytest.fixture
def run(jwk, monkeypatch):
    made = []

    def go(posts=(), gets=(), size=1000):
        g = Gateway(posts, gets)
        made.append(g)
        monkeypatch.setattr(arweave_lib, "API_URL", g.url)
        waits = []
        monkeypatch.setattr(a.time, "sleep", waits.append)
        t = a.ArweaveL1Transport("", g.url)
        t._wallet = arweave_lib.Wallet.from_data(jwk)
        try:
            out = t.put(b"x" * size, {"App-Name": "test"})
        except Exception as e:  # noqa: BLE001 - the test reads it
            out = e
        return g, out, waits

    yield go
    for g in made:
        g.srv.shutdown()


def test_nothing_dropped_posts_once(run):
    g, txid, waits = run()
    assert g.sent == [txid] and g.landed == {txid} and waits == []


@pytest.mark.parametrize("word", ["drop", "keep-then-drop"])
def test_the_same_transaction_is_sent_again(run, word):
    g, txid, waits = run(posts=[word])
    assert g.sent == [txid, txid]            # one id, twice: never a second transaction
    assert g.landed == {txid} and waits == [a.DROP_WAITS_S[0]]


def test_it_landed_and_the_second_send_is_refused(run):
    g, txid, _ = run(posts=["keep-then-drop", "400-if-known"])
    assert isinstance(txid, str) and g.landed == {txid} and len(set(g.sent)) == 1


def test_a_refusal_is_not_tried_again(run):
    g, err, waits = run(posts=["refuse"])
    assert isinstance(err, RuntimeError) and "refused" in str(err) and len(g.sent) == 1 and waits == []
    assert "not known" not in str(err)


def test_a_refusal_after_a_drop_that_did_not_land_is_a_failure(run):
    g, err, _ = run(posts=["drop", "refuse"])
    assert isinstance(err, RuntimeError) and g.landed == set() and len(g.sent) == 2
    assert "not known" in str(err) and g.sent[0] in str(err)


def test_it_gives_up_and_names_the_id(run):
    n = len(a.DROP_WAITS_S)
    g, err, waits = run(posts=["drop"] * 9)
    assert len(g.sent) == n + 1 and len(set(g.sent)) == 1 and waits == list(a.DROP_WAITS_S)
    assert g.sent[0] in str(err) and "not known" in str(err)


@pytest.mark.parametrize("gets", [["drop"], ["ok", "drop"]])
def test_a_drop_before_anything_is_posted(run, gets):
    g, txid, waits = run(gets=gets)
    assert g.sent == [txid] and len(waits) == 1


def test_a_large_upload_goes_on_at_the_chunk_that_dropped(run):
    g, txid, _ = run(posts=["ok", "ok", "drop"], size=700_000)
    assert g.sent == [txid] and len(g.chunks) == len(set(g.chunks)) == 3


def test_a_large_upload_whose_header_landed_still_sends_every_chunk(run):
    g, txid, _ = run(posts=["keep-then-drop", "400-if-known"], size=700_000)
    assert isinstance(txid, str) and g.landed == {txid} and len(g.chunks) == 3


def test_the_key_is_on_disk_before_the_first_byte_goes_up(jwk, monkeypatch, tmp_path):
    """A post that landed while every reply was lost can be opened by the id the error names (CTO, 2026-12-30)."""
    from types import SimpleNamespace

    from lbrain.archive import crypto

    g = Gateway(posts=["keep-then-drop"] * 9)
    monkeypatch.setattr(arweave_lib, "API_URL", g.url)
    monkeypatch.setattr(a.time, "sleep", lambda _: None)
    t = a.ArweaveL1Transport("", g.url)
    t._wallet = arweave_lib.Wallet.from_data(jwk)
    bodies, real = [], t._prepare_and_sign
    monkeypatch.setattr(t, "_prepare_and_sign", lambda tx, data: (bodies.append(data), real(tx, data)))
    arc = object.__new__(a.Archiver)         # only the upload half is under test: no store, no index
    arc.cfg, arc.transport, arc.keystore = SimpleNamespace(), t, crypto.Keystore(tmp_path / "keys")
    with pytest.raises(RuntimeError) as e:
        arc.archive(b"the night's records", title="t", passphrase="p")
    g.srv.shutdown()
    (txid,) = g.landed
    assert txid in str(e.value)
    assert crypto.decrypt(bodies[0], arc.keystore.get(txid), "p") == b"the night's records"
