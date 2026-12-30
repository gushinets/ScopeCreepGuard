"""Release migration invariants against exclusively owned PostgreSQL databases."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from scope_guard_api.dependencies import current_owner
from scope_guard_api.main import create_app
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from scope_guard.core.config import Settings
from scope_guard.database.migrations import current_head, current_revision, migrate
from scope_guard.database.schema_verification import (
    SchemaCompatibilityError,
    verify_runtime_schema,
)
from scope_guard.database.session import normalize_url
from scope_guard.domain.llm.runtime import digest

pytestmark = pytest.mark.integration


def test_dev1062_a01_new_head_empty_and_populated(
    disposable_url, historical_commands, postgres_server
):
    import asyncio
    from datetime import UTC, datetime

    from scope_guard.database.repositories.portal_sessions import PortalSessions
    from scope_guard.database.session import Database

    engine, _, project, _, _ = historical_commands
    owners = []
    with engine.begin() as connection:
        migrate(connection, target="0014_llm_command_keys")
        connection.exec_driver_sql(
            "INSERT INTO history_entries(project_id,date,request,verdict,summary,"
            "check_snapshot,schema_version,source_kind) "
            "VALUES (%s,current_date,'preserved request','in_scope','preserved summary',"
            "'{}',1,'legacy_unverified')",
            (project,),
        )
        for floor in (3, 1):
            user = connection.exec_driver_sql(
                "INSERT INTO users(portal_tenant_id,portal_region,portal_user_id) "
                "VALUES ('anytoolai','ru',gen_random_uuid()) RETURNING id"
            ).scalar_one()
            owners.append(user)
            connection.exec_driver_sql(
                "INSERT INTO portal_policy_revisions(consumer_id,user_id,max_revision,updated_at) "
                "VALUES ('scope-creep-guard',%s,%s,now())",
                (user, floor),
            )
            connection.exec_driver_sql(
                "INSERT INTO portal_sessions(session_hash,portal_token,user_id,consumer_id,"
                "tenant_id,region,portal_user_id,created_at,expires_at,browser_key_hash) "
                "SELECT repeat(%s,64),repeat('t',43),id,'scope-creep-guard',portal_tenant_id,"
                "portal_region,portal_user_id,now(),now()+interval '10 minutes',repeat(%s,64) "
                "FROM users WHERE id=%s",
                (str(floor), str(floor), user),
            )
        tables = (
            "portal_sessions",
            "portal_policy_revisions",
            "llm_command_keys",
            "llm_operations",
            "projects",
            "history_entries",
        )
        statements = [f"SELECT to_jsonb(t)::text FROM {table} t ORDER BY 1" for table in tables]
        before = [connection.exec_driver_sql(statement).all() for statement in statements]
    with engine.begin() as connection:
        migrate(connection, target="head")
        migrate(connection, target="head")
        assert current_revision(connection) == "0017_guest_limits"
        assert [connection.exec_driver_sql(statement).all() for statement in statements] == before

    async def verify_preserved_floors():
        database = Database(normalize_url(disposable_url))
        try:
            async with database.new_uow() as work:
                store = PortalSessions(work.session)
                now = datetime.now(UTC)
                assert not await store.record_policy("scope-creep-guard", owners[0], 2, now)
                assert await store.record_policy("scope-creep-guard", owners[1], 2, now)
        finally:
            await database.close()

    asyncio.run(verify_preserved_floors())
    with postgres_server.database() as empty_url:
        fresh = create_engine(normalize_url(empty_url))
        try:
            with fresh.begin() as connection:
                migrate(connection, target="head")
                migrate(connection, target="head")
                assert current_revision(connection) == "0017_guest_limits"
                assert (
                    connection.exec_driver_sql(
                        "SELECT count(*) FROM portal_access_revisions"
                    ).scalar_one()
                    == 0
                )
        finally:
            fresh.dispose()


@pytest.fixture
def historical_commands(disposable_url):
    engine = create_engine(normalize_url(disposable_url))
    with engine.begin() as connection:
        migrate(connection, target="0012_portal_sessions")
        owner = connection.scalar(
            text(
                "INSERT INTO users(email,password_hash) "
                "VALUES ('old-operations@example.test','synthetic') RETURNING id"
            )
        )
        project = connection.scalar(
            text(
                "INSERT INTO projects(user_id,name,industry,scope,updated_at) "
                "VALUES(:owner,'Preserved','Development','original scope',now()) RETURNING id"
            ),
            {"owner": owner},
        )
        draft = connection.scalar(
            text(
                "INSERT INTO drafts(project_id,draft_document,request_text,"
                "analysis_is_stale,revision) "
                "VALUES(:project,'{}','preserved request',true,1) RETURNING id"
            ),
            {"project": project},
        )
        commands = {}
        for state in ("queued", "failed", "succeeded"):
            key = uuid4()
            body = {
                "operationId": str(key),
                "expectedRevision": "1",
                "locale": "en",
                "documentLanguage": None,
            }
            oid = connection.scalar(
                text(
                    "INSERT INTO llm_operations(owner_id,project_id,draft_id,source_revision,kind,"
                    "command_key,request_hash,frozen_input,input_hash,policy,status,result,error,"
                    "deadline_at,finished_at) VALUES (:owner,:project,:draft,1,'check',:key,:hash,"
                    "'{}',:input_hash,'{}',:status,CAST(:result AS jsonb),CAST(:error AS jsonb),"
                    "now()+interval '1 hour',CASE WHEN :status='queued' THEN NULL ELSE now() END) "
                    "RETURNING id"
                ),
                {
                    "owner": owner,
                    "project": project,
                    "draft": draft,
                    "key": key,
                    "hash": digest({**body, "draftId": str(draft), "kind": "check"}),
                    "input_hash": digest({}),
                    "status": state,
                    "result": '{"applied":false}' if state == "succeeded" else None,
                    "error": '{"code":"errors.providerTransportFailed","status":502}'
                    if state == "failed"
                    else None,
                },
            )
            commands[state] = (oid, body)
            for stage in (
                ("analysis", "analysis_review_1") if state == "succeeded" else ("analysis",)
            ):
                connection.execute(
                    text(
                        "INSERT INTO llm_steps(operation_id,stage_key,input_hash,"
                        "prompt_version,schema_version) "
                        "VALUES(:op,:stage,:hash,'historical','historical')"
                    ),
                    {"op": oid, "stage": stage, "hash": digest({})},
                )
    try:
        yield engine, owner, project, draft, commands
    finally:
        engine.dispose()


def test_b07_command_outcomes_survive_upgrade_from_portal_sessions(
    disposable_url, historical_commands
):
    engine, owner, _, draft, commands = historical_commands
    with engine.begin() as connection:
        before = tuple(
            connection.exec_driver_sql(f"SELECT to_jsonb(t) FROM {table} t ORDER BY t.id").all()
            for table in ("llm_operations", "llm_steps")
        )
    with engine.begin() as connection:
        migrate(connection, target="head")
        migrate(connection, target="head")
        assert connection.scalar(text("SELECT count(*) FROM llm_command_aliases")) == 0
        assert before == tuple(
            connection.exec_driver_sql(f"SELECT to_jsonb(t) FROM {table} t ORDER BY t.id").all()
            for table in ("llm_operations", "llm_steps")
        )
    app = create_app(
        Settings(_env_file=None, database_url=disposable_url, workflow_v2=True, llm_workflow=True)
    )
    app.dependency_overrides[current_owner] = lambda: {"id": str(owner)}
    with TestClient(app) as client:
        for state, http_status in (("queued", 202), ("failed", 502), ("succeeded", 200)):
            oid, body = commands[state]
            replay = client.post(f"/api/v2/drafts/{draft}/analyses", json=body)
            assert replay.status_code == http_status, replay.text
            read = client.get(replay.headers["location"]).json()
            assert read["operationId"] == str(oid) and read["status"] == state
            assert read["stages"] == {"analysis": "pending"}
            if state == "failed":
                assert replay.json()["error"] == read["error"]["code"]
            if state == "succeeded":
                assert replay.json() == read["result"] == {"applied": False}


@pytest.mark.parametrize("collision", [False, True])
def test_b08_upgrade_reserves_existing_keys_or_rejects_ambiguity(historical_commands, collision):
    engine, owner, project, _, commands = historical_commands
    operation = commands["queued"][0]
    key = commands["succeeded"][1]["operationId"] if collision else str(uuid4())
    with engine.begin() as connection:
        migrate(connection, target="0013_llm_command_aliases")
        connection.execute(
            text("UPDATE llm_operations SET kind='agreement' WHERE id=:id"), {"id": operation}
        )
        connection.execute(
            text("INSERT INTO llm_command_aliases VALUES (:owner,:project,:key,:id,'alias')"),
            {"owner": owner, "project": project, "key": key, "id": operation},
        )
    if collision:
        with pytest.raises(IntegrityError) as conflict, engine.begin() as connection:
            migrate(connection, target="head")
        assert conflict.value.orig.sqlstate == "23505"
    with engine.begin() as connection:
        if collision:
            assert current_revision(connection) == "0013_llm_command_aliases"
            assert connection.scalar(text("SELECT to_regclass('public.llm_command_keys')")) is None
        else:
            migrate(connection, target="head")
            reserved = set(
                connection.scalars(text("SELECT command_key::text FROM llm_command_keys"))
            )
            assert reserved == {key, *(body["operationId"] for _, body in commands.values())}
        assert connection.execute(
            text("SELECT command_key::text,operation_id,request_hash FROM llm_command_aliases")
        ).one() == (key, operation, "alias")


@pytest.mark.parametrize(
    "release",
    ["0007_nonblocking_llm", "0014_llm_command_keys", "0015_portal_access", "0016_guest_sessions"],
)
def test_previous_release_upgrade_preserves_rows_and_refuses_downgrade(disposable_url, release):
    engine = create_engine(normalize_url(disposable_url))
    try:
        with engine.begin() as connection:
            migrate(connection, target=release)
            connection.exec_driver_sql("SET LOCAL search_path TO public")
            connection.exec_driver_sql(
                "INSERT INTO users(email,password_hash) VALUES ('upgrade@example.test','synthetic')"
            )
            connection.exec_driver_sql(
                "INSERT INTO projects(user_id,name,industry,scope,updated_at) "
                "SELECT id,'Preserved','Development','original scope',now() FROM users"
            )
            connection.exec_driver_sql(
                "INSERT INTO drafts(project_id,draft_document,request_text,"
                "analysis_is_stale,revision) "
                "SELECT id,'{}','preserved request',true,1 FROM projects"
            )
            connection.exec_driver_sql(
                "INSERT INTO history_entries(project_id,date,request,verdict,summary,"
                "check_snapshot,schema_version,source_kind) SELECT id,'2026-10-01',"
                "'preserved','in_scope','original','{}',1,'legacy_unverified' FROM projects"
            )
            tables = ["users", "projects", "drafts", "history_entries"]
            if release != "0007_nonblocking_llm":
                portal_user = uuid4()
                owner = connection.exec_driver_sql(
                    "INSERT INTO users(portal_tenant_id,portal_region,portal_user_id) "
                    "VALUES('anytoolai','ru',%s) RETURNING id",
                    (portal_user,),
                ).scalar_one()
                connection.exec_driver_sql("INSERT INTO profiles(user_id) SELECT id FROM users")
                connection.exec_driver_sql(
                    "INSERT INTO profile_preferences(profile_id) SELECT id FROM profiles"
                )
                connection.exec_driver_sql(
                    "INSERT INTO llm_operations(owner_id,project_id,draft_id,source_revision,kind,"
                    "command_key,request_hash,frozen_input,input_hash,policy,status,deadline_at) "
                    "SELECT p.user_id,p.id,d.id,d.revision,'check',gen_random_uuid(),"
                    "repeat('d',64),"
                    "'{}',repeat('e',64),'{}','queued',now()+interval '1 hour' FROM projects p "
                    "JOIN drafts d ON d.project_id=p.id"
                )
                assert (
                    connection.exec_driver_sql("SELECT count(*) FROM llm_command_keys").scalar_one()
                    == 1
                )
                connection.exec_driver_sql(
                    "INSERT INTO portal_sessions(browser_key_hash,session_hash,portal_token,"
                    "user_id,consumer_id,tenant_id,region,portal_user_id,expires_at) "
                    "VALUES(repeat('a',64),repeat('b',64),repeat('c',43),%s,"
                    "'scope-creep-guard','anytoolai','ru',%s,now()+interval '30 minutes')",
                    (owner, portal_user),
                )
                tables += [
                    "profiles",
                    "profile_preferences",
                    "portal_sessions",
                    "llm_operations",
                    "llm_command_keys",
                ]
            before = {
                table: connection.exec_driver_sql(
                    f"SELECT to_jsonb(t) FROM {table} t ORDER BY to_jsonb(t)"
                ).all()
                for table in tables
            }
        with engine.begin() as connection:
            migrate(connection, target="head")
            assert current_revision(connection) == current_head(connection)
            migrate(connection, target="head")
            assert current_revision(connection) == "0017_guest_limits"
            for table, expected in before.items():
                if table == "users":
                    # 0009 and 0011 add historical columns; 0012 adds the unbound Portal
                    # triple and retires the local session and verification requirements.
                    # Compare the whole row: unexpected additions or data changes fail.
                    expected = [
                        (
                            {
                                **row,
                                **(
                                    {
                                        "email_verified_at": None,
                                        "password_changed_at": None,
                                        "portal_tenant_id": None,
                                        "portal_region": None,
                                        "portal_user_id": None,
                                    }
                                    if release == "0007_nonblocking_llm"
                                    else {}
                                ),
                                "is_guest": False,
                            },
                        )
                        for (row,) in expected
                    ]
                assert (
                    connection.exec_driver_sql(
                        f"SELECT to_jsonb(t) FROM {table} t ORDER BY to_jsonb(t) - 'is_guest'"
                    ).all()
                    == expected
                )
        with engine.begin() as connection:
            with pytest.raises(ValueError, match="migration_downgrade_refused"):
                migrate(connection, target=release)
        with engine.begin() as connection:
            migrate(connection, target="head")
    finally:
        engine.dispose()


def test_populated_recovery_upgrade_drops_local_auth_and_keeps_history(disposable_url):
    engine = create_engine(normalize_url(disposable_url))
    try:
        with engine.begin() as connection:
            migrate(connection, target="0011_password_recovery")
            connection.exec_driver_sql("SET LOCAL search_path TO public")
            owner = connection.exec_driver_sql(
                "INSERT INTO users(email,password_hash,session_version,"
                "email_verification_required) VALUES ('legacy@example.test','synthetic',2,true) "
                "RETURNING id"
            ).scalar_one()
            connection.exec_driver_sql(
                "INSERT INTO auth_tokens(user_id,purpose,token_hash,created_at,expires_at) "
                "VALUES (%s,'reset_password',%s,now(),now()+interval '24 hours')",
                (owner, "a" * 64),
            )
            connection.exec_driver_sql(
                "INSERT INTO email_confirmation_attempts(user_id,source_hash) VALUES (%s,%s)",
                (owner, "b" * 64),
            )
            connection.exec_driver_sql(
                "INSERT INTO email_jobs(purpose,recipient,user_id,locale) VALUES "
                "('password_recovery','legacy@example.test',%s,'en')",
                (owner,),
            )
            connection.exec_driver_sql(
                "INSERT INTO recovery_limits(id,window_started_at,count,expires_at) VALUES "
                "('source',now(),1,now()+interval '1 hour')"
            )
            connection.exec_driver_sql(
                "INSERT INTO projects(user_id,name,industry,scope,updated_at) "
                "SELECT id,'Preserved','Development','original scope',now() FROM users"
            )
        with engine.begin() as connection:
            migrate(connection, target="head")
            assert current_revision(connection) == current_head(connection)
            for table in (
                "auth_tokens",
                "email_confirmation_attempts",
                "email_jobs",
                "recovery_limits",
            ):
                assert (
                    connection.exec_driver_sql(f"SELECT to_regclass('public.{table}')").scalar()
                    is None
                )
            row = connection.exec_driver_sql("SELECT to_jsonb(u) FROM users u").scalar_one()
            assert row["id"] == str(owner)
            assert {
                key: value for key, value in row.items() if key not in {"id", "created_at"}
            } == {
                "email": "legacy@example.test",
                "password_hash": "synthetic",
                "email_verified_at": None,
                "password_changed_at": None,
                "portal_tenant_id": None,
                "portal_region": None,
                "portal_user_id": None,
                "is_guest": False,
            }
            assert connection.exec_driver_sql("SELECT count(*) FROM projects").scalar_one() == 1
            # An unbound historical owner can never receive a server session.
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.exec_driver_sql(
                    "INSERT INTO portal_sessions(session_hash,portal_token,user_id,consumer_id,"
                    "tenant_id,region,portal_user_id,created_at,expires_at,browser_key_hash) "
                    "VALUES (%s,%s,%s,'scope-creep-guard','anytoolai','ru',gen_random_uuid(),now(),"
                    "now()+interval '30 minutes',repeat('a',64))",
                    ("c" * 64, "synthetic-delegation-" + "t" * 43, owner),
                )
        with engine.begin() as connection:
            migrate(connection, target="head")
    finally:
        engine.dispose()


def test_head_drift_is_detected_before_any_change(disposable_url):
    engine = create_engine(normalize_url(disposable_url))
    try:
        with engine.begin() as connection:
            migrate(connection, target="head")
        with engine.connect() as connection:
            connection.exec_driver_sql(
                "UPDATE alembic_version SET version_num = '0011_password_recovery'"
            )
            with pytest.raises(SchemaCompatibilityError):
                verify_runtime_schema(connection)
        for ddl in (
            "ALTER TABLE guest_sessions DROP CONSTRAINT guest_sessions_is_guest_check",
            "ALTER TABLE portal_sessions DROP CONSTRAINT portal_sessions_portal_token_check",
            "CREATE TABLE unexpected_table(id integer)",
            "ALTER TABLE users DROP CONSTRAINT users_portal_identity_check",
        ):
            # Roll back each mutation so an earlier failure cannot mask later drift.
            with engine.connect() as connection:
                connection.exec_driver_sql(ddl)
                with pytest.raises(SchemaCompatibilityError):
                    migrate(connection, target="head")
                assert current_revision(connection) == current_head(connection)
    finally:
        engine.dispose()


def test_dev1061_b02_damaged_previous_head_cannot_advance(disposable_url):
    engine = create_engine(normalize_url(disposable_url))
    with engine.begin() as connection:
        migrate(connection, target="0015_portal_access")
        connection.exec_driver_sql("ALTER TABLE users DROP CONSTRAINT users_portal_identity_check")
        with pytest.raises(SchemaCompatibilityError):
            migrate(connection, target="head")
        assert current_revision(connection) == "0015_portal_access"
        assert (
            connection.exec_driver_sql("SELECT to_regclass('public.guest_sessions')").scalar()
            is None
        )
    engine.dispose()


def test_database_lock_timeout_is_bounded_and_retryable(disposable_url, monkeypatch, caplog):
    engine = create_engine(normalize_url(disposable_url))
    monkeypatch.setenv("SCOPE_GUARD_MIGRATION_LOCK_TIMEOUT_SECONDS", "0.25")
    try:
        from scope_guard.database.migrations import MIGRATION_LOCK_ID

        with engine.begin() as holder:
            holder.exec_driver_sql("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK_ID,))
            with engine.begin() as connection:
                with pytest.raises(TimeoutError, match="migration_lock_timeout"):
                    migrate(connection, target="head")
        with engine.begin() as connection:
            migrate(connection, target="head")
        assert "migration_lock_timeout" in caplog.text
    finally:
        engine.dispose()
