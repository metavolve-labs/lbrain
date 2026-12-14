"""Ed25519 private keys never reach the index: the PKCS#8 PEM block (header and one-line body), the body alone, and a raw
32-byte key in base64 or base64url next to an "ed25519" marker are redacted, on one line and in documents."""
import base64

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from lbrain import identity


def _key():
    k = Ed25519PrivateKey.generate()
    pem = k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    raw = k.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
    return pem, raw


def test_the_pkcs8_pem_block_is_redacted_whole():
    pem, _ = _key()
    body = pem.splitlines()[1]
    out = identity.redact_secrets("before\n" + pem + "after")
    assert body not in out and "BEGIN PRIVATE KEY" not in out
    assert out.splitlines()[0] == "before" and out.splitlines()[-1] == "after"


def test_the_pkcs8_body_alone_is_redacted():
    pem, _ = _key()
    body = pem.splitlines()[1]
    assert body not in identity.redact_secrets("key body " + body)
    assert body not in identity._redact("key body " + body)


def test_a_raw_key_near_an_ed25519_marker_is_redacted_in_both_alphabets():
    for _ in range(20):                                          # enough draws that '/' and '+' (and '-', '_') appear
        _, raw = _key()
        for enc in (base64.b64encode(raw).decode(), base64.urlsafe_b64encode(raw).rstrip(b"=").decode()):
            for line in (f"ed25519 private key: {enc}", f'"ed25519_private": "{enc}"', f"ED25519={enc}"):
                out = identity.redact_secrets(line)
                assert enc not in out, line
                for piece in enc.replace("/", " ").replace("+", " ").split():
                    if len(piece) >= 12:
                        assert piece not in out, (line, piece)


def test_text_without_a_key_is_unchanged():
    line = "the agent signs with ed25519; fingerprint ed25519:0ae89176b4bd7cb74fe6decd7602229b"
    assert identity.redact_secrets(line) == line


def test_a_public_key_near_the_marker_is_redacted_too():
    """Known and intended: a public key has the same shape as a raw private key, so it goes as well."""
    pub = Ed25519PrivateKey.generate().public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    b64u = base64.urlsafe_b64encode(pub).decode().rstrip("=")
    line = '{"alg": "Ed25519", "public_key": "' + b64u + '"}'
    out = identity.redact_secrets(line)
    assert b64u not in out and "Ed25519" in out
