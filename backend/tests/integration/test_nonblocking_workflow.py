"""Controlled provider, real native contracts/queue/PostgreSQL; no paid calls."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from decimal import Decimal
from threading import Event
from uuid import UUID, uuid4

import pytest
from integration.test_llm_api import LEGACY, legacy_command
from integration.test_llm_api import llm_http as llm_http
from integration.test_llm_pipeline import output
from scope_guard_api.draft_input import parse_editor
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from scope_guard.database.migrations import migrate
from scope_guard.database.repositories.llm import LlmSQLStore
from scope_guard.database.repositories.workflow import WorkflowSQLRepository, WorkflowUnitOfWork
from scope_guard.database.session import Database, normalize_url
from scope_guard.domain.drafts.workflow import WorkflowError
from scope_guard.domain.llm.runtime import ProviderResponse, digest
from scope_guard.integrations.documents.preparation import prepare_document
from scope_guard.integrations.llm.detection import select
from scope_guard.integrations.llm.gateway import ProviderGateway
from scope_guard.integrations.llm.stages import StructuredStageRunner
from scope_guard.services.drafts.workflow import WorkflowService
from scope_guard.services.llm.operations import LlmOperations
from scope_guard.services.llm.worker import LlmWorker

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("llm_http", [1], indirect=True)
@pytest.mark.parametrize("legacy", [False, True])
def test_dev1061_d06_guest_last_unit_serializes_across_projects(llm_http, legacy, monkeypatch):
    test = llm_http
    drafts = [test.prepare("analyses"), test.prepare("analyses")]
    calls = [
        (f"/api/v2/drafts/{draft['id']}/analyses", test.command(draft, "analyses"))
        for draft in drafts
    ]
    if legacy:
        calls[1] = (LEGACY["analyses"], legacy_command(test, drafts[1], "analyses"))
    gate = asyncio.Barrier(2)
    connections = set()
    project = WorkflowSQLRepository.project

    async def concurrent(self, owner, identifier, *, lock=False):
        if lock and len(connections) < 2:
            connections.add(await self.session.scalar(text("SELECT pg_backend_pid()")))
            await asyncio.wait_for(gate.wait(), 10)
        return await project(self, owner, identifier, lock=lock)

    with monkeypatch.context() as patch, ThreadPoolExecutor(2) as pool:
        patch.setattr(WorkflowSQLRepository, "project", concurrent)
        futures = [pool.submit(test.client.post, path, json=body) for path, body in calls]
        responses = [future.result(timeout=30) for future in futures]
    assert len(connections) == 2
    assert sorted(response.status_code for response in responses) == [202, 403]
    denied = next(response for response in responses if response.status_code == 403)
    assert denied.json() == {"error": "errors.guestQuotaExceeded"}
    assert len(test.operation_rows()) == len(test.snapshot()["analysis_runs"]) == 1
    assert test.client.portal.call(test.worker().process_one)
    assert len(test.control.calls) == 2
    assert not test.client.portal.call(test.worker().process_one)
    test.client.cookies.clear()
    second = test.client.post("/api/auth/guest", json={})
    assert second.status_code == 200 and second.json()["user"]["id"] != str(test.control.owner)
    other = test.prepare("analyses")
    assert (
        test.client.post(
            f"/api/v2/drafts/{other['id']}/analyses", json=test.command(other, "analyses")
        ).status_code
        == 202
    )


@pytest.mark.parametrize("llm_http", [2], indirect=True)
def test_dev1061_d05_guest_agreement_alias_does_not_spend_quota(llm_http):
    test = llm_http
    draft = test.prepare("agreement")
    path = f"/api/v2/drafts/{draft['id']}/agreement"
    commands = [test.command(draft, "agreement"), test.command(draft, "agreement")]
    first = test.client.post(path, json=commands[0])
    assert first.status_code == 202
    reached, release = Event(), asyncio.Event()

    async def hold(_request):
        test.control.on_request = None
        reached.set()
        await asyncio.wait_for(release.wait(), 10)

    test.control.on_request = hold
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(test.client.portal.call, test.worker().process_one)
        try:
            assert reached.wait(10)
            alias = test.client.post(path, json=commands[1])
            assert alias.status_code == 202
            assert alias.json()["operationId"] == first.json()["operationId"]
            assert alias.json()["status"] == "running"
        finally:
            test.client.portal.call(release.set)
        assert running.result(timeout=15)
    finished = [test.client.post(path, json=command) for command in commands]
    assert finished[0].status_code == finished[1].status_code == 200
    assert finished[0].json() == finished[1].json()
    assert len([row for row in test.operation_rows() if row["kind"] != "diagnostic"]) == 2
    fresh = test.prepare("analyses")
    refused = test.client.post(
        f"/api/v2/drafts/{fresh['id']}/analyses", json=test.command(fresh, "analyses")
    )
    assert refused.status_code == 403
    assert refused.json() == {"error": "errors.guestQuotaExceeded"}


@pytest.mark.parametrize("running", [False, True])
def test_b01_joined_key_is_durable_before_the_response(llm_http, monkeypatch, running):
    test = llm_http
    draft = test.prepare("agreement")
    url = f"/api/v2/drafts/{draft['id']}/agreement"
    a, b = [test.command(draft, "agreement") for _ in range(2)]
    admissions = []

    def allow(owner, now):
        admissions.append(owner)
        return True

    monkeypatch.setattr(test.app.state.generation_limiter, "allow", allow)
    if running:
        original = test.client.post(url, json=a)
        assert original.status_code == 202
        test.client.portal.call(test.store.claim, "original")
    else:
        # B is already in HTTP admission when A commits as the first writer.
        started, released = asyncio.Event(), asyncio.Event()
        original_prior = LlmSQLStore.prior
        key_b = UUID(b["operationId"])

        async def hold(self, owner, project, key, request_hash):
            found = await original_prior(self, owner, project, key, request_hash)
            if key == key_b and found is None:
                started.set()
                await asyncio.wait_for(released.wait(), 10)
            return found

        monkeypatch.setattr(LlmSQLStore, "prior", hold)
    if running:
        snapshot = test.snapshot()
        joined = test.post_lost(url, b)
    else:
        with ThreadPoolExecutor(1) as pool:
            waiting = pool.submit(test.post_lost, url, b)
            try:
                test.client.portal.call(lambda: asyncio.wait_for(started.wait(), 10))
                original = test.client.post(url, json=a)
                snapshot = test.snapshot()
            finally:
                test.client.portal.call(released.set)
            joined = waiting.result(timeout=15)
    assert joined.status_code == 202 and original.status_code == 202
    assert joined.json()["operationId"] == original.json()["operationId"]
    assert joined.headers["idempotency-key"] == b["operationId"]
    assert joined.json()["status"] == ("running" if running else "queued")
    with test.engine.connect() as connection:
        alias = connection.execute(
            text(
                "SELECT operation_id,request_hash FROM llm_command_aliases WHERE command_key=:key"
            ),
            {"key": UUID(b["operationId"])},
        ).one()
        assert str(alias.operation_id) == original.json()["operationId"]
        assert alias.request_hash == digest({**b, "draftId": draft["id"], "kind": "agreement"})
    for body in (b, a):
        replay = test.client.post(url, json=body)
        assert replay.status_code == 202 and replay.json() == joined.json()
        assert replay.headers["location"] == original.headers["location"]
        assert replay.headers["idempotency-key"] == body["operationId"]
    assert test.snapshot() == snapshot
    assert admissions == [str(test.control.owner)]


def test_agreement_alias_limit_serializes_joins_and_preserves_replay(llm_http):
    test = llm_http
    draft = test.prepare("agreement")
    url = f"/api/v2/drafts/{draft['id']}/agreement"
    primary = test.command(draft, "agreement")
    original = test.client.post(url, json=primary)
    assert original.status_code == 202
    aliases = [test.command(draft, "agreement") for _ in range(9)]
    for command in aliases:
        assert test.client.post(url, json=command).json() == original.json()
    contenders = [test.command(draft, "agreement") for _ in range(2)]
    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(lambda body: test.client.post(url, json=body), contenders))
    statuses = [response.status_code for response in responses]
    assert sorted(statuses) == [202, 429]
    winner = contenders[statuses.index(202)]
    assert test.client.post(url, json=winner).json() == original.json()
    assert test.client.post(url, json=aliases[0]).json() == original.json()
    assert test.client.post(url, json={**winner, "expectedRevision": "9"}).status_code == 409
    assert test.client.portal.call(test.worker().process_one)
    result = test.client.post(url, json=primary)
    assert result.status_code == 200
    assert test.client.post(url, json=winner).json() == result.json()
    with test.engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM llm_command_aliases")) == 10


@pytest.mark.parametrize("winner", ["agreement", "regenerate"])
def test_b05_one_key_cannot_be_primary_and_alias(llm_http, monkeypatch, winner):
    test = llm_http
    draft = test.prepare("agreement")
    base = f"/api/v2/drafts/{draft['id']}"
    parent = test.client.post(base + "/agreement", json=test.command(draft, "agreement"))
    assert parent.status_code == 202
    command = test.command(draft, winner)
    loser = "agreement" if winner == "regenerate" else "regenerate"
    original = LlmSQLStore.prior
    missed, release = asyncio.Event(), asyncio.Event()
    pause = True

    async def prior(self, *args):
        nonlocal pause
        found = await original(self, *args)
        if pause:
            pause = False
            assert found is None
            missed.set()
            await asyncio.wait_for(release.wait(), 10)
        return found

    monkeypatch.setattr(LlmSQLStore, "prior", prior)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(test.client.post, f"{base}/{loser}", json=command)
        try:
            test.client.portal.call(lambda: asyncio.wait_for(missed.wait(), 10))
            won = test.client.post(f"{base}/{winner}", json=command)
            assert won.status_code == 202
        finally:
            test.client.portal.call(release.set)
        rejected = pending.result(timeout=20)
    assert rejected.status_code == 409 and rejected.json()["error"] == "errors.operationMismatch"
    assert (won.json()["operationId"] == parent.json()["operationId"]) == (winner == "agreement")
    assert test.client.post(f"{base}/{winner}", json=command).json() == won.json()
    while test.client.portal.call(test.worker().process_one):
        pass
    test.control.owner = test.owners[1]
    other = test.prepare("agreement")
    reply = test.client.post(
        f"/api/v2/drafts/{other['id']}/{winner}",
        json={
            **command,
            "expectedRevision": other["revision"],
        },
    )
    assert reply.status_code == 202 and reply.json()["operationId"] != won.json()["operationId"]


def test_b06_alias_commit_failure_and_revision_boundary(llm_http, monkeypatch):
    test = llm_http
    draft = test.prepare("agreement")
    base = f"/api/v2/drafts/{draft['id']}"
    url = base + "/agreement"
    a = test.client.post(url, json=test.command(draft, "agreement"))
    b = test.command(draft, "agreement")
    assert a.status_code == 202

    async def fail(_work):
        raise OperationalError("before alias commit", None, OSError())

    with monkeypatch.context() as patch:
        patch.setattr(WorkflowUnitOfWork, "commit", fail)
        assert test.client.post(url, json=b).status_code == 500
    with test.engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM llm_command_aliases")) == 0
    linked = test.client.post(url, json=b)
    assert linked.status_code == 202 and linked.json() == a.json()
    edit = test.client.put(
        base,
        json={
            "operationId": str(uuid4()),
            "expectedRevision": draft["revision"],
            "patch": {"reply.text": "Manually edited reply"},
        },
    )
    assert edit.status_code == 200
    newest = edit.json()["draft"]
    rejected = test.client.post(url, json=test.command(newest, "agreement"))
    assert rejected.status_code == 409 and rejected.json()["error"] == "errors.draftConflict"
    with test.engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM llm_command_aliases")) == 1


@pytest.mark.parametrize("action", ["agreement", "translate"])
@pytest.mark.parametrize("limited", [False, True])
def test_e04_multistage_commands_use_one_budget(llm_http, action, limited):
    test = llm_http
    draft = test.prepare(
        action, with_agreement=action == "translate", repriced=action == "agreement"
    )
    if action == "translate":
        test.control.language = "es"
    url = f"/api/v2/drafts/{draft['id']}/{action}"
    draft_endpoint = url.rsplit("/", 1)[0]
    saved = test.client.get(draft_endpoint).json()["draft"]
    command = test.command(draft, action)
    before = len([row for row in test.operation_rows() if row["kind"] != "diagnostic"])
    accepted = test.client.post(url, json=command)
    assert accepted.status_code == 202, accepted.text
    oid = UUID(accepted.json()["operationId"])
    operation = test.client.portal.call(test.store.get, test.control.owner, oid)
    limit = operation["policy"]["maxCalls"]
    assert limit == (6 if action == "agreement" else 8)
    dispatched = {}

    async def on_request(request):
        with test.engine.connect() as connection:
            call = connection.execute(
                text(
                    "SELECT c.physical_index,o.spent+o.reserved AS total FROM provider_calls c "
                    "JOIN llm_operations o ON o.id=c.operation_id WHERE c.operation_id=:id "
                    "AND c.step_id=:step AND c.status='in_flight'"
                ),
                {"id": oid, "step": request.binding.step_id},
            ).one()
        assert call.total <= Decimal(operation["policy"]["maxCost"])
        dispatched[call.physical_index] = request.binding.step_id
        if not limited:
            return "unavailable" if len(dispatched) == 1 else None
        # The estimate succeeds on send five. Translation stages may run in either order.
        if request.semantic_attempt <= 2:
            attempts = list(dispatched.values()).count(request.binding.step_id)
            return "unavailable" if attempts % 2 else "invalid"
        return None

    test.control.on_request = on_request
    initial = len(test.control.calls)
    assert test.client.portal.call(test.worker().process_one)
    replay = test.client.post(url, json=command)
    with test.engine.connect() as connection:
        calls = connection.execute(
            text(
                "SELECT physical_index,step_id FROM provider_calls "
                "WHERE operation_id=:id ORDER BY physical_index"
            ),
            {"id": oid},
        ).all()
    assert len(test.control.calls) - initial == len(calls) == (limit if limited else 3)
    assert calls == [(index, dispatched[index]) for index in range(1, len(calls) + 1)]
    assert len(set(dispatched.values())) == 2
    final = test.client.portal.call(test.store.get, test.control.owner, oid)
    assert final["physical_calls"] == len(calls)
    assert final["spent"] + final["reserved"] <= Decimal(operation["policy"]["maxCost"])
    assert len(test.client.portal.call(test.store.steps, oid)) == 2
    assert len([row for row in test.operation_rows() if row["kind"] != "diagnostic"]) == before + 1
    current = test.client.get(draft_endpoint).json()["draft"]
    if limited:
        assert (
            replay.status_code == 502 and replay.json()["error"] == "errors.operationBudgetExceeded"
        ), replay.text
        assert current == saved
    else:
        assert replay.status_code == 200, replay.text
        assert int(current["revision"]) == int(draft["revision"]) + 1


@pytest.mark.parametrize("pricing_changed", [False, True])
def test_main_agreement_diagnostics_and_concurrency(disposable_url, pricing_changed):
    engine = create_engine(normalize_url(disposable_url))
    with engine.begin() as connection:
        migrate(connection, target="0005_llm_workflow")
        owner = connection.scalar(
            text(
                "INSERT INTO users(email,password_hash) VALUES "
                "('nonblocking@example.test','hash') RETURNING id"
            )
        )
        migrate(connection, target="head")

    async def exercise():
        database = Database(normalize_url(disposable_url))

        def factory():
            return WorkflowUnitOfWork(database.new_uow())

        workflow, store = WorkflowService(factory), LlmSQLStore(database.new_uow)
        operations = LlmOperations(
            factory,
            store,
            {
                "version": "workflow-policy-v1",
                "model": "gpt-5.4-nano",
                "inputRate": ".000001",
                "outputRate": ".000002",
                "maxCost": "1",
                "durationSeconds": 180,
            },
            language_selector=select,
        )
        project = await workflow.create_project(
            owner,
            {
                "operationId": str(uuid4()),
                "name": "Monitor",
                "industry": "Development",
                "scope": "Arrow and email alerts are excluded.",
                "startDate": "2026-10-01",
                "pricingModel": "hourly",
                "currency": "USD",
                "hourlyRate": "30.00",
                "fixedPrice": None,
            },
        )
        draft = await workflow.project_draft(owner, UUID(project["id"]))
        draft_id = UUID(draft["id"])
        draft = await workflow.save(
            owner,
            draft_id,
            {
                "operationId": str(uuid4()),
                "expectedRevision": draft["revision"],
                "changes": {"requestText": "Add Arrow and email alerts."},
            },
        )
        calls = []
        fail_agreement = False

        class Adapter:
            async def request(self, request, timeout):
                calls.append(request)
                assert request.schema_name != "semantic_review_v2"
                if request.schema_name == "change_order_v1" and fail_agreement:
                    raise RuntimeError("controlled agreement outage")
                else:
                    value = output(request.schema_name, "en", "en")
                    if request.schema_name == "reply_v1":
                        value["text"] += " Please confirm the separate proposal in writing."
                    if request.schema_name == "replies_v1":
                        value["warm"] += " Сроки согласуем отдельно."
                    if request.schema_name == "change_order_v1":
                        value["note"] = "This change order is a draft and is not legal advice."
                        value.pop("labels", None)
                return ProviderResponse(json.dumps(value), input_tokens=100, output_tokens=25)

        runner = StructuredStageRunner(ProviderGateway(store, Adapter()), store)
        worker = LlmWorker(factory, store, runner)

        async def admit(kind, current, **extra):
            body = {"operationId": str(uuid4()), "expectedRevision": current["revision"], **extra}
            pending = await operations.admit(owner, draft_id, kind, body)
            return pending, body

        pending, command = await admit("check", draft, locale="en")
        assert await worker.process_one()
        status = await operations.status(owner, UUID(pending["operationId"]))
        assert status["status"] == "succeeded", status
        assert [c.schema_name for c in calls] == ["analysis_v1", "replies_v1"]
        assert status["result"]["draft"]["draftDocument"]["changeOrder"] is None
        assert status["result"]["analysisRun"]["resultSnapshot"]["changeOrder"] is None
        assert len(await workflow.histories(owner, UUID(project["id"]))) == 1
        assert (await operations.admit(owner, draft_id, "check", command))[
            "operationId"
        ] == pending["operationId"]
        # Local diagnostics run after publication and make no provider requests.
        calls_before_diagnostics = len(calls)
        assert await worker.process_one(lane="diagnostic")
        assert (await operations.status(owner, UUID(pending["operationId"])))[
            "status"
        ] == "succeeded"
        assert (await workflow.draft(owner, draft_id))["draftDocument"]["reply"]["text"]
        assert len(calls) == calls_before_diagnostics
        assert (await operations.status(owner, UUID(pending["operationId"])))[
            "status"
        ] == "succeeded"
        # Explicit action only. Failure cannot erase the saved response/history.
        draft = await workflow.draft(owner, draft_id)
        await workflow.update_project(
            owner,
            UUID(project["id"]),
            {
                **project,
                "operationId": str(uuid4()),
                "expectedRevision": draft["revision"],
                "hourlyRate": "60.00" if pricing_changed else "30.00",
                "name": "Updated project",
                "clientName": "Updated client",
                "clientEmail": "updated@example.test",
                "endDate": "2026-12-31",
            },
        )
        draft = await workflow.draft(owner, draft_id)
        assert draft["analysisIsStale"] is False
        fail_agreement = True
        agreement, body = await admit("agreement", draft)
        await worker.process_one()
        assert (await operations.status(owner, UUID(agreement["operationId"])))[
            "status"
        ] == "failed"
        assert (await workflow.draft(owner, draft_id))["draftDocument"] == draft["draftDocument"]
        fail_agreement = False
        agreement, body = await admit("agreement", draft)
        duplicate, second_key = await admit("agreement", draft)
        assert duplicate["operationId"] == agreement["operationId"]
        # B01: a response lost after admission can be replayed from another session.
        assert await operations.admit(owner, draft_id, "agreement", second_key) == duplicate
        await worker.process_one()
        status = await operations.status(owner, UUID(agreement["operationId"]))
        assert status["status"] == "succeeded", status
        draft = await workflow.draft(owner, draft_id)
        assert (
            draft["draftDocument"]["changeOrder"]["note"]
            == "This change order is a draft and is not legal advice."
        )
        assert (await operations.admit(owner, draft_id, "agreement", body))[
            "operationId"
        ] == agreement["operationId"]
        assert (await operations.admit(owner, draft_id, "agreement", second_key))[
            "operationId"
        ] == agreement["operationId"]
        order = draft["draftDocument"]["changeOrder"]
        assert order["additionalCost"] == ("480.00" if pricing_changed else "240.00")
        assert order["projectName"] == "Updated project"
        assert order["clientName"] == "Updated client"
        assert order["clientEmail"] == "updated@example.test"
        assert order["endDate"] == "2026-12-31"
        from scope_guard.domain.change_orders.estimation import commercial_signature
        from scope_guard.services.drafts.workflow import generation_context

        current_project = await workflow.project(owner, UUID(project["id"]))
        provenance = draft["draftDocument"]["estimate"]
        assert provenance["estimateValid"] is True
        assert provenance["commercialSignature"] == commercial_signature(
            generation_context(project["id"], current_project), order["endDate"]
        )
        assert provenance["effectiveEndDate"] == order["endDate"]
        assert draft["analysisRun"]["projectSnapshot"]["name"] == "Monitor"
        assert draft["analysisRun"]["resultSnapshot"]["estimate"]["additionalCost"] == "240.00"
        calls_before_diagnostics = len(calls)
        assert await worker.process_one(lane="diagnostic")
        assert len(calls) == calls_before_diagnostics
        count = len(calls)
        reopened, _ = await admit("agreement", draft)
        assert (await operations.status(owner, UUID(reopened["operationId"])))[
            "status"
        ] == "succeeded"
        assert len(calls) == count
        with pytest.raises(WorkflowError):
            await operations.status(uuid4(), UUID(pending["operationId"]))
        # A rate-only edit can archive accepted manual terms without reclassification.
        manual = deepcopy(draft["draftDocument"])
        manual["changeOrder"].update(additionalCost="175.35", currency="USD", estimatedHours="2.50")
        draft = await workflow.save(
            owner,
            draft_id,
            {
                "operationId": str(uuid4()),
                "expectedRevision": draft["revision"],
                "changes": {"draftDocument": manual},
            },
        )
        await workflow.update_project(
            owner,
            UUID(project["id"]),
            {
                **project,
                "operationId": str(uuid4()),
                "expectedRevision": draft["revision"],
                "hourlyRate": "80.00",
                "currency": "EUR",
            },
        )
        draft = await workflow.draft(owner, draft_id)
        assert draft["analysisIsStale"] is False
        if not pricing_changed:
            # Durable free/paid edits change presentation without clearing source,
            # revising the original analysis/History, or dispatching generation.
            histories_before = deepcopy(await workflow.histories(owner, UUID(project["id"])))
            analysis_before = deepcopy(draft["analysisRun"])
            free_document = deepcopy(draft["draftDocument"])
            free_document["changeOrder"].update(
                noAdditionalCharge=True,
                rationale="2.5 hours × 80 EUR = 200 EUR.",
            )
            command = {
                "operationId": str(uuid4()),
                "expectedRevision": draft["revision"],
                "changes": {"draftDocument": free_document},
            }
            saved = await workflow.save(owner, draft_id, command)
            assert (await workflow.save(owner, draft_id, command))["revision"] == saved["revision"]
            reloaded = await workflow.draft(owner, draft_id)
            co = reloaded["draftDocument"]["changeOrder"]
            assert co == free_document["changeOrder"]
            assert co["additionalCost"] == "175.35" and co["currency"] == "USD"
            free = prepare_document(parse_editor(co))
            assert free.commercial[1].value == "No additional charge"
            assert all(row.label != free.label("rationale") for row in free.additional)
            with pytest.raises(WorkflowError, match="draftConflict"):
                await workflow.save(owner, draft_id, {**command, "operationId": str(uuid4())})
            paid_document = deepcopy(reloaded["draftDocument"])
            paid_document["changeOrder"]["noAdditionalCharge"] = False
            await workflow.save(
                owner,
                draft_id,
                {
                    "operationId": str(uuid4()),
                    "expectedRevision": reloaded["revision"],
                    "changes": {"draftDocument": paid_document},
                },
            )
            draft = await workflow.draft(owner, draft_id)
            paid = prepare_document(parse_editor(draft["draftDocument"]["changeOrder"]))
            assert paid.commercial[1].value == "175.35 USD"
            assert any(row.value == co["rationale"] for row in paid.additional)
            assert draft["analysisRun"] == analysis_before
            assert await workflow.histories(owner, UUID(project["id"])) == histories_before
            assert len(calls) == count
        archived = await workflow.complete(
            owner, draft_id, {"operationId": str(uuid4()), "expectedRevision": draft["revision"]}
        )
        assert (
            archived["checkSnapshot"]["draftDocument"]["changeOrder"]["additionalCost"] == "175.35"
        )
        # Reopen the automatic History result with its latest saved materials, no generation.
        first_history = (await workflow.histories(owner, UUID(project["id"])))[-1]
        reopened = await workflow.reopen_history(
            owner,
            UUID(first_history["id"]),
            {"operationId": str(uuid4()), "expectedRevision": draft["revision"]},
        )
        assert reopened["draftDocument"]["changeOrder"]["additionalCost"] == "175.35"
        assert len(calls) == count
        draft = await workflow.draft(owner, draft_id)
        await workflow.update_project(
            owner,
            UUID(project["id"]),
            {
                **project,
                "operationId": str(uuid4()),
                "expectedRevision": draft["revision"],
                "scope": "A genuinely changed scope",
            },
        )
        draft = await workflow.draft(owner, draft_id)
        assert draft["analysisIsStale"] is True
        with pytest.raises(WorkflowError, match="analysisStale"):
            await workflow.complete(
                owner,
                draft_id,
                {"operationId": str(uuid4()), "expectedRevision": draft["revision"]},
            )
        # A real admission/worker/provider round trip preserves all other saved state.
        before = deepcopy(draft)
        regen_ok, regen_command = await admit("regenerate", draft)
        frozen_row = await store.get(owner, UUID(regen_ok["operationId"]))
        frozen_before = deepcopy(frozen_row["frozen_input"])
        assert frozen_before["currentCommercialTerms"]["additionalCost"] == "175.35"
        assert frozen_before["currentCommercialTerms"]["currency"] == "USD"
        assert await worker.process_one()
        assert (await operations.status(owner, UUID(regen_ok["operationId"])))[
            "status"
        ] == "succeeded"
        sent = json.loads(next(m["content"] for m in calls[-1].messages if m["role"] == "user"))
        assert sent["currentCommercialTerms"] == frozen_before["currentCommercialTerms"]
        assert sent["scopeContext"]["scope"] == frozen_before["project"]["scope"]
        assert "genuinely changed" not in sent["scopeContext"]["scope"]
        draft = await workflow.draft(owner, draft_id)
        tone = before["draftDocument"]["reply"]["tone"]
        expected_document = deepcopy(before["draftDocument"])
        expected_document["reply"]["text"] = (
            output("reply_v1", "en", "en")["text"]
            + " Please confirm the separate proposal in writing."
        )
        expected_document["reply"]["generated"][tone] = expected_document["reply"]["text"]
        assert draft["draftDocument"]["reply"]["text"] != before["draftDocument"]["reply"]["text"]
        assert draft["draftDocument"] == expected_document
        assert draft["lastAnalysisRunId"] == before["lastAnalysisRunId"]
        count_before_replay = len(calls)
        replay = await operations.admit(owner, draft_id, "regenerate", regen_command)
        assert replay["operationId"] == regen_ok["operationId"]
        assert not await worker.process_one()
        assert len(calls) == count_before_replay
        assert (await store.get(owner, UUID(regen_ok["operationId"])))[
            "frozen_input"
        ] == frozen_before

        # Late regeneration uses historical scope but cannot overwrite a newer edit.
        regen, _ = await admit("regenerate", draft)
        changed = deepcopy(draft["draftDocument"])
        changed["reply"]["text"] = "New manual reply"
        await workflow.save(
            owner,
            draft_id,
            {
                "operationId": str(uuid4()),
                "expectedRevision": draft["revision"],
                "patch": {"reply.text": "New manual reply"},
            },
        )
        await worker.process_one()
        assert (await operations.status(owner, UUID(regen["operationId"])))["status"] == "failed"
        assert (await workflow.draft(owner, draft_id))["draftDocument"] == changed
        # Drain owned diagnostics; none can write documents or re-dispatch after restart.
        while await worker.process_one(lane="diagnostic"):
            pass
        assert (await workflow.draft(owner, draft_id))["draftDocument"] == changed
        total_calls = len(calls)
        assert not await LlmWorker(factory, store, runner).process_one(lane="diagnostic")
        assert len(calls) == total_calls
        async with database.new_uow() as work:
            diagnostic_rows = (
                (
                    await work.session.execute(
                        text(
                            "SELECT s.accepted_result FROM llm_steps s JOIN llm_operations o "
                            "ON o.id=s.operation_id WHERE o.kind='diagnostic' "
                            "AND s.stage_key LIKE '%_diagnostic'"
                        )
                    )
                )
                .scalars()
                .all()
            )
            observations = [item for row in diagnostic_rows if row for item in row["observations"]]
            assert any(o["outcome"] == "finding" for o in observations)
            assert all(o["rule"] != "semantic_review" for o in observations)
            assert not any(o["outcome"] == "diagnostic_error" for o in observations)
            assert all("candidate.text" not in json.dumps(o) for o in observations)
            assert (
                await work.session.scalar(
                    text(
                        "SELECT count(*) FROM llm_operations WHERE kind='check' AND status='failed'"
                    )
                )
                == 0
            )
        await database.close()

    try:
        asyncio.run(exercise())
    finally:
        engine.dispose()
