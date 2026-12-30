from contextlib import contextmanager
from typing import Annotated

from fastapi import Depends, Request
from scope_guard.domain.auth.validation import AuthError
from scope_guard.services.auth.ports import SESSION_COOKIE_NAME
from scope_guard.services.auth.use_cases import AuthService, GuestSession, SessionOwner

import scope_guard_api.bootstrap as bootstrap


@contextmanager
def internal_request_errors():
    from fastapi import HTTPException
    from scope_guard.integrations.anytoolai.errors import ManifestRefused

    try:
        yield
    except ManifestRefused as error:
        headers = {"WWW-Authenticate": "Bearer"} if error.status == 401 else None
        raise HTTPException(error.status, detail={"code": str(error)}, headers=headers) from None


def capability_manifest(request: Request):
    with internal_request_errors():
        return bootstrap.capability_manifest(request)


async def access_invalidation(request: Request) -> None:
    with internal_request_errors():
        await bootstrap.access_invalidation(request)


def auth_service(request: Request) -> AuthService:
    return bootstrap.auth_service(request)


AuthDependency = Annotated[AuthService, Depends(auth_service)]


def profile_service(request: Request):
    return bootstrap.profile_service(request)


async def session_owner(request: Request, service: AuthService) -> SessionOwner:
    return await service.owner(request.cookies.get(SESSION_COOKIE_NAME))


async def current_owner(request: Request, service: AuthDependency) -> dict[str, str]:
    verified = await service.verified_session(request.cookies.get(SESSION_COOKIE_NAME))
    owner = {"id": str(verified.owner_id)}
    # A tab can still display A after another tab has switched the shared cookie to B.
    if request.headers.get("X-SCG-Owner", owner["id"]) != owner["id"]:
        raise AuthError("errors.authRequired", 401)
    if isinstance(verified, GuestSession):
        request.state.guest_session = verified.session_hash
    else:
        request.state.verified_session = verified
    return owner


def project_service(request: Request):
    return bootstrap.project_service(request)


def draft_service(request: Request):
    return bootstrap.draft_service(request)


def evaluation_service(request: Request):
    return bootstrap.evaluation_service(request)


def generation_service(request: Request):
    return bootstrap.generation_service(request)


def document_use_cases(request: Request):
    return bootstrap.document_use_cases(request)


def document_renderer(request: Request):
    return bootstrap.document_renderer(request)


def extraction_service(request: Request):
    return bootstrap.extraction_service(request)


def health_service(request: Request):
    return bootstrap.health_service(request)


def draft_proof_service(request: Request):
    return bootstrap.draft_proof_service(request)


def workflow_service(request: Request):
    return bootstrap.workflow_service(request)


def llm_operations_service(request: Request):
    return bootstrap.llm_operations_service(request)


def legacy_llm_result(request, owner, style, value):
    return bootstrap.legacy_llm_result(request, owner, style, value)
