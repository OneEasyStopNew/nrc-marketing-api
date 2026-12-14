# SSRF-safe download of provider output URLs.

import asyncio
import hashlib
import ipaddress
import shutil
import socket
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

import httpx

from app.services.media import MediaRejectedError, inspect_header
from app.services.providers.base import (
    FetchedImage,
    FetchedVideo,
    ProviderOutputError,
    ProviderOutputHostError,
    ProviderOutputUnavailableError,
    new_clip_path,
)

_ALLOWED_TYPES = frozenset({"image/png", "image/jpeg"})
_SITE_LOCAL_V6 = ipaddress.IPv6Network("fec0::/10")


def build_fetch_client() -> httpx.AsyncClient:
    # trust_env=False so proxy environment variables cannot route around the address checks.
    # No keep-alive: connections are pooled by origin, which is now the pinned IP, so two hosts
    # behind one CDN address could share a TLS session whose certificate was checked for the
    # other. A fresh connection per fetch verifies each host's own certificate.
    return httpx.AsyncClient(
        trust_env=False,
        follow_redirects=False,
        limits=httpx.Limits(max_keepalive_connections=0),
    )


async def _default_resolver(host: str) -> list[str]:
    # 443: output URLs must be https (checked before this runs).
    infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


def _is_public(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in _SITE_LOCAL_V6:
            return False
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    )


class _VettedFetcher[OutputT](ABC):
    # The vetted download both kinds share: https, host allowlist, public pinned address, no
    # redirects, status mapping, type and size checks. A subclass says what to do with the body.

    _allowed_types: frozenset[str]
    _wrong_type_message: str

    # The connection is pinned to the address that was vetted: letting httpx resolve the host
    # again would let a DNS-rebinding answer swap in a private address after the check. The
    # Host header and TLS SNI/certificate check keep using the real hostname.

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        timeout_seconds: float,
        resolver: Callable[[str], Awaitable[list[str]]] | None = None,
    ) -> None:
        self._client = client
        self._resolver = resolver or _default_resolver
        self._timeout = timeout_seconds

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __call__(self, url: str, *, allowed_hosts: frozenset[str], max_bytes: int) -> OutputT:
        host = self._validate_url(url, allowed_hosts)
        try:
            return await asyncio.wait_for(self._run(url, host, max_bytes), self._timeout)
        except TimeoutError as exc:
            raise ProviderOutputUnavailableError("Fetching the provider output timed out") from exc
        except httpx.InvalidURL, UnicodeError:
            raise ProviderOutputError("The provider output URL is invalid") from None
        except httpx.TransportError:
            # Not chained: httpx messages can include the URL, which carries a signature.
            raise ProviderOutputUnavailableError("Fetching the provider output failed") from None
        except httpx.HTTPError:
            # Not chained: httpx messages can include the URL, which carries a signature.
            raise ProviderOutputError("Fetching the provider output failed") from None

    @staticmethod
    def _validate_url(url: str, allowed_hosts: frozenset[str]) -> str:
        try:
            parts = urlsplit(url)
            host = parts.hostname
            _ = parts.port  # raises ValueError on a malformed port
        except ValueError as exc:
            raise ProviderOutputError("The provider output URL is invalid") from exc
        if parts.scheme != "https":
            raise ProviderOutputError("The provider output URL must use https")
        if parts.username or parts.password:
            raise ProviderOutputError("The provider output URL must not carry credentials")
        if not host:
            raise ProviderOutputError("The provider output URL is invalid")
        if host not in allowed_hosts:
            raise ProviderOutputHostError(host)
        return host

    async def _run(self, url: str, host: str, max_bytes: int) -> OutputT:
        address = await self._resolve_public_address(host)
        return await self._download(url, host, address, max_bytes)

    async def _resolve_public_address(self, host: str) -> str:
        try:
            addresses = await self._resolver(host)
        except OSError as exc:
            raise ProviderOutputUnavailableError(
                "The provider output host could not be resolved"
            ) from exc
        if not addresses or not all(_is_public(address) for address in addresses):
            raise ProviderOutputError("The provider output host resolves to a blocked address")
        # Prefer IPv4: servers may lack IPv6 routes. Zone ids (%eth0) are invalid in URLs.
        bare = [address.split("%", 1)[0] for address in addresses]
        return next((a for a in bare if ipaddress.ip_address(a).version == 4), bare[0])

    async def _download(self, url: str, host: str, address: str, max_bytes: int) -> OutputT:
        target = httpx.URL(url)
        host_header = f"[{host}]" if ":" in host else host
        if target.port is not None:  # httpx drops the default port, so this is explicit non-443
            host_header = f"{host_header}:{target.port}"
        async with self._client.stream(
            "GET",
            target.copy_with(host=address),
            headers={"Host": host_header},
            extensions={"sni_hostname": host},
            follow_redirects=False,
        ) as response:
            status = response.status_code
            if 300 <= status < 400:
                raise ProviderOutputError("The provider output redirected, which is not allowed")
            if status in (403, 404, 410):
                raise ProviderOutputError("The provider output has expired or is unavailable")
            if status == 429 or status >= 500:
                raise ProviderOutputUnavailableError(f"The provider output returned HTTP {status}")
            if not 200 <= status < 300:
                raise ProviderOutputError(f"The provider output returned HTTP {status}")
            content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
            if content_type not in self._allowed_types:
                raise ProviderOutputError(self._wrong_type_message)
            declared = response.headers.get("content-length")
            # isdigit() accepts "²", which int() rejects; anything else counts as missing.
            if (
                declared is not None
                and declared.isascii()
                and declared.isdecimal()
                and int(declared) > max_bytes
            ):
                raise ProviderOutputError("The provider output exceeds the size limit")
            return await self._receive(response, host, content_type, max_bytes)

    @abstractmethod
    async def _receive(
        self, response: httpx.Response, host: str, content_type: str, max_bytes: int
    ) -> OutputT:
        # Read the body (already status, type and declared-size checked) within max_bytes.
        ...


