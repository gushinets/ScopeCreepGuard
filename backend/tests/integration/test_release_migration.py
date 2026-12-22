"""Release migration invariants against exclusively owned PostgreSQL databases."""

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError

from scope_guard.database.migrations import current_head, current_revision, migrate
from scope_guard.database.schema_verification import (
    SchemaCompatibilityError,
    verify_portal_sessions_schema,
)
from scope_guard.database.session import normalize_url

pytestmark = pytest.mark.integration


def test_previous_release_upgrade_preserves_rows_and_refuses_downgrade(disposable_url):
    engine = create_engine(normalize_url(disposable_url))
    try:
        with engine.begin() as connection:
            migrate(connection, target="0007_nonblocking_llm")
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
            before = {
                table: connection.exec_driver_sql(f"SELECT to_jsonb(t) FROM {table} t").all()
                for table in ("users", "projects", "drafts", "history_entries")
            }
        with engine.begin() as connection:
            migrate(connection, target="head")
            assert current_revision(connection) == current_head(connection)
            for table, expected in before.items():
                if table == "users":
                    # 0009 and 0011 add historical columns; 0012 adds the unbound Portal
                    # triple and retires the local session and verification requirements.
                    # Compare the whole row: unexpected additions or data changes fail.
                    expected = [
                        (
                            {
                                **row,
                                "email_verified_at": None,
                                "password_changed_at": None,
                                "portal_tenant_id": None,
                                "portal_region": None,
                                "portal_user_id": None,
                            },
                        )
                        for (row,) in expected
                    ]
                assert (
                    connection.exec_driver_sql(f"SELECT to_jsonb(t) FROM {table} t").all()
                    == expected
                )
        with engine.begin() as connection:
            with pytest.raises(ValueError, match="migration_downgrade_refused"):
                migrate(connection, target="0007_nonblocking_llm")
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
                verify_portal_sessions_schema(connection)
        for ddl in (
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
