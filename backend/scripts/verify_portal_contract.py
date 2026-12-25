"""Verify the documented SCG integration against a local Payment Portal checkout."""

import argparse
import json
import os
import subprocess
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
GUIDE_REVISION = "c25616d083a73618fb163900f76904bd30fce0d4"
GUIDES = (
    "external-backend-integration.md",
    "agent-instructions.md",
    "acceptance-checklist.md",
)


def verify_runbook():
    documentation = (
        (ROOT / "backend/README.md").read_text().split("## AnyToolAI Payment Portal", 1)[1]
    )
    for phrase in (
        "SCOPE_GUARD_PORTAL_API_URL",
        "SCOPE_GUARD_PORTAL_CONSUMER_ID",
        "SCOPE_GUARD_PORTAL_TENANT_ID",
        "SCOPE_GUARD_PORTAL_REGION",
        "SCOPE_GUARD_PORTAL_INTROSPECT_TIMEOUT",
        "SCOPE_GUARD_PORTAL_SERVICE_KEY",
        "SCOPE_GUARD_PORTAL_BACKEND_SERVICE_KEY",
        "SCOPE_GUARD_PORTAL_BACKEND_PREVIOUS_SERVICE_KEY",
        "SCOPE_GUARD_PORTAL_BACKEND_PERMISSIONS",
        "backend_to_portal_current_secret",
        "portal_to_backend_current_secret",
        "portal_to_backend_previous_secret",
        "manifest:read",
        "backend-session:introspect",
        "verify_docker_startup.py",
        "verify_react_proxy.py",
        "verify_portal_contract.py",
        "C13",
        "C17",
    ):
        assert phrase in documentation, "Missing runbook text: " + phrase


def verify_docs(checkout):
    from scope_guard.integrations.anytoolai.settings import (
        CONSUMER_ID,
        METRIC_KEY,
        PRODUCT_ID,
        TECHNICAL_SOURCE_ID,
        UNIT,
    )

    instructions = (ROOT / "AGENTS.md").read_text()
    for guide in GUIDES:
        path = f"docs/integrations/{guide}"
        subprocess.run(
            ["git", "cat-file", "-e", f"{GUIDE_REVISION}:{path}"], cwd=checkout, check=True
        )
        assert f"/blob/{GUIDE_REVISION}/{path}" in instructions, "F01: missing Portal link"
    assert "backend/README.md#anytoolai-payment-portal" in instructions
    subprocess.run(
        ["git", "ls-files", "--error-unmatch", "backend/README.md"],
        cwd=ROOT,
        check=True,
        capture_output=True,
    )
    documentation = (ROOT / "backend/README.md").read_text()
    assert "## AnyToolAI Payment Portal" in documentation
    for field, value in (
        ("Consumer ID", CONSUMER_ID),
        ("Technical source ID", TECHNICAL_SOURCE_ID),
        ("Product ID", PRODUCT_ID),
        ("Metric key", METRIC_KEY),
        ("Unit", UNIT),
    ):
        assert f"| {field} | `{value}` |" in documentation


@patch.dict(os.environ, clear=True, PYTHON_DOTENV_DISABLED="1", LITELLM_LOCAL_MODEL_COST_MAP="True")
def fetch_scg():
    from fastapi.testclient import TestClient

    from scope_guard.core.config import Settings

    # Importing main also creates a default app whose Settings reads .env from the cwd.
    with TemporaryDirectory() as directory, chdir(directory):
        from scope_guard_api.main import create_app

    incoming = "test-incoming-" + "i" * 32
    config = Settings(
        _env_file=None,
        portal_api_url="https://portal.example.test",
        portal_consumer_id="scope-creep-guard",
        portal_tenant_id="anytoolai",
        portal_region="ru",
        portal_introspect_timeout=2,
        portal_backend_permissions="manifest:read",
        portal_service_key="test-outgoing-" + "o" * 32,
        portal_backend_service_key=incoming,
    )
    with TestClient(create_app(config)) as client:
        response = client.get(
            "/internal/v1/capability-manifest",
            params={"tenant_id": "anytoolai", "region": "ru"},
            headers={"Authorization": f"Bearer {incoming}"},
        )
        response.raise_for_status()
        return response.json()


PORTAL_TEST = """
import asyncio
import copy
import json
import sys

import httpx

from apps.api.tests.support.settings import configure_api_test_environment

configure_api_test_environment()

from app.composition.sources import source_resources
from app.domains.catalog.admission import require_selected_capability
from app.integrations.kernel.client import KernelManifestInvalid
from apps.api.tests.support.kernel import kernel_settings, resign

async def fetch(payload):
    def respond(request):
        assert str(request.url.params) == "tenant_id=anytoolai&region=ru"
        return httpx.Response(200, json=payload)

    async with source_resources(
        kernel_settings(), kernel_transport=httpx.MockTransport(respond)
    ) as sources:
        async with sources.preflight.operation() as budget:
            return await sources.require_kernel().fetch_manifest(budget=budget)

async def main():
    payload = json.load(sys.stdin)
    manifest = await fetch(payload)
    require_selected_capability(
        manifest, product_id="scope_creep_guard",
        metric_units={"scope_creep_guard.checks": "check"},
    )
    wrong_unit, duplicate, dangling = (copy.deepcopy(payload) for _ in range(3))
    wrong_unit["usage_metrics"][0]["unit"] = "checks"
    duplicate["usage_metrics"].append(duplicate["usage_metrics"][0])
    dangling["usage_metrics"][0]["product_id"] = "missing"
    for invalid in (wrong_unit, resign(duplicate), resign(dangling)):
        try:
            await fetch(invalid)
        except KernelManifestInvalid as error:
            assert error.code == "kernel_manifest_invalid"
        else:
            raise AssertionError("F02: Portal accepted an invalid manifest")

asyncio.run(main())
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("portal_checkout", type=Path)
    parser.add_argument("--case", choices=["F01", "F02", "F03", "all"], default="all")
    args = parser.parse_args()
    checkout = args.portal_checkout.resolve()
    if args.case in {"F01", "all"}:
        verify_docs(checkout)
        print("F01 passed")
    if args.case in {"F02", "all"}:
        payload = fetch_scg()
        subprocess.run(
            [str(checkout / ".venv/bin/python"), "-c", PORTAL_TEST],
            input=json.dumps(payload),
            text=True,
            cwd=checkout,
            check=True,
            env={"PYTHONPATH": str(checkout / "apps/api"), "PYTHON_DOTENV_DISABLED": "1"},
        )
        print("F02 passed")
    if args.case in {"F03", "all"}:
        verify_runbook()
        print("Runbook text check passed. Review the recorded verification results for F03.")


if __name__ == "__main__":
    main()
