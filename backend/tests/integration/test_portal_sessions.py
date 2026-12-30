"""Portal-delegated entry, callback, per-request verification and logout over HTTP."""

import asyncio
import re
from datetime import timedelta
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID, uuid4

import httpx
import payments_portal_sdk as sdk
import pytest
from integration.support import prepare_alembic
from portal_double import (
    CODE_TTL,
    CONSUMER_ID,
    DELEGATION_TTL,
    EXCHANGE_PATH,
    INTROSPECT_PATH,
    REGION,
    SERVICE_KEY,
    TENANT_ID,
    PortalDouble,
    pkce_challenge,
)
from portal_stand import (
    START,
    Clock,
    portal_app,
    portal_settings,
    saved_draft,
    sign_in,
    start_guest,
)
from scope_guard_api.main import create_app

from scope_guard.database.repositories.portal_sessions import ATTEMPT_TTL, PortalSessions, digest
from scope_guard.database.repositories.profiles import Profiles
from scope_guard.database.schema_verification import SchemaCompatibilityError

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("local_shorter", [False, True])
def test_dev1062_a03_verified_context(disposable_url, local_shorter):
    from datetime import UTC, datetime

    from scope_guard.services.auth.use_cases import AuthService

    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url) as (stand, client):
            account = stand.double.account()
            result = await stand.login(client, account)
            owner = UUID(result.json()["user"]["id"])
            assert owner != account.user_id
            account.revision = 2
            token = client.cookies["scg_session"]
            if local_shorter:
                await stand.execute(
                    "UPDATE portal_sessions SET expires_at=created_at+interval '17 seconds'"
                )
            else:
                next(iter(stand.double.tokens.values())).expires_at = START + timedelta(seconds=17)
            from scope_guard.database.repositories.portal_sessions import PortalUnitOfWork

            auth = AuthService(
                lambda: PortalUnitOfWork(stand.app.state.database.new_uow()),
                stand.app.state.portal,
                CONSUMER_ID,
                lambda: datetime.fromtimestamp(stand.clock(), UTC),
            )
            verified = await auth.verified_session(token)
            assert verified.owner_id == owner
            assert verified.session_hash == digest(token)
            assert verified.consumer_id == CONSUMER_ID
            assert verified.identity.identity == (TENANT_ID, REGION, account.user_id)
            assert token not in repr(verified)
            assert next(iter(stand.double.tokens)) not in repr(verified)
            assert verified.identity.consumer_policy_revision == 2
            assert verified.expires_at == START + timedelta(seconds=17)
            assert (await client.get("/api/auth/me")).json() == {"user": {"id": str(owner)}}

    asyncio.run(exercise())


@pytest.mark.parametrize("reason", ["revoked", "expired", "owner", "unavailable"])
def test_dev1062_a04_v2_failure_prevents_v3(disposable_url, reason):
    from portal_stand import paid_stand

    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with paid_stand(disposable_url) as (stand, client):
            assert (await client.post(stand.admit_path, json=stand.command)).status_code == 202
            if reason == "revoked":
                stand.double.revoke(stand.account)
            elif reason == "expired":
                next(iter(stand.double.tokens.values())).expires_at = START
            elif reason == "owner":
                next(iter(stand.double.tokens.values())).account = stand.double.account()
            else:
                stand.double.fail_next(INTROSPECT_PATH, error=httpx.ConnectError("unavailable"))
            response = await client.post(
                stand.admit_path, json=stand.command | {"operationId": str(uuid4())}
            )
            assert response.status_code == (503 if reason == "unavailable" else 401)
            assert response.json()["error"] == (
                "errors.portalUnavailable" if reason == "unavailable" else "errors.authRequired"
            )
            assert len(stand.snapshot_requests) == 1
            assert await stand.scalar("SELECT count(*) FROM llm_operations") == 1
            if reason == "unavailable":
                assert (await client.get("/api/auth/me")).status_code == 200

    asyncio.run(exercise())


@pytest.mark.parametrize("expires_during_introspection", [False, True])
def test_dev1062_e02_new_policy_beats_delayed_snapshot(
    disposable_url, expires_during_introspection
):
    from portal_stand import paid_stand, snapshot_body

    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with paid_stand(disposable_url) as (stand, client):
            arrived, release = asyncio.Event(), asyncio.Event()

            async def answer(_):
                arrived.set()
                await release.wait()
                return httpx.Response(200, json=stand.snapshot)

            assert (await client.post(stand.admit_path, json=stand.command)).status_code == 202
            stand.snapshot_handler = answer
            async with asyncio.timeout(5):
                delayed = asyncio.create_task(
                    client.post(
                        stand.admit_path, json=stand.command | {"operationId": str(uuid4())}
                    )
                )
                try:
                    await arrived.wait()
                    async with stand.browser() as other:
                        assert (await stand.login(other, stand.account)).status_code == 200
                        stand.account.revision = 3
                        if expires_during_introspection:
                            delegation = list(stand.double.tokens.values())[-1]
                            delegation.expires_at = START + timedelta(seconds=1)

                            async def expire(path):
                                if path == INTROSPECT_PATH:
                                    stand.clock.advance(1)

                            stand.double.on_answer = expire
                        expected = 401 if expires_during_introspection else 200
                        assert (await other.get("/api/auth/me")).status_code == expected
                    assert (
                        await stand.scalar("SELECT max_revision FROM portal_policy_revisions") == 3
                    )
                finally:
                    release.set()
                assert (await delayed).status_code == 503
            assert (
                await stand.scalar("SELECT max_access_revision FROM portal_access_revisions") == 7
            )
            portal_user = stand.account.user_id
        async with paid_stand(disposable_url, portal_user_id=portal_user, policy=3) as (
            restarted,
            browser,
        ):
            restarted.snapshot = snapshot_body(portal_user)
            assert (
                await browser.post(restarted.admit_path, json=restarted.command)
            ).status_code == 503
            restarted.snapshot = snapshot_body(portal_user, policy=3, revision=7)
            assert (
                await browser.post(restarted.admit_path, json=restarted.command)
            ).status_code == 202

    asyncio.run(exercise())


OPAQUE = re.compile(r"^[A-Za-z0-9_-]{43}$")
VERIFIER = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
PENDING_WHERE = "consumed_at IS NULL AND cancelled_at IS NULL"
PENDING = f"SELECT count(*) FROM portal_login_attempts WHERE {PENDING_WHERE}"
SESSIONS = "SELECT count(*) FROM portal_sessions"
SESSIONS_OF = "SELECT count(*) FROM portal_sessions WHERE user_id = :owner"
FLOOR_OF = "SELECT max_revision FROM portal_policy_revisions WHERE user_id = :owner"
OPEN_TRANSACTIONS = (
    "SELECT count(*) FROM pg_stat_activity "
    "WHERE datname = current_database() AND state = 'idle in transaction'"
)
CARD = {
    "name": "Website",
    "clientName": "Owner",
    "scope": "Five pages",
    "industry": "Development",
    "startDate": "2026-10-10",
    "pricingModel": "hourly",
    "currency": "EUR",
    "hourlyRate": "100.20",
    "endDate": "2099-01-01",
}


@pytest.mark.parametrize("enabled", [False, True])
def test_dev1061_a04_public_entry_has_no_side_effects(disposable_url, enabled):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url, guest_enabled=enabled) as (stand, client):
            for cookies in ({}, {"Cookie": "scg_session=" + "a" * 43}):
                for _ in range(2):
                    response = await client.get("/api/auth/entry", headers=cookies)
                    assert response.status_code == 200
                    assert response.json() == {"guestEnabled": enabled}
                    assert response.headers["cache-control"] == "no-store"
                    assert "set-cookie" not in response.headers
            assert not stand.double.calls
            for table in ("users", "profiles", "guest_sessions", "portal_sessions"):
                assert await stand.scalar(f"SELECT count(*) FROM {table}") == 0
            if enabled:
                await start_guest(client)
            else:
                assert (await stand.login(client, stand.double.account())).status_code == 200
            count = len(stand.double.calls)
            response = await client.get("/api/auth/entry")
            assert response.json() == {"guestEnabled": enabled}
            assert response.headers["cache-control"] == "no-store"
            assert "set-cookie" not in response.headers
            assert len(stand.double.calls) == count
            assert await stand.scalar("SELECT count(*) FROM users") == 1

    asyncio.run(exercise())


@pytest.mark.parametrize("production", [False, True])
def test_dev1061_c01_guest_is_explicit_and_resumes(disposable_url, production):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(
            disposable_url, guest_enabled=True, base_url="https://test", production=production
        ) as (stand, client):
            assert (await client.get("/api/auth/me")).json() == {"error": "errors.authRequired"}
            started = await start_guest(client)
            owner = started.json()
            cookie = started.headers["set-cookie"]
            token = client.cookies["scg_session"]
            assert not OPAQUE.fullmatch(token)
            for part in ("HttpOnly", "SameSite=lax", "Path=/", "Max-Age=3600"):
                assert part in cookie
            assert ("Secure" in cookie) is production
            stand.clock.advance(10)
            repeat = await start_guest(client)
            me = await client.get("/api/auth/me")
            for response in (started, repeat, me):
                assert response.json() == owner
                assert response.headers["cache-control"] == "no-store"
            assert client.cookies["scg_session"] == token
            if "set-cookie" in repeat.headers:
                assert int(re.search(r"Max-Age=(\d+)", repeat.headers["set-cookie"])[1]) <= 3590
            for table in ("users", "profiles", "guest_sessions"):
                assert await stand.scalar(f"SELECT count(*) FROM {table}") == 1
            assert not stand.double.calls

    asyncio.run(exercise())


def test_dev1061_c03_no_other_browser_value_authorizes_access(disposable_url):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url, guest_enabled=True, workflow_v2=True) as (
            stand,
            client,
        ):
            owner = (await start_guest(client)).json()["user"]["id"]
            await stand.start(client)
            assert (await client.post("/api/v2/session/interaction")).status_code == 204
            assert await stand.scalar("SELECT count(*) FROM product_sessions") == 1
            token = client.cookies["scg_session"]
            for bad in (
                None,
                token[:-2] + ("a" if token[-2] != "a" else "b") + token[-1],
                "a" * 43,
            ):
                cookies = {"scg_browser": client.cookies["scg_browser"]}
                if bad is not None:
                    cookies["scg_session"] = bad
                async with stand.browser(**cookies) as stranger:
                    for path in ("/api/auth/me", "/api/v2/projects"):
                        response = await stranger.get(path, headers={"X-SCG-Owner": owner})
                        assert response.status_code == 401
                        assert response.json() == {"error": "errors.authRequired"}
                        assert "set-cookie" not in response.headers
            assert await stand.scalar("SELECT count(*) FROM guest_sessions") == 1

    asyncio.run(exercise())


