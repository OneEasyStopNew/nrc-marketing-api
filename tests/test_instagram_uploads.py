# NRC-15: an uploaded image made into the JPEG Instagram takes, before validation and approval.
# The conversion (app.services.media.to_baseline_jpeg) runs on synthetic images; the attach
# endpoint stores the copy in the local SeaweedFS test bucket. No network, no real Meta.

import hashlib
import random
import struct
from collections.abc import Iterable
from datetime import UTC, datetime
from fractions import Fraction
from io import BytesIO
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from PIL import Image, ImageCms, ImageOps
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from app.models import Asset, MediaUpload
from app.models.enums import IdentifiablePerson, ImageAdjustment, UploadPurpose, UploadState
from app.schemas.assets import AssetOrigin
from app.services.creative_media import instagram_feed_target
from app.services.media import JpegTarget, MediaRejectedError, to_baseline_jpeg
from app.services.publication_checks import parse_aspect_ratio
from tests.approval_flow import create_creative
from tests.conftest import (
    BUCKET,
    AuthHeaders,
    SeededTenant,
    World,
    needs_seaweedfs,
    owner_session,
    s3_test_client,
)

API = "/v1/marketing"
MB = 1024 * 1024
MAX_PIXELS = 25_000_000
TARGET = instagram_feed_target()
FEED_MIN, FEED_MAX = Fraction(4, 5), Fraction(191, 100)


# ---- Synthetic images


def _encode(image: Image.Image, image_format: str, **params: Any) -> bytes:
    out = BytesIO()
    image.save(out, format=image_format, **params)
    return out.getvalue()


