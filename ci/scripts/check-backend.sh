#!/usr/bin/env bash
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$root/backend"

uv sync --locked --all-packages --all-groups --python 3.12
uv run --no-sync python -c '
import tomllib
from pathlib import Path

name = "payments-portal-sdk"
url = (
    "https://github.com/gushinets/payments-portal/releases/download/v0.1.0/"
    "payments_portal_sdk-0.1.0-py3-none-any.whl"
)
checksum = "sha256:267614b1b380f809bdfc0c916226ea56a3b220225e7c44087b1bfb40acca5630"
backend = tomllib.loads(Path("pyproject.toml").read_text())
workspace = tomllib.loads(Path("../pyproject.toml").read_text())
packages = {pkg["name"]: pkg for pkg in tomllib.loads(Path("../uv.lock").read_text())["package"]}
assert f"{name}==0.1.0" in backend["project"]["dependencies"]
assert workspace["tool"]["uv"]["sources"][name] == {"url": url}
sdk = packages[name]
assert sdk["version"] == "0.1.0" and sdk["source"] == {"url": url}
assert any(wheel["url"] == url and wheel["hash"] == checksum for wheel in sdk["wheels"])
assert packages["httpx"]["version"] == "0.28.1"
'
uv run python "$root/scripts/test_backend.py" --require-integration
uv run ruff check . ../apps/api
uv run ruff format --check . ../apps/api
uv run mypy src/scope_guard ../apps/api/src/scope_guard_api
uv run mypy --platform win32 src/scope_guard ../apps/api/src/scope_guard_api
"$root/ci/scripts/check-contracts.sh"
sudo apt-get update
sudo apt-get install -y poppler-utils
uv run python scripts/verify_any641_pdf.py
