"""Two Portal-delegated owners from sign-in to Change Order PDF on disposable PostgreSQL."""

import asyncio
import json
import threading
from io import BytesIO
from uuid import UUID, uuid4

import httpx
import pytest
from integration.support import prepare_alembic
from integration.test_llm_api import LEGACY, legacy_command, legacy_fields
from integration.test_llm_api import llm_http as llm_http
from integration.test_llm_pipeline import PROSE, REQUESTS, output, provider_response
from portal_stand import portal_app, saved_draft, start_guest
from portal_stand_server import Handler, Stand, StandServer, control
from pydantic import SecretStr
from pypdf import PdfReader
from scope_guard_api.main import create_app
from sqlalchemy import text

from scope_guard.core.config import Settings
from scope_guard.database.repositories.llm import LlmSQLStore
from scope_guard.database.repositories.workflow import WorkflowUnitOfWork
from scope_guard.integrations.llm.gateway import ProviderGateway
from scope_guard.integrations.llm.litellm_adapter import LiteLLMResponsesAdapter
from scope_guard.integrations.llm.stages import StructuredStageRunner
from scope_guard.integrations.storage.filesystem import FilesystemObjectStorage
from scope_guard.services.documents.export_worker import ExportWorker
from scope_guard.services.documents.rendering import DocumentRendering
from scope_guard.services.llm.worker import LlmWorker

pytestmark = pytest.mark.integration


def test_dev1062_e10_never_reuse_previous_allowance(disposable_url):
    from portal_stand import paid_stand

    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with paid_stand(disposable_url) as (stand, client):
            assert (await client.post(stand.admit_path, json=stand.command)).status_code == 202

            async def fail(_):
                return httpx.Response(403)

            stand.snapshot_handler = fail
            for advance in (1, 59, 181):
                stand.clock.advance(advance)
                before = len(stand.snapshot_requests)
                response = await client.post(
                    stand.admit_path, json=stand.command | {"operationId": str(uuid4())}
                )
                assert response.status_code == 503
                assert len(stand.snapshot_requests) == before + 1
            assert await stand.scalar("SELECT count(*) FROM llm_operations") == 1

    asyncio.run(exercise())


