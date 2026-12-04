"""GuardDuty scan results taken off the media queue (NRC-3).

GuardDuty Malware Protection for S3 sends one "Object Scan Result" event per scanned object
version, through EventBridge, to the media queue (the queue also carries S3 Object Created
events, which are not used here). The media worker stores each result in media_scan_results,
keyed by bucket, key and version id; GuardDutyScanner reads it from there.

A message is deleted once it can never be used (not a scan result, or unreadable) or has been
stored. When the database write fails it stays on the queue and comes back. Dropping an unusable
result is safe: the upload then has no verdict from the queue and falls back to the object tag,
or waits, and never counts as clean.
"""

import asyncio
import logging
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Final, Literal, Protocol

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import and_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.models import MediaScanResult
from app.models.enums import ScanResultStatus

logger = logging.getLogger(__name__)

GUARDDUTY_SOURCE: Final = "aws.guardduty"
GUARDDUTY_DETAIL_TYPE: Final = "GuardDuty Malware Protection Object Scan Result"
# SQS returns at most 10 messages per receive call.
RECEIVE_BATCH_MAX: Final = 10
# The receive call's read timeout is the long-poll wait plus this, so the client never gives up
# before the poll ends.
_READ_TIMEOUT_MARGIN_SECONDS: Final = 10


class QueueError(RuntimeError):
    # Fixed message on purpose: boto3 errors can carry the queue URL.
    def __init__(self) -> None:
        super().__init__("Queue request failed")


@dataclass(frozen=True, slots=True)
class QueueMessage:
    body: str
    receipt: str


class ScanQueue(Protocol):
    async def receive(self) -> Sequence[QueueMessage]: ...

    async def delete(self, receipt: str) -> None: ...


class _Envelope(BaseModel):
    model_config = ConfigDict(extra="ignore")

    source: str
    detail_type: str = Field(alias="detail-type")


class _ObjectDetails(BaseModel):
    model_config = ConfigDict(extra="ignore")

    bucket: str = Field(alias="bucketName", min_length=1, max_length=63)
    key: str = Field(alias="objectKey", min_length=1, max_length=1024)
    version_id: str = Field(alias="versionId", min_length=1, max_length=1024)


class _ScanDetails(BaseModel):
    model_config = ConfigDict(extra="ignore")

    status: ScanResultStatus = Field(alias="scanResultStatus")


class _Detail(BaseModel):
    model_config = ConfigDict(extra="ignore")

    s3_object: _ObjectDetails = Field(alias="s3ObjectDetails")
    scan: _ScanDetails = Field(alias="scanResultDetails")


class GuardDutyScanEvent(BaseModel):
    """The parts of the scan-result event the worker uses; anything else in it is ignored."""

    model_config = ConfigDict(extra="ignore")

    source: Literal["aws.guardduty"]
    detail_type: Literal["GuardDuty Malware Protection Object Scan Result"] = Field(
        alias="detail-type"
    )
    time: AwareDatetime
    detail: _Detail


