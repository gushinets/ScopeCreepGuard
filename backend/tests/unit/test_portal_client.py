import asyncio
import json
import logging
import ssl
from contextlib import aclosing
from datetime import datetime
from uuid import UUID

import httpx
import pytest
from portal_fixture import IN, OLD, OUT, TOKEN, settings
from portal_tls import untrusted_tls

from scope_guard.domain.auth.portal import PortalCredential


@pytest.mark.parametrize("kind", ["redirect", "oversize", "interrupted", "tls"])
def test_dev1062_b02_snapshot_transport_privacy(monkeypatch, caplog, kind):
    from portal_stand import START

    from scope_guard.domain.auth.portal import PortalUnavailable, VerifiedOwner

    config = settings(monkeypatch).portal
    user = UUID("00000000-0000-4000-8000-000000000001")
    reads = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(100):
                reads.append(True)
                if kind == "interrupted":
                    raise httpx.ReadError("synthetic-body-marker")
                yield b"x" * 32768

    def handler(request):
        assert request.url.host == httpx.URL(config.api_url).host
        if kind == "redirect":
            return httpx.Response(307, headers={"Location": "https://foreign.test/private"})
        if kind == "tls":
            raise httpx.ConnectError("synthetic-body-marker") from ssl.SSLCertVerificationError()
        return httpx.Response(200, stream=Body())

    async def exercise():
        async with aclosing(portal_client(config, httpx.MockTransport(handler))) as portal:
            with pytest.raises(PortalUnavailable) as failure:
                await portal.access_snapshot(
                    VerifiedOwner("anytoolai", "ru", user, 2, START), lambda: START
                )
        for marker in (str(user), config.api_url, OUT, "synthetic-body-marker"):
            assert marker not in str(failure.value) + caplog.text
        assert failure.value.__cause__ is None

    asyncio.run(exercise())
    assert len(reads) < 100


