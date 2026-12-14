# The only place that talks to S3. Callers store the key, checksum and version id, never a URL.

import asyncio
import base64
import binascii
import hashlib
import logging
import threading
import time
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final
from uuid import UUID, uuid4

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.core.config import Settings
from app.core.media_types import IMAGE_EXTENSIONS, UPLOAD_EXTENSIONS

# Type stubs are a dev dependency only; never import them at runtime.
if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client
    from mypy_boto3_s3.type_defs import PutObjectOutputTypeDef

logger = logging.getLogger(__name__)

# Fixed parts of the object layout and tags, not per environment: bucket lifecycle rules and
# validation (NRC-7) match on them.
_ALLOWED_EXTENSIONS = frozenset(IMAGE_EXTENSIONS.values())
GENERATED_IMAGE_FOLDER = "generated-images"
GENERATED_IMAGE_DOC_TYPE = "generated-image"
# TODO(NRC-3, owner Firoz): confirm the retention class with Prabhu, then set it here
GENERATED_IMAGE_RETENTION = "operational"
GENERATED_VIDEO_FOLDER = "generated-videos"
GENERATED_VIDEO_DOC_TYPE = "generated-video"
# TODO(NRC-10, owner Firoz): confirm the retention class with Prabhu (as for images), then set it
GENERATED_VIDEO_RETENTION = "operational"
GENERATED_VIDEO_EXTENSION = "mp4"
UPLOAD_FOLDER = "uploads"
UPLOAD_DOC_TYPE = "upload"
# TODO(NRC-3, owner Firoz): confirm the retention class with Prabhu, then set it here
UPLOAD_RETENTION = "operational"
# HEAD responses have no body, so botocore reports the HTTP status as the error code.
_MISSING_OBJECT_CODES = frozenset({"404", "NoSuchKey", "NoSuchVersion", "NotFound"})
# The only folders the upload cleanup job (app.workers.cleanup) may list or delete in. Anything
# else in the bucket (policy sources, evidence) is never touched.
CLEANUP_PREFIXES: Final = (
    f"{UPLOAD_FOLDER}/",
    f"{GENERATED_IMAGE_FOLDER}/",
    f"{GENERATED_VIDEO_FOLDER}/",
)
# Analytics exports (NRC-45): one key per export, deleted with every version when it expires.
ANALYTICS_EXPORT_FOLDER: Final = "analytics-exports"
ANALYTICS_EXPORT_DOC_TYPE: Final = "analytics-export"
ANALYTICS_EXPORT_RETENTION: Final = "short-lived"
# S3 DeleteObjects takes at most this many keys per call.
DELETE_BATCH_MAX: Final = 1000
# download_to reads and writes in chunks of this size.
DOWNLOAD_CHUNK_BYTES: Final = 1_048_576


class StorageNotConfiguredError(RuntimeError):
    pass


class StorageError(RuntimeError):
    # Fixed message on purpose: boto3 errors can carry the bucket, key or a URL.
    def __init__(self) -> None:
        super().__init__("Object storage request failed")


class StorageTimeoutError(StorageError):
    # download_to ran past its deadline; transient like any other storage failure.
    pass


def _interrupt(body: Any) -> None:
    # Called by the download's watchdog thread: shut the socket under a blocked read. The raw
    # stream is urllib3's response (botocore's StreamingBody keeps it as _raw_stream); the socket
    # may already be closed when the download finished a moment earlier.
    raw = getattr(body, "_raw_stream", None)
    shutdown = getattr(raw, "shutdown", None)
    if callable(shutdown):
        with suppress(OSError):
            shutdown()


class ObjectTooLargeError(Exception):
    # download_to stopped at its byte cap; the object is not read further.
    pass


@dataclass(frozen=True, slots=True)
class DownloadedObject:
    size_bytes: int
    sha256_hex: str


@dataclass(frozen=True, slots=True)
class StoredObject:
    bucket: str
    key: str
    version_id: str | None
    size_bytes: int
    checksum_sha256: str
    content_type: str


@dataclass(frozen=True, slots=True)
class PresignedUpload:
    key: str
    url: str
    method: str
    # Exactly what the browser must send with the PUT for the signature to match.
    headers: Mapping[str, str]
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class ObjectHead:
    size_bytes: int
    version_id: str | None
    # Lower-case hex, or None when the store reports no checksum.
    checksum_sha256: str | None
    content_type: str | None