def test_dev1061_c04_server_expiry_boundary(disposable_url):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(
            disposable_url,
            guest_enabled=True,
            guest_ttl_seconds=60,
            workflow_v2=True,
            llm_workflow=True,
            openai_model="gpt-5.4-nano",
            llm_input_rate_bound=".000001",
            llm_output_rate_bound=".000002",
        ) as (stand, client):
            owner = (await start_guest(client)).json()
            token = client.cookies["scg_session"]
            draft = await saved_draft(client, CARD, "Can you add two more pages?")
            stand.clock.advance(59)
            assert (await client.get("/api/auth/me")).json() == owner
            for _ in range(2):
                stand.clock.advance(1)
                async with stand.browser(scg_session=token) as stale:
                    assert (await stale.get("/api/auth/me")).status_code == 401
                    refused = await stale.post(
                        f"/api/v2/drafts/{draft['id']}/analyses",
                        json={
                            "operationId": str(uuid4()),
                            "expectedRevision": draft["revision"],
                            "locale": "en",
                        },
                    )
                    assert refused.status_code == 401
                    assert refused.json() == {"error": "errors.authRequired"}
            assert await stand.scalar("SELECT count(*) FROM llm_operations") == 0

    asyncio.run(exercise())


def test_guest_entry_requires_the_callback_origin(disposable_url):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(
            disposable_url,
            guest_enabled=True,
            allowed_origins=("https://app.test", "https://alias.test"),
        ) as (stand, client):
            moved = await client.post(
                "/api/auth/guest", json={}, headers={"Origin": "https://alias.test"}
            )
            assert moved.json() == {"startUrl": "https://app.test/login"}
            assert "scg_session" not in client.cookies
            assert await stand.scalar("SELECT count(*) FROM users") == 0
            started = await client.post(
                "/api/auth/guest", json={}, headers={"Origin": "https://app.test"}
            )
            assert started.json()["guest"] is True

    asyncio.run(exercise())


def test_explicit_guest_entry_after_revocation_but_not_portal_outage(disposable_url):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url, guest_enabled=True) as (stand, client):
            account = stand.double.account()
            signed = await stand.login(client, account)
            token = client.cookies["scg_session"]
            stand.double.fail_next(INTROSPECT_PATH, status=503, code="backend_session_unavailable")
            assert (await client.post("/api/auth/guest", json={})).status_code == 503
            assert (await client.post("/api/auth/guest", json={})).json() == {
                "user": signed.json()["user"]
            }
            stand.double.revoke(account)
            assert (await client.get("/api/auth/me")).status_code == 401
            assert client.cookies["scg_session"] == token
            assert await stand.scalar("SELECT count(*) FROM guest_sessions") == 0
            await start_guest(client)
            assert client.cookies["scg_session"] != token

    asyncio.run(exercise())


def test_guest_start_limit_is_shared_and_survives_logout_and_restart(disposable_url):
    prepare_alembic(disposable_url, target="head")
    settings = dict(guest_enabled=True, guest_sessions_per_ip_hour=1)

    async def exercise():
        async with (
            portal_app(disposable_url, **settings) as (stand, client),
            stand.browser() as other,
        ):
            replies = await asyncio.gather(
                *(c.post("/api/auth/guest", json={}) for c in (client, other))
            )
            assert sorted(r.status_code for r in replies) == [200, 429]
            winner = client if replies[0].status_code == 200 else other
            await start_guest(winner)
            assert (await winner.post("/api/auth/logout")).status_code == 200
        async with portal_app(disposable_url, **settings) as (stand, client):
            headers = {"X-Scope-Guard-Client-IP": "192.0.2.1"}
            refused = await client.post("/api/auth/guest", json={}, headers=headers)
            assert refused.status_code == 429
            assert refused.json() == {"error": "errors.guestStartLimited"}
            assert await stand.scalar("SELECT count(*) FROM users") == 1
            stand.app.state.settings.trusted_proxy_hosts = ("127.0.0.1",)
            allowed = await client.post("/api/auth/guest", json={}, headers=headers)
            assert allowed.json()["guest"] is True
            assert (
                await stand.scalar("SELECT count(*) FROM guest_limits WHERE length(bucket)=64") == 2
            )
            stand.clock.advance(3600)
            async with stand.browser() as fresh:
                await start_guest(fresh)

    asyncio.run(exercise())


def test_daily_guest_limit_is_shared_across_owners_and_restarts(disposable_url):
    prepare_alembic(disposable_url, target="head")
    settings = dict(
        guest_enabled=True,
        guest_operations_per_day=1,
        workflow_v2=True,
        llm_workflow=True,
        llm_input_rate_bound=".000001",
        llm_output_rate_bound=".000002",
    )

    async def check(client):
        await start_guest(client)
        draft = await saved_draft(client, CARD, "Add two more pages.")
        path = f"/api/v2/drafts/{draft['id']}/analyses"
        command = {
            "operationId": str(uuid4()),
            "expectedRevision": draft["revision"],
            "locale": "en",
        }
        return path, command

    async def exercise():
        async with (
            portal_app(disposable_url, **settings) as (stand, client),
            stand.browser() as other,
        ):
            first, second = await check(client), await check(other)
            replies = await asyncio.gather(
                client.post(first[0], json=first[1]), other.post(second[0], json=second[1])
            )
            assert sorted(r.status_code for r in replies) == [202, 403]
            winner, (path, command) = (
                (client, first) if replies[0].status_code == 202 else (other, second)
            )
            assert (await winner.post(path, json=command)).status_code == 202
            assert await stand.scalar("SELECT count(*) FROM llm_operations") == 1
        async with portal_app(disposable_url, **settings) as (stand, client):
            path, command = await check(client)
            refused = await client.post(path, json=command)
            assert refused.status_code == 403 and refused.json() == {
                "error": "errors.guestQuotaExceeded"
            }
            stand.clock.advance(86400)
            path, command = await check(client)
            assert (await client.post(path, json=command)).status_code == 202

    asyncio.run(exercise())


def test_dev1061_c07_only_confirmed_portal_login_replaces_guest(disposable_url):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url, guest_enabled=True) as (stand, client):
            guest = (await start_guest(client)).json()
            token = client.cookies["scg_session"]
            async with stand.browser() as other:
                g2 = (await start_guest(other)).json()
                signed_in = await stand.login(client, stand.double.account())
                owner = signed_in.json()["user"]
                assert signed_in.status_code == 200 and owner != guest["user"]
                attempt = await client.post("/api/auth/guest", json={})
                assert attempt.status_code in (200, 409)
                assert (await client.get("/api/auth/me")).json() == {"user": owner}
                assert (await other.get("/api/auth/me")).json() == g2
            async with stand.browser(scg_session=token) as stale:
                assert (await stale.get("/api/auth/me")).status_code == 401
            assert await stand.scalar("SELECT count(*) FROM profiles") == 3

    asyncio.run(exercise())


@pytest.mark.parametrize("failure", ["start", "state", "code", "timeout", "introspect", "write"])
def test_dev1061_c08_failed_callback_preserves_existing_guest(disposable_url, monkeypatch, failure):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url, guest_enabled=True) as (stand, client):
            guest = (await start_guest(client)).json()
            if failure == "start":

                async def fail_start(*args, **kwargs):
                    raise RuntimeError("controlled attempt failure")

                monkeypatch.setattr(PortalSessions, "begin_attempt", fail_start)
                response = await client.post("/api/auth/start", json={})
                assert response.status_code == 500
                assert response.json() == {"error": "errors.requestFailed"}
                assert not stand.double.calls
                assert not await stand.scalar("SELECT count(*) FROM portal_login_attempts")
                assert (await client.get("/api/auth/me")).json() == guest
                return
            begin = await stand.start(client)
            code, state = stand.double.authorize(
                begin.json()["authorizeUrl"], stand.double.account()
            )
            expected = (401, "errors.portalLoginInvalid")
            if failure == "state":
                state = "s" * 43
            elif failure == "code":
                stand.double.fail_next(
                    EXCHANGE_PATH, status=401, code="backend_session_code_invalid"
                )
            elif failure == "introspect":
                stand.double.fail_next(
                    INTROSPECT_PATH, status=503, retry_after=7, code="backend_session_unavailable"
                )
                expected = (503, "errors.portalUnavailable")
            elif failure == "timeout":

                async def time_out(path):
                    if path == INTROSPECT_PATH:
                        raise httpx.ReadTimeout("controlled deadline")

                stand.double.on_answer = time_out
                expected = (503, "errors.portalUnavailable")
            else:

                async def fail(*args, **kwargs):
                    raise RuntimeError("synthetic transaction failure")

                monkeypatch.setattr(PortalSessions, "open_session", fail)
                expected = (500, "errors.requestFailed")
            response = await client.post("/api/auth/callback", json={"code": code, "state": state})
            assert (response.status_code, response.json()["error"]) == expected
            if failure == "introspect":
                assert response.headers["retry-after"] == "7"
            assert "set-cookie" not in response.headers
            assert (await client.get("/api/auth/me")).json() == guest
            assert await stand.scalar("SELECT count(*) FROM users") == 1
            assert await stand.scalar(SESSIONS) == 0
            if failure != "state":
                calls = stand.double.count(EXCHANGE_PATH)
                replay = await client.post(
                    "/api/auth/callback", json={"code": code, "state": state}
                )
                assert replay.status_code == 401
                assert stand.double.count(EXCHANGE_PATH) == calls

    asyncio.run(exercise())


def test_dev1061_c10_guest_logout_is_idempotent(disposable_url):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url, guest_enabled=True) as (stand, client):
            await start_guest(client)
            token = client.cookies["scg_session"]
            for _ in range(2):
                response = await client.post("/api/auth/logout")
                assert response.status_code == 200 and response.json() == {"ok": True}
                assert any(
                    "scg_session=" in value and "Max-Age=0" in value
                    for value in response.headers.get_list("set-cookie")
                )
            async with stand.browser(scg_session=token) as stale:
                assert (await stale.get("/api/auth/me")).status_code == 401

    asyncio.run(exercise())


def test_dev1061_c10_signed_retry_revokes_only_the_original_guest(disposable_url, monkeypatch):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url, guest_enabled=True) as (stand, client):
            guest = await start_guest(client)
            token = client.cookies["scg_session"]
            selection = {"X-SCG-Logout-Target": guest.headers["X-SCG-Logout-Target"]}

            async def fail(*args, **kwargs):
                raise RuntimeError("controlled rollback")

            with monkeypatch.context() as patch:
                patch.setattr(PortalSessions, "close_guest_session", fail)
                failed = await client.post("/api/auth/logout", headers=selection)
            assert failed.status_code == 503
            assert failed.json() == {"error": "errors.requestFailed"}
            assert "Max-Age=3600" in failed.headers["set-cookie"]
            stand.clock.advance(3599)
            a = (await stand.login(client, stand.double.account())).json()["user"]
            async with stand.browser(scg_session=client.cookies["scg_session"]) as stranger:
                assert (
                    await stranger.post("/api/auth/logout", headers=selection)
                ).status_code == 400
                assert (await stranger.get("/api/auth/me")).json() == {"user": a}
            repeat = await client.post("/api/auth/logout", headers=selection)
            assert repeat.status_code == 200 and repeat.json() == {"ok": True, "checkSession": True}
            assert (await client.get("/api/auth/me")).json() == {"user": a}
            async with stand.browser(scg_session=token) as stale:
                assert (await stale.get("/api/auth/me")).status_code == 401

    asyncio.run(exercise())


