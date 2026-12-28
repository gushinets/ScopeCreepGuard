"""Worker owns execution and publication independently of the admitting request."""

import asyncio
from uuid import UUID, uuid4

import pytest
from integration.test_llm_api import COMMAND_VARIANTS
from integration.test_llm_api import llm_http as llm_http
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from scope_guard.database.migrations import migrate
from scope_guard.database.repositories.llm import LlmSQLStore
from scope_guard.database.repositories.workflow import WorkflowUnitOfWork
from scope_guard.database.session import Database, normalize_url
from scope_guard.domain.change_orders.constants import LABEL_KEYS
from scope_guard.integrations.llm.detection import select
from scope_guard.services.drafts.workflow import WorkflowService
from scope_guard.services.llm.operations import LlmOperations
from scope_guard.services.llm.worker import LlmWorker

pytestmark = pytest.mark.integration


def test_d06_corrupt_frozen_input_fails_before_dispatch(llm_http):
    test = llm_http
    draft = test.prepare("analyses")
    url = f"/api/v2/drafts/{draft['id']}/analyses"
    command = test.command(draft, "analyses")
    accepted = test.client.post(url, json=command)
    oid = UUID(accepted.json()["operationId"])
    with test.engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE llm_operations SET frozen_input="
                "jsonb_set(frozen_input,'{request}','\"changed\"') WHERE id=:id"
            ),
            {"id": oid},
        )
    assert test.client.portal.call(test.worker().process_one)
    replay = test.client.post(url, json=command)
    assert (
        replay.status_code == 502 and replay.json()["error"] == "errors.workflowVersionUnavailable"
    )
    observed = test.client.get(accepted.headers["location"]).json()
    assert observed["status"] == "failed" and observed["result"] is None
    assert not test.control.calls
    assert test.client.get(url.rsplit("/", 1)[0]).json()["draft"] == draft


@pytest.mark.parametrize("action,variant", COMMAND_VARIANTS)
@pytest.mark.parametrize("fault", ["before_publish", "lost_commit", "late_edit"])
def test_d01_d03_d05_restart_publication(llm_http, monkeypatch, action, variant, fault):
    check_restart_publication(llm_http, monkeypatch, action, variant, fault)