@dataclass(frozen=True, slots=True)
class ObjectVersion:
    # One version of an object, or a delete marker (which has no bytes).
    key: str
    version_id: str
    is_delete_marker: bool
    last_modified: datetime
    size_bytes: int | None


@dataclass(frozen=True, slots=True)
class VersionPage:
    versions: tuple[ObjectVersion, ...]
    # Both None on the last page; pass both back for the next one.
    next_key_marker: str | None
    next_version_marker: str | None


@dataclass(frozen=True, slots=True)
class DeletedVersions:
    deleted: tuple[ObjectVersion, ...]
    failed: tuple[ObjectVersion, ...]


def _check_cleanup_scope(key_or_prefix: str) -> None:
    # A guard against a programming error, not a runtime condition: callers only pass keys and
    # prefixes they took from these folders.
    if not key_or_prefix.startswith(CLEANUP_PREFIXES):
        raise ValueError("Key or prefix is outside the cleanup folders")


def _full_object_sha256(checksum: str | None) -> str | None:
    # S3 reports a multipart object's checksum as "<base64 of the part checksums>-<parts>", which
    # is not the file's SHA-256. Report no checksum then: callers fall back to hashing the bytes.
    if not checksum or "-" in checksum:
        return None
    try:
        digest = base64.b64decode(checksum, validate=True)
    except binascii.Error:
        return None
    return digest.hex() if len(digest) == hashlib.sha256().digest_size else None


def analytics_export_key(tenant_id: UUID, export_id: UUID, extension: str) -> str:
    # Fixed per export, so a retried run overwrites its own key instead of adding another file.
    return f"{ANALYTICS_EXPORT_FOLDER}/{tenant_id}/{export_id}.{extension}"


def _check_export_scope(key: str) -> None:
    # A programming-error guard: the export methods never touch keys outside their folder.
    if not key.startswith(f"{ANALYTICS_EXPORT_FOLDER}/"):
        raise ValueError("Key is outside the analytics export folder")


def new_upload_key(content_type: str) -> str:
    # Callers validate the type first; this guards a programming error, not a job path.
    ext = UPLOAD_EXTENSIONS.get(content_type)
    if ext is None:
        raise ValueError(f"No upload extension for content type {content_type!r}")
    now = datetime.now(UTC)
    return f"{UPLOAD_FOLDER}/{now:%Y}/{now:%m}/{uuid4()}.{ext}"


