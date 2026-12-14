"""The CI test shards cover every test file exactly once (scripts/ci_shard.py, NRC-29)."""

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from scripts import ci_shard, ci_shard_times

SHARDS = 4
JOB = "Tests (shard 1 of 4)"
STARTED = {JOB: datetime(2026, 12, 14, 6, 0, 0, tzinfo=UTC)}


def _line(job: str, at: str, name: str) -> str:
    return f"{job}\tTests\t2026-12-14T{at}Z {name} ......   [  3%]"


WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci.yml"


def test_every_test_file_is_in_exactly_one_shard() -> None:
    files = ci_shard.find_test_files()
    groups = ci_shard.assign(files, ci_shard.recorded_seconds(), SHARDS)
    assigned = [name for group in groups for name in group]
    assert sorted(assigned) == files
    assert len(assigned) == len(set(assigned))


def test_the_nested_reference_suite_is_run() -> None:
    # tests/nrc_policy_ref/ is a sub-folder: a top-level glob would silently skip it.
    assert "tests/nrc_policy_ref/test_contract.py" in ci_shard.find_test_files()


def test_a_new_test_file_not_in_the_table_is_still_assigned() -> None:
    files = [*ci_shard.find_test_files(), "tests/test_brand_new_file.py"]
    groups = ci_shard.assign(files, ci_shard.recorded_seconds(), SHARDS)
    assert sum("tests/test_brand_new_file.py" in group for group in groups) == 1


def test_the_split_is_the_same_on_every_run() -> None:
    files = ci_shard.find_test_files()
    seconds = ci_shard.recorded_seconds()
    assert ci_shard.assign(files, seconds, SHARDS) == ci_shard.assign(
        list(reversed(files)), seconds, SHARDS
    )


def test_shards_are_balanced_by_recorded_seconds() -> None:
    seconds = ci_shard.recorded_seconds()
    groups = ci_shard.assign(ci_shard.find_test_files(), seconds, SHARDS)
    totals = [sum(seconds.get(f, ci_shard.DEFAULT_SECONDS) for f in group) for group in groups]
    # The slowest shard decides the job time: it stays within 15% of an even split.
    assert max(totals) <= 1.15 * (sum(totals) / SHARDS)


def test_every_shard_has_files_when_there_are_more_files_than_shards() -> None:
    groups = ci_shard.assign(ci_shard.find_test_files(), ci_shard.recorded_seconds(), SHARDS)
    assert all(groups)


def test_one_shard_runs_everything() -> None:
    files = ci_shard.find_test_files()
    assert ci_shard.assign(files, ci_shard.recorded_seconds(), 1) == [files]


def test_zero_shards_are_refused() -> None:
    with pytest.raises(ValueError, match="at least 1"):
        ci_shard.assign(["tests/test_a.py"], {}, 0)


@pytest.mark.parametrize("argv", [[], ["1"], ["0", "4"], ["5", "4"]])
def test_a_bad_shard_argument_exits_with_a_usage_code(argv: list[str]) -> None:
    assert ci_shard.main(argv) == 2


def test_the_workflow_runs_every_shard_of_the_count_tested_here() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    matrix = re.search(r"shard:\s*\[([^\]]*)\]", text)
    assert matrix is not None
    assert [int(n) for n in matrix.group(1).split(",")] == list(range(1, SHARDS + 1))
    assert f'scripts.ci_shard "${{{{ matrix.shard }}}}" {SHARDS}' in text


def test_a_files_seconds_are_the_gap_since_the_previous_progress_line() -> None:
    lines = [
        _line(JOB, "06:00:30.0000000", "tests/test_a.py"),
        _line(JOB, "06:01:10.5000000", "tests/test_b.py"),
    ]
    # The first file is measured from the start of the Tests step.
    assert ci_shard_times.file_seconds(lines, STARTED) == {
        "tests/test_a.py": 30.0,
        "tests/test_b.py": 40.5,
    }


def test_each_job_is_measured_from_its_own_step_start() -> None:
    other = "Tests (shard 2 of 4)"
    started = {**STARTED, other: datetime(2026, 12, 14, 6, 0, 20, tzinfo=UTC)}
    lines = [
        _line(JOB, "06:00:30.0000000", "tests/test_a.py"),
        _line(other, "06:00:30.0000000", "tests/test_b.py"),
    ]
    assert ci_shard_times.file_seconds(lines, started) == {
        "tests/test_a.py": 30.0,
        "tests/test_b.py": 10.0,
    }


def test_lines_of_other_jobs_and_other_output_are_ignored() -> None:
    lines = [
        _line("Lint, types, migrations", "06:00:30.0000000", "tests/test_a.py"),
        f"{JOB}\tTests\t2026-12-14T06:00:31.0000000Z collected 1,000 items",
        _line(JOB, "06:00:40.0000000", "tests/test_b.py"),
    ]
    assert ci_shard_times.file_seconds(lines, STARTED) == {"tests/test_b.py": 40.0}


def test_a_file_that_shares_a_timestamp_with_the_previous_one_is_not_free() -> None:
    lines = [
        _line(JOB, "06:00:30.0000000", "tests/test_a.py"),
        _line(JOB, "06:00:30.0000000", "tests/test_b.py"),
    ]
    assert ci_shard_times.file_seconds(lines, STARTED)["tests/test_b.py"] == (
        ci_shard_times.MIN_SECONDS
    )


@pytest.mark.parametrize("argv", [[], ["abc"], ["1", "2"]])
def test_a_bad_refresh_argument_exits_with_a_usage_code(argv: list[str]) -> None:
    assert ci_shard_times.main(argv) == 2
