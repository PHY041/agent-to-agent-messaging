"""Check fixed installation markers. Discovery never launches or configures a client."""

from collections.abc import Iterable
import os
from pathlib import Path
import sys


SYSTEM_APPLICATIONS = Path("/Applications")
DSH_BUNDLE_CLI = Path("DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh")

# Stable name, display label, command basename, macOS application bundle.
_CLIENTS = (
    ("dsh", "DeepSeek Harness", "dsh", "DeepSeek Harness.app"),
    ("claude", "Claude", "claude", "Claude.app"),
    ("codex", "Codex", "codex", "Codex.app"),
    ("gemini", "Gemini CLI", "gemini", None),
    ("opencode", "OpenCode", "opencode", "OpenCode.app"),
    ("cursor", "Cursor", "cursor-agent", "Cursor.app"),
    ("chatgpt", "ChatGPT", None, "ChatGPT.app"),
    ("muse", "Meta Muse", None, "Muse.app"),
    ("ollama", "Ollama", "ollama", "Ollama.app"),
)


def _roots(entries):
    for entry in entries:
        root = Path(entry)
        if not root.is_absolute() or root.as_posix().startswith("//"):
            continue
        try:
            # Even an absolute PATH entry can point back to the working directory.
            if root.is_dir() and not root.samefile("."):
                yield root
        except (OSError, ValueError):
            continue


def _file(path, *, executable=False):
    try:
        return path.is_file() and (not executable or os.access(path, os.X_OK))
    except (OSError, ValueError):
        return False


def discover(
    *,
    path: str | None = None,
    home: Path | None = None,
    app_roots: Iterable[Path] | None = None,
) -> list[dict]:
    """Return all known clients, including those without a detected marker.

    Explicit app_roots replace both macOS application directories. Only metadata
    is checked. A matching filename does not prove identity or mailbox access.
    """
    if path is None:
        path = os.environ.get("PATH", "")
    if app_roots is None:
        app_roots = []
        if sys.platform == "darwin":
            home = Path(home) if home is not None else Path(os.environ.get("HOME", ""))
            app_roots = [SYSTEM_APPLICATIONS, home / "Applications"]

    bins = tuple(_roots(path.split(os.pathsep)))
    apps = tuple(_roots(app_roots))
    suffixes = (".exe", ".cmd", ".bat") if os.name == "nt" else ("",)
    clients = []
    for identifier, label, command, bundle in _CLIENTS:
        markers = []
        if command and any(
            _file(root / (command + suffix), executable=True)
            for root in bins
            for suffix in suffixes
        ):
            markers.append("path_cli")
        if bundle and any(
            _file(root / bundle / "Contents" / "Info.plist") for root in apps
        ):
            markers.append("mac_app")
        if identifier == "dsh" and any(
            _file(root / DSH_BUNDLE_CLI, executable=True) for root in apps
        ):
            markers.append("bundled_cli")
        clients.append(
            dict(id=identifier, label=label, installed=bool(markers), markers=markers)
        )
    return clients
