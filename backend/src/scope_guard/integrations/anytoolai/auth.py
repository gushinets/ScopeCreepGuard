import hmac
import re

from scope_guard.integrations.anytoolai.errors import ManifestRefused
from scope_guard.integrations.anytoolai.settings import SERVICE_KEY, PortalSettings

BEARER = re.compile(rf"(?i:Bearer) ({SERVICE_KEY})")


def authorize_backend(
    settings: PortalSettings | None,
    authorization: list[str],
    origins: list[str],
    permission: str,
    forbidden: str,
) -> PortalSettings:
    if origins:
        raise ManifestRefused(403, "origin_forbidden")
    if settings is None:
        raise ManifestRefused(503, "integration_unavailable")
    bearer = BEARER.fullmatch(authorization[0]) if len(authorization) == 1 else None
    if bearer is None or not any(
        [
            hmac.compare_digest(bearer[1], key.get_secret_value())
            for key in (settings.backend_service_key, settings.backend_previous_service_key)
            if key is not None
        ]
    ):
        raise ManifestRefused(401, "service_unauthorized")
    if permission not in settings.backend_permissions:
        raise ManifestRefused(403, forbidden)
    return settings


def authorize_manifest(
    settings: PortalSettings | None,
    authorization: list[str],
    origins: list[str],
    tenants: list[str],
    regions: list[str],
) -> None:
    settings = authorize_backend(
        settings, authorization, origins, "manifest:read", "manifest_forbidden"
    )
    if len(tenants) != 1 or len(regions) != 1 or not tenants[0] or not regions[0]:
        raise ManifestRefused(400, "invalid_manifest_scope")
    if (tenants[0], regions[0]) != (settings.tenant_id, settings.region):
        raise ManifestRefused(403, "manifest_scope_forbidden")