@pytest.mark.parametrize("status", [401, 403, 404, 422, 429, 503, "timeout", "malformed"])
def test_dev1062_b04_d03_snapshot_failure_keeps_session(disposable_url, status):
    from portal_stand import paid_stand, snapshot_body

    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with paid_stand(disposable_url) as (stand, client):
            for revision in (0, 8):
                stand.snapshot = snapshot_body(stand.account.user_id, revision=revision, empty=True)
                empty = await client.post(stand.admit_path, json=stand.command)
                assert empty.status_code == 403
                assert empty.json()["error"] == "errors.paidAccessRequired"
                assert (
                    await stand.scalar("SELECT max_access_revision FROM portal_access_revisions")
                    == revision
                )
                assert await stand.scalar("SELECT count(*) FROM llm_operations") == 0
                assert await stand.scalar("SELECT count(*) FROM analysis_runs") == 0

            accepted = 0
            if status != "malformed":
                stand.snapshot = snapshot_body(stand.account.user_id, revision=9)
                assert (await client.post(stand.admit_path, json=stand.command)).status_code == 202
                accepted = 1

            async def answer(_):
                if status == "timeout":
                    raise httpx.ReadTimeout("synthetic")
                if status == "malformed":
                    return httpx.Response(200, content=b"{")
                return httpx.Response(status)

            stand.snapshot_handler = answer
            count = len(stand.snapshot_requests)
            retry = stand.command | {"operationId": str(uuid4())}
            failed = await client.post(stand.admit_path, json=retry)
            assert failed.status_code == 503 and failed.json() != empty.json()
            assert failed.json()["error"] == "errors.paidAccessUnavailable"
            if isinstance(status, int) and status < 429:
                assert len(stand.snapshot_requests) == count + 1
            stand.snapshot_handler = None
            stand.snapshot = snapshot_body(stand.account.user_id, revision=10)
            if status == "malformed":
                await stand.execute("ALTER TABLE portal_access_revisions RENAME TO offline")
                try:
                    offline = await client.post(stand.admit_path, json=retry)
                    assert offline.status_code == 503 and offline.json() == failed.json()
                finally:
                    await stand.execute("ALTER TABLE offline RENAME TO portal_access_revisions")
            assert (await client.get("/api/auth/me")).status_code == 200
            assert await stand.scalar("SELECT count(*) FROM llm_operations") == accepted
            assert await stand.scalar("SELECT count(*) FROM analysis_runs") == accepted
            assert await stand.scalar("SELECT count(*) FROM provider_calls") == 0
            assert (await client.post(stand.admit_path, json=retry)).status_code == 202

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "race", ["empty", "empty_expired", "invalidate", "logout", "switch", "reopen"]
)
def test_dev1062_e01_e03_e07_late_read(disposable_url, race):
    from portal_stand import (
        INBOUND,
        INVALIDATION_PATH,
        invalidation_body,
        paid_stand,
        snapshot_body,
    )

    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with paid_stand(disposable_url) as (stand, client):
            arrived, release = asyncio.Event(), asyncio.Event()

            async def handler(_):
                if len(stand.snapshot_requests) == 1:
                    arrived.set()
                    await release.wait()
                    return httpx.Response(200, json=stand.snapshot)
                if race == "empty_expired":
                    stand.clock.advance(1)
                return httpx.Response(
                    200, json=snapshot_body(stand.account.user_id, revision=8, empty=True)
                )

            stand.snapshot_handler = handler
            async with asyncio.timeout(5):
                late = asyncio.create_task(client.post(stand.admit_path, json=stand.command))
                try:
                    await arrived.wait()
                    if race in ("empty", "empty_expired"):
                        async with stand.browser() as other:
                            assert (await stand.login(other, stand.account)).status_code == 200
                            if race == "empty_expired":
                                from scope_guard.domain.auth.portal import digest

                                await stand.execute(
                                    "UPDATE portal_sessions "
                                    "SET expires_at=created_at+interval '1 second' "
                                    "WHERE session_hash=:hash",
                                    {"hash": digest(other.cookies["scg_session"])},
                                )

                            denied = await other.post(
                                stand.admit_path,
                                json=stand.command | {"operationId": str(uuid4())},
                            )
                            assert denied.status_code == (403 if race == "empty" else 401)
                            assert (
                                await stand.scalar(
                                    "SELECT count(*) FROM portal_access_revisions "
                                    "WHERE max_access_revision=8 AND observed_access_revision=8 "
                                    "AND observed_policy_revision=2 AND evidence IS NOT NULL"
                                )
                                == 1
                            )
                    elif race == "invalidate":
                        response = await client.post(
                            INVALIDATION_PATH,
                            json=invalidation_body(stand.account.user_id),
                            headers={"Authorization": f"Bearer {INBOUND}"},
                        )
                        assert response.status_code == 204 and not response.content
                        assert (
                            await stand.scalar(
                                "SELECT max_access_revision FROM portal_access_revisions"
                            )
                            == 8
                        )
                    elif race == "logout":
                        assert (await client.post("/api/auth/logout")).status_code == 200
                    else:
                        previous = client.cookies["scg_session"]
                        account = stand.double.account() if race == "switch" else stand.account
                        assert (await stand.login(client, account)).status_code == 200
                        replacement = client.cookies["scg_session"]
                        assert replacement != previous
                finally:
                    release.set()
                refused = await late
            expected = 503 if race in ("empty", "empty_expired", "invalidate") else 401
            assert refused.status_code == expected
            assert "set-cookie" not in refused.headers
            if race in ("switch", "reopen"):
                assert client.cookies["scg_session"] == replacement
            assert await stand.scalar("SELECT count(*) FROM llm_operations") == 0
            assert await stand.scalar("SELECT count(*) FROM analysis_runs") == 0
            if race == "switch":
                for path in (
                    stand.admit_path.rsplit("/", 1)[0],
                    f"/api/v2/projects/{stand.legacy_command['projectId']}/history",
                ):
                    assert (await client.get(path)).status_code == 404
                    stale = await client.get(path, headers={"X-SCG-Owner": stand.owner})
                    assert stale.status_code == 401
                assert len(stand.snapshot_requests) == 1
            if race in ("switch", "reopen", "logout"):
                if race == "switch":
                    from portal_stand import prepare_analysis

                    await prepare_analysis(stand, client)
                    stand.snapshot = snapshot_body(
                        account.user_id, policy=1, revision=0, empty=True
                    )
                stand.snapshot_handler = None
                fresh = await client.post(
                    stand.admit_path, json=stand.command | {"operationId": str(uuid4())}
                )
                assert fresh.status_code == {"switch": 403, "reopen": 202, "logout": 401}[race]
                if race != "logout":
                    assert len(stand.snapshot_requests) == 2
                    assert stand.snapshot_requests[-1].url.path.endswith(str(account.user_id))
            portal_user = stand.account.user_id
        if race in ("empty", "empty_expired", "invalidate"):
            async with paid_stand(disposable_url, portal_user_id=portal_user) as (
                restarted,
                browser,
            ):
                assert (
                    await browser.post(restarted.admit_path, json=restarted.command)
                ).status_code == 503

    asyncio.run(exercise())


SERVICE_KEY = "journey-synthetic-portal-service-key"
CONSUMER_ID = "scope-creep-guard"
TENANT_ID = "anytoolai"
REGION = "ru"
AUTHORIZE_URL = "https://portal.test/ru/backend/authorize"
CALLBACK_URL = "https://app.test/portal-session/callback"
REPLY = "Regenerated reply: a separate estimate and approval are required."
CARD = {
    "name": "Journey website",
    "clientName": "Client",
    "clientEmail": "client@example.test",
    "industry": "Development",
    "scope": "Arrow and email alerts are excluded.",
    "startDate": "2026-10-01",
    "endDate": "2026-12-01",
    "pricingModel": "hourly",
    "currency": "USD",
    "hourlyRate": "30.00",
    "fixedPrice": None,
}


