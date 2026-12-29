from typing import Annotated

from fastapi import APIRouter, Depends
from starlette.datastructures import MutableHeaders
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from scope_guard_api.dependencies import access_invalidation, capability_manifest

MANIFEST_PATH = "/internal/v1/capability-manifest"
INVALIDATION_PATH = "/internal/v1/access-invalidations"
router = APIRouter()


@router.get(MANIFEST_PATH, include_in_schema=False)
def get_manifest(payload: Annotated[dict, Depends(capability_manifest)]) -> dict:
    return payload


@router.post(INVALIDATION_PATH, include_in_schema=False, status_code=204)
async def invalidate_access(_: Annotated[None, Depends(access_invalidation)]) -> Response:
    return Response(status_code=204)


class ManifestCacheMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] not in (MANIFEST_PATH, INVALIDATION_PATH):
            await self.app(scope, receive, send)
            return

        async def with_cache_policy(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, with_cache_policy)
