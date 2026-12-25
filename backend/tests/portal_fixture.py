from scope_guard.core.config import Settings

OUT, IN, OLD = ("synthetic-portal-" + letter * 32 for letter in "oip")
TOKEN = "t" * 43
PATH = "/internal/v1/capability-manifest"
QUERY = "?tenant_id=anytoolai&region=ru"
BEARER = {"Authorization": f"Bearer {IN}"}
CONFIG = {
    "api_url": "https://portal.example.test",
    "authorize_url": "https://portal.example.test/ru/backend/authorize",
    "callback_url": "https://app.example.test/portal-session/callback",
    "consumer_id": "scope-creep-guard",
    "tenant_id": "anytoolai",
    "region": "ru",
    "introspect_timeout": "2",
    "service_key": OUT,
    "backend_service_key": IN,
    "backend_permissions": "manifest:read",
}


def settings(monkeypatch, *, overrides=None, **kwargs):
    for key, value in (CONFIG | (overrides or {})).items():
        name = f"SCOPE_GUARD_PORTAL_{key.upper()}"
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    kwargs.setdefault("allowed_origins", ("https://app.example.test",))
    kwargs.setdefault("auth_secret", "test-browser-key")
    return Settings(_env_file=None, **kwargs)