class PortalStand:
    """One controlled HTTP stand; its issued delegations survive a restart."""

    def __init__(self):
        self.state = Stand(
            service_key=SERVICE_KEY,
            consumer_id=CONSUMER_ID,
            tenant_id=TENANT_ID,
            region=REGION,
            authorize_url=AUTHORIZE_URL,
        )
        self.server = None
        self.thread = None
        self.port = 0
        self.start()

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        self.server = StandServer(("127.0.0.1", self.port), Handler)
        self.server.stand = self.state
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=10)
        self.server = None

    def call(self, path: str, body: dict | None = None) -> dict:
        answer = control("127.0.0.1", self.port, path, None if body is None else json.dumps(body))
        assert answer["status"] == 200, answer
        return answer["body"]


def settings(
    url: str, origin: str, *, workflow_v2: bool = True, llm_workflow: bool = True, **extra
):
    """One application whose Portal calls reach the stand over real HTTP."""
    return Settings(
        _env_file=None,
        database_url=SecretStr(url),
        auth_secret=SecretStr("portal-journey-secret-at-least-32-characters"),
        allowed_origins=("https://app.test",),
        workflow_v2=workflow_v2,
        llm_workflow=llm_workflow,
        openai_api_key=SecretStr("synthetic"),
        openai_model="gpt-5.4-nano",
        llm_input_rate_bound=".000001",
        llm_output_rate_bound=".000002",
        portal_api_url=origin,
        portal_authorize_url=AUTHORIZE_URL,
        portal_callback_url=CALLBACK_URL,
        portal_consumer_id=CONSUMER_ID,
        portal_tenant_id=TENANT_ID,
        portal_region=REGION,
        portal_service_key=SecretStr(SERVICE_KEY),
        **extra,
    )


async def sign_in(stand: PortalStand, client, account, return_to=None) -> str:
    """Play the browser step of one owner and redeem its attempt."""
    started = await client.post(
        "/api/auth/start", json={} if return_to is None else {"returnTo": return_to}
    )
    assert started.status_code == 200, started.text
    assert SERVICE_KEY not in started.text
    issued = stand.call(
        "/__stand/authorize",
        {"authorizeUrl": started.json()["authorizeUrl"], "userId": account["userId"]},
    )
    entered = await client.post(
        "/api/auth/callback", json={"code": issued["code"], "state": issued["state"]}
    )
    assert entered.status_code == 200, entered.text
    assert entered.json()["returnTo"] == (return_to or "/")
    return entered.json()["user"]["id"]


