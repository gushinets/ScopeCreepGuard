"""Delegation V2 transport and identity checks against a controlled Portal double."""

import asyncio
import gzip
import json
import logging
import re
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx
import payments_portal_sdk as sdk
import pytest
from portal_double import pkce_challenge

from scope_guard.domain.auth.portal import (
    AuthorizationAttempt,
    DelegatedGrant,
    PortalCodeInvalid,
    PortalCredential,
    PortalError,
    PortalSessionExpired,
    PortalSessionRevoked,
    PortalUnavailable,
    VerifiedOwner,
)
from scope_guard.integrations.anytoolai import portal

SERVICE_KEY = "synthetic-service-key-never-a-real-credential"
CODE = "c" * 43
VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
TOKEN = "synthetic-delegation-" + "t" * 43
CONSUMER, TENANT, REGION = "scope-creep-guard", "anytoolai", "ru"
USER_ID = "1a2b3c4d-1111-4111-8111-111111111111"
OTHER_USER_ID = "22222222-2222-4222-8222-222222222222"


def read_dev1062_snapshot(payload, *, policy=2):
    from portal_stand import START

    from scope_guard.integrations.anytoolai.access import parse_snapshot

    owner = VerifiedOwner(TENANT, REGION, UUID(USER_ID), policy, START)
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return parse_snapshot(raw, CONSUMER, owner, START)


@pytest.mark.parametrize(
    "change",
    [
        {"schema_version": 2},
        {"schema_version": 3.0},
        {"schema_version": "3"},
        {"extra": 0},
        {"grants": {}},
        {"allowances": False},
        {"user_id": USER_ID.upper()},
        {"user_id": OTHER_USER_ID},
        {"consumer_id": "other"},
        {"tenant_id": "other"},
        {"region": "eu"},
        {"consumer_policy_revision": 1},
        {"consumer_policy_revision": 3},
        {"consumer_policy_revision": 0},
        {"consumer_policy_revision": 2**53},
        {"consumer_policy_revision": True},
        {"consumer_policy_revision": "2"},
        {"consumer_policy_revision": 2.5},
        {"access_revision": -1},
        {"access_revision": True},
        {"access_revision": "7"},
        {"access_revision": 7.5},
        {"access_revision": 0},
        {"refresh_after": "2026-12-21T11:59:58Z", "expires_at": "2026-12-21T11:59:59Z"},
        {"refresh_after": "2026-12-21T11:59:59Z", "expires_at": "2026-12-21T12:00:00Z"},
        {"expires_at": "2026-12-21T12:01:00"},
        {"expires_at": "2026-12-21T15:00:00+02:00"},
        {"expires_at": "2027-02-31T12:02:00Z"},
        {"expires_at": "2026-12-21T12:00:30Z"},
    ],
)
def test_dev1062_b05_b08_invalid_envelope(change):
    from portal_stand import snapshot_body

    with pytest.raises(PortalUnavailable):
        read_dev1062_snapshot(snapshot_body(USER_ID) | change)


@pytest.mark.parametrize(
    "mutation",
    [
        "missing",
        "broken",
        "duplicate_key",
        "duplicate_grant",
        "duplicate_allowance",
        "orphan",
        "foreign_product",
        "unlinked_product",
        "empty_metric",
        "empty_unit",
        "bad_uuid",
        "uppercase_uuid",
        "nested_extra",
        "missing_package_field",
        "negative",
        "too_high",
        "bool",
        "string",
        "fraction",
    ],
)
def test_dev1062_b05_b07_b09_invalid_contents(mutation):
    from portal_stand import snapshot_body

    body = snapshot_body(USER_ID)
    package = body["allowances"][0]
    if mutation == "missing":
        del body["refresh_after"]
    elif mutation == "broken":
        body = b"{"
    elif mutation == "duplicate_key":
        body = (json.dumps(body)[:-1] + ', "schema_version":3}').encode()
    elif mutation == "duplicate_grant":
        body["grants"] *= 2
    elif mutation == "duplicate_allowance":
        body["allowances"] *= 2
    elif mutation == "orphan":
        body["grants"].clear()
    elif mutation == "foreign_product":
        body["grants"][0]["product_id"] = package["product_id"] = "foreign"
    elif mutation == "unlinked_product":
        package["product_id"] = "foreign"
    elif mutation == "missing_package_field":
        del package["unit"]
    else:
        field, value = {
            "empty_metric": ("metric_key", ""),
            "empty_unit": ("unit", ""),
            "bad_uuid": ("allowance_id", "not-a-uuid"),
            "uppercase_uuid": ("allowance_id", package["allowance_id"].upper()),
            "nested_extra": ("extra", True),
            "negative": ("quantity", -1),
            "too_high": ("quantity", 2**53),
            "bool": ("quantity", True),
            "string": ("quantity", "1"),
            "fraction": ("quantity", 1.5),
        }[mutation]
        package[field] = value
    with pytest.raises(PortalUnavailable):
        read_dev1062_snapshot(body)


