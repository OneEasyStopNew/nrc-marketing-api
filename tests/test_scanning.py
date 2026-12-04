import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from app.core.config import Settings
from app.core.errors import AppError
from app.models.enums import ScanResultStatus
from app.services.scanning import (
    GUARDDUTY_TAG,
    SCAN_CHUNK_BYTES,
    GuardDutyScanner,
    MalwareScanner,
    ScannerNotConfiguredError,
    ScanNotPossibleError,
    ScanOutcome,
    ScanUnavailableError,
    ScanVerdict,
    SimulatedScanner,
    build_scanner,
)
from app.services.storage import StorageError

REPO_ROOT = Path(__file__).resolve().parent.parent
REQUIRED: dict[str, Any] = {
    "database_url": "postgresql+asyncpg://u:p@localhost/db",
    "cognito_region": "ap-south-1",
    "cognito_user_pool_id": "ap-south-1_TESTPOOL",
    "cognito_client_ids": ("c",),
    "required_scope": "marketing/api",
}
# The standard EICAR test signature, assembled from pieces on purpose: Windows Defender
# quarantines any file that contains it whole. Kept independent of app.services.scanning so a
# wrong signature there fails these tests.
EICAR_PIECES = ("X5O!P%@AP[4\\PZX54(P^)", "7CC)7}$EICAR-STANDARD", "-ANTIVIRUS-TEST-FILE!$H+H*")
EICAR = "".join(EICAR_PIECES).encode("ascii")
PNG_ISH = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4
LOCATION: dict[str, Any] = {
    "bucket": "test-bucket",
    "key": "uploads/2026/11/x.png",
    "version_id": "v1",
}


def _file(directory: Path, content: bytes) -> Path:
    path = directory / "upload.bin"
    path.write_bytes(content)
    return path


def _settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **{**REQUIRED, **overrides})


def _unvalidated(**overrides: Any) -> Settings:
    # Skips the settings validator, to prove the scanner refuses on its own.
    base = _settings(app_env="local", malware_scan_mode="simulator")
    return Settings.model_construct(**{**dict(base), **overrides})


async def test_simulator_passes_clean_content_and_labels_the_verdict(tmp_path: Path) -> None:
    scanner = SimulatedScanner(_settings(app_env="local", malware_scan_mode="simulator"))

    verdict = await scanner.scan(_file(tmp_path, PNG_ISH), **LOCATION)

    assert verdict == ScanVerdict(ScanOutcome.CLEAN, engine="SIMULATED", simulated=True)
    assert scanner.engine == "SIMULATED"
    assert scanner.simulated is True


async def test_simulator_passes_empty_content(tmp_path: Path) -> None:
    scanner = SimulatedScanner(_settings(app_env="demo", malware_scan_mode="simulator"))

    verdict = await scanner.scan(_file(tmp_path, b""), **LOCATION)

    assert verdict.outcome is ScanOutcome.CLEAN


@pytest.mark.parametrize(
    "content",
    [EICAR, PNG_ISH + EICAR, PNG_ISH + EICAR + PNG_ISH, EICAR + PNG_ISH],
    ids=["only", "at-end", "in-middle", "at-start"],
)
async def test_simulator_flags_the_eicar_signature(content: bytes, tmp_path: Path) -> None:
    scanner = SimulatedScanner(_settings(app_env="local", malware_scan_mode="simulator"))

    verdict = await scanner.scan(_file(tmp_path, content), **LOCATION)

    assert verdict == ScanVerdict(ScanOutcome.INFECTED, engine="SIMULATED", simulated=True)


async def test_simulator_does_not_flag_a_partial_signature(tmp_path: Path) -> None:
    scanner = SimulatedScanner(_settings(app_env="local", malware_scan_mode="simulator"))

    verdict = await scanner.scan(_file(tmp_path, EICAR[:-1]), **LOCATION)

    assert verdict.outcome is ScanOutcome.CLEAN


async def test_simulator_finds_a_signature_split_across_read_chunks(tmp_path: Path) -> None:
    # The file is read in SCAN_CHUNK_BYTES pieces; the signature straddles the first boundary.
    scanner = SimulatedScanner(_settings(app_env="local", malware_scan_mode="simulator"))
    offset = SCAN_CHUNK_BYTES - len(EICAR) // 2
    content = bytes(offset) + EICAR + bytes(1000)

    verdict = await scanner.scan(_file(tmp_path, content), **LOCATION)

    assert verdict.outcome is ScanOutcome.INFECTED