async def journey(
    stand: PortalStand, url: str, root, guest_pair: tuple[bool, bool] | None = None
) -> None:
    wire: list[dict] = []

    def provider(request: httpx.Request) -> httpx.Response:
        """Deterministic provider answers behind the real gateway and stage runner."""
        body = json.loads(request.content)
        wire.append(body)
        stage = body["text"]["format"]["name"]
        facts = json.loads(next(m["content"] for m in body["input"] if m["role"] == "user"))
        facts = facts.get("source", facts)
        value = output(stage, "en", facts["selection"]["selectedLanguage"])
        if stage == "reply_v1":
            value["text"] = REPLY
        if (
            stage == "change_order_v1"
            and "labels" not in body["text"]["format"]["schema"]["properties"]
        ):
            value.pop("labels", None)
        return httpx.Response(200, json=provider_response(value, len(wire), True))

    app = create_app(
        settings(
            url,
            stand.origin,
            **({"guest_enabled": True} if guest_pair else {}),
        )
    )
    app.state.export_storage = FilesystemObjectStorage(root)
    async with app.router.lifespan_context(app):
        database = app.state.database

        def factory():
            return WorkflowUnitOfWork(database.new_uow())

        store = LlmSQLStore(database.new_uow)
        adapter = LiteLLMResponsesAdapter("synthetic", transport=httpx.MockTransport(provider))
        worker = LlmWorker(
            factory, store, StructuredStageRunner(ProviderGateway(store, adapter), store)
        )
        exporter = ExportWorker(
            factory,
            app.state.export_storage,
            DocumentRendering(app.state.technical_operations),
        )

        async def scalar(statement, parameters=None):
            async with database.new_uow() as work:
                return await work.session.scalar(text(statement), parameters or {})

        async def operate(client, path, body):
            admitted = await client.post(path, json=body)
            assert admitted.status_code == 202, admitted.text
            pending = admitted.json()
            assert await worker.process_one()
            status = await client.get(pending["statusUrl"])
            assert status.status_code == 200, status.text
            payload = status.json()
            assert payload["status"] == "succeeded", payload["error"]
            return pending["operationId"], payload["result"]

        def operation(revision, **extra):
            return {"operationId": str(uuid4()), "expectedRevision": revision, **extra}

        async with (
            httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as alice,
            httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as bob,
        ):
            account_a = stand.call("/__stand/account", {})
            owner_a = (
                (await start_guest(alice)).json()["user"]["id"]
                if guest_pair and guest_pair[0]
                else await sign_in(stand, alice, account_a, "/projects")
            )
            account_b = stand.call("/__stand/account", {})
            owner_b = (
                (await start_guest(bob)).json()["user"]["id"]
                if guest_pair and guest_pair[1]
                else await sign_in(stand, bob, account_b)
            )
            assert owner_a != owner_b
            assert await scalar("SELECT count(*) FROM users") == 2
            assert await scalar("SELECT count(*) FROM profiles") == 2
            assert await scalar("SELECT count(*) FROM portal_sessions") == (
                2 - sum(guest_pair or ())
            )

            # Owner A: profile, project, draft and the request under review.
            created = await alice.post(
                "/api/v2/projects", json={**CARD, "operationId": str(uuid4())}
            )
            assert created.status_code == 201, created.text
            project = created.json()["project"]
            draft = (await alice.get(f"/api/v2/projects/{project['id']}/draft")).json()["draft"]
            saved = await alice.put(
                f"/api/v2/drafts/{draft['id']}",
                json=operation(draft["revision"], changes={"requestText": REQUESTS["en"]}),
            )
            assert saved.status_code == 200, saved.text
            draft = saved.json()["draft"]
            assert draft["requestText"] == REQUESTS["en"]

            # Analysis through the durable LLM workflow.
            check_command = operation(draft["revision"], locale="en")
            check_id, checked = await operate(
                alice,
                f"/api/v2/drafts/{draft['id']}/analyses",
                check_command,
            )
            run = checked["analysisRun"]
            assert checked["applied"] is True
            assert run["status"] == "succeeded"
            assert run["requestText"] == REQUESTS["en"]
            assert run["resultSnapshot"]["verdict"] == "out_of_scope"
            draft = checked["draft"]
            if guest_pair and guest_pair[0]:
                assert (await alice.get("/api/auth/me")).json() == {
                    "user": {"id": owner_a},
                    "guest": True,
                }
                assert (
                    await scalar("SELECT count(*) FROM llm_operations WHERE kind<>'diagnostic'")
                    == 1
                )
            assert draft["analysisIsStale"] is False
            assert draft["lastAnalysisRunId"] == run["id"]
            assert draft["draftDocument"]["changeOrder"] is None
            assert set(draft["draftDocument"]["reply"]["generated"]) == {"warm", "neutral", "firm"}
            assert draft["draftDocument"]["reply"]["text"] == PROSE["en"]

            # Reply.
            if not (guest_pair and guest_pair[0]):
                _, regenerated = await operate(
                    alice, f"/api/v2/drafts/{draft['id']}/regenerate", operation(draft["revision"])
                )
                draft = regenerated["draft"]
                reply = draft["draftDocument"]["reply"]
                assert reply["text"] == REPLY
                assert reply["generated"][reply["tone"]] == REPLY

            # Change Order.
            _, prepared = await operate(
                alice, f"/api/v2/drafts/{draft['id']}/agreement", operation(draft["revision"])
            )
            draft = prepared["draft"]
            order = draft["draftDocument"]["changeOrder"]
            assert order["description"] == PROSE["en"]
            assert order["additionalCost"] == "240.00"
            assert order["currency"] == "USD"
            assert order["estimatedHours"] == "8.00"
            assert draft["draftDocument"]["estimate"]["estimateValid"] is True

            # History entry of the reviewed draft.
            completed = await alice.post(
                f"/api/v2/drafts/{draft['id']}/history", json=operation(draft["revision"])
            )
            assert completed.status_code == 200, completed.text
            entry = completed.json()["entry"]
            assert entry["sourceKind"] == "explicit"
            assert entry["analysisRunId"] == run["id"]
            assert entry["verdict"] == "out_of_scope"
            assert entry["checkSnapshot"]["requestText"] == REQUESTS["en"]
            histories = (await alice.get(f"/api/v2/projects/{project['id']}/history")).json()[
                "entries"
            ]
            assert len(histories) == 2
            assert {item["id"] for item in histories} == {
                entry["id"],
                checked["historyEntryId"],
            }

            finalized = await alice.post(
                f"/api/v2/history/{entry['id']}/change-orders",
                json={"operationId": str(uuid4())},
            )
            assert finalized.status_code == 200, finalized.text
            change_order = finalized.json()["changeOrder"]
            assert change_order["status"] == "finalized"
            assert change_order["historyEntryId"] == entry["id"]
            listed = (await alice.get(f"/api/v2/history/{entry['id']}/change-orders")).json()
            assert [item["id"] for item in listed["changeOrders"]] == [change_order["id"]]

            # PDF export through the export worker and the real renderer.
            requested = await alice.post(
                f"/api/v2/change-orders/{change_order['id']}/exports",
                json={"operationId": str(uuid4())},
            )
            assert requested.status_code == 202, requested.text
            export = requested.json()["export"]
            assert export["status"] == "pending"
            assert await exporter.process_one()
            ready = (await alice.get(f"/api/v2/exports/{export['id']}")).json()["export"]
            assert ready["status"] == "ready"
            assert ready["mimeType"] == "application/pdf"
            pdf = await alice.get(f"/api/v2/exports/{export['id']}/download")
            assert pdf.status_code == 200
            assert pdf.headers["content-type"] == "application/pdf"
            assert pdf.headers["content-disposition"] == (
                f'attachment; filename="change-order-{export["id"]}.pdf"'
            )
            assert pdf.headers["cache-control"] == "private, no-store"
            assert pdf.content.startswith(b"%PDF-")
            assert ready["sizeBytes"] == len(pdf.content)
            rendered = " ".join(
                " ".join(page.extract_text().split())
                for page in PdfReader(BytesIO(pdf.content)).pages
            )
            assert "outside the agreed scope" in rendered

            # Owner B cannot read, change, repeat or download anything of A by direct ID.
            revision = draft["revision"]
            counts = {
                table: await scalar(f"SELECT count(*) FROM {table}")
                for table in ("projects", "llm_operations", "analysis_runs", "document_exports")
            }
            calls_before = len(wire)
            foreign = (
                ("GET", f"/api/v2/projects/{project['id']}", None),
                ("GET", f"/api/v2/projects/{project['id']}/draft", None),
                ("GET", f"/api/v2/projects/{project['id']}/history", None),
                ("GET", f"/api/v2/drafts/{draft['id']}", None),
                (
                    "PUT",
                    f"/api/v2/drafts/{draft['id']}",
                    operation(revision, changes={"requestText": "Foreign edit"}),
                ),
                (
                    "POST",
                    f"/api/v2/drafts/{draft['id']}/analyses",
                    operation(revision, locale="en"),
                ),
                ("POST", f"/api/v2/drafts/{draft['id']}/regenerate", operation(revision)),
                ("POST", f"/api/v2/drafts/{draft['id']}/agreement", operation(revision)),
                ("POST", f"/api/v2/drafts/{draft['id']}/history", operation(revision)),
                ("GET", f"/api/v2/analyses/{run['id']}", None),
                ("POST", f"/api/v2/analyses/{run['id']}/apply", None),
                ("GET", f"/api/v2/history/{entry['id']}", None),
                ("GET", f"/api/v2/history/{entry['id']}/change-orders", None),
                (
                    "POST",
                    f"/api/v2/history/{entry['id']}/change-orders",
                    {"operationId": str(uuid4())},
                ),
                ("GET", f"/api/v2/change-orders/{change_order['id']}", None),
                ("GET", f"/api/v2/change-orders/{change_order['id']}/exports", None),
                (
                    "POST",
                    f"/api/v2/change-orders/{change_order['id']}/exports",
                    {"operationId": str(uuid4())},
                ),
                ("GET", f"/api/v2/exports/{export['id']}", None),
                ("GET", f"/api/v2/exports/{export['id']}/download", None),
                ("GET", f"/api/v2/llm-operations/{check_id}", None),
            )
            for method, path, body in foreign:
                refused = await bob.request(method, path, json=body)
                assert refused.status_code == 404, (method, path, refused.status_code, refused.text)
            assert (await bob.get("/api/v2/projects")).json() == {"projects": []}
            assert (await bob.get("/api/v2/drafts")).json() == {
                "drafts": [],
                "total": 0,
                "hasDrafts": False,
            }
            assert (await alice.get(f"/api/v2/drafts/{draft['id']}")).json()["draft"][
                "revision"
            ] == revision
            for table, before in counts.items():
                assert await scalar(f"SELECT count(*) FROM {table}") == before, table
            assert len(wire) == calls_before
            if guest_pair:
                for method, path, body in (
                    ("GET", f"/api/v2/drafts/{draft['id']}/revisions", None),
                    ("GET", f"/api/v2/drafts/{draft['id']}/export.csv", None),
                    (
                        "PATCH",
                        f"/api/v2/projects/{project['id']}",
                        operation(revision, **(CARD | {"name": "Foreign edit"})),
                    ),
                    (
                        "POST",
                        f"/api/v2/drafts/{draft['id']}/revisions/1/restore",
                        operation(revision),
                    ),
                    ("POST", f"/api/v2/drafts/{draft['id']}/analyses", check_command),
                    (
                        "POST",
                        f"/api/v2/exports/{export['id']}/retry",
                        {"operationId": str(uuid4())},
                    ),
                ):
                    refused = await bob.request(method, path, json=body)
                    assert refused.status_code == 404, (path, refused.text)
                assert (
                    await alice.get(f"/api/v2/drafts/{draft['id']}/export.csv")
                ).status_code == 200
                for method, path, body in (
                    ("GET", "/api/v2/profile", None),
                    ("POST", "/api/v2/projects", {**CARD, "operationId": str(uuid4())}),
                ):
                    refused = await bob.request(
                        method, path, json=body, headers={"X-SCG-Owner": owner_a}
                    )
                    assert refused.status_code == 401
                    assert refused.json() == {"error": "errors.authRequired"}
                assert await scalar("SELECT count(*) FROM projects") == 1
                assert (
                    await scalar("SELECT count(*) FROM llm_operations") == counts["llm_operations"]
                )
                assert len(wire) == calls_before
                assert (await alice.get(f"/api/v2/drafts/{draft['id']}")).json()["draft"][
                    "revision"
                ] == revision
                assert (
                    await alice.get(f"/api/v2/drafts/{draft['id']}/revisions")
                ).status_code == 200
                for browser, owner in ((alice, owner_a), (bob, owner_b)):
                    profile = await browser.get("/api/v2/profile")
                    assert profile.status_code == 200
                    assert profile.json()["profile"]["id"] == str(
                        await scalar("SELECT id FROM profiles WHERE user_id=:id", {"id": owner})
                    )
                    assert (await browser.get("/api/v2/projects?archived=true")).json() == {
                        "projects": []
                    }

            # Owner B has its own project and draft.
            b_created = await bob.post(
                "/api/v2/projects",
                json={**CARD, "operationId": str(uuid4()), "name": "Second owner"},
            )
            assert b_created.status_code == 201, b_created.text
            b_project = b_created.json()["project"]
            b_draft = (await bob.get(f"/api/v2/projects/{b_project['id']}/draft")).json()["draft"]
            b_saved = await bob.put(
                f"/api/v2/drafts/{b_draft['id']}",
                json=operation(b_draft["revision"], changes={"requestText": REQUESTS["en"]}),
            )
            assert b_saved.status_code == 200, b_saved.text
            b_draft = b_saved.json()["draft"]
            assert [
                item["id"] for item in (await bob.get("/api/v2/projects")).json()["projects"]
            ] == [b_project["id"]]

            if guest_pair:
                for browser, own, other in ((alice, project, b_project), (bob, b_project, project)):
                    collection = (await browser.get("/api/v2/drafts")).json()
                    assert [row["projectId"] for row in collection["drafts"]] == [own["id"]]
                    csv = await browser.get("/api/v2/drafts/export.csv")
                    assert csv.status_code == 200
                    assert own["name"] in csv.text and other["name"] not in csv.text
                await adapter.close()
                return

            # Owner A returns from another device and signs in again without duplicates.
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app), base_url="http://test"
            ) as device:
                assert await sign_in(stand, device, account_a, "/projects") == owner_a
                assert [
                    item["id"] for item in (await device.get("/api/v2/projects")).json()["projects"]
                ] == [project["id"]]
                again = await device.get(f"/api/v2/exports/{export['id']}/download")
                assert again.status_code == 200 and again.content == pdf.content
                assert await scalar("SELECT count(*) FROM users") == 2
                assert await scalar("SELECT count(*) FROM profiles") == 2
                assert await scalar("SELECT count(*) FROM portal_sessions") == 3

                assert await sign_in(stand, device, account_a) == owner_a
                assert await scalar("SELECT count(*) FROM users") == 2
                assert await scalar("SELECT count(*) FROM profiles") == 2
                assert await scalar("SELECT count(*) FROM portal_sessions") == 3

                # Logout ends this browser session only.
                token = device.cookies["scg_session"]
                logout = await device.post("/api/auth/logout")
                assert logout.status_code == 200 and logout.json() == {"ok": True}
                closed = await device.get(
                    "/api/auth/me", headers={"cookie": "scg_session=" + token}
                )
                assert closed.status_code == 401
                assert closed.json() == {"error": "errors.authRequired"}
                assert (await device.get("/api/v2/projects")).status_code == 401
                assert (await alice.get("/api/auth/me")).status_code == 200
                assert (await bob.get("/api/auth/me")).status_code == 200
                assert await scalar("SELECT count(*) FROM portal_sessions") == 2

            # A revoked parent closes A's sessions and leaves B signed in.
            stand.call("/__stand/revoke", {"userId": account_a["userId"]})
            revoked = await alice.get("/api/auth/me")
            assert revoked.status_code == 401
            assert revoked.json() == {"error": "errors.authRequired"}
            assert (await alice.get("/api/v2/projects")).status_code == 401
            assert (
                await scalar(
                    "SELECT count(*) FROM portal_sessions WHERE user_id = :owner",
                    {"owner": UUID(owner_a)},
                )
                == 0
            )
            assert (await bob.get("/api/auth/me")).status_code == 200
            stand.call("/__stand/restore", {"userId": account_a["userId"]})
            assert await sign_in(stand, alice, account_a) == owner_a
            assert (await alice.get(f"/api/v2/drafts/{draft['id']}")).status_code == 200
            assert await scalar("SELECT count(*) FROM users") == 2
            assert await scalar("SELECT count(*) FROM profiles") == 2

            # A missing Portal fails closed and starts no operation.
            stand.stop()
            unavailable = await bob.get("/api/auth/me")
            assert unavailable.status_code == 503
            assert unavailable.json() == {"error": "errors.portalUnavailable"}
            assert unavailable.headers["cache-control"] == "no-store"
            projects_before = await scalar("SELECT count(*) FROM projects")
            operations_before = await scalar("SELECT count(*) FROM llm_operations")
            blocked = await bob.post(
                "/api/v2/projects",
                json={**CARD, "operationId": str(uuid4()), "name": "Blocked"},
            )
            assert blocked.status_code == 503
            assert blocked.json() == {"error": "errors.portalUnavailable"}
            refused = await bob.post(
                f"/api/v2/drafts/{b_draft['id']}/analyses",
                json=operation(b_draft["revision"], locale="en"),
            )
            assert refused.status_code == 503
            assert refused.json() == {"error": "errors.portalUnavailable"}
            assert await scalar("SELECT count(*) FROM projects") == projects_before
            assert await scalar("SELECT count(*) FROM llm_operations") == operations_before
            assert (
                await scalar(
                    "SELECT count(*) FROM portal_sessions WHERE user_id = :owner",
                    {"owner": UUID(owner_b)},
                )
                == 1
            )
            assert len(wire) == calls_before

            # The recoverable session survives the dependency failure.
            stand.start()
            assert (await bob.get("/api/auth/me")).status_code == 200
            _, b_checked = await operate(
                bob,
                f"/api/v2/drafts/{b_draft['id']}/analyses",
                operation(b_draft["revision"], locale="en"),
            )
            assert b_checked["applied"] is True
            assert b_checked["analysisRun"]["projectId"] == b_project["id"]
            b_histories = (await bob.get(f"/api/v2/projects/{b_project['id']}/history")).json()[
                "entries"
            ]
            assert [item["id"] for item in b_histories] == [b_checked["historyEntryId"]]
            assert len(wire) == calls_before + 2

            # WorkflowBoundary modes of this revision.
            for path, method in (
                ("/api/projects", "GET"),
                ("/api/drafts", "GET"),
                ("/api/change-orders/pdf", "POST"),
            ):
                retired = await alice.request(method, path, json={} if method == "POST" else None)
                assert retired.status_code == 426, (path, retired.text)
                assert retired.json() == {"error": "errors.clientUpgradeRequired"}
                assert retired.headers["cache-control"] == "private, no-store"
            legacy = {
                "draftId": draft["id"],
                "expectedRevision": draft["revision"],
                "projectId": project["id"],
                "request": draft["requestText"],
            }
            for path in (
                "/api/analyze",
                "/api/replies/regenerate",
                "/api/client-materials/language",
                "/api/change-orders/estimate",
            ):
                missing = await alice.post(path, json=legacy)
                assert missing.status_code == 428, (path, missing.text)

        # Without the persistent workflow the v2 API is closed for the same session.
        closed_app = create_app(settings(url, stand.origin, workflow_v2=False, llm_workflow=False))
        async with closed_app.router.lifespan_context(closed_app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(closed_app), base_url="http://test"
            ) as retired:
                for name, value in alice.cookies.items():
                    retired.cookies.set(name, value)
                assert (await retired.get("/api/auth/me")).status_code == 200
                unavailable = await retired.get("/api/v2/projects")
                assert unavailable.status_code == 503
                assert unavailable.json() == {"error": "errors.workflowUnavailable"}
                assert unavailable.headers["cache-control"] == "private, no-store"
        await adapter.close()


