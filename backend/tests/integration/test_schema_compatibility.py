import asyncio
import importlib.util
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from integration.support import replay_drizzle
from integration.test_llm_api import llm_http as llm_http
from scope_guard_api.main import create_app
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from scope_guard.core.config import Settings
from scope_guard.database.migrations import current_revision, migrate
from scope_guard.database.schema_verification import SchemaCompatibilityError
from scope_guard.database.session import Database, normalize_url

pytestmark = pytest.mark.integration


@pytest.fixture
def joined_agreement(llm_http):
    test = llm_http
    draft = test.prepare("agreement")
    url = f"/api/v2/drafts/{draft['id']}/agreement"
    commands = [test.command(draft, "agreement") for _ in range(2)]
    accepted = [test.client.post(url, json=command) for command in commands]
    assert accepted[0].status_code == accepted[1].status_code == 202
    assert accepted[0].json() == accepted[1].json()
    return test, url, commands[1], accepted[0].json()


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO llm_command_aliases "
        "SELECT a.owner_id,a.project_id,o.command_key,a.operation_id,a.request_hash "
        "FROM llm_command_aliases a JOIN llm_operations o USING (owner_id,project_id) "
        "WHERE o.kind='check'",
        "INSERT INTO llm_operations(owner_id,project_id,draft_id,source_revision,kind,"
        "command_key,request_hash,frozen_input,input_hash,policy,deadline_at) "
        "SELECT o.owner_id,o.project_id,o.draft_id,o.source_revision,o.kind,a.command_key,"
        "o.request_hash,o.frozen_input,o.input_hash,o.policy,o.deadline_at "
        "FROM llm_operations o JOIN llm_command_aliases a USING (owner_id,project_id) "
        "WHERE o.kind='check'",
        "UPDATE llm_command_aliases SET command_key="
        "(SELECT command_key FROM llm_operations WHERE kind='check')",
        "UPDATE llm_operations SET command_key="
        "(SELECT command_key FROM llm_command_aliases) WHERE kind='check'",
    ],
    ids=["insert-alias", "insert-primary", "update-alias", "update-primary"],
)
def test_b08_primary_and_alias_cannot_share_a_command_key(joined_agreement, statement):
    test, url, alias, accepted = joined_agreement
    with pytest.raises(IntegrityError) as conflict, test.engine.begin() as connection:
        connection.execute(text(statement))
    assert conflict.value.orig.sqlstate == "23505"
    assert test.client.post(url, json=alias).json() == accepted


def test_b08_unchanged_keys_stay_reserved_and_deleted_keys_are_reusable(joined_agreement):
    test, *_ = joined_agreement
    with test.engine.begin() as connection:
        connection.execute(text("UPDATE llm_operations SET owner_id=owner_id"))
        connection.execute(text("UPDATE llm_command_aliases SET command_key=command_key"))
        key = connection.execute(
            text("DELETE FROM llm_command_aliases RETURNING command_key")
        ).scalar_one()
        result = connection.execute(
            text("UPDATE llm_operations SET command_key=:key WHERE kind='check'"), {"key": key}
        )
        assert result.rowcount == 1


def test_b08_concurrent_database_writers_share_one_key_namespace(joined_agreement):
    test, *_ = joined_agreement
    key = uuid4()
    ready = Barrier(2, timeout=10)

    def claim(statement):
        try:
            with test.engine.begin() as connection:
                ready.wait()
                assert connection.execute(text(statement), {"key": key}).rowcount == 1
            return "accepted"
        except IntegrityError as conflict:
            return conflict.orig.sqlstate

    with ThreadPoolExecutor(2) as pool:
        results = pool.map(
            claim,
            [
                "UPDATE llm_operations SET command_key=:key WHERE kind='check'",
                "UPDATE llm_command_aliases SET command_key=:key",
            ],
        )
        assert sorted(results) == ["23505", "accepted"]


def test_b08_command_alias_catalog_and_scope_constraints(joined_agreement):
    from scope_guard.database.schema_verification import verify_runtime_schema

    test, *_ = joined_agreement
    with test.engine.begin() as connection:
        verify_runtime_schema(connection)
        with pytest.raises(IntegrityError), connection.begin_nested():
            connection.execute(
                text("INSERT INTO llm_command_aliases SELECT * FROM llm_command_aliases")
            )
        with pytest.raises(IntegrityError), connection.begin_nested():
            connection.execute(
                text(
                    "INSERT INTO llm_command_aliases SELECT owner_id,project_id,gen_random_uuid(),"
                    "gen_random_uuid(),request_hash FROM llm_command_aliases"
                )
            )
        with pytest.raises(IntegrityError), connection.begin_nested():
            connection.execute(text("DELETE FROM llm_command_keys"))
        for ddl in (
            "ALTER TABLE llm_command_aliases DROP CONSTRAINT llm_command_aliases_pkey",
            "ALTER TABLE llm_operations DISABLE TRIGGER maintain_llm_command_key",
            "ALTER TABLE llm_command_aliases DISABLE TRIGGER maintain_llm_command_key",
        ):
            with pytest.raises(SchemaCompatibilityError), connection.begin_nested():
                connection.execute(text(ddl))
                verify_runtime_schema(connection)
        verify_runtime_schema(connection)


