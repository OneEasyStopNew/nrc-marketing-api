# Test helper: a clip as the fetcher hands it over (a temp file with its size and hash).

import hashlib

from app.services.providers.base import FetchedVideo, new_clip_path


def fetched_clip(
    content: bytes, *, content_type: str = "video/mp4", source_host: str | None = None
) -> FetchedVideo:
    path = new_clip_path()
    path.write_bytes(content)
    return FetchedVideo(
        path=path,
        size_bytes=len(content),
        sha256_hex=hashlib.sha256(content).hexdigest(),
        content_type=content_type,
        source_host=source_host,
    )