async def test_simulator_reads_a_large_clean_file_in_chunks(tmp_path: Path) -> None:
    scanner = SimulatedScanner(_settings(app_env="local", malware_scan_mode="simulator"))

    verdict = await scanner.scan(_file(tmp_path, bytes(3 * SCAN_CHUNK_BYTES + 5)), **LOCATION)

    assert verdict.outcome is ScanOutcome.CLEAN


async def test_build_scanner_returns_the_labelled_simulator_in_development(
    tmp_path: Path,
) -> None:
    scanner: MalwareScanner = build_scanner(
        _settings(app_env="local", malware_scan_mode="simulator")
    )

    verdict = await scanner.scan(_file(tmp_path, PNG_ISH), **LOCATION)

    assert isinstance(scanner, SimulatedScanner)
    assert verdict.simulated is True


class FakeResults:
    # The stored queue results, keyed like media_scan_results.
    def __init__(
        self, found: Mapping[tuple[str, str, str], ScanResultStatus] | None = None
    ) -> None:
        self._found = dict(found or {})

    async def status(self, bucket: str, key: str, version_id: str) -> ScanResultStatus | None:
        return self._found.get((bucket, key, version_id))


class FakeTags:
    # The tags per (key, version id) of one bucket; an unknown version raises like a failed
    # storage call.
    bucket = "test-bucket"

    def __init__(self, tags: Mapping[tuple[str, str], Mapping[str, str]] | None = None) -> None:
        self._tags = dict(tags or {})
        self.asked: list[tuple[str, str]] = []

    async def version_tags(self, key: str, *, version_id: str) -> Mapping[str, str]:
        self.asked.append((key, version_id))
        if (key, version_id) not in self._tags:
            raise StorageError
        return self._tags[(key, version_id)]


def _guardduty(
    results: FakeResults | None = None, tags: FakeTags | None = None
) -> tuple[GuardDutyScanner, FakeTags]:
    fake_tags = tags or FakeTags()
    return GuardDutyScanner(results or FakeResults(), fake_tags), fake_tags


def _stored(status: ScanResultStatus, version_id: str = "v1") -> FakeResults:
    return FakeResults({("test-bucket", LOCATION["key"], version_id): status})


def _tagged(value: str, version_id: str = "v1") -> FakeTags:
    return FakeTags({(LOCATION["key"], version_id): {GUARDDUTY_TAG: value}})


def _by(source: str, status: ScanResultStatus) -> tuple[GuardDutyScanner, FakeTags]:
    # The same verdict arriving as a stored queue result, or as the object tag.
    if source == "event":
        return _guardduty(_stored(status))
    return _guardduty(tags=_tagged(status))


def test_build_scanner_refuses_live_mode_without_storage_and_the_result_store() -> None:
    live = _settings(app_env="staging", malware_scan_mode="live")

    with pytest.raises(ScannerNotConfiguredError, match="MALWARE_SCAN_MODE=live needs object"):
        build_scanner(live)

    with pytest.raises(ScannerNotConfiguredError, match="MALWARE_SCAN_MODE=live needs object"):
        build_scanner(live, results=FakeResults())


@pytest.mark.parametrize("app_env", ["local", "demo", "staging", "production"])
def test_build_scanner_builds_the_guardduty_scanner_in_live_mode(app_env: str) -> None:
    scanner = build_scanner(
        _settings(app_env=app_env, malware_scan_mode="live"),
        results=FakeResults(),
        tags=FakeTags(),
    )

    assert isinstance(scanner, GuardDutyScanner)
    assert (scanner.engine, scanner.simulated) == ("GUARDDUTY_S3", False)


def test_simulator_is_refused_when_the_settings_say_live() -> None:
    with pytest.raises(ScannerNotConfiguredError, match="MALWARE_SCAN_MODE=simulator"):
        SimulatedScanner(_unvalidated(malware_scan_mode="live"))


@pytest.mark.parametrize("app_env", ["staging", "production"])
def test_simulator_is_refused_outside_development_even_without_the_validator(
    app_env: str,
) -> None:
    with pytest.raises(ScannerNotConfiguredError, match="APP_ENV is local or demo"):
        SimulatedScanner(_unvalidated(app_env=app_env, malware_scan_mode="simulator"))


@pytest.mark.parametrize("app_env", ["staging", "production"])
def test_build_scanner_refuses_the_simulator_outside_development(app_env: str) -> None:
    with pytest.raises(ScannerNotConfiguredError, match="APP_ENV is local or demo"):
        build_scanner(_unvalidated(app_env=app_env, malware_scan_mode="simulator"))


