# Backend library

Python 3.12 / uv 0.11.19. The root uv workspace installs this library and the
separate apps/api distribution. From backend:

```sh
uv sync --locked --all-packages --all-groups --python 3.12
uv run python -m scope_guard.database.startup --database-url-env SCOPE_GUARD_DATABASE_URL
uv run uvicorn scope_guard_api.main:app --host 127.0.0.1 --port 8000 --reload --no-access-log --loop scope_guard.database.session:event_loop
uv run pytest --require-integration
uv run ruff check . ../apps/api
uv run ruff format --check . ../apps/api
uv run mypy src/scope_guard ../apps/api/src/scope_guard_api
uv run mypy --platform win32 src/scope_guard ../apps/api/src/scope_guard_api
uv run python scripts/export_openapi.py --check ../ci/contracts/openapi.json
```

Domain contains immutable types/rules and explicit repository contracts. Services
own use cases, read ports and explicit write UoWs. Database is the only SQLAlchemy
boundary; named query modules return detached read DTOs without ORM leakage.
Integrations implement provider, authentication and document interfaces. API
routes/schemas and concrete composition live in apps/api, never in this library.

Configuration retains SCOPE_GUARD_ names and DATABASE_URL/AUTH_SECRET/OPENAI_API_KEY
aliases. Native Settings supports optional .env. The migration service requires an
explicit SCOPE_GUARD_DATABASE_URL. API and workers do not run migrations. No import,
OpenAPI export, liveness or readiness check mutates schema. Readiness is a bounded
connectivity check with the existing sanitized 503 contract.

Alembic remains the only migration authority. Existing revisions and baseline
provenance are immutable. Empty/known-revision/explicit legacy-adoption guards
are preserved. Direct Alembic mutation is refused. The one-shot migration service
waits for PostgreSQL and holds advisory lock 642000001 on the transaction connection
through validation/upgrade/commit, bounded by a configurable 120-second lock wait.
Release startup resolves the single packaged head; explicit historical targets in
the CLI are reserved for staged operator transitions and disposable fixtures.
Unknown catalog/revision state fails without starting dependents or stamping schema.
See the root README for full/component Compose entry points and maintenance updates.
After reviewed legacy adoption, remove SCOPE_GUARD_ADOPT_LEGACY=true.

Tests own disposable PostgreSQL/Compose infrastructure. Never select an
application database or volume for verification. For checks without Docker,
select tests/unit, tests/api and tests/architecture. Preserve packaged fonts,
process limits, localized output, idempotency and historical snapshot semantics.

Registration and sign-in are delegated to the AnyToolAI Payment Portal. The
server-side client lives in `scope_guard.integrations.anytoolai`; the domain
module `scope_guard.domain.auth.portal` stays free of transport and persistence
types. `AuthService` binds one short-lived attempt to a browser, redeems it once
and introspects the delegation on every protected request. Startup requires
revision `0013_llm_command_aliases` and its complete catalog; run the existing
migration gate before starting the API.

There is no email process, SMTP adapter or local credential store. Historical
`users` rows without a Portal identity stay unreachable for sign-in; no backfill
by email or UUID is performed. `AUTH_SECRET` remains required for browser and
draft-proof signatures.

Portal integration tests use owned disposable PostgreSQL plus the controlled
double in `tests/portal_double.py`; `tests/portal_stand_server.py` serves the
same contract over HTTP for container checks. See the root README for settings,
errors, session termination and the update order.

## AnyToolAI Payment Portal

The manifest and introspection client live in `scope_guard.integrations.anytoolai`.
SCG is the sole execution and usage owner of this product. Use these values
for local registration pending test environment approval in DEV-1060.

| Registry field | Local value |
| --- | --- |
| Consumer ID | `scope-creep-guard` |
| Technical source ID | `scope-creep-guard` |
| Product ID | `scope_creep_guard` |
| Metric key | `scope_creep_guard.checks` |
| Unit | `check` |

Use the Portal instance's tenant and region. The local example uses
`anytoolai` and `ru`. The Portal registry assigns `backend-session:introspect`
to the SCG consumer. SCG assigns `manifest:read` to Portal.

| API runtime environment variable | Value |
| --- | --- |
| `SCOPE_GUARD_PORTAL_API_URL` | Portal API origin, with verified HTTPS or development loopback HTTP |
| `SCOPE_GUARD_PORTAL_CONSUMER_ID` | Registered consumer ID |
| `SCOPE_GUARD_PORTAL_TENANT_ID` | Portal instance tenant |
| `SCOPE_GUARD_PORTAL_REGION` | Portal instance region |
| `SCOPE_GUARD_PORTAL_INTROSPECT_TIMEOUT` | Total deadline in seconds, greater than zero and at most 30 |
| `SCOPE_GUARD_PORTAL_SERVICE_KEY` | SCG → Portal, the registry's `backend_to_portal_current_secret` |
| `SCOPE_GUARD_PORTAL_BACKEND_SERVICE_KEY` | Portal → SCG, the registry's `portal_to_backend_current_secret` |
| `SCOPE_GUARD_PORTAL_BACKEND_PREVIOUS_SERVICE_KEY` | Optional Portal → SCG overlap, the registry's `portal_to_backend_previous_secret` |
| `SCOPE_GUARD_PORTAL_BACKEND_PERMISSIONS` | Space-separated inbound permissions. Unset or empty grants none |

