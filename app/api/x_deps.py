# X dependencies (NRC-71), shared by the X routes and the shared disconnect route.

from typing import Annotated

from fastapi import Depends, Request

from app.core.errors import FeatureNotAvailableError
from app.services.channel_accounts import BeforeWipe
from app.services.x_accounts import XConfig, require_x_config, revoke_on_disconnect
from app.services.x_api import XApi


async def get_optional_x_config(request: Request) -> XConfig | None:
    # None until every X setting is filled in (lifespan, app.main).
    config: XConfig | None = request.app.state.x_config
    return config


async def get_x_config(
    config: Annotated[XConfig | None, Depends(get_optional_x_config)],
) -> XConfig:
    return require_x_config(config)


async def get_optional_x_api(request: Request) -> XApi | None:
    api: XApi | None = request.app.state.x_api
    return api


async def get_x_api(
    api: Annotated[XApi | None, Depends(get_optional_x_api)],
    config: Annotated[XConfig, Depends(get_x_config)],
) -> XApi:
    # Both come from the same X client settings; config is checked first (501).
    if api is None:
        raise FeatureNotAvailableError("Connecting X accounts is not configured here yet.")
    return api


async def get_x_disconnect_hook(
    config: Annotated[XConfig | None, Depends(get_optional_x_config)],
    api: Annotated[XApi | None, Depends(get_optional_x_api)],
) -> BeforeWipe | None:
    # Disconnecting an X account revokes its refresh token when X is configured; the token is
    # forgotten either way.
    if config is None or api is None:
        return None
    return revoke_on_disconnect(config, api)


XConfigDep = Annotated[XConfig, Depends(get_x_config)]
XApiDep = Annotated[XApi, Depends(get_x_api)]
XDisconnectHookDep = Annotated[BeforeWipe | None, Depends(get_x_disconnect_hook)]