def test_scan_unavailable_is_retryable_with_a_stable_code() -> None:
    error = ScanUnavailableError()

    assert isinstance(error, AppError)
    assert error.code == "SCAN_UNAVAILABLE"
    assert error.retryable is True
    assert error.message == "The malware scan is temporarily unavailable."

    with pytest.raises(ScanUnavailableError, match="temporarily unavailable"):
        raise error


def test_blank_queue_settings_mean_no_queue() -> None:
    # A copy of the example environment file leaves these blank; that must not become a queue
    # named "".
    settings = _settings(media_events_queue_url="", aws_endpoint_url_sqs="  ")

    assert settings.media_events_queue_url is None
    assert settings.aws_endpoint_url_sqs is None


def test_the_stale_threshold_must_be_below_the_retry_window() -> None:
    ok = _settings(malware_scan_stale_after_seconds=599, media_inspection_retry_window_seconds=600)
    assert ok.malware_scan_stale_after_seconds < ok.media_inspection_retry_window_seconds

    for stale in (600, 3600):
        with pytest.raises(ValueError, match="MALWARE_SCAN_STALE_AFTER_SECONDS must be below"):
            _settings(
                malware_scan_stale_after_seconds=stale, media_inspection_retry_window_seconds=600
            )


def test_the_default_stale_threshold_is_inside_the_default_window() -> None:
    settings = _settings()

    assert (
        settings.malware_scan_stale_after_seconds < settings.media_inspection_retry_window_seconds
    )


def test_scan_not_possible_is_not_retryable_with_a_stable_code() -> None:
    error = ScanNotPossibleError()

    assert isinstance(error, AppError)
    assert (error.code, error.retryable) == ("SCAN_NOT_POSSIBLE", False)

    with pytest.raises(ScanNotPossibleError, match="cannot check this file"):
        raise error


# ---- GuardDuty: one test per status, from the queue result and from the tag


@pytest.mark.parametrize("source", ["event", "tag"])
async def test_only_no_threats_found_is_clean(source: str, tmp_path: Path) -> None:
    scanner, _ = _by(source, ScanResultStatus.NO_THREATS_FOUND)

    verdict = await scanner.scan(_file(tmp_path, PNG_ISH), **LOCATION)

    assert verdict == ScanVerdict(ScanOutcome.CLEAN, engine="GUARDDUTY_S3", simulated=False)


@pytest.mark.parametrize("source", ["event", "tag"])
async def test_threats_found_is_infected(source: str, tmp_path: Path) -> None:
    scanner, _ = _by(source, ScanResultStatus.THREATS_FOUND)

    verdict = await scanner.scan(_file(tmp_path, PNG_ISH), **LOCATION)

    assert verdict == ScanVerdict(ScanOutcome.INFECTED, engine="GUARDDUTY_S3", simulated=False)


