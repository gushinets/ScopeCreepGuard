"""One-off catalog capture on owned disposable PostgreSQL; never application startup."""

import importlib.util
import json
import sys
from pathlib import Path

from integration.support import DisposablePostgres, prepare_alembic
from sqlalchemy import create_engine

from scope_guard.database.schema_verification import inspect_profile_schema, inspect_schema


def main():
    guest = sys.argv[1:] == ["--guest"]
    revision = "0016_guest_sessions" if guest else "0012_portal_sessions"
    spec = importlib.util.spec_from_file_location(
        "portal_sessions_migration", f"alembic/versions/{revision}.py"
    )
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with DisposablePostgres() as server, server.database() as url:
        prepare_alembic(url, target=migration.down_revision)
        engine = create_engine(url.replace("postgresql://", "postgresql+psycopg://"))
        with engine.begin() as db:
            db.exec_driver_sql(migration.SQL)
            catalog = (
                inspect_schema(db, ("users", "guest_sessions"))
                if guest
                else inspect_profile_schema(db, portal_sessions=True)
            )
            Path(f"src/scope_guard/database/{revision}_schema.json").write_text(
                json.dumps(catalog, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
        engine.dispose()


if __name__ == "__main__":
    main()
