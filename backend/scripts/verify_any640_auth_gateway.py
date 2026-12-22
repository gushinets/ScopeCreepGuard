"""Production SPA proxy -> FastAPI -> disposable PostgreSQL Portal delegation journey."""

import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4

import psycopg
from verify_any640 import (
    ROOT,
    DisposablePostgres,
    auth_server,
    free_port,
    gateway_environment,
    prepare_alembic,
    spa_server,
    stop_server,
)

SERVICE_KEY = "any640-synthetic-portal-service-key"
CONSUMER_ID = "scope-creep-guard"
TENANT_ID = "anytoolai"
REGION = "ru"
LEGACY_JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJvbGQifQ.synthetic-signature"
OPAQUE = re.compile(r"^[A-Za-z0-9_-]{43}$")


class Browser:
    """One device with its own cookie jar; jars are never shared between owners."""

    def __init__(self):
        self.cookies: dict[str, str] = {}

    def header(self) -> str:
        return "; ".join(f"{name}={value}" for name, value in self.cookies.items())

    def absorb(self, headers) -> None:
        for raw in headers.get_all("set-cookie") or []:
            name, _, rest = raw.partition("=")
            value = rest.split(";", 1)[0]
            if value:
                self.cookies[name] = value
            else:
                self.cookies.pop(name, None)


def control(origin, path, body=None):
    """Answer one control request of the owned Portal stand."""
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        origin + path,
        data=data,
        method="POST" if data is not None else "GET",
        headers={"Content-Type": "application/json"} if data is not None else {},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=10) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        return json.loads(error.read() or b"{}")


class Stand:
    """The controlled HTTP Portal stand of one verification run."""

    def __init__(self, origin, process):
        self.origin, self.process = origin, process

    def control(self, path, body=None):
        return control(self.origin, path, body)

    def stop(self):
        stop_server(self.process)


