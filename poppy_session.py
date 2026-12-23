"""Paired, signed-out Poppy 1.0 Sessions for a disposable loopback test.

The synthetic client ID and public key are provisioned in memory in place of
CIMD/JWKS discovery. Never retrieve keys from a request. The caller checks the
HTTPS destination and version, and rejects access tokens and duplicate headers.
"""

from dataclasses import dataclass
from hashlib import sha256
import json
import re
from secrets import token_urlsafe
from threading import Lock
from time import time

from cryptography.hazmat.primitives.asymmetric import ec, rsa
import jwt
from jwt.algorithms import ECAlgorithm
from jwt.utils import base64url_encode

from poppy_discovery import domain


_CLIENT_ID = "https://agent.example/agent.json"
_FRESHNESS = 60


def _check(condition):
    if not condition:
        raise ValueError("invalid_session")


def _target(origin, url):
    # Poppy 5.2 follows DPoP: htu excludes the query and fragment.
    path = str(url).partition("#")[0].partition("?")[0].removeprefix(origin)
    _check(re.fullmatch(r"/(?!/)[!-~]*", path) and "\\" not in path)
    return origin + path


def _thumbprint(jwk):
    # RFC 7638, for the four public EC members only.
    canonical = json.dumps(jwk, sort_keys=True, separators=(",", ":")).encode()
    return base64url_encode(sha256(canonical).digest()).decode("ascii")


@dataclass(frozen=True)
class Identity:
    issuer: str
    sid: str
    sub: str


class _Agent:
    def __init__(self, origin, identity, key, header, expires):
        self._origin = origin
        self.identity = identity
        self._key = key
        self._header = header
        self._expires = expires

    def headers(self, method: str, url: str) -> dict[str, str]:
        """Sign a fresh request to a discovered conversation route."""
        now = int(time())
        _check(now < self._expires and re.fullmatch("[A-Z]+", method))
        claims = {
            "iss": self.identity.issuer,
            "aud": self._origin,
            "sid": self.identity.sid,
            "sub": self.identity.sub,
            "htm": method,
            "htu": _target(self._origin, url),
            "iat": now,
            "jti": token_urlsafe(16),
        }
        token = jwt.encode(claims, self._key, algorithm="ES256", headers=self._header)
        return {"Poppy-Version": "1.0", "Poppy-Session": token}


class _Verifier:
    def __init__(self, origin, sub, public_key, delegation_header):
        self._origin = origin
        self._sub = sub
        self._public_key = public_key
        self._delegation_header = delegation_header
        self._seen = {}
        self._lock = Lock()

    def _delegation(self, compact):
        _check(isinstance(compact, str))
        decoded = jwt.decode_complete(
            compact,
            self._public_key,
            algorithms=[self._delegation_header["alg"]],
            issuer=_CLIENT_ID,
        )
        _check(decoded["header"] == self._delegation_header)
        claims = decoded["payload"]
        _check(claims.keys() == {"iss", "cnf", "iat", "exp", "jti"})
        issued, expires = claims["iat"], claims["exp"]
        _check(type(issued) is int and type(expires) is int)
        _check(0 < expires - issued <= 86400 and claims["jti"])
        cnf = claims["cnf"]
        _check(isinstance(cnf, dict) and cnf.keys() == {"jwk"})
        jwk = cnf["jwk"]
        _check(isinstance(jwk, dict) and jwk.keys() == {"kty", "crv", "x", "y"})
        _check(jwk["kty"] == "EC" and jwk["crv"] == "P-256")
        _check(all(isinstance(jwk[k], str) for k in ("x", "y")))
        key = ECAlgorithm.from_jwk(jwk)
        _check(key != self._public_key and ECAlgorithm.to_jwk(key, as_dict=True) == jwk)
        return key, _thumbprint(jwk), issued, expires

    def verify(self, token: str, method: str, url: str) -> Identity:
        """Consume a Session JWT once, returning only authenticated identity."""
        try:
            _check(isinstance(token, str) and len(token) <= 8192)
            header = jwt.get_unverified_header(token)
            _check(header.keys() == {"typ", "kid", "alg", "poppy_dlg"})
            _check(header["typ"] == "poppy-session+jwt" and header["alg"] == "ES256")
            key, kid, issued, expires = self._delegation(header["poppy_dlg"])
            _check(header["kid"] == kid)
            claims = jwt.decode(
                token,
                key,
                algorithms=["ES256"],
                issuer=_CLIENT_ID,
                audience=self._origin,
                subject=self._sub,
                options={"strict_aud": True},
            )
            # This pair has one synthetic user and no account, agent ID or ath.
            _check(
                claims.keys()
                == {"iss", "aud", "sid", "sub", "htm", "htu", "iat", "jti"}
            )
            _check(
                re.fullmatch("[A-Z]+", method)
                and claims["htm"] == method
                and claims["htu"] == _target(self._origin, url)
            )
            _check(re.fullmatch(r"[A-Za-z0-9_-]{1,256}", claims["sid"]))
            iat, jti = claims["iat"], claims["jti"]
            _check(type(iat) is int and issued <= iat < expires and jti)
            with self._lock:
                now = int(time())
                _check(0 <= now - iat < _FRESHNESS and now < expires)
                self._seen = {
                    k: until for k, until in self._seen.items() if until > now
                }
                _check(jti not in self._seen)
                self._seen[jti] = iat + _FRESHNESS
            return Identity(claims["iss"], claims["sid"], claims["sub"])
        except (jwt.PyJWTError, TypeError, ValueError, RecursionError):
            raise ValueError("invalid_session") from None


def pair(origin: str, *, delegation_alg: str = "ES256") -> tuple[_Agent, _Verifier]:
    """Make a single-use test pairing. Only the delegated private key survives."""
    domain(origin)
    if delegation_alg == "ES256":
        root = ec.generate_private_key(ec.SECP256R1())
    elif delegation_alg == "PS384":
        root = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    else:
        raise ValueError("Unsupported delegation algorithm")

    identity = Identity(_CLIENT_ID, token_urlsafe(16), token_urlsafe(16))
    key = ec.generate_private_key(ec.SECP256R1())
    jwk = ECAlgorithm.to_jwk(key.public_key(), as_dict=True)
    header = {
        "typ": "poppy-delegation+jwt",
        "kid": token_urlsafe(16),
        "alg": delegation_alg,
    }
    now = int(time())
    expires = now + 900
    delegation = jwt.encode(
        {
            "iss": _CLIENT_ID,
            "cnf": {"jwk": jwk},
            "iat": now,
            "exp": expires,
            "jti": token_urlsafe(16),
        },
        root,
        algorithm=delegation_alg,
        headers=header,
    )
    session_header = {
        "typ": "poppy-session+jwt",
        "kid": _thumbprint(jwk),
        "poppy_dlg": delegation,
    }
    return (
        _Agent(origin, identity, key, session_header, expires),
        _Verifier(origin, identity.sub, root.public_key(), header),
    )