def test_dev1061_c11_guest_callback_consumed_once_under_parallel_delivery(disposable_url):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url, guest_enabled=True) as (stand, client):
            await start_guest(client)
            token = client.cookies["scg_session"]
            begin = await stand.start(client)
            code, state = stand.double.authorize(
                begin.json()["authorizeUrl"], stand.double.account()
            )
            results = await asyncio.gather(
                *[
                    client.post("/api/auth/callback", json={"code": code, "state": state})
                    for _ in range(2)
                ]
            )
            assert sorted(value.status_code for value in results) == [200, 401]
            refused = next(value for value in results if value.status_code == 401)
            assert "set-cookie" not in refused.headers
            assert stand.double.count(EXCHANGE_PATH) == stand.double.count(INTROSPECT_PATH) == 1
            async with stand.browser(scg_session=token) as stale:
                assert (await stale.get("/api/auth/me")).status_code == 401

    asyncio.run(exercise())


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_dev1061_c09_guest_mode_does_not_replace_portal_authority(disposable_url, method):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url, guest_enabled=True, workflow_v2=True) as (
            stand,
            client,
        ):
            for reason in ("expired", "revoked", "owner", "consumer", "revision", "unavailable"):
                account = stand.double.account(revision=2)
                signed_in = await stand.login(client, account)
                assert signed_in.status_code == 200
                before = stand.double.count(INTROSPECT_PATH)
                if reason == "expired":
                    stand.clock.advance(DELEGATION_TTL.total_seconds() + 1)
                elif reason == "revoked":
                    stand.double.revoke(account)
                elif reason == "owner":
                    account.user_id = uuid4()
                elif reason == "consumer":
                    stand.double.consumer_id = "foreign-demo"
                elif reason == "revision":
                    stand.double.set_revision(account, 1)
                else:
                    stand.double.fail_next(
                        INTROSPECT_PATH, status=503, code="backend_session_unavailable"
                    )
                response = (
                    await client.get("/api/auth/me")
                    if method == "GET"
                    else await client.post(
                        "/api/v2/projects", json={**CARD, "operationId": str(uuid4())}
                    )
                )
                stand.double.consumer_id = CONSUMER_ID
                if reason in ("expired", "revoked", "owner"):
                    assert response.status_code == 401
                    assert response.json() == {"error": "errors.authRequired"}
                else:
                    assert response.status_code == 503
                    assert response.json() == {"error": "errors.portalUnavailable"}
                assert stand.double.count(INTROSPECT_PATH) == before + (reason != "expired")
                if reason == "unavailable":
                    assert (await client.get("/api/auth/me")).json() == {
                        "user": signed_in.json()["user"]
                    }
            for table in ("guest_sessions", "projects", "llm_operations", "provider_calls"):
                assert await stand.scalar(f"SELECT count(*) FROM {table}") == 0

    asyncio.run(exercise())


@pytest.mark.parametrize("reason", ["logout", "expired", "revoked", "owner", "unavailable"])
@pytest.mark.parametrize("method", ["POST", "GET"])
def test_a12_portal_authority_is_rechecked_for_admitted_operations(disposable_url, reason, method):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(
            disposable_url,
            workflow_v2=True,
            llm_workflow=True,
            openai_model="gpt-5.4-nano",
            llm_input_rate_bound=".000001",
            llm_output_rate_bound=".000002",
        ) as (stand, client):
            account = stand.double.account()
            signed_in = await stand.login(client, account)
            assert signed_in.status_code == 200
            assert stand.double.count(EXCHANGE_PATH) == stand.double.count(INTROSPECT_PATH) == 1
            owner = signed_in.json()["user"]["id"]
            draft = await saved_draft(client, CARD, "Can you add two more pages?")
            url = f"/api/v2/drafts/{draft['id']}/analyses"
            command = {
                "operationId": str(uuid4()),
                "expectedRevision": draft["revision"],
                "locale": "en",
            }
            admitted = await client.post(url, json=command)
            assert admitted.status_code == 202, admitted.text
            assert stand.double.count(INTROSPECT_PATH) == 5
            headers = {}
            if reason == "logout":
                assert (await client.post("/api/auth/logout")).status_code == 200
            elif reason == "expired":
                stand.clock.advance(DELEGATION_TTL.total_seconds() + 1)
            elif reason == "revoked":
                stand.double.revoke(account)
            elif reason == "owner":
                headers = {"X-SCG-Owner": str(uuid4())}
            location = admitted.headers["location"]
            expected = (
                (503, "errors.portalUnavailable")
                if reason == "unavailable"
                else (401, "errors.authRequired")
            )
            if reason == "unavailable":
                stand.double.fail_next(
                    INTROSPECT_PATH, status=503, code="backend_session_unavailable"
                )
            response = (
                await client.post(url, json=command, headers=headers)
                if method == "POST"
                else await client.get(location, headers=headers)
            )
            assert response.status_code == expected[0]
            assert response.json() == {"error": expected[1]}
            assert stand.double.count(INTROSPECT_PATH) == 5 + (reason not in ("logout", "expired"))
            assert await stand.scalar("SELECT count(*) FROM llm_operations") == 1
            assert await stand.scalar("SELECT count(*) FROM provider_calls") == 0
            if reason == "revoked":
                stand.double.restore(account)
            assert (await stand.login(client, account)).json()["user"]["id"] == owner
            assert stand.double.count(EXCHANGE_PATH) == 2
            count = stand.double.count(INTROSPECT_PATH)
            replay = await client.post(url, json=command)
            assert stand.double.count(INTROSPECT_PATH) == count + 1
            assert replay.status_code == 202 and replay.json() == admitted.json()

    asyncio.run(exercise())


def authorize_params(response: httpx.Response) -> dict[str, str]:
    url = urlsplit(response.json()["authorizeUrl"])
    assert (url.scheme, url.netloc, url.path) == ("https", "portal.test", "/ru/backend/authorize")
    pairs = parse_qsl(url.query, keep_blank_values=True, strict_parsing=True)
    assert len(pairs) == 4, pairs
    params = dict(pairs)
    assert set(params) == {"consumer_id", "state", "code_challenge", "code_challenge_method"}
    assert params["consumer_id"] == CONSUMER_ID
    assert params["code_challenge_method"] == "S256"
    assert OPAQUE.fullmatch(params["state"])
    assert OPAQUE.fullmatch(params["code_challenge"])
    return params


@pytest.fixture
def sdk_calls(monkeypatch):
    calls = []
    begin = sdk.PortalClient.begin
    exchange = sdk.PortalClient.exchange

    def observe_begin(client):
        calls.append("begin")
        return begin(client)

    async def observe_exchange(client, code, code_verifier):
        calls.append("exchange")
        return await exchange(client, code, code_verifier)

    monkeypatch.setattr(sdk.PortalClient, "begin", observe_begin)
    monkeypatch.setattr(sdk.PortalClient, "exchange", observe_exchange)
    return calls


@pytest.mark.parametrize("llm_workflow", [False, True])
@pytest.mark.parametrize("previous", ["0011_password_recovery", "0012_portal_sessions"])
def test_configured_portal_refuses_the_previous_schema_at_startup(
    disposable_url, llm_workflow, previous
):
    prepare_alembic(disposable_url, target=previous)

    async def exercise():
        with pytest.raises(SchemaCompatibilityError):
            async with portal_app(disposable_url, workflow_v2=True, llm_workflow=llm_workflow):
                pytest.fail("Started the Portal API without the Portal tables")

    asyncio.run(exercise())


def test_application_shutdown_awaits_the_sdk_transport(disposable_url, monkeypatch):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        clock = Clock()
        double = PortalDouble(clock)
        closing, release_close = asyncio.Event(), asyncio.Event()
        closed = []

        class Transport(httpx.MockTransport):
            async def aclose(self):
                closing.set()
                await release_close.wait()
                closed.append(self)

        transport = Transport(double.handle)
        monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **options: transport)
        sdk_close = sdk.PortalClient.aclose
        clients = []

        async def observe(client):
            clients.append(client)
            await sdk_close(client)

        monkeypatch.setattr(sdk.PortalClient, "aclose", observe)
        app = create_app(portal_settings(disposable_url), clock=clock)
        lifespan = app.router.lifespan_context(app)
        await lifespan.__aenter__()
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app), base_url="http://test"
            ) as browser:
                await sign_in(browser, double, double.account())
                assert (await browser.get("/api/auth/me")).status_code == 200
        finally:
            async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
                shutdown = tasks.create_task(lifespan.__aexit__(None, None, None))
                await closing.wait()
                try:
                    assert not shutdown.done()
                    assert len(clients) == 1
                finally:
                    release_close.set()
        assert closed == [transport]
        assert double.paths() == [EXCHANGE_PATH, INTROSPECT_PATH, INTROSPECT_PATH]

    asyncio.run(exercise())


def test_start_binds_one_browser_attempt_and_returns_the_authorize_page(disposable_url):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url) as (stand, client):
            response = await stand.start(client)
            assert set(response.json()) == {"authorizeUrl"}
            assert response.headers["cache-control"] == "no-store"
            assert response.headers["referrer-policy"] == "no-referrer"
            assert (
                f"scg_browser={client.cookies['scg_browser']}; HttpOnly; Path=/; SameSite=lax"
            ) in response.headers.get_list("set-cookie")
            params = authorize_params(response)
            assert stand.double.calls == []
            attempt = await stand.one("SELECT * FROM portal_login_attempts")
            assert (
                f"scg_login_attempt={attempt['id'].hex}; HttpOnly; "
                "Path=/api/auth/logout; SameSite=strict"
            ) in response.headers.get_list("set-cookie")
            assert attempt["browser_key_hash"] == stand.browser_hash(client)
            assert attempt["state_hash"] == digest(params["state"])
            assert attempt["code_challenge"] == params["code_challenge"]
            assert VERIFIER.fullmatch(attempt["code_verifier"])
            assert pkce_challenge(attempt["code_verifier"]) == params["code_challenge"]
            assert attempt["return_to"] == "/"
            assert attempt["created_at"] == START
            assert attempt["expires_at"] == START + ATTEMPT_TTL
            assert attempt["consumed_at"] is None and attempt["cancelled_at"] is None
            assert (
                await stand.scalar(
                    "SELECT count(*) FROM portal_login_attempts WHERE state_hash = :raw",
                    {"raw": params["state"]},
                )
                == 0
            )
            assert attempt["code_verifier"] not in response.text
            assert SERVICE_KEY not in response.text

    asyncio.run(exercise())


