import re
from unittest.mock import Mock, patch

import httpx
import pytest
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient
from portal_fixture import BEARER, IN, OLD, OUT, PATH, QUERY, TOKEN, settings
from scope_guard_api import bootstrap
from scope_guard_api.main import create_app

UI_ORIGIN = "https://app.example.test"
PRIVATE = "private-manifest-marker"


def assert_private_invalidation(response, user, caplog):
    assert response.headers["Cache-Control"] == "no-store"
    assert not any(key.startswith("access-control-allow-") for key in response.headers)
    for marker in (str(user), IN, OLD, OUT, TOKEN):
        assert marker not in response.text + caplog.text


def test_dev1062_c06_invalidation_is_private(stand, caplog):
    from uuid import uuid4

    from portal_stand import INVALIDATION_PATH, invalidation_body

    _, client = stand({"backend_permissions": "access:invalidate"})
    assert INVALIDATION_PATH not in client.get("/openapi.json").json()["paths"]
    user = uuid4()
    for response in (
        client.options(
            INVALIDATION_PATH,
            headers={
                "Origin": UI_ORIGIN,
                "Access-Control-Request-Method": "POST",
            },
        ),
        client.post(
            INVALIDATION_PATH,
            json=invalidation_body(user),
            headers={"Authorization": f"Bearer {OUT}"},
        ),
        client.post(
            INVALIDATION_PATH, json=invalidation_body(user), headers={**BEARER, "Origin": UI_ORIGIN}
        ),
    ):
        assert response.status_code >= 400
        assert_private_invalidation(response, user, caplog)


def test_dev1062_c04_invalidation_without_configuration_is_unavailable(caplog):
    from uuid import uuid4

    from portal_stand import INVALIDATION_PATH, invalidation_body

    from scope_guard.core.config import Settings

    client = TestClient(create_app(Settings(_env_file=None)))
    user = uuid4()
    response = client.post(INVALIDATION_PATH, json=invalidation_body(user), headers=BEARER)
    assert response.status_code == 503
    assert_private_invalidation(response, user, caplog)


@pytest.mark.parametrize(
    "key,permission,origin,expected",
    [
        (IN, "access:invalidate", None, 204),
        (OLD, "access:invalidate", None, 204),
        (OUT, "access:invalidate", None, 401),
        (TOKEN, "access:invalidate", None, 401),
        (None, "access:invalidate", None, 401),
        ("duplicate", "access:invalidate", None, 401),
        ("expired-rotation", "access:invalidate", None, 401),
        (IN, "manifest:read", None, 403),
        (IN, "access:invalidate", UI_ORIGIN, 403),
    ],
)
def test_dev1062_c04_invalidation_authorization(
    stand, monkeypatch, caplog, key, permission, origin, expected
):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from portal_stand import INVALIDATION_PATH, invalidation_body

    apply = AsyncMock()
    monkeypatch.setattr(bootstrap, "apply_access_invalidation", apply, raising=False)
    _, client = stand(
        {
            "backend_permissions": permission,
            "backend_previous_service_key": None if key == "expired-rotation" else OLD,
        }
    )
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    if key == "expired-rotation":
        headers = {"Authorization": f"Bearer {OLD}"}
    if origin:
        headers["Origin"] = origin
    if key == "duplicate":
        headers = [("Authorization", f"Bearer {IN}"), ("aUthOrization", f"Bearer {IN}")]
    user = uuid4()
    response = client.post(INVALIDATION_PATH, json=invalidation_body(user), headers=headers)
    assert response.status_code == expected
    assert_private_invalidation(response, user, caplog)
    assert apply.await_count == int(expected == 204)
    if expected == 401:
        assert response.headers["WWW-Authenticate"] == "Bearer"
    if expected == 204:
        assert not response.content


@pytest.mark.parametrize(
    "change,status",
    [
        ({"tenant_id": "other"}, 403),
        ({"region": "eu"}, 403),
        ({"schema_version": 2}, 422),
        ({"schema_version": True}, 422),
        ({"access_revision": -1}, 422),
        ({"access_revision": 1.5}, 422),
        ({"access_revision": "8"}, 422),
        ({"access_revision": False}, 422),
        ({"user_id": "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"}, 422),
        ({"consumer_id": "other"}, 422),
        ({"consumer_policy_revision": 2}, 422),
        ("missing", 422),
        ("duplicate", 422),
        ("invalid", 422),
        ("query", 422),
    ],
)
def test_dev1062_c05_invalidation_contract(stand, change, status):
    import json
    from uuid import uuid4

    from portal_stand import INVALIDATION_PATH, invalidation_body

    _, client = stand({"backend_permissions": "access:invalidate"})
    payload = invalidation_body(uuid4())
    path = INVALIDATION_PATH
    if isinstance(change, dict):
        payload.update(change)
    elif change == "missing":
        del payload["region"]
    elif change == "query":
        path += "?tenant_id=anytoolai"
    raw = json.dumps(payload)
    if change == "duplicate":
        raw = raw[:-1] + ', "access_revision":8}'
    elif change == "invalid":
        raw = "{"
    response = client.post(
        path, content=raw, headers={**BEARER, "Content-Type": "application/json"}
    )
    assert response.status_code == status
    assert not client.app.state.database.mock_calls


