"""Verify documented Compose topology and lifecycle using disposable Docker resources."""

import argparse
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4

import yaml

ROOT = Path(__file__).resolve().parents[2]
APPLICATION_STACK = {
    "postgres",
    "migrate",
    "backend",
    "app",
    "llm-worker",
    "export-worker",
}
SERVICES = APPLICATION_STACK
CLOSURES = {
    "postgres": {"postgres"},
    "backend": {"postgres", "migrate", "backend"},
    "frontend": {"postgres", "migrate", "backend", "app"},
    "llm-worker": {"postgres", "migrate", "llm-worker"},
    "export-worker": {"postgres", "migrate", "export-worker"},
}
PORTAL_KEY = "SCOPE_GUARD_PORTAL_SERVICE_KEY"


def copy_deployment_fixture(source, destination):
    """Copy maintained definitions/helpers only, never developer .env files or reports."""
    bootstrap = source / "deploy/.env"
    settings = [
        line
        for line in bootstrap.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert settings == ["COMPOSE_FILE=../compose.yaml"]
    paths = [
        source / "compose.yaml",
        bootstrap,
        *list((source / "deploy").glob("*.yaml")),
        *list((source / "deploy").glob("*.yml")),
        *list((source / "deploy/compose").glob("*.yaml")),
        source / "deploy/silo/init.sh",
        source / "scripts/stack.py",
        source / "backend/tests/portal_stand_server.py",
        source / "backend/alembic/env.py",
    ]
    for path in paths:
        target = destination / path.relative_to(source)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)


