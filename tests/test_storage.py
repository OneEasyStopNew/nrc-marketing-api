"""Object storage against the local SeaweedFS (bucket nrc-test-media)."""

import base64
import hashlib
import re
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import boto3
import httpx
import pytest
from botocore.config import Config as BotoConfig

from app.core.config import Settings, get_settings
from app.services.storage import (
    GENERATED_IMAGE_RETENTION,
    UPLOAD_RETENTION,
    ObjectStorage,
    ObjectVersion,
    PresignedUpload,
    StorageError,
    StorageNotConfiguredError,
    StorageTimeoutError,
    new_upload_key,
)
from tests.conftest import BUCKET, ENDPOINT, needs_seaweedfs


@pytest.fixture(autouse=True)
def local_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    # Local-only values that open the SeaweedFS container, not AWS.
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "localdev")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "localdev-password")
    monkeypatch.delenv("AWS_PROFILE", raising=False)


@pytest.fixture
def settings() -> Settings:
    return get_settings().model_copy(
        update={
            "aws_s3_bucket": BUCKET,
            "aws_endpoint_url_s3": ENDPOINT,
            "s3_force_path_style": True,
            "aws_profile": None,
        }
    )


@pytest.fixture
def storage(settings: Settings) -> ObjectStorage:
    return ObjectStorage(settings)


def test_missing_bucket_is_not_configured(settings: Settings) -> None:
    with pytest.raises(StorageNotConfiguredError):
        ObjectStorage(settings.model_copy(update={"aws_s3_bucket": None}))


@needs_seaweedfs
async def test_save_then_read_round_trip(storage: ObjectStorage) -> None:
    content = b"\x89PNG-test-bytes"
    stored = await storage.save_generated_image(content, ext="png", content_type="image/png")

    assert stored.bucket == BUCKET
    assert re.fullmatch(r"generated-images/\d{4}/\d{2}/[0-9a-f-]{36}\.png", stored.key)
    assert stored.version_id
    assert stored.size_bytes == len(content)
    assert stored.checksum_sha256 == hashlib.sha256(content).hexdigest()
    assert stored.content_type == "image/png"
    assert await storage.read(stored.key, version_id=stored.version_id) == content
    assert await storage.read(stored.key) == content


@needs_seaweedfs
async def test_a_clip_is_streamed_from_its_file_with_the_hash_taken_while_it_was_written(
    storage: ObjectStorage, tmp_path: Path
) -> None:
    # Larger than one read chunk, so a body that was cut short or buffered wrongly would differ.
    content = b"mp4-test-bytes" * 200_000
    path = tmp_path / "clip.mp4"
    path.write_bytes(content)
    digest = hashlib.sha256(content).hexdigest()

    stored = await storage.save_generated_video(path, size_bytes=len(content), sha256_hex=digest)

    assert re.fullmatch(r"generated-videos/\d{4}/\d{2}/[0-9a-f-]{36}\.mp4", stored.key)
    assert stored.version_id
    assert (stored.size_bytes, stored.checksum_sha256) == (len(content), digest)
    assert stored.content_type == "video/mp4"
    assert await storage.read(stored.key, version_id=stored.version_id) == content


@needs_seaweedfs
async def test_a_clip_whose_hash_is_wrong_is_refused_by_the_store(
    storage: ObjectStorage, tmp_path: Path
) -> None:
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"mp4-test-bytes")

    # S3 checks the upload against the SHA-256 it was given: a corrupted file never lands.
    with pytest.raises(StorageError):
        await storage.save_generated_video(
            path, size_bytes=14, sha256_hex=hashlib.sha256(b"other").hexdigest()
        )


@needs_seaweedfs
async def test_object_is_tagged(storage: ObjectStorage, settings: Settings) -> None:
    stored = await storage.save_generated_image(b"tagged", ext="jpg", content_type="image/jpeg")

    client = boto3.Session().client("s3", region_name=settings.aws_region, endpoint_url=ENDPOINT)
    tags = client.get_object_tagging(Bucket=BUCKET, Key=stored.key)["TagSet"]
    assert {tag["Key"]: tag["Value"] for tag in tags} == {
        "doc-type": "generated-image",
        "retention": GENERATED_IMAGE_RETENTION,
    }


