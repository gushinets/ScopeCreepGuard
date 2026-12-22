"""Controlled AnyToolAI Payment Portal stand over real HTTP for container checks.

The stand answers the V2 backend-session endpoints of the Portal contract and
exposes test-only control endpoints under `/__stand`. It never imports product
code: the wire format is implemented independently, so a product parser mistake
cannot be masked by a shared implementation. One-time codes, PKCE S256, expiry
and parent revocation are explicit, and every server-side call must carry the
service credential without browser context.
"""

import argparse
import base64
import hashlib
import json
import re
import secrets
import threading
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4

EXCHANGE_PATH = "/internal/v1/backend-sessions/exchange"
INTROSPECT_PATH = "/internal/v1/backend-sessions/introspect"
CONTROL_PREFIX = "/__stand"
CODE_TTL = timedelta(seconds=60)
DELEGATION_TTL = timedelta(minutes=30)
MAX_BODY = 16_384
OPAQUE = re.compile(r"^[A-Za-z0-9_-]{43}$")
VERIFIER = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")


class Refusal(Exception):
    """One typed refusal of the stand; it never carries a credential or a token."""

    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status, self.code = status, code


def _challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _instant(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


class Stand:
    """Server-side state of one synthetic Portal contour."""

    def __init__(self, *, service_key, consumer_id, tenant_id, region, authorize_url):
        self.service_key = service_key
        self.consumer_id = consumer_id
        self.tenant_id = tenant_id
        self.region = region
        self.authorize_url = authorize_url
        self.lock = threading.Lock()
        self.accounts: dict[str, dict] = {}
        self.codes: dict[str, dict] = {}
        self.tokens: dict[str, dict] = {}
        self.calls = {"exchange": 0, "introspect": 0}

    def now(self) -> datetime:
        return datetime.now(UTC)

    def account(self) -> dict:
        user_id = str(uuid4())
        self.accounts[user_id] = {"revision": 1, "revoked": False}
        return {"userId": user_id, "revision": 1}

    def set_revoked(self, user_id: object, revoked: bool) -> dict:
        account = self.accounts.get(user_id) if isinstance(user_id, str) else None
        if account is None:
            raise Refusal(404, "unknown_account")
        account["revoked"] = revoked
        return {"userId": user_id, "revoked": revoked}

    def authorize(self, authorize_url: object, user_id: object) -> dict:
        """Play the browser step: validate the page and issue one short-lived code."""
        if not isinstance(authorize_url, str) or not isinstance(user_id, str):
            raise Refusal(400, "invalid_authorize_request")
        expected = urlsplit(self.authorize_url)
        url = urlsplit(authorize_url)
        if (url.scheme, url.netloc, url.path) != (expected.scheme, expected.netloc, expected.path):
            raise Refusal(400, "unexpected_authorize_page")
        try:
            pairs = parse_qsl(url.query, keep_blank_values=True, strict_parsing=True)
        except ValueError:
            raise Refusal(400, "malformed_authorize_query") from None
        params = dict(pairs)
        if len(pairs) != 4 or set(params) != {
            "consumer_id",
            "state",
            "code_challenge",
            "code_challenge_method",
        }:
            raise Refusal(400, "unexpected_authorize_parameters")
        if params["consumer_id"] != self.consumer_id:
            raise Refusal(400, "unexpected_authorize_consumer")
        if params["code_challenge_method"] != "S256":
            raise Refusal(400, "unexpected_challenge_method")
        if not OPAQUE.fullmatch(params["state"]) or not OPAQUE.fullmatch(params["code_challenge"]):
            raise Refusal(400, "unexpected_authorize_entropy")
        if user_id not in self.accounts:
            raise Refusal(404, "unknown_account")
        code = secrets.token_urlsafe(32)
        self.codes[code] = {
            "state": params["state"],
            "challenge": params["code_challenge"],
            "user_id": user_id,
            "expires_at": self.now() + CODE_TTL,
        }
        return {"code": code, "state": params["state"]}

    def exchange(self, body: object) -> dict:
        if not isinstance(body, dict) or set(body) != {"code", "code_verifier"}:
            raise Refusal(422, "backend_session_request_invalid")
        code, verifier = body["code"], body["code_verifier"]
        if not isinstance(code, str) or not isinstance(verifier, str):
            raise Refusal(422, "backend_session_request_invalid")
        # One-time: any redemption attempt spends the code, including a wrong verifier.
        issued = self.codes.pop(code, None)
        now = self.now()
        if (
            issued is None
            or now >= issued["expires_at"]
            or not VERIFIER.fullmatch(verifier)
            or _challenge(verifier) != issued["challenge"]
        ):
            raise Refusal(401, "backend_session_code_invalid")
        account = self.accounts[issued["user_id"]]
        if account["revoked"]:
            raise Refusal(401, "backend_parent_authority_invalid")
        token = secrets.token_urlsafe(48)
        expires_at = now + DELEGATION_TTL
        self.tokens[token] = {"user_id": issued["user_id"], "expires_at": expires_at}
        return {
            "schema_version": 2,
            "access_token": token,
            "token_type": "Bearer",
            "consumer_id": self.consumer_id,
            "consumer_policy_revision": account["revision"],
            "tenant_id": self.tenant_id,
            "region": self.region,
            "user_id": issued["user_id"],
            "expires_at": _instant(expires_at),
        }

    def introspect(self, body: object) -> dict:
        if not isinstance(body, dict) or set(body) != {"access_token"}:
            raise Refusal(422, "backend_session_request_invalid")
        token = body["access_token"]
        delegation = self.tokens.get(token) if isinstance(token, str) else None
        if delegation is None:
            raise Refusal(401, "backend_parent_authority_invalid")
        account = self.accounts[delegation["user_id"]]
        if account["revoked"]:
            raise Refusal(401, "backend_parent_authority_invalid")
        if self.now() >= delegation["expires_at"]:
            raise Refusal(401, "backend_delegation_expired")
        return {
            "schema_version": 2,
            "consumer_id": self.consumer_id,
            "consumer_policy_revision": account["revision"],
            "tenant_id": self.tenant_id,
            "region": self.region,
            "user_id": delegation["user_id"],
            "valid_until": _instant(delegation["expires_at"]),
        }


class StandServer(ThreadingHTTPServer):
    daemon_threads = True


class Handler(BaseHTTPRequestHandler):
    server_version = "portal-stand"
    sys_version = ""

    def log_message(self, *args) -> None:
        """Keep container logs free of request noise and of every request detail."""
        return

    def do_GET(self) -> None:
        stand = self.server.stand
        path = urlsplit(self.path).path
        if path == CONTROL_PREFIX + "/health":
            self._answer(200, {"status": "ok"})
            return
        if path == CONTROL_PREFIX + "/calls":
            with stand.lock:
                self._answer(200, dict(stand.calls))
            return
        self._answer(404, {"detail": {"code": "backend_session_request_invalid"}})

    def do_POST(self) -> None:
        stand = self.server.stand
        path = urlsplit(self.path).path
        raw = self._read()
        if path.startswith(CONTROL_PREFIX):
            self._control(path, raw)
            return
        if path not in {EXCHANGE_PATH, INTROSPECT_PATH}:
            self._answer(404, {"detail": {"code": "backend_session_request_invalid"}})
            return
        refusal = self._service_refusal()
        if refusal is not None:
            self._answer(refusal[0], refusal[1])
            return
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = None
        with stand.lock:
            try:
                if path == EXCHANGE_PATH:
                    payload = stand.exchange(body)
                    stand.calls["exchange"] += 1
                else:
                    payload = stand.introspect(body)
                    stand.calls["introspect"] += 1
            except Refusal as refusal:
                self._answer(refusal.status, {"detail": {"code": refusal.code}})
                return
        self._answer(200, payload)

    def _read(self) -> bytes:
        try:
            length = int(self.headers.get("content-length") or 0)
        except ValueError:
            return b""
        if length <= 0 or length > MAX_BODY:
            return b""
        return self.rfile.read(length)

    def _service_refusal(self) -> tuple[int, dict] | None:
        stand = self.server.stand
        if self.command != "POST":
            return 403, {"detail": {"code": "browser_access_forbidden"}}
        if self.headers.get("origin") or self.headers.get("cookie"):
            return 403, {"detail": {"code": "browser_access_forbidden"}}
        if self.headers.get("authorization") != "Bearer " + stand.service_key:
            return 401, {"detail": {"code": "service_unauthorized"}}
        if not (self.headers.get("content-type") or "").startswith("application/json"):
            return 422, {"detail": {"code": "backend_session_request_invalid"}}
        return None

    def _control(self, path: str, raw: bytes) -> None:
        stand = self.server.stand
        try:
            body = json.loads(raw) if raw else {}
        except ValueError:
            body = None
        if not isinstance(body, dict):
            self._answer(400, {"detail": {"code": "invalid_control_request"}})
            return
        with stand.lock:
            try:
                if path == CONTROL_PREFIX + "/account":
                    self._answer(200, stand.account())
                elif path == CONTROL_PREFIX + "/authorize":
                    self._answer(200, stand.authorize(body.get("authorizeUrl"), body.get("userId")))
                elif path == CONTROL_PREFIX + "/revoke":
                    self._answer(200, stand.set_revoked(body.get("userId"), True))
                elif path == CONTROL_PREFIX + "/restore":
                    self._answer(200, stand.set_revoked(body.get("userId"), False))
                else:
                    self._answer(404, {"detail": {"code": "unknown_control_endpoint"}})
            except Refusal as refusal:
                self._answer(refusal.status, {"detail": {"code": refusal.code}})

    def _answer(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def control(host: str, port: int, path: str, body: str | None) -> dict:
    """Answer one control request against a running stand and return its answer."""
    data = body.encode("utf-8") if body is not None else None
    request = urllib.request.Request(
        f"http://{host}:{port}{path}",
        data=data,
        method="POST" if data is not None else "GET",
        headers={"Content-Type": "application/json"} if data is not None else {},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=10) as response:
            return {"status": response.status, "body": json.loads(response.read() or b"{}")}
    except urllib.error.HTTPError as error:
        return {"status": error.code, "body": json.loads(error.read() or b"{}")}


def main() -> None:
    parser = argparse.ArgumentParser(description="Controlled AnyToolAI Payment Portal stand")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--service-key", default="synthetic-portal-service-key")
    parser.add_argument("--consumer-id", default="scope-creep-guard")
    parser.add_argument("--tenant-id", default="anytoolai")
    parser.add_argument("--region", default="ru")
    parser.add_argument("--authorize-url", default="")
    parser.add_argument("--control", help="Answer one control request and exit")
    parser.add_argument("--body", help="JSON body of the control request")
    arguments = parser.parse_args()
    if arguments.control:
        print(
            json.dumps(control(arguments.host, arguments.port, arguments.control, arguments.body))
        )
        return
    if not arguments.authorize_url:
        parser.error("--authorize-url is required to serve")
    server = StandServer((arguments.host, arguments.port), Handler)
    server.stand = Stand(
        service_key=arguments.service_key,
        consumer_id=arguments.consumer_id,
        tenant_id=arguments.tenant_id,
        region=arguments.region,
        authorize_url=arguments.authorize_url,
    )
    print(f"portal_stand_ready {arguments.host}:{arguments.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
