"""ANY-663 state/accounting tests exclusively on owned disposable PostgreSQL."""

import asyncio
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from integration.test_llm_api import llm_http as llm_http
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from scope_guard.database.migrations import migrate
from scope_guard.database.repositories.llm import LlmSQLStore
from scope_guard.database.repositories.workflow import WorkflowUnitOfWork
from scope_guard.database.schema_verification import SchemaCompatibilityError
from scope_guard.database.session import Database, normalize_url
from scope_guard.integrations.llm.detection import select
from scope_guard.integrations.llm.gateway import (
    Binding,
    GatewayFailure,
    ProviderRequest,
    ProviderResponse,
)
from scope_guard.services.drafts.workflow import WorkflowService
from scope_guard.services.llm.operations import LlmOperations

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("action", ["analyses", "estimate"])
def test_a10_admission_rollback_leaves_no_durable_work(llm_http, monkeypatch, action):
    test = llm_http
    draft = test.prepare(action)
    command = test.command(draft, action)
    url = f"/api/v2/drafts/{draft['id']}/{action}"

    def counts():
        with test.engine.connect() as connection:
            return tuple(
                connection.scalar(text(f"SELECT count(*) FROM {table}"))
                for table in (
                    "llm_operations",
                    "llm_steps",
                    "analysis_runs",
                    "activity_events",
                )
            )

    original = counts()

    async def unavailable(_work):
        raise OperationalError("before admission commit", None, OSError())

    with monkeypatch.context() as patch:
        patch.setattr(WorkflowUnitOfWork, "commit", unavailable)
        failure = test.client.post(url, json=command)
        assert failure.status_code == 500
    assert counts() == original
    accepted = test.client.post(url, json=command)
    assert accepted.status_code == 202, accepted.text
    assert accepted.json()["status"] == "queued"
    assert test.read_status(accepted.headers["location"])["status"] == "queued"
    observed = counts()
    assert observed[0] == original[0] + 1 and observed[2] == original[2] + 1


