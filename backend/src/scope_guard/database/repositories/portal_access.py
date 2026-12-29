"""Durable access floors and evidence, serialized with V2 policy observations."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from scope_guard.database.repositories.portal_sessions import lock_portal_owner
from scope_guard.domain.auth.portal import VerifiedSession


class PortalAccessRevisions:
    def __init__(
        self, session: AsyncSession, consumer: str, tenant: str, region: str, portal_user: UUID
    ) -> None:
        self.session = session
        self.scope = (consumer, tenant, region, portal_user)
        self.params = dict(
            zip(("consumer", "tenant", "region", "portal_user"), self.scope, strict=True)
        )

    @classmethod
    def for_session(
        cls, session: AsyncSession, verified: VerifiedSession
    ) -> "PortalAccessRevisions":
        return cls(session, verified.consumer_id, *verified.identity.identity)

    async def lock(self) -> None:
        await lock_portal_owner(self.session, *self.scope)

    async def policy_is_current(self, verified: VerifiedSession) -> bool:
        policy = await self.session.scalar(
            text(
                "SELECT max_revision FROM portal_policy_revisions "
                "WHERE consumer_id=:consumer AND user_id=:owner"
            ),
            {"consumer": verified.consumer_id, "owner": verified.owner_id},
        )
        return policy == verified.identity.consumer_policy_revision

    async def read(self):
        return (
            await self.session.execute(
                text(
                    "SELECT max_access_revision, observed_policy_revision,"
                    " observed_access_revision,"
                    " evidence FROM portal_access_revisions WHERE consumer_id=:consumer "
                    "AND tenant_id=:tenant AND region=:region AND portal_user_id=:portal_user"
                ),
                self.params,
            )
        ).one_or_none()

    async def invalidate(self, revision: int) -> None:
        await self.lock()
        await self.session.execute(
            text(
                "INSERT INTO portal_access_revisions(consumer_id,tenant_id,region,portal_user_id,"
                "max_access_revision) VALUES(:consumer,:tenant,:region,:portal_user,:revision) "
                "ON CONFLICT (consumer_id,tenant_id,region,portal_user_id) DO UPDATE "
                "SET max_access_revision=EXCLUDED.max_access_revision "
                "WHERE portal_access_revisions.max_access_revision < EXCLUDED.max_access_revision"
            ),
            {**self.params, "revision": revision},
        )

    async def observe(self, policy: int, revision: int, evidence: str) -> bool:
        # The caller holds the owner lock while checking P and the snapshot deadline.
        current = await self.read()
        if current is not None:
            if revision < current.max_access_revision:
                return False
            if (policy, revision) == (
                current.observed_policy_revision,
                current.observed_access_revision,
            ):
                return evidence == current.evidence
        await self.session.execute(
            text(
                "INSERT INTO portal_access_revisions(consumer_id,tenant_id,region,portal_user_id,"
                "max_access_revision,observed_policy_revision,"
                "observed_access_revision,evidence) "
                "VALUES(:consumer,:tenant,:region,:portal_user,:revision,:policy,"
                ":revision,:evidence) "
                "ON CONFLICT (consumer_id,tenant_id,region,portal_user_id) DO UPDATE SET "
                "max_access_revision=EXCLUDED.max_access_revision, "
                "observed_policy_revision=EXCLUDED.observed_policy_revision, "
                "observed_access_revision=EXCLUDED.observed_access_revision, "
                "evidence=EXCLUDED.evidence"
            ),
            {**self.params, "policy": policy, "revision": revision, "evidence": evidence},
        )
        return True