@needs_seaweedfs
async def test_presigned_get_downloads_same_bytes(
    storage: ObjectStorage, settings: Settings
) -> None:
    content = b"presigned-bytes"
    stored = await storage.save_generated_image(content, ext="png", content_type="image/png")

    url = await storage.presigned_get(
        stored.key, version_id=stored.version_id, expires_in=settings.asset_url_ttl_seconds
    )

    query = parse_qs(urlsplit(url).query)
    assert int(query["X-Amz-Expires"][0]) <= settings.asset_url_ttl_seconds
    async with httpx.AsyncClient() as client:
        response = await client.get(url)
    assert response.status_code == 200
    assert response.content == content


@needs_seaweedfs
async def test_each_save_gets_a_new_key(storage: ObjectStorage) -> None:
    first = await storage.save_generated_image(b"same", ext="png", content_type="image/png")
    second = await storage.save_generated_image(b"same", ext="png", content_type="image/png")

    assert first.key != second.key
    assert first.checksum_sha256 == second.checksum_sha256


async def test_presigned_ttl_is_clamped_to_the_configured_maximum(storage: ObjectStorage) -> None:
    url = await storage.presigned_get("generated-images/x.png", expires_in=86_400)
    expires = int(parse_qs(urlsplit(url).query)["X-Amz-Expires"][0])
    assert expires == get_settings().asset_url_ttl_seconds


async def test_unsupported_extension_is_rejected(storage: ObjectStorage) -> None:
    with pytest.raises(ValueError, match="ext"):
        await storage.save_generated_image(b"x", ext="svg", content_type="image/png")


async def test_unreachable_endpoint_raises_safe_storage_error(settings: Settings) -> None:
    broken = ObjectStorage(
        settings.model_copy(update={"aws_endpoint_url_s3": "http://127.0.0.1:1"})
    )
    with pytest.raises(StorageError) as raised:
        await broken.save_generated_image(b"x", ext="png", content_type="image/png")
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__
    assert BUCKET not in str(raised.value)
    assert "127.0.0.1" not in str(raised.value)
    with pytest.raises(StorageError):
        await broken.read("generated-images/x.png")


async def test_missing_version_id_is_logged_and_kept_none(
    storage: ObjectStorage, caplog: pytest.LogCaptureFixture
) -> None:
    class NoVersion:
        def put_object(self, **kwargs: object) -> dict[str, str]:
            return {}

    storage._client = NoVersion()  # type: ignore[assignment]
    with caplog.at_level("WARNING"):
        stored = await storage.save_generated_image(b"x", ext="png", content_type="image/png")
    assert stored.version_id is None
    assert "no version id" in caplog.text


def test_s3_client_timeouts_and_retries_come_from_settings() -> None:
    settings = get_settings().model_copy(
        update={
            "s3_connect_timeout_seconds": 2.5,
            "s3_read_timeout_seconds": 12.0,
            "s3_max_retries": 4,
        }
    )

    config: Any = ObjectStorage(settings)._client.meta.config

    assert (config.connect_timeout, config.read_timeout) == (2.5, 12.0)
    # botocore counts the first attempt too: 4 retries are 5 attempts.
    assert config.retries == {"total_max_attempts": 5, "mode": "standard"}


# Client uploads (NRC-3): presigned PUT and HEAD.
UPLOAD_BYTES = b"\x89PNG-declared-upload-bytes"
UPLOAD_ERROR_MESSAGE = "Object storage request failed"


async def _presign_upload(
    storage: ObjectStorage,
    content: bytes = UPLOAD_BYTES,
    *,
    content_type: str = "image/png",
    expires_in: int = 600,
) -> PresignedUpload:
    return await storage.presigned_put(
        new_upload_key(content_type),
        content_type=content_type,
        size_bytes=len(content),
        checksum_sha256=hashlib.sha256(content).hexdigest(),
        expires_in=expires_in,
    )


async def _put(upload: PresignedUpload, content: bytes) -> httpx.Response:
    # Exactly the returned headers; httpx adds the real Content-Length and Host itself.
    async with httpx.AsyncClient() as client:
        return await client.request(
            upload.method, upload.url, content=content, headers=dict(upload.headers)
        )