def test_start_keeps_only_a_local_return_to_and_refuses_client_parameters(
    disposable_url, sdk_calls
):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url) as (stand, client):
            for body in (
                {"callbackUrl": "https://evil.test/portal-session/callback"},
                {"returnTo": "/", "redirectUri": "https://evil.test"},
                {"returnTo": "/", "state": "s" * 43},
                {"consumerId": "other-consumer"},
            ):
                response = await client.post("/api/auth/start", json=body)
                assert response.status_code == 400, body
                assert response.json() == {"error": "errors.requestBodyInvalid"}
                assert response.headers["cache-control"] == "no-store"
                assert "set-cookie" not in response.headers
            for raw in ("[]", '"text"', "null", "{", "1"):
                response = await client.post(
                    "/api/auth/start", content=raw, headers={"content-type": "application/json"}
                )
                assert response.status_code == 400, raw
                assert response.json() == {"error": "errors.requestBodyInvalid"}
                assert response.headers["cache-control"] == "no-store"
            assert sdk_calls == []
            assert await stand.scalar("SELECT count(*) FROM portal_login_attempts") == 0
            assert await stand.scalar(SESSIONS) == 0

            foreign = await client.post(
                "/api/auth/start",
                content="{",
                headers={"origin": "https://evil.test", "content-type": "application/json"},
            )
            assert foreign.status_code == 403
            assert foreign.json() == {"error": "errors.requestFailed"}
            assert foreign.headers["cache-control"] == "no-store"
            assert "set-cookie" not in foreign.headers
            assert sdk_calls == []
            assert await stand.scalar("SELECT count(*) FROM portal_login_attempts") == 0
            assert await stand.scalar(SESSIONS) == 0

            for value, expected in (
                ("/projects/1", "/projects/1"),
                ("/", "/"),
                ("https://evil.test/steal", "/"),
                ("//evil.test/steal", "/"),
                ("/back\\slash", "/"),
                ("/line\nbreak", "/"),
                ("/hash#fragment", "/"),
                ("/drafts?%74oken=secret", "/"),
                ("/drafts?draftPage=2&token=secret", "/"),
                ("/" + "x" * 512, "/"),
                (42, "/"),
                (None, "/"),
            ):
                await stand.start(client, {"returnTo": value})
                attempt = await stand.one(
                    f"SELECT return_to FROM portal_login_attempts WHERE {PENDING_WHERE}"
                )
                assert attempt["return_to"] == expected, value
            assert await stand.scalar("SELECT count(*) FROM portal_login_attempts") == 12
            assert sdk_calls == ["begin"] * 12

            account = stand.double.account()
            started = await stand.start(client, {"returnTo": "https://evil.test/steal"})
            code, state = stand.double.authorize(started.json()["authorizeUrl"], account)
            callback = await client.post("/api/auth/callback", json={"code": code, "state": state})
            assert callback.status_code == 200
            assert callback.json()["returnTo"] == "/"

            resumed = await stand.login(client, account, "/drafts?draftPage=2")
            assert resumed.json()["returnTo"] == "/drafts?draftPage=2"
            assert sdk_calls[12:] == ["begin", "exchange", "begin", "exchange"]
            assert await stand.scalar(PENDING) == 0

    asyncio.run(exercise())


def test_start_moves_a_foreign_entry_host_to_the_callback_origin(disposable_url):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(
            disposable_url,
            allowed_origins=("http://127.0.0.1:3000", "http://localhost:3000"),
            portal_callback_url="http://localhost:3000/portal-session/callback",
        ) as (stand, client):
            account = stand.double.account()
            moved = await client.post(
                "http://127.0.0.1:3000/api/auth/start",
                json={"returnTo": "/projects/1"},
                headers={"origin": "http://127.0.0.1:3000"},
            )
            # No attempt exists yet: the state could never match the callback host's cookie.
            assert moved.status_code == 200, moved.text
            assert moved.json() == {
                "startUrl": "http://localhost:3000/login?returnTo=%2Fprojects%2F1"
            }
            assert moved.headers["cache-control"] == "no-store"
            assert await stand.scalar("SELECT count(*) FROM portal_login_attempts") == 0
            assert stand.double.calls == []

            started = await client.post(
                "http://localhost:3000/api/auth/start",
                json={"returnTo": "/projects/1"},
                headers={"origin": "http://localhost:3000"},
            )
            assert set(started.json()) == {"authorizeUrl"}

            code, state = stand.double.authorize(started.json()["authorizeUrl"], account)
            entered = await client.post(
                "http://localhost:3000/api/auth/callback",
                json={"code": code, "state": state},
                headers={"origin": "http://localhost:3000"},
            )
            assert entered.status_code == 200, entered.text
            assert entered.json()["returnTo"] == "/projects/1"
            assert stand.double.count(EXCHANGE_PATH) == 1
            # One jar, two hosts: the attempt belongs to the cookie the callback host sent.
            sent = entered.request.headers["cookie"]
            browser = next(
                part.split("=", 1)[1]
                for part in sent.split("; ")
                if part.startswith("scg_browser=")
            )
            attempt = await stand.one("SELECT * FROM portal_login_attempts")
            assert attempt["browser_key_hash"] == digest(browser)
            assert attempt["return_to"] == "/projects/1"

    asyncio.run(exercise())


def test_callback_opens_a_server_session_after_exchange_and_introspection(disposable_url):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url) as (stand, client):
            account = stand.double.account()
            started = await stand.start(client, {"returnTo": "/projects/1"})
            params = authorize_params(started)
            code, state = stand.double.authorize(started.json()["authorizeUrl"], account)
            response = await client.post("/api/auth/callback", json={"code": code, "state": state})
            assert response.status_code == 200, response.text
            assert set(response.json()) == {"user", "returnTo"}
            assert set(response.json()["user"]) == {"id"}
            assert response.json()["returnTo"] == "/projects/1"
            assert response.headers["cache-control"] == "no-store"
            owner = UUID(response.json()["user"]["id"])
            token = client.cookies["scg_session"]
            assert OPAQUE.fullmatch(token)
            cookie = response.headers["set-cookie"]
            assert f"scg_session={token}" in cookie
            for part in ("Path=/", "HttpOnly", "SameSite=lax", "Max-Age=1800", "Expires="):
                assert part in cookie
            assert "Secure" not in cookie
            assert SERVICE_KEY not in response.text
            assert all(issued not in response.text for issued in stand.double.tokens)

            assert stand.double.paths() == [EXCHANGE_PATH, INTROSPECT_PATH]
            stand.double.assert_server_side()
            exchange, introspection = stand.double.calls
            attempt = await stand.one("SELECT * FROM portal_login_attempts")
            assert set(exchange.body) == {"code", "code_verifier"}
            assert exchange.body == {"code": code, "code_verifier": attempt["code_verifier"]}
            assert introspection.body == {"access_token": next(iter(stand.double.tokens))}

            session = await stand.one("SELECT * FROM portal_sessions")
            assert session["session_hash"] == digest(token)
            assert session["portal_token"] == next(iter(stand.double.tokens))
            assert session["user_id"] == owner
            assert session["portal_user_id"] == account.user_id
            assert (session["consumer_id"], session["tenant_id"], session["region"]) == (
                CONSUMER_ID,
                TENANT_ID,
                REGION,
            )
            assert session["created_at"] == START
            assert session["expires_at"] == START + DELEGATION_TTL
            assert (
                await stand.scalar(
                    "SELECT count(*) FROM portal_sessions WHERE session_hash = :raw", {"raw": token}
                )
                == 0
            )
            user = await stand.one("SELECT * FROM users")
            assert user["id"] == owner
            assert (user["portal_tenant_id"], user["portal_region"]) == (TENANT_ID, REGION)
            assert user["portal_user_id"] == account.user_id
            assert user["email"] is None and user["password_hash"] is None
            assert await stand.scalar("SELECT count(*) FROM profiles") == 1
            assert await stand.scalar("SELECT count(*) FROM profile_preferences") == 1
            assert await stand.scalar("SELECT count(*) FROM profile_revisions") == 1
            assert (
                await stand.scalar(
                    "SELECT max_revision FROM portal_policy_revisions "
                    "WHERE consumer_id = :consumer AND user_id = :owner",
                    {"consumer": CONSUMER_ID, "owner": owner},
                )
                == 1
            )
            assert attempt["consumed_at"] == START and attempt["cancelled_at"] is None
            assert await stand.scalar(PENDING) == 0
            assert params["state"] not in str(attempt)

            me = await client.get("/api/auth/me")
            assert me.status_code == 200
            assert me.json() == {"user": {"id": str(owner)}}
            target = me.headers["X-SCG-Logout-Target"]
            assert target == response.headers["X-SCG-Logout-Target"]
            assert token not in target and digest(token) not in target
            assert me.headers["cache-control"] == "no-store"
            projects = await client.get("/api/projects")
            assert projects.status_code == 200
            assert projects.json() == {"projects": []}
            assert stand.double.paths() == [
                EXCHANGE_PATH,
                INTROSPECT_PATH,
                INTROSPECT_PATH,
                INTROSPECT_PATH,
            ]
            stand.double.assert_server_side()

            async with stand.browser(
                scg_session="eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJvbGQifQ.synthetic-signature"
            ) as legacy:
                refused = await legacy.get("/api/auth/me")
                assert refused.status_code == 401
                assert refused.json() == {"error": "errors.authRequired"}
                assert refused.headers["cache-control"] == "no-store"
                assert "set-cookie" not in refused.headers
            assert stand.double.count(INTROSPECT_PATH) == 3

    asyncio.run(exercise())


@pytest.mark.parametrize("failure", ["observe", "open_session"])
def test_failed_repeat_login_preserves_policy_and_previous_session(
    disposable_url, monkeypatch, failure
):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url, workflow_v2=True) as (stand, client):
            account = stand.double.account()
            signed_in = await stand.login(client, account)
            owner = UUID(signed_in.json()["user"]["id"])
            token = client.cookies["scg_session"]
            activity = await stand.one("SELECT * FROM product_sessions")
            reached, release = asyncio.Event(), asyncio.Event()

            async def delay_first_answer(path):
                if path == INTROSPECT_PATH:
                    stand.double.on_answer = None
                    reached.set()
                    await release.wait()

            stand.double.on_answer = delay_first_answer
            delayed = asyncio.create_task(client.get("/api/v2/projects"))
            await asyncio.wait_for(reached.wait(), timeout=2)
            stand.double.set_revision(account, 12)
            observe, open_session = Profiles.observe, PortalSessions.open_session

            async def fail_activity(self, user_id):
                await observe(self, user_id)
                raise RuntimeError("synthetic activity failure")

            async def fail_replacement(self, **kwargs):
                await open_session(self, **kwargs)
                # Trigger a real database constraint failure after replacing the old row.
                await open_session(self, **kwargs)

            if failure == "observe":
                monkeypatch.setattr(Profiles, "observe", fail_activity)
            else:
                monkeypatch.setattr(PortalSessions, "open_session", fail_replacement)
            try:
                failed = await stand.login(client, account)
            finally:
                release.set()
            stale = await delayed
            assert failed.status_code == 500
            assert "set-cookie" not in failed.headers
            assert await stand.scalar(FLOOR_OF, {"owner": owner}) == 12
            assert stale.status_code == 503
            assert await stand.one("SELECT * FROM product_sessions") == activity
            assert await stand.scalar(SESSIONS) == 1
            assert client.cookies["scg_session"] == token
            assert (await client.get("/api/auth/me")).status_code == 200

    asyncio.run(exercise())


def test_failed_activity_write_preserves_previous_session(disposable_url, monkeypatch):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url) as (stand, client):
            alice = stand.double.account()
            assert (await stand.login(client, alice)).status_code == 200
            previous = await stand.login(client, stand.double.account())
            assert previous.status_code == 200
            observe = Profiles.observe

            async def fail_after_observation(self, owner):
                await observe(self, owner)
                raise RuntimeError("synthetic activity write failure")

            monkeypatch.setattr(Profiles, "observe", fail_after_observation)
            failed = await stand.login(client, alice)
            assert stand.double.paths()[-2:] == [EXCHANGE_PATH, INTROSPECT_PATH]
            assert failed.status_code == 500
            assert failed.json() == {"error": "errors.requestFailed"}
            assert "set-cookie" not in failed.headers
            assert await stand.scalar(PENDING) == 0
            assert await stand.scalar(SESSIONS) == 1
            me = await client.get("/api/auth/me")
            assert me.status_code == 200
            assert me.json()["user"] == previous.json()["user"]

    asyncio.run(exercise())


