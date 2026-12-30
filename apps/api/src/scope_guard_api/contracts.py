"""HTTP envelopes. Business models and repositories do not depend on transport."""

from typing import Literal
from uuid import UUID

from pydantic import Field, RootModel, StrictStr

from scope_guard_api.errors import ErrorCode
from scope_guard_api.schemas.analysis import AnalysisSnapshot
from scope_guard_api.schemas.auth import UserResponse
from scope_guard_api.schemas.change_orders import ClientMaterials
from scope_guard_api.schemas.drafts import DraftListItem, DraftResponse, ProjectSnapshot
from scope_guard_api.schemas.evaluations import EvaluationJsonlRecord, EvaluationResponse
from scope_guard_api.schemas.projects import HistoryEntryResponse, ProjectResponse
from scope_guard_api.schemas.shared import WireModel


class ErrorResponse(WireModel):
    error: ErrorCode
    fields: dict[str, Literal["required", "positive"]] | None = None


class OkResponse(WireModel):
    ok: Literal[True]


class AuthLogoutResponse(OkResponse):
    check_session: bool = Field(
        default_factory=bool, description="A different session cookie may be active."
    )


class AuthAuthorizeResponse(WireModel, extra="forbid"):
    authorize_url: StrictStr


class AuthEntryResponse(WireModel, extra="forbid"):
    start_url: StrictStr


class AuthStartResponse(RootModel[AuthAuthorizeResponse | AuthEntryResponse]):
    def to_wire(self) -> dict:
        return self.root.to_wire()


class AuthCallbackResponse(WireModel):
    user: UserResponse
    return_to: StrictStr


class AuthResponse(WireModel):
    user: UserResponse
    guest: Literal[True] | None = None


class AuthModeResponse(WireModel):
    guest_enabled: bool


class ProjectEnvelope(WireModel):
    project: ProjectResponse

    def to_wire(self):
        return {"project": self.project.to_wire()}


class ProjectsResponse(WireModel):
    projects: list[ProjectResponse]

    def to_wire(self):
        return {"projects": [project.to_wire() for project in self.projects]}


class HistoryResponse(WireModel):
    entry: HistoryEntryResponse

    def to_wire(self):
        return {"entry": self.entry.to_wire()}


class AnalyzeResponse(WireModel):
    result: AnalysisSnapshot
    project_snapshot: ProjectSnapshot
    proof: StrictStr


class ReplyResponse(WireModel):
    reply: StrictStr


class MaterialsResponse(WireModel):
    materials: ClientMaterials


class EstimateResponse(WireModel):
    result: AnalysisSnapshot


class CreatedHistoryEntry(HistoryEntryResponse):
    project_id: UUID


class DraftEnvelope(WireModel):
    draft: DraftResponse


class CreatedDraftResponse(DraftEnvelope):
    entry: CreatedHistoryEntry


class DraftsResponse(WireModel):
    drafts: list[DraftListItem]


class EvaluationEnvelope(WireModel):
    evaluation: EvaluationResponse


# Export is a sequence of records, not a JSON envelope; registered for coverage.
RESPONSE_MODELS = {
    "POST /api/auth/start": AuthStartResponse,
    "POST /api/auth/callback": AuthCallbackResponse,
    "GET /api/auth/me": AuthResponse,
    "POST /api/auth/logout": AuthLogoutResponse,
    "GET /api/projects": ProjectsResponse,
    "POST /api/projects": ProjectEnvelope,
    "GET /api/projects/{id}": ProjectEnvelope,
    "PATCH /api/projects/{id}": ProjectEnvelope,
    "DELETE /api/projects/{id}": OkResponse,
    "POST /api/projects/{id}/history": HistoryResponse,
    "POST /api/analyze": AnalyzeResponse,
    "POST /api/replies/regenerate": ReplyResponse,
    "POST /api/client-materials/language": MaterialsResponse,
    "POST /api/change-orders/estimate": EstimateResponse,
    "POST /api/drafts": CreatedDraftResponse,
    "GET /api/drafts": DraftsResponse,
    "GET /api/drafts/{draftId}": DraftEnvelope,
    "PUT /api/drafts/{draftId}": DraftEnvelope,
    "POST /api/evaluations": EvaluationEnvelope,
    "GET /api/evaluations/export": EvaluationJsonlRecord,
    "POST /api/locale": OkResponse,
}