class ObjectStorage:
    def __init__(
        self, settings: Settings, *, bucket: str | None = None, max_read_bytes: int | None = None
    ) -> None:
        # bucket overrides AWS_S3_BUCKET for a purpose with its own bucket (policy sources).
        # max_read_bytes bounds the memory one read() can take (None: unbounded, as before).
        name = bucket or settings.aws_s3_bucket
        if not name:
            raise StorageNotConfiguredError("AWS_S3_BUCKET is not configured")
        self._bucket = name
        self._max_read_bytes = max_read_bytes
        self._max_url_ttl = settings.asset_url_ttl_seconds
        self._max_upload_url_ttl = settings.upload_url_ttl_seconds
        # Credentials come from the profile or environment locally, and the IAM role on servers.
        session = boto3.Session(profile_name=settings.aws_profile)
        client_config = Config(
            signature_version="s3v4",
            connect_timeout=settings.s3_connect_timeout_seconds,
            read_timeout=settings.s3_read_timeout_seconds,
            # botocore's max_attempts counts retries, not the first attempt.
            retries={"max_attempts": settings.s3_max_retries, "mode": "standard"},
            s3={"addressing_style": "path"} if settings.s3_force_path_style else {},
        )
        self._client: S3Client = session.client(
            "s3",
            region_name=settings.aws_region,
            endpoint_url=settings.aws_endpoint_url_s3,
            config=client_config,
        )
        # The scan tag read gets one attempt: the media worker's backoff owns the retries, so
        # botocore retrying under it would multiply the calls to S3 while GuardDuty is slow.
        self._tag_client: S3Client = session.client(
            "s3",
            region_name=settings.aws_region,
            endpoint_url=settings.aws_endpoint_url_s3,
            config=client_config.merge(Config(retries={"total_max_attempts": 1})),
        )

    @property
    def bucket(self) -> str:
        # Recorded on rows that point at an object, so a key is never read from another bucket.
        return self._bucket

    async def save_generated_image(
        self, content: bytes, *, ext: str, content_type: str
    ) -> StoredObject:
        if ext not in _ALLOWED_EXTENSIONS:
            raise ValueError("ext must be png or jpg")
        return await self._save_generated(
            content,
            folder=GENERATED_IMAGE_FOLDER,
            tagging=f"doc-type={GENERATED_IMAGE_DOC_TYPE}&retention={GENERATED_IMAGE_RETENTION}",
            ext=ext,
            content_type=content_type,
        )

    async def save_generated_video(
        self, path: Path, *, size_bytes: int, sha256_hex: str
    ) -> StoredObject:
        # Only MP4: the sink has already inspected it (container, codecs, size and length). The
        # file is streamed from disk, never read into memory; its hash was taken while it was
        # downloaded, and S3 checks the upload against it.
        return await self._put_generated(
            path,
            digest=bytes.fromhex(sha256_hex),
            size_bytes=size_bytes,
            folder=GENERATED_VIDEO_FOLDER,
            tagging=f"doc-type={GENERATED_VIDEO_DOC_TYPE}&retention={GENERATED_VIDEO_RETENTION}",
            ext=GENERATED_VIDEO_EXTENSION,
            content_type="video/mp4",
        )

    async def _save_generated(
        self, content: bytes, *, folder: str, tagging: str, ext: str, content_type: str
    ) -> StoredObject:
        # Hashed off the event loop, like every whole-file CPU step.
        digest = await asyncio.to_thread(lambda: hashlib.sha256(content).digest())
        return await self._put_generated(
            content,
            digest=digest,
            size_bytes=len(content),
            folder=folder,
            tagging=tagging,
            ext=ext,
            content_type=content_type,
        )

    async def _put_generated(
        self,
        body: bytes | Path,
        *,
        digest: bytes,
        size_bytes: int,
        folder: str,
        tagging: str,
        ext: str,
        content_type: str,
    ) -> StoredObject:
        now = datetime.now(UTC)
        key = f"{folder}/{now:%Y}/{now:%m}/{uuid4()}.{ext}"
        try:
            response = await asyncio.to_thread(
                self._put,
                body,
                Bucket=self._bucket,
                Key=key,
                ContentType=content_type,
                ChecksumSHA256=base64.b64encode(digest).decode("ascii"),
                Tagging=tagging,
            )
        except BotoCoreError, ClientError:
            raise StorageError from None
        version_id = response.get("VersionId")
        if version_id is None:
            logger.warning("Object storage returned no version id; is the bucket versioned?")
        return StoredObject(
            bucket=self._bucket,
            key=key,
            version_id=version_id,
            size_bytes=size_bytes,
            checksum_sha256=digest.hex(),
            content_type=content_type,
        )

    def _put(self, body: bytes | Path, **params: Any) -> PutObjectOutputTypeDef:
        # A path is opened here and streamed (botocore reads it in chunks and seeks back on a
        # retry), so a large clip is never held in memory.
        if isinstance(body, Path):
            with body.open("rb") as handle:
                return self._client.put_object(Body=handle, **params)
        return self._client.put_object(Body=body, **params)

    async def presigned_get(
        self,
        key: str,
        *,
        version_id: str | None = None,
        expires_in: int,
        download_name: str | None = None,
    ) -> str:
        # download_name: the browser saves the file under it (an attachment), e.g. exports.
        ttl = min(expires_in, self._max_url_ttl)
        return await asyncio.to_thread(self._presign, key, version_id, ttl, download_name)

    def _presign(
        self, key: str, version_id: str | None, expires_in: int, download_name: str | None = None
    ) -> str:
        params: dict[str, Any] = {"Bucket": self._bucket, "Key": key}
        if version_id:
            params["VersionId"] = version_id
        if download_name:
            params["ResponseContentDisposition"] = f'attachment; filename="{download_name}"'
        try:
            return self._client.generate_presigned_url(
                "get_object", Params=params, ExpiresIn=expires_in
            )
        except BotoCoreError, ClientError:
            raise StorageError from None

    async def save_analytics_export(
        self, key: str, content: bytes, *, content_type: str
    ) -> StoredObject:
        """Store one export file under its fixed key (analytics_export_key).

        Raises:
            ValueError: the key is outside the export folder.
            StorageError: storage could not be reached.
        """
        _check_export_scope(key)
        digest = hashlib.sha256(content).digest()
        tagging = f"doc-type={ANALYTICS_EXPORT_DOC_TYPE}&retention={ANALYTICS_EXPORT_RETENTION}"
        try:
            response = await asyncio.to_thread(
                self._client.put_object,
                Bucket=self._bucket,
                Key=key,
                Body=content,
                ContentType=content_type,
                ChecksumSHA256=base64.b64encode(digest).decode("ascii"),
                Tagging=tagging,
            )
        except BotoCoreError, ClientError:
            raise StorageError from None
        return StoredObject(
            bucket=self._bucket,
            key=key,
            version_id=response.get("VersionId"),
            size_bytes=len(content),
            checksum_sha256=digest.hex(),
            content_type=content_type,
        )

    async def delete_analytics_export(self, key: str) -> bool:
        """Permanently delete every version and delete marker of exactly this export key.

        Returns True when none is left (also when there was none), False when storage refused
        some, which the next sweep tries again.

        Raises:
            ValueError: the key is outside the export folder.
            StorageError: storage could not be reached.
        """
        _check_export_scope(key)
        page = await asyncio.to_thread(self._list_versions, key, None, None, DELETE_BATCH_MAX)
        # The prefix also matches longer keys; only this exact key is deleted.
        versions = [version for version in page.versions if version.key == key]
        if not versions:
            return page.next_key_marker is None
        result = await asyncio.to_thread(self._delete_versions, versions)
        return not result.failed and page.next_key_marker is None

    async def read(self, key: str, *, version_id: str | None = None) -> bytes:
        return await asyncio.to_thread(self._read, key, version_id)

    def _read(self, key: str, version_id: str | None) -> bytes:
        try:
            if version_id:
                response = self._client.get_object(
                    Bucket=self._bucket, Key=key, VersionId=version_id
                )
            else:
                response = self._client.get_object(Bucket=self._bucket, Key=key)
            body = response["Body"]
            try:
                # With a cap, an object over it comes back one byte too long, not whole.
                cap = self._max_read_bytes
                return body.read(None if cap is None else cap + 1)
            finally:
                body.close()
        except BotoCoreError, ClientError:
            raise StorageError from None

    async def download_to(
        self,
        path: Path,
        key: str,
        *,
        version_id: str | None,
        max_bytes: int,
        timeout_seconds: float,
    ) -> DownloadedObject:
        """Stream one object version into path, never holding it in memory.

        The size is checked from the response header and again while streaming, so an object
        larger than max_bytes (or one that grew) stops at the cap and leaves a partial file for
        the caller to remove. The deadline is enforced inside the thread (a thread cannot be
        cancelled): a watchdog timer shuts the socket when it passes, which ends even a read
        that is blocked on a trickling connection.

        Raises:
            ObjectTooLargeError: the object is larger than max_bytes.
            StorageTimeoutError: the download took longer than timeout_seconds.
            StorageError: storage could not be reached or the object is gone.
        """
        deadline = time.monotonic() + timeout_seconds
        return await asyncio.to_thread(
            self._download_to, path, key, version_id, max_bytes, deadline
        )

    def _download_to(
        self, path: Path, key: str, version_id: str | None, max_bytes: int, deadline: float
    ) -> DownloadedObject:
        params: dict[str, Any] = {"Bucket": self._bucket, "Key": key}
        if version_id:
            params["VersionId"] = version_id
        try:
            response = self._client.get_object(**params)
            body = response["Body"]
            # A read of one chunk blocks until the chunk is full, and each socket read has its own
            # timeout, so a connection that trickles bytes would never reach a check between
            # chunks. This timer shuts the socket at the deadline instead; the blocked read then
            # fails and the deadline check below names it.
            watchdog = threading.Timer(
                max(0.0, deadline - time.monotonic()), _interrupt, args=(body,)
            )
            watchdog.start()
            try:
                if response["ContentLength"] > max_bytes:
                    raise ObjectTooLargeError
                digest = hashlib.sha256()
                size = 0
                with path.open("wb") as out:
                    for chunk in body.iter_chunks(DOWNLOAD_CHUNK_BYTES):
                        size += len(chunk)
                        if size > max_bytes:
                            raise ObjectTooLargeError
                        digest.update(chunk)
                        out.write(chunk)
                if size != response["ContentLength"]:
                    # The read was cut short without an error (the socket was shut at the deadline).
                    raise StorageTimeoutError if time.monotonic() >= deadline else StorageError
            finally:
                watchdog.cancel()
                body.close()
        except BotoCoreError, ClientError:
            if time.monotonic() >= deadline:
                raise StorageTimeoutError from None
            raise StorageError from None
        return DownloadedObject(size_bytes=size, sha256_hex=digest.hexdigest())

    async def presigned_put(
        self,
        key: str,
        *,
        content_type: str,
        size_bytes: int,
        checksum_sha256: str,
        expires_in: int,
    ) -> PresignedUpload:
        ttl = min(expires_in, self._max_upload_url_ttl)
        expires_at = datetime.now(UTC) + timedelta(seconds=ttl)
        params: dict[str, Any] = {
            "Bucket": self._bucket,
            "Key": key,
            "ContentType": content_type,
            "ContentLength": size_bytes,
            "ChecksumSHA256": base64.b64encode(bytes.fromhex(checksum_sha256)).decode("ascii"),
            "Tagging": f"doc-type={UPLOAD_DOC_TYPE}&retention={UPLOAD_RETENTION}",
        }
        try:
            url = await asyncio.to_thread(
                self._client.generate_presigned_url,
                "put_object",
                Params=params,
                ExpiresIn=ttl,
            )
        except BotoCoreError, ClientError:
            raise StorageError from None
        # The signed headers are content-length, content-type, host, x-amz-checksum-sha256 and
        # x-amz-tagging (checked on a generated URL). The browser sets host itself and sends the
        # real Content-Length, a forbidden header it can't be told to set: the signature only
        # matches when that length equals the declared size, which is the point.
        headers = {
            "Content-Type": content_type,
            "x-amz-checksum-sha256": params["ChecksumSHA256"],
            "x-amz-tagging": params["Tagging"],
        }
        return PresignedUpload(
            key=key, url=url, method="PUT", headers=headers, expires_at=expires_at
        )

    async def head(self, key: str, *, version_id: str | None = None) -> ObjectHead | None:
        return await asyncio.to_thread(self._head, key, version_id)

    def _head(self, key: str, version_id: str | None) -> ObjectHead | None:
        params: dict[str, Any] = {"Bucket": self._bucket, "Key": key, "ChecksumMode": "ENABLED"}
        if version_id:
            params["VersionId"] = version_id
        try:
            response = self._client.head_object(**params)
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") in _MISSING_OBJECT_CODES:
                return None
            raise StorageError from None
        except BotoCoreError:
            raise StorageError from None
        return ObjectHead(
            size_bytes=response["ContentLength"],
            version_id=response.get("VersionId"),
            checksum_sha256=_full_object_sha256(response.get("ChecksumSHA256")),
            content_type=response.get("ContentType"),
        )

    async def version_tags(self, key: str, *, version_id: str) -> Mapping[str, str]:
        """The tags of exactly one object version (needs s3:GetObjectVersionTagging).

        The version id is required: without it S3 reads the newest version, which is not the
        file that was inspected.
        """
        return await asyncio.to_thread(self._version_tags, key, version_id)

    def _version_tags(self, key: str, version_id: str) -> Mapping[str, str]:
        try:
            response = self._tag_client.get_object_tagging(
                Bucket=self._bucket, Key=key, VersionId=version_id
            )
        except ClientError, BotoCoreError:
            raise StorageError from None
        return {tag["Key"]: tag["Value"] for tag in response.get("TagSet", [])}

    async def versioning_enabled(self) -> bool:
        return await asyncio.to_thread(self._versioning_enabled)

    def _versioning_enabled(self) -> bool:
        try:
            response = self._client.get_bucket_versioning(Bucket=self._bucket)
        except BotoCoreError, ClientError:
            raise StorageError from None
        return response.get("Status") == "Enabled"

    async def list_versions(
        self,
        prefix: str,
        *,
        key_marker: str | None = None,
        version_marker: str | None = None,
        max_keys: int = DELETE_BATCH_MAX,
    ) -> VersionPage:
        """One page of every version and delete marker under prefix (a cleanup folder only).

        Raises:
            ValueError: prefix is outside CLEANUP_PREFIXES.
            StorageError: storage could not be reached.
        """
        _check_cleanup_scope(prefix)
        return await asyncio.to_thread(
            self._list_versions, prefix, key_marker, version_marker, max_keys
        )

    def _list_versions(
        self,
        prefix: str,
        key_marker: str | None,
        version_marker: str | None,
        max_keys: int,
    ) -> VersionPage:
        params: dict[str, Any] = {
            "Bucket": self._bucket,
            "Prefix": prefix,
            "MaxKeys": max(1, min(max_keys, DELETE_BATCH_MAX)),
        }
        if key_marker is not None:
            params["KeyMarker"] = key_marker
            if version_marker is not None:
                params["VersionIdMarker"] = version_marker
        try:
            response = self._client.list_object_versions(**params)
        except BotoCoreError, ClientError:
            raise StorageError from None
        versions = [
            ObjectVersion(
                key=item["Key"],
                version_id=item["VersionId"],
                is_delete_marker=False,
                last_modified=item["LastModified"],
                size_bytes=item.get("Size"),
            )
            for item in response.get("Versions", [])
        ] + [
            ObjectVersion(
                key=item["Key"],
                version_id=item["VersionId"],
                is_delete_marker=True,
                last_modified=item["LastModified"],
                size_bytes=None,
            )
            for item in response.get("DeleteMarkers", [])
        ]
        truncated = response.get("IsTruncated", False)
        return VersionPage(
            versions=tuple(versions),
            next_key_marker=response.get("NextKeyMarker") if truncated else None,
            next_version_marker=response.get("NextVersionIdMarker") if truncated else None,
        )

    async def delete_versions(self, versions: Sequence[ObjectVersion]) -> DeletedVersions:
        """Permanently delete exactly these versions and delete markers, by version id.

        Never a plain delete by key: on a versioned bucket that only adds a delete marker and
        keeps the bytes. A version that is already gone counts as deleted.

        Raises:
            ValueError: more than DELETE_BATCH_MAX, or a key outside CLEANUP_PREFIXES.
            StorageError: storage could not be reached.
        """
        if len(versions) > DELETE_BATCH_MAX:
            raise ValueError(f"delete_versions takes at most {DELETE_BATCH_MAX} versions")
        for version in versions:
            _check_cleanup_scope(version.key)
        if not versions:
            return DeletedVersions(deleted=(), failed=())
        return await asyncio.to_thread(self._delete_versions, versions)

    def _delete_versions(self, versions: Sequence[ObjectVersion]) -> DeletedVersions:
        try:
            response = self._client.delete_objects(
                Bucket=self._bucket,
                Delete={
                    "Objects": [{"Key": v.key, "VersionId": v.version_id} for v in versions],
                    "Quiet": False,
                },
            )
        except BotoCoreError, ClientError:
            raise StorageError from None
        # For a removed delete marker, some S3-compatible stores (SeaweedFS) report its id only
        # as DeleteMarkerVersionId; S3 reports VersionId too.
        done = {
            (item.get("Key"), item.get("VersionId") or item.get("DeleteMarkerVersionId"))
            for item in response.get("Deleted", [])
        }
        deleted = tuple(v for v in versions if (v.key, v.version_id) in done)
        failed = tuple(v for v in versions if (v.key, v.version_id) not in done)
        if failed:
            # Codes only: S3 error messages can carry the bucket or key.
            codes = sorted({str(item.get("Code")) for item in response.get("Errors", [])})
            logger.warning("object versions not deleted count=%s codes=%s", len(failed), codes)
        return DeletedVersions(deleted=deleted, failed=failed)
