import asyncio

import payments_portal_sdk as sdk
import pytest
from pydantic import ValidationError


def test_settings_default_without_external_configuration(monkeypatch):
    monkeypatch.delenv("SCOPE_GUARD_LOG_LEVEL", raising=False)
    from scope_guard.core.config import Settings

    assert Settings(_env_file=None).log_level == "INFO"


def test_log_level_can_be_configured(monkeypatch):
    monkeypatch.setenv("SCOPE_GUARD_LOG_LEVEL", "DEBUG")
    from scope_guard.core.config import Settings

    assert Settings(_env_file=None).log_level == "DEBUG"


def test_invalid_log_level_is_rejected(monkeypatch):
    monkeypatch.setenv("SCOPE_GUARD_LOG_LEVEL", "not-a-level")
    from scope_guard.core.config import Settings

    with pytest.raises(ValidationError):
        Settings(_env_file=None)


@pytest.mark.parametrize(
    "primary,alias,expected",
    [
        (None, None, "gpt-6-luna"),
        ("configured-model", "legacy-model", "configured-model"),
        (None, "legacy-model", "legacy-model"),
    ],
)
def test_openai_model_environment(monkeypatch, primary, alias, expected):
    from scope_guard.core.config import Settings

    for name, value in (("SCOPE_GUARD_OPENAI_MODEL", primary), ("OPENAI_MODEL", alias)):
        monkeypatch.delenv(name, raising=False)
        if value is not None:
            monkeypatch.setenv(name, value)
    assert Settings(_env_file=None).openai_model == expected


@pytest.mark.parametrize("name", ["SCOPE_GUARD_OPENAI_MODEL", "OPENAI_MODEL"])
@pytest.mark.parametrize("value", ["", " \t\n"])
def test_empty_openai_model_is_rejected(monkeypatch, name, value):
    from scope_guard.core.config import Settings

    monkeypatch.delenv("SCOPE_GUARD_OPENAI_MODEL", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.setenv(name, value)
    if name == "SCOPE_GUARD_OPENAI_MODEL":
        monkeypatch.setenv("OPENAI_MODEL", "legacy-model")
    with pytest.raises(ValidationError, match="openai_model must not be empty or whitespace-only"):
        Settings(_env_file=None)


def test_composition_root_passes_configured_model(monkeypatch):
    from types import SimpleNamespace

    from scope_guard_api import bootstrap

    from scope_guard.core.config import Settings

    calls = []
    monkeypatch.setattr(bootstrap, "OpenAIGeneration", lambda *args, **kwargs: calls.append(kwargs))
    monkeypatch.setenv("SCOPE_GUARD_OPENAI_MODEL", "configured-model")
    bootstrap.configure_app(SimpleNamespace(state=SimpleNamespace()), Settings(_env_file=None))
    assert calls == [{"model": "configured-model"}]


PORTAL = {
    "portal_api_url": "https://portal.example",
    "portal_authorize_url": "https://portal.example/ru/backend/authorize",
    "portal_callback_url": "https://app.example/portal-session/callback",
    "portal_consumer_id": "scope-creep-guard",
    "portal_tenant_id": "anytoolai",
    "portal_region": "ru",
    "portal_service_key": "synthetic-service-key",
    "allowed_origins": ("https://app.example",),
}


def portal_settings(**overrides):
    from scope_guard.core.config import Settings

    return Settings(_env_file=None, **{"auth_secret": "synthetic", **PORTAL, **overrides})


def test_portal_is_optional_without_configuration(monkeypatch):
    from scope_guard.core.config import Settings

    monkeypatch.delenv("SCOPE_GUARD_AUTH_SECRET", raising=False)
    monkeypatch.delenv("AUTH_SECRET", raising=False)
    for name in PORTAL:
        if name != "allowed_origins":
            monkeypatch.delenv(f"SCOPE_GUARD_{name.upper()}", raising=False)
    settings = Settings(_env_file=None)
    assert settings.auth_secret is None
    assert settings.portal_api_url is None
    assert settings.portal_authorize_url is None
    assert settings.portal_callback_url is None
    assert settings.portal_consumer_id is None
    assert settings.portal_service_key is None
    assert (settings.portal_exchange_timeout, settings.portal_introspect_timeout) == (5.0, 2.0)


@pytest.mark.parametrize("secret", [None, ""])
def test_portal_requires_browser_signing_secret(monkeypatch, secret):
    from scope_guard.core.config import Settings

    monkeypatch.delenv("SCOPE_GUARD_AUTH_SECRET", raising=False)
    monkeypatch.delenv("AUTH_SECRET", raising=False)
    if secret is not None:
        monkeypatch.setenv("AUTH_SECRET", secret)
    with pytest.raises(ValidationError, match="AUTH_SECRET must be set when Portal is configured"):
        Settings(_env_file=None, **PORTAL)


def test_complete_portal_configuration_is_accepted_without_exposing_the_key():
    settings = portal_settings(portal_api_url="https://portal.example/")
    assert settings.portal_api_url == "https://portal.example"
    assert settings.portal_authorize_url == PORTAL["portal_authorize_url"]
    assert settings.portal_callback_url == PORTAL["portal_callback_url"]
    assert settings.portal_consumer_id == "scope-creep-guard"
    assert settings.portal_service_key.get_secret_value() == "synthetic-service-key"
    assert "synthetic-service-key" not in repr(settings)


@pytest.mark.parametrize("missing", [name for name in PORTAL if name != "allowed_origins"])
def test_incomplete_portal_configuration_is_rejected(missing):
    from pydantic import ValidationError

    from scope_guard.core.config import Settings

    values = {name: value for name, value in PORTAL.items() if name != missing}
    with pytest.raises(ValidationError, match="incomplete_portal_configuration"):
        Settings(_env_file=None, **values)


@pytest.mark.parametrize(
    "overrides",
    [
        {"portal_api_url": "http://portal.example"},
        {"portal_authorize_url": "http://portal.example/ru/backend/authorize"},
        {"portal_api_url": "https://portal.example/internal"},
        {"portal_api_url": "https://portal.example?tenant=anytoolai"},
        {"portal_api_url": "https://user:secret@portal.example"},
        {"portal_api_url": "portal.example"},
        {"portal_authorize_url": "https://portal.example/ru/backend/authorize?next=/"},
        {"portal_authorize_url": "https://portal.example/ru/backend/authorize#code"},
        {"portal_authorize_url": "https://portal.example/ru/authorize"},
        {"portal_authorize_url": "https://portal.example"},
    ],
)
def test_portal_addresses_must_be_absolute_https_and_carry_no_query(overrides):
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="invalid_portal_url|invalid_portal_authorize_url"):
        portal_settings(**overrides)


