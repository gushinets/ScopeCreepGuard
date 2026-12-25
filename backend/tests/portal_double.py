"""Controlled AnyToolAI Payment Portal double for server-side delegation tests.

The real PortalClient stays in the path: this module answers over an in-process
transport, so the service credential, the absent browser Origin, the exact paths
and the exact V2 field sets are exercised as they would be against a stand.
One-time codes, PKCE, expiry, parent revocation and failures are all explicit.
"""

import base64
import hashlib
import json
import re
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID, uuid4

import httpx

from scope_guard.integrations.anytoolai.portal import PortalClient

SERVICE_KEY = "synthetic-portal-service-key"
CONSUMER_ID = "scope-creep-guard"
TENANT_ID = "anytoolai"
REGION = "ru"
API_URL = "https://portal.test"
AUTHORIZE_URL = "https://portal.test/ru/backend/authorize"
CALLBACK_URL = "https://app.test/portal-session/callback"
EXCHANGE_PATH = "/internal/v1/backend-sessions/exchange"
INTROSPECT_PATH = "/internal/v1/backend-sessions/introspect"
CODE_TTL = timedelta(seconds=60)
DELEGATION_TTL = timedelta(minutes=30)
OPAQUE = re.compile(r"^[A-Za-z0-9_-]{43}$")
VERIFIER = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
PORTAL_HOST = urlsplit(API_URL).netloc


def pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


@dataclass
class Account:
    """One Portal account in a contour; revocation is a property of the parent."""

    user_id: UUID
    revision: int = 1
    revoked: bool = False


@dataclass
class IssuedCode:
    state: str
    challenge: str
    account: Account
    expires_at: datetime


@dataclass
class Delegation:
    token: str
    account: Account
    expires_at: datetime


@dataclass(frozen=True)
class Call:
    method: str
    url: str
    headers: dict[str, str]
    body: object


@dataclass(frozen=True)
class Fault:
    """One injected answer; side effects are skipped unless after_effects is set."""

    status: int | None = None
    code: str | None = None
    payload: dict | None = None
    retry_after: int | None = None
    error: Exception | None = None
    after_effects: bool = False