@pytest.mark.parametrize("policy", [1, 2**53 - 1])
def test_dev1062_b07_b08_empty_and_grant_windows(policy):
    from portal_stand import START, snapshot_body

    body = snapshot_body(USER_ID, policy=policy, revision=0, empty=True)
    body["refresh_after"] = body["expires_at"].replace("+00:00", "Z")
    assert not read_dev1062_snapshot(body, policy=policy).has_grant(START)
    for deadline, expected in [
        (None, True),
        (START.isoformat(), False),
        ("2026-12-21T11:59:59Z", False),
    ]:
        body = snapshot_body(USER_ID, policy=policy)
        body["grants"][0]["valid_until"] = deadline
        assert read_dev1062_snapshot(body, policy=policy).has_grant(START) is expected


@pytest.mark.parametrize(
    "scenario,allowed",
    [
        ("valid", True),
        ("max", True),
        ("extra_metric", True),
        ("none", False),
        ("zero", False),
        ("wrong_metric", False),
        ("wrong_unit", False),
        ("duplicate_metric", False),
        ("duplicate_metric_wrong_unit", False),
        ("split", False),
    ],
)
def test_dev1062_b10_complete_metered_tuple(scenario, allowed):
    from portal_stand import START, snapshot_body

    body = snapshot_body(USER_ID)
    first = body["allowances"][0]
    second = first | {"allowance_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"}
    if scenario == "max":
        first["quantity"] = 2**53 - 1
    elif scenario == "none":
        body["allowances"] = []
    elif scenario in {"extra_metric", "split", "duplicate_metric", "duplicate_metric_wrong_unit"}:
        if scenario in {"extra_metric", "split"}:
            second["metric_key"] = "other"
        if scenario == "split":
            first["quantity"] = 0
        if scenario == "duplicate_metric_wrong_unit":
            second["unit"] = "checks"
        body["allowances"].append(second)
    elif scenario != "valid":
        field, value = {
            "zero": ("quantity", 0),
            "wrong_metric": ("metric_key", "other"),
            "wrong_unit": ("unit", "checks"),
        }[scenario]
        first[field] = value
    snapshot = read_dev1062_snapshot(body)
    assert snapshot.has_grant(START)
    package = snapshot.metered_allowance(START)
    assert (package is not None) is allowed
    if package:
        assert package.model_dump(mode="json") == first


def test_dev1062_b11_fractional_utc_equivalence():
    from datetime import timedelta

    from portal_stand import START, snapshot_body

    body = snapshot_body(USER_ID)
    expires = START + timedelta(milliseconds=123)
    contents = []
    for form in ("2026-12-21T12:00:00.123Z", "2026-12-21T12:00:00.123000+00:00"):
        body["grants"][0]["valid_until"] = form
        snapshot = read_dev1062_snapshot(body)
        assert snapshot.has_grant(expires - timedelta(microseconds=1))
        assert not snapshot.has_grant(expires)
        contents.append(snapshot.evidence())
    assert contents[0] == contents[1]