@pytest.mark.parametrize(
    ("target", "damage"),
    [
        ("0012_portal_sessions", None),
        ("0013_llm_command_aliases", None),
        ("0014_llm_command_keys", None),  # DEV-1062 A02
        (
            "head",
            "ALTER TABLE portal_access_revisions DROP CONSTRAINT portal_access_revision_bounds",
        ),
        pytest.param("0015_portal_access", None, id="dev1061_b02_previous_head"),
        pytest.param(
            "head",
            "ALTER TABLE guest_sessions DROP CONSTRAINT guest_sessions_is_guest_check",
            id="dev1061_b02_missing_guest_constraint",
        ),
        pytest.param(
            "0015_portal_access",
            "ALTER TABLE users DROP CONSTRAINT users_portal_identity_check",
            id="dev1061_b02_damaged_previous_head",
        ),
        ("0016_guest_sessions", None),
        ("head", "DROP TABLE guest_limits"),
        ("head", "DROP TABLE public.alembic_version"),
        ("head", "DROP TABLE llm_command_aliases"),
        ("head", "ALTER TABLE llm_operations DISABLE TRIGGER maintain_llm_command_key"),
    ],
)
def test_b08_api_and_worker_refuse_incomplete_command_schema(
    disposable_url, monkeypatch, tmp_path, target, damage
):
    engine = create_engine(normalize_url(disposable_url))
    with engine.begin() as connection:
        migrate(connection, target=target)
        if damage:
            connection.execute(text(damage))
        previous = current_revision(connection)
        alias_table = connection.scalar(text("SELECT to_regclass('public.llm_command_aliases')"))
    expected_error = "missing_alembic_revision" if previous is None else None
    settings = Settings(
        _env_file=None,
        database_url=disposable_url,
        workflow_v2=True,
        llm_workflow=True,
    )
    app = create_app(settings)
    with pytest.raises(SchemaCompatibilityError, match=expected_error), TestClient(app):
        pytest.fail("API accepted an incompatible schema")
    spec = importlib.util.spec_from_file_location(
        "command_schema_worker", Path(__file__).parents[3] / "apps/worker/main.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "Path", lambda path: tmp_path / Path(path).name)

    async def start_worker():
        database = Database(normalize_url(disposable_url))
        monkeypatch.setattr(module, "create_database", lambda _: database)
        try:
            with pytest.raises(SchemaCompatibilityError, match=expected_error):
                await module.main()
        finally:
            await database.close()

    for role in ("llm", "exports"):
        monkeypatch.setattr(
            module, "Settings", lambda role=role: settings.model_copy(update={"worker_role": role})
        )
        asyncio.run(start_worker())
    with engine.connect() as connection:
        assert current_revision(connection) == previous
        assert (
            connection.scalar(text("SELECT to_regclass('public.llm_command_aliases')"))
            == alias_table
        )
    assert not (tmp_path / "scope-guard-worker-ready").exists()
    engine.dispose()


def test_current_drizzle_matches_frozen_manifest(disposable_url):
    from scope_guard.database.schema_verification import verify_baseline

    replay_drizzle(disposable_url)
    engine = create_engine(disposable_url.replace("postgresql://", "postgresql+psycopg://"))
    try:
        with engine.begin() as connection:
            verify_baseline(connection)
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "ddl",
    [
        "ALTER TABLE projects DROP COLUMN client",
        "ALTER TABLE projects ALTER COLUMN hourly_rate TYPE numeric(15,3)",
        "ALTER TABLE projects ALTER COLUMN scope DROP NOT NULL",
        "ALTER TABLE drafts ALTER COLUMN status SET DEFAULT 'other'",
        "DROP INDEX drafts_project_created_at_idx",
        "ALTER TYPE currency ADD VALUE 'GBP'",
        "ALTER TABLE projects DROP CONSTRAINT "
        "projects_commercial_terms_consistent; ALTER TABLE projects ADD "
        "CONSTRAINT projects_commercial_terms_consistent CHECK (true)",
        "ALTER TABLE evaluation_cases DROP CONSTRAINT "
        "evaluation_cases_history_entry_id_history_entries_id_fk; ALTER TABLE "
        "evaluation_cases ADD CONSTRAINT "
        "evaluation_cases_history_entry_id_history_entries_id_fk FOREIGN "
        "KEY(history_entry_id) REFERENCES history_entries(id) ON DELETE SET "
        "NULL",
        "ALTER TABLE drafts ADD COLUMN unexpected text",
        "CREATE TABLE unexpected_table(id integer)",
        "DROP TABLE evaluation_cases",
        "ALTER TABLE drafts ENABLE ROW LEVEL SECURITY",
    ],
)
def test_schema_drift_rejects_adoption_without_ledger_changes(disposable_url, ddl):
    from scope_guard.database.migrations import adopt_baseline
    from scope_guard.database.schema_verification import SchemaCompatibilityError

    replay_drizzle(disposable_url)
    engine = create_engine(disposable_url.replace("postgresql://", "postgresql+psycopg://"))
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(ddl)
        with engine.begin() as connection:
            with pytest.raises(SchemaCompatibilityError):
                adopt_baseline(connection)
            assert (
                connection.exec_driver_sql("SELECT to_regclass('public.alembic_version')").scalar()
                is None
            )
            assert (
                connection.exec_driver_sql(
                    "SELECT count(*) FROM drizzle.__drizzle_migrations"
                ).scalar()
                == 7
            )
    finally:
        engine.dispose()
