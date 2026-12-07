"""Malware scan before model access (NRC-3), behind an interface.

Live mode uses GuardDuty Malware Protection for S3, which scans every new object version under
uploads/ on its own. The scanner here only reads its verdict for the exact version that was
inspected, from the GuardDutyMalwareScanStatus tag GuardDuty puts on that version. Nothing passes as
clean silently: only NO_THREATS_FOUND is clean, and an implementation that cannot decide raises
ScanUnavailableError instead of returning CLEAN. The labelled simulator is for local and demo only.
"""

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final, Protocol, assert_never

from app.core.config import NON_PRODUCTION_ENVS, Settings
from app.core.errors import AppError
from app.models.enums import ScanResultStatus
from app.services.storage import StorageError

logger = logging.getLogger(__name__)

SIMULATED_ENGINE: Final = "SIMULATED"
GUARDDUTY_ENGINE: Final = "GUARDDUTY_S3"
# GuardDuty writes its verdict on the scanned object version under this tag key.
GUARDDUTY_TAG: Final = "GuardDutyMalwareScanStatus"
# The simulator reads the file in chunks of this size.
SCAN_CHUNK_BYTES: Final = 1_048_576

# The standard EICAR anti-malware test signature, assembled from pieces so that no source file
# holds it whole: endpoint protection on developer machines quarantines files that contain it.
_EICAR_PIECES: Final = (
    "X5O!P%@AP[4\\PZX54(P^)7CC)7}$",
    "EICAR-STANDARD-ANTIVIRUS-TEST-FILE!",
    "$H+H*",
)
EICAR_TEST_SIGNATURE: Final = "".join(_EICAR_PIECES).encode("ascii")


class ScanOutcome(StrEnum):
    CLEAN = "CLEAN"
    INFECTED = "INFECTED"


@dataclass(frozen=True, slots=True)
class ScanVerdict:
    outcome: ScanOutcome
    engine: str
    # True when the verdict comes from the simulator; it never counts as real scan evidence.
    simulated: bool


# What the scanner found when it could not decide, for the worker's log line (ids only, never
# a client-visible code): the tag value GuardDuty wrote, or why there was none.
OUTCOME_NO_TAG: Final = "no tag"
OUTCOME_TAG_UNREADABLE: Final = "tag unreadable"
OUTCOME_UNKNOWN_VALUE: Final = "unknown tag value"
OUTCOME_NO_VERSION: Final = "no pinned version"
OUTCOME_NO_SOURCE: Final = "no scan source for the bucket"
OUTCOME_TIMEOUT: Final = "scan call timed out"


class ScanUnavailableError(AppError):
    # The media worker keeps the upload quarantined and retries; never treat this as clean.
    code = "SCAN_UNAVAILABLE"
    default_message = "The malware scan is temporarily unavailable."
    retryable = True

    def __init__(self, outcome: str | None = None) -> None:
        super().__init__()
        self.outcome = outcome


class ScanNotPossibleError(AppError):
    # The scanner will never be able to scan this object (GuardDuty UNSUPPORTED); retrying cannot
    # change that, so the upload is rejected instead of waiting out the retry window.
    code = "SCAN_NOT_POSSIBLE"
    default_message = "The malware scan cannot check this file."
    retryable = False


class ScannerNotConfiguredError(Exception):
    # The service cannot start with this configuration. Messages name settings, never values.
    pass


class MalwareScanner(Protocol):
    """Decides whether an uploaded object is clean.

    The file (a local copy of the object, never loaded whole into memory) and the exact object
    version are passed because a managed S3 scanner reports per object version, while a stream
    scanner reads the file. Implementations must raise ScanUnavailableError when they cannot
    decide, and never return CLEAN by default.
    """

    @property
    def engine(self) -> str: ...

    @property
    def simulated(self) -> bool: ...

    async def scan(
        self, path: Path, *, bucket: str, key: str, version_id: str | None
    ) -> ScanVerdict: ...


class SimulatedScanner:
    # Local and demo only. Flags the EICAR test signature, passes everything else, labelled
    # SIMULATED.
    engine = SIMULATED_ENGINE
    simulated = True

    def __init__(self, settings: Settings) -> None:
        # Defence in depth: the settings validator already refuses this in staging and production.
        if settings.malware_scan_mode != "simulator":
            raise ScannerNotConfiguredError(
                "The simulated malware scanner needs MALWARE_SCAN_MODE=simulator."
            )
        if settings.app_env not in NON_PRODUCTION_ENVS:
            raise ScannerNotConfiguredError(
                "The simulated malware scanner is only allowed when APP_ENV is local or demo."
            )

    async def scan(
        self, path: Path, *, bucket: str, key: str, version_id: str | None
    ) -> ScanVerdict:
        found = await asyncio.to_thread(_contains_signature, path)
        outcome = ScanOutcome.INFECTED if found else ScanOutcome.CLEAN
        return ScanVerdict(outcome=outcome, engine=self.engine, simulated=self.simulated)


