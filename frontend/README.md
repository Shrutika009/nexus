# NEXUS web UI

React + TypeScript + Vite single-page app for NEXUS: sign-in, a document library with live
ingestion status, streaming answers with clickable citations that open the PDF at the cited page
(with the passage highlighted), and admin screens for users and the audit log. Design decisions:
[ADR 0010](../docs/adr/0010-web-frontend.md).

## Run it

With the whole stack (from the repo root): `make up`, then open http://localhost:8080. nginx
serves the built app and proxies `/v1` to the API.

For development with hot reload (Node 20.19+), with the API running on :8000:

```bash
npm ci
npm run dev        # http://localhost:5173, /v1 proxied to NEXUS_API_URL (default http://127.0.0.1:8000)
```

## Check it

```bash
npm run lint && npm run format:check && npm run typecheck && npm test && npm run build
npm run e2e        # Playwright against the running stack at E2E_BASE_URL (default http://127.0.0.1:8080)
```

The end-to-end test creates a fresh organization and admin through `nexus-admin` in the API
container, uploads `e2e/fixtures/travel-policy.pdf`, waits for ingestion, asks a question,
opens the cited page and checks the highlight, then checks the user list and the audit log. It
fails on any browser console error (including Content-Security-Policy violations). It needs an
LLM in Ollama; on a CPU-only machine a cold model can take minutes, so start the stack with a
longer `NEXUS_LLM_TIMEOUT_S` if answers time out.

`DEMO=1 npm run e2e -- --grep upload` also saves a screenshot per step to `e2e/demo-frames/`;
`../scripts/demo-gif.sh` turns them into `docs/demo.gif`.

> **Windows:** run Vitest from a path whose drive letter is upper-case (`C:\...`). Some terminals
> start in `c:\...`, which makes Vitest load itself twice and fail with "failed to find the
> current suite".

## Layout

```
src/
├── api/          client (tokens, refresh on 401), endpoints, SSE parser, response types
├── auth/         auth context and provider (session resume after reload)
├── components/   layout, guards, PDF viewer, answer view, upload panel, error boundary
├── pages/        ask, library, admin users, admin audit, sign-in
└── lib/          citation parsing, highlight matching, formatting
e2e/              Playwright tests and the fixture PDF
nginx.conf        production server: static files, /v1 proxy, security headers
```