def test_plain_http_is_limited_to_a_local_stand():
    local = {
        "portal_api_url": "http://127.0.0.1:8080",
        "portal_authorize_url": "http://127.0.0.1:3000/ru/backend/authorize",
        "portal_callback_url": "http://localhost:3000/portal-session/callback",
        "allowed_origins": ("http://localhost:3000",),
    }
    assert portal_settings(**local).portal_api_url == "http://127.0.0.1:8080"
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="invalid_portal_url"):
        portal_settings(**local, production=True)


@pytest.mark.parametrize("production", [False, True])
def test_portal_bootstrap_passes_configured_sdk_arguments(production, monkeypatch):
    from scope_guard_api.bootstrap import portal_client

    calls = []
    sdk_init = sdk.PortalClient.__init__

    def observe(client, **options):
        calls.append(options)
        sdk_init(client, **options)

    monkeypatch.setattr(sdk.PortalClient, "__init__", observe)
    addresses = (
        {}
        if production
        else {
            "portal_api_url": "http://127.0.0.1:8080",
            "portal_authorize_url": "http://127.0.0.1:3000/ru/backend/authorize",
            "portal_callback_url": "http://localhost:3000/portal-session/callback",
            "allowed_origins": ("http://localhost:3000",),
        }
    )
    for exchange, introspect in [(4, 1), (30, 1), (4, 30)]:
        settings = portal_settings(
            production=production,
            portal_exchange_timeout=exchange,
            portal_introspect_timeout=introspect,
            **addresses,
        )
        client = portal_client(settings)
        asyncio.run(client.aclose())
        (received,) = calls
        received.pop("transport")
        assert received == {
            "api_url": settings.portal_api_url,
            "authorize_url": settings.portal_authorize_url,
            "service_key": PORTAL["portal_service_key"],
            "consumer_id": PORTAL["portal_consumer_id"],
            "tenant_id": PORTAL["portal_tenant_id"],
            "region": PORTAL["portal_region"],
            "exchange_timeout": exchange,
            "introspect_timeout": introspect,
            "allow_loopback_http": not production,
        }
        calls.clear()


@pytest.mark.parametrize(
    "callback",
    [
        "https://other.example/portal-session/callback",
        "https://app.example/portal-session/callback/",
        "https://app.example/callback",
        "https://app.example/portal-session/callback?code=1",
        "https://app.example/portal-session/callback#code",
    ],
)
def test_callback_must_be_the_fixed_page_on_an_allowed_origin(callback):
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="invalid_portal_callback_url"):
        portal_settings(portal_callback_url=callback)


@pytest.mark.parametrize(
    "overrides,message",
    [
        ({"portal_consumer_id": "Scope-Creep"}, "invalid_portal_consumer_id"),
        ({"portal_consumer_id": "1consumer"}, "invalid_portal_consumer_id"),
        ({"portal_consumer_id": ""}, "invalid_portal_consumer_id"),
        ({"portal_tenant_id": ""}, "invalid_portal_scope"),
        ({"portal_tenant_id": "any toolai"}, "invalid_portal_scope"),
        ({"portal_region": "ru\x00"}, "invalid_portal_scope"),
        ({"portal_service_key": ""}, "invalid_portal_service_key"),
    ],
)
def test_portal_consumer_scope_and_key_are_validated(overrides, message):
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match=message):
        portal_settings(**overrides)


@pytest.mark.parametrize("name", ["portal_exchange_timeout", "portal_introspect_timeout"])
@pytest.mark.parametrize("value", [0, -1, 31, float("inf")])
def test_portal_timeouts_are_bounded(name, value):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        portal_settings(**{name: value})


@pytest.mark.parametrize(
    "production,origin", [(True, "http://localhost"), (False, "http://app.example")]
)
def test_callback_must_also_use_secure_transport(production, origin):
    with pytest.raises(ValidationError, match="invalid_portal_url"):
        portal_settings(
            production=production,
            allowed_origins=(origin,),
            portal_callback_url=origin + "/portal-session/callback",
        )
