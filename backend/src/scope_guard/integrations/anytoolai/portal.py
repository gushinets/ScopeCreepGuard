"""Server-side AnyToolAI Payment Portal delegation V2 client.

The service credential travels only to the configured API origin: never through
a redirect, an environment proxy or a browser Origin header. A single-use
exchange is never retried, so a lost response requires a fresh attempt.
"""

import asyncio
import base64
import hashlib
import re
import secrets
from dataclasses import replace
from urllib.parse import urlencode

import httpx

from scope_guard.domain.auth.portal import (
    AuthorizationAttempt,
    DelegatedGrant,
    PortalCodeInvalid,
    PortalCredential,
    PortalSessionExpired,
    PortalSessionRevoked,
    PortalUnavailable,
    VerifiedOwner,
    portal_url,
)
from scope_guard.integrations.anytoolai import wire

EXCHANGE_PATH = "/internal/v1/backend-sessions/exchange"
INTROSPECT_PATH = "/internal/v1/backend-sessions/introspect"
MAX_RESPONSE_BYTES = 16_384
CODE = re.compile(r"^[A-Za-z0-9_-]{43}$")
VERIFIER = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
RETRY_AFTER = re.compile(r"^[1-9][0-9]{0,5}$")


def pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def begin_authorization(authorize_url: str, consumer_id: str) -> AuthorizationAttempt:
    """Create one unpredictable attempt bound to this consumer and challenge."""
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    challenge = pkce_challenge(verifier)
    query = urlencode(
        {
            "consumer_id": consumer_id,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    return AuthorizationAttempt(state, verifier, challenge, f"{authorize_url}?{query}")


def api_origin(url: str) -> str:
    """Accept only an API origin; plain HTTP is limited to a local stand."""
    return portal_url(url, origin_only=True).rstrip("/")


def authorize_page(url: str) -> str:
    """Accept only an authorize page without query, fragment or credentials."""
    return portal_url(url, origin_only=False)


def _matches(pattern: re.Pattern[str], value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _retry_after(response: httpx.Response) -> int | None:
    raw = response.headers.get("retry-after", "")
    return int(raw) if RETRY_AFTER.fullmatch(raw) else None


async def _read_payload(response: httpx.Response) -> dict:
    content_type = response.headers.get("content-type", "").partition(";")[0].strip().lower()
    if response.status_code not in {200, 401} or content_type != "application/json":
        raise PortalUnavailable(_retry_after(response))
    # Count decoded bytes, including when Content-Length describes compressed data.
    content = bytearray()
    async for chunk in response.aiter_bytes():
        if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
            raise PortalUnavailable(_retry_after(response))
        content.extend(chunk)
    try:
        return wire.parse_object(bytes(content))
    except (ValueError, RecursionError):
        pass
    raise PortalUnavailable(_retry_after(response))


class PortalClient:
    """Exchange a one-time code once and introspect a delegation on every call."""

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
    ):
        scope = {"consumer_id": consumer_id, "tenant_id": tenant_id, "region": region}
        if any(not isinstance(value, str) or not value for value in scope.values()):
            raise ValueError("invalid_portal_scope")
        if (
            not isinstance(service_key, str)
            or not service_key
            or service_key != service_key.strip()
        ):
            raise ValueError("invalid_portal_service_key")
        if not 0 < exchange_timeout <= 30 or not 0 < introspect_timeout <= 30:
            raise ValueError("invalid_portal_timeout")
        self._scope = scope
        self._authorize_url = authorize_page(authorize_url)
        self._exchange_timeout, self._introspect_timeout = exchange_timeout, introspect_timeout
        self._client = httpx.AsyncClient(
            base_url=api_origin(api_url),
            transport=transport,
            follow_redirects=False,
            trust_env=False,
            headers={
                "Authorization": f"Bearer {service_key}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            timeout=httpx.Timeout(introspect_timeout),
        )

    def begin(self) -> AuthorizationAttempt:
        return begin_authorization(self._authorize_url, self._scope["consumer_id"])

    async def exchange(self, code: str, code_verifier: str) -> DelegatedGrant:
        """Redeem one code and prove the delegation before returning an owner."""
        if not _matches(CODE, code) or not _matches(VERIFIER, code_verifier):
            raise PortalCodeInvalid()
        payload = await self._call(
            EXCHANGE_PATH, {"code": code, "code_verifier": code_verifier}, self._exchange_timeout
        )
        token, issued = self._read(wire.exchange_response, payload)
        credential = PortalCredential(token)
        owner = await self.introspect(credential)
        if (owner.tenant_id, owner.region, owner.user_id) != (
            issued.tenant_id,
            issued.region,
            issued.user_id,
        ) or owner.consumer_policy_revision < issued.consumer_policy_revision:
            # A different identity or a rolled-back policy cannot open a session.
            raise PortalUnavailable()
        owner = replace(owner, valid_until=min(issued.valid_until, owner.valid_until))
        return DelegatedGrant(credential, owner)

    async def introspect(self, credential: PortalCredential) -> VerifiedOwner:
        access_token = credential.value
        if not _matches(wire.TOKEN, access_token):
            raise PortalSessionRevoked()
        payload = await self._call(
            INTROSPECT_PATH, {"access_token": access_token}, self._introspect_timeout
        )
        return self._read(wire.introspection_response, payload)

    async def aclose(self) -> None:
        await self._client.aclose()

    def _read(self, reader, payload: dict):
        try:
            return reader(payload, self._scope)
        except (ValueError, TypeError, KeyError, OverflowError):
            pass
        raise PortalUnavailable()

    async def _call(self, path: str, body: dict, timeout: float) -> dict:
        try:
            request = self._client.build_request("POST", path, json=body, timeout=timeout)
            request.headers.pop("cookie", None)
            async with asyncio.timeout(timeout):
                response = await self._client.send(request, stream=True)
                try:
                    payload = await _read_payload(response)
                finally:
                    await response.aclose()
        except (httpx.HTTPError, OSError):
            pass
        else:
            if response.status_code == 200:
                return payload
            # Only a complete identity refusal can end a recoverable session.
            if payload == {"detail": {"code": "backend_parent_authority_invalid"}}:
                raise PortalSessionRevoked()
            if payload == {"detail": {"code": "backend_delegation_expired"}}:
                raise PortalSessionExpired()
            if path == EXCHANGE_PATH and payload == {
                "detail": {"code": "backend_session_code_invalid"}
            }:
                raise PortalCodeInvalid()
            raise PortalUnavailable(_retry_after(response))
        raise PortalUnavailable()