@pytest.mark.parametrize("returning", [False, True])
def test_expiry_during_profile_write_preserves_only_existing_policy(
    disposable_url, monkeypatch, returning
):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url) as (stand, client):
            previous_account = stand.double.account()
            entered = await stand.login(client, previous_account)
            assert entered.status_code == 200
            previous_owner = UUID(entered.json()["user"]["id"])
            account = previous_account if returning else stand.double.account()
            stand.double.set_revision(account, 12)
            tables = (
                "users",
                "profiles",
                "profile_preferences",
                "profile_revisions",
                "activity_events",
            )
            before = {
                table: await stand.scalar(f"SELECT count(*) FROM {table}") for table in tables
            }
            activity = await stand.one("SELECT * FROM product_sessions")
            assert activity is not None

            method = "observe" if returning else "create"
            write = getattr(Profiles, method)

            async def write_then_expire(self, owner):
                result = await write(self, owner)
                stand.clock.advance(0.15)
                return result

            async def shorten_grant(path):
                if path == INTROSPECT_PATH:
                    token = stand.double.calls[-1].body["access_token"]
                    stand.double.tokens[token].expires_at = START + timedelta(milliseconds=100)
                    stand.double.on_request = None

            monkeypatch.setattr(Profiles, method, write_then_expire)
            stand.double.on_request = shorten_grant
            started = await stand.start(client)
            code, state = stand.double.authorize(started.json()["authorizeUrl"], account)
            body = {"code": code, "state": state}
            late = await client.post("/api/auth/callback", json=body)
            assert late.status_code == 401
            assert late.json() == {"error": "errors.portalLoginInvalid"}
            assert "set-cookie" not in late.headers
            assert await stand.scalar(PENDING) == 0
            assert stand.double.paths()[-2:] == [EXCHANGE_PATH, INTROSPECT_PATH]
            calls = len(stand.double.calls)
            assert (await client.post("/api/auth/callback", json=body)).status_code == 401
            assert len(stand.double.calls) == calls
            assert await stand.scalar(SESSIONS) == 1
            assert await stand.scalar("SELECT count(*) FROM portal_policy_revisions") == 1
            assert await stand.scalar(FLOOR_OF, {"owner": previous_owner}) == (
                12 if returning else 1
            )
            for table, count in before.items():
                assert await stand.scalar(f"SELECT count(*) FROM {table}") == count, table
            assert await stand.one("SELECT * FROM product_sessions") == activity
            me = await client.get("/api/auth/me")
            assert me.status_code == 200
            assert me.json()["user"] == entered.json()["user"]

    asyncio.run(exercise())


def test_callback_refuses_wrong_state_replay_foreign_browser_and_races(disposable_url, sdk_calls):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url) as (stand, client):
            account = stand.double.account()
            started = await stand.start(client)
            code, state = stand.double.authorize(started.json()["authorizeUrl"], account)
            assert sdk_calls == ["begin"]

            for body in (
                {},
                {"code": code},
                {"state": state},
                {"code": 1, "state": state},
                {"code": code, "state": state, "extra": 1},
            ):
                response = await client.post("/api/auth/callback", json=body)
                assert response.status_code == 400, body
                assert response.json() == {"error": "errors.requestBodyInvalid"}
                assert response.headers["cache-control"] == "no-store"
                assert "set-cookie" not in response.headers
            assert sdk_calls == ["begin"]
            assert await stand.scalar("SELECT count(*) FROM portal_login_attempts") == 1
            assert await stand.scalar(PENDING) == 1
            assert await stand.scalar(SESSIONS) == 0

            for path in ("/api/auth/callback", "/api/auth/logout"):
                foreign = await client.post(
                    path,
                    content="{",
                    headers={"origin": "https://evil.test", "content-type": "application/json"},
                )
                assert foreign.status_code == 403
                assert foreign.json() == {"error": "errors.requestFailed"}
                assert foreign.headers["cache-control"] == "no-store"
                assert "set-cookie" not in foreign.headers
            assert sdk_calls == ["begin"]
            assert await stand.scalar("SELECT count(*) FROM portal_login_attempts") == 1
            assert await stand.scalar(PENDING) == 1
            assert await stand.scalar(SESSIONS) == 0

            for value in ("x" * 42, "x" * 44, "not base64url!"):
                response = await client.post(
                    "/api/auth/callback", json={"code": value, "state": "s" * 43}
                )
                assert response.status_code == 401, value
                assert response.json() == {"error": "errors.portalLoginInvalid"}
            assert stand.double.calls == []
            assert await stand.scalar(PENDING) == 1

            wrong = await client.post("/api/auth/callback", json={"code": code, "state": "s" * 43})
            assert wrong.status_code == 401
            assert wrong.json() == {"error": "errors.portalLoginInvalid"}
            assert wrong.headers["cache-control"] == "no-store"
            assert "set-cookie" not in wrong.headers
            assert stand.double.calls == []
            assert await stand.scalar(PENDING) == 1

            async with stand.browser() as stranger:
                stolen = await stranger.post(
                    "/api/auth/callback", json={"code": code, "state": state}
                )
                assert stolen.status_code == 401
                assert stand.double.calls == []
                assert await stand.scalar(PENDING) == 1

            first = await client.post("/api/auth/callback", json={"code": code, "state": state})
            assert first.status_code == 200
            assert sdk_calls == ["begin", "exchange"]
            assert stand.double.paths() == [EXCHANGE_PATH, INTROSPECT_PATH]
            replay = await client.post("/api/auth/callback", json={"code": code, "state": state})
            assert replay.status_code == 401
            assert stand.double.paths() == [EXCHANGE_PATH, INTROSPECT_PATH]
            assert await stand.scalar(SESSIONS) == 1

            first_tab = await stand.start(client)
            code_a, state_a = stand.double.authorize(first_tab.json()["authorizeUrl"], account)
            second_tab = await stand.start(client)
            code_b, state_b = stand.double.authorize(second_tab.json()["authorizeUrl"], account)
            assert (
                await stand.scalar(
                    "SELECT count(*) FROM portal_login_attempts WHERE cancelled_at IS NOT NULL"
                )
                == 1
            )
            stale = await client.post("/api/auth/callback", json={"code": code_a, "state": state_a})
            assert stale.status_code == 401
            assert stand.double.count(EXCHANGE_PATH) == 1
            fresh = await client.post("/api/auth/callback", json={"code": code_b, "state": state_b})
            assert fresh.status_code == 200
            assert stand.double.count(EXCHANGE_PATH) == 2
            assert await stand.scalar(SESSIONS) == 1

            racing = await stand.start(client)
            code_r, state_r = stand.double.authorize(racing.json()["authorizeUrl"], account)
            outcomes = await asyncio.gather(
                client.post("/api/auth/callback", json={"code": code_r, "state": state_r}),
                client.post("/api/auth/callback", json={"code": code_r, "state": state_r}),
            )
            assert sorted(response.status_code for response in outcomes) == [200, 401]
            assert stand.double.count(EXCHANGE_PATH) == 3
            assert await stand.scalar(SESSIONS) == 1

            expired_start = await stand.start(client)
            code_x, state_x = stand.double.authorize(expired_start.json()["authorizeUrl"], account)
            stand.clock.advance(ATTEMPT_TTL.total_seconds() + 1)
            expired = await client.post(
                "/api/auth/callback", json={"code": code_x, "state": state_x}
            )
            assert expired.status_code == 401
            assert stand.double.count(EXCHANGE_PATH) == 3

            late_start = await stand.start(client)
            code_l, state_l = stand.double.authorize(late_start.json()["authorizeUrl"], account)
            stand.clock.advance(CODE_TTL.total_seconds() + 1)
            late = await client.post("/api/auth/callback", json={"code": code_l, "state": state_l})
            assert late.status_code == 401
            assert late.json() == {"error": "errors.portalLoginInvalid"}
            assert stand.double.count(EXCHANGE_PATH) == 4
            assert (
                await stand.scalar(
                    "SELECT count(*) FROM portal_login_attempts "
                    "WHERE consumed_at IS NOT NULL AND state_hash = :state",
                    {"state": digest(state_l)},
                )
                == 1
            )
            stand.double.assert_server_side()

    asyncio.run(exercise())


def test_attempt_is_spent_and_committed_before_the_portal_call(disposable_url):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url) as (stand, client):
            account = stand.double.account()
            started = await stand.start(client)
            code, state = stand.double.authorize(started.json()["authorizeUrl"], account)

            async def snapshot():
                return {
                    "pending": await stand.scalar(PENDING),
                    "consumed": await stand.scalar(
                        "SELECT count(*) FROM portal_login_attempts WHERE consumed_at IS NOT NULL"
                    ),
                    "users": await stand.scalar("SELECT count(*) FROM users"),
                    "sessions": await stand.scalar(SESSIONS),
                    "open": await stand.scalar(OPEN_TRANSACTIONS),
                }

            observed = {}

            async def before(path):
                observed[path] = await snapshot()

            async def after(path):
                observed[path + " after"] = await snapshot()

            stand.double.on_request, stand.double.on_answer = before, after
            response = await client.post("/api/auth/callback", json={"code": code, "state": state})
            assert response.status_code == 200, response.text
            spent = {"pending": 0, "consumed": 1, "users": 0, "sessions": 0, "open": 0}
            assert observed[EXCHANGE_PATH] == spent
            assert observed[INTROSPECT_PATH] == spent
            assert observed[INTROSPECT_PATH + " after"]["users"] == 0
            assert observed[INTROSPECT_PATH + " after"]["sessions"] == 0
            assert await stand.scalar("SELECT count(*) FROM users") == 1
            assert await stand.scalar(SESSIONS) == 1

    asyncio.run(exercise())


