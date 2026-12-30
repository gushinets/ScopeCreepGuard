"""Application fixture over the controlled Portal double, shared by HTTP tests.

The real PortalClient stays in the path: the double answers over an in-process
transport, so the service credential, the absent browser Origin and the exact
V2 field sets are exercised as they would be against a stand.
"""

import hashlib
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import uuid4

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


async def start_guest(client):
    response = await client.post("/api/auth/guest", json={})
    assert response.status_code == 200, response.text
    assert response.json()["guest"] is True
    return response


async def saved_draft(client, card, request_text):
    project = await client.post("/api/v2/projects", json={**card, "operationId": str(uuid4())})
    assert project.status_code == 201, project.text
    project_id = project.json()["project"]["id"]
    row = (await client.get(f"/api/v2/projects/{project_id}/draft")).json()["draft"]
    saved = await client.put(
        f"/api/v2/drafts/{row['id']}",
        json={
            "expectedRevision": row["revision"],
            "operationId": str(uuid4()),
            "changes": {"requestText": request_text},
        },
    )
    assert saved.status_code == 200, saved.text
    return saved.json()["draft"]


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


def snapshot_body(user_id, *, policy=2, revision=7, now=START, empty=False):
    from datetime import timedelta

    return {
        "schema_version": 3,
        "consumer_id": CONSUMER_ID,
        "tenant_id": TENANT_ID,
        "region": REGION,
        "user_id": str(user_id),
        "consumer_policy_revision": policy,
        "access_revision": revision,
        "refresh_after": (now + timedelta(seconds=60)).isoformat(),
        "expires_at": (now + timedelta(seconds=240)).isoformat(),
        "grants": []
        if empty
        else [
            {
                "product_id": "scope_creep_guard",
                "valid_until": (now + timedelta(seconds=300)).isoformat(),
            }
        ],
        "allowances": []
        if empty
        else [
            {
                "allowance_id": "a11aaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                "product_id": "scope_creep_guard",
                "metric_key": "scope_creep_guard.checks",
                "unit": "check",
                "quantity": 1,
            }
        ],
    }


INVALIDATION_PATH = "/internal/v1/access-invalidations"
INBOUND = "synthetic-portal-to-scope-service-key"


def invalidation_body(user_id, revision=8):
    return {
        "schema_version": 1,
        "tenant_id": TENANT_ID,
        "region": REGION,
        "user_id": str(user_id),
        "access_revision": revision,
    }


@asynccontextmanager
async def paid_stand(url, *, paid=True, portal_user_id=None, policy=2):

    async with portal_app(
        url,
        workflow_v2=True,
        llm_workflow=True,
        openai_model="gpt-5.4-nano",
        llm_input_rate_bound=".000001",
        llm_output_rate_bound=".000002",
        portal_backend_service_key=SecretStr(INBOUND),
        portal_service_key=SecretStr(SERVICE_KEY + "-dev1062"),
        portal_backend_permissions="access:invalidate",
        portal_introspect_timeout=2,
    ) as (stand, client):
        stand.app.state.paid_metered_operations = frozenset({"check"} if paid else ())
        account = stand.double.account(portal_user_id, revision=policy)
        stand.snapshot = snapshot_body(account.user_id, policy=policy)
        stand.snapshot_requests = []
        stand.snapshot_handler = None
        original = stand.double.handle

        async def handle(request):
            if request.url.path.startswith("/internal/v1/access-snapshots/"):
                stand.snapshot_requests.append(request)
                if stand.snapshot_handler:
                    return await stand.snapshot_handler(request)
                return httpx.Response(200, json=stand.snapshot)
            return await original(request)

        stand.double.handle = handle
        await install_double(stand.app, stand.double)
        signed = await stand.login(client, account)
        assert signed.status_code == 200
        stand.account, stand.owner = account, signed.json()["user"]["id"]
        await prepare_analysis(stand, client)
        yield stand, client


async def prepare_analysis(stand, client):
    from uuid import uuid4

    from integration.test_portal_sessions import CARD

    project = await client.post("/api/v2/projects", json={**CARD, "operationId": str(uuid4())})
    assert project.status_code == 201
    project_id = project.json()["project"]["id"]
    draft = (await client.get(f"/api/v2/projects/{project_id}/draft")).json()["draft"]
    path = f"/api/v2/drafts/{draft['id']}"
    saved = await client.put(
        path,
        json={
            "operationId": str(uuid4()),
            "expectedRevision": draft["revision"],
            "changes": {"requestText": "Can you add two more pages?"},
        },
    )
    assert saved.status_code == 200
    stand.admit_path = path + "/analyses"
    stand.command = {
        "operationId": str(uuid4()),
        "expectedRevision": saved.json()["draft"]["revision"],
        "locale": "en",
    }
    stand.legacy_command = {
        **stand.command,
        "draftId": draft["id"],
        "projectId": project_id,
        "request": "Can you add two more pages?",
    }
