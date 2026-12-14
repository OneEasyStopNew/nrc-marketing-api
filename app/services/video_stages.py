"""Checkpoints for the slow, paid stages of a video validation (NRC-9).

A video job runs download, OCR, transcript and judge in turn. Each stage stores its result in
video_stage_results under (tenant, the video's sha256, stage, tool version), so a retry or a second
job on the same file skips a finished stage and never pays for it twice. A stage that fails stores
nothing: it is retried alone, after the stages that finished.

run_stage ends the transaction before the stage's slow call, so no row lock or pooled connection is
held while it runs. Two workers that miss the same checkpoint at once may both compute it (the
lease keeps two workers off one job, but two jobs can share a file); the insert keeps the first
row and both get it, so the stored result is never overwritten and never doubled.
"""

import json
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Final
from uuid import UUID

from sqlalchemy import Row, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import VideoStageError
from app.db.session import bound_tenant
from app.models import VideoStageResult
from app.models.enums import VideoStage

# A summary holds small facts (frame times, durations, a transcript's text); the database does not
# bound it, so this does.
MAX_SUMMARY_BYTES: Final = 262_144
# Column sizes of video_stage_results (tests check they still match the model).
TOOL_VERSION_MAX_LENGTH: Final = 64
OUTPUT_KEY_MAX_LENGTH: Final = 1024
CHECKPOINT_CONSTRAINT: Final = "uq_video_stage_results_checkpoint"
_CHECKSUM: Final = re.compile(r"[0-9a-f]{64}")
# "https:", "s3:", "file:": a key never starts with a scheme.
_SCHEME: Final = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*:")
# \u0000 inside a JSON string (an odd number of backslashes before the u): jsonb refuses it.
_NUL_ESCAPE: Final = re.compile(r"(?<!\\)(?:\\\\)*\\u0000")

# Renews the job's lease; the same callable the image job takes (it commits).
Heartbeat = Callable[[AsyncSession], Awaitable[None]]
# What a stage computes: its summary, and the S3 key of its bulky output if it stored one.
StageSummary = tuple[dict[str, object], str | None]


@dataclass(frozen=True, slots=True)
class StageKey:
    # The checkpoint's identity is the first four fields. asset_id names the asset row that was
    # read (the table's foreign key); equal bytes uploaded twice share one checkpoint.
    tenant_id: UUID
    asset_checksum_sha256: str
    stage: VideoStage
    tool_version: str
    asset_id: UUID

    def __post_init__(self) -> None:
        if not _CHECKSUM.fullmatch(self.asset_checksum_sha256):
            raise VideoStageError("The checkpoint key needs the video's sha256 in lowercase hex.")
        if not self.tool_version.strip() or len(self.tool_version) > TOOL_VERSION_MAX_LENGTH:
            raise VideoStageError("The checkpoint key needs a tool version of 1 to 64 characters.")


@dataclass(frozen=True, slots=True)
class StageResult:
    id: UUID
    key: StageKey
    output_key: str | None
    summary: dict[str, object]
    created_at: datetime


def _checked_summary(summary: Mapping[str, object]) -> dict[str, object]:
    try:
        encoded = json.dumps(summary, allow_nan=False, ensure_ascii=False)
    except TypeError, ValueError:
        raise VideoStageError("The stage summary is not plain JSON.") from None
    if len(encoded.encode("utf-8")) > MAX_SUMMARY_BYTES:
        raise VideoStageError(f"The stage summary is over {MAX_SUMMARY_BYTES} bytes.")
    if _NUL_ESCAPE.search(encoded):
        raise VideoStageError("The stage summary holds a NUL character, which jsonb cannot store.")
    return dict(summary)


def _checked_output_key(output_key: str | None) -> None:
    if output_key is None:
        return
    if (
        not output_key
        or output_key != output_key.strip()
        or not output_key.isprintable()
        or len(output_key) > OUTPUT_KEY_MAX_LENGTH
        or output_key.startswith("/")
        or _SCHEME.match(output_key)
    ):
        raise VideoStageError("The stage output must be an S3 key, not a URL or a blank value.")