def check_restart_publication(test, monkeypatch, action, variant, fault):
    draft = test.prepare(
        action,
        with_agreement=action == "translate" and variant,
        repriced=action == "agreement" and variant,
    )
    if action == "translate":
        test.control.language = "es"
    url = f"/api/v2/drafts/{draft['id']}/{action}"
    command = test.command(draft, action)
    accepted = test.client.post(url, json=command)
    assert accepted.status_code == 202, accepted.text
    location = accepted.headers["location"]
    oid = UUID(accepted.json()["operationId"])
    worker = test.worker()
    publish_name = "publish_check" if action == "analyses" else "publish_document"
    publish = getattr(worker, publish_name)

    def snapshot():
        rows = test.snapshot()
        return (
            rows["drafts"],
            rows["draft_revisions"],
            rows["history_entries"],
            rows["activity_events"],
            [r for r in rows["analysis_runs"] if r["status"] == "succeeded"],
            [r for r in rows["llm_operations"] if r["kind"] == "diagnostic"],
        )

    async def interrupted(*args):
        if fault == "lost_commit":
            await publish(*args)
        raise OperationalError("controlled disconnect", None, OSError())

    before = snapshot()
    if fault == "rolled_back":
        original_commit = WorkflowUnitOfWork.commit

        async def rollback(work):
            operation = await work.llm.session.scalar(
                text("SELECT status FROM llm_operations WHERE id=:id"), {"id": oid}
            )
            if operation == "succeeded":
                raise OperationalError("before commit", None, OSError())
            await original_commit(work)

        with monkeypatch.context() as patch:
            patch.setattr(WorkflowUnitOfWork, "commit", rollback)
            assert not test.client.portal.call(worker.process_one)
    else:
        monkeypatch.setattr(worker, publish_name, interrupted)
        assert not test.client.portal.call(worker.process_one)
    steps = test.client.portal.call(test.store.steps, oid)
    assert steps and all(step["status"] == "accepted" for step in steps)
    interrupted_row = next(row for row in test.operation_rows() if row["id"] == oid)
    calls = list(test.control.calls)
    if fault == "lost_commit":
        committed = test.snapshot()
        assert not test.client.portal.call(test.worker().process_one)
        assert test.snapshot() == committed
    else:
        assert snapshot() == before
        assert interrupted_row["result"] is None
        if fault == "late_edit":
            edited = test.save(draft, requestText="A later manual request.")
        assert test.client.portal.call(test.worker().process_one)
        recovered = next(row for row in test.operation_rows() if row["id"] == oid)
        assert recovered["epoch"] > interrupted_row["epoch"]
        assert [
            (step["id"], step["accepted_result"])
            for step in test.client.portal.call(test.store.steps, oid)
        ] == [(step["id"], step["accepted_result"]) for step in steps]
    assert test.control.calls == calls
    published = test.snapshot()
    read = test.client.get(location)
    assert read.status_code == 200
    status = read.json()
    replay = test.client.post(url, json=command)
    assert test.snapshot() == published
    after = snapshot()
    if fault == "late_edit":
        assert test.client.get(url.rsplit("/", 1)[0]).json()["draft"] == edited
        if action != "analyses":
            assert status["status"] == "failed"
            assert replay.json()["operationId"] == str(oid)
            assert replay.status_code == 409 and replay.json()["error"] == "errors.draftConflict"
            assert len(after[1]) == len(before[1]) + 1
            assert after[2] == before[2]
            assert after[5] == before[5]
            return
        assert status["result"]["applied"] is False
        assert status["result"]["draft"] is None
    assert len(after[1]) == len(before[1]) + 1
    assert len(after[2]) == len(before[2]) + (action == "analyses")
    assert len(after[4]) == len(before[4]) + (action in ("analyses", "estimate"))
    assert len(after[5]) == len(before[5]) + 1
    if action == "analyses":
        entry = next(row for row in after[2] if row["id"] == status["result"]["historyEntryId"])
        assert str(entry["source_draft_revision"]) == draft["revision"]
    assert status["status"] == "succeeded", status
    assert replay.status_code == 200 and replay.json() == status["result"]
    events = [
        row["event_type"]
        for row in after[3]
        if row["project_id"] == draft["projectId"]
        and row["operation_id"] == command["operationId"]
        and not row["event_type"].endswith(".requested")
    ]
    assert (
        events
        == {
            "analyses": ["check.completed"],
            "regenerate": ["reply.regenerated"],
            "translate": ["translation.completed"],
            "estimate": ["estimate.completed"],
            "agreement": [],
        }[action]
    )
    if action == "analyses":
        assert status["result"]["applied"] == (fault != "late_edit")
    else:
        saved = replay.json()["draft"]
        assert saved["lastAnalysisRunId"] == draft["lastAnalysisRunId"]
        document = saved["draftDocument"]
        previous = draft["draftDocument"]
        order = document["changeOrder"]
        if action == "regenerate":
            reply = document["reply"]
            assert reply["tone"] == "warm"
            assert reply["text"] == reply["generated"]["warm"] != previous["reply"]["text"]
            assert reply["generated"] == {**previous["reply"]["generated"], "warm": reply["text"]}
        elif action == "translate":
            assert document["reply"]["language"] == "es"
            if variant:
                assert order["language"] == "es"
                for field in ("additionalCost", "currency", "estimatedHours"):
                    assert order[field] == previous["changeOrder"][field]
        elif action == "estimate":
            assert (order["additionalCost"], order["currency"]) == ("175.35", "USD")
            assert order["note"] == "Keep this manual note."
        else:
            assert order["additionalCost"] == ("480.00" if variant else "240.00")
            assert order["currency"] == "USD"


@pytest.mark.parametrize(
    "action,first", [("analyses", "analysis"), ("translate", "replies"), ("agreement", "estimate")]
)
def test_d01_restarts_from_first_accepted_stage(llm_http, monkeypatch, action, first):
    test = llm_http
    draft = test.prepare(
        action, with_agreement=action == "translate", repriced=action == "agreement"
    )
    if action == "translate":
        test.control.language = "es"
    url = f"/api/v2/drafts/{draft['id']}/{action}"
    command = test.command(draft, action)
    accepted = test.client.post(url, json=command)
    assert accepted.status_code == 202, accepted.text
    oid = UUID(accepted.json()["operationId"])
    worker = test.worker()
    stage = worker.stage

    async def stop_after_first(operation, name, facts):
        if name != first:
            await asyncio.Event().wait()
        await stage(operation, name, facts)
        raise OperationalError("interrupt after first accepted stage", None, OSError())

    monkeypatch.setattr(worker, "stage", stop_after_first)
    assert not test.client.portal.call(worker.process_one)
    partial = {
        record["stage_key"]: record for record in test.client.portal.call(test.store.steps, oid)
    }
    assert partial[first]["status"] == "accepted"
    assert sum(record["status"] == "accepted" for record in partial.values()) == 1
    prior_calls = len(test.control.calls)
    epoch = test.client.portal.call(test.store.get, test.control.owner, oid)["epoch"]
    assert test.client.portal.call(test.worker().process_one)
    assert len(test.control.calls) == prior_calls + 1
    assert test.client.portal.call(test.store.get, test.control.owner, oid)["epoch"] > epoch
    finished = {
        record["stage_key"]: record for record in test.client.portal.call(test.store.steps, oid)
    }
    assert finished[first]["accepted_result"] == partial[first]["accepted_result"]
    assert finished[first]["id"] == partial[first]["id"]
    assert all(record["status"] == "accepted" for record in finished.values())
    assert test.client.post(url, json=command).status_code == 200


