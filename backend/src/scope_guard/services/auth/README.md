# Authentication services

`AuthService` owns the Portal-delegated entry, callback, per-request owner
verification and logout. It receives a work factory, a Portal port, the consumer
ID and a clock. The AnyToolAI adapter converts SDK results and exceptions into
domain types and retains the current response's `Retry-After` hint.

## Delegation flow

- `start(browser_hash, return_to)` requires a configured Portal and database. It
  purges expired records, cancels this browser's pending attempt and stores one
  short-lived attempt: hashed state, PKCE challenge, private verifier and a local
  `return_to`. The state itself is never stored. It returns the authorize URL and
  the attempt ID. The API keeps that ID in a logout-only HttpOnly cookie so a
  failed database transaction can still identify the attempt.
- `callback(browser_hash, code, state, previous_token)` requires the product's
  43-character code and state. It spends the attempt in a committed transaction,
  calls the SDK exchange (which includes introspection), then publishes the
  server session in a second transaction. Publication rechecks the attempt under
  the same browser lock as start and logout. It resolves the owner, records the
  policy revision floor and creates a profile for a new owner. The session inherits the attempt UUID
  and uses a separate random credential. Recording browser activity
  and replacing the previous session share a savepoint. If either fails, the
  previous session remains usable and the attempt stays spent. The verified
  policy revision for an existing owner survives rollback of the login writes.
  A failed first login rolls back the new owner and its policy together.
- `owner(token)` verifies the session for both `/me` and protected routes.
  It rejects an absent or foreign cookie and introspects the saved delegation on
  every request with a usable session. An expired delegation or revoked parent
  closes the session. A dependency failure keeps the session and denies access
  with a retry hint. An invalid code is a login refusal only during exchange.
- `logout(token, browser_hash)` cancels this browser's pending and in-flight
  attempts without calling the Portal. Session deletion uses a savepoint so
  its failure can still commit the cancellation.
- `retry_logout(session_hash, browser_hash, attempt_id)` receives the original
  scope from a signed HttpOnly cookie valid for the 30-minute maximum V2
  delegation lifetime. Under the browser lock it removes the original attempt
  and any session that attempt published, then closes the original session.
  Later sign-ins have distinct IDs even at the same clock tick. Each tab
  selects its own retry with `X-SCG-Logout-Target`. This selector grants no
  access and is available even when introspection is temporarily unavailable.

## Failures

`errors.authRequired` (401) means no usable session; `errors.portalLoginInvalid`
(401) means the attempt, code, state or delegation was refused;
`errors.portalUnavailable` (503) means the dependency failed and access stays
closed, with `Retry-After` when the Portal supplied one. The client keeps the
raw responses and service key private. The service passes an opaque credential
between the client and the session repository. Only these adapters unwrap it.

## Storage and schema

Revision `0012_portal_sessions` keeps `users` as the owner table and adds
`portal_login_attempts`, `portal_sessions` and `portal_policy_revisions`. A row
holds either a complete Portal identity triple or a historical local credential
pair, never both; a session references only a Portal-bound owner. Historical rows
stay unreachable for sign-in and are never backfilled by email or UUID.
`AUTH_SECRET` remains the signing secret for browser and draft-proof signatures.

Migration authority stays the one-shot gate; API and workers only verify.
Historical catalogs and the frozen historical auth fixtures stay in their own
context and do not describe the current schema.