def _contains_signature(path: Path) -> bool:
    # Reads in chunks, keeping the tail of each so a signature split across two chunks is found.
    tail = len(EICAR_TEST_SIGNATURE) - 1
    previous = b""
    with path.open("rb") as handle:
        while chunk := handle.read(SCAN_CHUNK_BYTES):
            if EICAR_TEST_SIGNATURE in previous + chunk:
                return True
            previous = chunk[-tail:]
    return False


class VersionTags(Protocol):
    # The tags of one bucket: a tag is only read for an upload stored in that bucket.
    @property
    def bucket(self) -> str: ...

    async def version_tags(self, key: str, *, version_id: str) -> Mapping[str, str]: ...


class GuardDutyScanner:
    """Reads the GuardDuty Malware Protection for S3 verdict for one object version.

    The verdict is always looked up by the version id the upload was pinned to, so a result for
    an earlier or later upload to the same key is never used. Each bucket GuardDuty protects has
    its own tag reader; an upload in any other bucket has no scan source and waits.
    """

    engine = GUARDDUTY_ENGINE
    simulated = False

    def __init__(self, tags: Sequence[VersionTags]) -> None:
        self._tags = {reader.bucket: reader for reader in tags}

    async def scan(
        self, path: Path, *, bucket: str, key: str, version_id: str | None
    ) -> ScanVerdict:
        # path is unused: GuardDuty scans the object in S3, not this copy.
        if not version_id:
            logger.error("scan needs the pinned object version, the upload has none key=%s", key)
            raise ScanUnavailableError(OUTCOME_NO_VERSION)
        status = await self._tag_status(bucket, key, version_id)
        return self._verdict(status, key, version_id)

    async def _tag_status(self, bucket: str, key: str, version_id: str) -> ScanResultStatus:
        reader = self._tags.get(bucket)
        if reader is None:
            # A bucket GuardDuty does not cover: reading another bucket's tag for the same key
            # would answer for a different object.
            logger.error("no scan tag source for the upload's bucket key=%s", key)
            raise ScanUnavailableError(OUTCOME_NO_SOURCE)
        try:
            tags = await reader.version_tags(key, version_id=version_id)
        except StorageError:
            logger.warning("scan tag unreadable key=%s version=%s", key, version_id)
            raise ScanUnavailableError(OUTCOME_TAG_UNREADABLE) from None
        value = tags.get(GUARDDUTY_TAG)
        if value is None:
            # Not scanned yet (GuardDuty may still be working, or its setup is missing): never
            # clean.
            raise ScanUnavailableError(OUTCOME_NO_TAG)
        try:
            return ScanResultStatus(value)
        except ValueError:
            logger.error("unknown scan status in the tag key=%s version=%s", key, version_id)
            raise ScanUnavailableError(OUTCOME_UNKNOWN_VALUE) from None

    def _verdict(self, status: ScanResultStatus, key: str, version_id: str) -> ScanVerdict:
        match status:
            case ScanResultStatus.NO_THREATS_FOUND:
                outcome = ScanOutcome.CLEAN
            case ScanResultStatus.THREATS_FOUND:
                outcome = ScanOutcome.INFECTED
            case ScanResultStatus.UNSUPPORTED:
                logger.error("scan cannot check this file key=%s version=%s", key, version_id)
                raise ScanNotPossibleError
            case ScanResultStatus.ACCESS_DENIED | ScanResultStatus.FAILED:
                # Needs someone to fix GuardDuty's access or setup; the upload waits, then ends
                # as INSPECTION_FAILED when the retry window closes.
                logger.error(
                    "scan failed status=%s key=%s version=%s", status.value, key, version_id
                )
                raise ScanUnavailableError(status.value)
            case _:
                assert_never(status)
        return ScanVerdict(outcome=outcome, engine=self.engine, simulated=self.simulated)


def build_scanner(settings: Settings, *, tags: Sequence[VersionTags] = ()) -> MalwareScanner:
    if settings.malware_scan_mode == "simulator":
        return SimulatedScanner(settings)
    if not tags:
        raise ScannerNotConfiguredError(
            "MALWARE_SCAN_MODE=live needs object storage to read the scan tags. Refusing to start."
        )
    return GuardDutyScanner(tags)