def test_durable_idempotency_fencing_and_unknown_cost(disposable_url):
    engine = create_engine(normalize_url(disposable_url))
    with engine.begin() as connection:
        migrate(connection, target="0005_llm_workflow")
        owner = connection.scalar(
            text(
                "INSERT INTO users(email,password_hash) VALUES "
                "('any663@example.test','hash') RETURNING id"
            )
        )
        migrate(connection, target="0005_llm_workflow")

    async def exercise():
        database = Database(normalize_url(disposable_url))

        def factory():
            return WorkflowUnitOfWork(database.new_uow())

        store = LlmSQLStore(database.new_uow)
        workflow = WorkflowService(factory)
        project = await workflow.create_project(
            owner,
            {
                "operationId": str(uuid4()),
                "name": "Price monitor",
                "industry": "Development",
                "scope": "DigiKey and Mouser; Arrow and email alerts are excluded.",
                "startDate": "2026-10-01",
                "pricingModel": "hourly",
                "currency": "USD",
                "hourlyRate": "30.00",
                "fixedPrice": None,
            },
        )
        draft = await workflow.project_draft(owner, UUID(project["id"]))
        draft = await workflow.save(
            owner,
            UUID(draft["id"]),
            {
                "operationId": str(uuid4()),
                "expectedRevision": draft["revision"],
                "changes": {"requestText": "Please add Arrow and email alerts."},
            },
        )
        policy = {
            "model": "gpt-5.4-nano",
            "inputRate": "0.000001",
            "outputRate": "0.000002",
            "maxCost": "1.00",
            "maxCalls": 12,
            "durationSeconds": 180,
            "priceSource": "test conservative bound",
            "version": "test-v1",
        }
        operations = LlmOperations(factory, store, policy, language_selector=select)
        command = {
            "operationId": str(uuid4()),
            "expectedRevision": draft["revision"],
            "locale": "ru",
        }
        pending = await operations.admit(owner, UUID(draft["id"]), "check", command)
        repeated = await operations.admit(owner, UUID(draft["id"]), "check", command)
        assert repeated["operationId"] == pending["operationId"]
        with pytest.raises(Exception, match="operationMismatch"):
            await operations.admit(owner, UUID(draft["id"]), "check", {**command, "locale": "en"})
        # Reading does not execute or acquire a lease.
        read = await operations.status(owner, UUID(pending["operationId"]))
        assert read["status"] == "queued"
        claim = await store.claim("test-worker")
        steps = await store.steps(claim["id"])
        binding = Binding(claim["id"], steps[0]["id"], claim["epoch"], policy["model"], "medium")
        request = ProviderRequest(
            binding,
            1,
            [{"role": "user", "content": "frozen request"}],
            {"type": "object"},
            "test",
            60,
        )
        call = await store.reserve(request, 1)
        await store.complete(
            call, response=ProviderResponse("{}", model=policy["model"], provider="openai")
        )
        observed = await store.call(call)
        assert observed["input_tokens"] is None and observed["reported_cost"] is None
        assert observed["estimated_cost"] is None
        assert observed["reserved_cost"] > Decimal(0)
        # Simulated process interruption consumes, rather than resets, the reservation.
        async with database.new_uow() as work:
            await work.session.execute(
                text(
                    "UPDATE llm_operations SET lease_expires_at="
                    "now()-interval '1 second' WHERE id=:id"
                ),
                {"id": claim["id"]},
            )
            await work.commit()
        replacement = await store.claim("replacement")
        assert replacement["epoch"] > claim["epoch"]
        with pytest.raises(GatewayFailure, match="operationLeaseLost"):
            await store.reserve(request, 2)
        assert not await store.renew(claim["id"], claim["epoch"])
        with pytest.raises(Exception, match="analysisNotFound"):
            await operations.status(uuid4(), claim["id"])
        next_binding = Binding(
            replacement["id"], binding.step_id, replacement["epoch"], policy["model"], "medium"
        )
        breached = await store.reserve(
            ProviderRequest(next_binding, 2, request.messages, request.schema, "test", 60), 1
        )
        await store.complete(
            breached, response=ProviderResponse("{}", reported_cost=Decimal(".50"))
        )
        observed = await store.get(owner, claim["id"])
        assert observed["spent"] < Decimal(policy["maxCost"]) and observed["status"] == "failed"
        assert observed["error"]["code"] == "errors.operationBudgetExceeded"
        assert (await store.call(breached))["error"]["code"] == "providerCostBoundExceeded"
        with pytest.raises(GatewayFailure, match="operationLeaseLost"):
            await store.reserve(
                ProviderRequest(next_binding, 3, request.messages, request.schema, "test", 60), 1
            )
        assert await store.claim("after-budget-failure") is None
        await database.close()

    asyncio.run(exercise())
    engine.dispose()


def test_d04_stale_worker_cannot_write_after_takeover(llm_http):
    test = llm_http
    draft = test.prepare("analyses")
    url = f"/api/v2/drafts/{draft['id']}/analyses"
    command = test.command(draft, "analyses")
    accepted = test.client.post(url, json=command)
    assert accepted.status_code == 202
    old = test.worker()
    new = test.worker()

    async def takeover():
        claim = await old.store.claim(old.worker_id)
        step = (await old.store.steps(claim["id"]))[0]
        binding = Binding(
            claim["id"], step["id"], claim["epoch"], claim["policy"]["model"], "medium"
        )
        await old.store.abandon(claim["id"], claim["epoch"])
        replacement = await new.store.claim(new.worker_id)
        assert replacement["id"] == claim["id"] and replacement["epoch"] == claim["epoch"] + 1
        before = test.snapshot()
        with pytest.raises(GatewayFailure, match="operationLeaseLost"):
            await old.store.accept(binding, {"stale": True})
        await old.store.fail(claim["id"], claim["epoch"], "analysisInvalid")
        with pytest.raises(GatewayFailure, match="operationLeaseLost"):
            async with old.factory() as work:
                await work.llm.publish(claim, {"stale": True})
        assert test.snapshot() == before
        await new.execute(replacement)

    test.client.portal.call(takeover)
    result = test.read_status(accepted.headers["location"])
    assert result["status"] == "succeeded"
    replay = test.client.post(url, json=command)
    assert replay.status_code == 200 and replay.json() == result["result"]
    assert len(test.snapshot()["history_entries"]) == 1
    assert not test.client.portal.call(old.process_one)


