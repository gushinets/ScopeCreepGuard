"""Verified AnyToolAI Portal identity and typed delegation failures.

The product never sees a raw Portal response, a service key or a delegated
token in an error: services and routes receive only a verified owner or one of
these failures, and every failure closes access.
"""

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID

CALLBACK_PATH = "/portal-session/callback"
AUTHORIZE_SUFFIX = "/backend/authorize"
# Portal V2 caps a delegation at 30 minutes, also when the parent lives longer.
MAX_DELEGATION_SECONDS = 30 * 60
SESSION_TOKEN = re.compile(r"^[A-Za-z0-9_-]{43}$")


def portal_url(value: str, *, origin_only: bool, production: bool = False) -> str:
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        # Parser errors can echo credentials or a malformed port.
        raise ValueError("invalid_portal_url") from None
    local = url.hostname in {"localhost", "127.0.0.1", "::1"}
    if (
        url.scheme not in {"http", "https"}
        or not url.hostname
        or url.username is not None
        or url.password is not None
        or any(c in value for c in "?#\\")
        or not value.isprintable()
        or " " in value
        or port == 0
        or (origin_only and url.path not in {"", "/"})
        or (not origin_only and not url.path.startswith("/"))
        or (url.scheme == "http" and (production or not local))
    ):
        raise ValueError("invalid_portal_url")
    return value


@dataclass(frozen=True)
class AuthorizationAttempt:
    """One browser attempt; the callback itself stays configured in the Portal."""

    state: str
    code_verifier: str = field(repr=False)
    code_challenge: str
    authorize_url: str


@dataclass(frozen=True)
class VerifiedOwner:
    """Identity triple proven by the Portal for this consumer and contour."""

    tenant_id: str
    region: str
    user_id: UUID
    consumer_policy_revision: int
    valid_until: datetime

    @property
    def identity(self) -> tuple[str, str, UUID]:
        return self.tenant_id, self.region, self.user_id


@dataclass(frozen=True)
class PortalCredential:
    """Only the integration and its persistence adapter unwrap the private credential."""

    value: str = field(repr=False)


@dataclass(frozen=True)
class VerifiedSession:
    owner_id: UUID
    session_hash: str = field(repr=False)
    consumer_id: str
    identity: VerifiedOwner
    expires_at: datetime


@dataclass(frozen=True)
class DelegatedGrant:
    """A freshly exchanged and already introspected delegation."""

    credential: PortalCredential
    owner: VerifiedOwner


class PortalError(Exception):
    """Base class for every delegation refusal that must fail closed."""


class PortalUnavailable(PortalError):
    """The dependency refused, timed out or answered something unverifiable."""

    def __init__(self, retry_after: int | None = None):
        super().__init__("portal_unavailable")
        self.retry_after = retry_after


class PortalCodeInvalid(PortalError):
    """The one-time code is unknown, used, expired, foreign or bound elsewhere."""


class PortalSessionExpired(PortalError):
    """The delegated token reached its own expiry."""


class PortalSessionRevoked(PortalError):
    """The parent Portal authority is gone: revoked, expired, unverified or foreign."""


def digest(raw: str) -> str:
    """Hash an opaque session identifier or state before it reaches storage."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def local_destination(value: object) -> str:
    """Keep only a same-origin path; anything else returns to the workspace root."""
    if not isinstance(value, str) or not value or len(value) > 512:
        return "/"
    if value != "/" and (not value.startswith("/") or value.startswith("//")):
        return "/"
    if re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff\\#]", value):
        return "/"
    for key, _ in parse_qsl(value.partition("?")[2], keep_blank_values=True):
        if key.lower() in {"token", "userid", "password"}:
            return "/"
    return value
