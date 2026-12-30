"""ANY-663 state/accounting tests exclusively on owned disposable PostgreSQL."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Event
from uuid import UUID, uuid4

import pytest
from integration.test_llm_api import llm_http as llm_http
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from scope_guard.database.migrations import migrate
from scope_guard.database.repositories.llm import LlmSQLStore
from scope_guard.database.repositories.workflow import WorkflowSQLRepository, WorkflowUnitOfWork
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


def test_dev1062_repeat_login_during_paid_admission(disposable_url, monkeypatch):
    from integration.support import prepare_alembic
    from portal_stand import paid_stand

    from scope_guard.database.repositories.workflow import WorkflowSQLRepository

    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with paid_stand(disposable_url) as (stand, client), stand.browser() as other:
            project = WorkflowSQLRepository.project
            locked, release = asyncio.Event(), asyncio.Event()

            async def hold_profile(self, owner, identifier, *, lock=False):
                result = await project(self, owner, identifier, lock=lock)
                if lock:
                    locked.set()
                    await release.wait()
                return result

            monkeypatch.setattr(WorkflowSQLRepository, "project", hold_profile)
            async with asyncio.timeout(10):
                admission = asyncio.create_task(client.post(stand.admit_path, json=stand.command))
                try:
                    await locked.wait()
                    login = asyncio.create_task(stand.login(other, stand.account))
                    while not await stand.scalar(
                        "SELECT EXISTS(SELECT 1 FROM pg_stat_activity WHERE "
                        "datname=current_database() AND wait_event_type='Lock')"
                    ):
                        pass
                finally:
                    release.set()
                admitted, signed = await asyncio.gather(admission, login)
            assert admitted.status_code == 202
            assert signed.status_code == 200 and signed.json()["user"]["id"] == stand.owner

    asyncio.run(exercise())


def test_dev1062_d04_d05_guest_and_client_trial_flag_do_not_grant_paid_access(disposable_url):
    from datetime import UTC, datetime

    from integration.support import prepare_alembic
    from portal_stand import (
        INBOUND,
        INVALIDATION_PATH,
        invalidation_body,
        paid_stand,
        snapshot_body,
    )
    from scope_guard_api.paid_access import PortalPaidAccess

    from scope_guard.database.repositories.portal_sessions import PortalUnitOfWork
    from scope_guard.services.auth.use_cases import AuthService
    from scope_guard.services.llm.access import PaidAccessDecision

    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with paid_stand(disposable_url) as (stand, client):
            async with stand.browser() as guest:
                assert (await guest.post(stand.admit_path, json=stand.command)).status_code == 401
            stand.snapshot = snapshot_body(stand.account.user_id, revision=0, empty=True)
            assert (
                await client.post(stand.admit_path, json=stand.command | {"trial": True})
            ).status_code == 400
            assert (await client.post(stand.admit_path, json=stand.command)).status_code == 403
            stand.snapshot = snapshot_body(stand.account.user_id)
            factory = stand.app.state.database.new_uow
            portal = stand.app.state.portal

            def clock():
                return datetime.fromtimestamp(stand.clock(), UTC)

            service = AuthService(
                lambda: PortalUnitOfWork(factory()), portal, "scope-creep-guard", clock
            )
            verified = await service.verified_session(client.cookies["scg_session"])
            access = PortalPaidAccess(factory, portal, verified, clock)
            for _ in range(2):
                check = await access.observe()
                async with WorkflowUnitOfWork(factory()) as work:
                    assert await check(work) is PaidAccessDecision.ALLOWED
            assert await stand.scalar("SELECT count(*) FROM llm_operations") == 0
            accepted = await client.post(stand.admit_path, json=stand.command)
            assert accepted.status_code == 202
            replay = await client.post(stand.admit_path, json=stand.command)
            assert replay.status_code == 202 and replay.json() == accepted.json()
            assert (await client.get(accepted.json()["statusUrl"])).status_code == 200
            assert (
                await client.post(
                    INVALIDATION_PATH,
                    json=invalidation_body(stand.account.user_id),
                    headers={"Authorization": f"Bearer {INBOUND}"},
                )
            ).status_code == 204
            check = await access.observe()
            async with WorkflowUnitOfWork(factory()) as work:
                assert await check(work) is PaidAccessDecision.UNAVAILABLE
            assert stand.snapshot["allowances"][0]["quantity"] == 1
            stand.double.assert_server_side()
            assert all(request.method == "GET" for request in stand.snapshot_requests)
            assert await stand.scalar("SELECT count(*) FROM llm_operations") == 1
            assert await stand.scalar("SELECT count(*) FROM provider_calls") == 0

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "race,after_read",
    [("policy", False), ("invalidate", False)]
    + [(limit, after) for limit in ("session", "snapshot", "grant") for after in (False, True)],
)
def test_dev1062_e06_rechecks_at_commit(disposable_url, monkeypatch, race, after_read):
    from integration.support import prepare_alembic
    from portal_stand import (
        INBOUND,
        INVALIDATION_PATH,
        invalidation_body,
        paid_stand,
    )

    from scope_guard.database.repositories.portal_access import PortalAccessRevisions

    prepare_alembic(disposable_url, target="head")
    original = LlmOperations.select_language

    async def exercise():
        async with paid_stand(disposable_url) as (stand, client):
            assigned_deadline = {"session": 1800, "snapshot": 240, "grant": 2}.get(race)
            lock_held = asyncio.Event()
            if race == "grant":
                stand.snapshot["grants"][0]["valid_until"] = "2026-12-21T12:00:02Z"

            async def change(*args, **kwargs):
                if race == "invalidate":
                    async with stand.browser() as service:
                        assert (
                            await service.post(
                                INVALIDATION_PATH,
                                json=invalidation_body(stand.account.user_id),
                                headers={"Authorization": f"Bearer {INBOUND}"},
                            )
                        ).status_code == 204
                elif race == "policy":
                    async with stand.browser() as other:
                        stand.account.revision = 3
                        assert (await stand.login(other, stand.account)).status_code == 200
                else:
                    if after_read:
                        # Delay INSERT after the first decision, before the final expiry check.
                        await blocker.session.execute(
                            text("LOCK TABLE analysis_runs IN SHARE MODE")
                        )
                    else:
                        await stand_changed_revision.lock()
                    lock_held.set()
                return await original(*args, **kwargs)

            async with stand.app.state.database.new_uow() as blocker:
                stand_changed_revision = PortalAccessRevisions(
                    blocker.session, "scope-creep-guard", "anytoolai", "ru", stand.account.user_id
                )
                monkeypatch.setattr(LlmOperations, "select_language", change)
                if assigned_deadline is None:
                    response = await client.post(stand.admit_path, json=stand.command)
                else:
                    async with asyncio.timeout(10):
                        admission = asyncio.create_task(
                            client.post(stand.admit_path, json=stand.command)
                        )
                        try:
                            await lock_held.wait()
                            while not await stand.scalar(
                                "SELECT EXISTS(SELECT 1 FROM pg_locks WHERE locktype=:kind "
                                "AND database=(SELECT oid FROM pg_database "
                                "WHERE datname=current_database()) AND NOT granted)",
                                {"kind": "relation" if after_read else "advisory"},
                            ):
                                pass
                            stand.clock.advance(assigned_deadline)
                        finally:
                            await blocker.commit()
                        response = await admission
            assert response.status_code == {"session": 401, "grant": 403}.get(race, 503)
            assert await stand.scalar("SELECT count(*) FROM llm_operations") == 0
            assert await stand.scalar("SELECT count(*) FROM analysis_runs") == 0

    asyncio.run(exercise())


@pytest.mark.parametrize("phase", ["policy", "snapshot", "operation"])
def test_dev1062_e08_failed_write(disposable_url, phase):
    from integration.support import prepare_alembic
    from portal_stand import paid_stand, snapshot_body

    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with paid_stand(disposable_url) as (stand, client):
            assert (await client.post(stand.admit_path, json=stand.command)).status_code == 202
            stand.snapshot = snapshot_body(stand.account.user_id, revision=8)
            table = {
                "policy": "portal_policy_revisions",
                "snapshot": "portal_access_revisions",
                "operation": "llm_operations",
            }[phase]
            if phase == "policy":
                stand.account.revision = 3
                stand.snapshot["consumer_policy_revision"] = 3
            await stand.execute(f"""
                CREATE FUNCTION reject_dev1062_commit() RETURNS trigger LANGUAGE plpgsql
                AS $$ BEGIN RAISE EXCEPTION 'synthetic rollback'; END $$;
                CREATE CONSTRAINT TRIGGER reject_dev1062_commit AFTER INSERT OR UPDATE ON {table}
                DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION reject_dev1062_commit()
            """)
            failed = await client.post(
                stand.admit_path, json=stand.command | {"operationId": str(uuid4())}
            )
            assert failed.status_code >= 500 if phase == "operation" else failed.status_code == 503
            assert await stand.scalar("SELECT count(*) FROM llm_operations") == 1
            assert await stand.scalar("SELECT count(*) FROM analysis_runs") == 1
            assert await stand.scalar("SELECT max_revision FROM portal_policy_revisions") == 2
            assert await stand.scalar(
                "SELECT max_access_revision FROM portal_access_revisions"
            ) == (8 if phase == "operation" else 7)
            assert await stand.scalar(
                "SELECT observed_access_revision FROM portal_access_revisions "
                "WHERE observed_policy_revision=2 AND evidence IS NOT NULL"
            ) == (8 if phase == "operation" else 7)
            if phase == "operation":
                await stand.execute(f"DROP TRIGGER reject_dev1062_commit ON {table}")
                await stand.execute("DROP FUNCTION reject_dev1062_commit()")
            portal_user = stand.account.user_id
        if phase == "operation":
            async with paid_stand(disposable_url, portal_user_id=portal_user) as (
                restarted,
                browser,
            ):
                response = await browser.post(restarted.admit_path, json=restarted.command)
                assert response.status_code == 503
                assert await restarted.scalar("SELECT count(*) FROM llm_operations") == 1

    asyncio.run(exercise())


@pytest.mark.parametrize("llm_http", [1], indirect=True)
@pytest.mark.parametrize("interrupt", ["expire", "revoke"])
def test_dev1061_d07_guest_authority_changes_while_waiting_for_owner_lock(
    llm_http, monkeypatch, interrupt
):
    test = llm_http
    draft = test.prepare("analyses")
    path = f"/api/v2/drafts/{draft['id']}/analyses"
    command = test.command(draft, "analyses")
    reached = Event()
    project = WorkflowSQLRepository.project

    async def observed(self, owner, identifier, *, lock=False):
        if lock:
            reached.set()
        return await project(self, owner, identifier, lock=lock)

    monkeypatch.setattr(WorkflowSQLRepository, "project", observed)
    original = test.snapshot()
    with ThreadPoolExecutor(1) as pool, test.engine.connect() as blocker:
        blocker.execute(
            text("SELECT id FROM profiles WHERE user_id=:owner FOR UPDATE"),
            {"owner": test.control.owner},
        )
        response = pool.submit(test.client.post, path, json=command)
        try:
            assert reached.wait(timeout=10)
            if interrupt == "expire":
                after_deadline = test.app.state.clock() + 3601
                monkeypatch.setattr(test.app.state, "clock", lambda: after_deadline)
            else:
                assert test.client.post("/api/auth/logout").status_code == 200
        finally:
            blocker.rollback()
        refused = response.result(timeout=10)
    assert refused.status_code == 401, refused.text
    assert refused.json() == {"error": "errors.authRequired"}
    for table in ("llm_operations", "llm_steps", "analysis_runs", "provider_calls"):
        assert test.snapshot()[table] == original[table]
    assert not test.control.calls


@pytest.mark.parametrize(
    ("action", "llm_http"),
    [("analyses", None), ("estimate", None), pytest.param("analyses", 1, id="dev1061_d07_guest")],
    indirect=["llm_http"],
)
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
        assert failure.json() == {"error": "errors.requestFailed"}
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
