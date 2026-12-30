import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from fastapi import FastAPI, Request
from scope_guard.core.logging import configure_logging
from scope_guard.database.queries.drafts import DraftReadWork
from scope_guard.database.queries.evaluations import EvaluationReadWork
from scope_guard.database.queries.projects import ProjectReadWork
from scope_guard.database.repositories.portal_sessions import PortalUnitOfWork
from scope_guard.database.repositories.projects import ProjectUnitOfWork
from scope_guard.database.session import create_database
from scope_guard.integrations.anytoolai.auth import authorize_backend, authorize_manifest
from scope_guard.integrations.anytoolai.manifest import build_manifest
from scope_guard.integrations.documents.technical.operations import TechnicalOperations
from scope_guard.integrations.llm.openai import OpenAIGeneration
from scope_guard.integrations.llm.rate_limit import GenerationLimiter
from scope_guard.services.auth.use_cases import AuthService
from scope_guard.services.projects.use_cases import ProjectService


def capability_manifest(request: Request) -> dict:
    state = request.app.state
    query = request.query_params
    tenants, regions = query.getlist("tenant_id"), query.getlist("region")
    authorize_manifest(
        state.settings.portal,
        request.headers.getlist("authorization"),
        request.headers.getlist("origin"),
        tenants,
        regions,
    )
    return build_manifest(tenants[0], regions[0], datetime.fromtimestamp(state.clock(), UTC))


async def access_invalidation(request: Request) -> None:
    from scope_guard.integrations.anytoolai.access import AccessInvalidation, strict_json
    from scope_guard.integrations.anytoolai.errors import ManifestRefused

    settings = authorize_backend(
        request.app.state.settings.portal,
        request.headers.getlist("authorization"),
        request.headers.getlist("origin"),
        "access:invalidate",
        "access_invalidation_forbidden",
    )
    if (
        request.url.query
        or request.headers.get("content-type", "").split(";")[0].strip().lower()
        != "application/json"
    ):
        raise ManifestRefused(422, "invalid_access_invalidation")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 8192:
            raise ManifestRefused(422, "invalid_access_invalidation")
        body.extend(chunk)
    try:
        payload = AccessInvalidation.model_validate(strict_json(bytes(body)))
    except (ValueError, RecursionError):
        raise ManifestRefused(422, "invalid_access_invalidation") from None
    if (payload.tenant_id, payload.region) != (settings.tenant_id, settings.region):
        raise ManifestRefused(403, "access_invalidation_scope_forbidden")
    await apply_access_invalidation(request, settings.consumer_id, payload)


async def apply_access_invalidation(request: Request, consumer: str, payload) -> None:
    from scope_guard.database.repositories.portal_access import PortalAccessRevisions
    from scope_guard.integrations.anytoolai.errors import ManifestRefused
    from sqlalchemy.exc import SQLAlchemyError

    database = getattr(request.app.state, "database", None)
    if database is None:
        raise ManifestRefused(503, "integration_unavailable")
    try:
        async with database.new_uow() as work:
            revisions = PortalAccessRevisions(
                work.session, consumer, payload.tenant_id, payload.region, payload.user_id
            )
            await revisions.invalidate(payload.access_revision)
            await work.commit()
    except SQLAlchemyError:
        raise ManifestRefused(503, "integration_unavailable") from None


def auth_service(request: Request) -> AuthService:
    state = request.app.state
    database = getattr(state, "database", None)
    return AuthService(
        (lambda: PortalUnitOfWork(database.new_uow())) if database else None,
        getattr(state, "portal", None),
        state.settings.portal_consumer_id or "",
        lambda: datetime.fromtimestamp(state.clock(), UTC),
        guest_enabled=state.settings.guest_enabled,
        guest_ttl_seconds=state.settings.guest_ttl_seconds,
    )


def profile_service(request: Request):
    from scope_guard.database.repositories.profiles import ProfilesUnitOfWork
    from scope_guard.services.profiles.service import ProfileService

    return ProfileService(lambda: ProfilesUnitOfWork(request.app.state.database.new_uow()))


def project_service(request: Request) -> ProjectService:
    return ProjectService(
        lambda: ProjectUnitOfWork(request.app.state.database.new_uow()),
        reads=lambda: ProjectReadWork(request.app.state.database.new_uow()),
    )