def _scene(width: int, height: int, mode: str = "RGB") -> Image.Image:
    # A flat colour with a darker band, so resizing and padding have something to show.
    image = Image.new(mode, (width, height), (40, 120, 200, 255)[: len(mode)])
    band = Image.new(mode, (max(1, width // 4), height), (200, 60, 20, 255)[: len(mode)])
    image.paste(band, (0, 0))
    return image


def _noise(width: int, height: int, seed: int) -> Image.Image:
    # Seeded, so the test data is the same on every run; noise compresses badly on purpose.
    return Image.frombytes(
        "RGB",
        (width, height),
        random.Random(seed).randbytes(  # noqa: S311  test pixels, not a secret
            width * height * 3
        ),
    )


def _s15(value: float) -> bytes:
    return struct.pack(">i", round(value * 65536))


def _xyz(x: float, y: float, z: float) -> bytes:
    return b"XYZ " + bytes(4) + _s15(x) + _s15(y) + _s15(z)


def _pad4(data: bytes) -> bytes:
    return data + bytes(-len(data) % 4)


def display_p3_profile() -> bytes:
    """A minimal ICC v2 matrix/TRC profile with Display P3 primaries (D50-adapted, as in Apple's
    profile) and a 2.2 gamma: enough for LittleCMS to convert from P3 to sRGB."""
    description = b"Synthetic Display P3\x00"
    tags = [
        (
            b"desc",
            b"desc" + bytes(4) + struct.pack(">I", len(description)) + description + bytes(79),
        ),
        (b"cprt", b"text" + bytes(4) + b"Synthetic test data\x00"),
        (b"wtpt", _xyz(0.9642, 1.0, 0.8249)),
        (b"rXYZ", _xyz(0.515102, 0.241196, -0.001053)),
        (b"gXYZ", _xyz(0.291965, 0.692245, 0.041884)),
        (b"bXYZ", _xyz(0.157153, 0.066561, 0.784056)),
        *(
            (trc, b"curv" + bytes(4) + struct.pack(">IH", 1, 563) + bytes(2))
            for trc in (
                b"rTRC",
                b"gTRC",
                b"bTRC",
            )
        ),
    ]
    offset = 128 + 4 + 12 * len(tags)
    table, data = struct.pack(">I", len(tags)), b""
    for signature, body in tags:
        padded = _pad4(body)
        table += signature + struct.pack(">II", offset + len(data), len(padded))
        data += padded
    header = (
        struct.pack(">I", offset + len(data))
        + bytes(4)
        + struct.pack(">I", 0x02100000)
        + b"mntrRGB XYZ "
        + bytes(12)
        + b"acsp"
        + bytes(28)
        + _s15(0.9642)
        + _s15(1.0)
        + _s15(0.8249)
        + bytes(48)
    )
    assert len(header) == 128
    return header + table + data


def _mpo(first: Image.Image, second: Image.Image) -> bytes:
    # What phones write for portrait or depth shots: two JPEGs in one MPO file.
    return _encode(first, "MPO", save_all=True, append_images=[second], quality=92)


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


def _convert(content: bytes, target: JpegTarget = TARGET) -> tuple[Image.Image, Any]:
    converted = to_baseline_jpeg(content, target=target, max_pixels=MAX_PIXELS)
    return assert_instagram_ready(converted.content), converted


def _close(actual: object, expected: tuple[int, ...], tolerance: int = 6) -> bool:
    # actual: a pixel as Pillow returns it (a tuple for RGB images).
    assert isinstance(actual, tuple)
    return all(abs(a - b) <= tolerance for a, b in zip(actual, expected, strict=True))


# ---- The conversion rules


def test_the_target_is_instagrams_capability_record() -> None:
    # IG User Media reference: JPEG, 8 MB, 4:5 to 1.91:1, 320 to 1440 px wide.
    expected = JpegTarget(
        min_width_px=320,
        max_width_px=1440,
        min_aspect_ratio=parse_aspect_ratio("4:5"),
        max_aspect_ratio=parse_aspect_ratio("1.91:1"),
        max_bytes=8 * MB,
    )
    assert expected == TARGET


def test_an_mpo_from_a_phone_becomes_one_baseline_jpeg_of_its_first_picture() -> None:
    first, second = _scene(1080, 1350), Image.new("RGB", (1080, 1350), (0, 255, 0))
    content = _mpo(first, second)
    assert Image.open(BytesIO(content)).format == "MPO"

    image, converted = _convert(content)

    assert converted.source.mime_type == "image/jpeg"
    assert converted.adjustments == (ImageAdjustment.FIRST_FRAME_ONLY,)
    assert image.size == (1080, 1350)
    # The first picture's colours, not the green second one.
    assert _close(image.getpixel((900, 700)), (40, 120, 200))


def test_a_progressive_jpeg_becomes_baseline() -> None:
    content = _encode(_scene(1080, 1080), "JPEG", progressive=True, quality=90)
    assert Image.open(BytesIO(content)).info.get("progressive") == 1

    _, converted = _convert(content)

    assert converted.adjustments == ()


def test_a_png_with_transparency_becomes_a_jpeg_on_white() -> None:
    image = Image.new("RGBA", (1080, 1080), (0, 0, 0, 0))
    image.paste(Image.new("RGBA", (540, 1080), (200, 30, 30, 255)), (0, 0))

    result, converted = _convert(_encode(image, "PNG"))

    assert converted.source.mime_type == "image/png"
    assert converted.stored.mime_type == "image/jpeg"
    assert converted.adjustments == (ImageAdjustment.ALPHA_FLATTENED,)
    assert _close(result.getpixel((900, 540)), (255, 255, 255))
    assert _close(result.getpixel((100, 540)), (200, 30, 30))


def test_a_display_p3_image_is_converted_to_srgb_and_its_profile_dropped() -> None:
    profile = display_p3_profile()
    p3_orange = (200, 100, 50)
    content = _encode(Image.new("RGB", (1080, 1080), p3_orange), "JPEG", icc_profile=profile)
    expected = ImageCms.profileToProfile(
        Image.new("RGB", (1, 1), p3_orange),
        ImageCms.ImageCmsProfile(BytesIO(profile)),
        ImageCms.createProfile("sRGB"),
        outputMode="RGB",
    )
    assert expected is not None

    result, converted = _convert(content)

    assert converted.adjustments == (ImageAdjustment.CONVERTED_TO_SRGB,)
    srgb = expected.getpixel((0, 0))
    assert isinstance(srgb, tuple)
    # The sRGB values of that P3 colour (more saturated than the same numbers read as sRGB).
    assert _close(result.getpixel((540, 540)), srgb, tolerance=3)
    assert not _close(srgb, p3_orange, tolerance=10)


def test_a_cmyk_image_becomes_rgb() -> None:
    content = _encode(Image.new("CMYK", (1080, 1080), (0, 255, 255, 0)), "JPEG")

    result, converted = _convert(content)

    assert converted.adjustments == (ImageAdjustment.CONVERTED_TO_RGB,)
    assert _close(result.getpixel((540, 540)), (255, 0, 0), tolerance=12)


def test_a_photo_with_an_exif_rotation_is_stored_upright() -> None:
    # Stored landscape with orientation 6 (rotate 90 degrees to view): upright it is portrait.
    exif = Image.Exif()
    exif[0x0112] = 6
    sideways = _scene(1350, 1080)
    upright = ImageOps.exif_transpose(_scene(1350, 1080))
    rotated = upright.rotate(-90, expand=True)
    assert rotated.size == (1080, 1350)

    result, converted = _convert(_encode(sideways, "JPEG", exif=exif.tobytes(), quality=95))
    plain, _ = _convert(_encode(rotated, "JPEG", quality=95))

    assert ImageAdjustment.ROTATED_UPRIGHT in converted.adjustments
    assert result.size == (1080, 1350)
    # The band that was on the left of the stored pixels is at the top once upright.
    assert _close(result.getpixel((540, 100)), (200, 60, 20), tolerance=12)
    assert _close(result.getpixel((540, 1200)), (40, 120, 200), tolerance=12)
    assert plain.size == result.size


def test_a_4000_px_photo_is_scaled_down_to_1440_wide() -> None:
    result, converted = _convert(_encode(_scene(4000, 3000), "JPEG"))

    assert result.size == (1440, 1080)
    assert converted.adjustments == (ImageAdjustment.DOWNSCALED,)


def test_a_file_over_8_mb_comes_out_under_8_mb() -> None:
    content = _encode(_noise(4000, 3000, seed=15), "JPEG", quality=100)
    assert len(content) > 8 * MB

    result, converted = _convert(content)

    assert len(converted.content) <= 8 * MB
    assert result.width == 1440


def test_the_quality_steps_down_until_the_file_fits() -> None:
    content = _encode(_noise(1080, 1080, seed=7), "PNG")
    full = to_baseline_jpeg(content, target=TARGET, max_pixels=MAX_PIXELS)
    tight = JpegTarget(320, 1440, FEED_MIN, FEED_MAX, max_bytes=len(full.content) - 1)

    _, converted = _convert(content, tight)

    assert full.quality == 90
    assert converted.quality == 85
    assert converted.adjustments == (ImageAdjustment.QUALITY_REDUCED,)
    assert len(converted.content) < len(full.content)


def test_an_image_that_never_fits_the_size_limit_is_refused() -> None:
    tiny_limit = JpegTarget(320, 1440, FEED_MIN, FEED_MAX, max_bytes=1000)

    with pytest.raises(MediaRejectedError, match="file size limit") as refused:
        to_baseline_jpeg(
            _encode(_noise(1080, 1080, seed=3), "PNG"), target=tiny_limit, max_pixels=MAX_PIXELS
        )
    assert refused.value.code == "MEDIA_TOO_LARGE"


def test_a_3_to_1_panorama_is_padded_to_1_91_to_1_not_cropped() -> None:
    result, converted = _convert(_encode(_scene(3000, 1000), "PNG"))

    assert converted.adjustments == (ImageAdjustment.DOWNSCALED, ImageAdjustment.PADDED)
    width, height = result.size
    assert (width, height) == (1440, 754)
    # White bars above and below, the whole picture in between (its left band included).
    assert _close(result.getpixel((720, 5)), (255, 255, 255))
    assert _close(result.getpixel((720, height - 5)), (255, 255, 255))
    assert _close(result.getpixel((100, height // 2)), (200, 60, 20))
    assert _close(result.getpixel((1400, height // 2)), (40, 120, 200))


def test_a_9_16_story_shape_is_padded_to_4_5_not_cropped() -> None:
    result, converted = _convert(_encode(_scene(1080, 1920), "PNG"))

    assert converted.adjustments == (ImageAdjustment.DOWNSCALED, ImageAdjustment.PADDED)
    assert result.size == (1440, 1800)
    # Bars left and right; the picture keeps its full height.
    assert _close(result.getpixel((5, 900)), (255, 255, 255))
    assert _close(result.getpixel((1434, 900)), (255, 255, 255))
    assert _close(result.getpixel((720, 5)), (40, 120, 200))


def test_a_small_image_is_enlarged_to_320_wide() -> None:
    result, converted = _convert(_encode(_scene(200, 200), "PNG"))

    assert result.size == (320, 320)
    assert converted.adjustments == (ImageAdjustment.UPSCALED,)


def test_a_tiny_image_is_refused_rather_than_blown_up() -> None:
    with pytest.raises(MediaRejectedError, match="80 px wide") as refused:
        to_baseline_jpeg(_encode(_scene(64, 64), "PNG"), target=TARGET, max_pixels=MAX_PIXELS)
    assert refused.value.code == "MEDIA_TOO_SMALL"


def test_the_same_upload_always_gives_the_same_bytes() -> None:
    content = _mpo(_scene(3000, 1000), _scene(3000, 1000))

    first = to_baseline_jpeg(content, target=TARGET, max_pixels=MAX_PIXELS)
    second = to_baseline_jpeg(content, target=TARGET, max_pixels=MAX_PIXELS)

    assert first.content == second.content
    assert hashlib.sha256(first.content).hexdigest() == hashlib.sha256(second.content).hexdigest()


def test_the_pixel_limit_still_applies() -> None:
    with pytest.raises(MediaRejectedError) as refused:
        to_baseline_jpeg(_encode(_scene(2000, 2000), "PNG"), target=TARGET, max_pixels=1_000_000)
    assert refused.value.code == "MEDIA_TOO_LARGE"


# ---- POST /creatives/{id}/media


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


@needs_seaweedfs
async def test_an_uploaded_png_becomes_the_instagram_versions_jpeg(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    tenant = world.a
    original = _encode(_scene(1080, 1920, "RGBA"), "PNG")
    upload = await add_stored_upload(connection, tenant, original, mime_type="image/png")
    creative = await create_creative(client, auth, tenant, channel="instagram")

    response = await attach(client, auth, tenant.tenant_id, creative["id"], upload)

    assert response.status_code == 201, response.text
    body = response.json()
    copy_id = UUID(body["asset_id"])
    assert response.headers["Location"] == f"/v1/marketing/assets/{copy_id}"
    assert body["source_asset_id"] == str(upload)
    assert (body["mime_type"], body["width_px"], body["height_px"]) == ("image/jpeg", 1440, 1800)
    assert (body["source_mime_type"], body["jpeg_quality"]) == ("image/png", 90)
    assert body["adjustments"] == ["downscaled", "padded"]
    # The copy is the version's image now; the upload is untouched.
    current = await client.get(
        f"{API}/creatives/{creative['id']}", headers=auth("creator-a", tenant.tenant_id)
    )
    assert current.json()["asset_id"] == str(copy_id)
    async with owner_session(connection, tenant.tenant_id) as db:
        copy = await db.get(Asset, copy_id)
        source = await db.get(Asset, upload)
    assert copy is not None
    assert source is not None
    assert (copy.origin, copy.upload_id, copy.creative_version) == ("converted", upload, 1)
    assert copy.s3_key.startswith("generated-images/")
    assert copy.s3_key != source.s3_key
    content = stored_bytes(copy.s3_key, copy.s3_version_id)
    assert hashlib.sha256(content).hexdigest() == copy.checksum_sha256 == body["checksum_sha256"]
    assert_instagram_ready(content)
    assert stored_bytes(source.s3_key, source.s3_version_id) == original
    assert (source.origin, source.mime_type, source.creative_version) == (
        "uploaded",
        "image/png",
        None,
    )


@needs_seaweedfs
async def test_a_retry_with_the_same_key_returns_the_same_copy(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    tenant = world.a
    upload = await add_stored_upload(
        connection, tenant, _mpo(_scene(1080, 1350), _scene(1080, 1350)), mime_type="image/jpeg"
    )
    creative = await create_creative(client, auth, tenant, channel="instagram")
    key = uuid4().hex

    first = await attach(client, auth, tenant.tenant_id, creative["id"], upload, key=key)
    again = await attach(client, auth, tenant.tenant_id, creative["id"], upload, key=key)

    assert first.status_code == 201, first.text
    assert again.status_code == 201, again.text
    assert again.headers["Idempotent-Replayed"] == "true"
    assert again.json() == first.json()
    assert first.json()["adjustments"] == ["first_frame_only"]
    async with owner_session(connection, tenant.tenant_id) as db:
        copies = list(
            await db.scalars(select(Asset.id).where(Asset.origin == AssetOrigin.CONVERTED.value))
        )
    assert copies == [UUID(first.json()["asset_id"])]


async def test_a_facebook_version_keeps_using_uploads_as_they_are(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World
) -> None:
    creative = await create_creative(client, auth, world.a, channel="facebook")

    response = await attach(client, auth, world.a.tenant_id, creative["id"], uuid4())

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "MEDIA_ATTACH_NOT_SUPPORTED"
    assert response.json()["details"] == {"channel": "facebook", "post_format": "feed_image"}


async def test_attaching_to_an_old_version_is_refused(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World
) -> None:
    creative = await create_creative(client, auth, world.a, channel="instagram")

    response = await attach(client, auth, world.a.tenant_id, creative["id"], uuid4(), version=2)

    assert response.status_code == 412, response.text
    assert response.json()["details"] == {"current_version": 1}


async def test_an_upload_of_another_study_or_tenant_is_not_found(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    content = _encode(_scene(1080, 1080), "PNG")
    other_study = await add_stored_upload(
        connection, world.a, content, mime_type="image/png", study_id=world.a.closed_study_id
    )
    other_tenant = await add_stored_upload(connection, world.b, content, mime_type="image/png")
    creative = await create_creative(client, auth, world.a, channel="instagram")

    for asset_id in (other_study, other_tenant, uuid4()):
        response = await attach(client, auth, world.a.tenant_id, creative["id"], asset_id)
        assert response.status_code == 404, response.text


async def test_a_reader_cannot_attach(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World
) -> None:
    creative = await create_creative(client, auth, world.a, channel="instagram")

    response = await attach(
        client, auth, world.a.tenant_id, creative["id"], uuid4(), sub="reviewer-a"
    )

    assert response.status_code == 403, response.text


@needs_seaweedfs
async def test_a_tiny_upload_is_refused_with_the_reason(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    upload = await add_stored_upload(
        connection, world.a, _encode(_scene(40, 40), "PNG"), mime_type="image/png"
    )
    creative = await create_creative(client, auth, world.a, channel="instagram")

    response = await attach(client, auth, world.a.tenant_id, creative["id"], upload)

    assert response.status_code == 422, response.text
    assert response.json()["code"] == "MEDIA_NOT_CONVERTIBLE"
    assert response.json()["details"] == {"reason": "MEDIA_TOO_SMALL"}


@needs_seaweedfs
async def test_an_archived_upload_cannot_be_attached(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    upload = await add_stored_upload(
        connection, world.a, _encode(_scene(1080, 1080), "PNG"), mime_type="image/png"
    )
    archived = await client.post(
        f"{API}/assets/{upload}/archive", headers=auth("creator-a", world.a.tenant_id), json={}
    )
    assert archived.status_code == 200, archived.text
    creative = await create_creative(client, auth, world.a, channel="instagram")

    response = await attach(client, auth, world.a.tenant_id, creative["id"], upload)

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "ASSET_ARCHIVED"
