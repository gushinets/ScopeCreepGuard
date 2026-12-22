"""Real gateway/image acceptance with exclusively owned disposable infrastructure."""

import argparse
import copy
import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit, urlunsplit
from uuid import uuid4

import httpx
import psycopg
from pypdf import PdfReader
from verify_any640 import (
    DisposablePostgres,
    free_port,
    gateway_environment,
    historical_server,
    prepare_alembic,
    spa_server,
)

from scope_guard.domain.analysis.domain import DraftProofBinding, DraftProofClaims, freeze
from scope_guard.domain.analysis.normalization import parse_snapshot
from scope_guard.integrations.auth.draft_proofs import DraftProofs

ROOT = Path(__file__).parents[2]
SECRET = "any641-synthetic-secret-at-least-32-characters"
SERVICE_KEY = "any641-synthetic-portal-service-key"
CONSUMER_ID = "scope-creep-guard"
TENANT_ID = "anytoolai"
REGION = "ru"
AUTHORIZE_URL = "https://portal.test/ru/backend/authorize"
CALLBACK_URL = "https://app.test/portal-session/callback"
ALLOWED_ORIGIN = "https://app.test"


def docker(*args):
    return subprocess.run(
        ["docker", *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def container_logs(identifier):
    result = subprocess.run(
        ["docker", "logs", identifier], check=True, capture_output=True, text=True
    )
    return result.stdout + result.stderr


@contextmanager
def image_service(image, network, name, environment, port, *, historical=False, source_tree=False):
    token = uuid4().hex
    args = [
        "run",
        "--rm",
        "-d",
        "--network",
        network,
        "--name",
        name,
        "--label",
        "scope-guard.disposable=" + token,
        "-p",
        f"127.0.0.1::{port}",
    ]
    for key, value in environment.items():
        args += ["-e", key + "=" + value]
    if source_tree:
        # Explicit local verification mode: reuse an existing image's dependencies.
        # CI omits this and tests the freshly built image without a source overlay.
        for source, target in (
            (ROOT / "backend/src", "/app/verification-backend"),
            (ROOT / "apps/api/src", "/app/verification-api"),
        ):
            args += ["--mount", f"type=bind,src={source},dst={target},readonly"]
        args += ["-e", "PYTHONPATH=/app/verification-backend:/app/verification-api"]
    command = []
    if historical:
        args += [
            "--mount",
            "type=bind,src="
            + str(ROOT / "backend/tests/integration")
            + ",dst=/app/historical-fixture,readonly",
        ]
        command = [
            "uvicorn",
            "historical_http_app:create_historical_app",
            "--factory",
            "--app-dir",
            "/app/historical-fixture",
            "--host",
            "0.0.0.0",
            "--port",
            str(port),
        ]
    identifier = docker(*args, image, *command)
    try:
        published = docker("port", identifier, f"{port}/tcp").rsplit(":", 1)[1]
        yield "http://127.0.0.1:" + published, identifier
    finally:
        assert (
            docker(
                "inspect",
                "--format",
                '{{index .Config.Labels "scope-guard.disposable"}}',
                identifier,
            )
            == token
        )
        docker("rm", "-f", identifier)


def stand_control(identifier, port, path, body=None):
    """Answer one control request of the owned stand inside the API network namespace."""
    arguments = [
        "exec",
        identifier,
        "python",
        "/stand/portal_stand_server.py",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--control",
        path,
    ]
    if body is not None:
        arguments += ["--body", json.dumps(body)]
    return json.loads(docker(*arguments))["body"]


@contextmanager
def portal_stand(image, backend, port):
    """Run the controlled Portal stand over real HTTP inside the API container."""
    token = uuid4().hex
    identifier = docker(
        "run",
        "--rm",
        "-d",
        "--network",
        f"container:{backend}",
        "--name",
        "scg-any641-stand-" + token,
        "--label",
        "scope-guard.disposable=" + token,
        "--mount",
        "type=bind,src="
        + str(ROOT / "backend/tests/portal_stand_server.py")
        + ",dst=/stand/portal_stand_server.py,readonly",
        "--entrypoint",
        "python",
        image,
        "/stand/portal_stand_server.py",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--service-key",
        SERVICE_KEY,
        "--consumer-id",
        CONSUMER_ID,
        "--tenant-id",
        TENANT_ID,
        "--region",
        REGION,
        "--authorize-url",
        AUTHORIZE_URL,
    )
    try:
        for _ in range(100):
            try:
                if stand_control(identifier, port, "/__stand/health") == {"status": "ok"}:
                    break
            except (subprocess.CalledProcessError, ValueError):
                pass
            time.sleep(0.1)
        else:
            raise RuntimeError("owned_portal_stand_readiness_failed")
        yield lambda path, body=None: stand_control(identifier, port, path, body)
    finally:
        assert (
            docker(
                "inspect",
                "--format",
                '{{index .Config.Labels "scope-guard.disposable"}}',
                identifier,
            )
            == token
        )
        docker("rm", "-f", identifier)


def wait_ready(client, origin, path):
    for _ in range(120):
        try:
            if client.get(origin + path).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.25)
    raise RuntimeError("owned_service_readiness_failed")


def journey(client, origin, backend, url):
    """Frozen pre-0012 surface through the SPA proxy; owners come from the fixture app."""
    fixture = json.loads(
        (ROOT / "backend/tests/fixtures/contracts.json").read_text(encoding="utf-8")
    )
    checks = 0

    def request(method, path, **kwargs):
        return client.request(method, origin + path, **kwargs)

    for path in ("/api/scope/extract", "/api/change-orders/pdf"):
        response = request("POST", path)
        assert (
            response.status_code == 401 and response.headers["cache-control"] == "private, no-store"
        )
        checks += 1
    seeded = client.post(backend + "/__historical_owner", json={"email": "owner@any641.test"})
    assert seeded.status_code == 200, seeded.text
    owner = seeded.json()["id"]
    client.headers["cookie"] = seeded.json()["cookie"]
    other = client.post(backend + "/__historical_owner", json={"email": "foreign@any641.test"})
    assert other.status_code == 200, other.text
    foreign = {"cookie": other.json()["cookie"]}
    card = {
        "name": "Historical Website",
        "industry": "Development",
        "scope": "Five pages",
        "startDate": "2026-01-01",
        "pricingModel": "hourly",
        "currency": "EUR",
        "hourlyRate": "100",
    }
    response = request("POST", "/api/projects", json=card)
    assert response.status_code == 201
    project = response.json()["project"]["id"]
    document = copy.deepcopy(fixture["document"])
    document["changeOrder"].update(
        description="Edited commercial value — Español / Русский", additionalCost="2.675"
    )
    preview = {"projectId": project, "changeOrder": document["changeOrder"]}

    def assert_pdf(response, amount):
        assert response.status_code == 200, response.status_code
        assert response.headers["content-type"] == "application/pdf"
        assert response.headers["cache-control"] == "private, no-store"
        assert response.headers["content-disposition"].startswith(
            'attachment; filename="change-order-'
        )
        content = " ".join(
            page.extract_text() for page in PdfReader(BytesIO(response.content)).pages
        )
        assert amount + " EUR" in content and "Español" in content and "Русский" in content

    def retired_generation():
        """The retired generation surface answers without any provider call."""
        nonlocal checks
        for path in (
            "/api/analyze",
            "/api/replies/regenerate",
            "/api/client-materials/language",
            "/api/change-orders/estimate",
        ):
            response = request(
                "POST",
                path,
                json={
                    "projectId": project,
                    "request": "Extra page",
                    "documentLanguage": "en",
                    "tone": "firm",
                    "previousReply": "old",
                    "clientLanguage": "en",
                },
            )
            assert response.status_code == 503, (path, response.status_code)
            assert response.json() == {"error": "errors.workflowUnavailable"}
            checks += 1

    assert_pdf(request("POST", "/api/change-orders/pdf", json=preview), "2.675")
    checks += 1
    retired_generation()
    claims = DraftProofClaims(
        DraftProofBinding(owner, project, "Extra page", "en"),
        parse_snapshot(fixture["analysis"], "en"),
        freeze(fixture["snapshot"]),
    )
    save = {
        "projectId": project,
        "request": "Extra page",
        "locale": "en",
        "idempotencyKey": "10000000-0000-4000-8000-000000000004",
        "proof": DraftProofs(SECRET, time.time).issue(claims),
        "draftDocument": document,
    }
    with psycopg.connect(url) as database:
        assert database.execute("SELECT count(*) FROM drafts").fetchone()[0] == 0
        assert database.execute("SELECT count(*) FROM history_entries").fetchone()[0] == 0
        assert (
            database.execute(
                "SELECT last_checked FROM projects WHERE id=%s", (project,)
            ).fetchone()[0]
            is None
        )
    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(
            executor.map(lambda _: request("POST", "/api/drafts", json=save), range(2))
        )
    assert sorted(response.status_code for response in responses) == [200, 201]
    drafts = [response.json()["draft"] for response in responses]
    assert drafts[0]["id"] == drafts[1]["id"]
    draft = drafts[0]
    path = f"/api/drafts/{draft['id']}"
    checks += 1
    reopened = request("GET", path).json()["draft"]
    assert reopened == draft
    assert reopened["analysisSnapshot"] == fixture["analysis"]
    assert reopened["projectSnapshot"] == fixture["snapshot"]
    assert reopened["draftDocument"] == document
    checks += 1
    listing = request("GET", "/api/drafts")
    assert listing.status_code == 200
    assert listing.headers["cache-control"] == "private, no-store"
    assert [item["id"] for item in listing.json()["drafts"]] == [draft["id"]]
    checks += 1
    changed = {**document, "reply": {**document["reply"], "text": "Editable gateway reply"}}
    response = request("POST", "/api/drafts", json={**save, "draftDocument": changed})
    assert response.status_code == 200
    assert response.json()["draft"]["draftDocument"] == document
    checks += 1
    response = request("PUT", path, json={"draftDocument": changed})
    assert response.status_code == 200
    updated = response.json()["draft"]
    assert updated["draftDocument"] == changed
    for field in ("analysisSnapshot", "projectSnapshot", "createdAt", "historyEntryId", "request"):
        assert updated[field] == reopened[field]
    checks += 1
    for identifier in (draft["id"], "malformed", "10000000-0000-4000-8000-000000000009"):
        for method in ("GET", "PUT"):
            response = request(
                method,
                "/api/drafts/" + identifier,
                headers=foreign,
                json={} if method == "PUT" else None,
            )
            assert response.status_code == 404
            assert response.json() == {"error": "errors.draftNotFound"}
            if method == "GET":
                assert response.headers["cache-control"] == "private, no-store"
            checks += 1
    assert request("GET", "/api/drafts", headers=foreign).json() == {"drafts": []}
    checks += 1
    with psycopg.connect(url) as database:
        assert database.execute("SELECT count(*) FROM drafts").fetchone()[0] == 1
        assert database.execute("SELECT count(*) FROM history_entries").fetchone()[0] == 1
    retired_generation()
    before = request("GET", path).json()
    for _ in range(2):
        assert_pdf(request("GET", path + "/pdf"), "2.675")
        checks += 1
    assert request("GET", path).json() == before
    checks += 1
    response = request(
        "POST",
        "/api/scope/extract",
        files={"file": ("scope.md", "Editable scope\r\nРусский".encode(), "text/markdown")},
    )
    assert response.status_code == 200 and response.json() == {
        "text": "Editable scope\nРусский",
        "warnings": [],
    }
    checks += 1
    pdf = request("GET", path + "/pdf").content
    response = request(
        "POST", "/api/scope/extract", files={"file": ("scope.pdf", pdf, "application/pdf")}
    )
    assert response.status_code == 200 and "Español" in response.json()["text"]
    checks += 1
    response = request(
        "POST",
        "/api/scope/extract",
        files={"file": ("scope.txt", b"x" * (5 * 1024 * 1024 + 1), "text/plain")},
    )
    assert response.status_code == 413
    checks += 1
    response = request(
        "POST",
        "/api/scope/extract",
        files={"file": ("scope.txt", b"Scope", "text/plain")},
        headers={"Origin": "https://foreign.test"},
    )
    assert response.status_code == 403 and response.headers["cache-control"] == "private, no-store"
    checks += 1
    client.cookies.clear()
    del client.headers["cookie"]
    assert request("GET", path + "/pdf").status_code == 401
    checks += 1
    return checks


def current_auth_journey(origin, database_url, control, backend):
    """Portal delegation of the unmodified image entrypoint on the current head."""
    seen: list[str] = []

    def answer(response):
        seen.append(str(response.headers) + response.text)
        return response

    alice = httpx.Client(base_url=origin, trust_env=False, timeout=45)
    bob = httpx.Client(base_url=origin, trust_env=False, timeout=45)
    try:
        wait_ready(alice, origin, "/health/live")
        assert answer(alice.get("/api/auth/me")).status_code == 401
        account_a = control("/__stand/account", {})
        started = answer(alice.post("/api/auth/start", json={}))
        assert started.status_code == 200, started.text
        assert set(started.json()) == {"authorizeUrl"}
        assert started.headers["cache-control"] == "no-store"
        assert started.headers["referrer-policy"] == "no-referrer"
        authorize_url = started.json()["authorizeUrl"]
        assert authorize_url.startswith(AUTHORIZE_URL + "?")
        params = dict(parse_qsl(urlsplit(authorize_url).query, strict_parsing=True))
        assert set(params) == {
            "consumer_id",
            "state",
            "code_challenge",
            "code_challenge_method",
        }
        assert params["consumer_id"] == CONSUMER_ID
        assert params["code_challenge_method"] == "S256"
        issued = control(
            "/__stand/authorize", {"authorizeUrl": authorize_url, "userId": account_a["userId"]}
        )
        entered = answer(
            alice.post(
                "/api/auth/callback", json={"code": issued["code"], "state": issued["state"]}
            )
        )
        assert entered.status_code == 200, entered.text
        assert set(entered.json()) == {"user", "returnTo"}
        owner_a = entered.json()["user"]["id"]
        assert entered.headers["cache-control"] == "no-store"
        session_cookie = entered.headers["set-cookie"]
        for part in ("scg_session=", "Path=/", "HttpOnly", "SameSite=lax", "Max-Age="):
            assert part in session_cookie, session_cookie
        assert "Secure" not in session_cookie
        replay = answer(
            alice.post(
                "/api/auth/callback", json={"code": issued["code"], "state": issued["state"]}
            )
        )
        assert replay.status_code == 401
        assert replay.json() == {"error": "errors.portalLoginInvalid"}
        me = answer(alice.get("/api/auth/me"))
        assert me.status_code == 200 and me.json() == {"user": {"id": owner_a}}
        assert me.headers["cache-control"] == "no-store"
        for path in ("/api/auth/register", "/api/auth/login"):
            assert answer(alice.post(path, json={})).status_code == 404
        legacy = answer(alice.get("/api/projects"))
        assert legacy.status_code == 426
        assert legacy.json() == {"error": "errors.clientUpgradeRequired"}

        account_b = control("/__stand/account", {})
        started_b = answer(bob.post("/api/auth/start", json={}))
        assert started_b.status_code == 200, started_b.text
        issued_b = control(
            "/__stand/authorize",
            {"authorizeUrl": started_b.json()["authorizeUrl"], "userId": account_b["userId"]},
        )
        entered_b = answer(
            bob.post(
                "/api/auth/callback", json={"code": issued_b["code"], "state": issued_b["state"]}
            )
        )
        assert entered_b.status_code == 200, entered_b.text
        owner_b = entered_b.json()["user"]["id"]
        assert owner_b != owner_a

        card = {
            "operationId": str(uuid4()),
            "name": "Runtime project",
            "clientName": "Client",
            "clientEmail": "client@example.test",
            "industry": "Development",
            "scope": "Five pages",
            "startDate": "2026-10-10",
            "endDate": "2026-12-15",
            "pricingModel": "hourly",
            "currency": "EUR",
            "hourlyRate": "100.20",
            "fixedPrice": None,
        }
        created = answer(alice.post("/api/v2/projects", json=card))
        assert created.status_code == 201, created.text
        project = "/api/v2/projects/" + created.json()["project"]["id"]
        assert answer(alice.get(project)).status_code == 200
        assert answer(bob.get(project)).status_code == 404
        assert answer(bob.get("/api/v2/projects")).json() == {"projects": []}
        with psycopg.connect(database_url) as database:
            assert database.execute("SELECT count(*) FROM users").fetchone()[0] == 2
            assert database.execute("SELECT count(*) FROM profiles").fetchone()[0] == 2
            assert database.execute("SELECT count(*) FROM portal_sessions").fetchone()[0] == 2

        control("/__stand/revoke", {"userId": account_a["userId"]})
        revoked = answer(alice.get("/api/auth/me"))
        assert revoked.status_code == 401
        assert revoked.json() == {"error": "errors.authRequired"}
        with psycopg.connect(database_url) as database:
            assert (
                database.execute(
                    "SELECT count(*) FROM portal_sessions WHERE user_id = %s", (owner_a,)
                ).fetchone()[0]
                == 0
            )
        assert answer(bob.get("/api/auth/me")).status_code == 200
        control("/__stand/restore", {"userId": account_a["userId"]})
        started_a = answer(alice.post("/api/auth/start", json={}))
        assert started_a.status_code == 200, started_a.text
        issued_a = control(
            "/__stand/authorize",
            {"authorizeUrl": started_a.json()["authorizeUrl"], "userId": account_a["userId"]},
        )
        restored = answer(
            alice.post(
                "/api/auth/callback", json={"code": issued_a["code"], "state": issued_a["state"]}
            )
        )
        assert restored.status_code == 200, restored.text
        assert restored.json()["user"]["id"] == owner_a
        with psycopg.connect(database_url) as database:
            assert database.execute("SELECT count(*) FROM users").fetchone()[0] == 2

        logout = answer(alice.post("/api/auth/logout"))
        assert logout.status_code == 200 and logout.json() == {"ok": True}
        assert answer(alice.get("/api/auth/me")).status_code == 401
        assert answer(bob.get("/api/auth/me")).status_code == 200
        calls = control("/__stand/calls")
        assert calls["exchange"] == 3 and calls["introspect"] > 0
    finally:
        alice.close()
        bob.close()
    with psycopg.connect(database_url) as database:
        tokens = [row[0] for row in database.execute("SELECT portal_token FROM portal_sessions")]
    assert tokens
    exposed = "\n".join(seen) + container_logs(backend)
    for credential in (SERVICE_KEY, *tokens):
        assert credential not in exposed
    print(
        "Current production-image entrypoint: Portal delegation for two owners, replay "
        "refusal, retired local credentials, persistent-workflow isolation, parent "
        "revocation and logout passed; no service credential or Portal token in answers "
        "or logs"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--containers", action="store_true")
    parser.add_argument("--backend-image", default="scg-any641-backend-check")
    parser.add_argument("--frontend-image", default="scg-any641-frontend-check")
    parser.add_argument(
        "--source-tree",
        action="store_true",
        help="Local only: mount current Python source into an existing image",
    )
    arguments = parser.parse_args()
    with DisposablePostgres() as postgres, postgres.database() as url, ExitStack() as stack:
        prepare_alembic(url)
        env = gateway_environment()
        env.update(
            SCOPE_GUARD_DATABASE_URL=url,
            SCOPE_GUARD_AUTH_SECRET=SECRET,
            AUTH_SECRET=SECRET,
            SCOPE_GUARD_PRODUCTION="false",
        )
        if arguments.containers:
            network = "scg-any641-" + uuid4().hex
            docker("network", "create", network)
            stack.callback(docker, "network", "rm", network)
            docker("network", "connect", network, postgres.container_id)
            stack.callback(docker, "network", "disconnect", network, postgres.container_id)
            parsed = urlsplit(url)
            env["SCOPE_GUARD_DATABASE_URL"] = urlunsplit(
                parsed._replace(netloc=f"{parsed.username}:{parsed.password}@{postgres.name}:5432")
            )
            # The historical journey below intentionally retains schema 0001.
            # First verify the unmodified production entrypoint on current head.
            with postgres.database() as current_url:
                prepare_alembic(current_url, target="head")
                current_parsed = urlsplit(current_url)
                stand_port = free_port()
                current_env = {
                    key: value for key, value in env.items() if key.startswith("SCOPE_GUARD_")
                }
                current_env.update(
                    SCOPE_GUARD_DATABASE_URL=urlunsplit(
                        current_parsed._replace(
                            netloc=f"{current_parsed.username}:{current_parsed.password}@{postgres.name}:5432"
                        )
                    ),
                    SCOPE_GUARD_WORKFLOW_V2="true",
                    SCOPE_GUARD_PRODUCTION="false",
                    SCOPE_GUARD_ALLOWED_ORIGINS=json.dumps([ALLOWED_ORIGIN]),
                    SCOPE_GUARD_PORTAL_API_URL=f"http://127.0.0.1:{stand_port}",
                    SCOPE_GUARD_PORTAL_AUTHORIZE_URL=AUTHORIZE_URL,
                    SCOPE_GUARD_PORTAL_CALLBACK_URL=CALLBACK_URL,
                    SCOPE_GUARD_PORTAL_CONSUMER_ID=CONSUMER_ID,
                    SCOPE_GUARD_PORTAL_TENANT_ID=TENANT_ID,
                    SCOPE_GUARD_PORTAL_REGION=REGION,
                    SCOPE_GUARD_PORTAL_SERVICE_KEY=SERVICE_KEY,
                )
                with image_service(
                    arguments.backend_image,
                    network,
                    "scg-current-auth-" + uuid4().hex,
                    current_env,
                    8000,
                    source_tree=arguments.source_tree,
                ) as (current, current_identifier):
                    with portal_stand(
                        arguments.backend_image, current_identifier, stand_port
                    ) as control:
                        current_auth_journey(current, current_url, control, current_identifier)
            backend_name = "scg-any641-backend-" + uuid4().hex
            backend, _ = stack.enter_context(
                image_service(
                    arguments.backend_image,
                    network,
                    backend_name,
                    {key: value for key, value in env.items() if key.startswith("SCOPE_GUARD_")},
                    8000,
                    historical=True,
                    source_tree=arguments.source_tree,
                )
            )
            origin, _ = stack.enter_context(
                image_service(
                    arguments.frontend_image,
                    network,
                    "scg-any641-frontend-" + uuid4().hex,
                    {
                        "SCOPE_GUARD_API_ORIGIN": f"http://{backend_name}:8000",
                    },
                    3000,
                )
            )
        else:
            backend = stack.enter_context(historical_server(env))
            port = free_port()
            stack.enter_context(spa_server(backend, port))
            origin = f"http://127.0.0.1:{port}"
        with httpx.Client(trust_env=False, timeout=45) as client:
            wait_ready(client, backend, "/health/live")
            wait_ready(client, origin, "/login")
            result = journey(client, origin, backend, url)
        print(
            json.dumps(
                {
                    "mode": "containers" if arguments.containers else "production-gateway",
                    "checks": result,
                    "disposableOnly": True,
                    "historicalSchema": "0001_existing_drizzle_schema",
                    "currentProductionAuth": arguments.containers,
                    "sourceOverlay": arguments.source_tree,
                }
            )
        )


if __name__ == "__main__":
    main()