def test_two_portal_owners_from_sign_in_to_change_order_pdf(disposable_url, tmp_path):
    prepare_alembic(disposable_url, target="head")
    stand = PortalStand()
    try:
        asyncio.run(journey(stand, disposable_url, tmp_path / "exports"))
    finally:
        if stand.server is not None:
            stand.stop()


@pytest.mark.parametrize(
    ("owner", "stranger"),
    [
        (owner, stranger)
        for owner in ("G1", "G2", "A", "B")
        for stranger in ("G1", "G2", "A", "B")
        if owner != stranger and (owner.startswith("G") or stranger.startswith("G"))
    ],
)
def test_dev1061_c05_c06_d01_guest_journey_and_isolation(disposable_url, tmp_path, owner, stranger):
    prepare_alembic(disposable_url, target="head")
    stand = PortalStand()
    try:
        guest_pair = owner.startswith("G"), stranger.startswith("G")
        asyncio.run(journey(stand, disposable_url, tmp_path / "exports", guest_pair))
    finally:
        if stand.server is not None:
            stand.stop()


@pytest.mark.parametrize("limit", [1, 2])
def test_dev1061_c12_d08_guest_cookie_and_quota_after_restart(disposable_url, limit):
    prepare_alembic(disposable_url, target="head")
    runtime = dict(
        workflow_v2=True,
        llm_workflow=True,
        openai_model="gpt-5.4-nano",
        llm_input_rate_bound=".000001",
        llm_output_rate_bound=".000002",
        guest_max_operations=limit,
    )

    async def draft(client):
        return await saved_draft(client, CARD, REQUESTS["en"])

    async def admit(client, row):
        return await client.post(
            f"/api/v2/drafts/{row['id']}/analyses",
            json={
                "expectedRevision": row["revision"],
                "operationId": str(uuid4()),
                "locale": "en",
            },
        )

    async def exercise():
        async with portal_app(disposable_url, guest_enabled=True, **runtime) as (stand, client):
            owner = (await start_guest(client)).json()
            cookie = client.cookies["scg_session"]
            for _ in range(limit):
                row = await draft(client)
                assert (await admit(client, row)).status_code == 202
            unused = await draft(client)
        async with portal_app(disposable_url, guest_enabled=True, **runtime) as (stand, other):
            async with stand.browser(scg_session=cookie) as resumed:
                assert (await resumed.get("/api/auth/me")).json() == owner
                assert (await start_guest(resumed)).json() == owner
                denied = await admit(resumed, unused)
                assert denied.status_code == 403
                assert denied.json() == {"error": "errors.guestQuotaExceeded"}
            await start_guest(other)
            assert (await admit(other, await draft(other))).status_code == 202
            async with stand.browser() as member:
                assert (await stand.login(member, stand.double.account())).status_code == 200
                for _ in range(limit + 1):
                    assert (await admit(member, await draft(member))).status_code == 202
            async with stand.browser() as fresh:
                await start_guest(fresh)
                spare_draft = await draft(fresh)
                spare = fresh.cookies["scg_session"]
        async with portal_app(disposable_url, **runtime) as (stand, client):
            tables = (
                "projects",
                "draft_revisions",
                "llm_operations",
                "llm_steps",
                "llm_command_keys",
                "analysis_runs",
                "document_exports",
                "provider_calls",
            )
            before = [await stand.scalar(f"SELECT count(*) FROM {table}") for table in tables]
            async with stand.browser(scg_session=spare) as old:
                version = {"operationId": str(uuid4()), "expectedRevision": spare_draft["revision"]}
                draft_path = f"/api/v2/drafts/{spare_draft['id']}"
                foreign = str(uuid4())
                for method, path, data in (
                    ("GET", "/api/auth/me", None),
                    ("GET", "/api/v2/profile", None),
                    ("POST", "/api/v2/session/interaction", None),
                    ("POST", "/api/v2/projects", {**CARD, "operationId": str(uuid4())}),
                    ("PUT", draft_path, {**version, "changes": {"requestText": "Blocked"}}),
                    ("POST", draft_path + "/history", version),
                    ("GET", "/api/v2/drafts/export.csv", None),
                    (
                        "POST",
                        f"/api/v2/change-orders/{foreign}/exports",
                        {"operationId": str(uuid4())},
                    ),
                    ("POST", f"/api/v2/exports/{foreign}/retry", {"operationId": str(uuid4())}),
                    ("GET", f"/api/v2/exports/{foreign}/download", None),
                    *(
                        ("POST", draft_path + "/" + action, {**version, **extra})
                        for action, extra in (
                            ("analyses", {"locale": "en"}),
                            ("regenerate", {}),
                            ("agreement", {}),
                            ("estimate", {}),
                            ("translate", {"language": "es"}),
                        )
                    ),
                    *(
                        ("POST", legacy, {**version, **legacy_fields(spare_draft)})
                        for legacy in LEGACY.values()
                    ),
                ):
                    if data is not None:
                        data = {**data, "operationId": str(uuid4())}
                    refused = await old.request(method, path, json=data)
                    assert refused.status_code == 401, (path, refused.text)
                    assert refused.json() == {"error": "errors.authRequired"}
                assert (
                    await old.post(
                        "/api/scope/extract", files={"file": ("scope.txt", b"Original scope")}
                    )
                ).status_code == 401
                assert (await old.post("/api/auth/guest", json={})).status_code == 403
            assert (await client.post("/api/auth/guest", json={})).status_code == 403
            assert (await stand.login(client, stand.double.account())).status_code == 200
            assert (await client.get("/api/auth/me")).status_code == 200
            assert await stand.scalar("SELECT count(*) FROM llm_operations") == 2 * (limit + 1)
            assert [
                await stand.scalar(f"SELECT count(*) FROM {table}") for table in tables
            ] == before

    asyncio.run(exercise())


@pytest.mark.parametrize("llm_http", [1], indirect=True)
def test_dev1061_d09_invalid_command_and_provider_failure_are_distinct_from_guest_limit(llm_http):
    test = llm_http
    draft = test.prepare("analyses")
    path = LEGACY["analyses"]
    body = legacy_command(test, draft, "analyses")
    refused = test.client.post(path, json=body, headers={"Idempotency-Key": str(uuid4())})
    assert refused.status_code == 400
    assert refused.json() == {"error": "errors.operationMismatch"}
    assert not test.operation_rows()
    accepted = test.client.post(path, json=body)
    assert accepted.status_code == 202, accepted.text
    test.control.reject = True
    assert test.client.portal.call(test.worker().process_one)
    repeated = test.client.post(path, json=body)
    assert repeated.status_code == 502
    assert repeated.json()["error"] == "errors.providerTransportFailed"
    assert test.read_status(accepted.headers["location"])["status"] == "failed"
    body = {**body, "operationId": str(uuid4())}
    limited = test.client.post(path, json=body)
    assert limited.status_code == 403
    assert limited.json() == {"error": "errors.guestQuotaExceeded"}
    assert len(test.operation_rows()) == 1
