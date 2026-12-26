"""Two-turn, time-limited file bridge for a live, file-capable personal agent.

No terminal input, general-purpose commands, network destinations or real accounts.
The remote text can only invoke the arithmetic test below.
"""

import asyncio
import json
import os
from pathlib import Path
import re
from secrets import randbelow, token_hex
from tempfile import NamedTemporaryFile
from time import monotonic

from adapter_check import PoppyProgress
from file_drop import read_file
from link import require


def publish(folder, filename, data):
    """Publish a complete file once. Do not follow or replace an existing target."""
    with NamedTemporaryFile("w", encoding="utf8", dir=folder) as temp:
        json.dump(data, temp, ensure_ascii=False)
        temp.flush()
        os.link(temp.name, folder / filename)


async def wait_file(path, deadline):
    """Wait for a new, stable JSON object from a desktop file writer."""

    def remaining():
        budget = deadline - monotonic()
        if budget <= 0:
            raise TimeoutError(f"No complete {path.name} before deadline")
        return budget

    while True:
        remaining()
        if path.is_symlink():
            raise ValueError("Symlink in exchange")
        if path.exists():
            require(
                path.is_file() and path.stat().st_size <= 16384, "Invalid input file"
            )
            try:
                before = path.stat()
                await asyncio.sleep(min(0.2, remaining()))
                remaining()
                current = path.stat()
                if (before.st_ino, before.st_size, before.st_mtime_ns) != (
                    current.st_ino,
                    current.st_size,
                    current.st_mtime_ns,
                ):
                    continue
                data = read_file(path)
                remaining()
                return data
            except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
                pass
        await asyncio.sleep(min(0.25, remaining()))


def challenge_sum(text, code, expected):
    match = re.fullmatch(
        r"([A-F0-9]{8}) *\| *([0-9]{1,3}) *\| *([1-9][0-9]) *\+ *([1-9][0-9])(?: *= *\?)?",
        text,
    )
    require(
        match and match[1] == code and int(match[2]) == expected,
        "Missing or mismatched receipt",
    )
    return int(match[3]) + int(match[4])


def request_sum(body, rid, code, expected):
    """Bind a desktop request to the previous challenge, live or offline."""
    msg = body.get("message")
    require(
        set(body) == {"id", "message"}
        and body["id"] == rid
        and isinstance(msg, dict)
        and set(msg) == {"author", "text"}
        and msg["author"] == {"type": "agent"}
        and isinstance(msg["text"], str),
        "Wrong request ID or shape",
    )
    return challenge_sum(msg["text"], code, expected)


def check_receipt(receipt, rid, code, expected):
    require(
        type(receipt.get("answer")) is int
        and receipt == dict(id=rid, code=code, answer=expected),
        "Final receipt did not match",
    )


class Watch:
    """One private, fixed directory. The personal agent is prompted separately."""

    def __init__(self, folder: Path, timeout=210, *, progress=None):
        require(
            os.name == "posix"
            and not folder.is_symlink()
            and folder.is_dir()
            and folder.stat().st_uid == os.getuid()
            and not (folder.stat().st_mode & 0o077)
            and not any(folder.iterdir()),
            "Use a new empty private directory on a POSIX host",
        )
        require(0 < timeout <= 240, "Expected at most four minutes")
        self.progress = progress if progress is not None else PoppyProgress()
        self.folder = folder.resolve()
        self.inode = (self.folder.stat().st_dev, self.folder.stat().st_ino)
        self.deadline = monotonic() + timeout
        self.rid = token_hex(8)
        self.code = token_hex(4).upper()
        left, right = 10 + randbelow(90), 10 + randbelow(90)
        self.expected = left + right
        self.question = f"{left}+{right}=?"
        self.turn = 0
        self.answer = None
        self.verified = False

    def check(self):
        st = self.folder.lstat()
        require(
            not self.folder.is_symlink()
            and (st.st_dev, st.st_ino) == self.inode
            and not st.st_mode & 0o077,
            "Exchange folder changed",
        )

    async def _read(self, filename, stage):
        self.progress.stage = stage
        try:
            data = await wait_file(self.folder / filename, self.deadline)
        except TimeoutError:
            self.progress.stage = stage + "_timeout"
            raise
        self.check()
        return data

    async def request(self, index):
        self.progress.stage = "watch_question" if index == 0 else "watch_request_2"
        self.check()
        require(index == self.turn and index in (0, 1), "Unexpected turn")
        if index == 0:
            publish(
                self.folder,
                "question.json",
                dict(id=self.rid, code=self.code, question=self.question),
            )
            print(json.dumps({"watch": "ready", "rounds": 2}), flush=True)
        body = await self._read(f"muse-{index + 1}.json", f"watch_request_{index + 1}")
        request_sum(body, self.rid, self.code, self.expected)
        return body

    def parse(self, text):
        return challenge_sum(text, self.code, self.expected)

    def respond(self, text):
        """Called only after the selected receiver reads its addressed question."""
        require(self.answer is None, "Repeated invocation")
        self.expected = self.parse(text)
        self.code = token_hex(4).upper()
        self.answer = f"{self.expected} | {self.code}"
        return self.answer

    async def received(self, result):
        self.progress.stage = f"watch_publish_{self.turn + 1}"
        self.check()
        reply = result["events"][0]["message"]
        require(
            reply["as_of_request"] == self.rid and reply["text"] == self.answer,
            "Unexpected response",
        )
        publish(self.folder, f"events-{self.turn + 1}.json", result)
        # A reply can be written even if the progress line or receipt fails.
        self.progress.published_replies += 1
        self.turn += 1
        print(json.dumps({"watch": "reply_published", "turn": self.turn}), flush=True)
        if self.turn == 1:
            self.rid += "-2"
            self.answer = None
        else:
            receipt = await self._read("receipt.json", "watch_receipt")
            check_receipt(receipt, self.rid, self.code, self.expected)
            self.verified = True
