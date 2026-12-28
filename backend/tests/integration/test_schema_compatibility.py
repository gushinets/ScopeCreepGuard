import asyncio
import importlib.util
from pathlib import Path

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


def test_b08_command_alias_catalog_and_scope_constraints(llm_http):
    from scope_guard.database.schema_verification import verify_runtime_schema

    test = llm_http
    draft = test.prepare("agreement")
    url = f"/api/v2/drafts/{draft['id']}/agreement"
    first, second = [test.client.post(url, json=test.command(draft, "agreement")) for _ in range(2)]
    assert first.status_code == second.status_code == 202
    assert first.json() == second.json()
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
        with connection.begin_nested() as damaged:
            connection.execute(
                text("ALTER TABLE llm_command_aliases DROP CONSTRAINT llm_command_aliases_pkey")
            )
            with pytest.raises(SchemaCompatibilityError):
                verify_runtime_schema(connection)
            damaged.rollback()
        verify_runtime_schema(connection)


@pytest.mark.parametrize("damaged", [False, True])
def test_b08_api_and_worker_refuse_missing_alias_schema(
    disposable_url, monkeypatch, tmp_path, damaged
):
    engine = create_engine(normalize_url(disposable_url))
    with engine.begin() as connection:
        migrate(connection, target="head" if damaged else "0012_portal_sessions")
        previous = current_revision(connection)
        if damaged:
            connection.execute(text("DROP TABLE llm_command_aliases"))
    settings = Settings(
        _env_file=None,
        database_url=disposable_url,
        workflow_v2=True,
        llm_workflow=True,
    )
    app = create_app(settings)
    with pytest.raises(SchemaCompatibilityError), TestClient(app):
        pytest.fail("API accepted an incompatible schema")
    spec = importlib.util.spec_from_file_location(
        "command_schema_worker", Path(__file__).parents[3] / "apps/worker/main.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "Path", lambda path: tmp_path / Path(path).name)
    monkeypatch.setattr(module, "Settings", lambda: settings)

    async def start_worker():
        database = Database(normalize_url(disposable_url))
        monkeypatch.setattr(module, "create_database", lambda _: database)
        try:
            with pytest.raises(SchemaCompatibilityError):
                await module.main()
        finally:
            await database.close()

    asyncio.run(start_worker())
    with engine.connect() as connection:
        assert current_revision(connection) == previous
        assert connection.scalar(text("SELECT to_regclass('public.llm_command_aliases')")) is None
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
