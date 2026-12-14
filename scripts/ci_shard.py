"""Print the test files of one CI shard, so the tests job can run in parallel (NRC-29).

CI used to run every test file in one pytest process (about 20 minutes on a 4-core runner that
used one core). Each shard runs on its own runner with its own Postgres and SeaweedFS, so shards
share no data.

Usage: python -m scripts.ci_shard <shard 1..N> <shards N>

Files are spread greedily (slowest first, onto the lightest shard) using the seconds recorded in
scripts/data/ci_test_seconds.json. A file missing from that table (a new test file) counts as
DEFAULT_SECONDS, so new files are still run, just balanced less well until the table is
refreshed. A refresh only changes the balance, never which tests run.
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "tests"
SECONDS_FILE = Path(__file__).resolve().parent / "data" / "ci_test_seconds.json"

# Assumed cost of a test file that is not in the table: a typical database-backed file.
DEFAULT_SECONDS = 8.0


def find_test_files(tests_dir: Path = TESTS) -> list[str]:
    """Every pytest test file under tests/, as posix paths relative to the repository root."""
    found = (path for path in tests_dir.rglob("test_*.py") if path.is_file())
    return sorted(path.relative_to(tests_dir.parent).as_posix() for path in found)


def recorded_seconds(path: Path = SECONDS_FILE) -> dict[str, float]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return {str(name): float(seconds) for name, seconds in data.items()}


def assign(files: list[str], seconds: dict[str, float], shards: int) -> list[list[str]]:
    """Split files into `shards` groups of similar total seconds; each file lands in exactly one."""
    if shards < 1:
        raise ValueError("shards must be at least 1")
    groups: list[list[str]] = [[] for _ in range(shards)]
    totals = [0.0] * shards
    # Ties break on the name so the split is the same on every run and every runner.
    for name in sorted(files, key=lambda f: (-seconds.get(f, DEFAULT_SECONDS), f)):
        lightest = totals.index(min(totals))
        groups[lightest].append(name)
        totals[lightest] += seconds.get(name, DEFAULT_SECONDS)
    return [sorted(group) for group in groups]


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: python -m scripts.ci_shard <shard 1..N> <shards N>", file=sys.stderr)
        return 2
    shard, shards = int(argv[0]), int(argv[1])
    if not 1 <= shard <= shards:
        print(f"shard must be between 1 and {shards}", file=sys.stderr)
        return 2
    chosen = assign(find_test_files(), recorded_seconds(), shards)[shard - 1]
    if not chosen:
        print(f"shard {shard} of {shards} has no test files", file=sys.stderr)
        return 1
    print(" ".join(chosen))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
