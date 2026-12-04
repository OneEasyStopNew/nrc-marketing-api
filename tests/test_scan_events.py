"""GuardDuty scan results off the media queue (NRC-3): parsing, the result table, the consumer."""

import asyncio
import json
import logging
from collections.abc import Sequence
from typing import Any

import pytest
from botocore.stub import Stubber
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import Settings, get_settings
from app.models.enums import ScanResultStatus
from app.services.scan_events import (
    GuardDutyScanEvent,
    QueueError,
    QueueMessage,
    ScanResultStore,
    SqsScanQueue,
    consume_scan_events,
    handle_messages,
    parse_scan_event,
)
from tests.conftest import APP_ROLE, WORKER_ROLE, Sessions, as_role

EVENTS_LOGGER = "app.services.scan_events"
QUEUE_URL = "https://sqs.test.invalid/000000000000/media-queue"
BUCKET = "test-media-bucket"
KEY = "uploads/2026/12/3f5d2c1e-0000-4000-8000-000000000001.png"
EARLIER = "2026-12-04T10:00:00Z"
LATER = "2026-12-04T10:05:00Z"


def _event(
    status: str = "NO_THREATS_FOUND",
    *,
    version: str | None = "v1",
    key: str = KEY,
    when: str = EARLIER,
) -> dict[str, Any]:
    # Shaped like the EventBridge event GuardDuty Malware Protection for S3 sends, with fields
    # the worker does not use.
    found: dict[str, Any] = {"bucketName": BUCKET, "objectKey": key, "eTag": "abc"}
    if version is not None:
        found["versionId"] = version
    return {
        "version": "0",
        "id": "evt-1",
        "detail-type": "GuardDuty Malware Protection Object Scan Result",
        "source": "aws.guardduty",
        "time": when,
        "detail": {
            "schemaVersion": "1.0",
            "scanStatus": "COMPLETED",
            "resourceType": "S3_OBJECT",
            "s3ObjectDetails": found,
            "scanResultDetails": {"scanResultStatus": status, "threats": None},
        },
    }


def _body(event: dict[str, Any]) -> str:
    return json.dumps(event)


def _parsed(event: dict[str, Any]) -> GuardDutyScanEvent:
    parsed = parse_scan_event(_body(event))
    assert parsed is not None
    return parsed


def _errors(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == EVENTS_LOGGER and r.levelno >= logging.ERROR
    ]


@pytest.fixture(autouse=True)
def local_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    # Dummy values so botocore can sign; the Stubber answers every call.
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "localdev")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "localdev-password")
    monkeypatch.delenv("AWS_PROFILE", raising=False)


@pytest.fixture
def settings() -> Settings:
    return get_settings().model_copy(
        update={
            "aws_profile": None,
            "aws_endpoint_url_sqs": None,
            "media_events_wait_seconds": 0,
            "worker_poll_interval_seconds": 0.01,
            "worker_backoff_base_seconds": 0.01,
        }
    )


# ---- Parsing


def test_a_scan_result_event_is_read() -> None:
    parsed = _parsed(_event("THREATS_FOUND", version="v7"))

    assert parsed.detail.s3_object.bucket == BUCKET
    assert parsed.detail.s3_object.key == KEY
    assert parsed.detail.s3_object.version_id == "v7"
    assert parsed.detail.scan.status is ScanResultStatus.THREATS_FOUND
    assert parsed.time.isoformat() == "2026-12-04T10:00:00+00:00"


@pytest.mark.parametrize("status", list(ScanResultStatus))
def test_every_documented_status_is_read(status: ScanResultStatus) -> None:
    assert _parsed(_event(status.value)).detail.scan.status is status


def test_an_s3_object_created_event_is_ignored_without_an_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    created = {"source": "aws.s3", "detail-type": "Object Created", "detail": {"bucket": {}}}

    with caplog.at_level(logging.DEBUG, logger=EVENTS_LOGGER):
        assert parse_scan_event(_body(created)) is None

    assert _errors(caplog) == []


@pytest.mark.parametrize("body", ["not json", "[]", '{"source": "aws.guardduty"}', ""])
def test_a_message_that_is_not_an_event_is_dropped_with_an_error(
    body: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR, logger=EVENTS_LOGGER):
        assert parse_scan_event(body) is None

    assert len(_errors(caplog)) == 1


@pytest.mark.parametrize(
    ("event", "field"),
    [
        pytest.param(_event("QUARANTINED"), "scanResultStatus", id="unknown-status"),
        pytest.param(_event(version=None), "versionId", id="no-version-id"),
        pytest.param(_event(version=""), "versionId", id="blank-version-id"),
        pytest.param(_event(when="2026-12-04T10:00:00"), "time", id="time-without-offset"),
    ],
)
def test_a_scan_result_that_cannot_be_matched_is_dropped_with_an_error(
    event: dict[str, Any], field: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR, logger=EVENTS_LOGGER):
        assert parse_scan_event(_body(event)) is None

    (message,) = _errors(caplog)
    assert field in message
    # Field names only: the values (the key is an upload's) stay out of the log.
    assert KEY not in message
    assert BUCKET not in message


