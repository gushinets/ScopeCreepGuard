"""One-off catalog capture on owned disposable PostgreSQL; never application startup."""

import importlib.util
import json
from pathlib import Path

from integration.support import DisposablePostgres, prepare_alembic
from sqlalchemy import create_engine

from scope_guard.database.schema_verification import inspect_profile_schema


def main():
    spec = importlib.util.spec_from_file_location(
        "portal_sessions_migration", "alembic/versions/0012_portal_sessions.py"
    )
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with DisposablePostgres() as server, server.database() as url:
        prepare_alembic(url, target="0011_password_recovery")
        engine = create_engine(url.replace("postgresql://", "postgresql+psycopg://"))
        with engine.begin() as db:
            db.exec_driver_sql(migration.SQL)
            catalog = inspect_profile_schema(db, portal_sessions=True)
            Path("src/scope_guard/database/0012_portal_sessions_schema.json").write_text(
                json.dumps(catalog, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
        engine.dispose()


if __name__ == "__main__":
    main()