@pytest.fixture
def stand(monkeypatch):
    monkeypatch.setattr(
        httpx.AsyncClient, "send", Mock(side_effect=AssertionError("unexpected HTTP"))
    )

    def create(overrides=None, **options):
        config = settings(
            monkeypatch,
            overrides=overrides,
            **options,
        )
        app = create_app(config)
        app.state.database = Mock(side_effect=AssertionError("unexpected database use"))
        client = TestClient(app, raise_server_exceptions=False)
        return app, client

    return create


def request(client, caplog, status, *, query=QUERY, headers=None, method="GET"):
    with patch.object(bootstrap, "build_manifest", wraps=bootstrap.build_manifest) as build:
        response = client.request(
            method,
            PATH + query,
            headers=BEARER if headers is None else headers,
        )
    assert response.status_code == status
    assert build.call_count == (1 if status in {200, 500} else 0)
    assert "no-store" in response.headers["cache-control"]
    assert "set-cookie" not in response.headers
    assert not any(key.startswith("access-control-allow-") for key in response.headers)
    if client.app.state.database is not None:
        assert not client.app.state.database.mock_calls
    httpx.AsyncClient.send.assert_not_called()
    if status != 200:
        assert "manifest_version" not in response.text
    diagnostics = response.text + str(response.headers) + caplog.text
    for private in (PRIVATE, IN, OLD, OUT, TOKEN, QUERY):
        assert private not in diagnostics
    return response


@pytest.mark.parametrize(
    ("workflow", "tenant", "region"),
    [
        (False, "anytoolai", "ru"),
        (True, "anytoolai", "ru"),
        (True, "demo", "test"),
    ],
)
def test_D01_manifest_uses_composition_without_portal_or_database(
    stand, monkeypatch, caplog, workflow, tenant, region
):
    app, client = stand(
        {"tenant_id": tenant, "region": region, "authorize_url": None, "callback_url": None},
        workflow_v2=workflow,
        database_url=None,
        auth_secret=None,
    )
    authorize = Mock(wraps=bootstrap.authorize_manifest)
    monkeypatch.setattr(bootstrap, "authorize_manifest", authorize)
    with client:
        assert app.state.database is None
        assert app.state.portal is None
        response = request(client, caplog, 200, query=f"?tenant_id={tenant}&region={region}")
    assert response.headers["content-type"] == "application/json"
    payload = response.json()
    assert set(payload) == {
        "schema_version",
        "tenant_id",
        "region",
        "generated_at",
        "manifest_version",
        "products",
        "usage_metrics",
    }
    assert (payload["schema_version"], payload["tenant_id"], payload["region"]) == (
        1,
        tenant,
        region,
    )
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", payload["manifest_version"])
    assert payload["products"] == [{"product_id": "scope_creep_guard", "enabled": True}]
    assert payload["usage_metrics"] == [
        {
            "metric_key": "scope_creep_guard.checks",
            "product_id": "scope_creep_guard",
            "unit": "check",
            "enabled": True,
        }
    ]
    authorize.assert_called_once()


def test_browser_login_still_requires_database_at_startup(stand):
    _, client = stand(database_url=None)
    with pytest.raises(RuntimeError, match="Portal and LLM workflows require a database"):
        with client:
            pytest.fail("Browser login started without a database")


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer "},
        {"Authorization": "Basic wrong"},
        {"Authorization": f"Bearer {PRIVATE}"},
        {"Authorization": f"Bearer {OUT}"},
        {"Authorization": f"Bearer {TOKEN}"},
        {"Cookie": f"scg_session={PRIVATE}"},
        *[
            [("Authorization", f"Bearer {first}"), ("aUthOrization", f"Bearer {second}")]
            for first, second in [(IN, IN), (IN, OUT), (OUT, IN)]
        ],
        {"Authorization": f"Bearer {IN}, Bearer {OUT}"},
    ],
)
def test_D02_D08_single_bearer_required(stand, caplog, headers):
    _, client = stand()
    request(client, caplog, 401, headers=headers)
    request(client, caplog, 200)


