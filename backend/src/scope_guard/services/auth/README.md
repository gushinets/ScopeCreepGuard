# Authentication services

`AuthService` owns the Portal-delegated entry, callback, per-request owner
verification and logout. It receives a work factory, a Portal port, the consumer
id and a clock; no transport or persistence type crosses this boundary.

## Delegation flow

- `start(browser_hash, return_to)` requires a configured Portal and database. It
  purges expired records, cancels this browser's pending attempt and stores one
  short-lived attempt: hashed state, PKCE challenge, private verifier and a local
  `return_to`. The state itself is never stored. It returns the authorize URL built
  by the Portal client.
- `callback(browser_hash, code, state, previous_token)` refuses anything that is
  not the product's own 43-character code and state before touching a dependency.
  It spends the attempt atomically and commits before any Portal call, so a lost
  answer never retries the exchange. Only after exchange and introspection does
  it resolve or create the owner, create the profile for a new owner, record the
  policy revision floor and open a server session. Recording browser activity
  and replacing the previous session share a savepoint. If either fails, the
  previous session remains usable and the attempt stays spent. The verified
  policy revision for an existing owner survives rollback of the login writes.
  A failed first login rolls back the new owner and its policy together.
- `owner(token)` refuses an absent or foreign cookie before any dependency is
  consulted. A stored session only says which delegation to introspect: every
  protected request introspects again. An expired delegation or revoked parent
  closes the session. A dependency failure keeps the session and denies access
  with a retry hint. An invalid code is a login refusal only during exchange.
- `logout(token, browser_hash)` ends the current session and this browser's
  pending attempt without calling the Portal.
- `retry_logout(session_hash)` revokes only the session identified by a signed
  HttpOnly cookie. The cookie covers the 30-minute maximum V2 delegation
  lifetime. Each tab sends its original `X-SCG-Logout-Target` selector, so
  retries leave newer sessions and pending login attempts alone.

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
