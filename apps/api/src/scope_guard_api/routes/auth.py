"""Portal-delegated entry, callback, session read and logout."""

import hmac
import re
from datetime import UTC, datetime
from email.utils import format_datetime
from math import ceil
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Request
from scope_guard.domain.auth.portal import (
    CALLBACK_PATH,
    MAX_DELEGATION_SECONDS,
    digest,
    local_destination,
)
from scope_guard.domain.auth.validation import AuthError
from scope_guard.services.activity.context import browser_key
from scope_guard.services.auth.ports import SESSION_COOKIE_NAME
from scope_guard.services.auth.use_cases import GUEST_SESSION_TOKEN, SessionOwner, has_session_token
from starlette.responses import JSONResponse

from scope_guard_api.client_source import client_source
from scope_guard_api.contracts import (
    AuthCallbackResponse,
    AuthEntryResponse,
    AuthLogoutResponse,
    AuthModeResponse,
    AuthResponse,
    AuthStartResponse,
    ErrorResponse,
)
from scope_guard_api.dependencies import AuthDependency, session_owner
from scope_guard_api.errors import ApiError, ErrorCode, read_json_object

router = APIRouter(
    prefix="/api/auth",
    tags=["auth"],
    responses={
        400: {"model": ErrorResponse},
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        503: {"model": ErrorResponse},
    },
)

NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
ENTRY_PATH = "/login"
LOGOUT_RETRY = "scg_logout_retry_"
LOGIN_ATTEMPT = "scg_login_attempt"
TARGET_HEADER = "X-SCG-Logout-Target"
TARGET_SCHEMA = {"type": "string", "pattern": "^[a-f0-9]{64}$"}
TARGET_RESPONSE = {"headers": {TARGET_HEADER: {"schema": TARGET_SCHEMA}}}
LOGOUT_PATH = "/api/auth/logout"
CODE_SCHEMA = {"type": "string", "pattern": "^[A-Za-z0-9_-]{43}$", "writeOnly": True}
START_REQUEST = {
    "requestBody": {
        "required": False,
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "properties": {"returnTo": {"type": "string", "maxLength": 512}},
                    "additionalProperties": False,
                }
            }
        },
    }
}
CALLBACK_REQUEST = {
    "requestBody": {
        "required": True,
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "required": ["code", "state"],
                    "properties": {"code": CODE_SCHEMA, "state": CODE_SCHEMA},
                    "additionalProperties": False,
                }
            }
        },
    }
}


def session_cookie(response: JSONResponse, request: Request, token: str, max_age: int) -> None:
    """Match the previous cookie serialization, including logout without Expires."""
    cookie = f"{SESSION_COOKIE_NAME}={token}; Path=/"
    if max_age:
        expires = datetime.fromtimestamp(request.app.state.clock() + max_age, UTC)
        cookie += "; Expires=" + format_datetime(expires, usegmt=True)
    cookie += f"; Max-Age={max_age}"
    if request.app.state.settings.production:
        cookie += "; Secure"
    cookie += "; HttpOnly; SameSite=lax"
    response.headers.append("set-cookie", cookie)


async def body(request: Request, allowed: set[str]) -> dict:
    value = {} if not await request.body() else await read_json_object(request)
    if set(value) - allowed:
        # A client may never supply its own callback address or extra parameters.
        raise ApiError(ErrorCode.request_body_invalid)
    return value


def refuse(error: ApiError) -> JSONResponse:
    """A malformed entry request is still an auth answer and is never cached."""
    return JSONResponse({"error": error.code.value}, error.status, headers=NO_STORE)


@router.get("/entry", response_model=AuthModeResponse)
async def entry(request: Request):
    return JSONResponse(
        {"guestEnabled": request.app.state.settings.guest_enabled}, headers=NO_STORE
    )


def entry_url(request: Request) -> str | None:
    callback = request.app.state.settings.portal_callback_url
    origin = request.headers.get("origin")
    if callback and origin and origin != callback.removesuffix(CALLBACK_PATH):
        return callback.removesuffix(CALLBACK_PATH) + ENTRY_PATH
    return None