def test_D03_D08_rotation(stand, caplog, monkeypatch):
    for current, previous, accepted in [(OLD, None, [OLD]), (IN, OLD, [IN, OLD]), (IN, None, [IN])]:
        monkeypatch.delenv("SCOPE_GUARD_PORTAL_BACKEND_PREVIOUS_SERVICE_KEY", raising=False)
        _, client = stand(
            {"backend_service_key": current, "backend_previous_service_key": previous}
        )
        for key in (IN, OLD, OUT):
            request(
                client,
                caplog,
                200 if key in accepted else 401,
                headers={"Authorization": f"Bearer {key}"},
            )


@pytest.mark.parametrize(
    ("permission", "query"),
    [
        (None, QUERY),
        ("", QUERY),
        ("usage:read", QUERY),
        ("manifest:read", f"?tenant_id={PRIVATE}&region=ru"),
        ("manifest:read", "?tenant_id=anytoolai&region=eu"),
    ],
)
def test_D04_D08_requires_permission_and_matching_scope(stand, caplog, permission, query):
    _, client = stand({"backend_permissions": permission})
    request(client, caplog, 403, query=query)
    _, restored = stand()
    request(restored, caplog, 200)


@pytest.mark.parametrize(
    "query",
    [
        "?region=ru",
        "?tenant_id=anytoolai",
        "?tenant_id=&region=ru",
        "?tenant_id=anytoolai&region=",
        QUERY + "&tenant_id=anytoolai",
        QUERY + "&region=ru",
        QUERY + f"&tenant_id={PRIVATE}",
        f"?tenant_id={PRIVATE}&tenant_id=anytoolai&region=ru",
        QUERY + "&region=eu",
        "?tenant_id=anytoolai&region=eu&region=ru",
        QUERY + "&tenant%5Fid=anytoolai",
        QUERY + "&%72egion=ru",
    ],
)
def test_D05_D08_refuses_ambiguous_scope(stand, caplog, query):
    _, client = stand()
    request(client, caplog, 400, query=query)


@pytest.mark.parametrize(
    ("method", "extra", "status"),
    [
        ("GET", [("Origin", origin)], 403)
        for origin in [UI_ORIGIN, f"https://{PRIVATE}.test", "null"]
    ]
    + [
        ("GET", [("Origin", UI_ORIGIN), ("Origin", "null")], 403),
        (
            "OPTIONS",
            [
                ("Origin", UI_ORIGIN),
                ("Access-Control-Request-Method", "GET"),
                ("Access-Control-Request-Headers", "Authorization"),
            ],
            405,
        ),
        ("POST", [], 405),
    ],
)
def test_D06_D08_no_browser_access(stand, caplog, method, extra, status):
    _, client = stand()
    request(client, caplog, status, method=method, headers=[*BEARER.items(), *extra])
    request(client, caplog, 200)


def test_D07_D08_disabled_and_failed_construction(stand, monkeypatch, caplog):
    from portal_fixture import CONFIG

    from scope_guard.core.config import Settings

    for key in CONFIG:
        monkeypatch.delenv("SCOPE_GUARD_PORTAL_" + key.upper(), raising=False)
    with TestClient(create_app(Settings(_env_file=None))) as client:
        request(client, caplog, 503)
    _, client = stand()
    build = bootstrap.build_manifest

    def broken(*args):
        return build(*args, usage_metrics=[{"unexpected_field": PRIVATE}])

    monkeypatch.setattr(bootstrap, "build_manifest", broken, raising=False)
    request(client, caplog, 500, headers=BEARER | {"Cookie": f"unused={PRIVATE}"})


def test_D10_public_api_contract_is_unchanged(stand, monkeypatch):
    from portal_fixture import CONFIG

    from scope_guard.core.config import Settings

    for key in CONFIG:
        monkeypatch.delenv("SCOPE_GUARD_PORTAL_" + key.upper(), raising=False)
    disabled = Settings(_env_file=None)
    assert disabled.portal is None
    legacy = create_app(disabled).openapi()
    for workflow, status in ((False, 503), (True, 401)):
        app, client = stand(workflow_v2=workflow)
        assert app.state.settings.portal is not None
        assert app.openapi() == legacy and PATH not in legacy["paths"]
        paths = {route.path for route in iter_route_contexts(app.routes) if route.path}
        assert PATH in paths and not any("introspect" in path for path in paths)
        assert client.get("/health/live", headers=BEARER).status_code == 200
        assert client.get("/api/v2/projects", headers=BEARER).status_code == status