def test_new_upload_key_layout_and_extension() -> None:
    now = datetime.now(UTC)
    png = new_upload_key("image/png")
    jpeg = new_upload_key("image/jpeg")

    assert re.fullmatch(rf"uploads/{now:%Y}/{now:%m}/[0-9a-f-]{{36}}\.png", png)
    assert re.fullmatch(rf"uploads/{now:%Y}/{now:%m}/[0-9a-f-]{{36}}\.jpg", jpeg)
    assert new_upload_key("image/png") != png


def test_new_upload_key_rejects_an_unmapped_type() -> None:
    with pytest.raises(ValueError, match="No upload extension for content type"):
        new_upload_key("image/gif")


async def test_presigned_put_signs_type_length_checksum_and_tags(storage: ObjectStorage) -> None:
    upload = await _presign_upload(storage)

    query = parse_qs(urlsplit(upload.url).query)
    assert set(query["X-Amz-SignedHeaders"][0].split(";")) == {
        "content-length",
        "content-type",
        "host",
        "x-amz-checksum-sha256",
        "x-amz-tagging",
    }
    checksum = base64.b64encode(hashlib.sha256(UPLOAD_BYTES).digest()).decode("ascii")
    assert upload.method == "PUT"
    assert dict(upload.headers) == {
        "Content-Type": "image/png",
        "x-amz-checksum-sha256": checksum,
        "x-amz-tagging": f"doc-type=upload&retention={UPLOAD_RETENTION}",
    }


async def test_presigned_put_ttl_is_clamped_to_the_upload_setting(storage: ObjectStorage) -> None:
    before = datetime.now(UTC)
    upload = await _presign_upload(storage, expires_in=86_400)

    setting = get_settings().upload_url_ttl_seconds
    assert int(parse_qs(urlsplit(upload.url).query)["X-Amz-Expires"][0]) == setting
    assert before + timedelta(seconds=setting) <= upload.expires_at
    assert upload.expires_at <= datetime.now(UTC) + timedelta(seconds=setting)


async def test_presigned_put_error_never_carries_the_url(settings: Settings) -> None:
    # A bucket name boto3 refuses to build a URL for.
    broken = ObjectStorage(settings.model_copy(update={"aws_s3_bucket": "Not A Bucket!"}))

    with pytest.raises(StorageError, match=UPLOAD_ERROR_MESSAGE) as raised:
        await _presign_upload(broken)

    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__
    for fragment in ("Not A Bucket", "127.0.0.1", "uploads/", "X-Amz"):
        assert fragment not in str(raised.value)


@needs_seaweedfs
async def test_presigned_put_upload_then_head_and_read(
    storage: ObjectStorage, settings: Settings
) -> None:
    upload = await _presign_upload(storage)

    response = await _put(upload, UPLOAD_BYTES)
    assert response.status_code == 200

    head = await storage.head(upload.key)
    assert head is not None
    assert head.size_bytes == len(UPLOAD_BYTES)
    assert head.checksum_sha256 == hashlib.sha256(UPLOAD_BYTES).hexdigest()
    assert head.content_type == "image/png"
    # SeaweedFS versions the test bucket, as the generated-image round trip also relies on.
    assert head.version_id
    assert await storage.read(upload.key, version_id=head.version_id) == UPLOAD_BYTES
    assert await storage.head(upload.key, version_id=head.version_id) == head

    client = boto3.Session().client("s3", region_name=settings.aws_region, endpoint_url=ENDPOINT)
    tags = client.get_object_tagging(Bucket=BUCKET, Key=upload.key)["TagSet"]
    assert {tag["Key"]: tag["Value"] for tag in tags} == {
        "doc-type": "upload",
        "retention": UPLOAD_RETENTION,
    }


@needs_seaweedfs
async def test_presigned_put_refuses_wrong_bytes_of_the_same_length(
    storage: ObjectStorage,
) -> None:
    upload = await _presign_upload(storage)

    response = await _put(upload, b"X" * len(UPLOAD_BYTES))

    # SeaweedFS verifies the signed x-amz-checksum-sha256 and answers 400 BadDigest.
    assert response.status_code == 400
    assert "BadDigest" in response.text
    assert await storage.head(upload.key) is None


