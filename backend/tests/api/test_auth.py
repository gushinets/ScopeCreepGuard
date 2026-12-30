"""Auth entry points without a database: validation, refusals and removed routes."""

import asyncio
import json

import httpx
import pytest
from pydantic import SecretStr, ValidationError
from scope_guard_api import contracts
from scope_guard_api.contracts import AuthStartResponse
from scope_guard_api.main import create_app

from scope_guard.core.config import Settings

REMOVED = (
    "/api/auth/register",
    "/api/auth/login",
    "/api/auth/email/resend",
    "/api/auth/email/confirm",
    "/api/auth/password/request",
    "/api/auth/password/reset",
)
AUTH_PATHS = {
    "/api/auth/start",
    "/api/auth/callback",
    "/api/auth/me",
    "/api/auth/logout",
    "/api/auth/entry",
    "/api/auth/guest",
}
JSON_HEADERS = {"content-type": "application/json"}


def exercise(method, path, *, body=None, content=None, headers=None, **settings):
    async def run():
        app = create_app(Settings(_env_file=None, **settings))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://test"
        ) as client:
            return await client.request(method, path, json=body, content=content, headers=headers)

    return asyncio.run(run())


def test_removed_local_credential_routes_are_gone():
    for path in REMOVED:
        response = exercise("POST", path, body={"email": "a@b.test", "password": "12345678"})
        assert response.status_code == 404, path
    schema = create_app(Settings(_env_file=None)).openapi()
    assert {path for path in schema["paths"] if path.startswith("/api/auth")} == AUTH_PATHS


@pytest.fixture(params=[False, True], ids=["unconfigured", "configured"])
def entry_settings(request):
    return PORTAL if request.param else {}


def test_auth_entries_reject_invalid_request_bodies(entry_settings):
    for body in (
        {"callbackUrl": "https://evil.test/portal-session/callback"},
        {"returnTo": "/", "redirectUri": "https://evil.test"},
        {"returnTo": "/", "state": "s" * 43},
    ):
        response = exercise("POST", "/api/auth/start", body=body, **entry_settings)
        assert response.status_code == 400, body
        assert response.json() == {"error": "errors.requestBodyInvalid"}
        assert response.headers["cache-control"] == "no-store"
        assert "set-cookie" not in response.headers
    for body in (
        {},
        {"code": "c" * 43},
        {"state": "s" * 43},
        {"code": 1, "state": "s" * 43},
        {"code": "c" * 43, "state": "s" * 43, "extra": 1},
    ):
        response = exercise("POST", "/api/auth/callback", body=body, **entry_settings)
        assert response.status_code == 400, body
        assert response.json() == {"error": "errors.requestBodyInvalid"}
        assert response.headers["cache-control"] == "no-store"
        assert "set-cookie" not in response.headers
    for raw in ("[]", '"text"', "null", "{", "1"):
        for path in ("/api/auth/start", "/api/auth/callback"):
            response = exercise("POST", path, content=raw, headers=JSON_HEADERS, **entry_settings)
            assert response.status_code == 400, (path, raw)
            assert response.json() == {"error": "errors.requestBodyInvalid"}
            assert response.headers["cache-control"] == "no-store"
            assert "set-cookie" not in response.headers


@pytest.mark.parametrize("secret", [None, SecretStr("synthetic")])
def test_unconfigured_portal_fails_closed_without_a_session_cookie(secret):
    settings = {"database_url": None, "auth_secret": secret}
    start = exercise("POST", "/api/auth/start", body={}, **settings)
    assert start.status_code == 503
    assert start.json() == {"error": "errors.requestFailed"}
    assert start.headers["cache-control"] == "no-store"
    assert "set-cookie" not in start.headers
    callback = exercise(
        "POST", "/api/auth/callback", body={"code": "c" * 43, "state": "s" * 43}, **settings
    )
    assert callback.status_code == 503
    assert callback.json() == {"error": "errors.requestFailed"}
    assert callback.headers["cache-control"] == "no-store"
    assert "set-cookie" not in callback.headers
    me = exercise("GET", "/api/auth/me", headers={"cookie": "scg_session=" + "a" * 43}, **settings)
    assert me.status_code == 503
    assert me.json() == {"error": "errors.requestFailed"}
    assert me.headers["cache-control"] == "no-store"
    assert "set-cookie" not in me.headers


PORTAL = {
    "auth_secret": SecretStr("synthetic-browser-signing-secret"),
    "allowed_origins": ("https://app.test", "https://alias.test"),
    "portal_api_url": "https://portal.test",
    "portal_authorize_url": "https://portal.test/ru/backend/authorize",
    "portal_callback_url": "https://app.test/portal-session/callback",
    "portal_consumer_id": "scope-creep-guard",
    "portal_tenant_id": "anytoolai",
    "portal_region": "ru",
    "portal_service_key": SecretStr("synthetic"),
}