# ---- The result table


async def test_each_status_is_stored_and_read_back_for_its_own_version(
    connection: AsyncConnection, sessions: Sessions
) -> None:
    store = ScanResultStore(sessions)
    for version, status in enumerate(ScanResultStatus):
        await store.record(_parsed(_event(status.value, version=f"v{version}")))

    for version, status in enumerate(ScanResultStatus):
        assert await store.status(BUCKET, KEY, f"v{version}") is status
    # Another version of the key, another key and another bucket have no result.
    assert await store.status(BUCKET, KEY, "v-other") is None
    assert await store.status(BUCKET, KEY + ".x", "v0") is None
    assert await store.status("other-bucket", KEY, "v0") is None


async def test_a_duplicate_delivery_changes_nothing(
    connection: AsyncConnection, sessions: Sessions
) -> None:
    store = ScanResultStore(sessions)
    event = _parsed(_event("NO_THREATS_FOUND"))

    await store.record(event)
    await store.record(event)

    assert await store.status(BUCKET, KEY, "v1") is ScanResultStatus.NO_THREATS_FOUND
    count = await connection.scalar(text("SELECT count(*) FROM media_scan_results"))
    assert count == 1


async def test_a_newer_report_for_the_same_version_replaces_an_older_one(
    sessions: Sessions,
) -> None:
    store = ScanResultStore(sessions)
    await store.record(_parsed(_event("FAILED", when=EARLIER)))

    await store.record(_parsed(_event("NO_THREATS_FOUND", when=LATER)))

    assert await store.status(BUCKET, KEY, "v1") is ScanResultStatus.NO_THREATS_FOUND


async def test_an_older_report_arriving_late_does_not_replace_a_newer_one(
    sessions: Sessions,
) -> None:
    store = ScanResultStore(sessions)
    await store.record(_parsed(_event("NO_THREATS_FOUND", when=LATER)))

    await store.record(_parsed(_event("FAILED", when=EARLIER)))

    assert await store.status(BUCKET, KEY, "v1") is ScanResultStatus.NO_THREATS_FOUND


async def test_a_version_found_infected_stays_infected(sessions: Sessions) -> None:
    store = ScanResultStore(sessions)
    await store.record(_parsed(_event("THREATS_FOUND", when=EARLIER)))

    await store.record(_parsed(_event("NO_THREATS_FOUND", when=LATER)))

    assert await store.status(BUCKET, KEY, "v1") is ScanResultStatus.THREATS_FOUND


# ---- Who may touch the table


async def _denied(connection: AsyncConnection, sql: str) -> bool:
    savepoint = await connection.begin_nested()
    try:
        await connection.execute(text(sql))
    except DBAPIError as error:
        message = str(error)
    else:
        message = ""
    await savepoint.rollback()
    return "permission denied" in message


async def test_the_table_belongs_to_the_worker(connection: AsyncConnection) -> None:
    statements = {
        "select": "SELECT count(*) FROM media_scan_results",
        "insert": (
            "INSERT INTO media_scan_results (bucket, s3_key, s3_version_id, status, reported_at)"
            " VALUES ('b', 'uploads/k', 'v', 'FAILED', now())"
        ),
        "settle": "UPDATE media_scan_results SET status = 'FAILED', reported_at = now()",
        "rewrite": "UPDATE media_scan_results SET s3_key = 'uploads/other'",
        "delete": "DELETE FROM media_scan_results",
    }
    denied: dict[str, dict[str, bool]] = {}
    for role in (APP_ROLE, WORKER_ROLE):
        await as_role(connection, role)
        denied[role] = {name: await _denied(connection, sql) for name, sql in statements.items()}

    assert all(denied[APP_ROLE].values())
    assert denied[WORKER_ROLE] == {
        "select": False,
        "insert": False,
        "settle": False,
        "rewrite": True,
        "delete": True,
    }


# ---- Handling a batch


class FakeQueue:
    def __init__(self, batches: Sequence[Sequence[QueueMessage] | Exception]) -> None:
        self._batches = list(batches)
        self.deleted: list[str] = []
        self.deletion = asyncio.Event()

    async def receive(self) -> Sequence[QueueMessage]:
        if not self._batches:
            return []
        batch = self._batches.pop(0)
        if isinstance(batch, Exception):
            raise batch
        return batch

    async def delete(self, receipt: str) -> None:
        self.deleted.append(receipt)
        self.deletion.set()


def _message(receipt: str, body: str) -> QueueMessage:
    return QueueMessage(body=body, receipt=receipt)