def exchange_body(**overrides):
    body = {
        "schema_version": 2,
        "access_token": TOKEN,
        "token_type": "Bearer",
        "consumer_id": CONSUMER,
        "consumer_policy_revision": 3,
        "tenant_id": TENANT,
        "region": REGION,
        "user_id": USER_ID,
        "expires_at": "2026-11-09T04:30:00Z",
    }
    return {**body, **overrides}


def introspection_body(**overrides):
    body = {
        "schema_version": 2,
        "consumer_id": CONSUMER,
        "consumer_policy_revision": 3,
        "tenant_id": TENANT,
        "region": REGION,
        "user_id": USER_ID,
        "valid_until": "2026-11-09T04:29:55Z",
    }
    return {**body, **overrides}


def answer(payload, status=200, content_type="application/json", headers=None):
    content = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
    return httpx.Response(
        status,
        content=content,
        headers={"content-type": content_type, "Cache-Control": "no-store", **(headers or {})},
    )


def refusal(status, code, headers=None):
    return answer({"detail": {"code": code}}, status, headers=headers)


def duplicate_region(payload):
    raw = json.dumps(payload).replace('"region": "ru"', '"region": "ru", "region": "ru"', 1)
    return raw.encode("utf-8")


class Double:
    """Answers exactly one scripted response per call and records every request."""

    def __init__(self, *answers):
        self.answers, self.requests = list(answers), []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if not self.answers:
            raise AssertionError("unexpected_portal_call")
        scripted = self.answers.pop(0)
        if isinstance(scripted, Exception):
            raise scripted
        return scripted


def build(handler, **overrides):
    return portal.PortalClient(
        api_url=overrides.pop("api_url", "https://portal.example"),
        authorize_url=overrides.pop("authorize_url", "https://portal.example/ru/backend/authorize"),
        service_key=overrides.pop("service_key", SERVICE_KEY),
        consumer_id=CONSUMER,
        tenant_id=TENANT,
        region=REGION,
        transport=httpx.MockTransport(handler),
        **overrides,
    )


def call(operation, *answers):
    """Run one client operation; return its result or its typed refusal and the double."""
    double = Double(*answers)

    async def scenario():
        client = build(double)
        try:
            return await operation(client)
        except PortalError as error:
            return error
        finally:
            await client.aclose()

    return asyncio.run(scenario()), double


def refused(operation, *answers):
    result, double = call(operation, *answers)
    assert isinstance(result, PortalError), result
    return result, double


def exchange(client):
    return client.exchange(CODE, VERIFIER)


def introspect(client):
    return client.introspect(PortalCredential(TOKEN))


def test_begin_delegates_to_the_sdk_without_http(monkeypatch):
    observed = []
    begin = sdk.PortalClient.begin

    def observe(client):
        attempted = begin(client)
        observed.append(attempted)
        return attempted

    monkeypatch.setattr(sdk.PortalClient, "begin", observe)
    double = Double()
    client = build(double)
    try:
        attempt = client.begin()
    finally:
        asyncio.run(client.aclose())
    (expected,) = observed
    assert type(attempt) is AuthorizationAttempt
    assert attempt == AuthorizationAttempt(
        expected.state, expected.code_verifier, expected.code_challenge, expected.authorize_url
    )
    assert double.requests == []