@needs_seaweedfs
async def test_presigned_put_refuses_a_different_length(storage: ObjectStorage) -> None:
    upload = await _presign_upload(storage)

    response = await _put(upload, UPLOAD_BYTES + b"extra")

    # Content-Length is signed, so a different length fails the signature check.
    assert response.status_code == 403
    assert "SignatureDoesNotMatch" in response.text
    assert await storage.head(upload.key) is None


@needs_seaweedfs
async def test_head_of_a_missing_key_or_version_is_none(storage: ObjectStorage) -> None:
    upload = await _presign_upload(storage)
    assert (await _put(upload, UPLOAD_BYTES)).status_code == 200

    assert await storage.head(new_upload_key("image/png")) is None
    assert await storage.head(upload.key, version_id="0" * 32) is None


async def test_head_unreachable_endpoint_raises_safe_storage_error(settings: Settings) -> None:
    broken = ObjectStorage(
        settings.model_copy(update={"aws_endpoint_url_s3": "http://127.0.0.1:1"})
    )
    with pytest.raises(StorageError, match=UPLOAD_ERROR_MESSAGE) as raised:
        await broken.head("uploads/2026/11/x.png")
    assert raised.value.__cause__ is None
    assert "127.0.0.1" not in str(raised.value)


@pytest.mark.parametrize(
    ("reported", "expected"),
    [
        pytest.param(
            base64.b64encode(hashlib.sha256(b"x").digest()).decode(),
            hashlib.sha256(b"x").hexdigest(),
            id="full-object",
        ),
        # A multipart object's checksum covers its parts, not the file (code review, NRC-3).
        pytest.param(
            base64.b64encode(hashlib.sha256(b"x").digest()).decode() + "-3",
            None,
            id="multipart-composite",
        ),
        pytest.param("not base64!", None, id="malformed"),
        pytest.param(base64.b64encode(b"short").decode(), None, id="wrong-length"),
        pytest.param(None, None, id="absent"),
    ],
)
async def test_head_reports_only_a_full_object_sha256(
    storage: ObjectStorage,
    monkeypatch: pytest.MonkeyPatch,
    reported: str | None,
    expected: str | None,
) -> None:
    response: dict[str, object] = {
        "ContentLength": 1,
        "VersionId": "v1",
        "ContentType": "image/png",
    }
    if reported is not None:
        response["ChecksumSHA256"] = reported
    monkeypatch.setattr(storage._client, "head_object", lambda **_: response)

    head = await storage.head("uploads/2026/11/x.png")

    assert head is not None
    assert head.checksum_sha256 == expected


# ---- Object versions, for the upload cleanup job


def _raw_client() -> Any:
    # A plain client to set up versions the way the bucket would have them.
    return boto3.client(
        "s3",
        endpoint_url=ENDPOINT,
        region_name="us-east-1",
        config=BotoConfig(s3={"addressing_style": "path"}),
    )


def _versions_under(prefix: str) -> list[tuple[str, str, bool]]:
    listed = _raw_client().list_object_versions(Bucket=BUCKET, Prefix=prefix)
    return sorted(
        [(v["Key"], v["VersionId"], False) for v in listed.get("Versions", [])]
        + [(m["Key"], m["VersionId"], True) for m in listed.get("DeleteMarkers", [])]
    )


def _version(key: str) -> ObjectVersion:
    return ObjectVersion(
        key=key,
        version_id="v1",
        is_delete_marker=False,
        last_modified=datetime.now(UTC),
        size_bytes=1,
    )


@needs_seaweedfs
async def test_the_test_bucket_is_versioned(storage: ObjectStorage) -> None:
    assert await storage.versioning_enabled()


@needs_seaweedfs
async def test_list_versions_returns_every_version_and_delete_marker_page_by_page(
    storage: ObjectStorage,
) -> None:
    prefix = f"uploads/cleanup-test/{uuid4()}/"
    raw = _raw_client()
    raw.put_object(Bucket=BUCKET, Key=f"{prefix}a.png", Body=b"one")
    raw.put_object(Bucket=BUCKET, Key=f"{prefix}a.png", Body=b"two!!")
    raw.delete_object(Bucket=BUCKET, Key=f"{prefix}a.png")
    raw.put_object(Bucket=BUCKET, Key=f"{prefix}b.png", Body=b"three")

    seen: list[ObjectVersion] = []
    key_marker: str | None = None
    version_marker: str | None = None
    pages = 0
    while True:
        page = await storage.list_versions(
            prefix, key_marker=key_marker, version_marker=version_marker, max_keys=1
        )
        pages += 1
        seen.extend(page.versions)
        if page.next_key_marker is None:
            break
        key_marker, version_marker = page.next_key_marker, page.next_version_marker

    assert pages >= 4
    assert sorted((v.key, v.version_id, v.is_delete_marker) for v in seen) == _versions_under(
        prefix
    )
    assert sum(v.is_delete_marker for v in seen) == 1
    assert {v.size_bytes for v in seen if not v.is_delete_marker} == {3, 5}
    assert all(v.last_modified.tzinfo is not None for v in seen)