@pytest.mark.parametrize("target", ["0007_nonblocking_llm", "head"])
def test_worker_publishes_once_and_preserves_late_edit(disposable_url, target):
    engine = create_engine(normalize_url(disposable_url))
    with engine.begin() as connection:
        migrate(connection, target="0005_llm_workflow")
        owner = connection.scalar(
            text(
                "INSERT INTO users(email,password_hash) VALUES "
                "('worker@example.test','hash') RETURNING id"
            )
        )
        migrate(connection, target=target)

    async def exercise():
        database = Database(normalize_url(disposable_url))

        def factory():
            return WorkflowUnitOfWork(database.new_uow())

        workflow, store = WorkflowService(factory), LlmSQLStore(database.new_uow)
        policy = {
            "model": "gpt-5.4-nano",
            "inputRate": ".000001",
            "outputRate": ".000002",
            "maxCost": "1",
            "durationSeconds": 180,
            "version": "workflow-policy-v1",
        }
        project = await workflow.create_project(
            owner,
            {
                "operationId": str(uuid4()),
                "name": "Historical project",
                "industry": "Development",
                "startDate": "2026-10-01",
                "scope": "Arrow and email are excluded.",
                "currency": "USD",
                "pricingModel": "hourly",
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
        operations = LlmOperations(factory, store, policy, language_selector=select)
        command = {
            "operationId": str(uuid4()),
            "expectedRevision": draft["revision"],
            "locale": "en",
        }
        pending = await operations.admit(owner, draft_id, "check", command)
        stages = []

        class Runner:
            async def diagnose(self, operation):
                await store.finish_diagnostics(operation)

            async def run(self, binding, stage, facts, record):
                stages.append(stage)
                if stage == "reply":
                    return {"text": "The additional scope requires approval."}
                if stage == "estimate":
                    return {
                        "estimatedHours": "8",
                        "additionalCost": "240.00",
                        "currency": "USD",
                        "rationale": "Eight hours at thirty dollars.",
                    }
                if stage == "analysis":
                    assert database.engine.pool.checkedout() == 0
                    return {
                        "verdict": "out_of_scope",
                        "confidence": 95,
                        "summary": "The client asks for additional work.",
                        "reasoning": "Arrow and email are excluded.",
                        "citations": ["Arrow and email are excluded."],
                        "suggestion": "Prepare a separate estimate.",
                        "hasAdditionalWork": True,
                        "estimatedHours": 8,
                        "additionalCost": "240.00",
                        "currency": "USD",
                    }
                if stage == "replies":
                    return {
                        "scopePosition": "out_of_scope",
                        **dict.fromkeys(
                            ("warm", "neutral", "firm"),
                            "These additions are outside the agreed scope "
                            "and require a separate estimate.",
                        ),
                    }
                return {
                    "scopePosition": "out_of_scope",
                    "applicable": True,
                    "description": "Add Arrow and email alerts.",
                    "timelineImpact": "Subject to separate approval.",
                    "rationale": "Eight additional hours at the agreed hourly rate.",
                    "note": "This is a draft, not legal advice.",
                    "additionalTerms": "",
                    "labels": dict.fromkeys(LABEL_KEYS, "Change order"),
                }

        # Originating HTTP request has finished. A separate worker claims from PostgreSQL.
        worker = LlmWorker(factory, store, Runner())
        assert await worker.process_one()
        status = await operations.status(owner, UUID(pending["operationId"]))
        assert status["status"] == "succeeded"
        assert set(stages) == {"analysis", "replies"}
        assert status["result"]["applied"] is True
        histories = await workflow.histories(owner, UUID(project["id"]))
        assert len(histories) == 1
        # A separate queued diagnostic job does not change user-operation status.
        assert await worker.process_one(lane="diagnostic")
        assert (await operations.admit(owner, draft_id, "check", command))[
            "operationId"
        ] == pending["operationId"]

        # Another command may create a check, but cannot replace a later request/edit.
        draft = await workflow.draft(owner, draft_id)
        pending = await operations.admit(
            owner,
            draft_id,
            "check",
            {**command, "operationId": str(uuid4()), "expectedRevision": draft["revision"]},
        )
        changed = await workflow.save(
            owner,
            draft_id,
            {
                "operationId": str(uuid4()),
                "expectedRevision": draft["revision"],
                "changes": {"requestText": "A newer request."},
            },
        )
        assert await worker.process_one()
        status = await operations.status(owner, UUID(pending["operationId"]))
        assert status["status"] == "succeeded" and status["result"]["applied"] is False
        assert (await workflow.draft(owner, draft_id))["requestText"] == changed["requestText"]
        assert len(await workflow.histories(owner, UUID(project["id"]))) == 2
        history = (await workflow.histories(owner, UUID(project["id"])))[-1]
        reopened = await workflow.reopen_history(
            owner,
            UUID(history["id"]),
            {"operationId": str(uuid4()), "expectedRevision": changed["revision"]},
        )
        assert reopened["requestText"] == "Add Arrow and email alerts."
        assert reopened["draftDocument"]["reply"]["language"] == "en"
        assert (await workflow.history(owner, UUID(history["id"])))["checkSnapshot"] == history[
            "checkSnapshot"
        ]
        if target == "head":
            for _ in range(3):
                await workflow.evaluate(
                    owner, UUID(history["analysisRunId"]), {"accuracy": "correct"}
                )
            await workflow.evaluate(
                owner, UUID(history["analysisRunId"]), {"accuracy": "debatable"}
            )
            async with database.new_uow() as work:
                events = (
                    (
                        await work.session.execute(
                            text("SELECT * FROM activity_events WHERE event_type='check.completed'")
                        )
                    )
                    .mappings()
                    .all()
                )
                assert len(events) == 2
                assert {e["payload"]["applied"] for e in events} == {True, False}
                assert all(e["history_entry_id"] and e["actor_type"] == "system" for e in events)
                assert (
                    await work.session.scalar(
                        text(
                            "SELECT count(*) FROM activity_events "
                            "WHERE event_type='evaluation.changed'"
                        )
                    )
                    == 2
                )
                assert await work.session.scalar(text("SELECT count(*) FROM evaluation_cases")) == 1
            for kind in ("agreement", "regenerate", "translate", "estimate"):
                latest = await workflow.draft(owner, draft_id)
                admitted = await operations.admit(
                    owner,
                    draft_id,
                    kind,
                    {
                        "operationId": str(uuid4()),
                        "expectedRevision": latest["revision"],
                        "language": "ru",
                    },
                )
                assert await worker.process_one()
                outcome = await operations.status(owner, UUID(admitted["operationId"]))
                assert outcome["status"] == "succeeded", outcome
            async with database.new_uow() as work:
                names = (
                    (await work.session.execute(text("SELECT event_type FROM activity_events")))
                    .scalars()
                    .all()
                )
                for name in ("reply.regenerated", "translation.completed", "estimate.completed"):
                    assert names.count(name) == 1
                metrics = (
                    (
                        await work.session.execute(
                            text(
                                "SELECT * FROM marketing_metrics "
                                "WHERE report_date=(now() AT TIME ZONE 'UTC')::date"
                            )
                        )
                    )
                    .mappings()
                    .one()
                )
                assert metrics["check_succeeded"] == 2
                assert metrics["regeneration_succeeded"] == 1
                assert metrics["translation_succeeded"] == 1
                assert metrics["estimate_succeeded"] == 1
                # Preparation stays in the ledger; the KPI covers four product kinds.
                assert metrics["operations_succeeded"] == 5
                assert metrics["operation_duration_sample_size"] == 5
                assert (
                    await work.session.scalar(
                        text(
                            "SELECT count(*) FROM llm_operations "
                            "WHERE kind='agreement' AND status='succeeded'"
                        )
                    )
                    == 1
                )
        await database.close()

    asyncio.run(exercise())
    engine.dispose()