Supply these variables in the shell or deployment environment used to launch
Compose. The backend service passes them through at runtime. Keep Portal keys
out of the root `.env`, `.env.local`, `backend/.env`, image build arguments and
browser environment. Those dotenv files serve multiple roles. Use distinct
keys for all directions and rotation slots. For each direction put the new
key on the receiving side first, switch the sender, verify both directions, and
remove the previous slot from the receiver. For browser login settings, see the
[Portal configuration in the root README](../README.md#настройки-anytoolai-payment-portal).
Set the inbound key and permissions to enable manifest access. To run the API
with only the service integration, supply the settings above, including the
explicit introspection timeout, and leave the browser authorize and callback
URLs unset. The manifest can be served without PostgreSQL in this mode.
The deployment Compose configuration enables browser login and supplies a
2-second introspection timeout by default.

Portal reads `GET /internal/v1/capability-manifest?tenant_id=anytoolai&region=ru`
on the SCG Nginx origin. Send its inbound service Bearer and omit browser
headers. Expect 200 with V1 for the configured scope, 401 for a wrong key, and
403 for a different scope or missing permission. SCG uses
`POST /internal/v1/backend-sessions/introspect` on the Portal API origin. The
body carries only the delegated user token. A syntactically valid, unissued
delegation yields `401 backend_parent_authority_invalid` with the correct
service key and `401 service_unauthorized` with the reverse-direction key. A
live delegation yields V2 with the user's Portal UUID and a UTC deadline.

Run these checks from the SCG root with a local Portal checkout, OpenSSL for
the TLS fixtures and disposable test infrastructure. Initialize both
repositories' locked Python environments first. Run Portal's
`npm run repo:doctor` and `npm run repo:setup` with Python 3.12
and its documented Node/npm versions. For the F02 parser check,
`npm run sync:api` in Portal supplies the required `.venv`.

```sh
uv lock --check
uv run --no-sync python scripts/test_backend.py --require-integration -q
uv run --no-sync python backend/scripts/verify_docker_startup.py --config-only
docker build --target runner --build-arg SOURCE_REVISION="$(git rev-parse HEAD)" -t scope-guard-frontend:dev1058 frontend
(cd backend && uv run --no-sync python scripts/verify_react_proxy.py --image scope-guard-frontend:dev1058)
PYTHON_DOTENV_DISABLED=1 LITELLM_LOCAL_MODEL_COST_MAP=True uv run --no-sync python backend/scripts/verify_portal_contract.py ../payments-portal
(cd frontend && corepack pnpm install --frozen-lockfile)
bash ci/scripts/check-contracts.sh
```

In the Portal checkout, run the focused counterpart tests.

```sh
python scripts/repo.py test api-fast --pytest-args apps/api/tests/test_kernel_manifest_client.py apps/api/tests/test_any766_technical_sources.py apps/api/tests/test_kernel_session_delegation.py -q
```

For the local peer check, start both real API processes and the SCG Nginx image
with isolated databases. Start Portal with `npm run repo:up` or the documented
host API workflow. Set `PAID_ACCESS_CLOCK_SKEW_SECONDS` and register the SCG
consumer in `BACKEND_CONSUMERS` with its two directional keys and reachable SCG
origin. Set `BACKEND_CALLBACKS` to its public consumer/callback projection. The
callback for DEV-1057 is `/portal-session/callback` on the SCG origin. Use
addresses reachable from the respective processes. If replacing legacy
discovery, explicitly register `platform-kernel` with its previous product
allowlist. Keep the existing consumers and begin with an empty SCG allowlist.
Then allow only `scope_creep_guard` for SCG and increase its policy revision.
Compare the public catalog list and SCG detail before and after the change,
check that the old product remains readable, and verify both service
directions and key overlap before retiring the old keys.

The contract script's F03 case checks the runbook text. Confirm F03 by reviewing
the recorded outcome of each applicable check and the reason for each skip.
Record source revisions, working-tree changes, image IDs and revision labels,
status codes and sanitized outcomes. Keep credentials, cookies and raw
delegations out of evidence. SCG covers C02–C05, C07–C12 and its receiving
side of C17. The local peer check also covers C01 and the sending and receiving
integration paths. C06 requires purchase history. C13–C16 are Portal
registration checks. The browser callback, paid access and purchases belong
to the corresponding integration tasks.
