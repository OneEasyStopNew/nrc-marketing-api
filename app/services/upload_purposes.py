# What differs between kinds of client upload: accepted types, size limit, how a file is checked
# and what a READY upload becomes. Creative media (NRC-3: images and videos) and policy sources
# (NRC-4) share the rest: presigned URL, completion, quarantine, malware scan and the media
# worker's lease.

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Final

from app.core.config import Settings
from app.core.media_types import POLICY_SOURCE_TYPES
from app.models.enums import MediaKind, UploadPurpose, media_kind
from app.services import media
from app.services.media import MediaRejectedError
from app.services.video_probe import VideoInfo, VideoProbeUnavailableError, inspect_video

PDF_TYPE: Final = "application/pdf"
_PDF_SIGNATURE: Final = b"%PDF-"
_TEXT_TYPES: Final = frozenset({"text/plain", "text/markdown"})


@dataclass(frozen=True, slots=True)
class InspectedFile:
    # What inspection found in the file; the declaration is compared against it afterwards.
    mime_type: str
    width_px: int | None = None
    height_px: int | None = None
    # Set for a video only: the duration, codecs and the probe that found them.
    video: VideoInfo | None = None


# (file, declared mime type, settings, version of the video probe or None when the worker has
# none). Raises MediaRejectedError carrying a code from uploads.REASONS, or
# VideoProbeUnavailableError when a video cannot be probed (retryable).
Inspect = Callable[[Path, str, Settings, str | None], Awaitable[InspectedFile]]


@dataclass(frozen=True, slots=True)
class UploadPurposeSpec:
    allowed_types: Callable[[Settings], tuple[str, ...]]
    # The largest file for a declared type: a video's limit is not an image's.
    max_bytes: Callable[[Settings, str], int]
    # True: a READY upload is copied into an immutable assets row. False: it stays an upload.
    becomes_asset: bool
    inspect: Inspect
    storage_unavailable: str


async def _inspect_creative_media(
    path: Path, declared_mime_type: str, settings: Settings, inspector_version: str | None
) -> InspectedFile:
    # The real type comes from the file itself, never from its name or declared type.
    if media_kind(declared_mime_type) is MediaKind.VIDEO:
        if inspector_version is None:
            raise VideoProbeUnavailableError("The video probe is not available")
        video = await inspect_video(path, settings, inspector_version=inspector_version)
        return InspectedFile(video.mime_type, video.width_px, video.height_px, video)
    # CPU-bound on files up to UPLOAD_IMAGE_MAX_BYTES: off the event loop, like the decode.
    content = await asyncio.to_thread(path.read_bytes)
    info = await asyncio.to_thread(
        media.inspect_image, content, max_pixels=settings.max_image_pixels
    )
    return InspectedFile(info.mime_type, info.width_px, info.height_px)


def _check_policy_source(content: bytes, declared_mime_type: str) -> InspectedFile:
    # Signature checks only: the text of the file is extracted later, in the policy worker.
    if content.startswith(_PDF_SIGNATURE):
        return InspectedFile(PDF_TYPE)
    if b"\x00" not in content:
        try:
            content.decode("utf-8")
        except UnicodeDecodeError:
            pass
        else:
            # Plain text and Markdown cannot be told apart by content: a declared text type stands.
            return InspectedFile(
                declared_mime_type if declared_mime_type in _TEXT_TYPES else "text/plain"
            )
    raise MediaRejectedError("MEDIA_UNSUPPORTED_TYPE", "Neither a PDF nor UTF-8 text.")


async def _inspect_policy_source(
    path: Path, declared_mime_type: str, settings: Settings, inspector_version: str | None
) -> InspectedFile:
    # Held in memory up to POLICY_SOURCE_MAX_BYTES (the worker checked the size before reading).
    content = await asyncio.to_thread(path.read_bytes)
    return await asyncio.to_thread(_check_policy_source, content, declared_mime_type)


def _creative_media_max_bytes(settings: Settings, mime_type: str) -> int:
    if media_kind(mime_type) is MediaKind.VIDEO:
        return settings.upload_video_max_bytes
    return settings.upload_image_max_bytes


UPLOAD_PURPOSES: Final[Mapping[UploadPurpose, UploadPurposeSpec]] = MappingProxyType(
    {
        UploadPurpose.CREATIVE_MEDIA: UploadPurposeSpec(
            allowed_types=lambda settings: (
                *settings.upload_image_types,
                *settings.upload_video_types,
            ),
            max_bytes=_creative_media_max_bytes,
            becomes_asset=True,
            inspect=_inspect_creative_media,
            storage_unavailable="Image storage is temporarily unavailable.",
        ),
        UploadPurpose.POLICY_SOURCE: UploadPurposeSpec(
            allowed_types=lambda settings: POLICY_SOURCE_TYPES,
            max_bytes=lambda settings, mime_type: settings.policy_source_max_bytes,
            becomes_asset=False,
            inspect=_inspect_policy_source,
            storage_unavailable="Policy file storage is temporarily unavailable.",
        ),
    }
)
