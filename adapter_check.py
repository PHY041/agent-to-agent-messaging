"""Check optional demo imports and report failures without exposing peer data."""

from dataclasses import dataclass
from importlib import import_module
from importlib.util import find_spec
import json
import os


@dataclass
class PoppyProgress:
    """One CLI run owns this marker, including work in the paired review task."""

    stage: str | None = None
    published_replies: int = 0


_RELAY_STEPS = {
    "a2a_card": "Check the A2A Agent Card, JSON-RPC endpoint and advertised text skill.",
    "a2a_rpc": "Check SendMessage authorization and the JSON-RPC reply context.",
    "a2a_retry": "Check that the same A2A request returns the original reply on replay.",
    "a2a_accept": "Check the returned reply against the original local question and its status.",
}

A2A_EXCHANGE_HINTS = {
    **_RELAY_STEPS,
    "a2a_prepare": "Check that the sender can save the local question and build its A2A request.",
}

_POPPY_HINTS = {
    "poppy_start": "Check Poppy startup and temporary directory access.",
    "poppy_discovery": "Check the Poppy discovery document, origin and signed-out endpoint.",
    "poppy_send": "Check that the signed request and its retry return the same conversation ID.",
    "poppy_receipt": "Check for one accepted user message at the request cursor.",
    "mailbox_reply": "Run python link.py demo to check local delivery and reply IDs.",
    "a2a_start": "Check the paired A2A service startup and adapter environment.",
    **_RELAY_STEPS,
    "poppy_reply": "Check for one matching company reply and no extra event at the next cursor.",
    "poppy_close": "Check the final cursor and the conversation's closed state.",
    "cleanup": "Check that the temporary clients, services and mailbox files can close.",
}

_EXCHANGE_HINTS = {
    "exchange_input": "Stopped before sending. Check the private folder and inputs. If events.json exists, run python poppy_local.py --inspect-exchange DIR.",
    "exchange_changed": "The conversation closed. Check the original folder, question and request before sharing any reply.",
    "exchange_publish": "The conversation closed but export is unconfirmed. Run python poppy_local.py --inspect-exchange DIR on the original directory before retrying.",
}

_WATCH_HINTS = {
    **_POPPY_HINTS,
    "watch_setup": "Use a new empty private directory owned by this user on a POSIX host.",
    "watch_question": "Check directory access and whether question.json already exists.",
    "watch_request_1": "Check the first request's format, ID, code and sum against question.json.",
    "watch_request_1_timeout": "Timed out waiting for a complete muse-1.json. Check the writer and its folder access.",
    "watch_request_2": "Check the second request's format, ID suffix, code and answer against the first exchange.",
    "watch_request_2_timeout": "Timed out waiting for a complete muse-2.json. Check whether the writer read the first event.",
    "watch_publish_1": "Check the first reply and whether events-1.json could be published without overwriting a file.",
    "watch_publish_2": "Check the second reply and whether events-2.json could be published without overwriting a file.",
    "watch_receipt": "Check the final receipt's ID, code and integer answer against the second exchange.",
    "watch_receipt_timeout": "Timed out waiting for a complete receipt.json. Check whether the writer read the second event.",
}


@dataclass(frozen=True)
class Demo:
    command: str
    requirements: tuple[str, ...]
    modules: tuple[str, ...]
    adapters: tuple[str, ...]

    def import_issue(self) -> list[str] | None:
        """None means ready. An empty list means discovery or import failed."""
        try:
            missing = [name for name in self.modules if find_spec(name) is None]
            if missing:
                return missing
            # A top-level package can exist but lack an API, native library
            # or transitive dependency required by the selected adapter.
            for name in self.adapters:
                import_module(name)
        except Exception:
            # Never include arbitrary import errors or paths in setup instructions.
            return []
        return None

    def check_imports(self, *, only=False):
        issue = self.import_issue()
        if issue is not None:
            raise SystemExit(json.dumps(self.setup_error(issue, only=only)))

    def setup_error(self, missing, *, only=False):
        windows = os.name == "nt"
        launcher = "py -3.11" if windows else "python3.11"
        python = "./.venv/Scripts/python.exe" if windows else "./.venv/bin/python"
        install = " ".join(f"-r requirements-{name}.txt" for name in self.requirements)
        retry = f"{python} {self.command}"
        if only:
            retry += " --check-deps"
        return dict(
            code="missing_adapter_dependencies" if missing else "adapter_import_failed",
            error="Optional modules are missing."
            if missing
            else "Adapter import failed.",
            check="not_run",
            missing_modules=missing,
            hint="Use a fresh Python 3.11 environment in the checkout. "
            "The retry omits private file arguments.",
            setup=[
                f"{launcher} -m venv .venv",
                f"{python} -m pip install {install}",
            ],
            retry=retry,
        )

    def report_imports(self):
        print(json.dumps(dict(check="imports_ok", demo="not_run")))

    def run_error(
        self,
        *,
        files=False,
        in_memory=False,
        stage=None,
        published_replies=None,
        sender=None,
    ):
        report = dict(
            code="adapter_run_failed",
            check="failed",
            error="The local demo failed after the import check.",
        )
        if files and type(published_replies) is int and 0 <= published_replies <= 2:
            report["published_replies"] = published_replies
            hint = "Check private folder permissions and exchange state."
            if type(stage) is str and stage in _WATCH_HINTS:
                report["stage"] = stage
                hint = _WATCH_HINTS[stage]
            hint += " Check existing event files before retrying. Do not resend automatically."
        elif files and type(stage) is str and stage in _EXCHANGE_HINTS:
            report["stage"] = stage
            hint = _EXCHANGE_HINTS[stage] + " Do not resend automatically."
        elif files:
            hint = (
                "Check private folder permissions and exchange state. "
                "Watch mode requires a fresh empty directory on a POSIX host."
            )
        elif (
            sender in ("Counter", "Sorter")
            and type(stage) is str
            and stage in A2A_EXCHANGE_HINTS
        ):
            report.update(stage=stage, sender=sender)
            hint = A2A_EXCHANGE_HINTS[stage]
            if in_memory:
                hint += " This in-memory run uses no listener."
        elif type(stage) is str and stage in _POPPY_HINTS:
            report["stage"] = stage
            hint = _POPPY_HINTS[stage]
            if in_memory:
                hint += " This in-memory run uses no listener."
            elif stage in ("poppy_start", "a2a_start"):
                hint += " Check loopback access or run the demo separately with --in-memory."
        elif in_memory:
            hint = "Check the in-memory adapter dependencies and temporary directory access."
        else:
            hint = "Check loopback access and the Python environment used by the demo."
            if self is A2A:
                hint += (
                    " To test without listeners, run python a2a_local.py --in-memory."
                )
        return json.dumps(dict(report, hint=hint))


_HTTP = ("httpx", "starlette", "uvicorn")
_A2A = ("a2a_mail", "a2a_peer", "a2a_service", "uvicorn", "sse_starlette")
_POPPY = ("poppy_session", "poppy_https", "poppy_service")
A2A = Demo("a2a_local.py", ("a2a",), ("a2a", "sse_starlette", *_HTTP), _A2A)
POPPY = Demo("poppy_local.py", ("poppy",), ("jwt", "cryptography", *_HTTP), _POPPY)
RELAY = Demo(
    "poppy_local.py --a2a",
    ("poppy", "a2a"),
    tuple(dict.fromkeys(POPPY.modules + A2A.modules)),
    (*_POPPY, *_A2A, "poppy_a2a"),
)
REPLAY = Demo("bench_a2a_replay.py", ("a2a",), ("a2a",), ("a2a_mail",))