@router.post(
    "/guest",
    response_model=AuthResponse | AuthEntryResponse,
    responses={200: TARGET_RESPONSE, 429: {"model": ErrorResponse}},
)
async def guest(request: Request, service: AuthDependency):
    try:
        await body(request, set())
    except ApiError as error:
        return refuse(error)
    settings = request.app.state.settings
    if not settings.guest_enabled:
        return refuse(ApiError(ErrorCode.guest_disabled, 403))
    if entry := entry_url(request):
        return JSONResponse({"startUrl": entry}, headers=NO_STORE)
    source = await client_source(request)
    source_key = hmac.digest(
        settings.auth_secret.get_secret_value().encode(), f"guest:{source}".encode(), "sha256"
    ).hex()
    current = request.cookies.get(SESSION_COOKIE_NAME)
    owner, token, expires_at = await service.start_guest(
        current, source_key, settings.guest_sessions_per_ip_hour
    )
    response = owner_response(owner)
    if token and expires_at is not None:
        now = datetime.fromtimestamp(request.app.state.clock(), UTC)
        session_cookie(response, request, token, max(1, int((expires_at - now).total_seconds())))
    selected = token or current
    if selected and has_session_token(selected):
        response.headers[TARGET_HEADER] = logout_target(selected)
    return response


@router.post("/start", response_model=AuthStartResponse, openapi_extra=START_REQUEST)
async def start(request: Request, service: AuthDependency):
    try:
        values = await body(request, {"returnTo"})
    except ApiError as error:
        return refuse(error)
    return_to = local_destination(values.get("returnTo"))
    if entry := entry_url(request):
        destination = quote(return_to, safe="")
        return JSONResponse({"startUrl": f"{entry}?returnTo={destination}"}, headers=NO_STORE)
    url, attempt_id = await service.start(browser_key.get(), return_to)
    response = JSONResponse({"authorizeUrl": url}, headers=NO_STORE)
    # Keep the attempt identity available even if the logout transaction cannot start.
    # It never authenticates a callback or replaces the browser binding.
    response.set_cookie(
        LOGIN_ATTEMPT,
        attempt_id.hex,
        path=LOGOUT_PATH,
        secure=request.app.state.settings.production,
        httponly=True,
        samesite="strict",
    )
    return response


@router.post(
    "/callback",
    response_model=AuthCallbackResponse,
    openapi_extra=CALLBACK_REQUEST,
    responses={200: TARGET_RESPONSE},
)
async def callback(request: Request, service: AuthDependency):
    try:
        values = await body(request, {"code", "state"})
    except ApiError as error:
        return refuse(error)
    code, state = values.get("code"), values.get("state")
    if not isinstance(code, str) or not isinstance(state, str):
        return refuse(ApiError(ErrorCode.request_body_invalid))
    user, token, expires_at, return_to = await service.callback(
        browser_key.get(), code, state, request.cookies.get(SESSION_COOKIE_NAME)
    )
    now = datetime.fromtimestamp(request.app.state.clock(), UTC)
    response = JSONResponse({"user": user, "returnTo": return_to}, headers=NO_STORE)
    session_cookie(response, request, token, max(1, int((expires_at - now).total_seconds())))
    response.headers[TARGET_HEADER] = logout_target(token)
    return response


def auth_failure(error: AuthError) -> JSONResponse:
    headers = dict(NO_STORE)
    if error.retry_after is not None:
        headers["Retry-After"] = str(error.retry_after)
    return JSONResponse({"error": ErrorCode(error.code).value}, error.status, headers=headers)


def owner_response(owner: SessionOwner) -> JSONResponse:
    return JSONResponse(
        {"user": {"id": owner["id"]}, **({"guest": True} if owner.get("guest") else {})},
        headers=NO_STORE,
    )


@router.get(
    "/me",
    response_model=AuthResponse,
    responses={200: TARGET_RESPONSE, 503: {"model": ErrorResponse, **TARGET_RESPONSE}},
)
async def me(request: Request, service: AuthDependency):
    token = request.cookies.get(SESSION_COOKIE_NAME)
    try:
        response = owner_response(await session_owner(request, service))
    except AuthError as error:
        if error.status != 503:
            raise
        response = auth_failure(error)
    # Even when Portal is unavailable the tab can identify which cookie to sign out.
    if token and has_session_token(token):
        response.headers[TARGET_HEADER] = logout_target(token)
    return response


def logout_target(token: str) -> str:
    """Public selector only. Neither the session nor its stored hash reaches JS."""
    return digest(digest(token))


