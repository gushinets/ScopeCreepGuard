"""AnyToolAI decision port for new metered operations."""

from collections.abc import Awaitable, Callable
from enum import Enum
from typing import Protocol


class PaidAccessDecision(Enum):
    ALLOWED = "allowed"
    NO_RIGHT = "no_right"
    UNAVAILABLE = "unavailable"
    SESSION_ENDED = "session_ended"


type AccessCheck[Work] = Callable[[Work], Awaitable[PaidAccessDecision]]


class PaidAccessPort[Work](Protocol):
    async def check_session(self, work: Work) -> PaidAccessDecision: ...

    async def observe(self) -> AccessCheck[Work]: ...