def test_dev1062_b02_snapshot_headers_are_private_at_debug(monkeypatch, caplog):
    from portal_stand import START

    from scope_guard.domain.auth.portal import PortalUnavailable, VerifiedOwner

    owner = VerifiedOwner("anytoolai", "ru", UUID(V2["user_id"]), 2, START)
    caplog.set_level(logging.DEBUG, logger="httpcore.http11")
    logger = logging.getLogger("httpcore.http11")

    async def redirect(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        logger.debug("unrelated task")
        writer.write(
            b"HTTP/1.1 307 Temporary Redirect\r\n"
            + f"Location: /private-header-marker/{owner.user_id}\r\n".encode()
            + b"Content-Length: 0\r\n\r\n"
        )
        await writer.drain()
        writer.close()

    async def exercise():
        async with await asyncio.start_server(redirect, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            config = settings(monkeypatch, overrides={"api_url": f"http://127.0.0.1:{port}"}).portal
            async with aclosing(portal_client(config)) as portal:
                with pytest.raises(PortalUnavailable):
                    await portal.access_snapshot(owner, lambda: START)
                logger.debug("after request")

    asyncio.run(exercise())
    assert "unrelated task" in caplog.text and "after request" in caplog.text
    for marker in (str(owner.user_id), "private-header-marker", OUT):
        assert marker not in caplog.text


@pytest.mark.parametrize("transient", [429, 503, "timeout", "too_late", "persistent"])
def test_dev1062_b01_b03_get_and_bounded_retry(monkeypatch, transient):
    from portal_stand import START, Clock, snapshot_body

    from scope_guard.domain.auth.portal import PortalUnavailable, VerifiedOwner

    config = settings(monkeypatch, overrides={"introspect_timeout": "5"}).portal
    user = UUID(V2["user_id"])
    requests = []
    timestamps = []
    clock = Clock()

    async def advance(seconds):
        clock.advance(seconds)

    async def handler(request):
        requests.append(request)
        timestamps.append(clock())
        if len(requests) == 1 or transient == "persistent":
            if transient == "timeout":
                clock.advance(request.extensions["timeout"]["read"])
                raise httpx.ReadTimeout("private marker")
            if transient == "too_late":
                return httpx.Response(429, headers={"Retry-After": "120"})
            status = 503 if transient == "persistent" else transient
            return httpx.Response(status, headers={"Retry-After": "1"} if status == 429 else {})
        return httpx.Response(200, json=snapshot_body(user))

    async def exercise():
        monkeypatch.setattr(asyncio.get_running_loop(), "time", clock)
        monkeypatch.setattr(asyncio, "sleep", advance)
        async with aclosing(portal_client(config, httpx.MockTransport(handler))) as portal:
            owner = VerifiedOwner("anytoolai", "ru", user, 2, START)
            if transient in ("too_late", "persistent"):
                with pytest.raises(PortalUnavailable):
                    await portal.access_snapshot(owner, lambda: START)
            else:
                assert (await portal.access_snapshot(owner, lambda: START)).user_id == user

    asyncio.run(exercise())
    assert len(requests) == {"too_late": 1, "persistent": 3}.get(transient, 2)
    assert clock() - timestamps[0] < config.introspect_timeout
    if transient == 429:
        assert 1 <= timestamps[1] - timestamps[0] < config.introspect_timeout
    if transient == 503:
        remaining = config.introspect_timeout - (timestamps[1] - timestamps[0])
        assert requests[1].extensions["timeout"]["read"] == pytest.approx(remaining)
    for request in requests:
        assert str(request.url).startswith(config.api_url + "/internal/")
        assert request.method == "GET"
        assert request.url.path == f"/internal/v1/access-snapshots/{user}"
        assert request.url.params.multi_items() == [("tenant_id", "anytoolai"), ("region", "ru")]
        assert request.headers.get_list("Authorization") == [f"Bearer {OUT}"]
        assert (
            not request.content
            and "Origin" not in request.headers
            and "Cookie" not in request.headers
        )


@pytest.mark.parametrize(
    "reply_at,closed_at,allowed",
    [(1.99, 1.99, True), (1.99, 2.0, False), (2.05, 2.05, False)],
)
def test_dev1062_b03_retry_must_finish_before_deadline(monkeypatch, reply_at, closed_at, allowed):
    from portal_stand import START, Clock, snapshot_body

    from scope_guard.domain.auth.portal import PortalUnavailable, VerifiedOwner

    config = settings(monkeypatch, overrides={"introspect_timeout": "2"}).portal
    owner = VerifiedOwner("anytoolai", "ru", UUID(V2["user_id"]), 2, START)
    clock = Clock(0)
    starts = []

    async def advance(seconds):
        clock.advance(seconds)

    class Reply(httpx.Response):
        async def aclose(self):
            await super().aclose()
            clock.value = closed_at

    def handler(request):
        starts.append(clock())
        if len(starts) == 1:
            return httpx.Response(503)
        clock.value = reply_at
        return Reply(200, json=snapshot_body(owner.user_id))

    async def exercise():
        monkeypatch.setattr(asyncio.get_running_loop(), "time", clock)
        monkeypatch.setattr(asyncio, "sleep", advance)
        async with aclosing(portal_client(config, httpx.MockTransport(handler))) as portal:
            if allowed:
                assert (await portal.access_snapshot(owner, lambda: START)).access_revision == 7
            else:
                with pytest.raises(PortalUnavailable):
                    await portal.access_snapshot(owner, lambda: START)

    asyncio.run(exercise())
    assert starts == [0, 0.05]
    assert clock() == closed_at


V2 = {
    "schema_version": 2,
    "consumer_id": "scope-creep-guard",
    "tenant_id": "anytoolai",
    "region": "ru",
    "user_id": "00000000-0000-4000-8000-000000000001",
    "consumer_policy_revision": 1,
    "valid_until": "2099-01-02T03:04:05Z",
}


def portal_client(config, transport=None):
    from scope_guard.integrations.anytoolai.portal import PortalClient

    return PortalClient(
        api_url=config.api_url,
        authorize_url=config.api_url + "/ru/backend/authorize",
        service_key=config.service_key.get_secret_value(),
        consumer_id=config.consumer_id,
        tenant_id=config.tenant_id,
        region=config.region,
        introspect_timeout=config.introspect_timeout,
        transport=transport,
    )


async def introspect(config, handler, token=TOKEN):
    transport = httpx.MockTransport(handler) if handler else None
    async with aclosing(portal_client(config, transport)) as client:
        return await client.introspect(PortalCredential(token))


def test_B01_outbound_request_and_v2(monkeypatch):
    config = settings(monkeypatch).portal
    tokens = [TOKEN, "t" * 510 + "=="]
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=V2, headers={"Set-Cookie": "contract=private"})

    async def run():
        async with aclosing(portal_client(config, httpx.MockTransport(handler))) as client:
            for token in tokens:
                owner = await client.introspect(PortalCredential(token))
                assert owner.user_id == UUID(V2["user_id"])
                assert owner.tenant_id == "anytoolai" and owner.region == "ru"
                assert owner.consumer_policy_revision == 1
                assert owner.valid_until == datetime.fromisoformat(V2["valid_until"])

    asyncio.run(run())
    assert len(calls) == len(tokens)
    for request, token in zip(calls, tokens, strict=True):
        assert request.method == "POST"
        assert str(request.url) == config.api_url + "/internal/v1/backend-sessions/introspect"
        assert request.headers.get_list("Authorization") == [f"Bearer {OUT}"]
        assert "Cookie" not in request.headers and "Origin" not in request.headers
        assert json.loads(request.content) == {"access_token": token}


@pytest.mark.parametrize("status", [302, 307])
def test_B02_redirect_is_not_followed(monkeypatch, status):
    from scope_guard.domain.auth.portal import PortalUnavailable

    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        return httpx.Response(status, headers={"location": "https://foreign.example.test"})

    with pytest.raises(PortalUnavailable):
        asyncio.run(introspect(settings(monkeypatch).portal, handler))
    assert hosts == ["portal.example.test"]


def test_B02_proxy_ignored_and_tls_verified(monkeypatch, tmp_path):
    from portal_stand import START

    from scope_guard.domain.auth.portal import PortalUnavailable, VerifiedOwner

    tls, certificate = untrusted_tls(tmp_path, "localhost")
    assert tls.minimum_version == ssl.TLSVersion.TLSv1_2
    proxy_calls = []

    def proxy(reader, writer):
        proxy_calls.append(True)
        writer.close()

    async def run():
        async with (
            await asyncio.start_server(proxy, "127.0.0.1", 0) as proxy_server,
            await asyncio.start_server(proxy, "127.0.0.1", 0, ssl=tls) as peer,
        ):
            proxy_port = proxy_server.sockets[0].getsockname()[1]
            monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{proxy_port}")
            monkeypatch.setenv("NO_PROXY", "")
            port = peer.sockets[0].getsockname()[1]
            config = settings(
                monkeypatch, overrides={"api_url": f"https://localhost:{port}"}
            ).portal
            with pytest.raises(PortalUnavailable) as error:
                await introspect(config, None)
            assert error.value.__context__ is None
            async with aclosing(portal_client(config)) as portal:
                owner = VerifiedOwner("anytoolai", "ru", UUID(V2["user_id"]), 2, START)
                with pytest.raises(PortalUnavailable):
                    await portal.access_snapshot(owner, lambda: START)
            assert not proxy_calls
            # A positive control proves the peer responded and the certificate is the refusal.
            async with httpx.AsyncClient(
                verify=ssl.create_default_context(cafile=str(certificate)), trust_env=False
            ) as client:
                with pytest.raises(httpx.RemoteProtocolError):
                    await client.get(config.api_url)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("consumer_id", "another"),
        ("tenant_id", "other"),
        ("region", "eu"),
    ],
)
def test_B03_foreign_identity(monkeypatch, field, value):
    from scope_guard.domain.auth.portal import PortalUnavailable

    config = settings(monkeypatch).portal
    responses = iter([V2, V2 | {field: value}])

    async def run():
        transport = httpx.MockTransport(lambda _: httpx.Response(200, json=next(responses)))
        async with aclosing(portal_client(config, transport)) as client:
            assert (await client.introspect(PortalCredential(TOKEN))).user_id == UUID(V2["user_id"])
            with pytest.raises(PortalUnavailable):
                await client.introspect(PortalCredential(TOKEN))

    asyncio.run(run())


