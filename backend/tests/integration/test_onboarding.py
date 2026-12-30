"""Real PostgreSQL migration compatibility, isolation, persistence and concurrent tabs."""

import asyncio

import pytest
from integration.support import portal_owner, prepare_alembic
from portal_stand import portal_app, start_guest
from sqlalchemy import create_engine, text

from scope_guard.database.migrations import migrate
from scope_guard.database.repositories.profiles import ProfilesUnitOfWork
from scope_guard.database.session import Database, normalize_url
from scope_guard.services.profiles.service import ProfileService

pytestmark = pytest.mark.integration


def test_dev1061_b06_guest_onboarding_is_independent_and_survives_restart(disposable_url):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        path = "/api/v2/profile/onboarding"
        async with portal_app(disposable_url, guest_enabled=True, workflow_v2=True) as (stand, g1):
            await start_guest(g1)
            for event in ("form_opened", "project_saved"):
                assert (await g1.post(path, json={"event": event})).status_code == 200
            async with stand.browser() as g2:
                await start_guest(g2)
                assert (await g2.post(path, json={"event": "skip"})).status_code == 200
                cookies = [client.cookies["scg_session"] for client in (g1, g2)]
        async with portal_app(disposable_url, guest_enabled=True, workflow_v2=True) as (
            stand,
            portal,
        ):
            assert (await stand.login(portal, stand.double.account())).status_code == 200
            assert (await portal.get(path)).json() == {"status": "not_started", "step": 0}
            for cookie, status, step in zip(
                cookies, ("in_progress", "skipped"), (2, 0), strict=True
            ):
                async with stand.browser(scg_session=cookie) as guest:
                    response = await guest.get(path)
                    assert response.status_code == 200
                    assert response.json() == {"status": status, "step": step}

    asyncio.run(exercise())


def test_existing_profiles_are_exempt_new_profiles_are_eligible(disposable_url):
    engine = create_engine(normalize_url(disposable_url))
    with engine.begin() as connection:
        migrate(connection, target="0007_nonblocking_llm")
        connection.exec_driver_sql("SET LOCAL search_path TO public")
        owner = connection.exec_driver_sql(
            "INSERT INTO users(email,password_hash) VALUES "
            "('existing@example.test','synthetic') RETURNING id"
        ).scalar_one()
        connection.execute(text("INSERT INTO profiles(user_id) VALUES(:id)"), {"id": owner})
        migrate(connection, target="head")
        assert connection.exec_driver_sql(
            "SELECT onboarding_status,onboarding_step FROM profiles"
        ).one() == ("completed", 4)
    engine.dispose()


def test_persistence_isolation_and_terminal_concurrency(disposable_url):
    engine = create_engine(normalize_url(disposable_url))
    with engine.begin() as connection:
        migrate(connection, target="head")
    engine.dispose()

    async def exercise():
        database = Database(normalize_url(disposable_url))
        service = ProfileService(lambda: ProfilesUnitOfWork(database.new_uow()))
        try:
            async with database.new_uow() as work:
                owner = await portal_owner(work.session)
                other = await portal_owner(work.session)
                await work.commit()
            assert await service.onboarding(owner) == {"status": "not_started", "step": 0}
            for event in ("form_opened", "project_saved", "check_submitted", "result_viewed"):
                await service.onboarding(owner, event)
            await asyncio.gather(
                service.onboarding(owner, "form_opened"),
                service.onboarding(owner, "project_saved"),
                service.onboarding(owner, "skip"),
            )
            assert await service.onboarding(owner) == {"status": "completed", "step": 4}
            assert await service.onboarding(other) == {"status": "not_started", "step": 0}
            await asyncio.gather(
                service.onboarding(other, "skip"),
                service.onboarding(other, "form_opened"),
            )
            assert (await service.onboarding(other))["status"] == "skipped"
        finally:
            await database.close()

    asyncio.run(exercise())
