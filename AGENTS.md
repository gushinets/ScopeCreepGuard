<!-- BEGIN:nextjs-agent-rules -->

# This is NOT the Next.js you know

This version has breaking changes — APIs, conventions, and file structure may all differ from your training data. Read the relevant guide in `node_modules/next/dist/docs/` (resolved from this file's directory; in monorepos the `next` package may not be visible from the repo root) before writing any code. Heed deprecation notices.

This block is written and re-added by `next dev` — verify at `node_modules/next/dist/server/lib/generate-agent-files.js`. Removing it from a diff only re-creates the uncommitted change; committing it with your work keeps the tree clean.

<!-- END:nextjs-agent-rules -->

Store future implementation plans in `docs/architecture/plans/`. Follow that
directory's README for naming and handoff structure; `docs/plans.md` is a historical
document, not a plan directory. Inspect Git state and preserve unrelated local
changes before starting work.

## AnyToolAI Payment Portal

Follow the Portal [integration guide](https://github.com/gushinets/payments-portal/blob/c25616d083a73618fb163900f76904bd30fce0d4/docs/integrations/external-backend-integration.md),
[agent instructions](https://github.com/gushinets/payments-portal/blob/c25616d083a73618fb163900f76904bd30fce0d4/docs/integrations/agent-instructions.md),
and [acceptance checklist](https://github.com/gushinets/payments-portal/blob/c25616d083a73618fb163900f76904bd30fce0d4/docs/integrations/acceptance-checklist.md#common-contract).
Use the [SCG configuration and verification instructions](backend/README.md#anytoolai-payment-portal).

## Docker startup and verification

- From root, `docker compose up -d --build` uses root `compose.yaml` with shared
  service definitions under `deploy/compose/`. Bare invocation from deploy on
  current Compose works
  through its non-secret `.env` bootstrap (`COMPOSE_FILE=../compose.yaml`). Component entry points are
  `deploy/compose.{postgres,backend,frontend,llm-worker,export-worker}.yaml`. Do not invent feature-overlay combinations.
- Full end-to-end verification requires PostgreSQL, migrate, backend, app, both
  workers, with private test object storage. Component checks prove only their
  bounded scope, not full application readiness.
- Tests must use unique Compose project names and disposable databases/volumes.
  Never reset a database or remove a volume without explicit authorization.
- Use the one-shot migration gate and documented maintenance update sequence.
  API/workers must not mutate schemas during startup. Never bypass legacy
  adoption/backfill checks or set an overlay migration target.
- Before claiming verification, record the tested Git revision, local source
  changes, freshly built image IDs and revision labels. Preserve unrelated local
  files, especially untracked reports and evidence.

- Compose definitions live in `deploy/compose/`; preserve existing `deploy/proxy/`
  and `deploy/silo/`. Bare root and deploy invocations automatically load
  root `.env` on current Compose. Compose 2.24.0 needs `--env-file ../.env`
  when starting from deploy (root startup remains automatic). Keep `deploy/.env`
  a tracked, non-secret COMPOSE_FILE bootstrap;
  application secrets belong only in root/role env files. Explicit component
  invocations may use `--env-file ../.env` from deploy. Helpers select root `.env`
  explicitly. Do not duplicate service definitions across the root/deploy includes.
- Preserve the existing project name (`scopecreepguard` default, explicit `-p`
  or `COMPOSE_PROJECT_NAME` for existing/custom deployments). Never introduce
  global named volumes that break disposable test isolation.
- Registration and sign-in are delegated to the AnyToolAI Payment Portal; the
  product stores no passwords and sends no email. Only the `backend` service
  receives `SCOPE_GUARD_PORTAL_SERVICE_KEY`, and only through a secret
  environment value: never the web image, workers, images or test output. Portal
  calls are server-side Bearer requests to the configured API origin, without
  redirects or a browser Origin, and a dependency failure fails closed. Do not
  restore local registration, password recovery, SMTP or Mailpit.

- Keep include paths and role runtime settings compatible with Compose 2.24.0 and
  current Compose; do not restore relative include env_file sentinels or cross-file
  runtime extends. Configuration tests use copied, synthetic deployment fixtures
  so optional include dotenv loading cannot read developer secrets.
- PRs target main or `codex/any-758-email-verification-password-reset`. Validation
  uses the proposed merged state. The branch policy checks the actual PR head
  against its actual base; integration-targeted tasks may merge base updates,
  while main-targeted PRs retain the no-merge-commits policy.
