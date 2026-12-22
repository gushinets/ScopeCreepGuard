"""Auth entry points without a database: validation, refusals and removed routes."""

import asyncio
import json

import httpx
import pytest
from pydantic import SecretStr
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
AUTH_PATHS = {"/api/auth/start", "/api/auth/callback", "/api/auth/me", "/api/auth/logout"}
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


def test_entry_validation_precedes_every_dependency():
    for body in (
        {"callbackUrl": "https://evil.test/portal-session/callback"},
        {"returnTo": "/", "redirectUri": "https://evil.test"},
        {"returnTo": "/", "state": "s" * 43},
    ):
        response = exercise("POST", "/api/auth/start", body=body)
        assert response.status_code == 400, body
        assert response.json() == {"error": "errors.requestBodyInvalid"}
        assert response.headers["cache-control"] == "no-store"
    for body in (
        {},
        {"code": "c" * 43},
        {"state": "s" * 43},
        {"code": 1, "state": "s" * 43},
        {"code": "c" * 43, "state": "s" * 43, "extra": 1},
    ):
        response = exercise("POST", "/api/auth/callback", body=body)
        assert response.status_code == 400, body
        assert response.json() == {"error": "errors.requestBodyInvalid"}
        assert response.headers["cache-control"] == "no-store"
    for raw in ("[]", '"text"', "null", "{", "1"):
        for path in ("/api/auth/start", "/api/auth/callback"):
            response = exercise("POST", path, content=raw, headers=JSON_HEADERS)
            assert response.status_code == 400, (path, raw)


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


@pytest.mark.parametrize("path", ["/api/auth/start", "/api/auth/callback", "/api/auth/logout"])
def test_auth_rejects_foreign_origins_before_parsing(path):
    response = exercise(
        "POST",
        path,
        content="{",
        headers={"origin": "null"},
        allowed_origins=("https://app.test",),
    )
    assert response.status_code == 403
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"error": "errors.requestFailed"}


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


def test_production_logout_cookie_is_secure():
    response = exercise("POST", "/api/auth/logout", production=True, auth_secret=SecretStr("x"))
    assert "Secure" in response.headers["set-cookie"]


def test_auth_schema_declares_only_portal_entry_points():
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
    codes = schema["components"]["schemas"]["ErrorCode"]["enum"]
    assert {"errors.portalLoginInvalid", "errors.portalUnavailable"} <= set(codes)
    auth = json.dumps({path: schema["paths"][path] for path in AUTH_PATHS})
    for word in ("password", "email", "secret", "token", "workspaceAccess", "callbackUrl"):
        assert word not in auth
