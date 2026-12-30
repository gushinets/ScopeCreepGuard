"""Server-side Portal login attempts, delegated owners, sessions and policy floors."""

import json
from datetime import datetime, timedelta
from typing import Any, Self
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, AsyncSessionTransaction

from scope_guard.database.repositories.guest_limits import consume
from scope_guard.database.repositories.profiles import Profiles
from scope_guard.database.unit_of_work import SqlAlchemyUnitOfWork
from scope_guard.domain.auth.portal import PortalCredential, PortalUnavailable, VerifiedSession
from scope_guard.domain.auth.portal import digest as digest

ATTEMPT_TTL = timedelta(minutes=10)
ATTEMPT_RETENTION = timedelta(hours=1)
SESSION_RETENTION = timedelta(days=7)
PURGE_BATCH = 500


class PortalOwnerMissing(Exception):
    """The verified triple has no owner row and none could be created."""


class PortalOwners:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def create_guest(self) -> UUID:
        return (
            await self.session.execute(
                text("INSERT INTO users(is_guest) VALUES(true) RETURNING id")
            )
        ).scalar_one()

    async def resolve(self, tenant_id: str, region: str, portal_user_id: UUID) -> tuple[UUID, bool]:
        """Return the internal owner for a verified triple and whether it was created."""
        parameters = {"tenant": tenant_id, "region": region, "portal_user": portal_user_id}
        created = await self.session.scalar(
            text(
                "INSERT INTO users(portal_tenant_id,portal_region,portal_user_id) "
                "VALUES(:tenant,:region,:portal_user) "
                "ON CONFLICT (portal_tenant_id,portal_region,portal_user_id) DO NOTHING "
                "RETURNING id"
            ),
            parameters,
        )
        if created is not None:
            return created, True
        existing = await self.find(tenant_id, region, portal_user_id)
        if existing is None:
            raise PortalOwnerMissing()
        # Match admission's profile → Portal owner order before recording the policy floor.
        await self.session.execute(
            text("SELECT id FROM profiles WHERE user_id=:owner FOR UPDATE"), {"owner": existing}
        )
        return existing, False

    async def find(self, tenant_id: str, region: str, portal_user_id: UUID) -> UUID | None:
        return await self.session.scalar(
            text(
                "SELECT id FROM users WHERE portal_tenant_id=:tenant AND portal_region=:region "
                "AND portal_user_id=:portal_user"
            ),
            {"tenant": tenant_id, "region": region, "portal_user": portal_user_id},
        )