def test_exchange_proves_the_delegation_and_returns_only_a_verified_owner(monkeypatch):
    exchanged = []
    sdk_exchange = sdk.PortalClient.exchange

    async def observe(client, code, code_verifier):
        exchanged.append((code, code_verifier))
        return await sdk_exchange(client, code, code_verifier)

    monkeypatch.setattr(sdk.PortalClient, "exchange", observe)
    grant, double = call(
        exchange, answer(exchange_body()), answer(introspection_body(consumer_policy_revision=4))
    )
    assert exchanged == [(CODE, VERIFIER)]
    issued, inspected = double.requests
    assert len(double.requests) == 2
    assert issued.method == inspected.method == "POST"
    assert issued.url.host == inspected.url.host == "portal.example"
    assert issued.url.path == "/internal/v1/backend-sessions/exchange"
    assert inspected.url.path == "/internal/v1/backend-sessions/introspect"
    assert issued.headers["authorization"] == f"Bearer {SERVICE_KEY}"
    assert inspected.headers["authorization"] == f"Bearer {SERVICE_KEY}"
    assert "origin" not in issued.headers and "origin" not in inspected.headers
    assert "cookie" not in issued.headers and "cookie" not in inspected.headers
    assert json.loads(issued.content) == {"code": CODE, "code_verifier": VERIFIER}
    assert json.loads(inspected.content) == {"access_token": TOKEN}
    assert issued.extensions["timeout"] == {
        "connect": 5.0,
        "read": 5.0,
        "write": 5.0,
        "pool": 5.0,
    }
    assert inspected.extensions["timeout"] == {
        "connect": 2.0,
        "read": 2.0,
        "write": 2.0,
        "pool": 2.0,
    }
    assert type(grant) is DelegatedGrant
    assert grant.credential == PortalCredential(TOKEN)
    assert TOKEN not in repr(grant.credential)
    assert grant.owner == VerifiedOwner(
        TENANT, REGION, UUID(USER_ID), 4, datetime(2026, 11, 9, 4, 29, 55, tzinfo=UTC)
    )
    assert TOKEN not in repr(grant)


def test_introspection_delegates_the_saved_credential_to_the_sdk(monkeypatch):
    inspected = []
    sdk_introspect = sdk.PortalClient.introspect

    async def observe(client, credential):
        inspected.append(credential)
        return await sdk_introspect(client, credential)

    monkeypatch.setattr(sdk.PortalClient, "introspect", observe)
    double = Double(
        answer(exchange_body()),
        answer(introspection_body(consumer_policy_revision=4)),
        answer(introspection_body(consumer_policy_revision=5)),
    )

    async def scenario():
        client = build(double)
        try:
            grant = await exchange(client)
            inspected.clear()
            return await client.introspect(grant.credential)
        finally:
            await client.aclose()

    owner = asyncio.run(scenario())
    assert inspected == [sdk.PortalCredential(TOKEN)]
    assert [request.url.path.rsplit("/", 1)[-1] for request in double.requests] == [
        "exchange",
        "introspect",
        "introspect",
    ]
    assert owner == VerifiedOwner(
        TENANT, REGION, UUID(USER_ID), 5, datetime(2026, 11, 9, 4, 29, 55, tzinfo=UTC)
    )


def test_exchange_keeps_the_earliest_deadline_of_both_answers():
    grant, _ = call(
        exchange,
        answer(exchange_body(expires_at="2026-11-09T04:10:00+00:00")),
        answer(introspection_body(valid_until="2026-11-09T04:29:55Z")),
    )
    assert grant.owner.valid_until == datetime(2026, 11, 9, 4, 10, tzinfo=UTC)


@pytest.mark.parametrize("token", ["A" * 41 + "==", "a._~+/-" + "Z" * 504 + "="])
def test_exchange_preserves_opaque_bearers_with_trailing_padding(token):
    grant, double = call(
        exchange, answer(exchange_body(access_token=token)), answer(introspection_body())
    )
    assert grant.credential.value == token
    assert json.loads(double.requests[1].content) == {"access_token": token}


@pytest.mark.parametrize(
    "status,code,expected",
    [
        (401, "backend_session_code_invalid", PortalCodeInvalid),
        (401, "backend_delegation_expired", PortalSessionExpired),
        (401, "backend_parent_authority_invalid", PortalSessionRevoked),
        (401, "service_unauthorized", PortalUnavailable),
        (401, "backend_session_unknown", PortalUnavailable),
        (403, "backend_session_forbidden", PortalUnavailable),
        (403, "browser_access_forbidden", PortalUnavailable),
        (422, "backend_session_request_invalid", PortalUnavailable),
    ],
)
def test_exchange_distinguishes_identity_refusals_from_service_refusals(
    status, code, expected, monkeypatch
):
    observed = []
    sdk_exchange = sdk.PortalClient.exchange

    async def observe(client, *args):
        try:
            return await sdk_exchange(client, *args)
        except sdk.PortalError as error:
            observed.append(type(error))
            raise

    monkeypatch.setattr(sdk.PortalClient, "exchange", observe)
    error, double = refused(exchange, refusal(status, code))
    assert type(error) is expected
    assert error.__context__ is None and error.__cause__ is None
    assert observed == [getattr(sdk, expected.__name__)]
    assert len(double.requests) == 1


