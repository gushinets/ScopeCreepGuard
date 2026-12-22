"""Test-only owner resolution for deliberately pre-0012 workflow fixtures.

Never selected by runtime composition. Historical revisions have no Portal
tables, so these fixtures seed their own owner rows and resolve the API owner
dependency from an in-memory cookie map instead of product authentication.
"""

import secrets
from uuid import UUID

from fastapi import Request
from scope_guard_api import dependencies
from sqlalchemy import text

from scope_guard.services.auth.use_cases import AuthError


class HistoricalOwners:
    """In-memory sessions for fixtures that must stay on a historical revision."""

    def __init__(self):
        self.sessions: dict[str, str] = {}

    async def seed(self, database, email: str) -> UUID:
        """Insert one owner row of the frozen revision; it still requires credentials."""
        async with database.new_uow() as work:
            owner = await work.session.scalar(
                text(
                    "INSERT INTO users(email,password_hash) VALUES(:email,'synthetic') RETURNING id"
                ),
                {"email": email},
            )
            await work.commit()
        return owner

    def issue(self, owner) -> str:
        """Return the cookie value that stands for this owner inside these fixtures only."""
        token = secrets.token_urlsafe(32)
        self.sessions[token] = str(owner)
        return token

    def cookie(self, owner) -> str:
        return "scg_session=" + self.issue(owner)

    def install(self, app):
        """Resolve the API owner dependency from these sessions; never from a token."""

        async def current_owner(request: Request):
            owner = self.sessions.get(request.cookies.get("scg_session", ""))
            if owner is None:
                raise AuthError("errors.authRequired", 401)
            return {"id": owner}

        app.dependency_overrides[dependencies.current_owner] = current_owner
        return app