@contextlib.contextmanager
def portal_stand(env):
    """Run the stand over real HTTP on loopback; the product accepts nothing else."""
    port = free_port()
    origin = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryFile() as log:
        process = subprocess.Popen(
            [
                sys.executable,
                "tests/portal_stand_server.py",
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
                origin + "/ru/backend/authorize",
            ],
            cwd=ROOT / "backend",
            env=env,
            stdout=log,
            stderr=log,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        try:
            for _ in range(100):
                if process.poll() is not None:
                    raise RuntimeError("Owned Portal stand failed to start")
                try:
                    assert control(origin, "/__stand/health") == {"status": "ok"}
                    break
                except (OSError, AssertionError):
                    time.sleep(0.1)
            else:
                raise RuntimeError("Owned Portal stand startup timed out")
            yield Stand(origin, process)
        finally:
            if process.poll() is None:
                stop_server(process)


def main(generation=False, drafts=False):
    with DisposablePostgres() as server, server.database() as url:
        prepare_alembic(url, target="head")
        env = gateway_environment()
        env.update(
            DATABASE_URL=url,
            SCOPE_GUARD_DATABASE_URL=url,
            AUTH_SECRET="any640-synthetic-contract-secret-at-least-32-characters",
            SCOPE_GUARD_PRODUCTION="false",
            SCOPE_GUARD_WORKFLOW_V2="true",
            OPENAI_API_KEY="",
            SCG_AUTH_REALTIME="1",
        )
        port = free_port()
        origin = f"http://127.0.0.1:{port}"
        env.update(SCOPE_GUARD_ALLOWED_ORIGINS=json.dumps([origin]))
        seen: list[str] = []
        with portal_stand(env) as stand, tempfile.TemporaryFile() as backend_log:
            env.update(
                SCOPE_GUARD_PORTAL_API_URL=stand.origin,
                SCOPE_GUARD_PORTAL_AUTHORIZE_URL=stand.origin + "/ru/backend/authorize",
                SCOPE_GUARD_PORTAL_CALLBACK_URL=origin + "/portal-session/callback",
                SCOPE_GUARD_PORTAL_CONSUMER_ID=CONSUMER_ID,
                SCOPE_GUARD_PORTAL_TENANT_ID=TENANT_ID,
                SCOPE_GUARD_PORTAL_REGION=REGION,
                SCOPE_GUARD_PORTAL_SERVICE_KEY=SERVICE_KEY,
            )
            # Keep Python alive for the whole frontend journey.
            with auth_server(env, log=backend_log) as backend, spa_server(backend, port) as process:

                class NoRedirect(urllib.request.HTTPRedirectHandler):
                    def redirect_request(self, *args, **kwargs):
                        return None

                client = urllib.request.build_opener(NoRedirect)

                def request(
                    path, method="GET", body=None, cookie=None, foreign=False, browser=None
                ):
                    headers = {"content-type": "application/json"}
                    holder = browser if browser is not None else cookie
                    jar = holder.header() if isinstance(holder, Browser) else holder
                    if jar:
                        headers["cookie"] = jar
                    if foreign:
                        headers["origin"] = "https://foreign.test"
                    req = urllib.request.Request(
                        origin + path,
                        data=json.dumps(body).encode() if body is not None else None,
                        headers=headers,
                        method=method,
                    )
                    try:
                        response = client.open(req, timeout=10)
                    except urllib.error.HTTPError as error:
                        response = error
                    with response:
                        payload = response.read()
                        if isinstance(holder, Browser):
                            holder.absorb(response.headers)
                        seen.append(str(response.headers) + payload.decode("utf-8", "ignore"))
                        return response.status, response.headers, payload

                def sign_in(browser, account, return_to=None):
                    """Play the browser step of one owner and redeem its attempt."""
                    started = request(
                        "/api/auth/start",
                        "POST",
                        {} if return_to is None else {"returnTo": return_to},
                        browser,
                    )
                    assert started[0] == 200, started[2]
                    authorize_url = json.loads(started[2])["authorizeUrl"]
                    issued = stand.control(
                        "/__stand/authorize",
                        {"authorizeUrl": authorize_url, "userId": account["userId"]},
                    )
                    entered = request(
                        "/api/auth/callback",
                        "POST",
                        {"code": issued["code"], "state": issued["state"]},
                        browser,
                    )
                    return started, issued, entered

                for _ in range(200):
                    if process.poll() is not None:
                        raise RuntimeError("Owned SPA server failed to start")
                    try:
                        if request("/api/auth/me")[0] == 401:
                            break
                    except OSError:
                        time.sleep(0.1)
                else:
                    raise RuntimeError("Owned SPA startup timed out")

                alice, bob = Browser(), Browser()
                account_a = stand.control("/__stand/account", {})
                started, issued, entered = sign_in(alice, account_a, "/projects")
                assert started[1]["cache-control"] == "no-store"
                assert started[1]["referrer-policy"] == "no-referrer"
                assert set(json.loads(started[2])) == {"authorizeUrl"}
                authorize_url = json.loads(started[2])["authorizeUrl"]
                parsed = urlsplit(authorize_url)
                assert (parsed.scheme, parsed.netloc, parsed.path) == (
                    "http",
                    stand.origin.removeprefix("http://"),
                    "/ru/backend/authorize",
                )
                pairs = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True)
                assert len(pairs) == 4, pairs
                params = dict(pairs)
                assert set(params) == {
                    "consumer_id",
                    "state",
                    "code_challenge",
                    "code_challenge_method",
                }
                assert params["consumer_id"] == CONSUMER_ID
                assert params["code_challenge_method"] == "S256"
                assert OPAQUE.fullmatch(params["state"])
                assert OPAQUE.fullmatch(params["code_challenge"])
                assert issued["state"] == params["state"]

                status, headers, raw = entered
                assert status == 200, raw
                answer = json.loads(raw)
                assert set(answer) == {"user", "returnTo"}
                assert set(answer["user"]) == {"id"}
                assert answer["returnTo"] == "/projects"
                owner_a = answer["user"]["id"]
                assert headers["cache-control"] == "no-store"
                session_cookie = next(
                    value
                    for value in headers.get_all("set-cookie")
                    if value.startswith("scg_session=")
                )
                for part in (
                    "scg_session=",
                    "Path=/",
                    "HttpOnly",
                    "SameSite=lax",
                    "Max-Age=",
                    "Expires=",
                ):
                    assert part in session_cookie, session_cookie
                assert "Secure" not in session_cookie
                assert 0 < int(re.search(r"Max-Age=(\d+)", session_cookie)[1]) <= 1800

                replay = request(
                    "/api/auth/callback",
                    "POST",
                    {"code": issued["code"], "state": issued["state"]},
                    alice,
                )
                assert replay[0] == 401
                assert json.loads(replay[2]) == {"error": "errors.portalLoginInvalid"}

                account_b = stand.control("/__stand/account", {})
                _, _, entered_b = sign_in(bob, account_b)
                assert entered_b[0] == 200, entered_b[2]
                owner_b = json.loads(entered_b[2])["user"]["id"]
                assert owner_b != owner_a

                # A second attempt of A is bound to A's browser; B cannot redeem it.
                pending = request("/api/auth/start", "POST", {}, alice)
                assert pending[0] == 200
                pending_issued = stand.control(
                    "/__stand/authorize",
                    {
                        "authorizeUrl": json.loads(pending[2])["authorizeUrl"],
                        "userId": account_a["userId"],
                    },
                )
                stolen = request(
                    "/api/auth/callback",
                    "POST",
                    {"code": pending_issued["code"], "state": pending_issued["state"]},
                    bob,
                )
                assert stolen[0] == 401
                assert json.loads(stolen[2]) == {"error": "errors.portalLoginInvalid"}
                redeemed = request(
                    "/api/auth/callback",
                    "POST",
                    {"code": pending_issued["code"], "state": pending_issued["state"]},
                    alice,
                )
                assert redeemed[0] == 200
                assert json.loads(redeemed[2])["user"]["id"] == owner_a

                legacy = request("/api/auth/me", cookie="scg_session=" + LEGACY_JWT)
                assert legacy[0] == 401
                assert json.loads(legacy[2]) == {"error": "errors.authRequired"}
                assert "set-cookie" not in legacy[1]

                status, headers, raw = request("/api/auth/me", browser=alice)
                assert status == 200
                assert json.loads(raw) == {"user": {"id": owner_a}}
                assert headers["cache-control"] == "no-store"
                # Browser router owns page guards.
                assert request("/login", browser=alice)[0] == 200

                # The workflow boundary closes the retired surface of this revision.
                for path, method in (
                    ("/api/projects", "GET"),
                    ("/api/drafts", "GET"),
                    ("/api/change-orders/pdf", "POST"),
                ):
                    status, headers, raw = request(
                        path,
                        method,
                        {} if method == "POST" else None,
                        alice,
                    )
                    assert status == 426, (path, raw)
                    assert json.loads(raw) == {"error": "errors.clientUpgradeRequired"}
                    assert headers["cache-control"] == "private, no-store"
                status, _, raw = request("/api/locale", "POST", {"locale": "en"}, alice)
                assert status == 200 and json.loads(raw) == {"ok": True}

                # The shared session authorizes the persistent workflow API.
                card = {
                    "operationId": str(uuid4()),
                    "name": "Gateway project",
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
                status, _, created = request("/api/v2/projects", "POST", card, alice)
                assert status == 201, created
                project = json.loads(created)["project"]
                path = "/api/v2/projects/" + project["id"]
                assert request(path, browser=alice)[0] == 200
                assert [
                    item["id"]
                    for item in json.loads(request("/api/v2/projects", browser=alice)[2])[
                        "projects"
                    ]
                ] == [project["id"]]
                status, _, raw = request(path + "/draft", browser=alice)
                assert status == 200, raw
                draft = json.loads(raw)["draft"]
                assert draft["projectId"] == project["id"]
                revision = int(draft["revision"])
                status, _, raw = request(
                    path,
                    "PATCH",
                    {
                        **card,
                        "operationId": str(uuid4()),
                        "scope": "Six pages",
                        "expectedRevision": draft["revision"],
                    },
                    alice,
                )
                assert status == 200, raw
                assert json.loads(raw)["project"]["scope"] == "Six pages"
                status, _, raw = request(path + "/draft", browser=alice)
                assert status == 200, raw
                draft = json.loads(raw)["draft"]
                # A project change is one saved draft revision and marks it stale.
                assert int(draft["revision"]) == revision + 1
                assert draft["analysisIsStale"] is True

                for method in ("GET", "PATCH", "DELETE"):
                    assert (
                        request(
                            path,
                            method,
                            {
                                **card,
                                "operationId": str(uuid4()),
                                "expectedRevision": draft["revision"],
                            }
                            if method == "PATCH"
                            else None,
                            bob,
                        )[0]
                        == 404
                    )
                assert json.loads(request("/api/v2/projects", browser=bob)[2]) == {"projects": []}
                assert request(path + "/draft", browser=bob)[0] == 404
                assert request("/api/v2/projects", "POST", card, alice, foreign=True)[0] == 403
                assert request("/api/auth/start", "POST", {}, alice, foreign=True)[0] == 403
                with psycopg.connect(url) as database:
                    assert database.execute("SELECT count(*) FROM users").fetchone()[0] == 2
                    assert database.execute("SELECT count(*) FROM profiles").fetchone()[0] == 2
                    assert (
                        database.execute("SELECT count(*) FROM portal_sessions").fetchone()[0] == 2
                    )

                if generation:
                    generation_journey(request, alice, bob, draft, url)
                if drafts:
                    drafts_journey(request, alice, bob, project, draft)

                # Owned resources leave the active collection.
                assert request(path, "DELETE", None, alice)[0] == 200
                assert json.loads(request("/api/v2/projects", browser=alice)[2]) == {"projects": []}
                assert request(path + "/restore", "POST", {}, alice)[0] == 200
                assert [
                    item["id"]
                    for item in json.loads(request("/api/v2/projects", browser=alice)[2])[
                        "projects"
                    ]
                ] == [project["id"]]

                # A revoked parent closes only its own session.
                stand.control("/__stand/revoke", {"userId": account_a["userId"]})
                revoked = request("/api/auth/me", browser=alice)
                assert revoked[0] == 401
                assert json.loads(revoked[2]) == {"error": "errors.authRequired"}
                with psycopg.connect(url) as database:
                    assert (
                        database.execute(
                            "SELECT count(*) FROM portal_sessions WHERE user_id = %s",
                            (owner_a,),
                        ).fetchone()[0]
                        == 0
                    )
                assert request("/api/auth/me", browser=bob)[0] == 200
                stand.control("/__stand/restore", {"userId": account_a["userId"]})
                _, _, restored = sign_in(alice, account_a)
                assert restored[0] == 200, restored[2]
                assert json.loads(restored[2])["user"]["id"] == owner_a
                with psycopg.connect(url) as database:
                    assert database.execute("SELECT count(*) FROM users").fetchone()[0] == 2

                status, headers, raw = request("/api/auth/logout", "POST", None, alice)
                assert status == 200
                assert json.loads(raw) == {"ok": True}
                assert any("Max-Age=0" in value for value in headers.get_all("set-cookie"))
                assert request("/api/auth/me", browser=alice)[0] == 401
                assert request("/api/v2/projects", browser=alice)[0] == 401
                assert request("/api/auth/me", browser=bob)[0] == 200

                # A missing Portal fails closed and starts no operation.
                stand.stop()
                unavailable = request("/api/auth/me", browser=bob)
                assert unavailable[0] == 503
                assert json.loads(unavailable[2]) == {"error": "errors.portalUnavailable"}
                assert unavailable[1]["cache-control"] == "no-store"
                with psycopg.connect(url) as database:
                    before = database.execute("SELECT count(*) FROM projects").fetchone()[0]
                blocked = request("/api/v2/projects", "POST", card, bob)
                assert blocked[0] == 503
                assert json.loads(blocked[2]) == {"error": "errors.portalUnavailable"}
                with psycopg.connect(url) as database:
                    assert database.execute("SELECT count(*) FROM projects").fetchone()[0] == before
                    assert (
                        database.execute(
                            "SELECT count(*) FROM portal_sessions WHERE user_id = %s",
                            (owner_b,),
                        ).fetchone()[0]
                        == 1
                    )

            # The backend process has exited; its log is complete.
            backend_log.seek(0)
            log_text = backend_log.read().decode("utf-8", "ignore")
            with psycopg.connect(url) as database:
                portal_tokens = [
                    row[0] for row in database.execute("SELECT portal_token FROM portal_sessions")
                ]
            credentials = [SERVICE_KEY, *portal_tokens]
            assert portal_tokens
            exposed = "\n".join(seen)
            for credential in credentials:
                assert credential not in log_text
                assert credential not in exposed
        print(
            "Gateway journeys: Portal delegation for two owners, browser-bound attempts, "
            "replay/foreign/legacy refusals, persistent-workflow isolation, parent "
            "revocation, logout and dependency failure passed; no service credential or "
            "Portal token in answers or logs"
        )
    return 0


def generation_journey(request, alice, bob, draft, url):
    """Retired generation stays closed; no provider call is ever made."""
    command = {
        "operationId": str(uuid4()),
        "expectedRevision": draft["revision"],
        "locale": "en",
    }
    status, headers, raw = request(
        "/api/v2/drafts/" + draft["id"] + "/analyses",
        "POST",
        command,
        alice,
    )
    assert status == 503, raw
    assert json.loads(raw) == {"error": "errors.workflowUnavailable"}
    assert headers["cache-control"] == "private, no-store"
    for path in (
        "/api/analyze",
        "/api/replies/regenerate",
        "/api/client-materials/language",
        "/api/change-orders/estimate",
    ):
        status, headers, raw = request(
            path,
            "POST",
            {
                "projectId": draft["projectId"],
                "draftId": draft["id"],
                "request": "Add another page",
                "expectedRevision": draft["revision"],
                "operationId": str(uuid4()),
                "tone": "firm",
                "previousReply": "old",
                "clientLanguage": "en",
            },
            alice,
        )
        assert status == 426, (path, raw)
        assert json.loads(raw) == {"error": "errors.clientUpgradeRequired"}
    with psycopg.connect(url) as database:
        assert database.execute("SELECT count(*) FROM provider_calls").fetchone()[0] == 0
        assert database.execute("SELECT count(*) FROM llm_operations").fetchone()[0] == 0
        assert database.execute("SELECT count(*) FROM analysis_runs").fetchone()[0] == 0
    print("Retired generation: actionable refusal without provider calls or operations.")


def drafts_journey(request, alice, bob, project, draft):
    """Working draft save, replay, conflict, reload, collection, export and isolation."""
    path = "/api/v2/drafts/" + draft["id"]
    save = {
        "operationId": str(uuid4()),
        "expectedRevision": draft["revision"],
        "changes": {"requestText": "Add another page"},
    }
    status, _, raw = request(path, "PUT", save, alice)
    assert status == 200, raw
    saved = json.loads(raw)["draft"]
    assert saved["requestText"] == "Add another page"
    assert int(saved["revision"]) == int(draft["revision"]) + 1
    status, _, raw = request(path, "PUT", save, alice)
    assert status == 200, raw
    assert json.loads(raw)["draft"]["revision"] == saved["revision"]
    conflict = {
        "operationId": str(uuid4()),
        "expectedRevision": draft["revision"],
        "changes": {"requestText": "Stale tab"},
    }
    status, _, raw = request(path, "PUT", conflict, alice)
    assert status == 409, raw
    status, _, raw = request(path, browser=alice)
    assert status == 200
    assert json.loads(raw)["draft"]["requestText"] == "Add another page"
    status, headers, raw = request("/api/v2/drafts", browser=alice)
    assert status == 200
    collection = json.loads(raw)
    assert collection["total"] == 1 and collection["hasDrafts"] is True
    assert [item["id"] for item in collection["drafts"]] == [draft["id"]]
    status, headers, raw = request(path + "/export.csv?locale=en", browser=alice)
    assert status == 200, raw
    assert headers["content-type"].startswith("text/csv")
    assert headers["content-disposition"].startswith("attachment; filename=")
    assert headers["cache-control"] == "private, no-store"
    assert b"Add another page" in raw
    status, _, raw = request(path + "/revisions", browser=alice)
    assert status == 200
    assert len(json.loads(raw)["revisions"]) == int(saved["revision"])
    for method, body in (
        ("GET", None),
        ("PUT", {**save, "operationId": str(uuid4())}),
    ):
        status, _, raw = request(path, method, body, bob)
        assert status == 404, (method, raw)
    status, _, raw = request(path + "/export.csv?locale=en", browser=bob)
    assert status == 404, raw
    status, _, raw = request("/api/v2/drafts", browser=bob)
    assert status == 200
    assert json.loads(raw) == {"drafts": [], "total": 0, "hasDrafts": False}
    print(
        "Working drafts: save/replay/conflict/reload/collection/export and owner isolation passed."
    )


if __name__ == "__main__":
    raise SystemExit(main())