def _instant(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _refusal(status: int, code: str, retry_after: int | None = None) -> httpx.Response:
    headers = {"Retry-After": str(retry_after)} if retry_after is not None else None
    return httpx.Response(status, json={"detail": {"code": code}}, headers=headers)


class PortalDouble:
    def __init__(
        self,
        clock: Callable[[], float],
        *,
        service_key: str = SERVICE_KEY,
        consumer_id: str = CONSUMER_ID,
        tenant_id: str = TENANT_ID,
        region: str = REGION,
        locale: str = "ru",
    ):
        self.clock = clock
        self.service_key, self.consumer_id = service_key, consumer_id
        self.tenant_id, self.region, self.locale = tenant_id, region, locale
        self.accounts: dict[UUID, Account] = {}
        self.codes: dict[str, IssuedCode] = {}
        self.tokens: dict[str, Delegation] = {}
        self.calls: list[Call] = []
        self.authorizations: list[dict[str, str]] = []
        self.faults: dict[str, list[Fault]] = {EXCHANGE_PATH: [], INTROSPECT_PATH: []}
        self.on_request: Callable[[str], Awaitable[None]] | None = None
        self.on_answer: Callable[[str], Awaitable[None]] | None = None

    def now(self) -> datetime:
        return datetime.fromtimestamp(self.clock(), UTC)

    def account(self, user_id: UUID | None = None, *, revision: int = 1) -> Account:
        account = Account(user_id or uuid4(), revision)
        self.accounts[account.user_id] = account
        return account

    def revoke(self, account: Account) -> None:
        """Withdraw the parent authority: every delegation of that account is refused."""
        account.revoked = True

    def restore(self, account: Account) -> None:
        account.revoked = False

    def set_revision(self, account: Account, revision: int) -> None:
        account.revision = revision

    def fail_next(self, path: str, **fault) -> None:
        """Queue one answer for the next call of that path; unknown paths raise."""
        self.faults[path].append(Fault(**fault))

    def count(self, path: str) -> int:
        return sum(1 for call in self.calls if urlsplit(call.url).path == path)

    def paths(self) -> list[str]:
        return [urlsplit(call.url).path for call in self.calls]

    def assert_server_side(self) -> None:
        """Every call must be a service-authenticated POST without browser context."""
        for call in self.calls:
            url = urlsplit(call.url)
            assert call.method == "POST", call
            assert (url.scheme, url.netloc) == ("https", PORTAL_HOST), call
            assert url.path in {EXCHANGE_PATH, INTROSPECT_PATH}, call
            assert call.headers.get("authorization") == f"Bearer {self.service_key}", call
            assert call.headers.get("content-type") == "application/json", call
            assert "origin" not in call.headers, call
            assert "cookie" not in call.headers, call

    def client(self) -> PortalClient:
        return PortalClient(
            api_url=API_URL,
            authorize_url=AUTHORIZE_URL,
            service_key=self.service_key,
            consumer_id=self.consumer_id,
            tenant_id=self.tenant_id,
            region=self.region,
            transport=httpx.MockTransport(self.handle),
        )

    def authorize(self, authorize_url: str, account: Account) -> tuple[str, str]:
        """Play the browser step: validate the page and issue one short-lived code."""
        url = urlsplit(authorize_url)
        if (url.scheme, url.netloc, url.path) != (
            "https",
            PORTAL_HOST,
            f"/{self.locale}/backend/authorize",
        ):
            raise AssertionError("unexpected_authorize_page")
        try:
            pairs = parse_qsl(url.query, keep_blank_values=True, strict_parsing=True)
        except ValueError:
            raise AssertionError("malformed_authorize_query") from None
        params = dict(pairs)
        if len(pairs) != 4 or set(params) != {
            "consumer_id",
            "state",
            "code_challenge",
            "code_challenge_method",
        }:
            raise AssertionError("unexpected_authorize_parameters")
        if params["consumer_id"] != self.consumer_id:
            raise AssertionError("unexpected_authorize_consumer")
        if params["code_challenge_method"] != "S256":
            raise AssertionError("unexpected_challenge_method")
        if not OPAQUE.fullmatch(params["state"]) or not OPAQUE.fullmatch(params["code_challenge"]):
            raise AssertionError("unexpected_authorize_entropy")
        code = secrets.token_urlsafe(32)
        self.codes[code] = IssuedCode(
            params["state"], params["code_challenge"], account, self.now() + CODE_TTL
        )
        self.authorizations.append(params)
        return code, params["state"]

    async def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        try:
            body = json.loads(request.content) if request.content else None
        except ValueError:
            body = None
        call = Call(
            request.method,
            str(request.url),
            {name.lower(): value for name, value in request.headers.multi_items()},
            body,
        )
        self.calls.append(call)
        if self.on_request is not None:
            await self.on_request(path)
        refusal = self._service_refusal(call)
        if refusal is not None:
            return refusal
        queued = self.faults.get(path) or []
        fault = queued.pop(0) if queued else None
        if fault is not None and not fault.after_effects:
            return self._fault(fault)
        if path == EXCHANGE_PATH:
            response = self._exchange(call.body)
        elif path == INTROSPECT_PATH:
            response = self._introspect(call.body)
        else:
            response = _refusal(404, "backend_session_request_invalid")
        if self.on_answer is not None:
            await self.on_answer(path)
        return self._fault(fault) if fault is not None else response

    def _service_refusal(self, call: Call) -> httpx.Response | None:
        url = urlsplit(call.url)
        if call.method != "POST" or (url.scheme, url.netloc) != ("https", PORTAL_HOST):
            return _refusal(403, "browser_access_forbidden")
        if "origin" in call.headers or "cookie" in call.headers:
            return _refusal(403, "browser_access_forbidden")
        if call.headers.get("authorization") != f"Bearer {self.service_key}":
            return _refusal(401, "service_unauthorized")
        if not call.headers.get("content-type", "").startswith("application/json"):
            return _refusal(422, "backend_session_request_invalid")
        return None

    def _exchange(self, body: object) -> httpx.Response:
        if not isinstance(body, dict) or set(body) != {"code", "code_verifier"}:
            return _refusal(422, "backend_session_request_invalid")
        code, verifier = body["code"], body["code_verifier"]
        if not isinstance(code, str) or not isinstance(verifier, str):
            return _refusal(422, "backend_session_request_invalid")
        # One-time: any redemption attempt spends the code, including a wrong verifier.
        issued = self.codes.pop(code, None)
        now = self.now()
        if (
            issued is None
            or now >= issued.expires_at
            or not VERIFIER.fullmatch(verifier)
            or pkce_challenge(verifier) != issued.challenge
        ):
            return _refusal(401, "backend_session_code_invalid")
        if issued.account.revoked:
            return _refusal(401, "backend_parent_authority_invalid")
        token = secrets.token_urlsafe(48)
        delegation = Delegation(token, issued.account, now + DELEGATION_TTL)
        self.tokens[token] = delegation
        return httpx.Response(
            200,
            json={
                "schema_version": 2,
                "access_token": token,
                "token_type": "Bearer",
                "consumer_id": self.consumer_id,
                "consumer_policy_revision": issued.account.revision,
                "tenant_id": self.tenant_id,
                "region": self.region,
                "user_id": str(issued.account.user_id),
                "expires_at": _instant(delegation.expires_at),
            },
        )

    def _introspect(self, body: object) -> httpx.Response:
        if not isinstance(body, dict) or set(body) != {"access_token"}:
            return _refusal(422, "backend_session_request_invalid")
        token = body["access_token"]
        delegation = self.tokens.get(token) if isinstance(token, str) else None
        if delegation is None or delegation.account.revoked:
            return _refusal(401, "backend_parent_authority_invalid")
        if self.now() >= delegation.expires_at:
            return _refusal(401, "backend_delegation_expired")
        return httpx.Response(
            200,
            json={
                "schema_version": 2,
                "consumer_id": self.consumer_id,
                "consumer_policy_revision": delegation.account.revision,
                "tenant_id": self.tenant_id,
                "region": self.region,
                "user_id": str(delegation.account.user_id),
                "valid_until": _instant(delegation.expires_at),
            },
        )

    def _fault(self, fault: Fault) -> httpx.Response:
        if fault.error is not None:
            raise fault.error
        if fault.payload is not None:
            return httpx.Response(fault.status or 200, json=fault.payload)
        if fault.code is not None:
            return _refusal(fault.status or 400, fault.code, fault.retry_after)
        headers = {"Retry-After": str(fault.retry_after)} if fault.retry_after else None
        return httpx.Response(fault.status or 500, content=b"", headers=headers)
