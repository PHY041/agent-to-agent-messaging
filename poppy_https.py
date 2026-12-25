"""Poppy demo transports for in-process HTTP or disposable loopback HTTPS."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address
from pathlib import Path
from socket import AF_INET, SOCK_STREAM, socket
import ssl
import tempfile

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
import httpx
import uvicorn


HOST = "127.0.0.1"


def credentials(root):
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(timezone.utc)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, HOST)])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(seconds=30))
        .not_valid_after(now + timedelta(minutes=5))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ip_address(HOST))]), False
        )
        .sign(key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    certificate = root / "test.pem"
    certificate.write_bytes(cert.public_bytes(pem))
    with tempfile.NamedTemporaryFile(dir=root, delete=False) as secret:
        secret.write(
            key.private_bytes(
                pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            )
        )
    # A new client context starts without system or environment trust roots.
    trust = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    trust.load_verify_locations(cafile=str(certificate))
    return certificate, secret.name, trust


@asynccontextmanager
async def in_process(build_app):
    """Use an HTTPS origin for Session verification without binding it or using TLS."""
    origin = f"https://{HOST}:54321"
    async with httpx.AsyncClient(
        base_url=origin,
        trust_env=False,
        follow_redirects=False,
        transport=httpx.ASGITransport(app=build_app(origin)),
    ) as client:
        yield origin, client


@asynccontextmanager
async def loopback(build_app):
    """Serve one test app without installing signal handlers or opening a public port."""
    with tempfile.TemporaryDirectory() as tmp, socket(AF_INET, SOCK_STREAM) as sock:
        sock.bind((HOST, 0))
        port = sock.getsockname()[1]
        origin = f"https://{HOST}:{port}"
        app = build_app(origin)
        if not callable(app):
            raise TypeError("Expected an ASGI application")
        cert, key, trust = credentials(Path(tmp))
        config = uvicorn.Config(
            app,
            host=HOST,
            port=port,
            ssl_certfile=str(cert),
            ssl_keyfile=key,
            ws="none",
            lifespan="off",
            proxy_headers=False,
            workers=1,
            log_config=None,
            access_log=False,
            timeout_graceful_shutdown=2,
        )
        config.load()
        server = uvicorn.Server(config)
        server.lifespan = config.lifespan_class(config)

        async def restrict(request):
            url = request.url
            if (
                url.scheme != "https"
                or url.host != HOST
                or url.port != port
                or url.userinfo
                or request.headers.get("host") != f"{HOST}:{port}"
                or "sni_hostname" in request.extensions
            ):
                raise ValueError("Only the temporary HTTPS origin is allowed")

        try:
            await asyncio.wait_for(server.startup(sockets=[sock]), 5)
            async with httpx.AsyncClient(
                base_url=origin,
                verify=trust,
                trust_env=False,
                follow_redirects=False,
                max_redirects=0,
                event_hooks={"request": [restrict]},
            ) as client:
                yield origin, client
        finally:
            if server.started:
                await asyncio.wait_for(server.shutdown(), 5)
