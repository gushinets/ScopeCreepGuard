import re
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SecretStr,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings

from scope_guard.domain.auth.portal import AUTHORIZE_SUFFIX, portal_url

SERVICE_KEY = r"[A-Za-z0-9._~+/-]{32,256}={0,2}"
CONSUMER_ID = "scope-creep-guard"
TECHNICAL_SOURCE_ID = CONSUMER_ID
PRODUCT_ID = "scope_creep_guard"
METRIC_KEY = "scope_creep_guard.checks"
UNIT = "check"


class PortalSettings(BaseModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    api_url: str = Field(repr=False)
    consumer_id: str
    tenant_id: str
    region: str
    introspect_timeout: float
    service_key: SecretStr = Field(repr=False)
    backend_service_key: SecretStr = Field(repr=False)
    backend_previous_service_key: SecretStr | None = Field(default=None, repr=False)
    backend_permissions: frozenset[str] = frozenset()

    @field_validator("service_key", "backend_service_key", "backend_previous_service_key")
    @classmethod
    def validate_key(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and not re.fullmatch(SERVICE_KEY, value.get_secret_value()):
            raise ValueError("invalid_portal_service_key")
        return value

    @model_validator(mode="after")
    def validate_distinct_keys(self):
        keys = [
            key
            for key in (
                self.service_key,
                self.backend_service_key,
                self.backend_previous_service_key,
            )
            if key is not None
        ]
        if len(set(keys)) != len(keys):
            raise ValueError("portal_service_keys_must_be_distinct")
        return self


class PortalEnvironment(BaseSettings):
    production: bool = False
    portal_api_url: str | None = Field(default=None, repr=False)
    portal_authorize_url: str | None = None
    portal_callback_url: str | None = None
    portal_exchange_timeout: float = Field(default=5, gt=0, le=30, allow_inf_nan=False)
    portal_consumer_id: str | None = None
    portal_tenant_id: str | None = None
    portal_region: str | None = None
    portal_introspect_timeout: float = Field(default=2, gt=0, le=30, allow_inf_nan=False)
    portal_service_key: SecretStr | None = Field(default=None, repr=False)
    portal_backend_service_key: SecretStr | None = Field(default=None, repr=False)
    portal_backend_previous_service_key: SecretStr | None = Field(default=None, repr=False)
    portal_backend_permissions: str | None = None
    _portal: PortalSettings | None = PrivateAttr(default=None)

    @property
    def portal(self) -> PortalSettings | None:
        return self._portal

    @model_validator(mode="after")
    def configure_portal(self):
        manifest_configured = any(
            value is not None
            for value in (
                self.portal_backend_service_key,
                self.portal_backend_previous_service_key,
                self.portal_backend_permissions,
            )
        )
        authorize_url, callback_url = self.portal_authorize_url, self.portal_callback_url
        login_configured = authorize_url is not None or callback_url is not None
        shared = (
            self.portal_api_url,
            self.portal_consumer_id,
            self.portal_tenant_id,
            self.portal_region,
            self.portal_service_key,
        )
        if not (manifest_configured or login_configured):
            if all(value is None for value in shared):
                return self
            raise ValueError("incomplete_portal_configuration")
        if any(value is None for value in shared):
            raise ValueError("incomplete_portal_configuration")
        self.portal_api_url = portal_url(
            self.portal_api_url, origin_only=True, production=self.production
        ).rstrip("/")
        if login_configured:
            if authorize_url is None or callback_url is None:
                raise ValueError("incomplete_portal_configuration")
            self.portal_authorize_url = portal_url(
                authorize_url, origin_only=False, production=self.production
            )
            if not urlsplit(self.portal_authorize_url).path.endswith(AUTHORIZE_SUFFIX):
                raise ValueError("invalid_portal_authorize_url")
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", self.portal_consumer_id):
            raise ValueError("invalid_portal_consumer_id")
        for value in (self.portal_tenant_id, self.portal_region):
            if not 1 <= len(value) <= 64 or not value.isprintable() or " " in value:
                raise ValueError("invalid_portal_scope")
        if not self.portal_service_key.get_secret_value():
            raise ValueError("invalid_portal_service_key")
        if not manifest_configured:
            return self
        if "portal_introspect_timeout" not in self.model_fields_set:
            raise ValueError("incomplete_portal_configuration")
        values = {name: getattr(self, "portal_" + name) for name in PortalSettings.model_fields}
        values["backend_permissions"] = (self.portal_backend_permissions or "").split()
        self._portal = PortalSettings.model_validate(values)
        return self
