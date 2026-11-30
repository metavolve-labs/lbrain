"""A first build must not fetch the tokenizer's vocabulary from the internet.

Measured 2026-11-30 on a clean account: a first build contacted TWO hosts, the
embedding model's and openaipublic.blob.core.windows.net (tiktoken's cl100k_base
vocabulary). The vocabulary ships in the package; tiktoken still checks its hash.
"""

from __future__ import annotations

import socket
import tempfile

import pytest


def test_tokenizer_loads_with_no_network_and_no_cache(tmp_path, monkeypatch):
    import tiktoken.registry
    from lbrain import index

    monkeypatch.delenv("TIKTOKEN_CACHE_DIR", raising=False)
    monkeypatch.delenv("DATA_GYM_CACHE_DIR", raising=False)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))      # an empty default cache
    monkeypatch.setattr(tiktoken.registry, "ENCODINGS", {})
    monkeypatch.setattr(index, "_ENCODER", None)

    def no_network(*a, **k):
        raise OSError("network use in a test that must not need it")
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setattr(socket.socket, "connect", no_network)

    enc = index._encoder()
    assert enc.decode(enc.encode("hello world")) == "hello world"


def test_loading_leaves_the_callers_environment_as_it_was(monkeypatch):
    import os
    import tiktoken.registry
    from lbrain import index

    monkeypatch.delenv("TIKTOKEN_CACHE_DIR", raising=False)
    monkeypatch.setattr(tiktoken.registry, "ENCODINGS", {})
    monkeypatch.setattr(index, "_ENCODER", None)
    index._encoder()
    assert "TIKTOKEN_CACHE_DIR" not in os.environ


def test_a_callers_own_cache_setting_is_respected(tmp_path, monkeypatch):
    import os
    from lbrain import index

    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(tmp_path))
    assert index._bundled_vocab_dir_if_wanted() is None
