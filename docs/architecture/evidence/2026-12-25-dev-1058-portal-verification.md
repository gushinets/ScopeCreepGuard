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

## F02 and F03 rerun

SCG was at `29c5ba0c0b3529d306cf0a608461c07c7fc8f2d7` with local changes to the verifier, session event handling and their regression tests. The SHA-256 of `git diff --binary -- backend frontend` was `e22e275135436534a1529dc39d4cdbc30fc0558df6302d4f07b526be4c86943a`. The Portal checkout remained clean at the revision above.

- A01, D01, the browser startup guard and F02 passed all seven focused cases. F02 previously failed at startup with browser login settings and no database. Both F02 and the full contract command now pass with those settings, with synthetic database URLs and with an invalid local dotenv file. A separate run blocked network connections and reads of that file. SCG returned HTTP 200 and restored its environment and working directory. Portal accepted V1 and rejected all three invalid variants. F01 and the runbook text check passed.
- All 1,350 SCG backend tests passed with PostgreSQL required. The first run saw one HTTP 500 on login start during a logout test. The cause remains unknown. The same scenario passed 25 consecutive times on fresh databases, and 1,000 additional login starts succeeded.
- All 513 frontend tests, 20 HTTP contract tests, 15 CI tests and 191 focused Portal tests passed. The frontend regression covers focus and persisted page restoration immediately after a failed logout. Both browser journeys passed on a disposable stack with 53 active drafts. A failed save started no CSV download and retry returned HTTP 200 with the preserved edit.
- Both Compose versions, the full stack with the Portal test server, 31 runtime checks, 32 proxy checks, worker checks, contract generation, static analysis, build and PDF checks passed. The registered peer and purchase checks have the same limits described above.

The application images used tag `dev1058-f02-29c5ba0-15088326` and the SCG revision label above. The PostgreSQL image was unchanged. PostgreSQL and the private storage fixtures had no revision labels.

| Image or fixture | Image ID |
| --- | --- |
| Backend | `sha256:d60bb6a5e71104edc6a0ba690fb82898304a4efe9e18e90b1540362e66e7e91e` |
| Worker | `sha256:7ed43da9e5bbddb64282a3c6e2fc3b09bf60b9bce1b58d64a8f85ec9b8f9e8ea` |
| Frontend | `sha256:49760b242d822b9b37ee84a85a9483a680bed5f274cee7708971e27910f6a4c6` |
| Gateway checks, backend | `sha256:cad7c6693179ca5be20d8a323af9e72e4c5ced948b38425749607417badbc6d3` |
| Gateway checks, frontend | `sha256:bbb060e855ccecd28ce5880f18b3e7a74c76730b43407de6540a126af1384a52` |
| Private storage, Compose smoke | `sha256:f07c0d19f957a60732907cc895166d342f3659e809bbc1f3131ae6bf1c86f321` |
| Private storage, browser tests | `sha256:c726c92b5a49c97fd590c95ad08c710e4bf4b0c37ac727e43ce24902a49c5442` |
| Private storage, final backend suite | `sha256:5aa1741ee5894e2253d017db047bf1a594dc987374b1a6c8808bbae3f0d21f3e` |

## A02 and A03 diagnostic checks

SCG revision `f5bacaa34aa6de8ee161789dd479d52bb10b4e87` with changes to `Settings` and its tests produced SHA-256 `dc71b1ecd9ba1b28183b42d71ff455e96668d46914046a497521389496537129` for `git diff --binary -- backend`. The Portal checkout and PostgreSQL image were unchanged.

Before the fix, a missing tenant or an API URL with credentials exposed the input dictionary through both structured error formats. After the fix, all 18 service-only cases across environment variables, dotenv and constructor arguments rejected the invalid configuration with the original reason and no input values. The checks covered both rotation states. A separate A01–A04 run inside the backend image with networking disabled found no keys or URL credentials in text, `repr`, `errors()` or `json()`.

The rerun passed 1,351 backend tests with PostgreSQL required, 513 frontend tests, 20 HTTP contract tests, 15 CI tests, 191 focused Portal tests and both browser journeys. The contract, proxy, worker, Compose, PDF, build and static checks passed. The Portal test server and registration limits described above still apply.

The application and gateway images used tag `dev1058-a02-f5bacaa-18692464` and the SCG revision label above. Private storage had no revision label.

| Image or fixture | Image ID |
| --- | --- |
| Backend | `sha256:6eeb31fa973eba7e783ff15cf2df9527787c0b1d971a1e86b6dfa7ef6875087f` |
| Worker | `sha256:3b9ff97eedbe2d1f6317d7675c3b5db207377a0a649775ed6572233ab1defb81` |
| Frontend | `sha256:273ab35dfbec277b727e66c9dfc12fdc62ce6f32ebf095f6b99b945a2b978d64` |
| Gateway checks, backend | `sha256:ca0c2225e8de7cc987f7458d75d87c937d1e4cdad7add333a638e68fca629aca` |
| Gateway checks, frontend | `sha256:220ca8a3ca7dd3e05047cab6325520a506a477b963e15e6b778e4bd7e2085673` |
| Private storage, Compose and browser tests | `sha256:a96c0691b5251f6ec67523cf534ea94d0730092ede56f4da54c9351f9427a408` |
| Private storage, backend suite | `sha256:3c4dd12041b3e7fc1e216ad4ec24e22bd8c5a425a4fa3d17f0faf8db051ce5f6` |