@pytest.mark.parametrize("source", ["event", "tag"])
async def test_unsupported_can_never_be_scanned_and_is_logged_at_error(
    source: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    scanner, _ = _by(source, ScanResultStatus.UNSUPPORTED)

    with (
        caplog.at_level(logging.ERROR, logger="app.services.scanning"),
        pytest.raises(ScanNotPossibleError, match="cannot check this file"),
    ):
        await scanner.scan(_file(tmp_path, PNG_ISH), **LOCATION)

    assert "scan cannot check this file" in caplog.text


@pytest.mark.parametrize("source", ["event", "tag"])
@pytest.mark.parametrize("status", [ScanResultStatus.ACCESS_DENIED, ScanResultStatus.FAILED])
async def test_access_denied_and_failed_wait_and_are_logged_at_error(
    source: str, status: ScanResultStatus, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    scanner, _ = _by(source, status)

    with (
        caplog.at_level(logging.ERROR, logger="app.services.scanning"),
        pytest.raises(ScanUnavailableError, match="temporarily unavailable"),
    ):
        await scanner.scan(_file(tmp_path, PNG_ISH), **LOCATION)

    assert f"status={status.value}" in caplog.text


async def test_no_result_yet_waits(tmp_path: Path) -> None:
    # Neither a stored result nor the tag: GuardDuty may still be scanning.
    scanner, tags = _guardduty(tags=FakeTags({(LOCATION["key"], "v1"): {"doc-type": "upload"}}))

    with pytest.raises(ScanUnavailableError, match="temporarily unavailable"):
        await scanner.scan(_file(tmp_path, PNG_ISH), **LOCATION)

    assert tags.asked == [(LOCATION["key"], "v1")]


async def test_an_upload_in_another_bucket_never_reads_this_buckets_tags(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # A policy source lives in its own bucket, which this setup does not scan. A tag with the
    # same key and version in the media bucket must not answer for it.
    scanner, tags = _guardduty(tags=_tagged("NO_THREATS_FOUND"))

    with (
        caplog.at_level(logging.ERROR, logger="app.services.scanning"),
        pytest.raises(ScanUnavailableError, match="temporarily unavailable"),
    ):
        await scanner.scan(
            _file(tmp_path, PNG_ISH),
            bucket="test-policy-bucket",
            key=LOCATION["key"],
            version_id="v1",
        )

    assert tags.asked == []
    assert "no scan tag source" in caplog.text


async def test_an_unreadable_tag_waits(tmp_path: Path) -> None:
    scanner, _ = _guardduty(tags=FakeTags())  # every read raises StorageError

    with pytest.raises(ScanUnavailableError, match="temporarily unavailable"):
        await scanner.scan(_file(tmp_path, PNG_ISH), **LOCATION)


async def test_an_unknown_tag_value_waits_and_is_logged_at_error(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    scanner, _ = _guardduty(tags=_tagged("NO_THREATS_FOUND "))  # not exactly a known status

    with (
        caplog.at_level(logging.ERROR, logger="app.services.scanning"),
        pytest.raises(ScanUnavailableError, match="temporarily unavailable"),
    ):
        await scanner.scan(_file(tmp_path, PNG_ISH), **LOCATION)

    assert "unknown scan status" in caplog.text


async def test_an_upload_without_a_pinned_version_waits_and_reads_nothing(tmp_path: Path) -> None:
    scanner, tags = _guardduty(_stored(ScanResultStatus.NO_THREATS_FOUND))

    with pytest.raises(ScanUnavailableError, match="temporarily unavailable"):
        await scanner.scan(
            _file(tmp_path, PNG_ISH), bucket="test-bucket", key=LOCATION["key"], version_id=None
        )

    assert tags.asked == []


async def test_a_clean_verdict_for_an_older_version_does_not_pass_a_re_upload(
    tmp_path: Path,
) -> None:
    # The key was uploaded again: v1 was scanned clean, the pinned version is v2, which has no
    # result of its own yet. v1's verdict, from the queue or from its tag, must not apply.
    scanner, tags = _guardduty(
        _stored(ScanResultStatus.NO_THREATS_FOUND, "v1"),
        FakeTags(
            {
                (LOCATION["key"], "v1"): {GUARDDUTY_TAG: "NO_THREATS_FOUND"},
                (LOCATION["key"], "v2"): {},
            }
        ),
    )

    with pytest.raises(ScanUnavailableError, match="temporarily unavailable"):
        await scanner.scan(
            _file(tmp_path, PNG_ISH), bucket="test-bucket", key=LOCATION["key"], version_id="v2"
        )

    assert tags.asked == [(LOCATION["key"], "v2")]


async def test_a_threat_in_the_new_version_is_found_though_the_old_one_was_clean(
    tmp_path: Path,
) -> None:
    scanner, _ = _guardduty(
        FakeResults(
            {
                ("test-bucket", LOCATION["key"], "v1"): ScanResultStatus.NO_THREATS_FOUND,
                ("test-bucket", LOCATION["key"], "v2"): ScanResultStatus.THREATS_FOUND,
            }
        )
    )

    verdict = await scanner.scan(
        _file(tmp_path, PNG_ISH), bucket="test-bucket", key=LOCATION["key"], version_id="v2"
    )

    assert verdict.outcome is ScanOutcome.INFECTED


async def test_the_stored_result_decides_before_the_tag_is_read(tmp_path: Path) -> None:
    scanner, tags = _guardduty(_stored(ScanResultStatus.THREATS_FOUND), _tagged("NO_THREATS_FOUND"))

    verdict = await scanner.scan(_file(tmp_path, PNG_ISH), **LOCATION)

    assert verdict.outcome is ScanOutcome.INFECTED
    assert tags.asked == []


def test_no_source_file_contains_the_eicar_signature_whole() -> None:
    # Guards the developer machines: the antivirus quarantines any file holding the signature.
    needle = EICAR.decode("ascii")
    offenders = [
        str(path.relative_to(REPO_ROOT))
        for folder in ("app", "tests")
        for path in (REPO_ROOT / folder).rglob("*.py")
        if needle in path.read_text(encoding="utf-8")
    ]

    assert offenders == []
