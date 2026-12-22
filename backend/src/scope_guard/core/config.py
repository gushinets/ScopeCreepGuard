import re
from decimal import Decimal
from typing import Literal
from urllib.parse import urlsplit

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from scope_guard.domain.auth.portal import AUTHORIZE_SUFFIX, CALLBACK_PATH, portal_url


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SCOPE_GUARD_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
        hide_input_in_errors=True,
    )

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    allowed_origins: tuple[str, ...] = ()
    trusted_proxy_hosts: tuple[str, ...] = ()

    @field_validator("trusted_proxy_hosts")
    @classmethod
    def validate_proxy_hosts(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if len(values) > 8 or any(
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.:-]{0,252}", value) for value in values
        ):
            raise ValueError("invalid_trusted_proxy_hosts")
        return values

    auth_secret: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("SCOPE_GUARD_AUTH_SECRET", "AUTH_SECRET")
    )
    production: bool = False
    workflow_v2: bool = False
    llm_workflow: bool = False
    llm_semantic_review_enabled: bool = False
    worker_role: Literal["exports", "llm"] = "exports"
    llm_max_cost: Decimal = Field(default=Decimal("1.00"), gt=0, le=100)
    llm_input_rate_bound: Decimal | None = Field(default=None, gt=0)
    llm_output_rate_bound: Decimal | None = Field(default=None, gt=0)
    export_bucket: str | None = None
    export_endpoint: str | None = None
    export_region: str = "us-east-1"
    export_retention_days: int | None = Field(default=None, ge=1)
    export_access_key: SecretStr | None = None
    export_secret_key: SecretStr | None = None
    openai_api_key: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("SCOPE_GUARD_OPENAI_API_KEY", "OPENAI_API_KEY")
    )
    openai_model: str = Field(
        default="gpt-6-luna",
        validation_alias=AliasChoices("SCOPE_GUARD_OPENAI_MODEL", "OPENAI_MODEL"),
    )

    @field_validator("openai_model")
    @classmethod
    def validate_openai_model(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("openai_model must not be empty or whitespace-only")
        return value

    @field_validator("allowed_origins")
    @classmethod
    def validate_origins(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        for value in values:
            parsed = urlsplit(value)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.path
                or parsed.query
                or parsed.fragment
                or value != f"{parsed.scheme}://{parsed.netloc}"
            ):
                raise ValueError("invalid_allowed_origin")
        return values

    database_url: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("SCOPE_GUARD_DATABASE_URL", "DATABASE_URL")
    )

    portal_api_url: str | None = None
    portal_authorize_url: str | None = None
    portal_callback_url: str | None = None
    portal_consumer_id: str | None = None
    portal_tenant_id: str | None = None
    portal_region: str | None = None
    portal_service_key: SecretStr | None = None
    portal_exchange_timeout: float = Field(default=5, gt=0, le=30, allow_inf_nan=False)
    portal_introspect_timeout: float = Field(default=2, gt=0, le=30, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_portal(self):
        configured = (
            self.portal_api_url,
            self.portal_authorize_url,
            self.portal_callback_url,
            self.portal_consumer_id,
            self.portal_tenant_id,
            self.portal_region,
            self.portal_service_key,
        )
        if all(value is None for value in configured):
            return self
        if any(value is None for value in configured):
            raise ValueError("incomplete_portal_configuration")
        self.portal_api_url = portal_url(
            self.portal_api_url, origin_only=True, production=self.production
        ).rstrip("/")
        self.portal_authorize_url = portal_url(
            self.portal_authorize_url, origin_only=False, production=self.production
        )
        if not urlsplit(self.portal_authorize_url).path.endswith(AUTHORIZE_SUFFIX):
            raise ValueError("invalid_portal_authorize_url")
        # The Portal redirects only to this fixed callback, so it must be the
        # product's own page on an origin that already admits browser requests.
        if self.portal_callback_url not in {
            origin + CALLBACK_PATH for origin in self.allowed_origins
        }:
            raise ValueError("invalid_portal_callback_url")
        portal_url(self.portal_callback_url, origin_only=False, production=self.production)
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", self.portal_consumer_id):
            raise ValueError("invalid_portal_consumer_id")
        for value in (self.portal_tenant_id, self.portal_region):
            if not re.fullmatch(r"[^\s\x00-\x1f\x7f]{1,64}", value):
                raise ValueError("invalid_portal_scope")
        if not self.portal_service_key.get_secret_value():
            raise ValueError("invalid_portal_service_key")
        if not self.auth_secret:
            raise ValueError("AUTH_SECRET must be set when Portal is configured")
        return self
