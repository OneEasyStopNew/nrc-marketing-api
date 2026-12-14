"""Rebuild scripts/data/ci_test_seconds.json from a finished CI run (NRC-29).

The table only balances the test shards (scripts/ci_shard.py); a stale table never skips a test.
Refresh it when the slowest shard is more than about two minutes behind the fastest one.

Usage: python -m scripts.ci_shard_times <run id>
The run is a CI run whose "Tests (shard N of M)" jobs finished. Each test file's seconds are the
gap between its progress line and the one before it in the same job (the first file is measured
from the start of the Tests step), so the figures are approximate and include fixture setup.
"""

import json
import re
import subprocess
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

SECONDS_FILE = Path(__file__).resolve().parent / "data" / "ci_test_seconds.json"
JOB_PREFIX = "Tests (shard"
# "<job>\t<step>\t<timestamp>Z tests/test_x.py ....   [ 3%]" as printed by `gh run view --log`.
_FILE_LINE = re.compile(
    r"^(?P<job>[^\t]+)\t[^\t]*\t(?P<at>\d{4}-\d\d-\d\dT[\d:.]+)Z (?P<file>tests/\S+\.py) [.sFEx]"
)
# Shortest figure kept: a file whose line shares a timestamp with the previous one isn't free.
MIN_SECONDS = 0.5


def _instant(text: str) -> datetime:
    # GitHub prints 7 fractional digits; datetime takes 6.
    head, _, fraction = text.partition(".")
    stamp = f"{head}.{fraction[:6]}" if fraction else head
    return datetime.fromisoformat(f"{stamp}+00:00")


def file_seconds(log_lines: list[str], step_started: dict[str, datetime]) -> dict[str, float]:
    """Seconds per test file from the timestamped log lines of the sharded Tests jobs."""
    seen: dict[str, list[tuple[datetime, str]]] = defaultdict(list)
    for line in log_lines:
        match = _FILE_LINE.match(line)
        if match is not None and match["job"].startswith(JOB_PREFIX):
            seen[match["job"]].append((_instant(match["at"]), match["file"]))
    seconds: dict[str, float] = {}
    for job, entries in seen.items():
        previous = step_started[job]
        for at, name in sorted(entries):
            seconds[name] = round(max((at - previous).total_seconds(), MIN_SECONDS), 1)
            previous = at
    return seconds


def _gh(*args: str) -> str:
    done = subprocess.run(  # noqa: S603 - fixed argument list, no shell
        ["gh", *args],  # noqa: S607 - gh is the documented tool for this
        capture_output=True,
        check=True,
        text=True,
        encoding="utf-8",
    )
    return done.stdout


def _step_starts(run_id: str) -> dict[str, datetime]:
    jobs = json.loads(_gh("run", "view", run_id, "--json", "jobs"))["jobs"]
    starts: dict[str, datetime] = {}
    for job in jobs:
        for step in job["steps"]:
            if job["name"].startswith(JOB_PREFIX) and step["name"] == "Tests":
                starts[job["name"]] = _instant(step["startedAt"].removesuffix("Z"))
    return starts


def main(argv: list[str]) -> int:
    if len(argv) != 1 or not argv[0].isdigit():
        print("usage: python -m scripts.ci_shard_times <run id>", file=sys.stderr)
        return 2
    run_id = argv[0]
    starts = _step_starts(run_id)
    if not starts:
        print(f"run {run_id} has no '{JOB_PREFIX} N of M)' jobs", file=sys.stderr)
        return 1
    seconds = file_seconds(_gh("run", "view", run_id, "--log").splitlines(), starts)
    if not seconds:
        print(f"run {run_id} has no per-file progress lines in its logs", file=sys.stderr)
        return 1
    text = json.dumps(dict(sorted(seconds.items())), indent=1) + "\n"
    SECONDS_FILE.write_text(text, encoding="utf-8", newline="\n")
    print(f"{len(seconds)} files, {sum(seconds.values()):.0f} s in total -> {SECONDS_FILE.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
