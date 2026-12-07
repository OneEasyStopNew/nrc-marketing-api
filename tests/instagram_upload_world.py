"""Upload helpers shared by the Instagram upload and publication approval tests (NRC-15).

A module of its own because test modules never import each other (test_runtime_imports).
"""

import hashlib
from collections.abc import Iterable
from datetime import UTC, datetime
from fractions import Fraction
from io import BytesIO
from uuid import UUID, uuid4

import httpx
from PIL import Image
from sqlalchemy.ext.asyncio import AsyncConnection

from app.models import Asset, MediaUpload
from app.models.enums import IdentifiablePerson, UploadPurpose, UploadState
from app.schemas.assets import AssetOrigin
from tests.conftest import BUCKET, AuthHeaders, SeededTenant, owner_session, s3_test_client

API = "/v1/marketing"
MB = 1024 * 1024
FEED_MIN, FEED_MAX = Fraction(4, 5), Fraction(191, 100)


def _segments(content: bytes) -> Iterable[tuple[int, bytes]]:
    # The JPEG marker segments before the first scan (SOS).
    assert content[:2] == b"\xff\xd8", "not a JPEG"
    index = 2
    while True:
        marker = content[index + 1]
        if marker == 0xDA:
            return
        length = int.from_bytes(content[index + 2 : index + 4])
        yield marker, content[index + 4 : index + 2 + length]
        index += 2 + length


def assert_instagram_ready(content: bytes) -> Image.Image:
    """One baseline JPEG frame, no EXIF, ICC or MPF data, inside Instagram's limits."""
    segments = list(_segments(content))
    frame_markers = {marker for marker, _ in segments if 0xC0 <= marker <= 0xCF} - {
        0xC4,
        0xC8,
        0xCC,
    }
    assert frame_markers == {0xC0}, "baseline DCT only (no progressive or extended frames)"
    assert not [marker for marker, _ in segments if marker in (0xE1, 0xE2)], "no EXIF/ICC/MPF"
    assert content.count(b"\xff\xd8\xff") == 1, "one image, no appended pictures"
    assert len(content) <= 8 * MB
    image = Image.open(BytesIO(content))
    assert (image.format, image.mode, getattr(image, "n_frames", 1)) == ("JPEG", "RGB", 1)
    assert "icc_profile" not in image.info
    assert "exif" not in image.info
    width, height = image.size
    assert 320 <= width <= 1440
    assert FEED_MIN <= Fraction(width, height) <= FEED_MAX
    return image


async def add_stored_upload(
    connection: AsyncConnection,
    tenant: SeededTenant,
    content: bytes,
    *,
    mime_type: str,
    channels: tuple[str, ...] = ("facebook", "instagram"),
    study_id: UUID | None = None,
) -> UUID:
    """A READY upload whose bytes are really in the test bucket, and its asset, as the media
    worker leaves them. No identifiable person is declared, so it may go to any channel."""
    upload_id = uuid4()
    extension = "jpg" if mime_type == "image/jpeg" else "png"
    key = f"uploads/2026/12/{upload_id}.{extension}"
    version = s3_test_client().put_object(Bucket=BUCKET, Key=key, Body=content)["VersionId"]
    checksum = hashlib.sha256(content).hexdigest()
    with Image.open(BytesIO(content)) as probe:
        width, height = probe.size
    async with owner_session(connection, tenant.tenant_id) as db:
        db.add(
            MediaUpload(
                id=upload_id,
                tenant_id=tenant.tenant_id,
                study_id=study_id or tenant.study_id,
                purpose=UploadPurpose.CREATIVE_MEDIA,
                state=UploadState.READY,
                name="clinic-waiting-room.png",
                declared_mime_type=mime_type,
                declared_size_bytes=len(content),
                declared_checksum_sha256=checksum,
                bucket=BUCKET,
                s3_key=key,
                s3_version_id=version,
                upload_url_expires_at=datetime(2026, 12, 1, tzinfo=UTC),
                mime_type=mime_type,
                width_px=width,
                height_px=height,
                identifiable_person=IdentifiablePerson.NO,
                permitted_channels=list(channels),
                created_by="creator-a",
            )
        )
        await db.flush()
        db.add(
            Asset(
                id=upload_id,
                tenant_id=tenant.tenant_id,
                study_id=study_id or tenant.study_id,
                upload_id=upload_id,
                name="clinic-waiting-room.png",
                origin=AssetOrigin.UPLOADED.value,
                bucket=BUCKET,
                s3_key=key,
                s3_version_id=version,
                mime_type=mime_type,
                width_px=width,
                height_px=height,
                size_bytes=len(content),
                checksum_sha256=checksum,
                created_by="creator-a",
            )
        )
    return upload_id


async def attach(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    tenant_id: UUID,
    creative_id: str,
    asset_id: UUID,
    *,
    version: int = 1,
    key: str | None = None,
    sub: str = "creator-a",
) -> httpx.Response:
    return await client.post(
        f"{API}/creatives/{creative_id}/media",
        headers=auth(
            sub, tenant_id, **{"If-Match": f'"{version}"', "Idempotency-Key": key or uuid4().hex}
        ),
        json={"asset_id": str(asset_id)},
    )


def stored_bytes(key: str, version_id: str | None) -> bytes:
    params = {"Bucket": BUCKET, "Key": key}
    if version_id is not None:
        params["VersionId"] = version_id
    body: bytes = s3_test_client().get_object(**params)["Body"].read()
    return body