def draft_service(request: Request):
    from scope_guard.database.repositories.draft_persistence import DraftUnitOfWork
    from scope_guard.services.drafts.use_cases import DraftService

    return DraftService(
        lambda: DraftUnitOfWork(request.app.state.database.new_uow()),
        request.app.state.clock,
        reads=lambda: DraftReadWork(request.app.state.database.new_uow()),
    )


def evaluation_service(request: Request):
    from scope_guard.database.repositories.evaluations import EvaluationUnitOfWork
    from scope_guard.services.evaluations.use_cases import EvaluationService

    return EvaluationService(
        lambda: EvaluationUnitOfWork(request.app.state.database.new_uow()),
        reads=lambda: EvaluationReadWork(request.app.state.database.new_uow()),
    )


def generation_service(request: Request):
    from scope_guard.database.queries.generation import GenerationReadWork
    from scope_guard.integrations.auth.draft_proofs import DraftProofs
    from scope_guard.services.analysis.use_cases import GenerationUseCases

    state = request.app.state
    secret = state.settings.auth_secret.get_secret_value() if state.settings.auth_secret else ""
    return GenerationUseCases(
        lambda: GenerationReadWork(state.database.new_uow()),
        state.generator,
        DraftProofs(secret, state.clock),
        state.generation_limiter,
        state.clock,
    )


def document_use_cases(request: Request):
    from scope_guard.database.repositories.draft_persistence import DraftUnitOfWork
    from scope_guard.services.documents.use_cases import DocumentUseCases

    database = request.app.state.database
    return DocumentUseCases(
        lambda: DraftUnitOfWork(database.new_uow()),
        lambda: ProjectUnitOfWork(database.new_uow()),
    )


def lifespan(settings):
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(settings.log_level)
        logging.getLogger("scope_guard").info("Backend started")
        database = create_database(settings)
        app.state.database = database
        try:
            if (
                settings.llm_workflow
                or app.state.portal is not None
                or (settings.portal and "access:invalidate" in settings.portal.backend_permissions)
            ):
                from scope_guard.database.schema_verification import verify_runtime_schema

                if database is None:
                    raise RuntimeError("Portal and LLM workflows require a database")
                async with database.engine.begin() as connection:
                    await connection.run_sync(verify_runtime_schema)
            yield
        finally:
            await app.state.generator.close()
            if getattr(app.state, "portal", None) is not None:
                await app.state.portal.aclose()
            if database is not None:
                await database.close()

    return lifespan


