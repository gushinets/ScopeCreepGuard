"""Exercise the actual static image against an owned deterministic HTTP upstream."""

import argparse
import json
import socket
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
from portal_tls import untrusted_tls
from verify_any641_runtime import docker

MANIFEST = "/internal/v1/capability-manifest"
INVALIDATION = "/internal/v1/access-invalidations"
MANIFEST_QUERY = "?tenant_id=anytoolai&region=ru"
MANIFEST_IN = "synthetic-proxy-in-" + "i" * 32
MANIFEST_OUT = "synthetic-proxy-out-" + "o" * 32
PRIVATE_MARKER = "synthetic-proxy-private"
PRIVATE_VALUES = (MANIFEST_IN, MANIFEST_OUT, PRIVATE_MARKER)


def check_manifest_response(response, case):
    assert "no-store" in response.headers.get("cache-control", ""), case
    assert "<html" not in response.text.lower(), case
    assert not any(name.startswith("access-control-allow-") for name in response.headers), case
    assert not any(marker in response.text + str(response.headers) for marker in PRIVATE_VALUES), (
        case
    )
    return response.json()


def verify_manifest_proxy(client, origin, identifier, calls, image):
    headers = {"Authorization": f"Bearer {MANIFEST_IN}"}
    path = MANIFEST + MANIFEST_QUERY
    before = len(calls)

    def check(response, status, case):
        assert response.status_code == status, case
        body = check_manifest_response(response, case)
        if status in {401, 403}:
            assert body == {"error": "refused"}, case
        return body

    first = check(
        client.get(
            path,
            headers=headers
            | {
                "Cookie": f"private={PRIVATE_MARKER}",
                "X-Test": PRIVATE_MARKER,
                "X-Forwarded-Host": PRIVATE_MARKER,
            },
        ),
        200,
        "E01/E02 valid request",
    )
    assert calls[-1][:2] == ("GET", path)
    assert calls[-1][2].get_all("Authorization") == [headers["Authorization"]]
    assert {name.lower() for name in calls[-1][2]} == {"host", "authorization"}
    check(client.get(path), 401, "E01 no injection")
    assert calls[-1][2].get_all("Authorization") is None
    check(
        client.get(path, headers={"Authorization": f"Bearer {MANIFEST_OUT}"}), 401, "E02 wrong key"
    )
    for query in (f"?tenant_id={PRIVATE_MARKER}&region=ru", "?tenant_id=anytoolai&region=eu"):
        check(client.get(MANIFEST + query, headers=headers), 403, "E02 foreign scope")
    fresh = check(client.get(path, headers=headers), 200, "E02 fresh result")
    assert fresh["generated_at"] != first["generated_at"] and len(calls) == before + 6
    for query in ("&tenant_id=anytoolai", "&region=ru"):
        check(client.get(path + query, headers=headers), 400, "E03 duplicate scope")
        assert calls[-1][1] == path + query
    address = urlsplit(origin)
    for first_key, second_key in (
        (MANIFEST_IN, MANIFEST_IN),
        (MANIFEST_IN, MANIFEST_OUT),
        (MANIFEST_OUT, MANIFEST_IN),
    ):
        before = len(calls)
        with socket.create_connection((address.hostname, address.port), timeout=5) as raw:
            raw.sendall(
                (
                    f"GET {path}&private={PRIVATE_MARKER} HTTP/1.1\r\nHost: app.test\r\n"
                    f"Authorization: Bearer {first_key}\r\nauthorization: Bearer {second_key}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode()
            )
            with raw.makefile("rb") as stream:
                wire = stream.read().decode().lower()
        assert wire.split()[1] in {"400", "401"}
        assert "cache-control:" in wire and "no-store" in wire
        assert not any(marker in wire for marker in ("access-control-allow-", *PRIVATE_VALUES))
        if len(calls) != before:
            observed = calls[-1][2].get_all("Authorization")
            assert len(observed) > 1 or "," in observed[0], "E03 collapsed Authorization"
    for supplied_origin in ("https://app.test", f"https://{PRIVATE_MARKER}.test"):
        check(client.get(path, headers=headers | {"Origin": supplied_origin}), 403, "E04 Origin")
        assert calls[-1][2].get_all("Origin") == [supplied_origin]
    check(
        client.options(
            path,
            headers={
                "Origin": "https://app.test",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "Authorization",
            },
        ),
        405,
        "E04 preflight",
    )
    assert calls[-1][0] == "OPTIONS"
    before = len(calls)
    check(
        client.get(path + f"&disconnect={PRIVATE_MARKER}", headers=headers), 502, "E05 connection"
    )
    assert len(calls) == before + 1
    nginx = docker("exec", identifier, "nginx", "-T")
    block = nginx.split("location = " + MANIFEST, 1)[1].split("\n    }", 1)[0]
    for directive in (
        "proxy_ssl_verify on",
        "proxy_ssl_server_name on",
        "proxy_cache off",
        "proxy_next_upstream off",
    ):
        assert directive in block, "E05 " + directive
    diagnostics = [
        container_logs(identifier),
        docker("inspect", identifier).encode(),
        docker("history", "--no-trunc", image).encode(),
        subprocess.check_output(
            [
                "docker",
                "exec",
                identifier,
                "sh",
                "-c",
                "find /usr/share/nginx/html -type f -exec cat {} +",
            ]
        ),
    ]
    for data in diagnostics:
        assert not any(
            marker.encode() in data for marker in (*PRIVATE_VALUES, "SCOPE_GUARD_PORTAL_")
        ), "E06: private marker appeared in diagnostics or static files"
    before = len(calls)
    for neighbor in ("/internal/v1/unknown", MANIFEST + "/", MANIFEST + "/other"):
        check(client.get(neighbor, headers=headers), 404, "E07 adjacent paths")
    assert len(calls) == before
    return 7


def verify_manifest_upstream_failures(image, bind_host):
    with socket.socket() as unavailable:
        unavailable.bind((bind_host, 0))
        with static_image(
            image, f"http://host.docker.internal:{unavailable.getsockname()[1]}", bind_host
        ) as (
            origin,
            identifier,
        ):
            assert_manifest_upstream_failure(origin, identifier)
    with tempfile.TemporaryDirectory(prefix="scg-manifest-tls-") as directory:
        context, _ = untrusted_tls(Path(directory), "host.docker.internal")
        with ThreadingHTTPServer((bind_host, 0), BaseHTTPRequestHandler) as peer:
            peer.socket = context.wrap_socket(peer.socket, server_side=True)
            thread = threading.Thread(target=peer.serve_forever, daemon=True)
            thread.start()
            try:
                with static_image(
                    image, f"https://host.docker.internal:{peer.server_port}", bind_host
                ) as (
                    origin,
                    identifier,
                ):
                    assert_manifest_upstream_failure(origin, identifier)
            finally:
                peer.shutdown()
                thread.join(timeout=5)


def assert_manifest_upstream_failure(origin, identifier):
    with httpx.Client(base_url=origin, trust_env=False) as client:
        response = client.get(
            MANIFEST + MANIFEST_QUERY + f"&private={PRIVATE_MARKER}",
            headers={"Authorization": f"Bearer {MANIFEST_IN}"},
        )
        assert 500 <= response.status_code < 600
        check_manifest_response(response, "E05/E06 upstream unavailable")
        refused = client.post(
            INVALIDATION,
            json={"private": PRIVATE_MARKER},
            headers={"Authorization": f"Bearer {MANIFEST_IN}"},
        )
        assert 500 <= refused.status_code < 600
        assert refused.headers["Cache-Control"] == "no-store"
        logs = container_logs(identifier)
        assert not any(marker.encode() in logs for marker in PRIVATE_VALUES)


def container_logs(identifier):
    return subprocess.check_output(["docker", "logs", identifier], stderr=subprocess.STDOUT)


@contextmanager
def static_image(image, upstream, bind_host, edge=""):
    token = uuid4().hex
    # Docker Desktop already routes this name to the host's loopback.
    host_mapping = (
        [] if bind_host == "127.0.0.1" else ["--add-host", f"host.docker.internal:{bind_host}"]
    )
    identifier = docker(
        "run",
        "--rm",
        "-d",
        "--label",
        "scope-guard.disposable=" + token,
        "-e",
        "SCOPE_GUARD_API_ORIGIN=" + upstream,
        "-e",
        "SCOPE_GUARD_EDGE_PROXY_CIDRS=" + edge,
        *host_mapping,
        "-p",
        "127.0.0.1::3000",
        image,
    )
    try:
        port = docker("port", identifier, "3000/tcp").rsplit(":", 1)[1]
        origin = "http://127.0.0.1:" + port
        with httpx.Client(trust_env=False) as client:
            for _ in range(100):
                try:
                    if client.get(origin + "/health/live").status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.1)
            else:
                raise RuntimeError("Static image failed startup: " + docker("logs", identifier))
        yield origin, identifier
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="scope-guard-react-migration:check")
    args = parser.parse_args()
    bind_host = "127.0.0.1"
    if docker("info", "--format", "{{.OperatingSystem}}") != "Docker Desktop":
        configurations = json.loads(
            docker("network", "inspect", "bridge", "--format", "{{json .IPAM.Config}}")
        )
        bind_host = next(
            config["Gateway"]
            for config in configurations
            if config.get("Gateway") and ip_address(config["Gateway"]).version == 4
        )
    calls = []
    manifest_calls = []
    invalidation_calls = []
    cancel_started = threading.Event()
    cancelled = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            self.do_POST()

        def do_PUT(self):
            self.do_POST()

        def do_PATCH(self):
            self.do_POST()

        def do_DELETE(self):
            self.do_POST()

        def do_OPTIONS(self):
            self.do_POST()

        def do_POST(self):
            if self.path == INVALIDATION:
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                invalidation_calls.append((body, self.headers))
                if self.headers.get("Origin"):
                    status = 403
                elif self.headers.get_all("Authorization") != [f"Bearer {MANIFEST_IN}"]:
                    status = 401
                else:
                    status = 503 if json.loads(body)["access_revision"] == 9 else 204
                self.send_response(status)
                self.end_headers()
                return
            if urlsplit(self.path).path == MANIFEST:
                manifest_calls.append((self.command, self.path, self.headers))
                query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                if "disconnect" in query:
                    return
                if self.command != "GET":
                    status = 405
                elif self.headers.get_all("Authorization") != [f"Bearer {MANIFEST_IN}"]:
                    status = 401
                elif any(len(query.get(field, [])) != 1 for field in ("tenant_id", "region")):
                    status = 400
                elif self.headers.get_all("Origin") or query != {
                    "tenant_id": ["anytoolai"],
                    "region": ["ru"],
                }:
                    status = 403
                else:
                    status = 200
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(
                    json.dumps(
                        {"generated_at": len(manifest_calls)}
                        if status == 200
                        else {"error": "refused"}
                    ).encode()
                )
                return
            if self.path == "/api/cancel":
                cancel_started.set()
                self.connection.settimeout(5)
                try:
                    if self.connection.recv(1) == b"":
                        cancelled.set()
                except ConnectionResetError:
                    cancelled.set()
                return
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if self.headers.get("Transfer-Encoding") == "chunked":
                parts = []
                while size := int(self.rfile.readline().strip(), 16):
                    parts.append(self.rfile.read(size))
                    self.rfile.read(2)
                self.rfile.readline()
                body = b"".join(parts)
            calls.append((self.command, self.path, dict(self.headers), body))
            if self.path.startswith("/api/disconnect"):
                self.connection.close()
                return
            status = (
                429
                if self.path.startswith("/api/rate")
                else 307
                if self.path.startswith("/api/redirect")
                else 200
            )
            self.send_response(status)
            self.send_header(
                "Content-Type",
                "application/pdf" if self.path.startswith("/api/pdf") else "application/json",
            )
            self.send_header("Content-Disposition", 'attachment; filename="change-order-test.pdf"')
            self.send_header("Set-Cookie", "scg_session=synthetic; Path=/; HttpOnly; SameSite=lax")
            self.send_header("Set-Cookie", "scg_browser=browser; Path=/; HttpOnly; SameSite=lax")
            self.send_header("Retry-After", "30")
            self.send_header("X-Request-ID", self.headers.get("X-Request-ID", "upstream"))
            if self.path == "/api/auth/me":
                self.send_header("X-SCG-Logout-Target", "a" * 64)
            if status == 307:
                self.send_header("Location", "https://external.invalid/")
            self.end_headers()
            self.wfile.write(
                b"%PDF-\x00\xff"
                if self.path.startswith("/api/pdf")
                else b'{"error":"errors.requestFailed"}'
            )

    server = ThreadingHTTPServer((bind_host, 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    checks = 0
    try:
        with static_image(
            args.image, f"http://host.docker.internal:{server.server_port}", bind_host
        ) as (
            origin,
            identifier,
        ):
            with httpx.Client(base_url=origin, trust_env=False, follow_redirects=False) as client:
                checks += verify_manifest_proxy(
                    client, origin, identifier, manifest_calls, args.image
                )
                for revision, extra, status in (
                    (8, {}, 204),
                    (8, {"Origin": "https://browser.example"}, 403),
                    (8, {"Authorization": ""}, 401),
                    (9, {}, 503),
                ):
                    payload = {
                        "schema_version": 1,
                        "tenant_id": "anytoolai",
                        "region": "ru",
                        "user_id": "a11aaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                        "access_revision": revision,
                    }
                    headers = {"Authorization": f"Bearer {MANIFEST_IN}", **extra}
                    before = len(invalidation_calls)
                    response = client.post(INVALIDATION, json=payload, headers=headers)
                    assert response.status_code == status, "DEV-1062 C07 invalidation status"
                    assert len(invalidation_calls) == before + 1
                    body, received = invalidation_calls[-1]
                    assert body == response.request.content
                    assert received.get_all("Content-Type") == ["application/json"]
                    for field in ("Origin", "Authorization"):
                        assert received.get_all(field, []) == (
                            [headers[field]] if headers.get(field) else []
                        )
                    assert "no-store" in response.headers["Cache-Control"]
                    assert not any(
                        key.startswith("access-control-allow-") for key in response.headers
                    )
                    assert status != 204 or not response.content
                    checks += 1
                before = len(invalidation_calls)
                for method, path in (
                    ("GET", INVALIDATION),
                    ("PUT", INVALIDATION),
                    ("POST", INVALIDATION + "/"),
                    ("POST", "/internal/v1//access-invalidations"),
                    ("POST", "/internal/v1/%61ccess-invalidations"),
                    ("POST", "/internal/v1/unknown"),
                ):
                    response = client.request(method, path)
                    expected = (404, 405) if path == INVALIDATION else (404,)
                    assert response.status_code in expected, "DEV-1062 C08 exact path and method"
                assert len(invalidation_calls) == before
                assert not calls, "E07 unexpected forwarding outside the exact manifest path"
                for path in [
                    "/",
                    "/login",
                    "/forgot-password",
                    "/reset-password",
                    "/projects/new",
                    "/projects/id/edit?draft=old",
                    "/history",
                    "/drafts",
                ]:
                    response = client.get(path)
                    assert response.status_code == 200 and '<div id="root">' in response.text
                    assert response.headers["cache-control"] == "no-store"
                    assert response.headers["referrer-policy"] == "no-referrer"
                    checks += 1
                assert client.get("/assets/missing.js").status_code == 404
                checks += 1
                target = client.get("/api/auth/me").headers["X-SCG-Logout-Target"]
                client.post("/api/auth/logout", headers={"X-SCG-Logout-Target": target})
                assert calls[-1][2].get("X-SCG-Logout-Target") == target
                checks += 1
                for method, path in [
                    ("GET", "/api"),
                    ("GET", "/api/unknown"),
                    ("GET", "/api" + MANIFEST),
                    ("POST", "/api/v2/projects?keep=yes"),
                    ("PUT", "/api/v2/drafts/id"),
                    ("PATCH", "/api/projects/id"),
                    ("DELETE", "/api/projects/id"),
                ]:
                    response = client.request(
                        method,
                        path,
                        content=b"raw \xf0\x9f\x98\x80",
                        headers={
                            "Cookie": "scg_session=owner; locale=ru",
                            "X-SCG-Owner": "expected-owner",
                            "Origin": "https://app.test",
                            "Content-Type": "application/json",
                            "X-Request-ID": "correlation",
                            "Idempotency-Key": "same-key",
                            "Authorization": f"Bearer {MANIFEST_IN}"
                            if path == "/api" + MANIFEST
                            else "ignored",
                            "X-Forwarded-Host": "evil.test",
                            "X-Forwarded-For": "203.0.113.99",
                            "X-Scope-Guard-Client-IP": "198.51.100.99",
                        },
                    )
                    sent_method, sent_path, headers, body = calls[-1]
                    real_peer = headers["X-Scope-Guard-Client-IP"]
                    assert real_peer not in ("203.0.113.99", "198.51.100.99")
                    assert "X-Forwarded-For" not in headers
                    assert (sent_method, sent_path, body) == (
                        method,
                        path,
                        b"raw \xf0\x9f\x98\x80",
                    ), (method, path, response.status_code, calls[-1], docker("logs", identifier))
                    assert (
                        headers["Cookie"] == "scg_session=owner; locale=ru"
                        and headers["Origin"] == "https://app.test"
                        and headers["X-SCG-Owner"] == "expected-owner"
                    )
                    assert (
                        headers["Idempotency-Key"] == "same-key"
                        and "Authorization" not in headers
                        and "X-Forwarded-Host" not in headers
                    )
                    assert len(response.headers.get_list("set-cookie")) == 2
                    assert (
                        response.headers["x-request-id"] == "correlation"
                        and response.headers["cache-control"] == "private, no-store"
                    )
                    checks += 1
                response = client.get("/api/pdf")
                assert response.content == b"%PDF-\x00\xff" and response.headers[
                    "content-disposition"
                ].endswith('"change-order-test.pdf"')
                checks += 1
                before = len(calls)
                response = client.post("/api/rate", json={})
                assert (
                    response.status_code == 429
                    and response.headers["retry-after"] == "30"
                    and len(calls) == before + 1
                )
                checks += 1
                response = client.get("/api/redirect")
                assert (
                    response.status_code == 307
                    and response.headers["location"] == "https://external.invalid/"
                )
                checks += 1
                before = len(calls)
                response = client.post("/api/disconnect", json={})
                assert (
                    response.status_code == 503
                    and response.json() == {"error": "errors.requestFailed"}
                    and len(calls) == before + 1
                )
                checks += 1
                config = json.loads(docker("inspect", identifier))[0]["Config"]
                assert config["User"] != "root" and not any(
                    value.startswith("AUTH_SECRET=") for value in config["Env"]
                )
                checks += 1
                assert docker("exec", identifier, "sh", "-c", "command -v node || true") == ""
                checks += 1
                address = urlsplit(origin)
                downstream = socket.create_connection((address.hostname, address.port), timeout=5)
                downstream.sendall(b"GET /api/cancel HTTP/1.1\r\nHost: app.test\r\n\r\n")
                assert cancel_started.wait(5)
                downstream.shutdown(socket.SHUT_RDWR)
                downstream.close()
                assert cancelled.wait(5), "Client cancellation did not close the upstream request"
                checks += 1
        # The host acts as an explicitly trusted edge for this separate instance.
        # Nginx must choose the last untrusted hop, never the caller's first entry.
        with static_image(
            args.image,
            f"http://host.docker.internal:{server.server_port}",
            bind_host,
            edge=real_peer,
        ) as (origin, _):
            with httpx.Client(base_url=origin, trust_env=False) as client:
                client.get(
                    "/api/edge",
                    headers={
                        "X-Forwarded-For": "203.0.113.99, 198.51.100.7",
                        "X-Scope-Guard-Client-IP": "192.0.2.99",
                    },
                )
                assert calls[-1][2]["X-Scope-Guard-Client-IP"] == "198.51.100.7"
                assert "X-Forwarded-For" not in calls[-1][2]
                checks += 1
        verify_manifest_upstream_failures(args.image, bind_host)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    print(
        json.dumps({"proxyChecks": checks, "realStaticImage": args.image, "disposableOnly": True})
    )


if __name__ == "__main__":
    main()