class PortalSessions:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def allow_guest_start(self, source: str, now: datetime, maximum: int) -> bool:
        await self.session.execute(
            text(
                "DELETE FROM guest_limits WHERE bucket IN (SELECT bucket FROM guest_limits "
                "WHERE resets_at<=:now ORDER BY resets_at LIMIT :batch FOR UPDATE SKIP LOCKED)"
            ),
            {"now": now, "batch": PURGE_BATCH},
        )
        end = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        return await consume(self.session, source, end, maximum)

    async def open_guest_session(
        self, session_hash: str, user_id: UUID, now: datetime, expires_at: datetime
    ) -> None:
        await self.session.execute(
            text(
                "INSERT INTO guest_sessions(session_hash,user_id,created_at,expires_at) "
                "VALUES(:hash,:owner,:now,:expires)"
            ),
            {"hash": session_hash, "owner": user_id, "now": now, "expires": expires_at},
        )

    async def find_guest_session(self, session_hash: str) -> tuple[UUID, datetime] | None:
        row = (
            await self.session.execute(
                text("SELECT user_id,expires_at FROM guest_sessions WHERE session_hash=:hash"),
                {"hash": session_hash},
            )
        ).one_or_none()
        return (row.user_id, row.expires_at) if row else None

    async def close_guest_session(self, session_hash: str) -> None:
        await self.session.execute(
            text("DELETE FROM guest_sessions WHERE session_hash=:hash"), {"hash": session_hash}
        )

    async def begin_attempt(
        self,
        *,
        browser_hash: str,
        state: str,
        challenge: str,
        verifier: str,
        return_to: str,
        now: datetime,
    ) -> UUID:
        """Replace this browser's pending attempt; the state itself is never stored."""
        await self.cancel_attempts(browser_hash, now)
        attempt_id = await self.session.scalar(
            text(
                "INSERT INTO portal_login_attempts(browser_key_hash,state_hash,code_challenge,"
                "code_verifier,return_to,created_at,expires_at) "
                "VALUES(:browser,:state,:challenge,:verifier,:return_to,:now,:expires) RETURNING id"
            ),
            {
                "browser": browser_hash,
                "state": digest(state),
                "challenge": challenge,
                "verifier": verifier,
                "return_to": return_to,
                "now": now,
                "expires": now + ATTEMPT_TTL,
            },
        )
        return attempt_id

    async def _lock_browser(self, browser_hash: str) -> None:
        # Serialize starts even when there is no previous attempt to lock.
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:browser, 0))"),
            {"browser": browser_hash},
        )

    async def consume_attempt(
        self, *, browser_hash: str, state: str, now: datetime
    ) -> tuple[str, str] | None:
        """Redeem one attempt atomically for this browser only."""
        await self._lock_browser(browser_hash)
        row = (
            (
                await self.session.execute(
                    text(
                        "UPDATE portal_login_attempts SET consumed_at=:now "
                        "WHERE state_hash=:state AND browser_key_hash=:browser "
                        "AND consumed_at IS NULL AND cancelled_at IS NULL AND expires_at>:now "
                        "RETURNING code_verifier,return_to"
                    ),
                    {"now": now, "state": digest(state), "browser": browser_hash},
                )
            )
            .mappings()
            .one_or_none()
        )
        return (row["code_verifier"], row["return_to"]) if row else None

    async def cancel_attempts(self, browser_hash: str, now: datetime) -> None:
        await self._lock_browser(browser_hash)
        await self.session.execute(
            text(
                "DELETE FROM portal_login_attempts WHERE browser_key_hash=:browser "
                "AND consumed_at IS NOT NULL"
            ),
            {"browser": browser_hash},
        )
        await self.session.execute(
            text(
                "UPDATE portal_login_attempts SET cancelled_at=:now "
                "WHERE browser_key_hash=:browser AND consumed_at IS NULL AND cancelled_at IS NULL"
            ),
            {"now": now, "browser": browser_hash},
        )

    async def current_attempt(self, browser_hash: str, state: str, now: datetime) -> UUID | None:
        # Serialize publication with start, logout and retry, after the Portal call.
        await self._lock_browser(browser_hash)
        return await self.session.scalar(
            text(
                "SELECT id FROM portal_login_attempts WHERE browser_key_hash=:browser "
                "AND state_hash=:state AND consumed_at IS NOT NULL AND expires_at>:now "
                "FOR UPDATE"
            ),
            {"browser": browser_hash, "state": digest(state), "now": now},
        )

    async def revoke_attempt(self, browser_hash: str, attempt_id: UUID) -> None:
        """Revoke one attempt whether pending, in flight or already published."""
        await self._lock_browser(browser_hash)
        params = {"browser": browser_hash, "id": attempt_id}
        await self.session.execute(
            text("DELETE FROM portal_login_attempts WHERE browser_key_hash=:browser AND id=:id"),
            params,
        )
        await self.session.execute(
            text("DELETE FROM portal_sessions WHERE browser_key_hash=:browser AND id=:id"),
            params,
        )

    async def close_browser(self, browser_hash: str) -> None:
        await self.session.execute(
            text("DELETE FROM portal_sessions WHERE browser_key_hash=:browser"),
            {"browser": browser_hash},
        )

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
    ) -> None:
        await self.session.execute(
            text(
                "INSERT INTO portal_sessions(id,browser_key_hash,session_hash,portal_token,user_id,"
                "consumer_id,tenant_id,region,portal_user_id,created_at,expires_at) "
                "VALUES(:id,:browser,:hash,:token,:owner,:consumer,:tenant,"
                ":region,:portal_user,:now,:expires)"
            ),
            {
                "browser": browser_hash,
                "id": attempt_id,
                "hash": session_hash,
                "token": credential.value,
                "owner": user_id,
                "consumer": consumer_id,
                "tenant": tenant_id,
                "region": region,
                "portal_user": portal_user_id,
                "now": now,
                "expires": expires_at,
            },
        )

    async def find_session(self, session_hash: str) -> dict[str, Any] | None:
        row = (
            (
                await self.session.execute(
                    text(
                        "SELECT user_id,consumer_id,tenant_id,region,portal_user_id,portal_token,"
                        "created_at,expires_at FROM portal_sessions WHERE session_hash=:hash"
                    ),
                    {"hash": session_hash},
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        session = dict(row)
        session["credential"] = PortalCredential(session.pop("portal_token"))
        return session

    async def lock_verified_session(self, verified: VerifiedSession) -> datetime | None:
        # A concurrent logout or account switch must wait until admission ends.
        return await self.session.scalar(
            text(
                "SELECT expires_at FROM portal_sessions WHERE session_hash=:hash "
                "AND user_id=:owner AND consumer_id=:consumer AND tenant_id=:tenant "
                "AND region=:region AND portal_user_id=:portal_user FOR SHARE"
            ),
            {
                "hash": verified.session_hash,
                "owner": verified.owner_id,
                "consumer": verified.consumer_id,
                "tenant": verified.identity.tenant_id,
                "region": verified.identity.region,
                "portal_user": verified.identity.user_id,
            },
        )

    async def close_session(self, session_hash: str) -> None:
        await self.session.execute(
            text("DELETE FROM portal_sessions WHERE session_hash=:hash"), {"hash": session_hash}
        )

    async def record_policy(
        self, consumer_id: str, user_id: UUID, revision: int, now: datetime
    ) -> bool:
        """Keep the highest verified revision; refuse a rollback without writing."""
        parameters = {
            "consumer": consumer_id,
            "owner": user_id,
            "revision": revision,
            "now": now,
        }
        identity = (
            await self.session.execute(
                text(
                    "SELECT portal_tenant_id,portal_region,portal_user_id "
                    "FROM users WHERE id=:owner"
                ),
                parameters,
            )
        ).one()
        await lock_portal_owner(self.session, consumer_id, *identity)
        select = text(
            "SELECT max_revision FROM portal_policy_revisions "
            "WHERE consumer_id=:consumer AND user_id=:owner FOR UPDATE"
        )
        current = (await self.session.execute(select, parameters)).scalar()
        if current is None:
            await self.session.execute(
                text(
                    "INSERT INTO portal_policy_revisions(consumer_id,user_id,max_revision,"
                    "updated_at) VALUES(:consumer,:owner,:revision,:now) "
                    "ON CONFLICT (consumer_id,user_id) DO NOTHING"
                ),
                parameters,
            )
            current = (await self.session.execute(select, parameters)).scalar()
        if current is None:
            raise RuntimeError("portal_policy_revision_missing")
        if current > revision:
            return False
        if current < revision:
            await self.session.execute(
                text(
                    "UPDATE portal_policy_revisions SET max_revision=:revision,updated_at=:now "
                    "WHERE consumer_id=:consumer AND user_id=:owner"
                ),
                parameters,
            )
        return True

    async def purge(self, now: datetime) -> None:
        """Delete records past their retention in bounded batches."""
        await self.session.execute(
            text(
                "DELETE FROM portal_login_attempts WHERE id IN (SELECT id FROM "
                "portal_login_attempts WHERE expires_at<:before ORDER BY expires_at LIMIT :batch)"
            ),
            {"before": now - ATTEMPT_RETENTION, "batch": PURGE_BATCH},
        )
        await self.session.execute(
            text(
                "DELETE FROM portal_sessions WHERE id IN (SELECT id FROM portal_sessions "
                "WHERE expires_at<:before ORDER BY expires_at LIMIT :batch)"
            ),
            {"before": now - SESSION_RETENTION, "batch": PURGE_BATCH},
        )
        await self.session.execute(
            text(
                "DELETE FROM guest_sessions WHERE session_hash IN (SELECT session_hash FROM "
                "guest_sessions WHERE expires_at<=:now ORDER BY expires_at LIMIT :batch)"
            ),
            {"now": now, "batch": PURGE_BATCH},
        )


class PortalUnitOfWork:
    def __init__(self, work: SqlAlchemyUnitOfWork):
        self.work = work
        self.owners: PortalOwners
        self.profiles: Profiles
        self.sessions: PortalSessions

    async def __aenter__(self) -> Self:
        await self.work.__aenter__()
        self.owners = PortalOwners(self.work.session)
        self.profiles = Profiles(self.work.session)
        self.sessions = PortalSessions(self.work.session)
        return self

    def savepoint(self) -> AsyncSessionTransaction:
        return self.work.session.begin_nested()

    async def commit(self) -> None:
        await self.work.commit()

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        await self.work.__aexit__(exc_type, exc, traceback)
        if isinstance(exc, SQLAlchemyError):
            raise PortalUnavailable() from None


async def lock_portal_owner(
    session: AsyncSession, consumer: str, tenant: str, region: str, portal_user: UUID
) -> None:
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": "portal-owner:" + json.dumps((consumer, tenant, region, str(portal_user)))},
    )
