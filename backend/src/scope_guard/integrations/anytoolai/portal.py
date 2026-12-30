"""Adapt the Payment Portal SDK to Scope's server-side authentication port."""

import asyncio
import logging
import re
import ssl
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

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
from scope_guard.integrations.anytoolai.access import AccessSnapshot, parse_snapshot

_TOKEN = re.compile(r"(?=.{43,512}\Z)[A-Za-z0-9._~+/-]+=*")
_RETRY_AFTER = re.compile(r"[1-9][0-9]{0,5}")
_retry_after: ContextVar[int | None] = ContextVar("portal_retry_after", default=None)
_snapshot_io = ContextVar("portal_snapshot_io", default=False)
MAX_SNAPSHOT_BYTES = 256 * 1024
SNAPSHOT_ATTEMPTS = 3


def _allow_diagnostic(record: logging.LogRecord) -> bool:
    return not _snapshot_io.get()


def _retry_delay(value: str, now: datetime) -> float:
    if value.isascii() and value.isdecimal():
        return float(value)
    try:
        instant = parsedate_to_datetime(value)
        return max(0, (instant.astimezone(UTC) - now).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return 0


def _tls_verification_failed(error: BaseException) -> bool:
    while error.__cause__ is not None:
        error = error.__cause__
        if isinstance(error, ssl.SSLError):
            return True
    return False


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
        self._transport = transport
        self._api_url = api_url.rstrip("/")
        self._service_key = service_key
        self._consumer_id = consumer_id
        self._snapshot_timeout = introspect_timeout
        # V3 uses the transport directly, outside the SDK's task-local log protection.
        for name in ("httpx", "httpcore.connection", "httpcore.http11", "httpcore.http2"):
            logging.getLogger(name).addFilter(_allow_diagnostic)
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

    async def access_snapshot(
        self, owner: VerifiedOwner, clock: Callable[[], datetime]
    ) -> AccessSnapshot:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._snapshot_timeout
        for attempt in range(SNAPSHOT_ATTEMPTS):
            # Give a stalled first attempt room for a retry inside the total deadline.
            attempt_deadline = deadline - self._snapshot_timeout / 2 if attempt == 0 else deadline
            timeout = attempt_deadline - loop.time()
            if timeout <= 0:
                break
            request = httpx.Request(
                "GET",
                f"{self._api_url}/internal/v1/access-snapshots/{owner.user_id}",
                params={"tenant_id": owner.tenant_id, "region": owner.region},
                headers={
                    "Authorization": f"Bearer {self._service_key}",
                    "Accept-Encoding": "identity",
                },
                extensions={
                    "timeout": dict.fromkeys(("connect", "read", "write", "pool"), timeout)
                },
            )
            delay = 0.05 * (attempt + 1)
            snapshot = None
            token = _snapshot_io.set(True)
            try:
                async with asyncio.timeout_at(attempt_deadline):
                    response = await self._transport.handle_async_request(request)
                    try:
                        if response.status_code == 200:
                            data = await self._snapshot_body(response)
                            snapshot = parse_snapshot(data, self._consumer_id, owner, clock())
                        elif response.status_code == 429 or 500 <= response.status_code <= 599:
                            delay = max(
                                delay,
                                _retry_delay(response.headers.get("Retry-After", ""), clock()),
                            )
                        else:
                            raise PortalUnavailable()
                    finally:
                        await response.aclose()
                if snapshot is not None:
                    # Buffered reads and parsing can finish before the timeout callback runs.
                    if loop.time() >= deadline:
                        raise PortalUnavailable()
                    return snapshot
            except (httpx.TransportError, TimeoutError) as error:
                if _tls_verification_failed(error):
                    raise PortalUnavailable() from None
            finally:
                _snapshot_io.reset(token)
            if attempt + 1 == SNAPSHOT_ATTEMPTS or loop.time() + delay >= deadline:
                break
            await asyncio.sleep(delay)
        raise PortalUnavailable()

    @staticmethod
    async def _snapshot_body(response: httpx.Response) -> bytes:
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise PortalUnavailable()
        if response.is_stream_consumed:
            if len(response.content) > MAX_SNAPSHOT_BYTES:
                raise PortalUnavailable()
            return response.content
        data = bytearray()
        async for chunk in response.aiter_raw():
            if len(data) + len(chunk) > MAX_SNAPSHOT_BYTES:
                raise PortalUnavailable()
            data.extend(chunk)
        return bytes(data)

    async def aclose(self) -> None:
        await self._sdk.aclose()
