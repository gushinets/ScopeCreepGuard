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
revision `0017_guest_limits` and its complete catalog. Run the existing
migration gate before starting the API.

With guest access enabled, all API replicas must use the same session and
operation limits and `AUTH_SECRET`. PostgreSQL reserves each new guest session
per client address and each accepted guest operation service-wide in the same
transaction as the corresponding write. Hourly and daily windows reset on UTC
boundaries. See [guest settings](../README.md#гостевой-доступ) and
[trusted proxies](../deploy/proxy/README.md#trusted-client-sources).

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
URLs unset. A manifest-only deployment can serve it without PostgreSQL.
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

### Local live contract checks

Follow the [browser and deployment checklist](../README.md#проверка-двух-путей-входа-с-локальным-portal).
On a clean Portal register `scope-creep-guard` with `allowed_products=[]` and
`backend-session:exchange` and `backend-session:introspect`. Supply matching
tenant, region and callback settings. Keep the two directional keys distinct.

- Verify both readiness endpoints and the SCG entry endpoint. With a synthetic
  unissued access token, Portal introspection should refuse the credential with
  the SCG-to-Portal key and refuse service authorization with the reverse key.
- Verify code issuance, one V2 exchange, immediate introspection and a second
  introspection on an authenticated project read. Use the reverse key to read
  `/internal/v1/capability-manifest?tenant_id=anytoolai&region=ru` directly on SCG.
  The V1 manifest lists the product and its check metric.
- Compare catalog responses before and after registration and the mode switch.
  An empty product list stays empty in the isolated registry. In a populated
  test registry compare product IDs and available cards as well.
- Use a separate Portal registry with a second authorized test consumer to
  verify consumer binding. Issue one SCG code with a valid verifier. The other
  consumer must not redeem it, SCG must redeem it once, and the other consumer
  must not introspect the resulting delegation.

### Paid access rollout

1. Apply the one-shot migration through `scope_guard.database.startup` before
   starting the API and workers. Revision `0015_portal_access` adds a durable
   access revision floor and snapshot evidence per consumer, tenant, region and
   Portal UUID. Existing policy revision floors still apply.
2. Register the product and fixed callback with the Portal and set SCG's inbound
   permissions to `manifest:read access:invalidate`. Verify the exact JSON POST
   `/internal/v1/access-invalidations` through the SCG proxy. Require an empty
   204 after commit, a 503 when persistence fails, and retention of the revision
   after restarting SCG on the same database. Enable the Portal billing worker
   and confirm the registered recipient has a reachable SCG origin.
3. Increase the consumer policy revision and grant `access-snapshot:read` on
   Portal. Each new metered admission reads `GET /internal/v1/access-snapshots/{user_id}`
   for the UUID proven by V2, with one `tenant_id` and one `region`. SCG uses the
   configured Portal introspection timeout as the total GET budget.

The server composition selects metered operations. Standard SCG currently selects
none. For a disposable live check, create a local Uvicorn module importing
`scope_guard_api.main.app` and set
`app.state.paid_metered_operations = frozenset({"check"})`. Run Uvicorn with this
module on loopback and keep the LLM worker stopped. Use the same signed-in browser
to switch between a verified owner with a test purchase and a verified owner
without one. Both `POST /api/v2/drafts/{id}/analyses` and `POST /api/analyze`
use the paid check in this composition. Verify the grant and the purchased
`scope_creep_guard.checks` package in V3, submit a fresh command, and compare the
Portal allowance and SCG operation counts. Reconcile a provider block in the
isolated Portal and require matching pending, delivered and SCG revisions.
Repeat admission and status polling after restarting SCG. Stop and restart only
the Portal API before V2, and separately between V2 and V3, to verify recovery
with the same SCG session.

An authenticated owner without a current grant and an unambiguous nonzero
package receives 403 `errors.paidAccessRequired`. A failed V3 read, invalid
snapshot, stale revisions or failure to persist the observation receives 503
`errors.paidAccessUnavailable`. V2 dependency failure is 503
`errors.portalUnavailable`, and loss or expiry of the SCG session is 401
`errors.authRequired`. Admission checks do not reserve or spend units. Portal's
quantity is the purchased amount. Accepted operation retries and status reads
remain available to the verified owner after paid access ends.

SCG has no server-side trial entitlement yet. Tests cover guest requests and
reject a client-supplied `trial` flag. Whether an active trial survives paid
access revocation or a Portal outage remains unverified until SCG supports trials.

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
