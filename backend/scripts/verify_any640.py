"""Freeze/check contracts in owned databases only; no application configuration."""

import argparse
import contextlib
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend" / "tests"))
from integration.support import (  # noqa: E402
    DisposablePostgres as DisposablePostgres,
)
from integration.support import (  # noqa: E402
    prepare_alembic as prepare_alembic,
)


def gateway_environment():
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("SCOPE_GUARD_", "SCG_", "PG"))
        and key not in {"DATABASE_URL", "AUTH_SECRET", "OPENAI_API_KEY"}
    }


def stop_server(process):
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def _serve(build, env, log, label):
    """Own one disposable server process and wait for its liveness endpoint."""
    port = free_port()
    with tempfile.TemporaryFile() if log is None else contextlib.nullcontext(log) as sink:
        process = subprocess.Popen(
            build(str(port)),
            cwd=ROOT / "backend",
            env=env,
            stdout=sink,
            stderr=sink,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        try:
            origin = f"http://127.0.0.1:{port}"
            for _ in range(100):
                if process.poll() is not None:
                    raise RuntimeError(f"Owned {label} server failed to start")
                try:
                    with urllib.request.urlopen(origin + "/health/live", timeout=0.5):
                        break
                except OSError:
                    time.sleep(0.1)
            else:
                raise RuntimeError(f"Owned {label} server startup timed out")
            yield origin
        finally:
            stop_server(process)


@contextmanager
def auth_server(env, log=None):
    """Current-revision application; Portal settings arrive through env."""
    yield from _serve(
        lambda port: [sys.executable, "tests/http_auth_app.py", port],
        env,
        log,
        "authentication",
    )


@contextmanager
def historical_server(env, log=None):
    """Explicit pre-0012 fixture app; it never uses product authentication."""
    yield from _serve(
        lambda port: [
            sys.executable,
            "-m",
            "uvicorn",
            "historical_http_app:create_historical_app",
            "--factory",
            "--app-dir",
            "tests/integration",
            "--host",
            "127.0.0.1",
            "--port",
            port,
            "--log-level",
            "warning",
        ],
        env,
        log,
        "historical",
    )


@contextmanager
def spa_server(backend, port):
    environment = gateway_environment()
    environment["SCOPE_GUARD_API_ORIGIN"] = backend
    with tempfile.TemporaryFile() as log:
        process = subprocess.Popen(
            [
                "node",
                "node_modules/vite/bin/vite.js",
                "preview",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            cwd=ROOT / "frontend",
            env=environment,
            stdout=log,
            stderr=log,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        try:
            yield process
        finally:
            stop_server(process)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--update-fixtures", action="store_true")
    parser.add_argument("--suite", choices=("contracts", "frontend"), default="contracts")
    args = parser.parse_args()
    if args.suite == "frontend":
        completed = subprocess.run(
            ["node", "node_modules/vitest/vitest.mjs", "run"],
            cwd=ROOT / "frontend",
            check=False,
        )
        if completed.returncode:
            return completed.returncode
    return subprocess.run(
        [sys.executable, "-m", "pytest", "tests/unit/test_http_contracts.py", "-q"],
        cwd=ROOT / "backend",
        check=False,
    ).returncode


if __name__ == "__main__":
    raise SystemExit(main())