def _result(
    row: Row[UUID, UUID, UUID, str, VideoStage, str, str | None, dict[str, object], datetime],
) -> StageResult:
    return StageResult(
        id=row.id,
        key=StageKey(
            tenant_id=row.tenant_id,
            asset_checksum_sha256=row.asset_checksum_sha256,
            stage=row.stage,
            tool_version=row.tool_version,
            asset_id=row.asset_id,
        ),
        output_key=row.output_key,
        summary=row.summary,
        created_at=row.created_at,
    )


class StageStore:
    """Reads and writes checkpoints through a session bound to the tenant (as the worker role)."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    def _own(self, key: StageKey) -> None:
        if key.tenant_id != bound_tenant(self.db):
            raise VideoStageError("The checkpoint key is for another tenant than the session.")

    async def _read(self, key: StageKey) -> StageResult | None:
        row = (
            await self.db.execute(
                select(
                    VideoStageResult.id,
                    VideoStageResult.tenant_id,
                    VideoStageResult.asset_id,
                    VideoStageResult.asset_checksum_sha256,
                    VideoStageResult.stage,
                    VideoStageResult.tool_version,
                    VideoStageResult.output_key,
                    VideoStageResult.summary,
                    VideoStageResult.created_at,
                ).where(
                    VideoStageResult.tenant_id == key.tenant_id,
                    VideoStageResult.asset_checksum_sha256 == key.asset_checksum_sha256,
                    VideoStageResult.stage == key.stage,
                    VideoStageResult.tool_version == key.tool_version,
                )
            )
        ).one_or_none()
        return None if row is None else _result(row)

    async def get(self, key: StageKey) -> StageResult | None:
        """The stored checkpoint for this key, or None. Opens a transaction; the caller ends it."""
        self._own(key)
        return await self._read(key)

    async def put(
        self, key: StageKey, summary: Mapping[str, object], output_key: str | None = None
    ) -> StageResult:
        """Store the checkpoint and return the row that exists afterwards.

        Idempotent: when the key already has a checkpoint (an earlier attempt, or another worker
        that got there first) nothing is written and that first row is returned, so a stored
        result is never overwritten. The caller commits.

        Raises:
            VideoStageError: the summary is not JSON or is over MAX_SUMMARY_BYTES, or output_key is
                blank or not an S3 key.
        """
        self._own(key)
        checked = _checked_summary(summary)
        _checked_output_key(output_key)
        await self.db.execute(
            insert(VideoStageResult)
            .values(
                tenant_id=key.tenant_id,
                asset_id=key.asset_id,
                asset_checksum_sha256=key.asset_checksum_sha256,
                stage=key.stage,
                tool_version=key.tool_version,
                output_key=output_key,
                summary=checked,
            )
            .on_conflict_do_nothing(constraint=CHECKPOINT_CONSTRAINT)
        )
        # Another transaction's row (the conflict) is visible here once it has committed; the
        # insert above waited for that.
        stored = await self._read(key)
        if stored is None:
            raise VideoStageError("The stage checkpoint is missing right after it was stored.")
        return stored


async def run_stage(
    store: StageStore,
    key: StageKey,
    compute: Callable[[], Awaitable[StageSummary]],
    *,
    heartbeat: Heartbeat,
) -> StageResult:
    """The stage's checkpoint, computed and stored first if there is none.

    A stored checkpoint is returned as it is and compute is never called. Otherwise the
    transaction ends (so no lock or connection is held during compute), the lease is renewed, and
    compute runs with no transaction open; its result is stored in one short transaction. A
    compute that raises stores nothing and its exception propagates unchanged, so a failed stage
    is never stored and is retried alone.
    """
    existing = await store.get(key)
    # Ends the read transaction on a hit and on a miss.
    await store.db.commit()
    if existing is not None:
        return existing
    await heartbeat(store.db)
    await store.db.commit()
    summary, output_key = await compute()
    stored = await store.put(key, summary, output_key)
    await store.db.commit()
    return stored
