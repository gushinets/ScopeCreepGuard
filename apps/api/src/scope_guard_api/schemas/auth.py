from uuid import UUID

from scope_guard_api.schemas.shared import WireModel


class UserResponse(WireModel):
    """The internal owner only; the Portal keeps every account attribute."""

    id: UUID
