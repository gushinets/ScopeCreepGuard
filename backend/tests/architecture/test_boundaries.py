"""Enforce dependency direction, including imports inside functions."""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
BACKEND = ROOT / "backend/src/scope_guard"
API = ROOT / "apps/api/src/scope_guard_api"


def module_graph():
    result = {}
    for directory, prefix in [(BACKEND, "scope_guard"), (API, "scope_guard_api")]:
        for path in directory.rglob("*.py"):
            name = prefix + "." + ".".join(path.relative_to(directory).with_suffix("").parts)
            name = name.removesuffix(".__init__")
            result[name] = tuple(imports(path))
    return result


def reachable_dependencies(name, graph, stop=()):
    seen, pending = set(), [name]
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        if current not in stop:
            pending.extend(graph.get(current, ()))
    return seen - {name}


def imports(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            yield node.module


def test_domain_is_independent():
    assert (BACKEND / "domain").is_dir(), "Missing pure domain boundary"
    banned = (
        "fastapi",
        "starlette",
        "sqlalchemy",
        "alembic",
        "openai",
        "reportlab",
        "scope_guard_api",
        "scope_guard.services",
        "scope_guard.database",
        "scope_guard.integrations",
        "scope_guard.infrastructure",
        "scope_guard.core",
    )
    violations = [
        (str(path), name)
        for path in (BACKEND / "domain").rglob("*.py")
        for name in imports(path)
        if name.startswith(banned)
    ]
    assert not violations, violations


def test_services_depend_on_ports():
    banned = (
        "fastapi",
        "starlette",
        "sqlalchemy",
        "scope_guard_api",
        "scope_guard.database",
        "scope_guard.integrations",
        "scope_guard.infrastructure",
    )
    violations = [
        (str(path), name)
        for path in (BACKEND / "services").rglob("*.py")
        for name in imports(path)
        if name.startswith(banned)
    ]
    assert not violations, violations
    graph = module_graph()
    for name in graph:
        if name.startswith("scope_guard.services."):
            assert not [
                dependency
                for dependency in reachable_dependencies(name, graph)
                if dependency.startswith(banned)
            ], name


def test_routes_use_services():
    assert (API / "routes").is_dir(), "Missing API composition boundary"
    banned = ("sqlalchemy", "scope_guard.database", "scope_guard.integrations")
    violations = [
        (str(path), name)
        for path in (API / "routes").rglob("*.py")
        for name in imports(path)
        if name.startswith(banned)
    ]
    assert not violations, violations
    graph = module_graph()
    for name in graph:
        if name.startswith("scope_guard_api.routes."):
            assert not [
                dependency
                for dependency in reachable_dependencies(
                    name, graph, stop=("scope_guard_api.dependencies",)
                )
                if dependency.startswith(banned)
            ], name
    for path in (API / "routes").rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        assert ".state.database" not in source, path
        assert ".state.technical_operations" not in source, path


def test_dev1062_d08_llm_uses_paid_access_port():
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4

    import pytest

    from scope_guard.domain.drafts.workflow import WorkflowError
    from scope_guard.services.llm.access import PaidAccessDecision
    from scope_guard.services.llm.operations import LlmOperations

    graph = module_graph()
    assert "scope_guard.services.llm.access" in graph["scope_guard.services.llm.operations"]
    for module in (
        "scope_guard_api.routes.workflow",
        "scope_guard_api.routes.generation",
        "scope_guard.services.llm.operations",
    ):
        dependencies = reachable_dependencies(module, graph, stop=("scope_guard_api.dependencies",))
        assert not any(
            name.startswith(("httpx", "payments_portal_sdk", "scope_guard.integrations.anytoolai"))
            for name in dependencies
        )
    project = uuid4()
    llm = SimpleNamespace(prior=AsyncMock(return_value=None), insert=AsyncMock())
    workflow = SimpleNamespace(
        draft=AsyncMock(return_value={"projectId": str(project)}),
        project=AsyncMock(return_value={"id": str(project)}),
    )

    @asynccontextmanager
    async def work():
        yield SimpleNamespace(llm=llm, workflow=workflow)

    decision = AsyncMock(return_value=PaidAccessDecision.NO_RIGHT)
    access = SimpleNamespace(observe=AsyncMock(return_value=decision))
    operations = LlmOperations(
        work,
        SimpleNamespace(prior=AsyncMock(return_value=None)),
        {},
        language_selector=None,
        paid_access=access,
        paid_metered_operations=frozenset({"check"}),
    )
    operations.select_language = AsyncMock(return_value=({}, "en"))
    with pytest.raises(WorkflowError) as refused:
        asyncio.run(operations.admit(uuid4(), uuid4(), "check", {"operationId": str(uuid4())}))
    assert refused.value.status == 403
    decision.assert_awaited_once()
    llm.insert.assert_not_called()


def test_backend_never_imports_api():
    violations = [
        (str(path), name)
        for path in BACKEND.rglob("*.py")
        for name in imports(path)
        if name.startswith("scope_guard_api")
    ]
    assert not violations, violations
    assert not (BACKEND / "modules").exists()
    assert not (BACKEND / "infrastructure").exists()


def test_portal_boundary_stays_server_side():
    """The Portal client must not depend on transport, persistence or product services."""
    module = BACKEND / "integrations" / "anytoolai"
    assert module.is_dir(), "Missing AnyToolAI Portal boundary"
    banned = (
        "fastapi",
        "starlette",
        "sqlalchemy",
        "alembic",
        "scope_guard_api",
        "scope_guard.services",
        "scope_guard.database",
        "scope_guard.core",
    )
    violations = [
        (str(path), name)
        for path in module.rglob("*.py")
        for name in imports(path)
        if name.startswith(banned)
    ]
    assert not violations, violations
    verified = BACKEND / "domain" / "auth" / "portal.py"
    assert verified.is_file(), "Missing verified-owner domain module"
    assert not [
        name for name in imports(verified) if name.startswith(("httpx", "pydantic") + banned)
    ]


def test_D11_single_portal_module_and_composition():
    from scope_guard.core.config import Settings
    from scope_guard.integrations.anytoolai.settings import PortalEnvironment

    graph = module_graph()
    root = "scope_guard.integrations.anytoolai"
    route = "scope_guard_api.routes.manifest"
    assert {
        root + "." + name for name in ("auth", "errors", "manifest", "portal", "settings")
    } <= graph.keys()
    assert "scope_guard_api.dependencies" in graph[route]
    assert "scope_guard_api.bootstrap" in graph["scope_guard_api.dependencies"]
    assert {root + ".auth", root + ".manifest", root + ".portal"} <= set(
        graph["scope_guard_api.bootstrap"]
    )
    clients = []
    for directory in (BACKEND, API):
        for path in directory.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            if any(
                isinstance(node, ast.ClassDef) and node.name == "PortalClient" for node in tree.body
            ):
                clients.append(path)
    assert clients == [BACKEND / "integrations/anytoolai/portal.py"]
    assert {name for name in Settings.model_fields if name.startswith("portal_")} <= set(
        PortalEnvironment.model_fields
    )


def test_only_the_anytoolai_adapter_imports_the_public_sdk():
    adapter = "scope_guard.integrations.anytoolai.portal"
    graph = module_graph()
    uses_sdk = {
        module: [name for name in dependencies if name.startswith("payments_portal_sdk")]
        for module, dependencies in graph.items()
        if any(name.startswith("payments_portal_sdk") for name in dependencies)
    }
    assert uses_sdk == {adapter: ["payments_portal_sdk"]}
    assert "scope_guard.integrations.anytoolai.wire" not in graph