@needs_seaweedfs
async def test_delete_versions_removes_versions_and_markers_by_id(
    storage: ObjectStorage,
) -> None:
    prefix = f"uploads/cleanup-test/{uuid4()}/"
    raw = _raw_client()
    raw.put_object(Bucket=BUCKET, Key=f"{prefix}a.png", Body=b"one")
    raw.put_object(Bucket=BUCKET, Key=f"{prefix}a.png", Body=b"two")
    raw.delete_object(Bucket=BUCKET, Key=f"{prefix}a.png")
    kept = f"uploads/cleanup-test/{uuid4()}/kept.png"
    raw.put_object(Bucket=BUCKET, Key=kept, Body=b"kept")
    versions = (await storage.list_versions(prefix)).versions

    result = await storage.delete_versions(versions)

    assert sorted((v.key, v.version_id) for v in result.deleted) == sorted(
        (v.key, v.version_id) for v in versions
    )
    assert result.failed == ()
    assert _versions_under(prefix) == []
    assert len(_versions_under(kept)) == 1
    # Deleting a version that is already gone is not an error.
    again = await storage.delete_versions(versions[:1])
    assert (len(again.deleted), again.failed) == (1, ())


@pytest.mark.parametrize(
    "prefix", ["", "policies/", "evidence/2026/", "uploadsX/", "/uploads/", "generated-image/"]
)
async def test_versions_outside_the_cleanup_folders_are_never_listed(
    storage: ObjectStorage, prefix: str
) -> None:
    with pytest.raises(ValueError, match="outside the cleanup folders"):
        await storage.list_versions(prefix)


async def test_versions_outside_the_cleanup_folders_are_never_deleted(
    storage: ObjectStorage,
) -> None:
    with pytest.raises(ValueError, match="outside the cleanup folders"):
        await storage.delete_versions([_version("policies/2026/12/source.pdf")])


async def test_delete_versions_takes_at_most_one_thousand(storage: ObjectStorage) -> None:
    many = [_version(f"uploads/2026/12/{n}.png") for n in range(1001)]

    with pytest.raises(ValueError, match="at most 1000"):
        await storage.delete_versions(many)
    assert (await storage.delete_versions([])).deleted == ()


async def test_version_calls_raise_a_safe_storage_error_when_unreachable(
    settings: Settings,
) -> None:
    broken = ObjectStorage(
        settings.model_copy(update={"aws_endpoint_url_s3": "http://127.0.0.1:1"})
    )

    for call in (
        broken.versioning_enabled(),
        broken.list_versions("uploads/"),
        broken.delete_versions([_version("uploads/2026/12/x.png")]),
    ):
        with pytest.raises(StorageError, match="Object storage request failed") as raised:
            await call
        assert BUCKET not in str(raised.value)
        assert raised.value.__cause__ is None


@needs_seaweedfs
async def test_download_to_streams_the_object_and_stops_past_its_deadline(
    storage: ObjectStorage, tmp_path: Path
) -> None:
    key = f"uploads/download-test/{uuid4()}.bin"
    body = b"synthetic" * 1000
    _raw_client().put_object(Bucket=BUCKET, Key=key, Body=body)

    done = await storage.download_to(
        tmp_path / "ok", key, version_id=None, max_bytes=len(body), timeout_seconds=60
    )
    assert (done.size_bytes, done.sha256_hex) == (len(body), hashlib.sha256(body).hexdigest())
    assert (tmp_path / "ok").read_bytes() == body


