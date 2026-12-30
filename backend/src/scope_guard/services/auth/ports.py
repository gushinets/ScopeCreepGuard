"""Ports for Portal-delegated sessions; no transport or persistence types leak in."""

from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Any, Protocol, Self
from uuid import UUID

from scope_guard.domain.auth.portal import (
    AuthorizationAttempt,
    DelegatedGrant,
    PortalCredential,
    VerifiedOwner,
)

SESSION_COOKIE_NAME = "scg_session"


class PortalPort(Protocol):
    def begin(self) -> AuthorizationAttempt: ...

    async def exchange(self, code: str, code_verifier: str) -> DelegatedGrant: ...

    async def introspect(self, credential: PortalCredential) -> VerifiedOwner: ...


class PortalOwnersPort(Protocol):
    async def create_guest(self) -> UUID: ...

    async def find(self, tenant_id: str, region: str, portal_user_id: UUID) -> UUID | None: ...

    async def resolve(
        self, tenant_id: str, region: str, portal_user_id: UUID
    ) -> tuple[UUID, bool]: ...


class PortalProfilesPort(Protocol):
    async def create(self, owner: UUID, *, analytics_excluded: bool = False) -> Any: ...

    async def observe(self, owner: UUID) -> UUID | None: ...


class PortalSessionsPort(Protocol):
    async def allow_guest_start(self, source: str, now: datetime, maximum: int) -> bool: ...

    async def open_guest_session(
        self, session_hash: str, user_id: UUID, now: datetime, expires_at: datetime
    ) -> None: ...

    async def find_guest_session(self, session_hash: str) -> tuple[UUID, datetime] | None: ...

    async def close_guest_session(self, session_hash: str) -> None: ...

    async def begin_attempt(
        self,
        *,
        browser_hash: str,
        state: str,
        challenge: str,
        verifier: str,
        return_to: str,
        now: datetime,
    ) -> UUID: ...

    async def consume_attempt(
        self, *, browser_hash: str, state: str, now: datetime
    ) -> tuple[str, str] | None: ...

    async def cancel_attempts(self, browser_hash: str, now: datetime) -> None: ...

    async def current_attempt(
        self, browser_hash: str, state: str, now: datetime
    ) -> UUID | None: ...

    async def revoke_attempt(self, browser_hash: str, attempt_id: UUID) -> None: ...

    async def close_browser(self, browser_hash: str) -> None: ...

    async def open_session(
        self,
        *,
        attempt_id: UUID,
        session_hash: str,
        browser_hash: str,
        credential: PortalCredential,
        user_id: UUID,
        consumer_id: str,
        tenant_id: str,
        region: str,
        portal_user_id: UUID,
        expires_at: datetime,
        now: datetime,
    ) -> None: ...

    async def find_session(self, session_hash: str) -> dict[str, Any] | None: ...

    async def close_session(self, session_hash: str) -> None: ...

    async def record_policy(
        self, consumer_id: str, user_id: UUID, revision: int, now: datetime
    ) -> bool: ...

    async def purge(self, now: datetime) -> None: ...


class PortalWork(Protocol):
    @property
    def owners(self) -> PortalOwnersPort: ...

    @property
    def profiles(self) -> PortalProfilesPort: ...

    @property
    def sessions(self) -> PortalSessionsPort: ...

    async def __aenter__(self) -> Self: ...

    async def __aexit__(self, exc_type, exc, traceback) -> None: ...

    def savepoint(self) -> AbstractAsyncContextManager[object]: ...

    async def commit(self) -> None: ...
