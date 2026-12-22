"""Build and HTTP-smoke owned containers; never attach an application database."""

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
SYNTHETIC_DB = "postgres://scg_test:synthetic@127.0.0.1:9/scg_test_build"


def docker(*args):
    return subprocess.run(
        ["docker", *args], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.strip()


@contextmanager
def container(image, port, environment, *, network=None, name=None):
    owner = uuid4().hex
    arguments = [
        "run",
        "--rm",
        "-d",
        "--label",
        "scope-guard.disposable=" + owner,
        *([] if os.name == "nt" else ["--add-host", "host.docker.internal:host-gateway"]),
        *([] if network is None else ["--network", network]),
        *([] if name is None else ["--name", name]),
        "-p",
        f"127.0.0.1::{port}",
    ]
    for key, value in environment.items():
        arguments += ["-e", f"{key}={value}"]
    command = []
    if port == 8000:
        arguments += ["--entrypoint", "uvicorn"]
        command = ["scope_guard_api.main:app", "--host", "0.0.0.0", "--port", "8000"]
    identifier = docker(*arguments, image, *command)
    try:
        published = docker("port", identifier, f"{port}/tcp").rsplit(":", 1)[1]
        yield "http://127.0.0.1:" + published
    finally:
        label = docker(
            "inspect", "--format", '{{index .Config.Labels "scope-guard.disposable"}}', identifier
        )
        if label != owner:
            raise RuntimeError("container_ownership_changed")
        docker("rm", "-f", identifier)


def request(url, method="GET", body=None, origin=None):
    headers = {"content-type": "application/json"}
    if origin is not None:
        headers["origin"] = origin
    req = urllib.request.Request(
        url,
        method=method,
        headers=headers,
        data=None if body is None else json.dumps(body).encode(),
    )
    # Do not use inherited proxy settings for loopback verification.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        response = opener.open(req, timeout=3)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        return response.status, response.headers, response.read().decode()


def wait_ready(url):
    for _ in range(40):
        try:
            assert request(url)[0] == 200
            return
        except (OSError, AssertionError):
            time.sleep(0.25)
    raise RuntimeError("container_readiness_failed")


def main():
    for name, args in (
        ("backend", ["-f", "apps/api/Dockerfile", "."]),
        (
            "frontend",
            ["--target", "runner", "frontend"],
        ),
    ):
        subprocess.run(
            ["docker", "build", "-t", f"scg-any640-{name}-check", *args], cwd=ROOT, check=True
        )
    allowed = '["https://app.test"]'
    # The proxy reaches the API over one owned network; host-published ports stay on loopback.
    network = "scg-any640-" + uuid4().hex
    backend_name = "scg-any640-backend-" + uuid4().hex
    docker("network", "create", network)
    try:
        with container(
            "scg-any640-backend-check",
            8000,
            {"SCOPE_GUARD_ALLOWED_ORIGINS": allowed},
            network=network,
            name=backend_name,
        ) as backend:
            wait_ready(backend + "/health/live")
            assert json.loads(request(backend + "/health/live")[2]) == {"status": "ok"}
            status, _, body = request(backend + "/api/locale", "POST", {}, "https://evil.test")
            assert status == 403 and json.loads(body) == {"error": "errors.requestFailed"}
            # Without Portal configuration the entry fails closed and stays uncached.
            status, headers, body = request(
                backend + "/api/auth/start", "POST", {}, "https://app.test"
            )
            assert status == 503 and json.loads(body) == {"error": "errors.requestFailed"}
            assert headers["cache-control"] == "no-store"
            with container(
                "scg-any640-frontend-check",
                3000,
                {
                    "SCOPE_GUARD_API_ORIGIN": f"http://{backend_name}:8000",
                },
                network=network,
            ) as frontend:
                wait_ready(frontend + "/login")
                for path in ("/api/locale", "/api/auth/start", "/api/analyze"):
                    status, _, body = request(frontend + path, "POST", {}, "https://evil.test")
                    assert status == 403 and json.loads(body) == {"error": "errors.requestFailed"}
                status, headers, body = request(
                    frontend + "/api/locale", "POST", {"locale": "ru"}, "https://app.test"
                )
                assert status == 200 and json.loads(body) == {"ok": True}
                assert (
                    "locale=ru" in headers["set-cookie"] and "HttpOnly" not in headers["set-cookie"]
                )
                status, _, body = request(frontend + "/api/analyze", "POST", {}, "https://app.test")
                assert status == 401 and json.loads(body) == {"error": "errors.authRequired"}
                status, _, body = request(frontend + "/api/drafts")
                assert status == 401 and json.loads(body) == {"error": "errors.authRequired"}
                # The proxy keeps the fail-closed entry uncached; local credentials are gone.
                status, headers, body = request(
                    frontend + "/api/auth/start", "POST", {}, "https://app.test"
                )
                assert status == 503 and json.loads(body) == {"error": "errors.requestFailed"}
                assert headers["cache-control"] == "private, no-store"
                status, _, body = request(frontend + "/api/auth/me")
                assert status == 401 and json.loads(body) == {"error": "errors.authRequired"}
                for path in ("/api/auth/register", "/api/auth/login"):
                    assert request(frontend + path, "POST", {})[0] == 404
                assert request(frontend + "/api/locale", "POST", {"locale": "en"})[0] == 200
            with container(
                "scg-any640-frontend-check",
                3000,
                {
                    "SCOPE_GUARD_API_ORIGIN": "http://127.0.0.1:9",
                },
            ) as frontend:
                wait_ready(frontend + "/login")
                for path in ("/api/drafts", "/api/drafts/not-a-uuid"):
                    status, headers, body = request(frontend + path)
                    assert status == 503 and json.loads(body) == {"error": "errors.requestFailed"}
                    assert headers["cache-control"] == "private, no-store"
    finally:
        docker("network", "rm", network)
    subprocess.run(
        [
            __import__("sys").executable,
            "backend/scripts/verify_react_proxy.py",
            "--image",
            "scg-any640-frontend-check",
        ],
        cwd=ROOT,
        check=True,
    )
    print(
        "Container builds, production HTTP smoke, fail-closed Portal entry and static proxy "
        "checks passed; owned containers removed."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
