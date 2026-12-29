"""Portal-delegated entry, callback and per-request owner verification.

Every protected request proves its delegation again: a stored session only says
which Portal credential to introspect, never that access is still allowed.
"""

import secrets
from asyncio import CancelledError
from collections.abc import Callable
from datetime import datetime
from uuid import UUID

from scope_guard.domain.auth.portal import (
    SESSION_TOKEN,
    DelegatedGrant,
    PortalCodeInvalid,
    PortalSessionExpired,
    PortalSessionRevoked,
    PortalUnavailable,
    VerifiedSession,
    digest,
)
from scope_guard.domain.auth.validation import AuthError
from scope_guard.services.auth.ports import PortalPort, PortalWork


class AuthService:
    def __init__(
        self,
        work: Callable[[], PortalWork] | None,
        portal: PortalPort | None,
        consumer_id: str,
        clock: Callable[[], datetime],
    ):
        self.work, self.portal, self.consumer_id, self.clock = work, portal, consumer_id, clock

    def configured(self) -> tuple[Callable[[], PortalWork], PortalPort]:
        if self.work is None or self.portal is None:
            raise AuthError("errors.requestFailed", 503)
        return self.work, self.portal

    async def start(self, browser_hash: str | None, return_to: str) -> tuple[str, UUID]:
        """Bind one short-lived attempt to this browser and return the authorize URL."""
        work, portal = self.configured()
        if browser_hash is None:
            raise AuthError("errors.requestFailed", 503)
        attempt = portal.begin()
        now = self.clock()
        async with work() as unit:
            await unit.sessions.purge(now)
            attempt_id = await unit.sessions.begin_attempt(
                browser_hash=browser_hash,
                state=attempt.state,
                challenge=attempt.code_challenge,
                verifier=attempt.code_verifier,
                return_to=return_to,
                now=now,
            )
            await unit.commit()
        return attempt.authorize_url, attempt_id

    async def callback(
        self,
        browser_hash: str | None,
        code: object,
        state: object,
        previous_token: str | None = None,
    ) -> tuple[dict[str, str], str, datetime, str]:
        """Redeem one attempt, prove the delegation and open a server session."""
        work, portal = self.configured()
        if (
            browser_hash is None
            or not isinstance(code, str)
            or not isinstance(state, str)
            or not SESSION_TOKEN.fullmatch(code)
            or not SESSION_TOKEN.fullmatch(state)
        ):
            # Only the product's own 43-character state and code can be redeemed.
            raise AuthError("errors.portalLoginInvalid", 401)
        verifier, return_to = await self._consume_attempt(work, browser_hash, state)
        try:
            grant = await portal.exchange(code, verifier)
        except (PortalCodeInvalid, PortalSessionExpired, PortalSessionRevoked):
            raise AuthError("errors.portalLoginInvalid", 401) from None
        except PortalUnavailable as error:
            raise AuthError("errors.portalUnavailable", 503, error.retry_after) from None
        user, token = await self._publish_session(work, browser_hash, state, grant, previous_token)
        return user, token, grant.owner.valid_until, return_to

    async def _consume_attempt(
        self, work: Callable[[], PortalWork], browser_hash: str, state: str
    ) -> tuple[str, str]:
        # A lost answer must leave the attempt spent.
        now = self.clock()
        async with work() as unit:
            attempt = await unit.sessions.consume_attempt(
                browser_hash=browser_hash, state=state, now=now
            )
            await unit.commit()
        if attempt is None:
            raise AuthError("errors.portalLoginInvalid", 401)
        return attempt

    async def _publish_session(
        self,
        work: Callable[[], PortalWork],
        browser_hash: str,
        state: str,
        grant: DelegatedGrant,
        previous_token: str | None,
    ) -> tuple[dict[str, str], str]:
        now = self.clock()
        verified = grant.owner
        async with work() as unit:
            attempt_id = await unit.sessions.current_attempt(browser_hash, state, now)
            if attempt_id is None or verified.valid_until <= self.clock():
                # Keep verified revisions for existing owners without provisioning a failed login.
                existing = await unit.owners.find(*verified.identity)
                if existing is not None:
                    await unit.sessions.record_policy(
                        self.consumer_id, existing, verified.consumer_policy_revision, now
                    )
                    await unit.commit()
                raise AuthError("errors.portalLoginInvalid", 401)
            owner, created = await unit.owners.resolve(*verified.identity)
            if not await unit.sessions.record_policy(
                self.consumer_id, owner, verified.consumer_policy_revision, now
            ):
                raise AuthError("errors.portalUnavailable", 503)
            token = secrets.token_urlsafe(32)
            try:
                async with unit.savepoint():
                    if created:
                        await unit.profiles.create(owner)
                    else:
                        await unit.profiles.observe(owner)
                    if isinstance(previous_token, str) and SESSION_TOKEN.fullmatch(previous_token):
                        # Switching accounts in one browser never leaves the old session usable.
                        await unit.sessions.close_session(digest(previous_token))
                    await unit.sessions.close_browser(browser_hash)
                    await unit.sessions.open_session(
                        attempt_id=attempt_id,
                        browser_hash=browser_hash,
                        session_hash=digest(token),
                        credential=grant.credential,
                        user_id=owner,
                        consumer_id=self.consumer_id,
                        tenant_id=verified.tenant_id,
                        region=verified.region,
                        portal_user_id=verified.user_id,
                        expires_at=verified.valid_until,
                        now=now,
                    )
                    if verified.valid_until <= self.clock():
                        raise AuthError("errors.portalLoginInvalid", 401)
            except (Exception, CancelledError):
                # The savepoint isolates all login writes. For an existing owner the
                # verified floor must survive any failed login before we release its lock.
                if not created:
                    await unit.commit()
                raise
            await unit.commit()
        return {"id": str(owner)}, token

    async def owner(self, token: str | None) -> dict[str, str]:
        """Introspect the delegation and return the verified owner, or close access."""
        verified = await self.verified_session(token)
        return {"id": str(verified.owner_id)}

    async def verified_session(self, token: str | None) -> VerifiedSession:
        try:
            return await self._verified_session(token)
        except PortalUnavailable as error:
            raise AuthError("errors.portalUnavailable", 503, error.retry_after) from None

    async def _verified_session(self, token: str | None) -> VerifiedSession:
        if not isinstance(token, str) or not SESSION_TOKEN.fullmatch(token):
            # An absent or foreign cookie is refused before any dependency is consulted.
            raise AuthError("errors.authRequired", 401)
        work, portal = self.configured()
        session_hash = digest(token)
        now = self.clock()
        async with work() as unit:
            session = await unit.sessions.find_session(session_hash)
        if session is None:
            raise AuthError("errors.authRequired", 401)
        if session["expires_at"] <= now:
            await self._close(work, session_hash)
            raise AuthError("errors.authRequired", 401)
        try:
            verified = await portal.introspect(session["credential"])
        except (PortalSessionExpired, PortalSessionRevoked):
            # A confirmed refusal ends the session; only a dependency failure keeps it.
            await self._close(work, session_hash)
            raise AuthError("errors.authRequired", 401) from None
        stored_identity = session["tenant_id"], session["region"], session["portal_user_id"]
        if verified.identity != stored_identity or session["consumer_id"] != self.consumer_id:
            await self._close(work, session_hash)
            raise AuthError("errors.authRequired", 401)
        async with work() as unit:
            # The highest verified revision is kept even when the deadline passes.
            if not await unit.sessions.record_policy(
                self.consumer_id, session["user_id"], verified.consumer_policy_revision, now
            ):
                raise AuthError("errors.portalUnavailable", 503)
            current = await unit.sessions.find_session(session_hash)
            await unit.commit()
        if current is None:
            raise AuthError("errors.authRequired", 401)
        expires_at = min(current["expires_at"], verified.valid_until)
        if expires_at <= self.clock():
            # The deadline passed while verifying; the revision floor is already stored.
            await self._close(work, session_hash)
            raise AuthError("errors.authRequired", 401)
        return VerifiedSession(
            current["user_id"], session_hash, self.consumer_id, verified, expires_at
        )

    async def logout(self, token: str | None, browser_hash: str | None) -> None:
        """End the server session and this browser's attempt without calling the Portal."""
        if self.work is None:
            return
        async with self.work() as unit:
            if browser_hash:
                await unit.sessions.cancel_attempts(browser_hash, self.clock())
            try:
                async with unit.savepoint():
                    if browser_hash:
                        await unit.sessions.close_browser(browser_hash)
                    if isinstance(token, str) and SESSION_TOKEN.fullmatch(token):
                        await unit.sessions.close_session(digest(token))
            except (Exception, CancelledError):
                # Keep the cancellation even if deleting the session failed.
                await unit.commit()
                raise
            await unit.commit()

    async def retry_logout(
        self, session_hash: str, browser_hash: str, attempt_id: UUID | None
    ) -> None:
        """Only the original attempt and session are in scope, even after a rollback."""
        if self.work is None:
            raise AuthError("errors.requestFailed", 503)
        async with self.work() as unit:
            if attempt_id is not None:
                await unit.sessions.revoke_attempt(browser_hash, attempt_id)
            await unit.sessions.close_session(session_hash)
            await unit.commit()

    async def _close(self, work: Callable[[], PortalWork], session_hash: str) -> None:
        async with work() as unit:
            await unit.sessions.close_session(session_hash)
            await unit.commit()