def test_callback_fails_closed_on_every_portal_refusal(disposable_url, monkeypatch):
    prepare_alembic(disposable_url, target="head")
    sdk_exchanges = []
    sdk_exchange = sdk.PortalClient.exchange

    async def observe(client, code, code_verifier):
        sdk_exchanges.append(code)
        return await sdk_exchange(client, code, code_verifier)

    monkeypatch.setattr(sdk.PortalClient, "exchange", observe)

    async def exercise():
        async with portal_app(disposable_url) as (stand, client):
            account = stand.double.account()
            other = stand.double.account()

            async def attempt():
                started = await stand.start(client)
                return stand.double.authorize(started.json()["authorizeUrl"], account)

            async def callback(code, state):
                return await client.post("/api/auth/callback", json={"code": code, "state": state})

            def exchange_payload(**overrides):
                return {
                    "schema_version": 2,
                    "access_token": "synthetic-token-" + "t" * 43,
                    "token_type": "Bearer",
                    "consumer_id": CONSUMER_ID,
                    "consumer_policy_revision": account.revision,
                    "tenant_id": TENANT_ID,
                    "region": REGION,
                    "user_id": str(account.user_id),
                    "expires_at": (START + DELEGATION_TTL).isoformat(),
                    **overrides,
                }

            def introspection_payload(**overrides):
                return {
                    "schema_version": 2,
                    "consumer_id": CONSUMER_ID,
                    "consumer_policy_revision": account.revision,
                    "tenant_id": TENANT_ID,
                    "region": REGION,
                    "user_id": str(account.user_id),
                    "valid_until": (START + DELEGATION_TTL).isoformat(),
                    **overrides,
                }

            refusals = (
                (
                    {"status": 401, "code": "backend_session_code_invalid"},
                    401,
                    "errors.portalLoginInvalid",
                    None,
                ),
                (
                    {"status": 401, "code": "backend_delegation_expired"},
                    401,
                    "errors.portalLoginInvalid",
                    None,
                ),
                (
                    {"status": 401, "code": "backend_parent_authority_invalid"},
                    401,
                    "errors.portalLoginInvalid",
                    None,
                ),
                (
                    {"status": 401, "code": "service_unauthorized"},
                    503,
                    "errors.portalUnavailable",
                    None,
                ),
                (
                    {"status": 403, "code": "browser_access_forbidden"},
                    503,
                    "errors.portalUnavailable",
                    None,
                ),
                (
                    {"status": 422, "code": "backend_session_request_invalid"},
                    503,
                    "errors.portalUnavailable",
                    None,
                ),
                (
                    {"status": 429, "code": "backend_session_rate_limited", "retry_after": 7},
                    503,
                    "errors.portalUnavailable",
                    "7",
                ),
                (
                    {"status": 503, "code": "backend_session_unavailable"},
                    503,
                    "errors.portalUnavailable",
                    None,
                ),
            )
            for fault, status, error, retry_after in refusals:
                stand.double.fail_next(EXCHANGE_PATH, **fault)
                code, state = await attempt()
                response = await callback(code, state)
                assert response.status_code == status, response.text
                assert response.json() == {"error": error}
                assert response.headers["cache-control"] == "no-store"
                assert response.headers.get("retry-after") == retry_after
                assert "set-cookie" not in response.headers
                assert SERVICE_KEY not in response.text
                assert await stand.scalar(SESSIONS) == 0
                assert await stand.scalar("SELECT count(*) FROM users") == 0
                assert await stand.scalar(PENDING) == 0

            for payload in (
                exchange_payload(extra="unexpected"),
                exchange_payload(schema_version=1),
                exchange_payload(token_type="MAC"),
                exchange_payload(expires_at="2026-12-21 12:30:00"),
                exchange_payload(user_id="not-a-uuid"),
            ):
                stand.double.fail_next(EXCHANGE_PATH, payload=payload)
                code, state = await attempt()
                response = await callback(code, state)
                assert response.status_code == 503, payload
                assert response.json() == {"error": "errors.portalUnavailable"}
                assert await stand.scalar("SELECT count(*) FROM users") == 0
                assert await stand.scalar(SESSIONS) == 0

            stand.double.set_revision(account, 5)
            for payload in (
                introspection_payload(user_id=str(other.user_id)),
                introspection_payload(consumer_policy_revision=2),
            ):
                stand.double.fail_next(INTROSPECT_PATH, payload=payload)
                code, state = await attempt()
                response = await callback(code, state)
                assert response.status_code == 503, payload
                assert response.json() == {"error": "errors.portalUnavailable"}
                assert await stand.scalar("SELECT count(*) FROM users") == 0
                assert await stand.scalar(SESSIONS) == 0

            exchanges = stand.double.count(EXCHANGE_PATH)
            sdk_exchanges.clear()
            tokens = len(stand.double.tokens)
            stand.double.fail_next(
                EXCHANGE_PATH, error=httpx.ReadTimeout("lost response"), after_effects=True
            )
            code, state = await attempt()
            lost = await callback(code, state)
            assert lost.status_code == 503
            assert lost.json() == {"error": "errors.portalUnavailable"}
            assert stand.double.count(EXCHANGE_PATH) == exchanges + 1
            assert len(stand.double.tokens) == tokens + 1
            retry = await callback(code, state)
            assert retry.status_code == 401
            assert retry.json() == {"error": "errors.portalLoginInvalid"}
            assert stand.double.count(EXCHANGE_PATH) == exchanges + 1
            assert sdk_exchanges == [code]
            assert await stand.scalar("SELECT count(*) FROM users") == 0
            assert await stand.scalar(SESSIONS) == 0

            await stand.execute(
                "CREATE FUNCTION reject_profile() RETURNS trigger LANGUAGE plpgsql AS $$ "
                "BEGIN RAISE EXCEPTION 'profile_rejected'; END $$"
            )
            await stand.execute(
                "CREATE TRIGGER reject_profile BEFORE INSERT ON profiles FOR EACH ROW "
                "EXECUTE FUNCTION reject_profile()"
            )
            code, state = await attempt()
            rejected = await callback(code, state)
            assert rejected.status_code == 500
            assert rejected.json() == {"error": "errors.requestFailed"}
            assert "set-cookie" not in rejected.headers
            assert await stand.scalar("SELECT count(*) FROM users") == 0
            assert await stand.scalar("SELECT count(*) FROM profiles") == 0
            assert await stand.scalar(SESSIONS) == 0
            await stand.execute("DROP TRIGGER reject_profile ON profiles")

            recovered = await stand.login(client, account)
            assert recovered.status_code == 200, recovered.text
            owner = UUID(recovered.json()["user"]["id"])
            assert await stand.scalar("SELECT count(*) FROM users") == 1
            assert await stand.scalar(SESSIONS) == 1

            await stand.execute(
                "UPDATE portal_policy_revisions SET max_revision = 9 WHERE user_id = :owner",
                {"owner": owner},
            )
            rollback = await stand.login(client, account)
            assert rollback.status_code == 503
            assert rollback.json() == {"error": "errors.portalUnavailable"}
            assert await stand.scalar(SESSIONS) == 1
            assert await stand.scalar(FLOOR_OF, {"owner": owner}) == 9
            stand.double.assert_server_side()

    asyncio.run(exercise())


def test_every_protected_request_introspects_and_isolates_owners(disposable_url):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url) as (stand, client):
            alice, bob = stand.double.account(), stand.double.account()
            first = await stand.login(client, alice)
            assert first.status_code == 200, first.text
            owner_a = UUID(first.json()["user"]["id"])
            async with stand.browser() as other:
                second = await stand.login(other, bob)
                assert second.status_code == 200, second.text
                owner_b = UUID(second.json()["user"]["id"])
                assert owner_b != owner_a
                stale = await other.post(
                    "/api/projects", json=CARD, headers={"X-SCG-Owner": str(owner_a)}
                )
                assert stale.status_code == 401
                assert await stand.scalar("SELECT count(*) FROM projects") == 0
                assert (await other.get("/api/auth/me")).status_code == 200

                # Legacy project writes are closed at head, so the owned row is seeded directly.
                project = await stand.insert(
                    "INSERT INTO projects(user_id,name,client,industry,scope,start_date,"
                    "pricing_model,currency,hourly_rate,created_at,updated_at) VALUES "
                    "(:owner,'A project','Owner','Development','Five pages','2026-10-10',"
                    "'hourly','EUR',100.20,now(),now()) RETURNING id",
                    {"owner": owner_a},
                )
                before = stand.double.count(INTROSPECT_PATH)
                for _ in range(3):
                    assert (await client.get(f"/api/projects/{project}")).status_code == 200
                assert stand.double.count(INTROSPECT_PATH) == before + 3
                listed = (await client.get("/api/projects")).json()["projects"]
                assert [entry["id"] for entry in listed] == [str(project)]

                assert (await other.get(f"/api/projects/{project}")).status_code == 404
                assert (await other.get("/api/projects")).json() == {"projects": []}
                assert await stand.scalar("SELECT count(*) FROM projects") == 1

                again = await stand.login(client, alice)
                assert again.json()["user"]["id"] == str(owner_a)
                assert await stand.scalar("SELECT count(*) FROM users") == 2
                assert await stand.scalar("SELECT count(*) FROM profiles") == 2
                assert await stand.scalar(SESSIONS) == 2

                foreign = {
                    "schema_version": 2,
                    "consumer_id": CONSUMER_ID,
                    "consumer_policy_revision": 1,
                    "tenant_id": TENANT_ID,
                    "region": REGION,
                    "user_id": str(bob.user_id),
                    "valid_until": (START + DELEGATION_TTL).isoformat(),
                }
                stand.double.fail_next(INTROSPECT_PATH, payload=foreign)
                refused = await client.get("/api/auth/me")
                assert refused.status_code == 401
                assert refused.json() == {"error": "errors.authRequired"}
                assert await stand.scalar(SESSIONS_OF, {"owner": owner_a}) == 0
                assert await stand.scalar(FLOOR_OF, {"owner": owner_a}) == 1

                assert (await stand.login(client, alice)).status_code == 200
                assert await stand.scalar(SESSIONS_OF, {"owner": owner_a}) == 1
                stand.double.revoke(alice)
                revoked = await client.get("/api/auth/me")
                assert revoked.status_code == 401
                assert revoked.json() == {"error": "errors.authRequired"}
                assert await stand.scalar(SESSIONS_OF, {"owner": owner_a}) == 0
                assert (await other.get("/api/auth/me")).status_code == 200

                stand.double.restore(alice)
                relogin = await stand.login(client, alice)
                assert relogin.status_code == 200, relogin.text
                assert relogin.json()["user"]["id"] == str(owner_a)
                assert await stand.scalar("SELECT count(*) FROM users") == 2
                stand.double.assert_server_side()

    asyncio.run(exercise())


def test_concurrent_introspection_failures_keep_their_own_retry_after(disposable_url):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with (
            portal_app(disposable_url) as (stand, alice),
            stand.browser() as bob,
        ):
            assert (await stand.login(alice, stand.double.account())).status_code == 200
            assert (await stand.login(bob, stand.double.account())).status_code == 200
            first_arrived, second_arrived, release_first = (
                asyncio.Event(),
                asyncio.Event(),
                asyncio.Event(),
            )
            introspections = stand.double.count(INTROSPECT_PATH)

            async def delay(path):
                assert path == INTROSPECT_PATH
                if stand.double.count(path) == introspections + 1:
                    first_arrived.set()
                    await release_first.wait()
                else:
                    second_arrived.set()

            stand.double.on_request = delay
            for status, retry_after in [(429, 17), (503, None), (503, None)]:
                stand.double.fail_next(
                    INTROSPECT_PATH,
                    status=status,
                    code="backend_session_unavailable",
                    retry_after=retry_after,
                )
            async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
                first = tasks.create_task(alice.get("/api/auth/me"))
                await first_arrived.wait()
                second = tasks.create_task(bob.get("/api/auth/me"))
                await second_arrived.wait()
                responses = [await second]
                release_first.set()
                responses.append(await first)
            stand.double.on_request = None
            responses.append(await alice.get("/api/auth/me"))
            for response in responses:
                assert response.status_code == 503
                assert response.json() == {"error": "errors.portalUnavailable"}
            assert [response.headers.get("retry-after") for response in responses] == [
                "17",
                None,
                None,
            ]
            assert (await alice.get("/api/auth/me")).status_code == 200
            assert (await bob.get("/api/auth/me")).status_code == 200

    asyncio.run(exercise())


