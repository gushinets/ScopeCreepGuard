from typing import Annotated

from fastapi import APIRouter, Depends
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from scope_guard_api.dependencies import capability_manifest

MANIFEST_PATH = "/internal/v1/capability-manifest"
router = APIRouter()


@router.get(MANIFEST_PATH, include_in_schema=False)
def get_manifest(payload: Annotated[dict, Depends(capability_manifest)]) -> dict:
    return payload


class ManifestCacheMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] != MANIFEST_PATH:
            await self.app(scope, receive, send)
            return

        async def with_cache_policy(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, with_cache_policy)
