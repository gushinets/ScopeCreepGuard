"""Application fixture over the controlled Portal double, shared by HTTP tests.

The real PortalClient stays in the path: the double answers over an in-process
transport, so the service credential, the absent browser Origin and the exact
V2 field sets are exercised as they would be against a stand.
"""

import hashlib
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import httpx
from portal_double import (
    API_URL,
    AUTHORIZE_URL,
    CALLBACK_URL,
    CONSUMER_ID,
    REGION,
    SERVICE_KEY,
    TENANT_ID,
    PortalDouble,
)
from pydantic import SecretStr
from scope_guard_api.main import create_app
from sqlalchemy import text

from scope_guard.core.config import Settings

START = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self, value: float = START.timestamp()):
        self.value = value

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def portal_settings(url: str, **overrides) -> Settings:
    """Settings of one application whose Portal calls are answered by the double."""
    defaults = {
        "allowed_origins": ("https://app.test",),
        "portal_api_url": API_URL,
        "portal_authorize_url": AUTHORIZE_URL,
        "portal_callback_url": CALLBACK_URL,
        "portal_consumer_id": CONSUMER_ID,
        "portal_tenant_id": TENANT_ID,
        "portal_region": REGION,
        "portal_service_key": SecretStr(SERVICE_KEY),
    }
    return Settings(
        _env_file=None,
        database_url=SecretStr(url),
        auth_secret=SecretStr("synthetic-portal-session-test"),
        **(defaults | overrides),
    )


async def install_double(app, double: PortalDouble) -> None:
    """Answer this application's Portal calls from the double, never from a network."""
    await app.state.portal.aclose()
    app.state.portal = double.client()


async def sign_in(client, double: PortalDouble, account, return_to: str | None = None):
    """Play the browser step and redeem one attempt; a refusal fails the fixture."""
    started = await client.post(
        "/api/auth/start", json={} if return_to is None else {"returnTo": return_to}
    )
    assert started.status_code == 200, started.text
    code, state = double.authorize(started.json()["authorizeUrl"], account)
    response = await client.post("/api/auth/callback", json={"code": code, "state": state})
    assert response.status_code == 200, response.text
    return response


class Stand:
    def __init__(self, app, double: PortalDouble, clock: Clock, base_url: str):
        self.app, self.double, self.clock, self.base_url = app, double, clock, base_url

    async def scalar(self, statement: str, parameters: dict | None = None):
        async with self.app.state.database.new_uow() as work:
            return await work.session.scalar(text(statement), parameters or {})

    async def one(self, statement: str, parameters: dict | None = None):
        async with self.app.state.database.new_uow() as work:
            result = await work.session.execute(text(statement), parameters or {})
            return result.mappings().one_or_none()

    async def execute(self, statement: str, parameters: dict | None = None) -> None:
        async with self.app.state.database.new_uow() as work:
            await work.session.execute(text(statement), parameters or {})
            await work.commit()

    async def insert(self, statement: str, parameters: dict | None = None):
        async with self.app.state.database.new_uow() as work:
            value = await work.session.scalar(text(statement), parameters or {})
            await work.commit()
            return value

    def browser(self, **cookies) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(self.app), base_url=self.base_url, cookies=cookies
        )

    def browser_hash(self, client: httpx.AsyncClient) -> str:
        return hashlib.sha256(client.cookies["scg_browser"].encode()).hexdigest()

    async def start(self, client: httpx.AsyncClient, body: dict | None = None):
        response = await client.post("/api/auth/start", json={} if body is None else body)
        assert response.status_code == 200, response.text
        return response

    async def login(self, client: httpx.AsyncClient, account, return_to: str | None = None):
        started = await self.start(client, None if return_to is None else {"returnTo": return_to})
        code, state = self.double.authorize(started.json()["authorizeUrl"], account)
        return await client.post("/api/auth/callback", json={"code": code, "state": state})


@asynccontextmanager
async def portal_app(url: str, *, base_url: str = "http://test", **overrides):
    """One application over an owned database with the Portal double in its place."""
    clock = Clock()
    config = portal_settings(url, **overrides)
    double = PortalDouble(clock, service_key=config.portal_service_key.get_secret_value())
    app = create_app(config, clock=clock)
    await install_double(app, double)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url=base_url
        ) as client:
            yield Stand(app, double, clock, base_url), client
