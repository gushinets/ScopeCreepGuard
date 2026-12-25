import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

NOW = datetime(2026, 12, 23, 12, tzinfo=UTC)
SCG_VERSION = "sha256:5d790a3443c70b4025104e60d99b8a6c474d469d4b370c8c33c12d71be43959c"
PORTAL_VERSION = "sha256:a39bac9f210a6ac67e97e117f8481a5954dc3f36bdaab2fd54c7522b27d6ec29"


def test_F02_fetch_ignores_operator_environment_and_dotenv(tmp_path):
    # A fresh interpreter exercises creation of the module-level FastAPI app.
    (tmp_path / ".env").write_text("SCOPE_GUARD_PORTAL_INTROSPECT_TIMEOUT=invalid\n")
    environment = {
        "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "scripts"),
        "SCOPE_GUARD_PORTAL_AUTHORIZE_URL": "https://portal.example.test/ru/backend/authorize",
        "SCOPE_GUARD_PORTAL_CALLBACK_URL": "https://app.example.test/portal-session/callback",
        "SCOPE_GUARD_ALLOWED_ORIGINS": '["https://app.example.test"]',
        "AUTH_SECRET": "synthetic-browser-key",
        "DATABASE_URL": "invalid",
    }
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from verify_portal_contract import fetch_scg; print(fetch_scg()['manifest_version'])",
        ],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == SCG_VERSION


def test_C01_full_manifest():
    from scope_guard.integrations.anytoolai.manifest import build_manifest

    payload = build_manifest("anytoolai", "ru", NOW)
    assert type(payload["schema_version"]) is int
    assert payload == {
        "schema_version": 1,
        "tenant_id": "anytoolai",
        "region": "ru",
        "generated_at": "2026-12-23T12:00:00Z",
        "manifest_version": SCG_VERSION,
        "products": [{"product_id": "scope_creep_guard", "enabled": True}],
        "usage_metrics": [
            {
                "metric_key": "scope_creep_guard.checks",
                "product_id": "scope_creep_guard",
                "unit": "check",
                "enabled": True,
            }
        ],
    }
    assert type(payload["products"][0]["enabled"]) is bool
    assert type(payload["usage_metrics"][0]["enabled"]) is bool


def portal_fixture():
    # Payment Portal fixtures/valid-manifest.json at ca3f4c40.
    return {
        "schema_version": 1,
        "tenant_id": "anytoolai",
        "region": "ru",
        "manifest_version": "untrusted",
        "generated_at": "2026-10-15T00:00:00Z",
        "products": [
            {"product_id": name, "enabled": enabled}
            for name, enabled in [
                ("acceptance_builder", False),
                ("brief_decoder", True),
                ("client_update_writer", False),
                ("kernel_demo", False),
                ("proposal_ai", True),
                ("task_finder", False),
            ]
        ],
        "usage_metrics": [
            {
                "metric_key": "proposal_ai.test_generations",
                "product_id": "proposal_ai",
                "unit": "generation",
                "enabled": True,
            },
            {
                "metric_key": "brief_decoder.test_analyses",
                "product_id": "brief_decoder",
                "unit": "analysis",
                "enabled": True,
            },
        ],
    }


def test_C02_portal_reference():
    from scope_guard.integrations.anytoolai.manifest import manifest_version

    assert manifest_version(portal_fixture()) == PORTAL_VERSION


def test_C03_semantic_manifest_version():
    from scope_guard.integrations.anytoolai.manifest import build_manifest, manifest_version

    reference = portal_fixture()
    for key in ("products", "usage_metrics"):
        reference[key] = [dict(reversed(item.items())) for item in reversed(reference[key])]
    reference.update(generated_at="2077-01-01T00:00:00Z", manifest_version="different")
    assert manifest_version(reference) == PORTAL_VERSION
    scg = build_manifest("anytoolai", "ru", NOW)
    metric = scg["usage_metrics"][0]
    changed = [
        scg | {"usage_metrics": [metric | {"unit": "checks"}]},
        scg | {"usage_metrics": [metric | {"enabled": False}]},
        scg | {"tenant_id": "demo"},
        scg | {"region": "test"},
    ]
    assert (
        manifest_version(changed[0])
        == "sha256:d82bdbbd4fe85ddf275cc0f8ec81e79a8391f763b994738cfbda0d4a20cab9fa"
    )
    for changed_payload in changed:
        version = manifest_version(changed_payload)
        assert version != SCG_VERSION and re.fullmatch(r"sha256:[0-9a-f]{64}", version)


@pytest.mark.parametrize(
    "case", ["duplicate_product", "duplicate_metric", "reference", "unit", "bool"]
)
def test_C04_inventory_rejected_before_publication(case):
    from scope_guard.integrations.anytoolai.manifest import build_manifest

    original = build_manifest("anytoolai", "ru", NOW)
    products, metrics = original["products"], original["usage_metrics"]
    if case == "duplicate_product":
        products = products * 2
    elif case == "duplicate_metric":
        metrics = metrics * 2
    else:
        changes = {
            "reference": {"product_id": "missing"},
            "unit": {"unit": ""},
            "bool": {"enabled": "true"},
        }
        metrics = [metrics[0] | changes[case]]
    with pytest.raises(ValueError):
        build_manifest("anytoolai", "ru", NOW, products=products, usage_metrics=metrics)


def test_C05_manifest_version_hashes_utf8_without_escaping():
    from scope_guard.integrations.anytoolai.manifest import build_manifest, manifest_version

    manifest = build_manifest("anytoolai", "ru", NOW)
    metric = manifest["usage_metrics"][0]
    changed = manifest | {"usage_metrics": [metric | {"unit": "проверка"}]}
    assert manifest_version(changed) == (
        "sha256:5f1275955124d14cf0ec0fb9f70e93449dfd37a5f3a374446aa5d9bb1ed412ce"
    )