@pytest.mark.parametrize("outcome", ["late", "deadline", "overrun"])
def test_e02_e05_late_accounting_after_interruption(llm_http, outcome):
    test = llm_http
    draft = test.prepare("estimate")
    url = f"/api/v2/drafts/{draft['id']}/estimate"
    command = test.command(draft, "estimate")
    accepted = test.client.post(url, json=command)
    assert accepted.status_code == 202, accepted.text
    location = accepted.headers["location"]

    async def interrupt():
        store = test.store
        claim = await store.claim("original")
        (step,) = await store.steps(claim["id"])
        binding = Binding(claim["id"], step["id"], claim["epoch"], "gpt-5.4-nano", "medium")
        await store.freeze_stage(binding, claim["input_hash"])
        request = ProviderRequest(
            binding, 1, [{"role": "user", "content": "estimate"}], {"type": "object"}, "test", 60
        )
        call = await store.reserve(request, 1)
        before = await store.get(test.control.owner, claim["id"])
        if outcome == "overrun":
            await store.complete(
                call, response=ProviderResponse("{}", reported_cost=Decimal(".50"))
            )
        else:
            await store.abandon(claim["id"], claim["epoch"])
        return claim, call, before

    claim, call, before = test.client.portal.call(interrupt)
    if outcome == "deadline":
        with test.engine.begin() as connection:
            connection.execute(
                text("UPDATE llm_operations SET deadline_at=now() WHERE id=:id"),
                {"id": claim["id"]},
            )
    replacement = test.client.portal.call(test.store.claim, "replacement")
    suspended = test.client.portal.call(test.store.get, test.control.owner, claim["id"])
    unknown = test.client.portal.call(test.store.call, call)
    if outcome != "late":
        code = (
            "errors.operationDeadlineExceeded"
            if outcome == "deadline"
            else "errors.operationBudgetExceeded"
        )
        assert replacement is None
        assert not test.client.portal.call(test.worker().process_one)
        replay = test.client.post(url, json=command)
        assert replay.status_code == 502 and replay.json()["error"] == code
        failed = test.read_status(location)
        assert failed["status"] == "failed" and failed["result"] is None
        assert failed["error"]["code"] == code
        assert test.client.get(url.rsplit("/", 1)[0]).json()["draft"] == draft
        if outcome == "overrun":
            assert unknown["reported_cost"] == suspended["spent"] == Decimal(".50")
            assert suspended["reserved"] == 0
            return
    assert unknown["status"] == "unknown"
    assert unknown["error"]["code"] == "providerOutcomeUnknown"
    assert suspended["reserved"] == before["reserved"]
    if outcome == "late":
        assert replacement["epoch"] > claim["epoch"]

        async def account():
            for _ in range(2):
                await test.store.complete(
                    call, response=ProviderResponse("{}", reported_cost=Decimal(".0001"))
                )

        test.client.portal.call(account)
        settled = test.client.portal.call(test.store.get, test.control.owner, claim["id"])
        (step,) = test.client.portal.call(test.store.steps, claim["id"])
        assert settled["reserved"] == before["reserved"] - unknown["reserved_cost"]
        assert settled["spent"] == before["spent"] + Decimal(".0001")
        assert settled["result"] is None and not step["candidate"]

        async def publish_replacement():
            binding = Binding(
                claim["id"], step["id"], replacement["epoch"], "gpt-5.4-nano", "medium"
            )
            await test.store.accept(
                binding,
                {
                    "estimatedHours": "8",
                    "additionalCost": "240.00",
                    "currency": "USD",
                    "rationale": "Eight hours at the agreed rate.",
                },
            )
            await test.worker().execute(replacement)

        test.client.portal.call(publish_replacement)
        published = test.read_status(location)
        assert published["status"] == "succeeded"
        assert test.client.post(url, json=command).json() == published["result"]
        test.client.portal.call(account)
        assert test.read_status(location) == published
        assert (
            test.client.portal.call(test.store.get, test.control.owner, claim["id"])["spent"]
            == settled["spent"]
        )


def test_llm_migration_rejects_changed_money_type(disposable_url):
    engine = create_engine(normalize_url(disposable_url))
    with engine.begin() as connection:
        migrate(connection, target="0005_llm_workflow")
        connection.exec_driver_sql(
            "ALTER TABLE provider_calls ALTER COLUMN reported_cost TYPE double precision"
        )
    with pytest.raises(SchemaCompatibilityError):
        with engine.begin() as connection:
            migrate(connection, target="0005_llm_workflow")
    engine.dispose()