@pytest.mark.parametrize(
    "payload",
    [
        V2 | {"schema_version": 1},
        V2 | {"schema_version": "2"},
        V2 | {"extra": True},
        {key: value for key, value in V2.items() if key != "region"},
        json.dumps(V2)[:-1] + ', "region":"ru"}',
        V2 | {"user_id": "invalid"},
        *(V2 | {"consumer_policy_revision": value} for value in (0, True, "1", 2**53)),
        *(
            V2 | {"valid_until": value}
            for value in (
                "2099-01-02T03:04:05",
                "2099-01-02T03:04:05+03:00",
                "2099-02-30T03:04:05Z",
            )
        ),
    ],
)
def test_B04_v2_rejects_malformed_response(monkeypatch, payload):
    from scope_guard.domain.auth.portal import PortalUnavailable

    body = payload if isinstance(payload, str) else json.dumps(payload)
    with pytest.raises(PortalUnavailable):
        asyncio.run(
            introspect(
                settings(monkeypatch).portal,
                lambda _: httpx.Response(
                    200,
                    text=body,
                    headers={"content-type": "application/json"},
                ),
            )
        )


@pytest.mark.parametrize("zone", ["Z", "+00:00"])
@pytest.mark.parametrize("revision", [1, 2**53 - 1])
def test_B04_v2_accepts_utc_and_safe_revision(monkeypatch, zone, revision):
    payload = V2 | {
        "valid_until": V2["valid_until"].replace("Z", zone),
        "consumer_policy_revision": revision,
    }
    owner = asyncio.run(
        introspect(settings(monkeypatch).portal, lambda _: httpx.Response(200, json=payload))
    )
    assert owner.valid_until == datetime.fromisoformat(V2["valid_until"])
    assert owner.consumer_policy_revision == revision


