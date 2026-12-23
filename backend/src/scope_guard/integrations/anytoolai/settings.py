import re
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SecretStr,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings

SERVICE_KEY = r"[A-Za-z0-9._~+/-]{32,256}={0,2}"
CONSUMER_ID = "scope-creep-guard"
TECHNICAL_SOURCE_ID = CONSUMER_ID
PRODUCT_ID = "scope_creep_guard"
METRIC_KEY = "scope_creep_guard.checks"
UNIT = "check"


class PortalSettings(BaseModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    api_url: str = Field(repr=False)
    consumer_id: str = Field(pattern=r"^[a-z][a-z0-9-]{0,63}$")
    tenant_id: str
    region: str
    introspect_timeout: float = Field(gt=0, le=30, allow_inf_nan=False)
    service_key: SecretStr = Field(repr=False)
    backend_service_key: SecretStr = Field(repr=False)
    backend_previous_service_key: SecretStr | None = Field(default=None, repr=False)
    backend_permissions: frozenset[str] = frozenset()

    @field_validator("api_url")
    @classmethod
    def validate_origin(cls, value: str, info: ValidationInfo) -> str:
        try:
            return api_origin(value, production=(info.context or {}).get("production", True))
        except ValueError:
            raise ValueError("invalid_portal_api_origin") from None

    @field_validator("tenant_id", "region")
    @classmethod
    def validate_scope(cls, value: str) -> str:
        if not value or any(char.isspace() or not char.isprintable() for char in value):
            raise ValueError("invalid_portal_scope")
        return value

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


def api_origin(value: str, *, production: bool) -> str:
    if any(char.isspace() or not char.isprintable() for char in value) or any(
        char in value for char in "\\?#"
    ):
        raise ValueError("invalid_portal_api_origin")
    url = urlsplit(value)
    if (
        not url.hostname
        or url.username is not None
        or url.port == 0
        or url.path not in {"", "/"}
        or (
            url.scheme != "https"
            and not (
                url.scheme == "http"
                and not production
                and url.hostname in {"localhost", "127.0.0.1", "::1"}
            )
        )
    ):
        raise ValueError("invalid_portal_api_origin")
    return value.rstrip("/")


class PortalEnvironment(BaseSettings):
    production: bool = False
    portal_api_url: str | None = Field(default=None, repr=False)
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
        if all(
            value is None
            for value in (
                self.portal_backend_service_key,
                self.portal_backend_previous_service_key,
                self.portal_backend_permissions,
            )
        ):
            return self
        values = {name: getattr(self, "portal_" + name) for name in PortalSettings.model_fields}
        if "portal_introspect_timeout" not in self.model_fields_set:
            values["introspect_timeout"] = None
        try:
            values["backend_permissions"] = (self.portal_backend_permissions or "").split()
            self._portal = PortalSettings.model_validate(
                values, context={"production": self.production}
            )
        except ValueError:
            raise ValueError("invalid_or_incomplete_portal_configuration") from None
        return self
