"""Check Agent Card discovery, structure and caching on a disposable peer."""

import argparse
import asyncio
import os
from pathlib import Path
import secrets
import tempfile
from unittest.mock import patch
from uuid import uuid4

from a2a_local import _mail_pair, listening
from mail_check import isolated_env


async def run(tck, python):
    modules = (
        "tests/compatibility/agent_card/test_agent_card.py",
        "tests/compatibility/agent_card/test_agent_card_caching.py",
    )
    if not python.is_file() or not all((tck / m).is_file() for m in modules):
        raise SystemExit("Check the TCK checkout and its Python interpreter.")
    with tempfile.TemporaryDirectory() as root:
        home = Path(root).resolve()
        with patch.dict(os.environ, isolated_env(home), clear=True):
            pair = _mail_pair(
                home / "demo.db",
                {
                    "name": "Counter",
                    "scope": str(uuid4()),
                    "incoming_context": str(uuid4()),
                },
            )
        async with listening(pair.role, pair, secrets.token_urlsafe(32)) as port:
            proc = await asyncio.create_subprocess_exec(
                str(python),
                "-B",
                "-s",
                "-m",
                "pytest",
                *modules,
                "--sut-host",
                f"http://127.0.0.1:{port}",
                "--transport",
                "jsonrpc",
                "--tb=short",
                "-v",
                "-rs",
                "-p",
                "no:cacheprovider",
                cwd=tck,
                stdin=asyncio.subprocess.DEVNULL,
                env=isolated_env(home),
            )
            try:
                return await asyncio.wait_for(proc.wait(), 45)
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tck", type=Path)
    parser.add_argument("python", type=Path, help="TCK virtual environment Python")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(run(args.tck.resolve(), args.python.absolute())))
