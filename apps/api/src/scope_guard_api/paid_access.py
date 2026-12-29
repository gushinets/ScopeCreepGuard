"""Compose the verified Portal read with the existing admission transaction."""

from collections.abc import Callable
from datetime import datetime

from scope_guard.database.repositories.portal_access import PortalAccessRevisions
from scope_guard.database.repositories.portal_sessions import PortalSessions
from scope_guard.database.repositories.workflow import WorkflowUnitOfWork
from scope_guard.database.unit_of_work import SqlAlchemyUnitOfWork
from scope_guard.domain.auth.portal import PortalUnavailable, VerifiedSession
from scope_guard.integrations.anytoolai.access import AccessSnapshot
from scope_guard.integrations.anytoolai.portal import PortalClient
from scope_guard.services.llm.access import AccessCheck, PaidAccessDecision
from sqlalchemy.exc import SQLAlchemyError


class PortalPaidAccess:
    def __init__(
        self,
        work: Callable[[], SqlAlchemyUnitOfWork],
        portal: PortalClient | None,
        verified: VerifiedSession | None,
        clock: Callable[[], datetime],
    ) -> None:
        self.work, self.portal, self.verified, self.clock = work, portal, verified, clock

    async def check_session(self, work: WorkflowUnitOfWork) -> PaidAccessDecision:
        verified = self.verified
        if verified is None:
            return PaidAccessDecision.SESSION_ENDED
        try:
            expires_at = await PortalSessions(work.work.session).lock_verified_session(verified)
        except SQLAlchemyError:
            return PaidAccessDecision.UNAVAILABLE
        if expires_at is None or self.clock() >= min(verified.expires_at, expires_at):
            return PaidAccessDecision.SESSION_ENDED
        return PaidAccessDecision.ALLOWED

    async def observe(self) -> AccessCheck[WorkflowUnitOfWork]:
        snapshot, evidence = await self._observe()

        async def decide(work: WorkflowUnitOfWork) -> PaidAccessDecision:
            verified = self.verified
            if verified is None:
                return PaidAccessDecision.SESSION_ENDED
            revisions = PortalAccessRevisions.for_session(work.work.session, verified)
            try:
                await revisions.lock()
                policy_current = await revisions.policy_is_current(verified)
                recorded = await revisions.read()
            except SQLAlchemyError:
                return PaidAccessDecision.UNAVAILABLE
            session = await self.check_session(work)
            if session is not PaidAccessDecision.ALLOWED:
                return session
            now = self.clock()
            if (
                snapshot is None
                or not policy_current
                or now >= snapshot.expires_at
                or recorded
                != (
                    snapshot.access_revision,
                    snapshot.consumer_policy_revision,
                    snapshot.access_revision,
                    evidence,
                )
            ):
                return PaidAccessDecision.UNAVAILABLE
            if snapshot.metered_allowance(now) is None:
                return PaidAccessDecision.NO_RIGHT
            return PaidAccessDecision.ALLOWED

        return decide

    async def _observe(self) -> tuple[AccessSnapshot | None, str | None]:
        verified = self.verified
        if self.portal is None or verified is None:
            return None, None
        try:
            snapshot = await self.portal.access_snapshot(verified.identity, self.clock)
            evidence = snapshot.evidence()
            async with self.work() as work:
                revisions = PortalAccessRevisions.for_session(work.session, verified)
                await revisions.lock()
                if (
                    not await revisions.policy_is_current(verified)
                    or self.clock() >= snapshot.expires_at
                ):
                    return None, None
                if not await revisions.observe(
                    snapshot.consumer_policy_revision, snapshot.access_revision, evidence
                ):
                    return None, None
                if self.clock() >= snapshot.expires_at:
                    return None, None
                await work.commit()
        except (PortalUnavailable, SQLAlchemyError):
            return None, None
        return snapshot, evidence
