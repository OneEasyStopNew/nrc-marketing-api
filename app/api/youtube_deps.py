# YouTube dependencies (NRC-37), shared by the YouTube routes and the shared disconnect route.

from typing import Annotated

from fastapi import Depends, Request

from app.core.errors import FeatureNotAvailableError
from app.services.channel_accounts import BeforeWipe
from app.services.youtube_accounts import YouTubeConfig, require_config, revoke_on_disconnect
from app.services.youtube_api import YouTubeApi


async def get_optional_youtube_config(request: Request) -> YouTubeConfig | None:
    # None until every Google setting is filled in (lifespan, app.main).
    config: YouTubeConfig | None = request.app.state.youtube_config
    return config


async def get_youtube_config(
    config: Annotated[YouTubeConfig | None, Depends(get_optional_youtube_config)],
) -> YouTubeConfig:
    return require_config(config)


async def get_optional_youtube_api(request: Request) -> YouTubeApi | None:
    api: YouTubeApi | None = request.app.state.youtube_api
    return api


async def get_youtube_api(
    api: Annotated[YouTubeApi | None, Depends(get_optional_youtube_api)],
    config: Annotated[YouTubeConfig, Depends(get_youtube_config)],
) -> YouTubeApi:
    # Both come from the same Google client settings; config is checked first (501).
    if api is None:
        raise FeatureNotAvailableError("Connecting YouTube channels is not configured here yet.")
    return api


async def get_disconnect_hook(
    config: Annotated[YouTubeConfig | None, Depends(get_optional_youtube_config)],
    api: Annotated[YouTubeApi | None, Depends(get_optional_youtube_api)],
) -> BeforeWipe | None:
    # Disconnecting a YouTube channel revokes its Google grant when Google is configured; the
    # token is forgotten either way.
    if config is None or api is None:
        return None
    return revoke_on_disconnect(config, api)


YouTubeConfigDep = Annotated[YouTubeConfig, Depends(get_youtube_config)]
YouTubeApiDep = Annotated[YouTubeApi, Depends(get_youtube_api)]
DisconnectHookDep = Annotated[BeforeWipe | None, Depends(get_disconnect_hook)]
