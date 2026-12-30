import asyncio
import json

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


@pytest.mark.parametrize("value, expected", [(None, False), ("false", False), ("true", True)])
def test_dev1061_a01_one_guest_switch(monkeypatch, value, expected):
    if value is not None:
        monkeypatch.setenv("SCOPE_GUARD_GUEST_ENABLED", value)
    assert portal_settings().guest_enabled is expected
    monkeypatch.setenv("SCOPE_GUARD_GUEST_ENABLED", "maybe")
    with pytest.raises(ValidationError):
        portal_settings()


@pytest.mark.parametrize("enabled", [False, True])
def test_dev1061_a02_guest_limits_and_portal_config(monkeypatch, enabled):
    from scope_guard.core.config import Settings

    initial = portal_settings(guest_enabled=enabled)
    assert (initial.guest_max_operations, initial.guest_ttl_seconds) == (2, 3600)
    assert (initial.guest_sessions_per_ip_hour, initial.guest_operations_per_day) == (5, 100)
    for name, valid in (
        ("GUEST_MAX_OPERATIONS", "1"),
        ("GUEST_TTL_SECONDS", "60"),
        ("GUEST_SESSIONS_PER_IP_HOUR", "3"),
        ("GUEST_OPERATIONS_PER_DAY", "10"),
    ):
        for invalid in ("0", "-1", "abc"):
            monkeypatch.setenv(f"SCOPE_GUARD_{name}", invalid)
            with pytest.raises(ValidationError):
                portal_settings(guest_enabled=enabled)
        monkeypatch.setenv(f"SCOPE_GUARD_{name}", valid)
    changed = portal_settings(guest_enabled=enabled)
    assert (changed.guest_max_operations, changed.guest_ttl_seconds) == (1, 60)
    assert (changed.guest_sessions_per_ip_hour, changed.guest_operations_per_day) == (3, 10)
    assert changed.guest_enabled is enabled
    incomplete = {key: value for key, value in PORTAL.items() if key != "portal_service_key"}
    with pytest.raises(ValidationError):
        Settings(_env_file=None, auth_secret="synthetic", guest_enabled=enabled, **incomplete)


@pytest.mark.parametrize("role", ["llm", "exports"])
def test_dev1061_a03_guest_flag_in_shared_dotenv_does_not_require_portal_in_workers(
    monkeypatch, role
):
    from scope_guard_api.main import create_app

    from scope_guard.core.config import Settings

    monkeypatch.setenv("SCOPE_GUARD_GUEST_ENABLED", "true")
    worker = Settings(_env_file=None, worker_role=role)
    with pytest.raises(ValueError, match="Portal must be configured when guest access is enabled"):
        create_app(worker)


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


@pytest.mark.parametrize("old", [None, "synthetic-previous-" + "r" * 32])
def test_A01_portal_settings(monkeypatch, old):
    from portal_fixture import IN, OUT, settings
    from pydantic import SecretStr

    config = settings(
        monkeypatch,
        overrides={
            "authorize_url": None,
            "callback_url": None,
            "backend_previous_service_key": old,
            "backend_permissions": "",
        },
        allowed_origins=(),
        auth_secret=None,
    )
    portal = config.portal
    assert portal is not None
    assert (portal.api_url, portal.consumer_id, portal.tenant_id, portal.region) == (
        "https://portal.example.test",
        "scope-creep-guard",
        "anytoolai",
        "ru",
    )
    assert portal.introspect_timeout == 2
    assert (portal.service_key, portal.backend_service_key) == (SecretStr(OUT), SecretStr(IN))
    assert portal.backend_previous_service_key == (SecretStr(old) if old else None)
    assert not portal.backend_permissions


def assert_safe_settings_error(error, *private, reason=None):
    from portal_fixture import IN, OLD, OUT

    details = error.errors()
    encoded = json.loads(error.json())
    # Keep pytest's assertion output free of the rejected configuration.
    for report in (str(error), repr(details), repr(encoded)):
        if any(marker in report for marker in (IN, OUT, OLD, *private)):
            pytest.fail("Settings diagnostics exposed private data", pytrace=False)
        if reason and reason not in report:
            pytest.fail("Settings diagnostics lost the rejection reason", pytrace=False)
    if any(item.get("input") is not None for item in details + encoded):
        pytest.fail("Settings diagnostics retained raw input", pytrace=False)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        (key, None)
        for key in (
            "api_url",
            "consumer_id",
            "tenant_id",
            "region",
            "service_key",
            "backend_service_key",
            "introspect_timeout",
        )
    ]
    + [("tenant_id", ""), ("region", " "), ("consumer_id", "private consumer")]
    + [("introspect_timeout", value) for value in ("0", "-1", "NaN", "inf")],
)
def test_A02_invalid_portal_settings(monkeypatch, field, value):
    from portal_fixture import OLD, settings

    with pytest.raises(ValidationError) as error:
        settings(monkeypatch, overrides={"backend_previous_service_key": OLD, field: value})
    missing = value is None and field != "backend_service_key"
    reason = "incomplete_portal_configuration" if missing else None
    assert_safe_settings_error(error.value, "private consumer", reason=reason)


