# 0010. Web frontend: one origin, tokens in memory, citations that open the page

- **Status:** Accepted
- **Date:** 2026-12-05

## Context

Phase 5 adds the web UI: sign-in, a document library with live ingestion status, streaming
answers, citations that open the source PDF at the cited page, and admin screens for users and
the audit log. The API already existed and enforces every rule (roles, tenant isolation,
citation checking), so the open questions were about how a browser should talk to it safely.

## Decisions

**React + TypeScript + Vite, TanStack Query, React Router.** A single-page app is a static
bundle: no Node process in production. TanStack Query owns server state (caching, polling,
invalidation after a mutation), so components hold only UI state. TypeScript runs in strict mode
with `noUncheckedIndexedAccess`, and ESLint uses `typescript-eslint`'s strict type-checked rules.

**One origin, no CORS.** nginx serves the built app and proxies `/v1` to the API
(`frontend/nginx.conf`); in development the Vite dev server does the same. The API gains no CORS
configuration and no knowledge of the frontend, and the browser sends no cross-origin requests
at all. The proxy streams in both directions: `proxy_buffering off` for Server-Sent Events,
`proxy_request_buffering off` so an upload goes straight to the API's own streaming upload.

**Tokens.** The access token (15 minutes) lives only in a JavaScript variable. The refresh
token is kept in `sessionStorage`, so a reload doesn't sign the user out, and it is cleared on
sign-out and when the tab closes. This is a deliberate trade-off:

- An `HttpOnly` cookie would hide the refresh token from scripts entirely, but it needs CSRF
  protection and cookie handling in an API that is otherwise purely bearer-token. The API's
  refresh tokens are single-use with reuse detection ([ADR 0009](0009-auth-and-rbac.md)): a
  stolen token that is used after the real client has rotated it revokes the whole session.
- What actually stops script injection here is a strict **Content-Security-Policy**: scripts
  only from this origin, no `eval` (pdf.js runs with `isEvalSupported: false`; only
  `wasm-unsafe-eval` for its image decoders), no inline scripts, `frame-ancestors 'none'`. The
  end-to-end test fails on any console error, so a CSP violation fails that test.
- Concurrent requests that all hit a 401 share **one** refresh call. Refresh tokens are
  single-use, so two parallel refreshes would look like a replay and end the session.

**Streaming over `fetch`, not `EventSource`.** `EventSource` can only make GET requests without
headers; answering is a POST with a bearer token. The stream is read with `fetch` and parsed
per the event-stream format (`src/api/sse.ts`, with tests for events split across network
reads, CRLF split across reads, and multi-byte characters split across reads). Stopping an
answer aborts the request, which cancels generation on the server
([ADR 0008](0008-generation-citations-streaming.md)). The UI renders the final `done` payload as
the answer, because the server may replace an uncited answer with an abstention after streaming.

**Citations open the PDF at the page.** A new endpoint, `GET /v1/documents/{id}/file`, streams
the original PDF from object storage (never fully loaded into memory), served inline as
`application/pdf` with `nosniff`, tenant-scoped like every other read, and recorded in the audit
log as `document.viewed`. pdf.js renders it in the browser. The cited chunk is highlighted by
matching the page's text runs against the chunk's normalised text; runs under 12 characters are
never highlighted, because short phrases occur everywhere. Text is HTML-escaped before it enters
pdf.js's text layer. pdf.js's fonts, character maps and decoders are served from this origin,
so the CSP never has to allow a CDN.

**The UI hides what a role can't do; the API decides.** Viewers don't see upload, and non-admins
don't see the admin screens, but every permission is still checked by the API
([permissions](../permissions.md)). Hiding is convenience, not security.

## Consequences

- One more image (`nexus-web`, nginx-unprivileged) and one more compose service (`web`, port
  8080). The API image is unchanged apart from the new endpoint.
- The PDF viewer and admin screens are loaded on demand. pdf.js is most of the code; the main
  bundle is 378 kB (119 kB gzipped), and the viewer is loaded the first time a document is opened.
- **Audit IPs behind the proxy.** The API records `request.client`, which is now nginx. nginx
  sends `X-Forwarded-For`, but uvicorn only trusts it from addresses in `FORWARDED_ALLOW_IPS`;
  a deployment must set that to its proxy's address. Until then, the audit log records the
  proxy's IP rather than the user's.
- **Testing.** Unit and component tests (Vitest, Testing Library) run in CI with lint, format,
  type checks and a production build. The end-to-end test (Playwright) drives the real stack:
  sign in, upload, wait for ingestion, ask, open the citation, check the highlight, then check
  the audit log. It needs Ollama with an LLM, so it runs locally (`make web-e2e`), not in CI.

## Alternatives considered

- **Next.js / server rendering:** a Node server in production for an app that is entirely behind
  a sign-in, with no SEO need. Rejected.
- **`HttpOnly` refresh cookie:** stronger against XSS; adds CSRF handling and a second auth
  mechanism to the API. Worth revisiting with OIDC in a later phase.
- **Opening the PDF in a new tab at `#page=N`:** no highlight, depends on the browser's viewer,
  and needs the token in the URL or a cookie. Rejected.