def verify(*, api_image, frontend_image, worker_image, config_only=False, compose_binary=None):
    root = ROOT
    executable = [str(Path(compose_binary).resolve())] if compose_binary else ["docker", "compose"]
    token = uuid4().hex
    project = "scg-startup-test-" + token
    # Bind the fixed callback to the browser-facing port before starting the API.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        frontend_port = listener.getsockname()[1]
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        portal_port = listener.getsockname()[1]
    public_origin = f"http://127.0.0.1:{frontend_port}"
    # A local stand answers inside the backend container's own network namespace:
    # a loopback origin is the only plain-HTTP Portal the product accepts.
    portal_origin = f"http://127.0.0.1:{portal_port}"
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("SCOPE_GUARD_", "SCG_", "PG", "COMPOSE_"))
        and key not in {"DATABASE_URL", "AUTH_SECRET", "OPENAI_API_KEY", "OPENAI_MODEL"}
    }
    environment.update(
        AUTH_SECRET="synthetic-startup-secret-at-least-32-characters",
        OPENAI_API_KEY="synthetic-no-paid-jobs",
        SCOPE_GUARD_OPENAI_MODEL="gpt-6-luna",
        SCOPE_GUARD_LLM_INPUT_RATE_BOUND="0.000001",
        SCOPE_GUARD_LLM_OUTPUT_RATE_BOUND="0.000005",
        SCOPE_GUARD_EXPORT_BUCKET="startup-test",
        SCOPE_GUARD_EXPORT_ACCESS_KEY="synthetic",
        SCOPE_GUARD_EXPORT_SECRET_KEY="synthetic-storage-secret",
        SCOPE_GUARD_EXPORT_ENDPOINT="http://storage:9000",
        SCOPE_GUARD_API_IMAGE=api_image,
        SCOPE_GUARD_FRONTEND_IMAGE=frontend_image,
        SCOPE_GUARD_WORKER_IMAGE=worker_image,
        POSTGRES_PORT="0",
        BACKEND_PORT="0",
        FRONTEND_PORT=f"127.0.0.1:{frontend_port}",
        SCOPE_GUARD_ALLOWED_ORIGINS=json.dumps([public_origin]),
        SCOPE_GUARD_PORTAL_EXCHANGE_TIMEOUT="7",
        SCOPE_GUARD_PORTAL_INTROSPECT_TIMEOUT="3",
        SCOPE_GUARD_PORTAL_API_URL=portal_origin,
        SCOPE_GUARD_PORTAL_AUTHORIZE_URL=portal_origin + "/ru/backend/authorize",
        SCOPE_GUARD_PORTAL_CALLBACK_URL=public_origin + "/portal-session/callback",
        SCOPE_GUARD_PORTAL_CONSUMER_ID="scope-creep-guard",
        SCOPE_GUARD_PORTAL_TENANT_ID="anytoolai",
        SCOPE_GUARD_PORTAL_REGION="ru",
        SCOPE_GUARD_PORTAL_SERVICE_KEY="synthetic-portal-service-key",
        COMPOSE_DISABLE_ENV_FILE="1",
        HTTP_PROXY="",
        HTTPS_PROXY="",
        NO_PROXY="postgres,backend,storage,localhost,127.0.0.1",
    )
    results = []
    portal_keys = {
        "SCOPE_GUARD_PORTAL_" + name: "synthetic-portal-" + letter * 32
        for name, letter in (
            ("SERVICE_KEY", "o"),
            ("BACKEND_SERVICE_KEY", "i"),
            ("BACKEND_PREVIOUS_SERVICE_KEY", "p"),
        )
    }

    def verify_portal_environment(entry):
        # Exercise all three rotation slots without changing the Portal stand's key.
        original_key = environment[PORTAL_KEY]
        environment.update(portal_keys)
        permission_key = "SCOPE_GUARD_PORTAL_BACKEND_PERMISSIONS"
        previous_permissions = environment.get(permission_key)
        environment[permission_key] = "manifest:read access:invalidate"
        try:
            configured = config(entry)
        finally:
            for key in portal_keys:
                environment.pop(key)
            environment[PORTAL_KEY] = original_key
            if previous_permissions is None:
                del environment[permission_key]
            else:
                environment[permission_key] = previous_permissions
        for name, definition in configured["services"].items():
            role_environment = definition.get("environment", {})
            if name == "backend":
                assert role_environment.get(permission_key) == "manifest:read access:invalidate"
                assert all(
                    role_environment.get(key) == value for key, value in portal_keys.items()
                ), "A05: backend must receive the three runtime keys"
                definition = {
                    key: value for key, value in definition.items() if key != "environment"
                }
            wire = json.dumps(definition)
            assert not any(key in wire or value in wire for key, value in portal_keys.items()), (
                "A05: Portal credentials escaped API runtime"
            )

    def run(*args, check=True, timeout=240):
        if compose_binary and args[:2] == ("docker", "compose"):
            args = (str(Path(compose_binary).resolve()), *args[2:])
        result = subprocess.run(
            list(args), cwd=root, env=environment, text=True, capture_output=True, timeout=timeout
        )
        if check and result.returncode:
            # Only synthetic configuration is loaded by this harness.
            raise AssertionError(
                f"Command failed ({result.returncode}): {' '.join(args)}\n"
                + result.stdout
                + result.stderr
            )
        return result

    with tempfile.TemporaryDirectory(prefix="scg-startup-") as directory:
        checkout = Path(directory) / "checkout"
        copy_deployment_fixture(root, checkout)
        root = checkout
        empty = Path(directory) / "empty.env"
        empty.write_text("")
        environment.update(
            {
                key: str(empty)
                for key in (
                    "SCOPE_GUARD_LOCAL_ENV_FILE",
                    "SCOPE_GUARD_LOCAL_OVERRIDE_ENV_FILE",
                    "SCOPE_GUARD_BACKEND_ENV_FILE",
                )
            }
        )

        def compose(*args, entry="compose.yaml", check=True):
            files = ["-f", str(root / "deploy" / entry)]
            # Temporary reference files must retain the repository as their path base.
            return run(
                "docker",
                "compose",
                "--project-directory",
                str(root if Path(entry) == root / "compose.yaml" else root / "deploy"),
                "--env-file",
                str(empty),
                "-p",
                project,
                *files,
                *args,
                check=check,
            )

        def config(entry):
            return json.loads(
                compose(
                    "config",
                    "--format",
                    "json",
                    entry=entry,
                ).stdout
            )

        compose_version = run("docker", "compose", "version", "--short").stdout.strip().lstrip("v")
        legacy_env_discovery = compose_version == "2.24.0"
        results.append("Compose " + compose_version)
        full = config("compose.yaml")
        verify_portal_environment("compose.yaml")
        review_flag = "SCOPE_GUARD_LLM_SEMANTIC_REVIEW_ENABLED"
        assert full["services"]["llm-worker"]["environment"][review_flag] == "false"
        for review_enabled in ("true", "false"):
            environment[review_flag] = review_enabled
            for entry in ("compose.yaml", "compose.llm-worker.yaml"):
                configured = config(entry)
                assert (
                    configured["services"]["llm-worker"]["environment"][review_flag]
                    == review_enabled
                )
                assert "llm-worker" in configured["services"]
        environment.pop(review_flag)
        assert set(full["services"]) == SERVICES
        assert Path(full["services"]["backend"]["build"]["context"]) == root
        assert Path(full["services"]["app"]["build"]["context"]) == root / "frontend"
        assert full["services"]["backend"]["environment"][PORTAL_KEY] == environment[PORTAL_KEY]
        for service, definition in full["services"].items():
            if service != "backend":
                assert PORTAL_KEY not in json.dumps(definition), service
        for role in ("llm-worker", "export-worker"):
            for key in (
                "SCOPE_GUARD_DATABASE_URL",
                "SCOPE_GUARD_PRODUCTION",
                "SCOPE_GUARD_LOG_LEVEL",
                "SCOPE_GUARD_WORKFLOW_V2",
                "SCOPE_GUARD_LLM_WORKFLOW",
            ):
                assert (
                    full["services"][role]["environment"][key]
                    == (full["services"]["backend"]["environment"][key])
                )
        assert "scope_creep_guard_mailpit" not in full["volumes"]
        assert "mailpit" not in json.dumps(full).lower()
        assert "smtp" not in json.dumps(full).lower()
        for working_directory, filename in (
            (root, "deploy/compose.yaml"),
            (root / "deploy", "compose.yaml"),
        ):
            command = [
                *executable,
                "--env-file",
                str(empty),
                "-p",
                project,
                "-f",
                filename,
                "config",
                "--format",
                "json",
            ]
            result = subprocess.run(
                command,
                cwd=working_directory,
                env=environment,
                text=True,
                capture_output=True,
                check=True,
            )
            assert json.loads(result.stdout) == full
        for alias in (str(root / "compose.yaml"), "compose.services.yaml", "docker-compose.yml"):
            assert config(alias) == full

        # Prove bare root invocation loads .env, without touching developer secrets.
        fixture = Path(directory) / "automatic-env"
        copy_deployment_fixture(root, fixture)
        fixture_values = {
            key: value
            for key, value in environment.items()
            if key.startswith("SCOPE_GUARD_")
            or key
            in {
                "AUTH_SECRET",
                "OPENAI_API_KEY",
                "POSTGRES_PORT",
                "BACKEND_PORT",
                "FRONTEND_PORT",
            }
        }
        fixture_values["COMPOSE_PROJECT_NAME"] = project
        (fixture / ".env").write_text(
            "\n".join(key + "=" + json.dumps(value) for key, value in fixture_values.items())
            + "\n",
            encoding="utf-8",
        )
        automatic_environment = {
            key: value
            for key, value in environment.items()
            if key not in fixture_values and key != "COMPOSE_DISABLE_ENV_FILE"
        }
        automatic = subprocess.run(
            [*executable, "config", "--format", "json"],
            cwd=fixture,
            env=automatic_environment,
            text=True,
            capture_output=True,
            check=True,
        )
        explicit = subprocess.run(
            [
                *executable,
                "--env-file",
                ".env",
                "-f",
                "deploy/compose.yaml",
                "config",
                "--format",
                "json",
            ],
            cwd=fixture,
            env=automatic_environment,
            text=True,
            capture_output=True,
            check=True,
        )
        automatic_config = json.loads(automatic.stdout)
        assert automatic_config == json.loads(explicit.stdout)
        from_deploy = subprocess.run(
            [*executable, "config", "--format", "json"],
            cwd=fixture / "deploy",
            env=automatic_environment,
            text=True,
            capture_output=True,
            check=False,
        )
        if legacy_env_discovery:
            # 2.24 loads only deploy/.env, even after COMPOSE_FILE changes the root.
            # Keep this regression visible; only the explicit env-file fallback is supported.
            assert from_deploy.returncode != 0
            assert "required variable" in from_deploy.stderr
            from_deploy = subprocess.run(
                [*executable, "--env-file", "../.env", "config", "--format", "json"],
                cwd=fixture / "deploy",
                env=automatic_environment,
                text=True,
                capture_output=True,
                check=True,
            )
        assert from_deploy.returncode == 0, from_deploy.stderr
        assert json.loads(from_deploy.stdout) == automatic_config
        assert automatic_config["name"] == project
        assert (
            automatic_config["services"]["backend"]["environment"]["AUTH_SECRET"]
            == (fixture_values["AUTH_SECRET"])
        )
        assert automatic_config["volumes"]["scope_creep_guard_postgres"]["name"] == (
            project + "_scope_creep_guard_postgres"
        )
        results.append(
            "root auto .env / deploy "
            + ("explicit .env" if legacy_env_discovery else "auto .env")
            + ": project identity and canonical parity"
        )
        assert full["volumes"]["scope_creep_guard_postgres"]["name"] == (
            project + "_scope_creep_guard_postgres"
        )
        environment.update(
            SCOPE_GUARD_POSTGRES_VOLUME=project + "-existing-volume",
            SCOPE_GUARD_POSTGRES_VOLUME_EXTERNAL="true",
        )
        external_volume = config("compose.postgres.yaml")["volumes"]["scope_creep_guard_postgres"]
        assert external_volume["name"] == project + "-existing-volume"
        assert external_volume["external"] is True
        environment.pop("SCOPE_GUARD_POSTGRES_VOLUME")
        environment.pop("SCOPE_GUARD_POSTGRES_VOLUME_EXTERNAL")
        for component, expected in CLOSURES.items():
            selected = config(f"compose.{component}.yaml")
            assert set(selected["services"]) == expected
            for service in expected:
                assert selected["services"][service] == full["services"][service]
            assert all(
                full["volumes"][key] == value for key, value in selected.get("volumes", {}).items()
            )
            assert selected["networks"] == full["networks"]
        for service in ("backend", "llm-worker", "export-worker"):
            assert (
                full["services"][service]["depends_on"]["migrate"]["condition"]
                == "service_completed_successfully"
            )
        assert "backend" not in full["services"]["llm-worker"]["depends_on"]
        assert all(
            "SCOPE_GUARD_MIGRATION_TARGET" not in item.get("environment", {})
            for item in full["services"].values()
        )
        environment.update(
            POSTGRES_DB="scope_creep_guard",
            POSTGRES_USER="scopeguard",
            POSTGRES_PASSWORD="synthetic",
            DATABASE_URL="postgres://scopeguard:synthetic@postgres/scope_creep_guard",
            SCOPE_GUARD_ALLOWED_ORIGINS='["https://synthetic.example.test"]',
            SCOPE_GUARD_SILO_ROOT_USER="synthetic-admin",
            SCOPE_GUARD_SILO_ROOT_PASSWORD="synthetic-admin-secret",
        )
        production = config("docker-compose.dokploy.yml")
        for key in (
            "SCOPE_GUARD_PORTAL_EXCHANGE_TIMEOUT",
            "SCOPE_GUARD_PORTAL_INTROSPECT_TIMEOUT",
            "SCOPE_GUARD_PORTAL_API_URL",
            "SCOPE_GUARD_PORTAL_AUTHORIZE_URL",
            "SCOPE_GUARD_PORTAL_CALLBACK_URL",
            "SCOPE_GUARD_PORTAL_CONSUMER_ID",
            "SCOPE_GUARD_PORTAL_TENANT_ID",
            "SCOPE_GUARD_PORTAL_REGION",
            PORTAL_KEY,
        ):
            assert production["services"]["backend"]["environment"][key] == environment[key], key
        for service, definition in production["services"].items():
            if service != "backend":
                assert PORTAL_KEY not in json.dumps(definition), service
        verify_portal_environment("docker-compose.dokploy.yml")
        # DEV-1061 A03: both entry modes use the same backend-only settings.
        guest_settings = {
            "SCOPE_GUARD_GUEST_ENABLED": "false",
            "SCOPE_GUARD_GUEST_MAX_OPERATIONS": "1",
            "SCOPE_GUARD_GUEST_SESSIONS_PER_IP_HOUR": "3",
            "SCOPE_GUARD_GUEST_OPERATIONS_PER_DAY": "10",
            "SCOPE_GUARD_GUEST_TTL_SECONDS": "60",
        }
        for enabled in ("false", "true"):
            guest_settings["SCOPE_GUARD_GUEST_ENABLED"] = enabled
            environment.update(guest_settings)
            for entrypoint in ("compose.yaml", "docker-compose.dokploy.yml"):
                services = config(entrypoint)["services"]
                for setting, value in guest_settings.items():
                    assert str(services["backend"]["environment"][setting]).lower() == value
                    for role in services.keys() - {"backend"}:
                        assert setting not in json.dumps(services[role])
                verify_portal_environment(entrypoint)
        for setting in guest_settings:
            environment.pop(setting)
        assert production["services"]["llm-worker"]["environment"][review_flag] == "false"
        environment[review_flag] = "true"
        assert (
            config("docker-compose.dokploy.yml")["services"]["llm-worker"]["environment"][
                review_flag
            ]
            == "true"
        )
        environment.pop(review_flag)
        assert json.loads(
            production["services"]["backend"]["environment"]["SCOPE_GUARD_TRUSTED_PROXY_HOSTS"]
        ) == ["app"]
        assert production["services"]["app"]["environment"]["SCOPE_GUARD_EDGE_PROXY_CIDRS"] == ""
        assert set(production["services"]) == APPLICATION_STACK | {"silo", "silo-init"}
        production_source = yaml.safe_load((root / "deploy/docker-compose.dokploy.yml").read_text())
        assert "app" in production_source.get("services", {}), (
            "Dokploy must see app before expanding Compose definitions"
        )
        reference_sources = production_source["include"]
        reference_sources.append({"path": ["compose/app.yaml", "compose/app.production.yaml"]})
        for source in reference_sources:
            paths = source["path"]
            source["path"] = (
                [str(root / "deploy" / path) for path in paths]
                if isinstance(paths, list)
                else str(root / "deploy" / paths)
            )
            source["project_directory"] = str(root)
        reference_path = Path(directory) / "production-reference.yaml"
        reference_path.write_text(yaml.safe_dump({"include": reference_sources}), encoding="utf-8")
        reference = config(str(reference_path))
        for section in ("services", "volumes", "networks"):
            assert production[section] == reference[section], section
        for service, definition in production["services"].items():
            assert not definition.get("ports")
            assert not definition.get("env_file")
            if service in SERVICES:
                expected_dependencies = dict(full["services"][service].get("depends_on", {}))
                if service in {"backend", "export-worker"}:
                    expected_dependencies["silo-init"] = {
                        "condition": "service_completed_successfully",
                        "required": True,
                    }
                assert definition.get("depends_on", {}) == expected_dependencies
        for key in (
            "POSTGRES_DB",
            "POSTGRES_USER",
            "POSTGRES_PASSWORD",
            "DATABASE_URL",
            "SCOPE_GUARD_ALLOWED_ORIGINS",
            "SCOPE_GUARD_SILO_ROOT_USER",
            "SCOPE_GUARD_SILO_ROOT_PASSWORD",
        ):
            environment.pop(key)
        environment["SCOPE_GUARD_ALLOWED_ORIGINS"] = json.dumps([public_origin])
        saved_secret = environment.pop("AUTH_SECRET")
        assert compose("config", "--quiet", check=False).returncode != 0
        assert compose("config", "--quiet", entry="compose.postgres.yaml").returncode == 0
        environment["AUTH_SECRET"] = saved_secret
        saved_key = environment.pop(PORTAL_KEY)
        assert compose("config", "--quiet", check=False).returncode != 0
        assert compose("config", "--quiet", entry="compose.postgres.yaml").returncode == 0
        assert compose("config", "--quiet", entry="compose.llm-worker.yaml").returncode == 0
        assert compose("config", "--quiet", entry="compose.export-worker.yaml").returncode == 0
        environment[PORTAL_KEY] = saved_key
        results.append(
            "configuration: root/deploy parity, entry points, paths, isolation, migration gates"
        )
        unrelated = {
            "llm-worker": (
                "AUTH_SECRET",
                "SCOPE_GUARD_EXPORT_BUCKET",
                "SCOPE_GUARD_EXPORT_ENDPOINT",
                "SCOPE_GUARD_EXPORT_REGION",
                "SCOPE_GUARD_EXPORT_ACCESS_KEY",
                "SCOPE_GUARD_EXPORT_SECRET_KEY",
            ),
            "export-worker": (
                "AUTH_SECRET",
                "OPENAI_API_KEY",
                "SCOPE_GUARD_OPENAI_MODEL",
                "SCOPE_GUARD_LLM_INPUT_RATE_BOUND",
                "SCOPE_GUARD_LLM_OUTPUT_RATE_BOUND",
                "SCOPE_GUARD_LLM_MAX_COST",
            ),
        }
        for component, keys in unrelated.items():
            saved = dict(environment)
            try:
                for key in keys:
                    environment.pop(key, None)
                selected = config(f"compose.{component}.yaml")
                assert set(selected["services"]) == CLOSURES[component]
                assert selected["services"]["postgres"] == full["services"]["postgres"]
                required = (
                    "OPENAI_API_KEY" if component == "llm-worker" else "SCOPE_GUARD_EXPORT_BUCKET"
                )
                environment.pop(required)
                assert (
                    compose(
                        "config", "--quiet", entry=f"compose.{component}.yaml", check=False
                    ).returncode
                    != 0
                )
            finally:
                environment.clear()
                environment.update(saved)
        results.append("worker configs require only their own role settings")
        results.append("A05: Portal keys are confined to backend runtime in local and production")
        if config_only:
            return results

        def sql(statement, database="scope_creep_guard"):
            return compose(
                "exec",
                "-T",
                "postgres",
                "psql",
                "-v",
                "ON_ERROR_STOP=1",
                "-U",
                "scopeguard",
                "-d",
                database,
                "-Atc",
                statement,
            ).stdout.strip()

        def logs(service="migrate"):
            return compose("logs", "--no-color", service).stdout

        def wait_log(identifier, marker):
            deadline = time.monotonic() + 60
            while (
                marker
                not in run("docker", "logs", identifier).stdout
                + run("docker", "logs", identifier).stderr
            ):
                assert time.monotonic() < deadline, f"Missing {marker}"
                time.sleep(0.2)

        def migrate_run(*args):
            return compose("run", "-d", "--no-deps", *args, "migrate").stdout.strip()

        def wait_exit(identifier, code="0"):
            assert run("docker", "wait", identifier, timeout=90).stdout.strip() == code
            return (
                run("docker", "logs", identifier).stdout + run("docker", "logs", identifier).stderr
            )

        storage = project + "-storage"
        stand = project + "-portal-stand"
        fault_images = []
        try:
            # First use a component, establishing the same project volume/network.
            compose("up", "-d", "--no-build", "--wait", entry="compose.postgres.yaml")
            postgres_id = compose("ps", "-q", "postgres").stdout.strip()
            existing_environment = Path(directory) / "existing-project.env"
            existing_environment.write_text("COMPOSE_PROJECT_NAME=" + project + "\n")
            wrapper_status = run(
                os.sys.executable,
                str(root / "scripts/stack.py"),
                "status",
                "--env-file",
                str(existing_environment),
            )
            assert project + "-postgres-1" in wrapper_status.stdout
            results.append("wrapper honors existing project name from --env-file")
            mounts = run("docker", "inspect", "--format", "{{json .Mounts}}", postgres_id).stdout
            # External storage fixture, no production service or dependency changes.
            run(
                "docker",
                "run",
                "-d",
                "--name",
                storage,
                "--label",
                "scope-guard.disposable=" + token,
                "--network",
                project + "_default",
                "--network-alias",
                "storage",
                "-e",
                "MINIO_ROOT_USER=synthetic",
                "-e",
                "MINIO_ROOT_PASSWORD=synthetic-storage-secret",
                "--entrypoint",
                "sh",
                "scope-guard-s3-test:release20250422",
                "-c",
                "mkdir -p /data/startup-test; exec minio server /data",
            )
            for component, expected in CLOSURES.items():
                if component == "postgres":
                    continue
                compose("stop", "app", "backend", "llm-worker", "export-worker")
                saved = dict(environment)
                try:
                    for key in unrelated.get(component, ()):
                        environment.pop(key, None)
                    compose("up", "-d", "--no-build", "--wait", entry=f"compose.{component}.yaml")
                finally:
                    environment.clear()
                    environment.update(saved)
                running = set(compose("ps", "--services", "--status", "running").stdout.split())
                assert running == expected - {"migrate"}
                selected_postgres = compose("ps", "-q", "postgres").stdout.strip()
                assert selected_postgres == postgres_id, (
                    f"PostgreSQL recreated after {component}: {postgres_id} -> {selected_postgres}"
                )
            results.append("every component starts exactly its dependency closure")
            compose("up", "-d", "--no-build", "--wait", "--wait-timeout", "180")
            assert compose("ps", "-q", "postgres").stdout.strip() == postgres_id
            assert (
                run("docker", "inspect", "--format", "{{json .Mounts}}", postgres_id).stdout
                == mounts
            )
            head = sql("SELECT version_num FROM alembic_version")
            assert head == "0017_guest_limits"
            assert "migration_complete" in logs()
            # Migration may have been rerun as a no-op by later component commands.
            assert "migration_start" in logs()
            for worker in ("llm-worker", "export-worker"):
                assert "worker_ready" in logs(worker)
            results.append(
                "fresh complete stack healthy; component/full volume and database reused"
            )

            import httpx

            port = compose("port", "app", "3000").stdout.strip().rsplit(":", 1)[1]
            assert int(port) == frontend_port
            backend_id = compose("ps", "-q", "backend").stdout.strip()
            run(
                "docker",
                "exec",
                backend_id,
                "python",
                "-c",
                "import socket; s = socket.socket(); "
                f"s.bind(('127.0.0.1', {portal_port})); s.close()",
            )
            run(
                "docker",
                "run",
                "-d",
                "--name",
                stand,
                "--label",
                "scope-guard.disposable=" + token,
                "--network",
                "container:" + backend_id,
                "-v",
                str(root / "backend/tests/portal_stand_server.py")
                + ":/stand/portal_stand_server.py:ro",
                "--entrypoint",
                "python",
                api_image,
                "/stand/portal_stand_server.py",
                "--host",
                "127.0.0.1",
                "--port",
                str(portal_port),
                "--service-key",
                environment[PORTAL_KEY],
                "--consumer-id",
                environment["SCOPE_GUARD_PORTAL_CONSUMER_ID"],
                "--tenant-id",
                environment["SCOPE_GUARD_PORTAL_TENANT_ID"],
                "--region",
                environment["SCOPE_GUARD_PORTAL_REGION"],
                "--authorize-url",
                environment["SCOPE_GUARD_PORTAL_AUTHORIZE_URL"],
            )
            wait_log(stand, "portal_stand_ready")

            def stand_control(path, body=None):
                arguments = [
                    "docker",
                    "exec",
                    stand,
                    "python",
                    "/stand/portal_stand_server.py",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(portal_port),
                    "--control",
                    path,
                ]
                if body is not None:
                    arguments += ["--body", json.dumps(body)]
                answer = json.loads(run(*arguments).stdout)
                assert answer["status"] == 200, answer
                return answer["body"]

            account = stand_control("/__stand/account", {})
            with httpx.Client(base_url="http://127.0.0.1:" + port, trust_env=False) as client:
                started = client.post("/api/auth/start", json={"returnTo": "/projects"})
                assert started.status_code == 200, started.text
                # The proxy replaces the API's own no-store with its uncached policy.
                assert started.headers["cache-control"] == "private, no-store"
                assert set(started.json()) == {"authorizeUrl"}
                authorize_url = started.json()["authorizeUrl"]
                url = urlsplit(authorize_url)
                assert (url.scheme, url.netloc, url.path) == (
                    "http",
                    f"127.0.0.1:{portal_port}",
                    "/ru/backend/authorize",
                )
                pairs = parse_qsl(url.query, keep_blank_values=True, strict_parsing=True)
                assert len(pairs) == 4, pairs
                params = dict(pairs)
                assert set(params) == {
                    "consumer_id",
                    "state",
                    "code_challenge",
                    "code_challenge_method",
                }
                assert params["consumer_id"] == environment["SCOPE_GUARD_PORTAL_CONSUMER_ID"]
                assert params["code_challenge_method"] == "S256"
                issued = stand_control(
                    "/__stand/authorize",
                    {"authorizeUrl": authorize_url, "userId": account["userId"]},
                )
                assert issued["state"] == params["state"]
                entered = client.post(
                    "/api/auth/callback", json={"code": issued["code"], "state": issued["state"]}
                )
                assert entered.status_code == 200, entered.text
                assert set(entered.json()) == {"user", "returnTo"}
                assert entered.json()["returnTo"] == "/projects"
                assert entered.headers["cache-control"] == "private, no-store"
                owner = entered.json()["user"]["id"]
                cookie = entered.headers["set-cookie"]
                for part in ("scg_session=", "Path=/", "HttpOnly", "SameSite=lax", "Max-Age="):
                    assert part in cookie, cookie
                assert "Secure" not in cookie
                assert environment[PORTAL_KEY] not in entered.text
                replay = client.post(
                    "/api/auth/callback", json={"code": issued["code"], "state": issued["state"]}
                )
                assert replay.status_code == 401
                assert replay.json() == {"error": "errors.portalLoginInvalid"}
                me = client.get("/api/auth/me")
                assert me.status_code == 200
                assert me.json() == {"user": {"id": owner}}
                assert client.get("/api/v2/profile/onboarding").status_code == 200
                calls = stand_control("/__stand/calls")
                assert calls["exchange"] == 1 and calls["introspect"] >= 3, calls

                pending = client.post("/api/auth/start", json={})
                assert pending.status_code == 200, pending.text
                pending_issued = stand_control(
                    "/__stand/authorize",
                    {"authorizeUrl": pending.json()["authorizeUrl"], "userId": account["userId"]},
                )
                with httpx.Client(base_url=public_origin, trust_env=False) as stranger:
                    stolen = stranger.post(
                        "/api/auth/callback",
                        json={"code": pending_issued["code"], "state": pending_issued["state"]},
                    )
                    assert stolen.status_code == 401
                    assert stolen.json() == {"error": "errors.portalLoginInvalid"}
                    legacy = stranger.get(
                        "/api/auth/me",
                        cookies={
                            "scg_session": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJvbGQifQ.synthetic"
                        },
                    )
                    assert legacy.status_code == 401
                    assert legacy.json() == {"error": "errors.authRequired"}
                    assert "set-cookie" not in legacy.headers
                again = client.post(
                    "/api/auth/callback",
                    json={"code": pending_issued["code"], "state": pending_issued["state"]},
                )
                assert again.status_code == 200, again.text
                assert again.json()["user"]["id"] == owner
                assert sql("SELECT count(*) FROM users") == "1"
                assert sql("SELECT count(*) FROM portal_sessions") == "1"
                response = client.post(
                    "/api/v2/projects",
                    json={
                        "operationId": str(uuid4()),
                        "name": "Startup fixture",
                        "industry": "Design",
                        "scope": "Design five agreed pages; no new integrations.",
                        "startDate": "2026-10-01",
                        "pricingModel": "hourly",
                        "currency": "USD",
                        "hourlyRate": "100",
                        "fixedPrice": None,
                        "clientEmail": "client@example.test",
                        "endDate": "2026-12-15",
                    },
                )
                assert response.status_code == 201, response.text
                identifier = response.json()["project"]["id"]
                draft = client.get(f"/api/v2/projects/{identifier}/draft").json()["draft"]
                response = client.put(
                    "/api/v2/drafts/" + draft["id"],
                    json={
                        "operationId": str(uuid4()),
                        "expectedRevision": draft["revision"],
                        "patch": {"requestText": "Confirmed Docker save"},
                        "reason": "autosave",
                    },
                )
                assert response.status_code == 200, response.text
                assert (
                    client.get("/api/v2/drafts/" + draft["id"]).json()["draft"]["requestText"]
                    == "Confirmed Docker save"
                )
                stand_control("/__stand/revoke", {"userId": account["userId"]})
                revoked = client.get("/api/auth/me")
                assert revoked.status_code == 401
                assert revoked.json() == {"error": "errors.authRequired"}
                assert sql("SELECT count(*) FROM portal_sessions") == "0"
                stand_control("/__stand/restore", {"userId": account["userId"]})
                restarted = client.post("/api/auth/start", json={})
                assert restarted.status_code == 200, restarted.text
                restored_issued = stand_control(
                    "/__stand/authorize",
                    {"authorizeUrl": restarted.json()["authorizeUrl"], "userId": account["userId"]},
                )
                restored = client.post(
                    "/api/auth/callback",
                    json={"code": restored_issued["code"], "state": restored_issued["state"]},
                )
                assert restored.status_code == 200, restored.text
                assert restored.json()["user"]["id"] == owner
                assert sql("SELECT count(*) FROM users") == "1"
                run("docker", "stop", stand)
                unavailable = client.get("/api/auth/me")
                assert unavailable.status_code == 503
                assert unavailable.json() == {"error": "errors.portalUnavailable"}
                assert unavailable.headers["cache-control"] == "private, no-store"
                blocked = client.post(
                    "/api/v2/projects",
                    json={
                        "operationId": str(uuid4()),
                        "name": "Blocked fixture",
                        "industry": "Design",
                        "scope": "Design five agreed pages; no new integrations.",
                        "startDate": "2026-10-01",
                        "pricingModel": "hourly",
                        "currency": "USD",
                        "hourlyRate": "100",
                        "fixedPrice": None,
                        "clientEmail": "client@example.test",
                        "endDate": "2026-12-15",
                    },
                )
                assert blocked.status_code == 503, blocked.text
                assert blocked.json() == {"error": "errors.portalUnavailable"}
                assert sql("SELECT count(*) FROM projects") == "1"
            run("docker", "rm", "-f", stand)
            results.append(
                "Portal delegation, browser-bound attempt, replay and foreign-browser refusal "
                "through frontend proxy"
            )
            results.append("project and draft confirmed save/read through frontend proxy")
            results.append(
                "revoked parent closes the session; a missing Portal fails closed "
                "without starting an operation"
            )
            assert "migration_noop" in wait_exit(migrate_run())
            results.append("already-current successful no-op")

            sql("CREATE DATABASE scg_test_concurrent")
            concurrent_url = (
                "postgres://scopeguard:scopeguard_dev_password@postgres/scg_test_concurrent"
            )
            compose(
                "run",
                "--rm",
                "--no-deps",
                "-e",
                "SCOPE_GUARD_DATABASE_URL=" + concurrent_url,
                "--entrypoint",
                "python",
                "migrate",
                "-m",
                "scope_guard.database.cli",
                "migrate",
                "--database-url-env",
                "SCOPE_GUARD_DATABASE_URL",
                "--target",
                "0007_nonblocking_llm",
            )

            holder = compose(
                "run",
                "-d",
                "--no-deps",
                "--entrypoint",
                "python",
                "-e",
                "SCOPE_GUARD_DATABASE_URL=" + concurrent_url,
                "migrate",
                "-u",
                "-c",
                "import os,time,psycopg; "
                "c=psycopg.connect(os.environ['SCOPE_GUARD_DATABASE_URL']); "
                "c.execute('SELECT pg_advisory_xact_lock(642000001)'); "
                "print('held',flush=True); time.sleep(120)",
            ).stdout.strip()
            wait_log(holder, "held")
            timeout_logs = wait_exit(
                migrate_run(
                    "-e",
                    "SCOPE_GUARD_DATABASE_URL=" + concurrent_url,
                    "-e",
                    "SCOPE_GUARD_MIGRATION_LOCK_TIMEOUT_SECONDS=0.5",
                ),
                "1",
            )
            assert (
                "migration_lock_timeout" in timeout_logs
                and "migration_lock_waiting" in timeout_logs
            )
            first = migrate_run("-e", "SCOPE_GUARD_DATABASE_URL=" + concurrent_url)
            second = migrate_run("-e", "SCOPE_GUARD_DATABASE_URL=" + concurrent_url)
            wait_log(first, "migration_lock_waiting")
            wait_log(second, "migration_lock_waiting")
            run("docker", "kill", holder)
            contender_logs = [wait_exit(first), wait_exit(second)]
            assert sum("migration_noop" in item for item in contender_logs) == 1
            assert sum("migration_revision_applied" in item for item in contender_logs) == 1
            assert sum("source=0007_nonblocking_llm" in item for item in contender_logs) == 1
            assert sum(f"source={head}" in item for item in contender_logs) == 1
            results.append("bounded timeout; concurrent migration processes serialize and recheck")

            # Terminate an actual migration after DDL, using a temporary Alembic hook.
            sql("CREATE DATABASE scg_test_termination")
            hook = Path(directory) / "env.py"
            source = (root / "backend/alembic/env.py").read_text()
            source = source.replace(
                "def revision_applied(ctx, step, heads, run_args):",
                "def revision_applied(ctx, step, heads, run_args):\n"
                "    import time\n    print('fixture_migration_holding_lock', flush=True)\n"
                "    time.sleep(120)",
            )
            hook.write_text(source)
            database = (
                "postgres://scopeguard:scopeguard_dev_password@postgres:5432/scg_test_termination"
            )
            terminated = migrate_run(
                "-e",
                "SCOPE_GUARD_DATABASE_URL=" + database,
                "-v",
                str(hook) + ":/app/backend/alembic/env.py:ro",
            )
            wait_log(terminated, "fixture_migration_holding_lock")
            run("docker", "kill", "--signal", "TERM", terminated)
            assert run("docker", "wait", terminated).stdout.strip() != "0"
            assert "migration_complete" in wait_exit(
                migrate_run("-e", "SCOPE_GUARD_DATABASE_URL=" + database)
            )
            results.append("migration process termination rolls back and releases lock")

            # Successful migration container must never suppress a release update.
            previous = compose("ps", "-aq", "migrate").stdout.strip()
            # Test the direct sequence with prepared images, without a registry pull.
            compose("stop", "app", "backend", "llm-worker", "export-worker")
            compose("up", "-d", "--no-build", "--wait", "postgres")
            compose(
                "up",
                "--no-deps",
                "--no-build",
                "--force-recreate",
                "--abort-on-container-exit",
                "--exit-code-from",
                "migrate",
                "migrate",
            )
            assert compose("ps", "-aq", "migrate").stdout.strip() != previous
            assert "migration_noop" in logs()
            compose(
                "up",
                "-d",
                "--no-deps",
                "--no-build",
                "--force-recreate",
                "--wait",
                "backend",
                "llm-worker",
                "export-worker",
            )
            compose("up", "-d", "--no-deps", "--no-build", "--force-recreate", "--wait", "app")
            assert sql("SELECT count(*) FROM users") == "1"
            assert sql("SELECT count(*) FROM provider_calls") == "0"
            results.append("maintenance update reruns migration and preserves registered account")

            # Fail actual application containers after successful migration. Only
            # image preparation is substituted: these labelled fixtures are built first.
            for failed_service, image_key in (
                ("backend", "SCOPE_GUARD_API_IMAGE"),
                ("llm-worker", "SCOPE_GUARD_WORKER_IMAGE"),
                ("app", "SCOPE_GUARD_FRONTEND_IMAGE"),
            ):
                fault_image = project + "-failed-" + failed_service + ":fixture"
                fault_file = Path(directory) / (failed_service + ".Dockerfile")
                entrypoint = (
                    ["python", "-c", "import time; time.sleep(6); raise SystemExit(17)"]
                    if failed_service != "app"
                    else ["sh", "-c", "exit 19"]
                )
                fault_file.write_text(
                    f"FROM {environment[image_key]}\nLABEL scope-guard.disposable={token}\n"
                    + "ENTRYPOINT "
                    + json.dumps(entrypoint)
                    + "\n"
                )
                run("docker", "build", "-f", str(fault_file), "-t", fault_image, directory)
                fault_images.append(fault_image)
                original_image = environment[image_key]
                environment[image_key] = fault_image
                spec = importlib.util.spec_from_file_location(
                    "stack_fault", root / "scripts/stack.py"
                )
                stack = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(stack)
                real_run, original_argv = subprocess.run, os.sys.argv
                partial_release_seen = []

                def prepared_compose(
                    command,
                    *,
                    image_key=image_key,
                    real_run=real_run,
                    failed_service=failed_service,
                    partial_release_seen=partial_release_seen,
                    **kwargs,
                ):
                    if "build" in command:
                        command = [
                            "docker",
                            "image",
                            "inspect",
                            environment[image_key],
                            worker_image,
                        ]
                    elif compose_binary and command[:2] == ["docker", "compose"]:
                        command = [str(Path(compose_binary).resolve()), *command[2:]]
                    try:
                        return real_run(
                            command,
                            cwd=root,
                            env=environment,
                            check=True,
                            capture_output=True,
                            text=True,
                            timeout=240,
                        )
                    except subprocess.CalledProcessError:
                        if "up" in command and failed_service in command:
                            peers = real_run(
                                [
                                    "docker",
                                    "ps",
                                    "--filter",
                                    "label=com.docker.compose.project=" + project,
                                    "--format",
                                    "{{.Names}}",
                                ],
                                capture_output=True,
                                text=True,
                                check=True,
                            ).stdout
                            partial_release_seen.append("-worker-" in peers or "-backend-" in peers)
                        raise

                try:
                    subprocess.run = prepared_compose
                    os.sys.argv = [
                        "stack.py",
                        "update",
                        "--project",
                        project,
                        "--env-file",
                        str(empty),
                    ]
                    assert stack.main() != 0
                finally:
                    subprocess.run, os.sys.argv = real_run, original_argv
                    environment[image_key] = original_image
                assert partial_release_seen == [True]
                assert set(compose("ps", "--services", "--status", "running").stdout.split()) == {
                    "postgres"
                }
                assert sql("SELECT count(*) FROM users") == "1"
                results.append(
                    f"failed {failed_service} startup stops all partial-release applications"
                )

            sql("CREATE DATABASE scg_test_upgrade")
            upgrade_url = "postgres://scopeguard:scopeguard_dev_password@postgres/scg_test_upgrade"
            prepared = compose(
                "run",
                "--rm",
                "--no-deps",
                "-e",
                "SCOPE_GUARD_DATABASE_URL=" + upgrade_url,
                "--entrypoint",
                "python",
                "migrate",
                "-m",
                "scope_guard.database.cli",
                "migrate",
                "--database-url-env",
                "SCOPE_GUARD_DATABASE_URL",
                "--target",
                "0007_nonblocking_llm",
            )
            assert "migration_complete" in prepared.stdout
            sql(
                "INSERT INTO users(email,password_hash) VALUES ('old@example.test','synthetic')",
                database="scg_test_upgrade",
            )
            assert "migration_revision_applied" in wait_exit(
                migrate_run("-e", "SCOPE_GUARD_DATABASE_URL=" + upgrade_url)
            )
            assert sql("SELECT email FROM users", database="scg_test_upgrade") == "old@example.test"
            results.append("previous-schema upgrade through release image preserves existing user")

            # Existing services must be stopped explicitly before a failing release stage.
            sql("CREATE TABLE unexpected_startup_fixture(id integer)")
            compose("stop", "app", "backend", "llm-worker", "export-worker")
            failed_update = compose(
                "up",
                "--no-deps",
                "--no-build",
                "--force-recreate",
                "--abort-on-container-exit",
                "--exit-code-from",
                "migrate",
                "migrate",
                check=False,
            )
            assert failed_update.returncode != 0
            assert set(compose("ps", "--services", "--status", "running").stdout.split()) == {
                "postgres"
            }
            results.append("failed maintenance migration leaves existing applications stopped")

            # Recreate containers with the same disposable volume to prove fresh gates.
            compose("down")
            original_volume = json.loads(mounts)[0]["Name"]
            environment["SCOPE_GUARD_POSTGRES_VOLUME_EXTERNAL"] = "true"
            environment["SCOPE_GUARD_POSTGRES_VOLUME"] = project + "-absent"
            assert (
                compose(
                    "up", "-d", "--no-build", entry="compose.postgres.yaml", check=False
                ).returncode
                != 0
            )
            environment["SCOPE_GUARD_POSTGRES_VOLUME"] = original_volume
            compose("up", "-d", "--no-build", "--wait", entry="compose.postgres.yaml")
            assert sql("SELECT count(*) FROM users") == "1"
            environment.pop("SCOPE_GUARD_POSTGRES_VOLUME_EXTERNAL")
            environment.pop("SCOPE_GUARD_POSTGRES_VOLUME")
            results.append(
                "external existing-volume mapping preserves data and refuses absent volume"
            )
            failed = compose("up", "-d", "--no-build", "--wait", check=False)
            assert failed.returncode != 0
            running = set(compose("ps", "--services", "--status", "running").stdout.split())
            assert running <= {"postgres"} and "postgres" in running
            assert "migration_failed" in logs()
            assert "scopeguard_dev_password" not in logs()
            results.append("existing volume preserved; migration failure blocks fresh dependents")
        finally:
            assert project.startswith("scg-startup-test-") and project.endswith(token)
            environment.pop("SCOPE_GUARD_POSTGRES_VOLUME_EXTERNAL", None)
            environment.pop("SCOPE_GUARD_POSTGRES_VOLUME", None)
            owned = run(
                "docker",
                "volume",
                "inspect",
                "--format",
                '{{index .Labels "com.docker.compose.project"}}',
                project + "_scope_creep_guard_postgres",
                check=False,
            )
            if owned.returncode == 0:
                assert owned.stdout.strip() == project
            compose("down", "--remove-orphans", check=False)
            found = run(
                "docker",
                "inspect",
                "--format",
                '{{index .Config.Labels "scope-guard.disposable"}}',
                storage,
                check=False,
            )
            if found.returncode == 0:
                assert found.stdout.strip() == token
                run("docker", "rm", "-f", storage)
            stand_owner = run(
                "docker",
                "inspect",
                "--format",
                '{{index .Config.Labels "scope-guard.disposable"}}',
                stand,
                check=False,
            )
            if stand_owner.returncode == 0:
                assert stand_owner.stdout.strip() == token
                run("docker", "rm", "-f", stand)
            network = run(
                "docker",
                "network",
                "inspect",
                "--format",
                '{{index .Labels "com.docker.compose.project"}}',
                project + "_default",
                check=False,
            )
            if network.returncode == 0:
                assert network.stdout.strip() == project
                run("docker", "network", "rm", project + "_default")
            for fixture in fault_images:
                owner = run(
                    "docker",
                    "image",
                    "inspect",
                    "--format",
                    '{{index .Config.Labels "scope-guard.disposable"}}',
                    fixture,
                )
                assert owner.stdout.strip() == token
                run("docker", "image", "rm", fixture)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-image", default="scope-guard-api:startup-test")
    parser.add_argument("--frontend-image", default="scope-guard-frontend:startup-test")
    parser.add_argument("--worker-image", default="scope-guard-worker:startup-test")
    parser.add_argument("--config-only", action="store_true")
    parser.add_argument(
        "--compose-binary", help="Checksum-verified standalone Compose for version tests"
    )
    args = parser.parse_args()
    print(json.dumps(verify(**vars(args)), indent=2))


if __name__ == "__main__":
    main()