class SafeFetcher(_VettedFetcher[FetchedImage]):
    _allowed_types = _ALLOWED_TYPES
    _wrong_type_message = "The provider output is not a PNG or JPEG image"

    async def _receive(
        self, response: httpx.Response, host: str, content_type: str, max_bytes: int
    ) -> FetchedImage:
        # An image is held in memory: its cap is small (MAX_GENERATED_IMAGE_BYTES).
        chunks: list[bytes] = []
        received = 0
        async for chunk in response.aiter_bytes():
            received += len(chunk)
            if received > max_bytes:
                raise ProviderOutputError("The provider output exceeds the size limit")
            chunks.append(chunk)
        content = b"".join(chunks)
        await self._check_content(content, content_type)
        return FetchedImage(content=content, content_type=content_type, source_host=host)

    async def _check_content(self, content: bytes, content_type: str) -> None:
        # Header and structure only. Full decode happens later with the real pixel cap.
        try:
            info = await asyncio.to_thread(inspect_header, content)
        except MediaRejectedError as exc:
            raise ProviderOutputError("The provider output is not a valid image") from exc
        if info.mime_type != content_type:
            raise ProviderOutputError("The provider output type does not match its content")


class SafeVideoFetcher(_VettedFetcher[FetchedVideo]):
    # The same vetted download for a generated clip: only MP4, streamed into a temp file while it
    # is hashed, so a clip of any allowed size takes a little memory. Its container and streams are
    # checked afterwards by inspect_video (ffprobe in a child process), not here.

    _allowed_types = frozenset({"video/mp4"})
    _wrong_type_message = "The provider output is not an MP4 video"

    async def _receive(
        self, response: httpx.Response, host: str, content_type: str, max_bytes: int
    ) -> FetchedVideo:
        path = new_clip_path()
        digest = hashlib.sha256()
        received = 0
        try:
            with path.open("wb") as handle:
                async for chunk in response.aiter_bytes():
                    received += len(chunk)
                    if received > max_bytes:
                        raise ProviderOutputError("The provider output exceeds the size limit")
                    digest.update(chunk)
                    await asyncio.to_thread(handle.write, chunk)
        except BaseException:
            # Also a cancel or a timeout: a partial clip is never left behind.
            await asyncio.to_thread(shutil.rmtree, path.parent, ignore_errors=True)
            raise
        return FetchedVideo(
            path=path,
            size_bytes=received,
            sha256_hex=digest.hexdigest(),
            content_type=content_type,
            source_host=host,
        )