@pytest.mark.parametrize(
    ("status", "code", "error_name"),
    [
        (401, "backend_parent_authority_invalid", "PortalSessionRevoked"),
        (401, "backend_delegation_expired", "PortalSessionExpired"),
        (401, "service_unauthorized", "PortalUnavailable"),
        (401, "unknown", "PortalUnavailable"),
        (403, "backend_session_forbidden", "PortalUnavailable"),
        (429, "rate_limited", "PortalUnavailable"),
        (503, "failed", "PortalUnavailable"),
        (500, "failed", "PortalUnavailable"),
    ],
)
def test_B05_service_failure_is_distinct_from_delegation_failure(
    monkeypatch, status, code, error_name
):
    from scope_guard.domain.auth import portal as errors

    config = settings(
        monkeypatch,
        overrides={"service_key": IN, "backend_service_key": OUT}
        if code == "service_unauthorized"
        else None,
    ).portal

    def handler(request):
        assert request.headers["authorization"] == "Bearer " + (
            IN if code == "service_unauthorized" else OUT
        )
        return httpx.Response(status, json={"detail": {"code": code}})

    with pytest.raises(getattr(errors, error_name)):
        asyncio.run(introspect(config, handler))


@pytest.mark.parametrize("case", ["network", "html", "json", "wrong_error"])
def test_B06_client_diagnostics_are_redacted(monkeypatch, caplog, case):
    from scope_guard.domain.auth.portal import PortalUnavailable

    marker = "private-response-marker"

    def handler(request):
        if case == "network":
            raise httpx.ReadError(marker, request=request)
        headers = {"secret-header": marker}
        if case == "html":
            return httpx.Response(200, html=f"<p>{marker}</p>", headers=headers)
        if case == "json":
            return httpx.Response(
                200, text=marker, headers=headers | {"content-type": "application/json"}
            )
        return httpx.Response(
            401,
            json={"detail": {"error": "backend_delegation_expired", "private": marker}},
            headers=headers,
        )

    with pytest.raises(PortalUnavailable) as error:
        asyncio.run(
            introspect(
                settings(monkeypatch, overrides={"backend_previous_service_key": OLD}).portal,
                handler,
            )
        )
    for value in (marker, IN, OUT, OLD, TOKEN):
        assert value not in str(error.value) + repr(error.value) + caplog.text
    assert error.value.__context__ is None


def test_B07_late_response_cannot_replace_next_identity_and_resources_close(monkeypatch):
    from scope_guard.domain.auth.portal import PortalUnavailable

    class Stream(httpx.AsyncByteStream):
        closed = False

        def __init__(self, value):
            self.value = value

        async def __aiter__(self):
            yield json.dumps(self.value).encode()

        async def aclose(self):
            self.closed = True

    class Transport(httpx.MockTransport):
        closed = False

        async def aclose(self):
            self.closed = True

    async def run():
        release = asyncio.Event()
        second_user = "00000000-0000-4000-8000-000000000002"
        successful = Stream(V2 | {"user_id": second_user})
        refused = Stream({"detail": {"code": "service_unauthorized"}})

        async def late_result():
            await release.wait()
            return V2

        late = asyncio.create_task(late_result())

        async def handler(request):
            token = json.loads(request.content)["access_token"]
            if token == TOKEN:
                await asyncio.shield(late)
                raise AssertionError("late response was consumed")
            return httpx.Response(
                200 if token.startswith("b") else 401,
                stream=successful if token.startswith("b") else refused,
                headers={"content-type": "application/json"},
            )

        config = settings(monkeypatch, overrides={"introspect_timeout": "0.05"}).portal
        transport = Transport(handler)
        async with aclosing(portal_client(config, transport)) as client:
            with pytest.raises(PortalUnavailable):
                await asyncio.wait_for(client.introspect(PortalCredential(TOKEN)), timeout=1)
            assert not late.done()
            owner = await client.introspect(PortalCredential("b" * 43))
            release.set()
            assert (await late)["user_id"] != str(owner.user_id)
            assert owner.user_id == UUID(second_user) and successful.closed
            with pytest.raises(PortalUnavailable):
                await client.introspect(PortalCredential("c" * 43))
            assert refused.closed
        assert transport.closed

    asyncio.run(run())


@pytest.mark.parametrize("token", ["x" * 42, "x" * 513, TOKEN + " ", TOKEN + "=y", TOKEN + "\n"])
def test_B08_invalid_delegation_never_sent(monkeypatch, caplog, token):
    from scope_guard.domain.auth.portal import PortalSessionRevoked

    def handler(_):
        pytest.fail("invalid token reached the transport")

    with pytest.raises(PortalSessionRevoked) as error:
        asyncio.run(introspect(settings(monkeypatch).portal, handler, token))
    assert token not in str(error.value) + repr(error.value) + caplog.text