class _TricklingS3(BaseHTTPRequestHandler):
    # Answers every GET with a body that arrives one byte at a time: each socket read succeeds,
    # so only a deadline on the whole download can end it.
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", "100")
        self.end_headers()
        try:
            for _ in range(100):
                self.wfile.write(b"x")
                self.wfile.flush()
                time.sleep(0.3)
        except OSError:
            return  # the client gave up, as it should

    def log_message(self, format: str, *args: Any) -> None:
        return


async def test_download_to_ends_a_trickling_connection_at_its_deadline(
    settings: Settings, tmp_path: Path
) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _TricklingS3)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        local = ObjectStorage(
            settings.model_copy(update={"aws_endpoint_url_s3": f"http://127.0.0.1:{port}"})
        )
        started = time.monotonic()

        with pytest.raises(StorageTimeoutError, match="Object storage request failed"):
            await local.download_to(
                tmp_path / "slow",
                f"uploads/2026/12/{uuid4()}.bin",
                version_id=None,
                max_bytes=1_000,
                timeout_seconds=1,
            )

        # Stopped near the deadline; the body alone would have taken 30 s.
        assert time.monotonic() - started < 10
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_a_bucket_override_wins_and_works_without_the_media_bucket(settings: Settings) -> None:
    assert ObjectStorage(settings).bucket == BUCKET
    assert ObjectStorage(settings, bucket="nrc-test-policy").bucket == "nrc-test-policy"
    no_media = settings.model_copy(update={"aws_s3_bucket": None})
    assert ObjectStorage(no_media, bucket="nrc-test-policy").bucket == "nrc-test-policy"


@pytest.mark.parametrize(
    ("content_type", "extension"),
    [("application/pdf", "pdf"), ("text/plain", "txt"), ("text/markdown", "md")],
)
def test_new_upload_key_carries_the_policy_source_extension(
    content_type: str, extension: str
) -> None:
    assert re.fullmatch(
        rf"uploads/\d{{4}}/\d{{2}}/[0-9a-f-]{{36}}\.{extension}", new_upload_key(content_type)
    )


# ---- Tags of one object version (the GuardDuty scan verdict)


@needs_seaweedfs
async def test_version_tags_reads_the_tags_of_exactly_that_version(
    storage: ObjectStorage,
) -> None:
    key = f"uploads/tags-test/{uuid4()}.png"
    raw = _raw_client()
    first = raw.put_object(
        Bucket=BUCKET, Key=key, Body=b"one", Tagging="GuardDutyMalwareScanStatus=NO_THREATS_FOUND"
    )["VersionId"]
    second = raw.put_object(
        Bucket=BUCKET, Key=key, Body=b"two", Tagging="GuardDutyMalwareScanStatus=THREATS_FOUND"
    )["VersionId"]
    untagged = raw.put_object(Bucket=BUCKET, Key=key, Body=b"three")["VersionId"]

    assert await storage.version_tags(key, version_id=first) == {
        "GuardDutyMalwareScanStatus": "NO_THREATS_FOUND"
    }
    assert await storage.version_tags(key, version_id=second) == {
        "GuardDutyMalwareScanStatus": "THREATS_FOUND"
    }
    # The newest version has no tag: an older version's tag is not read in its place.
    assert await storage.version_tags(key, version_id=untagged) == {}


def test_the_tag_read_has_its_own_client_with_botocore_retries_off(settings: Settings) -> None:
    # The worker's backoff owns the retries of the scan tag read; the shared client keeps its
    # retries for uploads and downloads.
    storage = ObjectStorage(settings.model_copy(update={"s3_max_retries": 3}))

    tag_retries: dict[str, Any] = cast(Any, storage._tag_client).meta.config.retries
    shared_retries: dict[str, Any] = cast(Any, storage._client).meta.config.retries
    assert storage._tag_client is not storage._client
    assert tag_retries["total_max_attempts"] == 1
    # botocore counts the first attempt: 3 retries are 4 attempts.
    assert shared_retries["total_max_attempts"] == 4


@needs_seaweedfs
async def test_version_tags_of_a_missing_version_is_a_storage_error(
    storage: ObjectStorage,
) -> None:
    key = f"uploads/tags-test/{uuid4()}.png"
    _raw_client().put_object(Bucket=BUCKET, Key=key, Body=b"one")

    with pytest.raises(StorageError, match="Object storage request failed"):
        await storage.version_tags(key, version_id="no-such-version")
