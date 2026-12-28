"""Eight local reviewers, three lost confirmations, three retry policies."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

from file_drop import CollectionError, MailboxRejected, mailbox_command
from link import require
from mail_check import isolated_env, isolated_mailbox


REVIEWERS = tuple(f"reviewer-{i}" for i in range(8))
LOST = (REVIEWERS[1], REVIEWERS[4], REVIEWERS[7])
POLICIES = ("fresh_key", "same_key", "fresh_key_guarded")


class BenchmarkFailure(RuntimeError):
    def __init__(self, policy, stage, reason):
        self.report = dict(
            code="benchmark_failed", policy=policy, stage=stage, reason=reason
        )


@contextmanager
def _stage(policy, stage):
    """Keep a nested failure's precise stage, including across worker threads."""
    try:
        yield
        return
    except BenchmarkFailure:
        raise
    except MailboxRejected as exc:
        reason = exc.reason
    except CollectionError as exc:
        reason = exc.report["code"]
    except subprocess.TimeoutExpired:
        reason = "timeout"
    except subprocess.CalledProcessError:
        # A discarded stdout cannot establish the outcome of the write.
        reason = "command_failed"
    except OSError:
        reason = "local_io"
    except (ValueError, KeyError, TypeError):
        reason = "invalid_result"
    except Exception:
        # Never print exception text, argv or partial output in a public report.
        reason = "unexpected_error"
    raise BenchmarkFailure(policy, stage, reason)


def _score(messages, parents):
    """Count only replies whose author, destination, parent and body agree."""
    counts = dict.fromkeys(parents, 0)
    for message in messages:
        role = message["source"]
        require(
            role in parents
            and message["reply_to"] == parents[role]
            and message["to"] == ["lead"]
            and message["text"] == f"Checked by {role}",
            "Misdirected or changed reply",
        )
        counts[role] += 1
    return sum(n > 0 for n in counts.values()), sum(
        max(n - 1, 0) for n in counts.values()
    )


def _trial(root, policy):
    mail = isolated_mailbox(root)
    mail("create", "review", "lead", *REVIEWERS)
    parents = {}
    for role in REVIEWERS:
        note = mail(
            "send",
            "review",
            "--from",
            "lead",
            "--to",
            role,
            "--key",
            role,
            body="Ready for review?",
        )
        parents[role] = note["id"]
    require(len(set(parents.values())) == len(REVIEWERS), "Missing original")

    def reply(role, retry=False):
        key = "replacement" if retry and policy != "same_key" else "original"
        args = ["reply", "review", str(parents[role]), "--as", role, "--key", key]
        if policy == "fresh_key_guarded":
            args.append("--if-unanswered")
        body = f"Checked by {role}"
        if not retry and role in LOST:
            # Let the real CLI commit and exit, but discard its entire result.
            with _stage(policy, "discarded_reply"):
                subprocess.run(
                    mailbox_command(root / "demo.db", *args),
                    input=body.encode(),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    cwd=root,
                    env=isolated_env(root),
                    check=True,
                    timeout=20,
                )
            return None
        try:
            result = mail(*args, body=body)
        except CollectionError as exc:
            if not (
                retry
                and policy == "fresh_key_guarded"
                and exc.report["code"] == "reply_already_recorded"
            ):
                raise
            with _stage(policy, "recover_status"):
                receipt = mail(
                    "status",
                    "review",
                    str(parents[role]),
                    "--as",
                    role,
                    "--own-replies",
                )
                [original] = receipt["reply_ids"][role]
                return original
        require(
            result["duplicate"] is (retry and policy == "same_key"),
            "Wrong retry disposition",
        )
        return result["id"]

    with ThreadPoolExecutor(max_workers=len(REVIEWERS)) as pool:
        with _stage(policy, "initial_reply"):
            initial = list(pool.map(reply, REVIEWERS))
        with _stage(policy, "initial_audit"):
            require(
                [r for r, result in zip(REVIEWERS, initial) if result is None]
                == list(LOST),
                "Wrong fault set",
            )
            # The observer retains ground truth. The retrying clients only get
            # the original question ID, assigned role and their retry policy.
            before = mail("inbox", "review", "--as", "lead")["messages"]
            require(
                _score(before, parents) == (len(REVIEWERS), 0),
                "Initial delivery failed",
            )
            originals = {row["source"]: row["id"] for row in before}
        with _stage(policy, "retry_reply"):
            start = perf_counter()
            ids = list(pool.map(lambda role: reply(role, retry=True), LOST))
            elapsed = round(1000 * (perf_counter() - start))
    with _stage(policy, "final_audit"):
        after = mail("inbox", "review", "--as", "lead")["messages"]
        answered, extra = _score(after, parents)
        require(after[: len(before)] == before, "Original replies changed")
        recovered = sum(rid == originals[role] for role, rid in zip(LOST, ids))
    return dict(
        answered=answered,
        extra_replies=extra,
        recovered_ids=recovered,
        retry_ms=elapsed,
    )


def benchmark():
    results = {}
    for policy in POLICIES:
        with _stage(policy, "setup"), TemporaryDirectory() as tmp:
            results[policy] = _trial(Path(tmp).resolve(), policy)
    return dict(
        scope="local_cli",
        questions=len(REVIEWERS),
        lost_results=len(LOST),
        policies=results,
    )


def main():
    try:
        report = benchmark()
    except BenchmarkFailure as exc:
        print(json.dumps(exc.report), file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    for policy, row in report["policies"].items():
        expected = len(LOST) if policy == "fresh_key" else 0
        if (row["answered"], row["extra_replies"], row["recovered_ids"]) != (
            len(REVIEWERS),
            expected,
            len(LOST) - expected,
        ):
            return 1
    return 0


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__).parse_args()
    raise SystemExit(main())