@pytest.mark.parametrize(
    "code,expected",
    [
        ("backend_delegation_expired", PortalSessionExpired),
        ("backend_parent_authority_invalid", PortalSessionRevoked),
        ("backend_session_code_invalid", PortalUnavailable),
        ("service_unauthorized", PortalUnavailable),
    ],
)
def test_introspection_distinguishes_expiry_and_revocation_from_service_refusals(code, expected):
    error, double = refused(introspect, refusal(401, code))
    assert type(error) is expected
    assert error.__context__ is None and error.__cause__ is None
    assert len(double.requests) == 1


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ReadTimeout("timed out"),
        httpx.ConnectError("refused"),
        httpx.RemoteProtocolError("server disconnected"),
    ],
)
def test_lost_answers_fail_closed_without_a_retry(failure):
    error, double = refused(exchange, failure)
    assert type(error) is PortalUnavailable
    assert error.retry_after is None
    assert len(double.requests) == 1


@pytest.mark.parametrize(
    "response,retry_after",
    [
        (
            answer(
                {"detail": {"code": "backend_session_rate_limited"}},
                429,
                headers={"Retry-After": "17"},
            ),
            17,
        ),
        (answer({"detail": {"code": "backend_session_rate_limited"}}, 429), None),
        (
            answer(
                {"detail": {"code": "backend_session_rate_limited"}},
                429,
                headers={"Retry-After": "soon"},
            ),
            None,
        ),
        (answer({"detail": {"code": "backend_session_unavailable"}}, 503), None),
        (
            answer(
                {"detail": {"code": "backend_session_unavailable"}},
                503,
                headers={"Retry-After": "5"},
            ),
            5,
        ),
        (answer(b"upstream failure", 500, content_type="text/plain"), None),
        (answer(b"{}", 502), None),
        (refusal(403, "service_unauthorized", headers={"Retry-After": "9"}), 9),
        (answer({"detail": {"code": "backend_delegation_expired"}}, 401, "text/plain"), None),
        (answer({"detail": {"code": "backend_delegation_expired", "extra": 1}}, 401), None),
        (answer({"detail": {"code": "backend_parent_authority_invalid"}, "extra": 1}, 401), None),
    ],
)
def test_dependency_failures_honor_retry_after(response, retry_after):
    error, double = refused(introspect, response)
    assert type(error) is PortalUnavailable
    assert error.retry_after == retry_after
    assert len(double.requests) == 1


@pytest.mark.parametrize(
    "last,retry_after",
    [
        (answer(b"{}", 503), None),
        (answer(b"{}", 503, headers={"Retry-After": "7"}), 7),
        (httpx.ReadTimeout("no response"), None),
    ],
)
def test_exchange_only_forwards_retry_after_from_the_failed_call(last, retry_after):
    issued = answer(exchange_body(), headers={"Retry-After": "19"})
    error, double = refused(exchange, issued, last)
    assert type(error) is PortalUnavailable
    assert error.retry_after == retry_after
    assert [request.url.path.rsplit("/", 1)[-1] for request in double.requests] == [
        "exchange",
        "introspect",
    ]


@pytest.mark.parametrize(
    "values,expected",
    [
        (["1"], 1),
        (["999999"], 999999),
        (["0"], None),
        (["01"], None),
        (["1000000"], None),
        (["-1"], None),
        (["Wed, 21 Oct 2015 07:28:00 GMT"], None),
        (["1", "17"], None),
    ],
)
def test_retry_after_accepts_only_one_bounded_delta(values, expected):
    response = httpx.Response(503, headers=[("Retry-After", value) for value in values])
    error, _ = refused(introspect, response)
    assert type(error) is PortalUnavailable
    assert error.retry_after == expected


