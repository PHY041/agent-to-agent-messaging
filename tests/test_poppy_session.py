"""In-memory signed-out Session tests using only temporary test keys."""

from concurrent.futures import ThreadPoolExecutor
from importlib.util import find_spec
import unittest
from unittest.mock import patch

if any(find_spec(package) is None for package in ("jwt", "cryptography")):
    raise unittest.SkipTest("Install the optional Poppy dependencies")

from cryptography.hazmat.primitives.asymmetric import ec
import jwt

from poppy_session import pair


ORIGIN = "https://127.0.0.1:12345"
PATH = "/conversations"


class SessionTest(unittest.TestCase):
    def setUp(self):
        # Retain the disposable keys in the test only, to sign invalid claims.
        self.root = ec.generate_private_key(ec.SECP256R1())
        self.key = ec.generate_private_key(ec.SECP256R1())
        with patch.object(
            ec, "generate_private_key", side_effect=[self.root, self.key]
        ):
            self.agent, self.company = pair(ORIGIN)
        self.token = self.agent.headers("POST", PATH)["Poppy-Session"]
        decoded = jwt.decode_complete(
            self.token, self.key.public_key(), algorithms=["ES256"], audience=ORIGIN
        )
        self.header, self.claims = decoded["header"], decoded["payload"]
        self.delegation = jwt.decode_complete(
            self.header["poppy_dlg"], self.root.public_key(), algorithms=["ES256"]
        )

    def sign(self, *, claims=None, header=None, key=None):
        return jwt.encode(
            self.claims if claims is None else claims,
            key or self.key,
            algorithm="ES256",
            headers=self.header if header is None else header,
        )

    def reject(self, token, method="POST", url=PATH):
        with self.assertRaisesRegex(ValueError, "^invalid_session$"):
            self.company.verify(token, method, url)

    def test_fresh_proofs_for_one_signed_out_user(self):
        for algorithm in ("ES256", "PS384"):
            agent, verifier = pair(ORIGIN, delegation_alg=algorithm)
            headers = agent.headers("GET", ORIGIN + PATH + "?cursor=a#fragment")
            self.assertEqual(headers.keys(), {"Poppy-Session", "Poppy-Version"})
            self.assertEqual(headers["Poppy-Version"], "1.0")
            token = headers["Poppy-Session"]
            header = jwt.get_unverified_header(token)
            self.assertEqual(header["alg"], "ES256")
            self.assertEqual(header["typ"], "poppy-session+jwt")
            self.assertEqual(
                jwt.get_unverified_header(header["poppy_dlg"])["alg"], algorithm
            )
            self.assertEqual(verifier.verify(token, "GET", PATH), agent.identity)
            fresh = agent.headers("GET", PATH)["Poppy-Session"]
            self.assertEqual(
                verifier.verify(fresh, "GET", ORIGIN + PATH), agent.identity
            )
        self.assertEqual(
            self.delegation["payload"]["cnf"]["jwk"].keys(), {"kty", "crv", "x", "y"}
        )

    def test_loopback_and_target_binding(self):
        for target in (
            "http://127.0.0.1:12345",
            "https://agent.example",
            ORIGIN + "@example.org",
            ORIGIN + "/other",
            "https://127.0.0.1:65536",
        ):
            with self.subTest(target=target), self.assertRaises(ValueError):
                pair(target)
        for url in (
            "//other.example",
            "https://example.org",
            ORIGIN + "0/path",
            "http://127.0.0.1:12345" + PATH,
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.agent.headers("GET", url)
        self.reject(self.token, "GET")
        self.reject(self.token, url=PATH + "/wrong")
        self.reject(self.token, url="https://127.0.0.1:12346" + PATH)
        # A failed request must not consume the valid proof.
        self.assertEqual(
            self.company.verify(self.token, "POST", PATH), self.agent.identity
        )

    def test_atomic_replay_by_jti_even_for_a_new_signature(self):
        def consume(_):
            try:
                return self.company.verify(self.token, "POST", PATH)
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(
                list(pool.map(consume, range(8))).count(self.agent.identity), 1
            )
        self.reject(self.sign())

    def test_signed_invalid_claims_and_foreign_pair(self):
        other, _ = pair(ORIGIN)
        self.reject(other.headers("POST", PATH)["Poppy-Session"])
        self.reject(self.sign(key=self.root))
        self.reject(self.sign(header={"typ": "poppy-session+jwt"}, key=self.root))
        for change in (
            {"iss": "https://other.example/agent.json"},
            {"aud": [ORIGIN]},
            {"aud": ORIGIN + "/"},
            {"sub": other.identity.sub},
            {"agent_id": "other"},
            {"ath": "unexpected"},
            {"jti": ""},
            {"sid": "bad id"},
            {"iat": self.claims["iat"] + 3600},
            {"iat": str(self.claims["iat"])},
        ):
            with self.subTest(change=list(change)):
                self.reject(self.sign(claims=self.claims | change))
        for field in self.claims:
            with self.subTest(missing=field):
                self.reject(
                    self.sign(
                        claims={k: v for k, v in self.claims.items() if k != field}
                    )
                )

    def test_invalid_or_external_key_headers(self):
        with (
            patch("socket.getaddrinfo", side_effect=AssertionError),
            patch("socket.socket.connect", side_effect=AssertionError),
        ):
            for token in (None, "", "broken", "abc.def.ghi", "a" * 8193):
                self.reject(token)
            for change in (
                {"typ": "poppy-delegation+jwt"},
                {"kid": "other"},
                {"jku": "https://example.org/keys"},
                {"poppy_dlg": "bad"},
                {"poppy_dlg": self.token},
            ):
                self.reject(self.sign(header=self.header | change))

    def test_signed_invalid_delegations(self):
        payload = self.delegation["payload"]
        header = self.delegation["header"]
        jwk = payload["cnf"]["jwk"]
        for change, flags, signer in (
            ({"iss": "https://other.example/agent.json"}, {}, self.root),
            ({"exp": payload["iat"] + 86401}, {}, self.root),
            ({"exp": payload["iat"] - 1, "iat": payload["iat"] - 3600}, {}, self.root),
            ({"sub": self.agent.identity.sub}, {}, self.root),
            ({"cnf": {"jwk": jwk | {"d": "private"}}}, {}, self.root),
            ({}, {"typ": "poppy-session+jwt"}, self.root),
            ({}, {"kid": "other"}, self.root),
            ({}, {"jku": "https://example.org/keys"}, self.root),
            ({}, {}, self.key),
        ):
            compact = jwt.encode(
                payload | change, signer, algorithm="ES256", headers=header | flags
            )
            self.reject(self.sign(header=self.header | {"poppy_dlg": compact}))

    def test_expired_proof_and_pairing(self):
        with patch("poppy_session.time", return_value=self.claims["iat"] + 60):
            self.reject(self.token)
        with patch(
            "poppy_session.time", return_value=self.delegation["payload"]["exp"]
        ):
            with self.assertRaises(ValueError):
                self.agent.headers("POST", PATH)
