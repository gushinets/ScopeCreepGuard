"""Adapt the Payment Portal SDK to Scope's server-side authentication port."""

import re
from collections.abc import Awaitable
from contextvars import ContextVar

import httpx
import payments_portal_sdk as sdk  # type: ignore[import-untyped]

from scope_guard.domain.auth.portal import (
    AuthorizationAttempt,
    DelegatedGrant,
    PortalCodeInvalid,
    PortalCredential,
    PortalError,
    PortalSessionExpired,
    PortalSessionRevoked,
    PortalUnavailable,
    VerifiedOwner,
)

_TOKEN = re.compile(r"(?=.{43,512}\Z)[A-Za-z0-9._~+/-]+=*")
_RETRY_AFTER = re.compile(r"[1-9][0-9]{0,5}")
_retry_after: ContextVar[int | None] = ContextVar("portal_retry_after", default=None)


class _RetryAfterTransport(httpx.AsyncBaseTransport):
    """Keep the current response header that SDK 0.1.0 omits from its errors."""

    def __init__(self, transport: httpx.AsyncBaseTransport):
        self._transport = transport

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        _retry_after.set(None)
        response = await self._transport.handle_async_request(request)
        raw = response.headers.get("retry-after", "")
        if _RETRY_AFTER.fullmatch(raw):
            _retry_after.set(int(raw))
        return response

    async def aclose(self) -> None:
        await self._transport.aclose()


async def _call_sdk[T](request: Awaitable[T]) -> T:
    token = _retry_after.set(None)
    failure: PortalError
    try:
        return await request
    except sdk.PortalCodeInvalid:
        failure = PortalCodeInvalid()
    except sdk.PortalSessionExpired:
        failure = PortalSessionExpired()
    except sdk.PortalSessionRevoked:
        failure = PortalSessionRevoked()
    except sdk.PortalUnavailable:
        failure = PortalUnavailable(_retry_after.get())
    finally:
        _retry_after.reset(token)
    # Raise outside the handler so SDK diagnostics are detached from the domain error.
    raise failure


def _verified_owner(owner: sdk.VerifiedOwner) -> VerifiedOwner:
    return VerifiedOwner(
        owner.tenant_id,
        owner.region,
        owner.user_id,
        owner.consumer_policy_revision,
        owner.valid_until,
    )


class PortalClient:
    def __init__(
        self,
        *,
        api_url: str,
        authorize_url: str,
        service_key: str,
        consumer_id: str,
        tenant_id: str,
        region: str,
        exchange_timeout: float = 5.0,
        introspect_timeout: float = 2.0,
        transport: httpx.AsyncBaseTransport | None = None,
        production: bool = False,
    ):
        if not 0 < exchange_timeout <= 30 or not 0 < introspect_timeout <= 30:
            raise ValueError("invalid_portal_timeout")
        if transport is None:
            transport = httpx.AsyncHTTPTransport(verify=True, trust_env=False, retries=0)
        self._sdk = sdk.PortalClient(
            api_url=api_url,
            authorize_url=authorize_url,
            service_key=service_key,
            consumer_id=consumer_id,
            tenant_id=tenant_id,
            region=region,
            exchange_timeout=exchange_timeout,
            introspect_timeout=introspect_timeout,
            allow_loopback_http=not production,
            transport=_RetryAfterTransport(transport),
        )

    def begin(self) -> AuthorizationAttempt:
        attempt = self._sdk.begin()
        return AuthorizationAttempt(
            attempt.state, attempt.code_verifier, attempt.code_challenge, attempt.authorize_url
        )

    async def exchange(self, code: str, code_verifier: str) -> DelegatedGrant:
        grant = await _call_sdk(self._sdk.exchange(code, code_verifier))
        return DelegatedGrant(
            PortalCredential(grant.credential.value), _verified_owner(grant.owner)
        )

    async def introspect(self, credential: PortalCredential) -> VerifiedOwner:
        if not isinstance(credential.value, str) or not _TOKEN.fullmatch(credential.value):
            raise PortalSessionRevoked()
        owner = await _call_sdk(self._sdk.introspect(sdk.PortalCredential(credential.value)))
        return _verified_owner(owner)

    async def aclose(self) -> None:
        await self._sdk.aclose()