def test_owner_verification_refusals_deadlines_and_dependency_failures(disposable_url, monkeypatch):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url) as (stand, client):
            alice, bob = stand.double.account(), stand.double.account()
            assert (await stand.login(client, alice)).status_code == 200
            async with stand.browser() as other:
                logged = await stand.login(other, bob)
                assert logged.status_code == 200, logged.text
                owner_b = UUID(logged.json()["user"]["id"])

                stand.double.fail_next(
                    INTROSPECT_PATH,
                    status=429,
                    code="backend_session_rate_limited",
                    retry_after=7,
                )
                unavailable = await other.get("/api/auth/me")
                assert unavailable.status_code == 503
                assert unavailable.json() == {"error": "errors.portalUnavailable"}
                assert unavailable.headers["retry-after"] == "7"
                assert unavailable.headers["cache-control"] == "no-store"
                assert "set-cookie" not in unavailable.headers
                assert await stand.scalar(SESSIONS_OF, {"owner": owner_b}) == 1
                assert (await other.get("/api/auth/me")).status_code == 200

                for payload in (
                    {"detail": {"code": "backend_parent_authority_invalid"}, "extra": 1},
                    {"detail": {"code": "backend_session_code_invalid"}},
                ):
                    stand.double.fail_next(INTROSPECT_PATH, status=401, payload=payload)
                    malformed = await other.get("/api/auth/me")
                    assert malformed.status_code == 503
                    assert malformed.json() == {"error": "errors.portalUnavailable"}
                    assert (await other.get("/api/auth/me")).status_code == 200

                stand.double.fail_next(
                    INTROSPECT_PATH, status=503, code="backend_session_unavailable"
                )
                blocked = await client.post("/api/projects", json=CARD)
                assert blocked.status_code == 503
                assert blocked.json() == {"error": "errors.portalUnavailable"}
                assert await stand.scalar("SELECT count(*) FROM projects") == 0
                assert (await client.get("/api/projects")).status_code == 200

                await stand.execute(
                    "UPDATE portal_policy_revisions SET max_revision = 9 WHERE user_id = :owner",
                    {"owner": owner_b},
                )
                rollback = await other.get("/api/auth/me")
                assert rollback.status_code == 503
                assert rollback.json() == {"error": "errors.portalUnavailable"}
                assert await stand.scalar(FLOOR_OF, {"owner": owner_b}) == 9
                assert await stand.scalar(SESSIONS_OF, {"owner": owner_b}) == 1

                async def failing(self, *args, **kwargs):
                    raise RuntimeError("synthetic policy write failure")

                monkeypatch.setattr(PortalSessions, "record_policy", failing)
                write_failure = await other.get("/api/auth/me")
                monkeypatch.undo()
                assert write_failure.status_code == 500
                assert write_failure.json() == {"error": "errors.requestFailed"}
                assert await stand.scalar(SESSIONS_OF, {"owner": owner_b}) == 1

                stand.double.set_revision(bob, 12)

                async def deadline_passes(path):
                    if path == INTROSPECT_PATH:
                        stand.clock.advance(DELEGATION_TTL.total_seconds() + 1)

                stand.double.on_answer = deadline_passes
                late = await other.get("/api/auth/me")
                stand.double.on_answer = None
                assert late.status_code == 401
                assert late.json() == {"error": "errors.authRequired"}
                assert await stand.scalar(FLOOR_OF, {"owner": owner_b}) == 12
                assert await stand.scalar(SESSIONS_OF, {"owner": owner_b}) == 0

                expired = await client.get("/api/auth/me")
                assert expired.status_code == 401
                assert expired.json() == {"error": "errors.authRequired"}
                assert await stand.scalar(SESSIONS) == 0
                stand.double.assert_server_side()

    asyncio.run(exercise())


def test_logout_ends_the_session_and_late_answers_cannot_restore_access(
    disposable_url, monkeypatch
):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url) as (stand, client):
            alice, bob = stand.double.account(), stand.double.account()
            assert (await stand.login(client, alice)).status_code == 200
            calls = len(stand.double.calls)
            pending = await stand.start(client)
            code, state = stand.double.authorize(pending.json()["authorizeUrl"], alice)

            out = await client.post("/api/auth/logout")
            assert out.status_code == 200
            assert out.json() == {"ok": True}
            assert out.headers["cache-control"] == "no-store"
            cookie = out.headers["set-cookie"]
            assert "scg_session=" in cookie and "Max-Age=0" in cookie
            assert "scg_session" not in client.cookies
            assert len(stand.double.calls) == calls
            assert await stand.scalar(SESSIONS) == 0
            assert await stand.scalar(PENDING) == 0
            cancelled = await client.post("/api/auth/callback", json={"code": code, "state": state})
            assert cancelled.status_code == 401
            assert (await client.get("/api/auth/me")).status_code == 401
            assert len(stand.double.calls) == calls

            assert (await stand.login(client, alice)).status_code == 200
            reached, released = asyncio.Event(), asyncio.Event()

            async def hold(path):
                if path == INTROSPECT_PATH:
                    reached.set()
                    await released.wait()

            stand.double.on_request = hold
            late = asyncio.create_task(client.get("/api/auth/me"))
            await reached.wait()
            assert await stand.scalar(SESSIONS) == 1
            assert (await client.post("/api/auth/logout")).status_code == 200
            assert await stand.scalar(SESSIONS) == 0
            released.set()
            stand.double.on_request = None
            response = await late
            assert response.status_code == 401
            assert response.json() == {"error": "errors.authRequired"}
            assert await stand.scalar(SESSIONS) == 0

            first = await stand.login(client, alice)
            assert first.status_code == 200
            first_token = client.cookies["scg_session"]
            second = await stand.login(client, bob)
            assert second.status_code == 200
            assert client.cookies["scg_session"] != first_token
            assert await stand.scalar(SESSIONS) == 1
            async with stand.browser(scg_session=first_token) as stale:
                assert (await stale.get("/api/auth/me")).status_code == 401

            assert (await stand.login(client, alice)).status_code == 200

            async def failing(self, session_hash):
                raise RuntimeError("synthetic session delete failure")

            monkeypatch.setattr(PortalSessions, "close_session", failing)
            failed = await client.post("/api/auth/logout")
            monkeypatch.undo()
            assert failed.status_code == 503
            assert failed.json() == {"error": "errors.requestFailed"}
            assert "Max-Age=0" in failed.headers["set-cookie"]
            assert "scg_session" not in client.cookies
            stand.double.assert_server_side()

    asyncio.run(exercise())


def test_unavailable_me_keeps_only_the_logout_selector(disposable_url):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url) as (stand, client):
            login = await stand.login(client, stand.double.account())
            header = "X-SCG-Logout-Target"
            stand.double.fail_next(INTROSPECT_PATH, status=503, retry_after=7)
            outage = await client.get("/api/auth/me")
            assert outage.status_code == 503
            assert outage.json() == {"error": "errors.portalUnavailable"}
            assert outage.headers["retry-after"] == "7"
            assert outage.headers["cache-control"] == "no-store"
            assert "set-cookie" not in outage.headers
            assert outage.headers[header] == login.headers[header]
            assert await stand.scalar(SESSIONS) == 1
            replacement = await stand.login(client, stand.double.account())
            stale = await client.post("/api/auth/logout", headers={header: outage.headers[header]})
            assert stale.status_code == 400
            assert (await client.get("/api/auth/me")).json()["user"] == replacement.json()["user"]

    asyncio.run(exercise())


@pytest.mark.parametrize("failure", ["close_session", "cancel_attempts"])
@pytest.mark.parametrize("order", ["pending", "during_exchange", "before_retry"])
def test_logout_covers_the_original_attempt_across_failures(
    disposable_url, monkeypatch, failure, order
):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url) as (stand, client):
            account = stand.double.account()
            signed_in = await stand.login(client, account)
            header = "X-SCG-Logout-Target"
            headers = {header: signed_in.headers[header]}
            started = await stand.start(client)
            code, state = stand.double.authorize(started.json()["authorizeUrl"], account)
            reached, release = asyncio.Event(), asyncio.Event()

            async def delay(path):
                if path == INTROSPECT_PATH:
                    stand.double.on_answer = None
                    reached.set()
                    await release.wait()

            async def callback():
                return await client.post("/api/auth/callback", json={"code": code, "state": state})

            async def fail(self, *args, **kwargs):
                raise RuntimeError("synthetic transaction failure")

            if order != "pending":
                stand.double.on_answer = delay
                task = asyncio.create_task(callback())
                await asyncio.wait_for(reached.wait(), timeout=2)
            with monkeypatch.context() as patch:
                patch.setattr(PortalSessions, failure, fail)
                failed = await client.post("/api/auth/logout", headers=headers)
            assert failed.status_code == 503
            assert "scg_session" not in client.cookies
            if order == "before_retry":
                release.set()
                result = await task
                if failure == "cancel_attempts":
                    assert result.status_code == 200
                    assert (await client.get("/api/auth/me")).status_code == 200
            retry = await client.post("/api/auth/logout", headers=headers)
            if order == "during_exchange":
                release.set()
                result = await task
            elif order == "pending":
                result = await callback()
            assert retry.status_code == 200
            if order != "before_retry" or failure == "close_session":
                assert result.status_code == 401
                assert "set-cookie" not in result.headers
            assert await stand.scalar(SESSIONS) == 0
            assert await stand.scalar(PENDING) == 0
            assert (await client.get("/api/auth/me")).status_code == 401

    asyncio.run(exercise())


@pytest.mark.parametrize("same_owner", [True, False])
@pytest.mark.parametrize("finish_first", [True, False])
def test_retry_preserves_login_started_after_failure_at_same_clock_tick(
    disposable_url, monkeypatch, same_owner, finish_first
):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url) as (stand, client):
            alice = stand.double.account()
            first = await stand.login(client, alice)
            headers = {"X-SCG-Logout-Target": first.headers["X-SCG-Logout-Target"]}
            await stand.start(client)

            async def fail(self, *args, **kwargs):
                raise RuntimeError("unavailable database")

            with monkeypatch.context() as patch:
                patch.setattr(PortalSessions, "cancel_attempts", fail)
                assert (await client.post("/api/auth/logout", headers=headers)).status_code == 503
            account = alice if same_owner else stand.double.account()
            later = await stand.start(client)
            code, state = stand.double.authorize(later.json()["authorizeUrl"], account)

            async def callback():
                return await client.post("/api/auth/callback", json={"code": code, "state": state})

            if finish_first:
                result = await callback()
            retry = await client.post("/api/auth/logout", headers=headers)
            assert retry.status_code == 200
            assert retry.json() == {"ok": True, "checkSession": finish_first}
            assert "scg_session=" not in retry.headers.get("set-cookie", "")
            if not finish_first:
                result = await callback()
            assert result.status_code == 200
            assert (result.json()["user"] == first.json()["user"]) is same_owner
            assert (await client.get("/api/auth/me")).json()["user"] == result.json()["user"]
            assert await stand.scalar(SESSIONS) == 1

    asyncio.run(exercise())