class ScanResultStore:
    """media_scan_results, as the media worker (marketing_worker, no tenant) uses it."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def status(self, bucket: str, key: str, version_id: str) -> ScanResultStatus | None:
        async with self._sessions() as db:
            return await db.scalar(
                select(MediaScanResult.status).where(
                    MediaScanResult.bucket == bucket,
                    MediaScanResult.s3_key == key,
                    MediaScanResult.s3_version_id == version_id,
                )
            )

    async def record(self, event: GuardDutyScanEvent) -> None:
        # A duplicate delivery changes nothing. A newer report for the same version replaces an
        # older one (a re-scan), except that THREATS_FOUND is never replaced: a version found
        # infected stays infected.
        found = event.detail.s3_object
        statement = pg_insert(MediaScanResult).values(
            bucket=found.bucket,
            s3_key=found.key,
            s3_version_id=found.version_id,
            status=event.detail.scan.status,
            reported_at=event.time,
        )
        statement = statement.on_conflict_do_update(
            index_elements=[
                MediaScanResult.bucket,
                MediaScanResult.s3_key,
                MediaScanResult.s3_version_id,
            ],
            set_={
                "status": statement.excluded.status,
                "reported_at": statement.excluded.reported_at,
            },
            where=and_(
                MediaScanResult.reported_at < statement.excluded.reported_at,
                MediaScanResult.status != ScanResultStatus.THREATS_FOUND,
            ),
        )
        async with self._sessions() as db:
            await db.execute(statement)
            await db.commit()


class SqsScanQueue:
    # Built when the worker starts, not inside a handler: creating a boto3 client blocks.
    def __init__(self, settings: Settings, queue_url: str) -> None:
        self._url = queue_url
        self._wait = settings.media_events_wait_seconds
        session = boto3.Session(profile_name=settings.aws_profile)
        # The worker loop owns retries, so the client makes one attempt per call.
        client_config = Config(
            connect_timeout=settings.s3_connect_timeout_seconds,
            read_timeout=self._wait + _READ_TIMEOUT_MARGIN_SECONDS,
            retries={"total_max_attempts": 1},
        )
        # The SQS type stubs are not a dependency, so the client is untyped.
        self._client: Any = session.client(
            "sqs",
            region_name=settings.aws_region,
            endpoint_url=settings.aws_endpoint_url_sqs,
            config=client_config,
        )

    async def receive(self) -> Sequence[QueueMessage]:
        return await asyncio.to_thread(self._receive)

    def _receive(self) -> Sequence[QueueMessage]:
        try:
            response = self._client.receive_message(
                QueueUrl=self._url,
                MaxNumberOfMessages=RECEIVE_BATCH_MAX,
                WaitTimeSeconds=self._wait,
            )
        except ClientError, BotoCoreError:
            raise QueueError from None
        return [
            QueueMessage(body=item["Body"], receipt=item["ReceiptHandle"])
            for item in response.get("Messages", [])
        ]

    async def delete(self, receipt: str) -> None:
        await asyncio.to_thread(self._delete, receipt)

    def _delete(self, receipt: str) -> None:
        try:
            self._client.delete_message(QueueUrl=self._url, ReceiptHandle=receipt)
        except ClientError, BotoCoreError:
            raise QueueError from None


def parse_scan_event(body: str) -> GuardDutyScanEvent | None:
    """The scan result in a message body, or None when the message is not one.

    A GuardDuty scan result that cannot be read (an unknown status, no version id) is logged at
    ERROR and also returns None: it can never be matched to an upload.
    """
    try:
        envelope = _Envelope.model_validate_json(body)
    except ValidationError:
        logger.error("media queue message is not an event, dropped")
        return None
    if (envelope.source, envelope.detail_type) != (GUARDDUTY_SOURCE, GUARDDUTY_DETAIL_TYPE):
        # S3 Object Created events share the queue.
        logger.debug("media queue event ignored source=%s", envelope.source)
        return None
    try:
        return GuardDutyScanEvent.model_validate_json(body)
    except ValidationError as error:
        # Field names only: the error text would echo the values.
        fields = sorted({".".join(str(part) for part in item["loc"]) for item in error.errors()})
        logger.error("GuardDuty scan result unreadable, dropped fields=%s", ",".join(fields))
        return None


async def handle_messages(queue: ScanQueue, store: ScanResultStore) -> int:
    """Receive one batch, store the scan results in it, delete what is done. Returns the count."""
    messages = await queue.receive()
    for message in messages:
        event = parse_scan_event(message.body)
        if event is not None:
            try:
                await store.record(event)
            except Exception:
                # Kept on the queue: it is delivered again once the database answers.
                logger.exception("scan result not stored, left on the queue")
                continue
            logger.info(
                "scan result stored status=%s key=%s version=%s",
                event.detail.scan.status.value,
                event.detail.s3_object.key,
                event.detail.s3_object.version_id,
            )
        await queue.delete(message.receipt)
    return len(messages)


async def consume_scan_events(
    queue: ScanQueue, store: ScanResultStore, stop: asyncio.Event, settings: Settings
) -> None:
    # Until stop is set. A fault is logged and retried after a pause, never
    # fatal: uploads then wait for their result (or read the tag) instead of the worker dying.
    while not stop.is_set():
        pause = settings.worker_poll_interval_seconds
        try:
            if await handle_messages(queue, store):
                continue
        except Exception:
            # Not only QueueError: any other fault must not end the task silently, or the worker
            # would run on with the tag as its only source.
            logger.exception("media queue handling failed")
            pause = settings.worker_backoff_base_seconds
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), pause)