def test_start_moves_a_foreign_entry_origin_before_touching_the_service():
    # Without a database the service cannot create an attempt, so a 200 is the move itself.
    for value, expected in (
        ("/projects/1", "%2Fprojects%2F1"),
        ("https://evil.test/steal", "%2F"),
        (None, "%2F"),
    ):
        moved = exercise(
            "POST",
            "/api/auth/start",
            body={"returnTo": value},
            headers={"origin": "https://alias.test"},
            **PORTAL,
        )
        assert moved.status_code == 200, (value, moved.text)
        assert moved.json() == {"startUrl": f"https://app.test/login?returnTo={expected}"}
        assert moved.headers["cache-control"] == "no-store"
        assert moved.headers["referrer-policy"] == "no-referrer"
        assert set(moved.cookies) == {"scg_browser"}


def test_invalid_unicode_destination_falls_back_before_encoding_the_entry_url():
    moved = exercise(
        "POST",
        "/api/auth/start",
        content=r'{"returnTo":"/projects?name=\ud800"}',
        headers={"origin": "https://alias.test"},
        **PORTAL,
    )
    assert moved.status_code == 200
    assert moved.json() == {"startUrl": "https://app.test/login?returnTo=%2F"}


def test_start_response_requires_exactly_one_destination():
    entry = {"startUrl": "https://app.test/login?returnTo=%2F"}
    authorize = {"authorizeUrl": PORTAL["portal_authorize_url"]}
    for body in (entry, authorize):
        assert AuthStartResponse.model_validate(body).to_wire() == body
    for invalid in ({}, {"startUrl": None}, entry | authorize):
        with pytest.raises(ValidationError):
            AuthStartResponse.model_validate(invalid)


@pytest.mark.parametrize("path", ["/api/auth/start", "/api/auth/callback", "/api/auth/logout"])
def test_auth_rejects_foreign_origins_before_parsing(path, entry_settings):
    response = exercise(
        "POST",
        path,
        content="{",
        headers={"origin": "null"},
        **(entry_settings or {"allowed_origins": ("https://app.test",)}),
    )
    assert response.status_code == 403
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"error": "errors.requestFailed"}
    assert "set-cookie" not in response.headers


def test_logout_without_configuration_expires_the_cookie():
    response = exercise("POST", "/api/auth/logout")
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    cookie = response.headers["set-cookie"]
    for part in ("scg_session=", "Max-Age=0", "HttpOnly", "SameSite=lax", "Path=/"):
        assert part in cookie
    assert "Secure" not in cookie


def test_dev1061_c02_guest_does_not_accept_client_identity_or_mode():
    path = "/api/auth/guest"
    origin = ("origin", "https://app.test")
    for headers in ([("origin", "https://other.test")], [origin, origin]):
        response = exercise(
            "POST", path, content="{", headers=headers, guest_enabled=True, **PORTAL
        )
        assert response.status_code == 403
        assert response.json() == {"error": "errors.requestFailed"}
        assert "set-cookie" not in response.headers
    for content in ("[1]", "{", '{"ownerId":"A"}', '{"guestEnabled":true}', '{"limit":99}'):
        response = exercise(
            "POST", path, content=content, headers=[origin], guest_enabled=True, **PORTAL
        )
        assert response.status_code == 400
        assert response.json() == {"error": "errors.requestBodyInvalid"}
        assert "set-cookie" not in response.headers


def test_production_logout_cookie_is_secure():
    response = exercise("POST", "/api/auth/logout", production=True, auth_secret=SecretStr("x"))
    assert "Secure" in response.headers["set-cookie"]


def test_dev1061_a05_auth_schema_preserves_portal_and_describes_guest():
    schema = create_app(Settings(_env_file=None)).openapi()
    start = schema["paths"]["/api/auth/start"]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]
    assert set(start["properties"]) == {"returnTo"}
    assert start["properties"]["returnTo"]["maxLength"] == 512
    assert start["additionalProperties"] is False
    callback = schema["paths"]["/api/auth/callback"]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]
    assert callback["required"] == ["code", "state"]
    assert set(callback["properties"]) == {"code", "state"}
    assert callback["additionalProperties"] is False
    for name in ("code", "state"):
        assert callback["properties"][name]["pattern"] == "^[A-Za-z0-9_-]{43}$"
        assert callback["properties"][name]["writeOnly"] is True
    assert set(schema["components"]["schemas"]["UserResponse"]["properties"]) == {"id"}
    assert set(schema["paths"]["/api/auth/entry"]) == {"get"}
    assert set(schema["paths"]["/api/auth/guest"]) == {"post"}
    old = {"user": {"id": "c70ab2bb-2a7f-4baa-904a-a27a9bdaaff8"}}
    for payload in (old, {**old, "guest": True}):
        assert contracts.AuthResponse.model_validate(payload).to_wire() == payload
    codes = schema["components"]["schemas"]["ErrorCode"]["enum"]
    assert {"errors.portalLoginInvalid", "errors.portalUnavailable"} <= set(codes)
    auth = json.dumps({path: schema["paths"][path] for path in AUTH_PATHS})
    for word in ("password", "email", "secret", "token", "workspaceAccess", "callbackUrl"):
        assert word not in auth
