"""Small JSON files in a private POSIX directory, addressed by fixed names."""

from contextlib import contextmanager
import json
import os
from secrets import token_hex
import stat

from file_drop import read_object
from link import require


def check_directory(folder, directory):
    info = os.fstat(directory)
    require(
        info.st_uid == os.getuid()
        and not info.st_mode & 0o077
        and os.path.samestat(info, os.lstat(folder)),
        "Private folder unavailable or changed",
    )


@contextmanager
def private_directory(folder):
    """Keep reads, publication and cleanup in the same directory across review."""
    require(os.name == "posix", "Use a private POSIX folder")
    directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        check_directory(folder, directory)
        yield directory
    finally:
        os.close(directory)


def read_at(directory, name):
    # Do not follow links or block on a pipe in place of a JSON file.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with open(
        name, "rb", opener=lambda path, _: os.open(path, flags, dir_fd=directory)
    ) as stream:
        require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode), "Expected a file")
        return read_object(stream)


def publish_at(directory, name, data, *, before_link=None):
    """Close a complete private file before exposing its final name once."""
    temp = f".poppy-{token_hex(12)}.tmp"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf8") as stream:
            # A restrictive umask can make a successful publication unreadable.
            require(os.fstat(fd).st_mode & stat.S_IRUSR, "Owner read access required")
            json.dump(data, stream, ensure_ascii=False)
        if before_link:
            before_link()
        os.link(
            temp,
            name,
            src_dir_fd=directory,
            dst_dir_fd=directory,
            follow_symlinks=False,
        )
    finally:
        os.unlink(temp, dir_fd=directory)
