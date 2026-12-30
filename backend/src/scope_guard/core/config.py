import re
from decimal import Decimal
from typing import Literal, Self
from urllib.parse import urlsplit

from pydantic import (
    AliasChoices,
    Field,
    ModelWrapValidatorHandler,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_core import InitErrorDetails
from pydantic_settings import SettingsConfigDict

from scope_guard.domain.auth.portal import CALLBACK_PATH, portal_url
from scope_guard.integrations.anytoolai.settings import PortalEnvironment


class Settings(PortalEnvironment):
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
    workflow_v2: bool = False
    llm_workflow: bool = False
    guest_enabled: bool = False
    guest_sessions_per_ip_hour: int = Field(default=5, gt=0)
    guest_operations_per_day: int = Field(default=100, gt=0)
    guest_max_operations: int = Field(default=2, gt=0)
    guest_ttl_seconds: int = Field(default=3600, gt=0)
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

    @model_validator(mode="after")
    def validate_portal(self):
        if self.portal_authorize_url is None:
            return self
        # The Portal redirects only to this fixed callback, so it must be the
        # product's own page on an origin that already admits browser requests.
        if self.portal_callback_url not in {
            origin + CALLBACK_PATH for origin in self.allowed_origins
        }:
            raise ValueError("invalid_portal_callback_url")
        portal_url(self.portal_callback_url, origin_only=False, production=self.production)
        if not self.auth_secret:
            raise ValueError("AUTH_SECRET must be set when Portal is configured")
        return self

    @model_validator(mode="wrap")
    @classmethod
    def protect_settings_input(
        cls, values: object, handler: ModelWrapValidatorHandler[Self]
    ) -> Self:
        # hide_input_in_errors only affects text. Model errors can retain the entire environment.
        try:
            return handler(values)
        except ValidationError as error:
            details = [
                InitErrorDetails(type=e["type"], loc=e["loc"], ctx=e.get("ctx", {}), input=None)
                for e in error.errors(include_input=False)
            ]
        raise ValidationError.from_exception_data(cls.__name__, details, hide_input=True)
