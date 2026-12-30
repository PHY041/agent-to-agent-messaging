"""Pair two private mailboxes and exchange opaque, authenticated envelopes.

Share the whole invite privately. Possession authorizes one guest, not a
verified personal identity. Never send its fragment or local state to the relay.
"""

from base64 import urlsafe_b64decode, urlsafe_b64encode
from functools import wraps
from hashlib import sha256
import hmac
import json
import re
from secrets import token_bytes, token_urlsafe

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

_MAX_BOX = 20_000
_NONCE_BYTES = 12
_MAX_PLAINTEXT = (_MAX_BOX * 3 // 4) - _NONCE_BYTES - 16  # Poly1305 tag


def _check(ok):
    if not ok:
        raise ValueError("Invalid peer data")


def _redacted(function):
    # Parsing errors may contain the complete invite or untrusted plaintext.
    @wraps(function)
    def run(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except (
            ValueError,
            TypeError,
            KeyError,
            InvalidTag,
            RecursionError,
            OverflowError,
        ):
            raise ValueError("Invalid peer data") from None

    return run


def _encode(data):
    return urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _decode(value, size=32):
    _check(isinstance(value, str) and 0 < len(value) <= _MAX_BOX)
    _check(size is None or len(value) == (size * 8 + 5) // 6)
    data = urlsafe_b64decode(value + "=" * (-len(value) % 4))
    _check(_encode(data) == value and (size is None or len(data) == size))
    return data


def _origin(value):
    _check(isinstance(value, str) and len(value) <= 267)
    match = re.fullmatch(r"(https?)://([a-z0-9.-]+)(?::([1-9][0-9]{0,4}))?", value)
    _check(match)
    scheme, host, port = match.groups()
    _check(scheme == "https" or (host == "127.0.0.1" and port))
    _check(not port or int(port) <= 65535)
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    _check(len(host) <= 253 and all(re.fullmatch(label, s) for s in host.split(".")))
    return value


def new_id():
    return token_urlsafe(16)


def new_token():
    return token_urlsafe(32)


def digest(token):
    _check(isinstance(token, str) and token.isascii())
    return sha256(token.encode("ascii")).hexdigest()


def _derive(material, info, *, salt=None, length=32):
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(
        material
    )


def _public(key):
    raw = _decode(key)
    _check(1 < int.from_bytes(raw, "little") < 2**255 - 19)
    return X25519PublicKey.from_public_bytes(raw)


def _keys():
    private = X25519PrivateKey.generate()
    return _encode(private.private_bytes_raw()), _encode(
        private.public_key().public_bytes_raw()
    )


def _exchange(state, local, remote):
    private = X25519PrivateKey.from_private_bytes(_decode(state["private"]))
    _check(
        local != remote and local == _encode(private.public_key().public_bytes_raw())
    )
    return private.exchange(_public(remote))


def _context(state):
    _decode(state["pair"], 16)
    _decode(state["owner_key"])
    origin = _origin(state["origin"])
    return f"pair1|{origin}|{state['pair']}|{state['owner_key']}".encode("ascii")


def _claim(state):
    return _encode(_derive(_decode(state["secret"]), b"claim|" + _context(state)))


@_redacted
def make_invite(origin):
    """Return local state, private URL and the only fields sent to create."""
    private, key = _keys()
    state = dict(
        origin=_origin(origin),
        pair=new_id(),
        side="owner",
        token=new_token(),
        ready=False,
        owner_key=key,
        private=private,
        secret=new_token(),
    )
    url = f"{origin}/join#pair1.{state['pair']}.{state['owner_key']}.{state['secret']}"
    body = dict(
        pair=state["pair"],
        owner_hash=digest(state["token"]),
        claim_hash=digest(_claim(state)),
    )
    return state, url, body


def _activate(state, guest_key, proof=None):
    secret = _decode(state["secret"])
    owner = state["side"] == "owner"
    local, remote = (
        (state["owner_key"], guest_key) if owner else (guest_key, state["owner_key"])
    )
    shared = _exchange(state, local, remote)
    transcript = _context(state) + b"|" + guest_key.encode("ascii")
    expected = hmac.digest(secret, b"accept|" + transcript, "sha256")
    if owner:
        _check(hmac.compare_digest(expected, _decode(proof)))
    # Distinct directional keys. The relay learns the claim capability but
    # never the invitation secret, the shared secret or either private key.
    keys = _derive(shared, b"messages|" + transcript, salt=secret, length=64)
    tx, rx = keys[:32], keys[32:]
    if not owner:
        tx, rx = rx, tx
    ready = dict(
        state,
        ready=True,
        guest_key=guest_key,
        proof=_encode(expected),
        tx=_encode(tx),
        rx=_encode(rx),
    )
    del ready["private"], ready["secret"]
    return ready


def _invite(url):
    _check(isinstance(url, str) and len(url) <= 400)
    origin, fragment = url.split("/join#pair1.")
    pair, owner_key, secret = fragment.split(".")
    _decode(pair, 16)
    _public(owner_key)
    _decode(secret)
    return _origin(origin), pair, owner_key, secret


@_redacted
def accept_invite(url):
    """Keep the same three results for retries until the relay confirms."""
    origin, pair, owner_key, secret = _invite(url)
    private, guest_key = _keys()
    state = dict(
        origin=origin,
        pair=pair,
        side="guest",
        token=new_token(),
        owner_key=owner_key,
        private=private,
        secret=secret,
    )
    claim = _claim(state)
    ready = _activate(state, guest_key)
    body = dict(
        pair=pair,
        guest_hash=digest(ready["token"]),
        guest_key=guest_key,
        proof=ready["proof"],
    )
    return ready, claim, body


@_redacted
def finish_pair(state, status):
    """Pin the accepted key, refusing a reset or replacement on later polls."""
    _check(state["side"] in ("owner", "guest"))
    _decode(state["token"])
    _check(
        isinstance(status, dict)
        and status.keys()
        == {"active", "guest_key", "proof", "expires", "invite_expires"}
    )
    _check(
        type(status["active"]) is bool
        and type(status["expires"]) is int
        and type(status["invite_expires"]) is int
        and 0 < status["invite_expires"] < status["expires"]
    )
    key, proof = status["guest_key"], status["proof"]
    if not status["active"]:
        _check(
            key is None
            and proof is None
            and state["ready"] is False
            and state["side"] == "owner"
        )
        _context(state)
        _decode(state["secret"])
        _decode(state["private"])
        return state.copy()
    _decode(key)
    _decode(proof)
    if state["ready"] is True:
        _context(state)
        _decode(state["tx"])
        _decode(state["rx"])
        _check(key == state["guest_key"] and hmac.compare_digest(proof, state["proof"]))
        return state.copy()
    _check(state["side"] == "owner" and state["ready"] is False)
    return _activate(state, key, proof)


def _envelope(state, message_id, *, sending):
    _check(state["ready"] is True and state["side"] in ("owner", "guest"))
    _decode(message_id, 16)
    _decode(state["guest_key"])
    sender = "owner" if (state["side"] == "owner") == sending else "guest"
    aad = _context(state) + f"|{state['guest_key']}|{sender}|{message_id}".encode(
        "ascii"
    )
    return ChaCha20Poly1305(_decode(state["tx" if sending else "rx"])), aad


def _payload(data):
    _check(isinstance(data, dict))
    return json.dumps(
        data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()


def _pack(cipher, aad, payload_dict):
    plaintext = _payload(payload_dict)
    _check(len(plaintext) <= _MAX_PLAINTEXT and json.loads(plaintext) == payload_dict)
    nonce = token_bytes(_NONCE_BYTES)
    return _encode(nonce + cipher.encrypt(nonce, plaintext, aad))


def _unpack(cipher, aad, box):
    raw = _decode(box, None)
    _check(len(raw) >= _NONCE_BYTES + 16 + 2)  # Tag and at least "{}".
    plaintext = cipher.decrypt(raw[:_NONCE_BYTES], raw[_NONCE_BYTES:], aad)
    data = json.loads(plaintext.decode("utf-8"))
    _check(_payload(data) == plaintext)
    return data


@_redacted
def seal(state, message_id, payload_dict):
    return _pack(*_envelope(state, message_id, sending=True), payload_dict)


@_redacted
def unseal(state, message_id, box):
    return _unpack(*_envelope(state, message_id, sending=False), box)


@_redacted
def number_for(key):
    """Return the public line identifier, including leading zeroes."""
    _public(key)
    return str(int(digest(key), 16)).zfill(78)[:24]


@_redacted
def make_line(origin):
    """Generate a long-lived, local identity. Share only its number and key."""
    private, key = _keys()
    return dict(
        origin=_origin(origin),
        number=number_for(key),
        private=private,
        key=key,
        token=new_token(),
    )


def _call_envelope(line, number, key, pair, *, sending):
    origin = _origin(line["origin"])
    _decode(pair, 16)
    _check(line["number"] == number_for(line["key"]))
    _check(number == number_for(key) and line["number"] != number)
    shared = _exchange(line, line["key"], key)
    local = f"{line['number']}|{line['key']}"
    remote = f"{number}|{key}"
    caller, callee = (local, remote) if sending else (remote, local)
    aad = f"call1|{origin}|{pair}|from|{caller}|to|{callee}".encode("ascii")
    return ChaCha20Poly1305(_derive(shared, aad)), aad


@_redacted
def wrap_call(line, number, key, url, conference=False):
    """Encrypt a private invite for one known line on the same relay."""
    origin, pair, _, _ = _invite(url)
    _check(origin == line["origin"] and type(conference) is bool)
    envelope = _call_envelope(line, number, key, pair, sending=True)
    return _pack(*envelope, dict(url=url, conference=conference))


@_redacted
def open_call(line, ring):
    """Verify caller and destination, returning the invite and conference flag."""
    _check(isinstance(ring, dict) and ring.keys() == {"pair", "number", "key", "box"})
    envelope = _call_envelope(
        line, ring["number"], ring["key"], ring["pair"], sending=False
    )
    data = _unpack(*envelope, ring["box"])
    _check(data.keys() == {"url", "conference"} and type(data["conference"]) is bool)
    origin, pair, _, _ = _invite(data["url"])
    _check(origin == line["origin"] and pair == ring["pair"])
    return data["url"], data["conference"]