def test_settings_errors_keep_each_field_and_reason(monkeypatch):
    from portal_fixture import settings

    with pytest.raises(ValidationError) as error:
        settings(monkeypatch, overrides={"introspect_timeout": "0", "exchange_timeout": "inf"})
    assert_safe_settings_error(error.value)
    assert {(item["loc"], item["type"]) for item in error.value.errors()} == {
        (("portal_introspect_timeout",), "greater_than"),
        (("portal_exchange_timeout",), "finite_number"),
    }


@pytest.mark.parametrize(
    ("url", "production", "allowed"),
    [
        ("https://portal.example.test", True, True),
        ("http://127.0.0.1:8123", False, True),
        ("http://portal.example.test", False, False),
        ("http://127.0.0.1:8123", True, False),
        pytest.param(
            "https://private:credentials@portal.example.test", False, False, id="userinfo"
        ),
        ("https://portal.example.test/api", False, False),
        ("https://portal.example.test?private", False, False),
        ("https://portal.example.test#private", False, False),
    ],
)
def test_A03_portal_origin(monkeypatch, url, production, allowed):
    from portal_fixture import settings

    if allowed:
        assert (
            settings(monkeypatch, overrides={"api_url": url}, production=production).portal.api_url
            == url
        )
    else:
        with pytest.raises(ValidationError) as error:
            settings(monkeypatch, overrides={"api_url": url}, production=production)
        assert_safe_settings_error(error.value, url, "credentials", reason="invalid_portal_url")


@pytest.mark.parametrize(
    "slot", ["service_key", "backend_service_key", "backend_previous_service_key"]
)
def test_A04_portal_key_format(monkeypatch, slot):
    from portal_fixture import settings
    from pydantic import SecretStr, ValidationError

    alphabet = "AZaz09._~+/-"
    for length in (32, 256):
        body = (alphabet * 22)[:length]
        for padding in ("", "=", "=="):
            value = body + padding
            config = settings(monkeypatch, overrides={slot: value})
            assert getattr(config.portal, slot) == SecretStr(value)
            assert value not in repr(config)
            assert value not in repr(config.portal)
    for value in (
        "x" * 31,
        "x" * 257,
        "x" * 32 + " ",
        "x" * 32 + "\n",
        "x" * 32 + "=x",
        "x" * 32 + "===",
    ):
        with pytest.raises(ValidationError) as error:
            settings(monkeypatch, overrides={slot: value})
        assert_safe_settings_error(error.value, "x" * 31, reason="invalid_portal_service_key")


@pytest.mark.parametrize(
    ("slot", "direction"),
    [
        ("backend_service_key", "service_key"),
        ("backend_previous_service_key", "service_key"),
        ("backend_previous_service_key", "backend_service_key"),
    ],
)
def test_A04_portal_keys_are_distinct(monkeypatch, slot, direction):
    from portal_fixture import CONFIG, settings
    from pydantic import ValidationError

    with pytest.raises(ValidationError) as error:
        settings(monkeypatch, overrides={slot: CONFIG[direction]})
    assert_safe_settings_error(error.value, reason="portal_service_keys_must_be_distinct")


def test_A06_scope_and_permissions_belong_to_each_configuration(monkeypatch):
    from portal_fixture import settings

    first = settings(monkeypatch).portal
    second = settings(
        monkeypatch,
        overrides={
            "tenant_id": "demo",
            "region": "test",
            "backend_permissions": None,
        },
    ).portal
    assert (first.tenant_id, first.region, first.backend_permissions) == (
        "anytoolai",
        "ru",
        frozenset({"manifest:read"}),
    )
    assert (second.tenant_id, second.region, second.backend_permissions) == (
        "demo",
        "test",
        frozenset(),
    )