def test_a_redirect_is_never_followed_with_the_service_bearer():
    redirect = httpx.Response(307, headers={"location": "https://elsewhere.example/introspect"})
    error, double = refused(introspect, redirect)
    assert type(error) is PortalUnavailable
    assert len(double.requests) == 1


def test_unusable_credentials_never_reach_the_portal(monkeypatch):
    def unexpected(*args):
        pytest.fail("unusable local bearer reached SDK")

    monkeypatch.setattr(sdk.PortalClient, "introspect", unexpected)
    error, double = refused(
        lambda client: client.introspect(PortalCredential("short")), answer(introspection_body())
    )
    assert type(error) is PortalSessionRevoked
    assert double.requests == []
    error, double = refused(lambda client: client.exchange("c" * 42, VERIFIER))
    assert type(error) is PortalCodeInvalid
    error, double = refused(lambda client: client.exchange(CODE, "v" * 42))
    assert type(error) is PortalCodeInvalid
    assert double.requests == []


@pytest.mark.parametrize(
    "payload",
    [
        exchange_body(region="eu"),
        exchange_body(tenant_id="other"),
        exchange_body(consumer_id="platform-kernel"),
        exchange_body(user_id="1A2B3C4D-1111-4111-8111-111111111111"),
        exchange_body(user_id="11111111111111111111111111111111"),
        exchange_body(user_id="{11111111-1111-4111-8111-111111111111}"),
        exchange_body(user_id=1111),
        exchange_body(schema_version=1),
        exchange_body(schema_version=2.0),
        exchange_body(schema_version="2"),
        exchange_body(schema_version=True),
        exchange_body(token_type="bearer"),
        exchange_body(token_type="Basic"),
        exchange_body(access_token="t" * 42),
        exchange_body(access_token="t" * 513),
        exchange_body(access_token="t" * 42 + " "),
        exchange_body(access_token="=" * 43),
        exchange_body(access_token="t" * 41 + "=x"),
        exchange_body(consumer_policy_revision=0),
        exchange_body(consumer_policy_revision=-1),
        exchange_body(consumer_policy_revision=3.0),
        exchange_body(consumer_policy_revision=True),
        exchange_body(consumer_policy_revision="3"),
        exchange_body(consumer_policy_revision=2**53),
        exchange_body(expires_at="2026-11-09T04:30:00"),
        exchange_body(expires_at="2026-11-09T04:30:00+03:00"),
        exchange_body(expires_at="2026-02-30T04:30:00Z"),
        exchange_body(expires_at="2026-11-09T04:30:00z"),
        exchange_body(expires_at=1794000000),
        {**exchange_body(), "unexpected": "field"},
        {key: value for key, value in exchange_body().items() if key != "region"},
        duplicate_region(exchange_body()),
        b"[]",
        b"not json",
        b'{"schema_version": NaN}',
        b"{}",
    ],
)
def test_exchange_refuses_every_answer_that_is_not_strict_v2(payload):
    error, double = refused(exchange, answer(payload))
    assert type(error) is PortalUnavailable
    assert len(double.requests) == 1


@pytest.mark.parametrize(
    "payload",
    [
        introspection_body(region="eu"),
        introspection_body(tenant_id="other"),
        introspection_body(consumer_id="platform-kernel"),
        introspection_body(user_id="1A2B3C4D-1111-4111-8111-111111111111"),
        introspection_body(schema_version=2.0),
        introspection_body(consumer_policy_revision=0),
        introspection_body(consumer_policy_revision=2**53),
        introspection_body(valid_until="2026-11-09T04:29:55"),
        {**introspection_body(), "access_token": TOKEN},
        {key: value for key, value in introspection_body().items() if key != "valid_until"},
        duplicate_region(introspection_body()),
    ],
)
def test_introspection_refuses_every_answer_that_is_not_strict_v2(payload):
    error, double = refused(introspect, answer(payload))
    assert type(error) is PortalUnavailable
    assert len(double.requests) == 1