def retry_signature(secret: bytes, reference: str) -> str:
    return hmac.digest(secret, f"logout:{reference}".encode(), "sha256").hex()


def retry_session(
    request: Request, secret: bytes, target: str
) -> tuple[str, str, UUID | None] | None:
    value = request.cookies.get(LOGOUT_RETRY + target, "")
    if not secret or not re.fullmatch(
        r"[a-f0-9]{64}\.[a-f0-9]{64}\.(?:[a-f0-9]{32})?\.[0-9]{1,12}\.[a-f0-9]{64}", value
    ):
        return None
    reference, signature = value.rsplit(".", 1)
    if not hmac.compare_digest(signature, retry_signature(secret, reference)):
        return None
    session_hash, browser, attempt, deadline = reference.split(".")
    if digest(session_hash) != target or int(deadline) <= request.app.state.clock():
        return None
    return session_hash, browser, UUID(hex=attempt) if attempt else None


def issue_logout_retry(
    response: JSONResponse, request: Request, secret: bytes, token: str, browser: str
) -> None:
    session_hash = digest(token)
    target = digest(session_hash)
    attempt = request.cookies.get(LOGIN_ATTEMPT, "")
    if not re.fullmatch(r"[a-f0-9]{32}", attempt):
        attempt = ""
    lifetime = (
        request.app.state.settings.guest_ttl_seconds
        if GUEST_SESSION_TOKEN.fullmatch(token)
        else MAX_DELEGATION_SECONDS
    )
    deadline = ceil(request.app.state.clock()) + lifetime
    reference = f"{session_hash}.{browser}.{attempt}.{deadline}"
    response.headers[TARGET_HEADER] = target
    response.set_cookie(
        LOGOUT_RETRY + target,
        f"{reference}.{retry_signature(secret, reference)}",
        max_age=lifetime,
        path=LOGOUT_PATH,
        secure=request.app.state.settings.production,
        httponly=True,
        samesite="strict",
    )


@router.post(
    "/logout",
    response_model=AuthLogoutResponse,
    responses={503: {"model": ErrorResponse, **TARGET_RESPONSE}},
    openapi_extra={
        "parameters": [
            {"in": "header", "name": TARGET_HEADER, "required": False, "schema": TARGET_SCHEMA}
        ]
    },
)
async def logout(request: Request, service: AuthDependency):
    settings = request.app.state.settings
    secret = settings.auth_secret.get_secret_value().encode() if settings.auth_secret else b""
    token = request.cookies.get(SESSION_COOKIE_NAME)
    target = request.headers.get(TARGET_HEADER)
    if target is None and not token:
        # A headerless retry is unambiguous only without a live session.
        pending = [
            key.removeprefix(LOGOUT_RETRY)
            for key in request.cookies
            if key.startswith(LOGOUT_RETRY)
        ]
        if len(pending) > 1:
            return refuse(ApiError(ErrorCode.request_body_invalid))
        target = next(iter(pending), None)
    if target is not None and (not token or target != logout_target(token)):
        # A different session may be active now. Only the matching HttpOnly
        # cookie authorizes revocation, never the selector alone.
        original = retry_session(request, secret, target)
        if original is None:
            return refuse(ApiError(ErrorCode.request_body_invalid))
        try:
            await service.retry_logout(*original)
        except Exception:
            return JSONResponse({"error": ErrorCode.request_failed.value}, 503, headers=NO_STORE)
        # A different cookie warrants a check, but only /me can identify its owner.
        check_session = has_session_token(token)
        response = JSONResponse({"ok": True, "checkSession": check_session}, headers=NO_STORE)
        response.delete_cookie(
            LOGOUT_RETRY + target,
            path=LOGOUT_PATH,
            secure=settings.production,
            httponly=True,
            samesite="strict",
        )
        return response
    browser = browser_key.get()
    try:
        await service.logout(token, browser)
    except Exception:
        response = JSONResponse({"error": ErrorCode.request_failed.value}, 503, headers=NO_STORE)
        if secret and browser and token and has_session_token(token):
            issue_logout_retry(response, request, secret, token, browser)
    else:
        response = JSONResponse({"ok": True}, headers=NO_STORE)
    session_cookie(response, request, "", 0)
    return response
