# ANY-640 compatibility gate

The project, history, draft, evaluation and generation examples in `http.json`
come from the historical TypeScript handlers and Drizzle queries. Their baseline
uses synthetic current-user, locale and LLM inputs. The auth examples now describe
Portal delegation. Start and callback replace local registration and login.
The session response contains only the internal owner ID. UUIDs, codes, PKCE
challenges and cookies are symbolic. The fixture clock starts at 09:00 UTC
on 10 October 2026.

`projects.json` retains 19 TypeScript parser cases covering validation order,
JavaScript whitespace, omitted and null clients, ignored browser fields,
calendar dates and monetary behavior. Python unit tests replay these vectors.

Run from the repository root.

```sh
node ci/scripts/check-gateways.mjs --suite contracts
```

This suite checks the request and response models, localized errors, wire dates
and JSONL serialization. The HTTP journeys use a built Vite preview, FastAPI,
a disposable PostgreSQL database and a controlled Portal. Build the frontend
first, then run each suite.

```sh
node ci/scripts/check-gateways.mjs --suite auth-gateway
node ci/scripts/check-gateways.mjs --suite drafts-gateway
node ci/scripts/check-gateways.mjs --suite generation-gateway
```

The gateways exercise browser-bound attempts, owner isolation, replay refusal,
parent revocation and dependency failures. Draft-proof JOSE vectors remain
covered by the frontend and backend proof tests.