@pytest.mark.parametrize("content_type", ["text/html", "application/octet-stream", ""])
def test_a_non_json_success_never_becomes_an_owner(content_type):
    error, double = refused(introspect, answer(introspection_body(), content_type=content_type))
    assert type(error) is PortalUnavailable
    assert len(double.requests) == 1


class ResponseStream(httpx.AsyncByteStream):
    def __init__(self):
        self.chunks = 0
        self.closed = False

    async def __aiter__(self):
        for _ in range(64):
            self.chunks += 1
            yield b" " * 8192

    async def aclose(self):
        self.closed = True


def test_portal_transport_keeps_sdk_network_defaults(monkeypatch):
    configured = []
    transports = []
    sdk_init = sdk.PortalClient.__init__
    transport_init = httpx.AsyncHTTPTransport.__init__
    client_init = httpx.AsyncClient.__init__

    def observe_sdk(client, **options):
        configured.append(options["transport"])
        sdk_init(client, **options)

    def observe_transport(transport, *, verify=True, trust_env=True, retries=0, **options):
        transports.append((verify, trust_env, retries))
        transport_init(transport, verify=verify, trust_env=trust_env, retries=retries, **options)

    def observe_httpx(client, *, follow_redirects=False, trust_env=True, **options):
        assert not follow_redirects
        assert not trust_env
        client_init(client, follow_redirects=follow_redirects, trust_env=trust_env, **options)

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setattr(sdk.PortalClient, "__init__", observe_sdk)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "__init__", observe_transport)
    monkeypatch.setattr(httpx.AsyncClient, "__init__", observe_httpx)
    client = portal.PortalClient(
        api_url="https://portal.example",
        authorize_url="https://portal.example/ru/backend/authorize",
        service_key=SERVICE_KEY,
        consumer_id=CONSUMER,
        tenant_id=TENANT,
        region=REGION,
    )
    asyncio.run(client.aclose())
    assert len(configured) == 1 and isinstance(configured[0], httpx.AsyncBaseTransport)
    assert transports == [(True, False, 0)]


@pytest.mark.parametrize("status,expected_chunks", [(200, 3), (401, 3), (503, 0)])
def test_portal_limits_reads_and_always_closes_responses(status, expected_chunks):
    stream = ResponseStream()
    headers = {"Content-Type": "application/json", "Retry-After": "7"}
    error, _ = refused(introspect, httpx.Response(status, headers=headers, stream=stream))
    assert type(error) is PortalUnavailable
    assert error.retry_after == 7
    assert stream.closed
    assert stream.chunks == expected_chunks


def test_portal_response_limit_applies_to_decoded_bytes():
    payload = json.dumps(introspection_body()).encode().ljust(16_384)
    owner, _ = call(introspect, answer(payload))
    assert isinstance(owner, VerifiedOwner)
    compressed = gzip.compress(payload + b" ")
    assert len(compressed) < 16_384
    error, _ = refused(introspect, answer(compressed, headers={"Content-Encoding": "gzip"}))
    assert type(error) is PortalUnavailable


def test_body_read_shares_the_call_deadline_and_closes_on_timeout():
    class Stalled(ResponseStream):
        async def __aiter__(self):
            yield b"{"
            await asyncio.Event().wait()

    async def scenario():
        stream = Stalled()
        response = httpx.Response(200, headers={"Content-Type": "application/json"}, stream=stream)
        client = build(Double(response), introspect_timeout=0.1)
        try:
            with pytest.raises(PortalUnavailable):
                await asyncio.wait_for(introspect(client), timeout=2)
            assert stream.closed
        finally:
            await client.aclose()

    asyncio.run(scenario())


def test_inconsistent_answers_fail_closed():
    error, double = refused(
        exchange, answer(exchange_body()), answer(introspection_body(user_id=OTHER_USER_ID))
    )
    assert type(error) is PortalUnavailable
    assert len(double.requests) == 2
    error, _ = refused(
        exchange,
        answer(exchange_body(consumer_policy_revision=5)),
        answer(introspection_body(consumer_policy_revision=4)),
    )
    assert type(error) is PortalUnavailable


