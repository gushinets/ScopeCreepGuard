"""Portal owners, login attempts and server sessions on an owned disposable database."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from integration.support import prepare_alembic
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from scope_guard.database.repositories.portal_sessions import (
    ATTEMPT_RETENTION,
    ATTEMPT_TTL,
    SESSION_RETENTION,
    PortalOwners,
    PortalSessions,
    digest,
)
from scope_guard.database.repositories.profiles import Profiles
from scope_guard.database.session import Database, normalize_url
from scope_guard.domain.auth.portal import PortalCredential

pytestmark = pytest.mark.integration

TENANT, REGION, CONSUMER = "anytoolai", "ru", "scope-creep-guard"
NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
VERIFIER, CHALLENGE = "v" * 64, "c" * 43
TOKEN = "synthetic-delegation-" + "t" * 43
BROWSER, OTHER_BROWSER = "a" * 64, "b" * 64
SESSION_INSERT = (
    "INSERT INTO portal_sessions(session_hash,portal_token,user_id,consumer_id,tenant_id,"
    "region,portal_user_id,created_at,expires_at,browser_key_hash) "
    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,replace(gen_random_uuid()::text,'-','') || repeat('b',32))"
)


def open_session(store, owner, portal_user, raw, *, now=NOW, expires=None):
    return store.open_session(
        attempt_id=uuid4(),
        browser_hash=digest("browser-" + raw),
        session_hash=digest(raw),
        credential=PortalCredential(TOKEN),
        user_id=owner,
        consumer_id=CONSUMER,
        tenant_id=TENANT,
        region=REGION,
        portal_user_id=portal_user,
        expires_at=expires or now + timedelta(minutes=30),
        now=now,
    )


def test_owner_rows_hold_either_a_portal_identity_or_local_history(disposable_url):
    prepare_alembic(disposable_url, target="head")
    engine = create_engine(normalize_url(disposable_url))
    try:
        with engine.begin() as connection:
            portal_user = uuid4()
            owner = connection.exec_driver_sql(
                "INSERT INTO users(portal_tenant_id,portal_region,portal_user_id) "
                "VALUES (%s,%s,%s) RETURNING id",
                (TENANT, REGION, portal_user),
            ).scalar_one()
            other = connection.exec_driver_sql(
                "INSERT INTO users(portal_tenant_id,portal_region,portal_user_id) "
                "VALUES (%s,%s,%s) RETURNING id",
                (TENANT, "eu", portal_user),
            ).scalar_one()
            assert other != owner
            connection.exec_driver_sql(
                "INSERT INTO users(email,password_hash,email_verified_at) "
                "VALUES ('history@example.test','synthetic',now())"
            )
            for statement, parameters in (
                (
                    "INSERT INTO users(portal_tenant_id,portal_region,portal_user_id) "
                    "VALUES (%s,%s,%s)",
                    (TENANT, REGION, portal_user),
                ),
                (
                    "INSERT INTO users(portal_tenant_id,portal_user_id) VALUES (%s,%s)",
                    (TENANT, uuid4()),
                ),
                (
                    "INSERT INTO users(portal_tenant_id,portal_region,portal_user_id,email,"
                    "password_hash) VALUES (%s,%s,%s,'mixed@example.test','synthetic')",
                    (TENANT, REGION, uuid4()),
                ),
                (
                    "INSERT INTO users(portal_tenant_id,portal_region,portal_user_id,"
                    "email_verified_at) VALUES (%s,%s,%s,now())",
                    (TENANT, REGION, uuid4()),
                ),
                (
                    "INSERT INTO users(portal_tenant_id,portal_region,portal_user_id,"
                    "password_changed_at) VALUES (%s,%s,%s,now())",
                    (TENANT, REGION, uuid4()),
                ),
                (
                    "INSERT INTO users(portal_tenant_id,portal_region,portal_user_id) "
                    "VALUES ('',%s,%s)",
                    (REGION, uuid4()),
                ),
                ("INSERT INTO users DEFAULT VALUES", ()),
                ("INSERT INTO users(email) VALUES ('only@example.test')", ()),
            ):
                with pytest.raises(IntegrityError), connection.begin_nested():
                    connection.exec_driver_sql(statement, parameters)
            assert (
                connection.exec_driver_sql(
                    "SELECT count(*) FROM users WHERE portal_user_id IS NOT NULL"
                ).scalar_one()
                == 2
            )
    finally:
        engine.dispose()


def test_sessions_bind_only_to_a_portal_owner(disposable_url):
    prepare_alembic(disposable_url, target="head")
    engine = create_engine(normalize_url(disposable_url))
    try:
        with engine.begin() as connection:
            historical = connection.exec_driver_sql(
                "INSERT INTO users(email,password_hash) VALUES "
                "('history@example.test','synthetic') RETURNING id"
            ).scalar_one()
            portal_user = uuid4()
            owner = connection.exec_driver_sql(
                "INSERT INTO users(portal_tenant_id,portal_region,portal_user_id) "
                "VALUES (%s,%s,%s) RETURNING id",
                (TENANT, REGION, portal_user),
            ).scalar_one()
            deadline = NOW + timedelta(minutes=30)
            connection.exec_driver_sql(
                SESSION_INSERT,
                (
                    digest("a" * 43),
                    TOKEN,
                    owner,
                    CONSUMER,
                    TENANT,
                    REGION,
                    portal_user,
                    NOW,
                    deadline,
                ),
            )
            for parameters in (
                (
                    digest("b" * 43),
                    TOKEN,
                    historical,
                    CONSUMER,
                    TENANT,
                    REGION,
                    uuid4(),
                    NOW,
                    deadline,
                ),
                (digest("c" * 43), TOKEN, owner, CONSUMER, TENANT, REGION, uuid4(), NOW, deadline),
                (
                    digest("f" * 43),
                    TOKEN + "=x",
                    owner,
                    CONSUMER,
                    TENANT,
                    REGION,
                    portal_user,
                    NOW,
                    deadline,
                ),
                (
                    digest("a" * 43),
                    TOKEN,
                    owner,
                    CONSUMER,
                    TENANT,
                    REGION,
                    portal_user,
                    NOW,
                    deadline,
                ),
                (
                    digest("d" * 43),
                    "t" * 42,
                    owner,
                    CONSUMER,
                    TENANT,
                    REGION,
                    portal_user,
                    NOW,
                    deadline,
                ),
                (
                    "not-a-digest",
                    TOKEN,
                    owner,
                    CONSUMER,
                    TENANT,
                    REGION,
                    portal_user,
                    NOW,
                    deadline,
                ),
                (
                    digest("e" * 43),
                    TOKEN,
                    owner,
                    CONSUMER,
                    TENANT,
                    REGION,
                    portal_user,
                    deadline,
                    NOW,
                ),
            ):
                with pytest.raises(IntegrityError), connection.begin_nested():
                    connection.exec_driver_sql(SESSION_INSERT, parameters)
            assert (
                connection.exec_driver_sql(
                    "SELECT count(*) FROM portal_sessions WHERE session_hash=%s", ("a" * 43,)
                ).scalar_one()
                == 0
            )
    finally:
        engine.dispose()


def test_concurrent_first_logins_create_one_owner_with_one_profile(disposable_url):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        database = Database(normalize_url(disposable_url))
        portal_user = uuid4()

        async def login(raw):
            async with database.new_uow() as work:
                owner, created = await PortalOwners(work.session).resolve(
                    TENANT, REGION, portal_user
                )
                if created:
                    await Profiles(work.session).create(owner)
                await open_session(PortalSessions(work.session), owner, portal_user, raw)
                await work.commit()
                return owner, created

        async def counts():
            async with database.new_uow() as work:
                return {
                    table: await work.session.scalar(text(f"SELECT count(*) FROM {table}"))
                    for table in (
                        "users",
                        "profiles",
                        "profile_preferences",
                        "profile_revisions",
                        "portal_sessions",
                    )
                } | {
                    "profile.created": await work.session.scalar(
                        text(
                            "SELECT count(*) FROM activity_events "
                            "WHERE event_type='profile.created'"
                        )
                    ),
                    "revision_one": await work.session.scalar(
                        text("SELECT count(*) FROM profile_revisions WHERE revision=1")
                    ),
                }

        try:
            first, second = await asyncio.gather(login("a" * 43), login("b" * 43))
            assert first[0] == second[0]
            assert sorted([first[1], second[1]]) == [False, True]
            assert await counts() == {
                "users": 1,
                "profiles": 1,
                "profile_preferences": 1,
                "profile_revisions": 1,
                "portal_sessions": 2,
                "profile.created": 1,
                "revision_one": 1,
            }
            owner, created = await login("c" * 43)
            assert owner == first[0] and not created
            assert (await counts())["portal_sessions"] == 3
            assert (await counts())["profiles"] == 1
        finally:
            await database.close()

    asyncio.run(exercise())


def test_profile_failure_rolls_back_the_owner_and_session(disposable_url):
    prepare_alembic(disposable_url, target="head")
    engine = create_engine(normalize_url(disposable_url))
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE FUNCTION reject_profile() RETURNS trigger LANGUAGE plpgsql AS $$ "
                "BEGIN RAISE EXCEPTION 'profile_rejected'; END $$"
            )
            connection.exec_driver_sql(
                "CREATE TRIGGER reject_profile BEFORE INSERT ON profiles FOR EACH ROW "
                "EXECUTE FUNCTION reject_profile()"
            )
    finally:
        engine.dispose()

    async def exercise():
        database = Database(normalize_url(disposable_url))
        portal_user = uuid4()
        try:
            with pytest.raises(DBAPIError):
                async with database.new_uow() as work:
                    owner, created = await PortalOwners(work.session).resolve(
                        TENANT, REGION, portal_user
                    )
                    assert created
                    await Profiles(work.session).create(owner)
                    await open_session(PortalSessions(work.session), owner, portal_user, "a" * 43)
                    await work.commit()
            async with database.new_uow() as work:
                for table in ("users", "profiles", "portal_sessions"):
                    assert await work.session.scalar(text(f"SELECT count(*) FROM {table}")) == 0
        finally:
            await database.close()

    asyncio.run(exercise())


def test_attempts_are_browser_bound_single_use_and_bounded(disposable_url):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        database = Database(normalize_url(disposable_url))

        async def begin(browser, state, *, now=NOW, return_to="/projects"):
            async with database.new_uow() as work:
                await PortalSessions(work.session).begin_attempt(
                    browser_hash=browser,
                    state=state,
                    challenge=CHALLENGE,
                    verifier=VERIFIER,
                    return_to=return_to,
                    now=now,
                )
                await work.commit()

        async def redeem(browser, state, *, now=NOW):
            async with database.new_uow() as work:
                result = await PortalSessions(work.session).consume_attempt(
                    browser_hash=browser, state=state, now=now
                )
                await work.commit()
                return result

        async def scalar(statement, parameters=None):
            async with database.new_uow() as work:
                return await work.session.scalar(text(statement), parameters or {})

        try:
            await begin(BROWSER, "s" * 43)
            await begin(BROWSER, "t" * 43)
            assert (
                await scalar(
                    "SELECT count(*) FROM portal_login_attempts WHERE browser_key_hash=:browser "
                    "AND consumed_at IS NULL AND cancelled_at IS NULL",
                    {"browser": BROWSER},
                )
                == 1
            )
            assert (
                await scalar(
                    "SELECT count(*) FROM portal_login_attempts WHERE state_hash=:raw",
                    {"raw": "t" * 43},
                )
                == 0
            )
            assert await redeem(BROWSER, "s" * 43) is None
            assert await redeem(OTHER_BROWSER, "t" * 43) is None
            assert await redeem(BROWSER, "t" * 43, now=NOW + ATTEMPT_TTL) is None
            assert await redeem(BROWSER, "t" * 43, now=NOW + timedelta(minutes=1)) == (
                VERIFIER,
                "/projects",
            )
            assert await redeem(BROWSER, "t" * 43, now=NOW + timedelta(minutes=1)) is None
            await begin(OTHER_BROWSER, "u" * 43)
            results = await asyncio.gather(
                redeem(OTHER_BROWSER, "u" * 43, now=NOW + timedelta(minutes=1)),
                redeem(OTHER_BROWSER, "u" * 43, now=NOW + timedelta(minutes=1)),
            )
            assert sorted(result is None for result in results) == [False, True]
            for return_to in (
                "//evil.example/path",
                "/back\\slash",
                "/line\nbreak",
                "/" + "x" * 512,
            ):
                with pytest.raises(IntegrityError):
                    await begin(OTHER_BROWSER, "w" * 43, return_to=return_to)
        finally:
            await database.close()

    asyncio.run(exercise())


def test_policy_revision_never_decreases_and_rolls_back_without_writing(disposable_url):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        database = Database(normalize_url(disposable_url))
        owner, portal_user = uuid4(), uuid4()

        async def record(consumer, revision):
            async with database.new_uow() as work:
                accepted = await PortalSessions(work.session).record_policy(
                    consumer, owner, revision, NOW
                )
                await work.commit()
                return accepted

        async def stored():
            async with database.new_uow() as work:
                return (
                    await work.session.execute(
                        text(
                            "SELECT max_revision,updated_at FROM portal_policy_revisions "
                            "WHERE consumer_id=:consumer AND user_id=:owner"
                        ),
                        {"consumer": CONSUMER, "owner": owner},
                    )
                ).one_or_none()

        try:
            async with database.new_uow() as work:
                await work.session.execute(
                    text(
                        "INSERT INTO users(id,portal_tenant_id,portal_region,portal_user_id) "
                        "VALUES(:id,:tenant,:region,:portal_user)"
                    ),
                    {
                        "id": owner,
                        "tenant": TENANT,
                        "region": REGION,
                        "portal_user": portal_user,
                    },
                )
                await work.commit()
            assert await stored() is None
            assert await record(CONSUMER, 3)
            assert await stored() == (3, NOW)
            assert await record(CONSUMER, 5)
            assert await stored() == (5, NOW)
            assert not await record(CONSUMER, 4)
            assert await stored() == (5, NOW)
            assert await record(CONSUMER, 5)
            await asyncio.gather(record(CONSUMER, 6), record(CONSUMER, 4))
            assert (await stored())[0] == 6
            assert not await record(CONSUMER, 5)
            assert await record("other-consumer", 1)
            assert (await stored())[0] == 6
        finally:
            await database.close()

    asyncio.run(exercise())


def test_purge_removes_only_records_past_retention(disposable_url):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        database = Database(normalize_url(disposable_url))
        owner, portal_user = uuid4(), uuid4()
        stale = NOW - SESSION_RETENTION - timedelta(hours=1)
        try:
            async with database.new_uow() as work:
                session = work.session
                await session.execute(
                    text(
                        "INSERT INTO users(id,portal_tenant_id,portal_region,portal_user_id) "
                        "VALUES(:id,:tenant,:region,:portal_user)"
                    ),
                    {"id": owner, "tenant": TENANT, "region": REGION, "portal_user": portal_user},
                )
                for browser, name, expires in (
                    (BROWSER, "expired", stale),
                    (OTHER_BROWSER, "active", NOW + timedelta(minutes=10)),
                ):
                    await session.execute(
                        text(
                            "INSERT INTO portal_login_attempts(browser_key_hash,state_hash,"
                            "code_challenge,code_verifier,return_to,created_at,expires_at) "
                            "VALUES(:browser,:state,:challenge,:verifier,'/',:created,:expires)"
                        ),
                        {
                            "browser": browser,
                            "state": digest(name),
                            "challenge": CHALLENGE,
                            "verifier": VERIFIER,
                            "created": expires - ATTEMPT_TTL,
                            "expires": expires,
                        },
                    )
                await open_session(
                    PortalSessions(session),
                    owner,
                    portal_user,
                    "expired",
                    now=stale - timedelta(minutes=30),
                    expires=stale,
                )
                await open_session(
                    PortalSessions(session),
                    owner,
                    portal_user,
                    "recent",
                    now=NOW - timedelta(minutes=20),
                    expires=NOW - timedelta(minutes=10),
                )
                await open_session(PortalSessions(session), owner, portal_user, "active")
                await work.commit()
            async with database.new_uow() as work:
                await PortalSessions(work.session).purge(NOW)
                await work.commit()
            async with database.new_uow() as work:
                session = work.session
                assert await session.scalar(text("SELECT count(*) FROM portal_login_attempts")) == 1
                assert await session.scalar(text("SELECT count(*) FROM portal_sessions")) == 2
                assert await PortalSessions(session).find_session(digest("active")) is not None
                assert await PortalSessions(session).find_session("active") is None
                assert await PortalSessions(session).find_session(digest("recent")) is not None
                assert await PortalSessions(session).find_session(digest("expired")) is None
        finally:
            await database.close()

    asyncio.run(exercise())


def test_expired_retention_windows_are_bounded():
    assert ATTEMPT_TTL <= timedelta(minutes=15)
    assert ATTEMPT_RETENTION <= timedelta(days=1)
    assert SESSION_RETENTION <= timedelta(days=30)
