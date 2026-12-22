"""Explicit baseline-only ASGI fixture; never imported by production composition."""

from fastapi import Request
from historical_auth import HistoricalOwners
from scope_guard_api.main import create_app

from scope_guard.core.config import Settings


def create_historical_app():
    owners = HistoricalOwners()
    app = owners.install(create_app(Settings(_env_file=None)))

    @app.post("/__historical_owner", include_in_schema=False)
    async def historical_owner(request: Request):
        """Seed one owner of the frozen revision and return its fixture cookie."""
        owner = await owners.seed(app.state.database, (await request.json())["email"])
        return {"id": str(owner), "cookie": owners.cookie(owner)}

    return app