def test_an_introspection_refusal_after_exchange_still_refuses_the_login():
    error, double = refused(
        exchange, answer(exchange_body()), refusal(401, "backend_parent_authority_invalid")
    )
    assert type(error) is PortalSessionRevoked
    assert len(double.requests) == 2


def test_no_refusal_or_success_carries_a_secret(caplog):
    caplog.set_level(logging.DEBUG)
    secrets = (SERVICE_KEY, TOKEN, CODE, VERIFIER)
    grant, _ = call(exchange, answer(exchange_body()), answer(introspection_body()))
    error, _ = refused(introspect, refusal(401, "backend_delegation_expired"))
    unavailable, _ = refused(introspect, httpx.ReadTimeout("timed out"))
    for text in (repr(grant), str(error), repr(error), str(unavailable), repr(unavailable)):
        assert not any(secret in text for secret in secrets), text
    assert not any(secret in record.getMessage() for record in caplog.records for secret in secrets)


def test_pkce_challenge_matches_the_published_example():
    assert pkce_challenge(VERIFIER) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_authorization_carries_exactly_the_four_parameters_without_a_callback():
    client = build(Double())
    attempt = client.begin()
    asyncio.run(client.aclose())
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", attempt.state)
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", attempt.code_challenge)
    assert re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", attempt.code_verifier)
    assert pkce_challenge(attempt.code_verifier) == attempt.code_challenge
    assert attempt.code_verifier not in repr(attempt)
    url = urlsplit(attempt.authorize_url)
    assert (url.scheme, url.netloc, url.path, url.fragment) == (
        "https",
        "portal.example",
        "/ru/backend/authorize",
        "",
    )
    assert parse_qs(url.query, strict_parsing=True) == {
        "consumer_id": [CONSUMER],
        "state": [attempt.state],
        "code_challenge": [attempt.code_challenge],
        "code_challenge_method": ["S256"],
    }


def test_every_login_attempt_is_new():
    client = build(Double(), authorize_url="https://portal.example/en/backend/authorize")
    first, second = client.begin(), client.begin()
    asyncio.run(client.aclose())
    assert (first.state, first.code_verifier) != (second.state, second.code_verifier)


@pytest.mark.parametrize(
    "overrides",
    [
        {"api_url": "https://portal.example/internal"},
        {"api_url": "https://portal.example?tenant=anytoolai"},
        {"api_url": "https://user:secret@portal.example"},
        {"api_url": "http://portal.example"},
        {"api_url": "ftp://portal.example"},
        {"api_url": "portal.example"},
        {"api_url": "https://portal.example/#fragment"},
        {"authorize_url": "https://portal.example/ru/backend/authorize?next=/"},
        {"authorize_url": "https://portal.example"},
        {"authorize_url": "http://portal.example/ru/backend/authorize"},
        {"service_key": ""},
        {"service_key": " padded "},
        {"exchange_timeout": 0},
        {"introspect_timeout": 31},
    ],
)
def test_the_client_refuses_an_unusable_destination_credential_or_timeout(overrides):
    with pytest.raises(ValueError):
        build(Double(), **overrides)


def test_client_begin_returns_the_configured_authorize_page():
    attempt = build(Double()).begin()
    assert attempt.authorize_url.startswith("https://portal.example/ru/backend/authorize?")


@pytest.mark.parametrize("api_url", ["http://127.0.0.1:8080", "https://portal.example/"])
def test_a_local_stand_may_use_plain_http_on_loopback(api_url):
    double = Double(answer(introspection_body()))

    async def scenario():
        client = build(double, api_url=api_url)
        try:
            return await introspect(client)
        finally:
            await client.aclose()

    assert isinstance(asyncio.run(scenario()), VerifiedOwner)
    assert str(double.requests[0].url) == (
        api_url.rstrip("/") + "/internal/v1/backend-sessions/introspect"
    )


def test_portal_response_cannot_attach_cookies_to_the_next_request():
    _, double = call(
        exchange,
        answer(exchange_body(), headers={"Set-Cookie": "session=synthetic; Path=/"}),
        answer(introspection_body()),
    )
    assert "cookie" not in double.requests[1].headers
