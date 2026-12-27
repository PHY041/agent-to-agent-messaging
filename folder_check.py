"""Probe the local file operations used by file_peer without opening a mailbox."""

from contextlib import contextmanager
import os
from pathlib import Path
import stat
from tempfile import mkdtemp


_HINTS = {
    "folder": "Choose an existing private local directory, avoiding symbolic links.",
    "setup": "Check that you can create a private subdirectory and write files in it.",
    "publish": "Use a local filesystem with hard links for replies and receipts.",
    "conflict": "Choose a filesystem where a hard link cannot replace an existing file.",
    "read_back": "Choose a folder where completed files remain readable and unchanged.",
    "cleanup": "Inspect the temporary .handoff-check- directory before retrying.",
}


class FolderCheckFailed(Exception):
    def __init__(self, stage):
        self.report = dict(
            code="folder_check_failed",
            stage=stage,
            error="Could not verify local file handoffs.",
            hint=_HINTS[stage],
        )
        super().__init__(self.report["error"])


@contextmanager
def _step(stage):
    try:
        yield
    except (OSError, ValueError, NotImplementedError):
        raise FolderCheckFailed(stage) from None


def _same(path, original):
    if not os.path.samestat(path.lstat(), original):
        raise OSError("Entry changed")


def _write(path, data, owned):
    with path.open("xb") as stream:
        owned[path] = os.fstat(stream.fileno())
        stream.write(data)


def check_folder(path):
    with _step("folder"):
        if not path:
            raise ValueError("Missing path")
        parent = Path(path)
        info = parent.lstat()
        attributes = getattr(info, "st_file_attributes", 0)
        if (
            not stat.S_ISDIR(info.st_mode)
            or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError("Expected a local directory")

    with _step("setup"):
        folder = Path(mkdtemp(prefix=".handoff-check-", dir=parent))
        original = folder.lstat()
        if not stat.S_ISDIR(original.st_mode):
            raise OSError("Directory changed")

    owned = {}
    try:
        with _step("setup"):
            _same(parent, info)
            source = folder / "first"
            other = folder / "second"
            target = folder / "out"
            data = b"complete handoff\n"
            _write(source, data, owned)
            _write(other, b"different handoff\n", owned)

        # Mirror file_peer._publish. Close the file first and leave only the
        # published name for the reader, even when a second writer tries it.
        with _step("publish"):
            os.link(source, target)
            owned[target] = owned[source]
            _same(folder, original)
            _same(target, owned[source])
            _same(source, owned[source])
            source.unlink()
            del owned[source]
        with _step("conflict"):
            try:
                os.link(other, target)
            except FileExistsError:
                pass
            else:
                raise OSError("Overwrite allowed")
        with _step("read_back"):
            _same(target, owned[target])
            with target.open("rb") as stream:
                if stream.read(len(data) + 1) != data:
                    raise OSError("Incomplete file")
    finally:
        with _step("cleanup"):
            # Never scan the parent or recursively delete unexpected entries.
            _same(folder, original)
            for entry in owned:
                try:
                    current = entry.lstat()
                except FileNotFoundError:
                    continue
                if any(os.path.samestat(current, item) for item in owned.values()):
                    entry.unlink()
            folder.rmdir()
            _same(parent, info)

    return dict(
        scope="local_folder",
        hard_link=True,
        no_overwrite=True,
        read_back=True,
        cleanup=True,
    )
