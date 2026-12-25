# DEV-1058 Payment Portal verification

The [verification commands](../../../backend/README.md#anytoolai-payment-portal) were run with synthetic credentials and isolated fixtures on 2026-12-25.

- SCG revision `1b039a1ef01a3c0403932878c323e6a44c281e83` with local DEV-1058 changes to the Portal settings, API startup, tests, contract verifier and README files. The tested tracked diff had SHA-256 `aaacc5817c62fc764360ab62f532d6aed6cb156d0c2a1cfc31a191e3ad910752`.
- Payment Portal revision `ca3f4c403fe39bbb63701890e014d535f70563ce` with a clean working tree. F01 checked the integration guides at their pinned revision.
- The frontend image `scope-guard-frontend:dev1058-f03-1798211006` was built with ID `sha256:4ab2adff36b9d09c9d2362ac84daf1e9d1e235b49b872be656e8500ea8a89f58` and revision label `1b039a1ef01a3c0403932878c323e6a44c281e83`. The frontend source matched that revision.
- The backend integration suite used the disposable `postgres:17-alpine` fixture image with ID `sha256:84962f84a57fd2e6333de040999ad81cb6497e10bbf428579955fec06c5db325`.

| Side | Check | Result |
| --- | --- | --- |
| SCG API | A01 configuration and D01 startup | Six focused cases passed. A01 assembled service settings with and without a previous key, and empty permissions granted nothing. D01 returned V1 with HTTP 200 after FastAPI startup for both workflow settings and for an alternate tenant and region. No database or outbound Portal request was used. Browser login still failed startup without a database. |
| SCG backend | Settings, manifest route, browser authentication, Portal client, manifest contract, architecture and PostgreSQL integration | All 1,349 backend tests passed with integration required. Invalid and opposite-direction credentials were rejected. Scope and permission checks returned 403. The receiving key rotation accepted both keys during overlap, then rejected the retired key. |
| SCG Compose and Nginx | Backend-only key injection, routing, authorization headers and proxy failure behavior | The Compose configuration check passed on 5.3.1 and 2.24.0 with synthetic settings. The frontend image passed 32 proxy assertions against controlled upstreams, including manifest forwarding, refusal paths and sanitized diagnostics. |
| SCG and Portal | F01, F02 and the runbook text check | F01 passed for the pinned links and locally consistent IDs. Portal accepted the V1 response from the started SCG API and rejected the wrong unit, duplicate metric and missing product reference. The F03 command reported the runbook text check and directed the reader to review recorded results. |
| SCG tooling | Locked Python and frontend dependencies, OpenAPI and TypeScript contracts, lint and format | Lock and contract checks passed. The frozen frontend install and Ruff checks passed. |
| Portal | Local setup and focused counterpart tests | The doctor, setup and API sync commands passed with Python 3.12. The manifest client, technical sources and session delegation suites passed 191 tests. |

The isolated results cover the SCG checks for C02–C05 and C07–C12 and the SCG receiving side of C17. F01 records locally consistent parameters. Confirmation of the registered values and the formal AC1 check are assigned to [DEV-1060](https://linear.app/paveldik/issue/DEV-1060).

The verifier did not start a registered Portal and SCG peer stack. C01 catalog preservation, live manifest retrieval and introspection, pilot registration checks C13–C16, and the complete two-sided C17 rotation remain pending test registration. C06 and paid purchase flows require separate purchase history and are outside this run.