async def test_a_batch_stores_scan_results_and_deletes_what_is_done(
    sessions: Sessions, caplog: pytest.LogCaptureFixture
) -> None:
    created = {"source": "aws.s3", "detail-type": "Object Created", "detail": {}}
    queue = FakeQueue(
        [
            [
                _message("r-scan", _body(_event("THREATS_FOUND", version="v1"))),
                _message("r-created", _body(created)),
                _message("r-junk", "not json"),
                _message("r-unknown", _body(_event("QUARANTINED", version="v2"))),
            ]
        ]
    )
    store = ScanResultStore(sessions)

    with caplog.at_level(logging.INFO, logger=EVENTS_LOGGER):
        assert await handle_messages(queue, store) == 4

    # Every message is gone: the stored one, and the three that can never be used.
    assert queue.deleted == ["r-scan", "r-created", "r-junk", "r-unknown"]
    assert await store.status(BUCKET, KEY, "v1") is ScanResultStatus.THREATS_FOUND
    assert await store.status(BUCKET, KEY, "v2") is None
    assert len(_errors(caplog)) == 2


async def test_a_result_that_cannot_be_stored_stays_on_the_queue(
    sessions: Sessions, caplog: pytest.LogCaptureFixture
) -> None:
    class Failing(ScanResultStore):
        async def record(self, event: GuardDutyScanEvent) -> None:
            if event.detail.s3_object.version_id == "v-bad":
                raise ConnectionError("database is down")
            await super().record(event)

    queue = FakeQueue(
        [
            [
                _message("r-bad", _body(_event("NO_THREATS_FOUND", version="v-bad"))),
                _message("r-good", _body(_event("NO_THREATS_FOUND", version="v-good"))),
            ]
        ]
    )
    store = Failing(sessions)

    with caplog.at_level(logging.ERROR, logger=EVENTS_LOGGER):
        await handle_messages(queue, store)

    # The failed one is not deleted, so it is delivered again; the next one is not held up.
    assert queue.deleted == ["r-good"]
    assert await store.status(BUCKET, KEY, "v-good") is ScanResultStatus.NO_THREATS_FOUND
    assert await store.status(BUCKET, KEY, "v-bad") is None
    assert any("left on the queue" in message for message in _errors(caplog))


# ---- The consumer loop


async def test_the_consumer_survives_a_queue_fault_and_stops_on_request(
    sessions: Sessions, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    queue = FakeQueue(
        [QueueError(), [_message("r1", _body(_event("NO_THREATS_FOUND")))]],
    )
    store = ScanResultStore(sessions)
    stop = asyncio.Event()

    with caplog.at_level(logging.ERROR, logger=EVENTS_LOGGER):
        task = asyncio.create_task(consume_scan_events(queue, store, stop, settings))
        async with asyncio.timeout(10):
            await queue.deletion.wait()
        stop.set()
        async with asyncio.timeout(10):
            await task

    assert queue.deleted == ["r1"]
    assert await store.status(BUCKET, KEY, "v1") is ScanResultStatus.NO_THREATS_FOUND
    assert any("media queue handling failed" in message for message in _errors(caplog))


async def test_the_consumer_takes_nothing_once_stopped(
    sessions: Sessions, settings: Settings
) -> None:
    queue = FakeQueue([[_message("r1", _body(_event()))]])
    stop = asyncio.Event()
    stop.set()

    async with asyncio.timeout(10):
        await consume_scan_events(queue, ScanResultStore(sessions), stop, settings)

    assert queue.deleted == []


# ---- The SQS client (botocore's Stubber, no AWS calls)


def test_the_queue_client_makes_one_attempt_per_call(settings: Settings) -> None:
    queue = SqsScanQueue(settings, QUEUE_URL)

    # The worker loop owns retries; a second layer would multiply calls under throttling.
    assert queue._client.meta.config.retries["total_max_attempts"] == 1


async def test_receive_and_delete_use_the_configured_queue(settings: Settings) -> None:
    queue = SqsScanQueue(settings, QUEUE_URL)
    stubber = Stubber(queue._client)
    stubber.add_response(
        "receive_message",
        {"Messages": [{"MessageId": "m1", "ReceiptHandle": "rh1", "Body": "{}"}]},
        {"QueueUrl": QUEUE_URL, "MaxNumberOfMessages": 10, "WaitTimeSeconds": 0},
    )
    stubber.add_response("delete_message", {}, {"QueueUrl": QUEUE_URL, "ReceiptHandle": "rh1"})
    with stubber:
        messages = await queue.receive()
        await queue.delete("rh1")
    stubber.assert_no_pending_responses()

    assert messages == [QueueMessage(body="{}", receipt="rh1")]


async def test_a_queue_failure_is_a_queue_error_without_the_url(settings: Settings) -> None:
    queue = SqsScanQueue(settings, QUEUE_URL)
    stubber = Stubber(queue._client)
    stubber.add_client_error("receive_message", service_error_code="AccessDenied")
    stubber.add_client_error("delete_message", service_error_code="ReceiptHandleIsInvalid")
    with stubber:
        with pytest.raises(QueueError, match="Queue request failed") as received:
            await queue.receive()
        with pytest.raises(QueueError, match="Queue request failed"):
            await queue.delete("rh1")

    assert QUEUE_URL not in str(received.value)