@pytest.mark.parametrize("delay", [0, 601, int(DELEGATION_TTL.total_seconds()) - 1])
def test_logout_retry_after_browser_restart_revokes_the_original_session(
    disposable_url, monkeypatch, delay
):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url, base_url="https://test", production=True) as (
            stand,
            client,
        ):
            account = stand.double.account()
            assert (await stand.login(client, account)).status_code == 200
            token = client.cookies["scg_session"]
            original_browser = stand.browser_hash(client)
            client.cookies.jar.clear_session_cookies()
            assert (await client.get("/api/auth/me")).status_code == 200
            assert stand.browser_hash(client) != original_browser

            async def fail_delete(self, session_hash):
                raise RuntimeError("synthetic rollback")

            with monkeypatch.context() as patch:
                patch.setattr(PortalSessions, "close_session", fail_delete)
                failed = await client.post("/api/auth/logout")
                assert failed.status_code == 503
                assert "scg_session" not in client.cookies
                assert token not in failed.headers["set-cookie"]
                target = failed.headers["X-SCG-Logout-Target"]
                headers = {"X-SCG-Logout-Target": target}
                name = "scg_logout_retry_" + target
                cookie = next(c for c in client.cookies.jar if c.name == name)
                assert cookie.path == "/api/auth/logout" and cookie.secure
                assert cookie.has_nonstandard_attr("HttpOnly")
                assert "SameSite=strict" in failed.headers["set-cookie"]
                assert (
                    f"Max-Age={int(DELEGATION_TTL.total_seconds())}" in failed.headers["set-cookie"]
                )
                assert await stand.scalar(SESSIONS) == 1
                assert (await client.get("/api/auth/me")).status_code == 401
                assert (await client.post("/api/auth/logout", headers=headers)).status_code == 503

            calls = len(stand.double.calls)
            retry = client.cookies[name]
            async with stand.browser(scg_session=retry) as invalid:
                assert (await invalid.get("/api/auth/me")).status_code == 401
            forged = retry[:-1] + ("0" if retry[-1] != "0" else "1")
            async with stand.browser(**{name: forged}) as invalid:
                assert (await invalid.post("/api/auth/logout", headers=headers)).status_code == 400
            with monkeypatch.context() as patch:
                patch.setattr(
                    stand.app.state,
                    "clock",
                    lambda: stand.clock() + DELEGATION_TTL.total_seconds() + 1,
                )
                async with stand.browser(**{name: retry}) as expired:
                    assert (
                        await expired.post("/api/auth/logout", headers=headers)
                    ).status_code == 400
            assert await stand.scalar(SESSIONS) == 1
            stand.clock.advance(delay)
            result = await client.post("/api/auth/logout", headers=headers if delay else {})
            assert result.status_code == 200
            assert result.json() == {"ok": True, "checkSession": False}
            assert name not in client.cookies
            assert await stand.scalar(SESSIONS) == 0
            async with stand.browser(scg_session=token) as stale:
                assert (await stale.get("/api/auth/me")).status_code == 401
            assert len(stand.double.calls) == calls

    asyncio.run(exercise())


@pytest.mark.parametrize("retry_first", [True, False])
def test_logout_retry_and_current_sign_out_have_independent_targets(
    disposable_url, monkeypatch, retry_first
):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url) as (stand, client):
            alice, bob = stand.double.account(), stand.double.account()
            initial = await stand.login(client, alice)
            assert initial.status_code == 200
            old = client.cookies["scg_session"]
            client.cookies.jar.clear_session_cookies()
            assert (await client.get("/api/auth/me")).status_code == 200

            async def fail_delete(self, session_hash):
                raise RuntimeError("synthetic rollback")

            with monkeypatch.context() as patch:
                patch.setattr(PortalSessions, "close_session", fail_delete)
                failed = await client.post(
                    "/api/auth/logout",
                    headers={"X-SCG-Logout-Target": initial.headers["X-SCG-Logout-Target"]},
                )
            assert failed.status_code == 503
            target = failed.headers["X-SCG-Logout-Target"]
            assert target == initial.headers["X-SCG-Logout-Target"]
            assert old not in target and digest(old) not in target
            retry = {"X-SCG-Logout-Target": target}
            signed_in = await stand.login(client, bob)
            current = client.cookies["scg_session"]
            await stand.start(client)
            assert await stand.scalar(SESSIONS) == 2
            assert await stand.scalar(PENDING) == 1

            wrong = await client.post("/api/auth/logout", headers={"X-SCG-Logout-Target": "wrong"})
            assert wrong.status_code >= 400
            assert "set-cookie" not in wrong.headers
            assert await stand.scalar(SESSIONS) == 2
            if retry_first:
                with monkeypatch.context() as patch:
                    patch.setattr(PortalSessions, "close_session", fail_delete)
                    failed = await client.post("/api/auth/logout", headers=retry)
                assert failed.status_code == 503
                assert "set-cookie" not in failed.headers
                completed = await client.post("/api/auth/logout", headers=retry)
                assert completed.status_code == 200
                assert completed.json() == {"ok": True, "checkSession": True}
                assert client.cookies["scg_session"] == current
                assert (await client.get("/api/auth/me")).json()["user"] == signed_in.json()["user"]
                assert await stand.scalar(PENDING) == 1
                assert await stand.scalar(SESSIONS) == 1
                async with stand.browser(scg_session=old) as stale:
                    assert (await stale.get("/api/auth/me")).status_code == 401

            normal = {"X-SCG-Logout-Target": signed_in.headers["X-SCG-Logout-Target"]}
            assert (await client.post("/api/auth/logout", headers=normal)).status_code == 200
            assert "scg_session" not in client.cookies
            assert await stand.scalar(PENDING) == 0
            async with stand.browser(scg_session=current) as stale:
                assert (await stale.get("/api/auth/me")).status_code == 401
            if not retry_first:
                assert await stand.scalar(SESSIONS) == 1
                assert (await client.post("/api/auth/logout", headers=retry)).status_code == 200
            assert await stand.scalar(SESSIONS) == 0

    asyncio.run(exercise())


def test_pending_logouts_require_their_own_selectors(disposable_url, monkeypatch):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url) as (stand, client):
            targets = []

            async def fail_delete(self, session_hash):
                raise RuntimeError("synthetic rollback")

            for _ in range(2):
                login = await stand.login(client, stand.double.account())
                token = client.cookies["scg_session"]
                headers = {"X-SCG-Logout-Target": login.headers["X-SCG-Logout-Target"]}
                targets.append((headers, token))
                client.cookies.jar.clear_session_cookies()
                assert (await client.get("/api/auth/me")).status_code == 200
                with monkeypatch.context() as patch:
                    patch.setattr(PortalSessions, "close_session", fail_delete)
                    failed = await client.post("/api/auth/logout", headers=headers)
                assert failed.status_code == 503

            assert (await client.post("/api/auth/logout")).status_code == 400
            assert await stand.scalar(SESSIONS) == 2
            while targets:
                headers, token = targets.pop()
                retry = await client.post("/api/auth/logout", headers=headers)
                assert retry.status_code == 200
                async with stand.browser(scg_session=token) as stale:
                    assert (await stale.get("/api/auth/me")).status_code == 401
                assert await stand.scalar(SESSIONS) == len(targets)

    asyncio.run(exercise())


def test_stale_logout_target_never_falls_back_to_new_session(disposable_url):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url) as (stand, client):
            account = stand.double.account()
            first = await stand.login(client, account)
            second = await stand.login(client, account)
            header = "X-SCG-Logout-Target"
            assert first.headers[header] != second.headers[header]
            await stand.start(client)
            # A network error lost the first request before a retry cookie was issued.
            stale = await client.post("/api/auth/logout", headers={header: first.headers[header]})
            assert stale.status_code == 400
            assert "set-cookie" not in stale.headers
            assert (await client.get("/api/auth/me")).status_code == 200
            assert await stand.scalar(PENDING) == 1

    asyncio.run(exercise())


def test_production_session_cookie_is_secure_and_opaque(disposable_url):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url, base_url="https://test", production=True) as (
            stand,
            client,
        ):
            response = await stand.login(client, stand.double.account())
            assert response.status_code == 200, response.text
            cookie = response.headers["set-cookie"]
            for part in ("Secure", "HttpOnly", "SameSite=lax", "Path=/", "Max-Age=1800"):
                assert part in cookie
            assert OPAQUE.fullmatch(client.cookies["scg_session"])
            assert (await client.get("/api/auth/me")).status_code == 200
            assert await stand.scalar(SESSIONS) == 1

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("interrupt", "guest"),
    [
        ("logout", False),
        ("replace", False),
        ("expire", False),
        pytest.param("logout", True, id="dev1061_c11_guest_logout"),
        pytest.param("replace", True, id="dev1061_c11_guest_replace"),
    ],
)
def test_callback_rechecks_authority_after_exchange(disposable_url, interrupt, guest):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url, guest_enabled=guest) as (stand, client):
            if guest:
                await start_guest(client)
                old_token = client.cookies["scg_session"]

            replacement = None

            async def interrupt_exchange(path):
                nonlocal replacement
                if path != (EXCHANGE_PATH if guest else INTROSPECT_PATH):
                    return
                stand.double.on_answer = None
                if interrupt == "logout":
                    assert (await client.post("/api/auth/logout")).status_code == 200
                elif interrupt == "replace":
                    replacement = await stand.login(client, stand.double.account())
                    assert replacement.status_code == 200
                else:
                    stand.clock.advance(DELEGATION_TTL.total_seconds() + 1)

            stand.double.on_answer = interrupt_exchange
            late = await stand.login(client, stand.double.account())
            assert late.status_code == 401
            assert "set-cookie" not in late.headers
            assert await stand.scalar(SESSIONS) == int(interrupt == "replace")
            assert await stand.scalar("SELECT count(*) FROM users") == int(guest) + int(
                interrupt == "replace"
            )
            if guest:
                assert late.json() == {"error": "errors.portalLoginInvalid"}
                async with stand.browser(scg_session=old_token) as stale:
                    assert (await stale.get("/api/auth/me")).status_code == 401
                current = await client.get("/api/auth/me")
                if replacement is None:
                    assert current.status_code == 401
                else:
                    assert current.status_code == 200
                    assert current.json() == {"user": replacement.json()["user"]}

    asyncio.run(exercise())


def test_late_me_refusal_cannot_delete_new_owner_cookie(disposable_url):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url) as (stand, client):
            assert (await stand.login(client, stand.double.account())).status_code == 200

            async def switch(path):
                assert path == INTROSPECT_PATH
                stand.double.on_answer = None
                assert (await stand.login(client, stand.double.account())).status_code == 200

            stand.double.on_answer = switch
            stale = await client.get("/api/auth/me")
            assert stale.status_code == 401
            assert "set-cookie" not in stale.headers
            assert (await client.get("/api/auth/me")).status_code == 200

    asyncio.run(exercise())


def test_expired_repeat_login_preserves_the_higher_policy_revision(disposable_url):
    prepare_alembic(disposable_url, target="head")

    async def exercise():
        async with portal_app(disposable_url) as (stand, client):
            account = stand.double.account()
            entered = await stand.login(client, account)
            owner = UUID(entered.json()["user"]["id"])
            stand.double.set_revision(account, 12)

            async def delay(path):
                if path == INTROSPECT_PATH:
                    stand.clock.advance(DELEGATION_TTL.total_seconds() + 1)

            stand.double.on_answer = delay
            late = await stand.login(client, account)
            assert late.status_code == 401
            assert "set-cookie" not in late.headers
            assert await stand.scalar(FLOOR_OF, {"owner": owner}) == 12

    asyncio.run(exercise())
