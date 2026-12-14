# The provider revokes the shared disconnect route runs before it forgets a token: YouTube
# (NRC-37) and X (NRC-71). Each hook ignores accounts of other channels.

from typing import Annotated

from fastapi import Depends

from app.api.x_deps import XDisconnectHookDep
from app.api.youtube_deps import DisconnectHookDep as YouTubeDisconnectHookDep
from app.models import ChannelAccount
from app.services.channel_accounts import BeforeWipe


async def get_disconnect_hooks(
    youtube: YouTubeDisconnectHookDep, x: XDisconnectHookDep
) -> BeforeWipe | None:
    hooks = [hook for hook in (youtube, x) if hook is not None]
    if not hooks:
        return None

    async def run_all(account: ChannelAccount) -> None:
        for hook in hooks:
            await hook(account)

    return run_all


DisconnectHooksDep = Annotated[BeforeWipe | None, Depends(get_disconnect_hooks)]