def configure_app(application, settings):
    application.state.export_storage = object_storage(settings)
    application.state.generator = OpenAIGeneration(
        settings.openai_api_key.get_secret_value() if settings.openai_api_key else "",
        model=settings.openai_model,
    )
    application.state.generation_limiter = GenerationLimiter()
    application.state.technical_operations = TechnicalOperations()
    application.state.portal = portal_client(settings)
    for name in ("openai", "httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.CRITICAL)


def portal_client(settings):
    """The only server-side owner of the Portal service credential."""
    if settings.portal_authorize_url is None:
        return None
    from scope_guard.integrations.anytoolai.portal import PortalClient

    return PortalClient(
        api_url=settings.portal_api_url,
        authorize_url=settings.portal_authorize_url,
        service_key=settings.portal_service_key.get_secret_value(),
        consumer_id=settings.portal_consumer_id,
        tenant_id=settings.portal_tenant_id,
        region=settings.portal_region,
        exchange_timeout=settings.portal_exchange_timeout,
        introspect_timeout=settings.portal_introspect_timeout,
        production=settings.production,
    )


def document_renderer(request: Request):
    from scope_guard.services.documents.rendering import DocumentRendering

    return DocumentRendering(request.app.state.technical_operations)


def extraction_service(request: Request):
    from scope_guard.services.scope_extraction.use_cases import ExtractionService

    return ExtractionService(request.app.state.technical_operations)


def health_service(request: Request):
    from scope_guard.services.health.service import HealthService

    return HealthService(getattr(request.app.state, "database", None))


def draft_proof_service(request: Request):
    from scope_guard.integrations.auth.draft_proofs import DraftProofs
    from scope_guard.services.drafts.proofs import DraftProofService

    state = request.app.state
    secret = state.settings.auth_secret.get_secret_value() if state.settings.auth_secret else ""
    return DraftProofService(lambda: DraftProofs(secret, state.clock))


def object_storage(settings):
    if not settings.export_bucket:
        return None
    from scope_guard.integrations.storage.s3 import S3ObjectStorage

    return S3ObjectStorage(
        settings.export_bucket,
        endpoint=settings.export_endpoint or None,
        region=settings.export_region,
        access_key=settings.export_access_key.get_secret_value()
        if settings.export_access_key
        else None,
        secret_key=settings.export_secret_key.get_secret_value()
        if settings.export_secret_key
        else None,
    )


def workflow_service(request: Request):
    from scope_guard.database.repositories.workflow import WorkflowUnitOfWork
    from scope_guard.services.drafts.workflow import WorkflowService

    state = request.app.state
    return WorkflowService(
        lambda: WorkflowUnitOfWork(state.database.new_uow()),
        state.generator,
        state.generation_limiter,
        state.export_storage,
    )


def llm_operations_service(request: Request):
    if not request.app.state.settings.llm_workflow:
        return None
    from scope_guard.database.repositories.llm import LlmSQLStore
    from scope_guard.database.repositories.workflow import WorkflowUnitOfWork
    from scope_guard.integrations.llm.detection import select
    from scope_guard.integrations.llm.policy import policy
    from scope_guard.services.llm.operations import LlmOperations

    from scope_guard_api.paid_access import PortalPaidAccess

    state = request.app.state
    metered: frozenset[str] = getattr(state, "paid_metered_operations", frozenset())
    return LlmOperations(
        lambda: WorkflowUnitOfWork(state.database.new_uow()),
        LlmSQLStore(state.database.new_uow),
        policy(state.settings),
        state.generation_limiter,
        language_selector=select,
        paid_metered_operations=metered,
        paid_access=PortalPaidAccess(
            state.database.new_uow,
            state.portal,
            getattr(request.state, "verified_session", None),
            lambda: datetime.fromtimestamp(state.clock(), UTC),
        )
        if metered
        else None,
        guest_session=getattr(request.state, "guest_session", None),
        guest_limit=state.settings.guest_max_operations,
        guest_daily_limit=state.settings.guest_operations_per_day,
        clock=lambda: datetime.fromtimestamp(state.clock(), UTC),
    )


def legacy_llm_result(request, owner, style, value):
    if style == "workflow":
        return value
    if style == "analyze":
        from scope_guard.domain.analysis.domain import DraftProofBinding, DraftProofClaims, freeze
        from scope_guard.domain.analysis.normalization import parse_snapshot
        from scope_guard.integrations.auth.draft_proofs import DraftProofs

        run = value["analysisRun"]
        snapshot = {
            **run["projectSnapshot"],
            "version": 1,
            "documentLanguage": run["requestedDocumentLanguage"],
        }
        proof = DraftProofs(
            request.app.state.settings.auth_secret.get_secret_value(), request.app.state.clock
        ).issue(
            DraftProofClaims(
                DraftProofBinding(
                    str(owner), run["projectId"], run["requestText"], run["interfaceLocale"]
                ),
                parse_snapshot(run["resultSnapshot"], run["interfaceLocale"]),
                freeze(snapshot),
            )
        )
        return {"result": run["resultSnapshot"], "projectSnapshot": snapshot, "proof": proof}
    document = value["draft"]["draftDocument"]
    if style == "reply":
        return {"reply": document["reply"]["text"]}
    if style == "materials":
        order = document["changeOrder"]
        return {
            "materials": {
                "clientLanguage": document["reply"]["language"],
                "replies": document["reply"]["generated"],
                "changeOrder": None
                if order is None
                else {k: order[k] for k in ("description", "timelineImpact", "rationale", "note")},
                **({"changeOrderLabels": order["changeOrderLabels"]} if order else {}),
            }
        }
    result = {
        **value["analysisRun"]["resultSnapshot"],
        "changeOrder": {
            k: document["changeOrder"][k]
            for k in (
                "description",
                "estimatedHours",
                "additionalCost",
                "currency",
                "timelineImpact",
                "rationale",
                "note",
            )
        },
    }
    return {"result": result}
