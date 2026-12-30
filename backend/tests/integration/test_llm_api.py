"""Admission/polling contract and legacy restrictions on owned disposable PostgreSQL."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from portal_stand import portal_settings
from scope_guard_api.dependencies import current_owner
from scope_guard_api.main import create_app
from sqlalchemy import create_engine, text

from scope_guard.core.config import Settings
from scope_guard.database.migrations import migrate
from scope_guard.database.repositories.llm import LlmSQLStore
from scope_guard.database.repositories.workflow import WorkflowUnitOfWork
from scope_guard.database.session import normalize_url
from scope_guard.domain.analysis.domain import DraftProofBinding
from scope_guard.domain.llm.runtime import ProviderResponse, digest
from scope_guard.integrations.auth.draft_proofs import DraftProofs
from scope_guard.integrations.llm.gateway import ProviderGateway
from scope_guard.integrations.llm.stages import StructuredStageRunner
from scope_guard.services.llm.worker import LlmWorker

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("legacy", [False, True])
def test_dev1062_d07_default_analysis_does_not_read_snapshot(disposable_url, legacy):
    from integration.support import prepare_alembic
    from portal_stand import paid_stand

    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with paid_stand(disposable_url, paid=False) as (stand, client):

            async def fail(_):
                raise httpx.ReadTimeout("unavailable")

            stand.snapshot_handler = fail
            path, command = (
                ("/api/analyze", stand.legacy_command)
                if legacy
                else (stand.admit_path, stand.command)
            )
            assert (await client.post(path, json=command)).status_code == 202
            assert not stand.snapshot_requests

    asyncio.run(exercise())


@pytest.mark.parametrize("legacy", [False, True])
def test_dev1062_d01_both_admission_paths(disposable_url, legacy):
    from integration.support import prepare_alembic
    from portal_stand import paid_stand, snapshot_body

    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with paid_stand(disposable_url) as (stand, client):
            path, command = (
                ("/api/analyze", stand.legacy_command)
                if legacy
                else (stand.admit_path, stand.command)
            )
            admitted = await client.post(path, json=command)
            assert admitted.status_code == 202, admitted.text
            assert admitted.json()["status"] == "queued"
            assert admitted.json()["statusUrl"] == (
                "/api/v2/llm-operations/" + admitted.json()["operationId"]
            )
            assert len(stand.snapshot_requests) == 1
            assert stand.snapshot_requests[0].url.path.endswith("/" + str(stand.account.user_id))
            stand.snapshot = snapshot_body(stand.account.user_id, revision=8, empty=True)
            refused = await client.post(path, json=command | {"operationId": str(uuid4())})
            assert refused.status_code == 403
            assert refused.json()["error"] == "errors.paidAccessRequired"
            assert await stand.scalar("SELECT count(*) FROM llm_operations") == 1
            assert await stand.scalar("SELECT count(*) FROM analysis_runs") == 1
            assert await stand.scalar("SELECT count(*) FROM provider_calls") == 0

    asyncio.run(exercise())


def test_dev1062_d02_d06_replay_and_account_boundary(disposable_url):
    from integration.support import prepare_alembic
    from integration.test_llm_pipeline import output
    from integration.test_portal_sessions import CARD
    from portal_stand import (
        INBOUND,
        INVALIDATION_PATH,
        invalidation_body,
        paid_stand,
        snapshot_body,
    )

    class Adapter:
        async def request(self, request, timeout):
            value = output(request.schema_name, "en", "en")
            if request.schema_name == "analysis_v1":
                value.update(
                    citations=[CARD["scope"]],
                    currency=CARD["currency"],
                    estimatedHours=1,
                    additionalCost=CARD["hourlyRate"],
                )
            return ProviderResponse(json.dumps(value), input_tokens=100, output_tokens=25)

    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with paid_stand(disposable_url) as (stand, client):
            unrelated = stand.double.account()
            async with stand.browser() as other:
                signed = await stand.login(other, unrelated)
                other_owner = signed.json()["user"]["id"]
            wrong = await client.post(
                stand.admit_path,
                json=stand.command,
                headers={"X-SCG-Owner": other_owner},
            )
            assert wrong.status_code == 401
            assert wrong.json()["error"] == "errors.authRequired"
            assert not stand.snapshot_requests
            command = stand.command | {
                "user_id": str(unrelated.user_id),
                "owner_id": other_owner,
                "paid": False,
                "guest": True,
                "trial": True,
                "product_id": "foreign",
                "allowance_id": str(uuid4()),
            }
            first = await client.post(stand.admit_path, json=command)
            if first.status_code in (400, 422):
                assert not stand.snapshot_requests
                command = stand.command
                first = await client.post(stand.admit_path, json=command)
            assert first.status_code == 202
            assert len(stand.snapshot_requests) == 1
            assert stand.snapshot_requests[0].url.path.endswith(str(stand.account.user_id))
            assert (
                await client.post(
                    INVALIDATION_PATH,
                    json=invalidation_body(stand.account.user_id),
                    headers={"Authorization": f"Bearer {INBOUND}"},
                )
            ).status_code == 204
            queued = await client.post(stand.admit_path, json=command)
            assert queued.status_code == 202 and queued.json() == first.json()
            mismatch = await client.post(stand.admit_path, json=command | {"locale": "ru"})
            assert mismatch.status_code == 409
            assert mismatch.json()["error"] == "errors.operationMismatch"
            url = first.headers["Location"]
            assert (await client.get(url)).status_code == 200
            database = stand.app.state.database
            store = LlmSQLStore(database.new_uow)
            worker = LlmWorker(
                lambda: WorkflowUnitOfWork(database.new_uow()),
                store,
                StructuredStageRunner(ProviderGateway(store, Adapter()), store),
            )
            assert await worker.process_one()
            status = await client.get(url)
            assert status.status_code == 200 and status.json()["status"] == "succeeded", status.text
            terminal = await client.post(stand.admit_path, json=command)
            assert terminal.status_code == 200
            result = terminal.json()
            assert result == status.json()["result"]
            history_url = f"/api/v2/projects/{stand.legacy_command['projectId']}/history"
            history = await client.get(history_url)
            assert history.status_code == 200
            entries = history.json()["entries"]
            assert len(entries) == 1
            assert entries[0]["id"] == result["historyEntryId"]
            assert entries[0]["analysisRunId"] == result["analysisRun"]["id"]
            assert len(stand.snapshot_requests) == 1
            fresh = command | {
                "operationId": str(uuid4()),
                "expectedRevision": result["draft"]["revision"],
            }
            assert (await client.post(stand.admit_path, json=fresh)).status_code == 503
            stand.snapshot = snapshot_body(stand.account.user_id, revision=8, empty=True)
            denied = await client.post(stand.admit_path, json=fresh)
            assert denied.status_code == 403
            assert denied.json()["error"] == "errors.paidAccessRequired"
            assert (await stand.login(client, unrelated)).status_code == 200
            assert (await client.get(url)).status_code == 404
            assert (await client.get(history_url)).status_code == 404

    asyncio.run(exercise())


@pytest.mark.parametrize("race", ["repeat", "conflict", "logout", "switch", "reopen", "expired"])
def test_dev1062_e09_concurrent_repeat_after_empty_snapshot(disposable_url, race):
    from integration.support import prepare_alembic
    from portal_stand import paid_stand, snapshot_body

    from scope_guard.domain.auth.portal import digest as session_digest
    from scope_guard.integrations.llm.detection import select

    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with paid_stand(disposable_url) as (stand, client):
            arrived, release = asyncio.Event(), asyncio.Event()

            async def answer(_):
                if len(stand.snapshot_requests) == 1:
                    arrived.set()
                    await release.wait()
                    return httpx.Response(
                        200, json=snapshot_body(stand.account.user_id, revision=8, empty=True)
                    )
                return httpx.Response(200, json=stand.snapshot)

            stand.snapshot_handler = answer
            # Keep cold language model initialization outside the delayed GET's deadline.
            select(stand.legacy_command["request"], stand.command["locale"])
            command = stand.command | ({"locale": "ru"} if race == "conflict" else {})
            async with stand.browser() as other, asyncio.timeout(5):
                assert (await stand.login(other, stand.account)).status_code == 200
                delayed = asyncio.create_task(other.post(stand.admit_path, json=command))
                try:
                    await arrived.wait()
                    original = await client.post(stand.admit_path, json=stand.command)
                    assert original.status_code == 202
                    if race == "logout":
                        assert (await other.post("/api/auth/logout")).status_code == 200
                    elif race in ("switch", "reopen"):
                        account = stand.double.account() if race == "switch" else stand.account
                        assert (await stand.login(other, account)).status_code == 200
                    elif race == "expired":
                        await stand.execute(
                            "UPDATE portal_sessions SET expires_at=created_at+interval '1 second' "
                            "WHERE session_hash=:hash",
                            {"hash": session_digest(other.cookies["scg_session"])},
                        )
                        stand.clock.advance(1)
                    if race not in ("repeat", "conflict"):
                        await stand.execute(
                            "UPDATE llm_operations SET status='succeeded', finished_at=now(), "
                            "result=CAST(:result AS jsonb) WHERE id=:id",
                            {
                                "result": json.dumps({"applied": True}),
                                "id": UUID(original.json()["operationId"]),
                            },
                        )
                finally:
                    release.set()
                replay = await delayed
            if race == "conflict":
                assert replay.status_code == 409
                assert replay.json()["error"] == "errors.operationMismatch"
            elif race == "repeat":
                assert replay.status_code == 202
                assert replay.json() == original.json()
            else:
                assert replay.status_code == 401
                assert replay.json() == {"error": "errors.authRequired"}
                assert "set-cookie" not in replay.headers
                accepted = await client.post(stand.admit_path, json=stand.command)
                assert accepted.status_code == 200 and accepted.json() == {"applied": True}
            assert (
                await stand.scalar("SELECT max_access_revision FROM portal_access_revisions") == 8
            )
            stand.snapshot_handler = None
            stand.snapshot = snapshot_body(stand.account.user_id, revision=8, empty=True)
            denied = await client.post(
                stand.admit_path, json=stand.command | {"operationId": str(uuid4())}
            )
            assert denied.status_code == 403
            assert await stand.scalar("SELECT count(*) FROM llm_operations") == 1

    asyncio.run(exercise())


COMMANDS = ("analyses", "regenerate", "translate", "estimate", "agreement")
COMMAND_VARIANTS = [
    *((action, False) for action in COMMANDS),
    ("translate", True),
    ("agreement", True),
]


@pytest.fixture
def llm_http(disposable_url, request):
    from integration.test_llm_pipeline import output

    engine = create_engine(normalize_url(disposable_url))
    with engine.begin() as connection:
        migrate(connection, target="0005_llm_workflow")
        owners = connection.scalars(
            text(
                "INSERT INTO users(email,password_hash) VALUES "
                "('commands@example.test','hash'),('other@example.test','hash') RETURNING id"
            )
        ).all()
        migrate(connection, target="head")
    guest_limit = getattr(request, "param", None)
    runtime = dict(
        openai_api_key="synthetic",
        openai_model="gpt-5.4-nano",
        workflow_v2=True,
        llm_workflow=True,
        llm_input_rate_bound=".000001",
        llm_output_rate_bound=".000002",
    )
    if guest_limit is not None:
        app = create_app(
            portal_settings(
                disposable_url, guest_enabled=True, guest_max_operations=guest_limit, **runtime
            )
        )
    else:
        app = create_app(
            Settings(
                _env_file=None,
                database_url=disposable_url,
                auth_secret="disposable-secret-at-least-32-characters",
                **runtime,
            )
        )
    control = SimpleNamespace(
        owner=owners[0],
        calls=[],
        reject=False,
        language="en",
        repriced=False,
        responses=[],
        on_request=None,
    )

    class Refused(Exception):
        status_code = 400

    class Unavailable(Exception):
        status_code = 503

    class Adapter:
        async def request(self, request, timeout):
            control.calls.append(request)
            if control.reject:
                raise Refused("controlled provider refusal")
            fault = await control.on_request(request) if control.on_request else None
            if control.responses:
                fault = control.responses.pop(0)
            if fault == "unavailable":
                raise Unavailable("controlled transport retry")
            if fault == "interrupted":
                raise asyncio.CancelledError
            if fault == "invalid":
                return ProviderResponse("{}", input_tokens=100, output_tokens=25)
            value = output(request.schema_name, "en", control.language)
            if request.schema_name == "estimate_v1" and not control.repriced:
                value["additionalCost"] = "240.00"
            if request.schema_name == "reply_v1":
                value["text"] += " Please confirm the separate proposal in writing."
            payload = json.loads(
                next(msg["content"] for msg in request.messages if msg["role"] == "user")
            )
            if "commercialTerms" in request.schema.get("properties", {}):
                value["commercialTerms"] = payload["commercialTerms"]
                terms = payload["commercialTerms"]
                if terms["amount"] is not None:
                    prose = f"Estos cambios cuestan {terms['amount']} {terms['currency']}."
                    if request.schema_name == "replies_v1":
                        value.update(dict.fromkeys(("warm", "neutral", "firm"), prose))
                    else:
                        value["rationale"] = prose
            if "labels" not in request.schema.get("properties", {}):
                value.pop("labels", None)
            return ProviderResponse(json.dumps(value), input_tokens=100, output_tokens=25)

    if guest_limit is None:
        app.dependency_overrides[current_owner] = lambda: {"id": str(control.owner)}
    project_body = {
        "name": "Commands",
        "industry": "Development",
        "scope": "Arrow and email alerts are excluded.",
        "startDate": "2026-10-01",
        "pricingModel": "hourly",
        "currency": "USD",
        "hourlyRate": "30.00",
    }
    with TestClient(app) as client:
        if guest_limit is not None:
            guest = client.post("/api/auth/guest", json={})
            assert guest.status_code == 200, guest.text
            assert guest.json()["guest"] is True
            control.owner = UUID(guest.json()["user"]["id"])
        database = app.state.database
        store = LlmSQLStore(database.new_uow)

        def worker(semantic_review_enabled=False):
            worker_store = LlmSQLStore(
                database.new_uow, semantic_review_enabled=semantic_review_enabled
            )
            return LlmWorker(
                lambda: WorkflowUnitOfWork(database.new_uow()),
                worker_store,
                StructuredStageRunner(
                    ProviderGateway(worker_store, Adapter()),
                    worker_store,
                    semantic_review_enabled=semantic_review_enabled,
                ),
                semantic_review_enabled=semantic_review_enabled,
            )

        def create_draft():
            created = client.post(
                "/api/v2/projects",
                json={**project_body, "operationId": str(uuid4())},
            )
            assert created.status_code in (200, 201), created.text
            project = created.json()["project"]
            draft = client.get(f"/api/v2/projects/{project['id']}/draft").json()["draft"]
            return save(draft, requestText="Add Arrow and email alerts.")

        def save(draft, *, patch=None, **changes):
            response = client.put(
                f"/api/v2/drafts/{draft['id']}",
                json={
                    "operationId": str(uuid4()),
                    "expectedRevision": draft["revision"],
                    **({"patch": patch} if patch else {"changes": changes}),
                },
            )
            assert response.status_code == 200, response.text
            return response.json()["draft"]

        def command(draft, action, **extra):
            return {
                "operationId": str(uuid4()),
                "expectedRevision": draft["revision"],
                **({"locale": "en"} if action == "analyses" else {}),
                **({"language": "es"} if action == "translate" else {}),
                **extra,
            }

        def read_status(location):
            response = client.get(location)
            assert response.status_code == 200, response.text
            status = response.json()
            assert (
                location == status["statusUrl"] == f"/api/v2/llm-operations/{status['operationId']}"
            )
            return status

        def prepare(action, *, with_agreement=False, repriced=False):
            draft = create_draft()
            if action != "analyses":
                accepted = client.post(
                    f"/api/v2/drafts/{draft['id']}/analyses", json=command(draft, "analyses")
                )
                assert accepted.status_code == 202, accepted.text
                assert client.portal.call(worker().process_one)
                status = read_status(accepted.headers["location"])
                assert status["status"] == "succeeded", status
                draft = status["result"]["draft"]
                if action == "estimate" or with_agreement:
                    accepted = client.post(
                        f"/api/v2/drafts/{draft['id']}/agreement", json=command(draft, "agreement")
                    )
                    assert accepted.status_code == 202, accepted.text
                    assert client.portal.call(worker().process_one)
                    status = read_status(accepted.headers["location"])
                    assert status["status"] == "succeeded", status
                    draft = status["result"]["draft"]
                if action == "regenerate":
                    draft = save(
                        draft,
                        patch={
                            "reply.tone": "warm",
                            "reply.text": draft["draftDocument"]["reply"]["generated"]["warm"],
                        },
                    )
                if action == "estimate":
                    draft = save(
                        draft,
                        patch={
                            "changeOrder.additionalCost": "175.35",
                            "changeOrder.currency": "USD",
                            "changeOrder.noAdditionalCharge": False,
                            "changeOrder.note": "Keep this manual note.",
                        },
                    )
                if repriced:
                    updated = client.patch(
                        f"/api/v2/projects/{draft['projectId']}",
                        json={
                            **project_body,
                            "operationId": str(uuid4()),
                            "expectedRevision": draft["revision"],
                            "hourlyRate": "60.00",
                        },
                    )
                    assert updated.status_code == 200, updated.text
                    control.repriced = True
                    draft = client.get(f"/api/v2/drafts/{draft['id']}").json()["draft"]
            return draft

        def operation_rows():
            with engine.connect() as connection:
                return (
                    connection.execute(text("SELECT * FROM llm_operations ORDER BY id"))
                    .mappings()
                    .all()
                )

        def post_lost(url, command):
            captured = []

            async def disconnect(response):
                await response.aread()
                captured.append(response)
                raise httpx.ReadError("response lost after commit")

            async def post():
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://testserver",
                    cookies=dict(client.cookies),
                    event_hooks={"response": [disconnect]},
                ) as sender:
                    with pytest.raises(httpx.ReadError, match="response lost after commit"):
                        await sender.post(url, json=command)

            client.portal.call(post)
            return captured[0]

        def snapshot():
            with engine.connect() as connection:
                return {
                    table: connection.exec_driver_sql(
                        f"SELECT to_jsonb(t) FROM {table} t ORDER BY t.id"
                    )
                    .scalars()
                    .all()
                    for table in (
                        "llm_operations",
                        "llm_steps",
                        "provider_calls",
                        "analysis_runs",
                        "history_entries",
                        "draft_revisions",
                        "activity_events",
                        "drafts",
                    )
                }

        yield SimpleNamespace(
            post_lost=post_lost,
            read_status=read_status,
            snapshot=snapshot,
            app=app,
            client=client,
            control=control,
            owners=owners,
            engine=engine,
            command=command,
            prepare=prepare,
            save=save,
            operation_rows=operation_rows,
            worker=worker,
            store=store,
        )
    engine.dispose()


@pytest.mark.parametrize("action,variant", COMMAND_VARIANTS)
@pytest.mark.parametrize("failed", [False, True])
def test_a01_to_a05_redelivery_and_terminal_outcome(llm_http, monkeypatch, action, variant, failed):
    test = llm_http
    draft = test.prepare(
        action,
        with_agreement=action == "translate" and variant,
        repriced=action == "agreement" and variant,
    )
    control_draft = test.prepare("analyses")
    url = f"/api/v2/drafts/{draft['id']}/{action}"
    command = test.command(draft, action)
    if action == "analyses":
        command["documentLanguage"] = "en"
    original_prior = LlmSQLStore.prior
    arrived = 0
    barrier = asyncio.Event()

    async def prior(self, owner, project, key, request_hash):
        nonlocal arrived
        found = await original_prior(self, owner, project, key, request_hash)
        if found is None and arrived < 2:
            arrived += 1
            if arrived == 2:
                barrier.set()
            await asyncio.wait_for(barrier.wait(), 10)
        return found

    monkeypatch.setattr(LlmSQLStore, "prior", prior)
    admitted = []

    def allow(owner, now):
        admitted.append(owner)
        return len(admitted) == 1

    monkeypatch.setattr(test.app.state.generation_limiter, "allow", allow)
    if action == "translate":
        test.control.language = "es"
    baseline = len(test.operation_rows())
    with ThreadPoolExecutor(2) as pool:
        first, replay = [
            future.result(timeout=30)
            for future in (
                pool.submit(test.post_lost, url, command),
                pool.submit(test.client.post, url, json=command),
            )
        ]
    assert first.status_code == replay.status_code == 202, (first.text, replay.text)
    assert first.json() == replay.json()
    assert first.json()["status"] == "queued"
    location = first.headers["location"]
    for response in (first, replay):
        assert response.headers["location"] == location == response.json()["statusUrl"]
        assert response.headers["idempotency-key"] == command["operationId"]
        assert response.headers["retry-after"] == "2"
        assert response.headers["cache-control"] == "private, no-store"
    assert first.json()["deadlineAt"]
    oid = first.json()["operationId"]
    assert oid != command["operationId"]
    assert location == f"/api/v2/llm-operations/{oid}"
    assert len(test.operation_rows()) == baseline + 1
    assert admitted == [str(test.control.owner)]
    steps = test.client.portal.call(test.store.steps, UUID(oid))
    expected_stages = {
        "analyses": ["analysis", "replies"],
        "regenerate": ["reply"],
        "translate": ["change_order", "replies"] if variant else ["replies"],
        "estimate": ["estimate"],
        "agreement": ["change_order", "estimate"] if variant else ["change_order"],
    }
    assert [step["stage_key"] for step in steps] == expected_stages[action]
    assert {step["status"] for step in steps} == {"pending"}

    async def redeliver():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=test.app), base_url="http://testserver"
        ) as client:
            return await client.post(url, json=command)

    queued = test.snapshot()
    retry = test.client.portal.call(redeliver)
    assert retry.status_code == 202 and retry.json() == first.json()
    assert retry.headers["location"] == location
    for _ in range(2):
        status = test.read_status(location)
        assert status["status"] == "queued" and status["result"] is None
    assert test.snapshot() == queued
    claimed = test.client.portal.call(test.store.claim, "controlled")
    active = test.snapshot()
    running = test.client.portal.call(redeliver)
    assert running.status_code == 202 and running.json() == {**first.json(), "status": "running"}
    assert running.headers["location"] == location
    for _ in range(2):
        status = test.read_status(location)
        assert status["status"] == "running" and status["result"] is None
    assert test.snapshot() == active
    repeat_control = test.client.post(
        f"/api/v2/drafts/{control_draft['id']}/analyses",
        json=test.command(
            control_draft,
            "analyses",
        ),
    )
    assert (
        repeat_control.status_code == 429
        and repeat_control.json()["error"] == "errors.analysisRateLimited"
    )
    assert admitted == [str(test.control.owner)] * 2
    with test.engine.connect() as connection:
        assert (
            connection.scalar(
                text("SELECT count(*) FROM provider_calls WHERE operation_id=:id"),
                {"id": UUID(oid)},
            )
            == 0
        )
    assert test.client.portal.call(test.store.steps, UUID(oid)) == steps
    test.client.portal.call(test.store.abandon, claimed["id"], claimed["epoch"])
    test.control.reject = failed
    assert test.client.portal.call(test.worker().process_one)
    status = test.read_status(location)
    before = list(test.control.calls)
    if failed:
        saved = test.snapshot()
        assert test.post_lost(url, command).status_code == 502
        replay = test.client.portal.call(redeliver)
        assert replay.status_code == 502, replay.text
        assert replay.json() == {"error": "errors.providerTransportFailed", "operationId": oid}
        assert status["status"] == "failed" and status["result"] is None
        assert status["error"]["status"] == 502
        assert status["error"]["code"] == replay.json()["error"]
    else:
        assert status["status"] == "succeeded", status
        edited = test.save(status["result"]["draft"], requestText="Retain this later manual edit.")
        saved = test.snapshot()
        replay = test.client.portal.call(redeliver)
        assert replay.status_code == 200 and replay.json() == status["result"]
        assert test.client.get(url.rsplit("/", 1)[0]).json()["draft"] == edited
    assert replay.headers["location"] == location
    assert replay.headers["idempotency-key"] == command["operationId"]
    assert test.read_status(location) == status
    assert test.snapshot() == saved and test.control.calls == before
    changes = [{"expectedRevision": str(int(draft["revision"]) + 1)}]
    if action == "analyses":
        changes += [{"locale": "ru"}, {"documentLanguage": "es"}]
    if action == "translate":
        changes += [{"language": "ru"}]
    for change in changes:
        mismatch = test.client.post(url, json={**command, **change})
        assert (
            mismatch.status_code == 409 and mismatch.json()["error"] == "errors.operationMismatch"
        )
    other = "estimate" if action == "regenerate" else "regenerate"
    mismatch = test.client.post(
        f"/api/v2/drafts/{draft['id']}/{other}",
        json={
            "operationId": command["operationId"],
            "expectedRevision": draft["revision"],
        },
    )
    assert mismatch.status_code == 409 and mismatch.json()["error"] == "errors.operationMismatch"
    assert test.snapshot() == saved and test.control.calls == before
    assert len(admitted) == 2


@pytest.mark.parametrize("failed", [False, True])
def test_b02_b03_b04_agreement_keys_replay_terminal_outcome(llm_http, failed):
    test = llm_http
    draft = test.prepare("agreement")
    base = f"/api/v2/drafts/{draft['id']}"
    url = base + "/agreement"
    a, b = [test.command(draft, "agreement") for _ in range(2)]
    first = test.client.post(url, json=a)
    second = test.client.post(url, json=b)
    assert first.status_code == second.status_code == 202
    assert first.json() == second.json()
    for body in (a, b):
        mismatch = test.client.post(base + "/regenerate", json=body)
        assert (
            mismatch.status_code == 409 and mismatch.json()["error"] == "errors.operationMismatch"
        )
    test.control.reject = failed
    assert test.client.portal.call(test.worker().process_one)
    status = test.read_status(first.headers["location"])
    assert status["status"] == ("failed" if failed else "succeeded")
    current = draft if failed else status["result"]["draft"]
    if not failed:
        edit = test.client.put(
            base,
            json={
                "operationId": str(uuid4()),
                "expectedRevision": current["revision"],
                "patch": {"changeOrder.note": "A later manual note."},
            },
        )
        assert edit.status_code == 200, edit.text
        current = edit.json()["draft"]
    before = (test.snapshot(), list(test.control.calls))
    for body in (b, a):
        response = test.client.post(url, json=body)
        assert response.headers["idempotency-key"] == body["operationId"]
        assert response.headers["location"] == first.headers["location"]
        if failed:
            assert response.status_code == 502
            assert response.json() == {
                "error": "errors.providerTransportFailed",
                "operationId": first.json()["operationId"],
            }
        else:
            assert response.status_code == 200 and response.json() == status["result"]
        mismatch = test.client.post(url, json={**body, "expectedRevision": "1"})
        assert (
            mismatch.status_code == 409 and mismatch.json()["error"] == "errors.operationMismatch"
        )
    assert (test.snapshot(), test.control.calls) == before
    test.control.reject = False
    fresh = test.client.post(url, json=test.command(current, "agreement"))
    assert fresh.status_code == (202 if failed else 200), fresh.text
    assert fresh.headers["location"] != first.headers["location"]
    assert test.control.calls == before[1]
    if not failed:
        after = test.snapshot()
        for table in ("draft_revisions", "history_entries", "provider_calls"):
            assert after[table] == before[0][table]
        assert [o for o in after["llm_operations"] if o["kind"] == "diagnostic"] == [
            o for o in before[0]["llm_operations"] if o["kind"] == "diagnostic"
        ]
        assert (
            fresh.json()["draft"]["draftDocument"]["changeOrder"]["note"] == "A later manual note."
        )


@pytest.mark.parametrize("alias", [False, True])
def test_a06_b04_second_prior_detects_mismatch(llm_http, monkeypatch, alias):
    test = llm_http
    action = "agreement" if alias else "analyses"
    draft = test.prepare(action)
    base = f"/api/v2/drafts/{draft['id']}"
    command = test.command(draft, action)
    if alias:
        parent = test.client.post(base + "/agreement", json=test.command(draft, action))
        assert parent.status_code == 202
    original = LlmSQLStore.prior
    looked_up, proceed = asyncio.Event(), asyncio.Event()
    pause = True

    async def prior(self, *args):
        nonlocal pause
        found = await original(self, *args)
        if pause:
            pause = False
            assert found is None
            looked_up.set()
            await asyncio.wait_for(proceed.wait(), 20)
        return found

    monkeypatch.setattr(LlmSQLStore, "prior", prior)
    wrong = command if alias else {**command, "locale": "ru"}
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(
            test.client.post, base + ("/regenerate" if alias else "/analyses"), json=wrong
        )
        try:
            test.client.portal.call(lambda: asyncio.wait_for(looked_up.wait(), 10))
            accepted = test.client.post(f"{base}/{action}", json=command)
            assert accepted.status_code == 202
            if not alias:
                assert test.client.portal.call(test.worker().process_one)
            before = test.snapshot()
            if alias:
                assert accepted.json() == parent.json()
            else:
                status = test.read_status(accepted.headers["location"])
                assert status["operationId"] == accepted.json()["operationId"]
                assert status["status"] == "succeeded"
                published = status["result"]
                assert published["applied"] is True
                (check,) = [row for row in before["llm_operations"] if row["kind"] == "check"]
                assert check["id"] == status["operationId"]
                assert check["command_key"] == command["operationId"]
                assert check["request_hash"] == digest(
                    {**command, "draftId": draft["id"], "kind": "check"}
                )
                revision = before["drafts"][0]["revision"]
                assert revision == int(draft["revision"]) + 1 == int(published["draft"]["revision"])
                assert len(before["analysis_runs"]) == len(before["history_entries"]) == 1
                run = before["analysis_runs"][0]
                assert run["id"] == check["analysis_run_id"] == published["analysisRun"]["id"]
                assert run["status"] == "succeeded"
                assert before["history_entries"][0]["id"] == published["historyEntryId"]
        finally:
            test.client.portal.call(proceed.set)
        result = future.result(timeout=30)
    assert result.status_code == 409 and result.json()["error"] == "errors.operationMismatch"
    assert test.snapshot() == before


LEGACY = {
    "analyses": "/api/analyze",
    "regenerate": "/api/replies/regenerate",
    "translate": "/api/client-materials/language",
    "estimate": "/api/change-orders/estimate",
}


def legacy_fields(draft):
    reply = draft["draftDocument"]["reply"]
    return {
        "draftId": draft["id"],
        "projectId": draft["projectId"],
        "request": draft["requestText"],
        "tone": reply["tone"],
        "previousReply": reply["text"],
        "analysis": (draft.get("analysisRun") or {}).get("resultSnapshot") or {},
        "clientLanguage": "es",
    }


def legacy_command(test, draft, action):
    return {**test.command(draft, action), **legacy_fields(draft)}


@pytest.mark.parametrize("llm_http", [1], indirect=True)
def test_guest_preflight_refusal_replays_without_spending_either_limit(llm_http):
    from decimal import Decimal

    settings = llm_http.app.state.settings
    settings.guest_operations_per_day = 1
    draft = llm_http.prepare("analyses")
    path = f"/api/v2/drafts/{draft['id']}/analyses"
    command = llm_http.command(draft, "analyses")
    budget = settings.llm_max_cost
    settings.llm_max_cost = Decimal("0.001")
    refused = llm_http.client.post(path, json=command)
    assert refused.status_code == 503
    assert refused.json()["error"] == "errors.providerBudgetUnavailable"
    settings.llm_max_cost = budget
    assert llm_http.client.post(path, json=command).json() == refused.json()
    assert llm_http.client.post(path, json=llm_http.command(draft, "analyses")).status_code == 202
    settings.llm_max_cost = Decimal("0.001")
    exhausted = llm_http.client.post(path, json=llm_http.command(draft, "analyses"))
    assert exhausted.status_code == 403 and exhausted.json() == {
        "error": "errors.guestQuotaExceeded"
    }
    assert len(llm_http.operation_rows()) == 2


@pytest.mark.parametrize("llm_http", [1], indirect=True)
def test_guest_quota_does_not_authorize_a_metered_check(llm_http):
    llm_http.app.state.settings.guest_operations_per_day = 1
    draft = llm_http.prepare("analyses")
    path = f"/api/v2/drafts/{draft['id']}/analyses"
    command = llm_http.command(draft, "analyses")
    llm_http.app.state.paid_metered_operations = frozenset({"check"})
    assert llm_http.client.post(path, json=command).status_code == 401
    assert not llm_http.operation_rows()
    llm_http.app.state.paid_metered_operations = frozenset()
    assert llm_http.client.post(path, json=command).status_code == 202


@pytest.mark.parametrize(
    ("action", "llm_http"), list(zip(COMMANDS, (1, 2, 2, 3, 2), strict=True)), indirect=["llm_http"]
)
def test_dev1061_d02_all_v2_commands_use_guest_quota(llm_http, action):
    test = llm_http
    draft = test.prepare(action)
    control = test.prepare("analyses")
    before = len(test.operation_rows())
    admitted = test.client.post(
        f"/api/v2/drafts/{draft['id']}/{action}", json=test.command(draft, action)
    )
    assert admitted.status_code == 202, admitted.text
    assert len(test.operation_rows()) == before + 1
    denied = test.client.post(
        f"/api/v2/drafts/{control['id']}/analyses", json=test.command(control, "analyses")
    )
    assert denied.status_code == 403
    assert denied.json() == {"error": "errors.guestQuotaExceeded"}
    assert len(test.operation_rows()) == before + 1
    assert test.client.get("/api/auth/me").json() == {
        "user": {"id": str(test.control.owner)},
        "guest": True,
    }
    assert test.client.get(admitted.headers["location"]).status_code == 200


@pytest.mark.parametrize(
    ("action", "llm_http"),
    [("analyses", 1), ("regenerate", 2), ("translate", 2), ("estimate", 3)],
    indirect=["llm_http"],
)
@pytest.mark.parametrize("legacy_first", [False, True])
def test_dev1061_d03_legacy_and_v2_share_guest_quota(llm_http, action, legacy_first):
    test = llm_http
    draft = test.prepare(action)
    url = f"/api/v2/drafts/{draft['id']}/{action}"
    calls = [
        (url, test.command(draft, action)),
        (LEGACY[action], legacy_command(test, draft, action)),
    ]
    if legacy_first:
        calls.reverse()
    before = len(test.operation_rows())
    first, second = [test.client.post(path, json=body) for path, body in calls]
    assert first.status_code == 202, first.text
    replay = test.client.post(calls[0][0], json=calls[0][1])
    assert replay.status_code == 202 and replay.json() == first.json()
    assert second.status_code == 403, second.text
    assert second.json() == {"error": "errors.guestQuotaExceeded"}
    assert len(test.operation_rows()) == before + 1


@pytest.mark.parametrize("llm_http", [1], indirect=True)
def test_dev1061_d04_guest_replay_and_status_after_quota_exhausted(llm_http):
    test = llm_http
    draft = test.prepare("analyses")
    path = f"/api/v2/drafts/{draft['id']}/analyses"
    command = test.command(draft, "analyses")
    first = test.post_lost(path, command)
    assert first.status_code == 202
    pending = test.client.post(path, json=command)
    assert pending.status_code == 202 and pending.json() == first.json()
    assert test.client.portal.call(test.worker().process_one)
    status = test.read_status(first.headers["location"])
    assert status["status"] == "succeeded", status
    before = len(test.control.calls)
    replay = test.client.post(path, json=command)
    assert replay.status_code == 200 and replay.json() == status["result"]
    mismatch = test.client.post(
        path, json={**command, "expectedRevision": str(int(draft["revision"]) + 1)}
    )
    assert mismatch.status_code == 409 and mismatch.json() == {"error": "errors.operationMismatch"}
    assert len([row for row in test.operation_rows() if row["kind"] != "diagnostic"]) == 1
    assert not test.client.portal.call(test.worker().process_one)
    assert len(test.control.calls) == before


@pytest.mark.parametrize("action", LEGACY)
def test_a09_legacy_key_pins_command_parameters(llm_http, action):
    test = llm_http
    draft = test.prepare(action)
    command = legacy_command(test, draft, action)
    url = LEGACY[action]
    original = test.client.post(url, json=command)
    assert original.status_code == 202, original.text
    before = test.snapshot()
    changes = [
        {"projectId": str(uuid4())},
        {"request": "Different request"},
        {"expectedRevision": "9"},
    ]
    if action == "regenerate":
        changes += [{"tone": "warm" if command["tone"] != "warm" else "firm"}]
    if action == "analyses":
        changes += [{"documentLanguage": "ru"}]
        mismatch = test.client.post(url, json=command, headers={"Cookie": "locale=en"})
        assert (
            mismatch.status_code == 409 and mismatch.json()["error"] == "errors.operationMismatch"
        )
    if action == "translate":
        changes += [{"clientLanguage": "ru"}]
    for changed in changes:
        mismatch = test.client.post(url, json={**command, **changed})
        assert (
            mismatch.status_code == 409 and mismatch.json()["error"] == "errors.operationMismatch"
        )
    mismatch = test.client.post(
        f"/api/v2/drafts/{draft['id']}/{action}",
        json=test.command(draft, action, operationId=command["operationId"]),
    )
    assert mismatch.status_code == 409 and mismatch.json()["error"] == "errors.operationMismatch"
    if action == "regenerate":
        stale = test.client.post(url, json={**command, **changes[-1], "operationId": str(uuid4())})
        assert stale.status_code == 409 and stale.json()["error"] == "errors.draftConflict"
    assert test.snapshot() == before


@pytest.mark.parametrize("action", ["translate", "estimate"])
def test_a11_key_scope_and_foreign_operation(llm_http, action):
    test = llm_http
    key = str(uuid4())
    accepted = []
    for owner in (test.owners[0], test.owners[0], test.owners[1]):
        test.control.owner = owner
        draft = test.prepare(action)
        url = f"/api/v2/drafts/{draft['id']}/{action}"
        command = test.command(draft, action, operationId=key)
        result = test.client.post(url, json=command)
        assert result.status_code == 202, result.text
        accepted.append((url, command, result.headers["location"]))
        # Do not let a previous queued operation take the next fixture's analysis claim.
        if action == "translate":
            test.control.language = "es"
        assert test.client.portal.call(test.worker().process_one)
        test.control.language = "en"
    assert len({location for _, _, location in accepted}) == 3
    original = test.snapshot()
    for url, command, location in accepted[:2]:
        post = test.client.post(url, json=command)
        get = test.client.get(location)
        assert post.status_code == 404 and post.json()["error"] == "errors.draftNotFound"
        assert get.status_code == 404 and get.json()["error"] == "errors.analysisNotFound"
    assert test.snapshot() == original


def test_a07_operation_key_and_request_boundary(llm_http):
    test = llm_http
    draft = test.prepare("analyses")
    command = test.command(draft, "analyses")
    url = f"/api/v2/drafts/{draft['id']}/analyses"
    key = command["operationId"]
    for bad in (
        {name: value for name, value in command.items() if name != "operationId"},
        {**command, "operationId": "invalid"},
        {**command, "tone": "warm"},
        {**command, "expectedRevision": "0"},
    ):
        response = test.client.post(url, json=bad, headers={"Idempotency-Key": key})
        assert (
            response.status_code == 400 and response.json()["error"] == "errors.requestBodyInvalid"
        )
    response = test.client.post(url, json=command, headers={"Idempotency-Key": str(uuid4())})
    assert response.status_code == 400 and response.json()["error"] == "errors.operationMismatch"
    for supplied, status, code in (
        ("invalid", 428, "errors.operationRequired"),
        (key, 426, "errors.clientUpgradeRequired"),
    ):
        response = test.client.post("/api/analyze", json=command | {"operationId": supplied})
        assert response.status_code == status and response.json()["error"] == code
    assert not test.operation_rows()


@pytest.mark.parametrize(
    "action,result_key",
    [
        ("analyses", "result"),
        ("regenerate", "reply"),
        ("translate", "materials"),
        ("estimate", "result"),
    ],
)
def test_a08_legacy_redelivery_returns_original_format(llm_http, action, result_key):
    test = llm_http
    test.client.cookies.set("locale", "en")
    draft = test.prepare(action)
    if action == "translate":
        test.control.language = "es"
    body = legacy_command(test, draft, action)
    headers = {"Idempotency-Key": body.pop("operationId")}
    url = LEGACY[action]
    original = test.client.post(url, json=body, headers=headers)
    assert original.status_code == 202, original.text
    overrides = [{"analysis": {"tampered": True}}, {"proof": "fake"}, {"previousReply": "fake"}]
    for override in overrides:
        queued = test.client.post(url, json={**body, **override}, headers=headers)
        assert queued.status_code == 202 and queued.json() == original.json()
    assert test.client.portal.call(test.worker().process_one)
    read = test.read_status(original.headers["location"])
    assert read["status"] == "succeeded"
    assert read["operationId"] == original.json()["operationId"]
    if action == "analyses":
        proof = DraftProofs(
            test.app.state.settings.auth_secret.get_secret_value(), test.app.state.clock
        )
        binding = DraftProofBinding(
            str(test.control.owner), draft["projectId"], draft["requestText"], "en"
        )
        proof.verify(read["result"].pop("proof"), binding)
        assert read["result"]["projectSnapshot"]["name"] == "Commands"
    for override in overrides:
        replay = test.client.post(
            url,
            json={**body, **override, "operationId": headers["Idempotency-Key"]},
            headers=headers,
        )
        assert replay.status_code == 200 and result_key in replay.json(), replay.text
        result = replay.json()
        if action == "analyses":
            proof.verify(result.pop("proof"), binding)
        assert read["result"] == result


def test_admission_status_is_read_only_and_legacy_requires_stable_owned_context(disposable_url):
    engine = create_engine(normalize_url(disposable_url))
    with engine.begin() as connection:
        migrate(connection, target="0005_llm_workflow")
        owner = connection.scalar(
            text(
                "INSERT INTO users(email,password_hash) VALUES "
                "('api-llm@example.test','hash') RETURNING id"
            )
        )
        migrate(connection, target="head")

    app = create_app(
        Settings(
            _env_file=None,
            database_url=disposable_url,
            auth_secret="disposable-secret-at-least-32-characters",
            openai_api_key="synthetic",
            openai_model="gpt-5.4-nano",
            workflow_v2=True,
            llm_workflow=True,
            llm_input_rate_bound=".000001",
            llm_output_rate_bound=".000002",
        )
    )
    app.dependency_overrides[current_owner] = lambda: {"id": str(owner)}
    with TestClient(app) as client:
        project = client.post(
            "/api/v2/projects",
            json={
                "operationId": str(uuid4()),
                "name": "API",
                "industry": "Development",
                "scope": "Arrow and email alerts are excluded.",
                "startDate": "2026-10-01",
                "pricingModel": "hourly",
                "currency": "USD",
                "hourlyRate": "30.00",
                "fixedPrice": None,
            },
        ).json()["project"]
        draft = client.get(f"/api/v2/projects/{project['id']}/draft").json()["draft"]
        draft = client.put(
            f"/api/v2/drafts/{draft['id']}",
            json={
                "operationId": str(uuid4()),
                "expectedRevision": draft["revision"],
                "changes": {"requestText": "Please add Arrow and email alerts."},
            },
        ).json()["draft"]
        command = {
            "operationId": str(uuid4()),
            "expectedRevision": draft["revision"],
            "locale": "ru",
        }
        url = f"/api/v2/drafts/{draft['id']}/analyses"
        admitted = client.post(url, json=command)
        assert admitted.status_code == 202, admitted.text
        assert (
            client.post(url, json=command).json()["operationId"] == admitted.json()["operationId"]
        )
        assert admitted.headers["idempotency-key"] == command["operationId"]
        for _ in range(2):
            status = client.get(admitted.headers["location"])
            assert status.status_code == 200 and status.json()["status"] == "queued"
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT count(*) FROM provider_calls")) == 0
            assert connection.scalar(text("SELECT max(epoch) FROM llm_operations")) == 0
        # All four legacy generation endpoints share the same admission path.
        legacy = {
            "draftId": draft["id"],
            "expectedRevision": draft["revision"],
            "projectId": project["id"],
            "request": draft["requestText"],
            "locale": "ru",
        }
        for path in (
            "/api/analyze",
            "/api/replies/regenerate",
            "/api/client-materials/language",
            "/api/change-orders/estimate",
        ):
            assert client.post(path, json=legacy).status_code == 428
            assert (
                client.post(
                    path,
                    json={**legacy, "operationId": str(uuid4())},
                    headers={"Idempotency-Key": str(uuid4())},
                ).status_code
                == 400
            )
        retry_key = str(uuid4())
        accepted = client.post("/api/analyze", json=legacy, headers={"Idempotency-Key": retry_key})
        assert accepted.status_code == 202, accepted.text
        assert (
            client.post("/api/analyze", json=legacy, headers={"Idempotency-Key": retry_key}).json()
            == accepted.json()
        )
        assert (
            client.post(
                "/api/analyze",
                json={**legacy, "request": "Tampered request."},
                headers={"Idempotency-Key": str(uuid4())},
            ).status_code
            == 409
        )
        app.state.settings.openai_model = "unknown-provider-tariff"
        app.state.settings.llm_input_rate_bound = None
        app.state.settings.llm_output_rate_bound = None
        refused_command = {**command, "operationId": str(uuid4())}
        refused = client.post(url, json=refused_command)
        assert (
            refused.status_code == 503
            and refused.json()["error"] == "errors.providerBudgetUnavailable"
        )
        assert client.post(url, json=refused_command).json() == refused.json()
        assert client.get(refused.headers["location"]).json()["status"] == "failed"
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT count(*) FROM provider_calls")) == 0
        app.dependency_overrides[current_owner] = lambda: {"id": str(UUID(int=42))}
        assert client.get(admitted.headers["location"]).status_code == 404
        assert (
            client.post(
                "/api/analyze", json=legacy, headers={"Idempotency-Key": str(uuid4())}
            ).status_code
            == 404
        )
    engine.dispose()
