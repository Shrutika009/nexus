# 0009. Authentication, roles, and making row-level security actually apply

- **Status:** Accepted
- **Date:** 2026-12-02

## Context

[ADR 0003](0003-tenant-isolation.md) committed to two independent isolation layers: `org_id`
filters in the application and row-level security in Postgres. The second layer did not exist
yet, and the tenant came from an `X-Org-ID` header that any caller could set.

Three things had to be decided: how a caller proves who they are, what a role is allowed to do,
and — the part that is easy to get wrong — how to make RLS policies actually take effect.

## Decision

### Making RLS real: `SET LOCAL ROLE`

A policy on a table is **inert for the table's owner** and **ignored entirely for a superuser**.
Most deployments, and every local `docker compose up`, connect as exactly that. Writing policies
and stopping there would have produced isolation that passes review and does nothing.

So each request, after authenticating, runs two statements before any tenant query
(`nexus/db/tenant.py`):

```sql
SET LOCAL ROLE nexus_app;                          -- a role with NOBYPASSRLS
SELECT set_config('nexus.org_id', $1, true);       -- which tenant this transaction is
```

Both statements are `LOCAL`, so they end with the transaction and cannot leak to the next
request on a pooled connection. Requests routinely commit (an audit event, an upload) and then
keep querying, though, and a `LOCAL` binding would silently end at that first commit, leaving
the rest of the request on application filters alone. So the binding is stored on the session
and re-applied by an `after_begin` hook at the start of every later transaction on it
(`test_the_tenant_binding_survives_commit_and_rollback`).

`nexus_app` is `NOLOGIN`: the API never connects as it, it only switches into it, so no second
password or connection string is needed and the change is invisible to deployment. Tables are
also marked `FORCE ROW LEVEL SECURITY`, so the owner is subject to the policies too.

Policies compare `org_id` to `current_setting('nexus.org_id', true)::uuid`. Unset, that is NULL,
the comparison is NULL, and every policy denies. **Forgetting to bind yields no rows, not every
tenant's rows** — the failure mode points the safe way. A binding that cannot be established
fails the request with 503 rather than quietly continuing on application filters alone.

**Which tables, and the one place this does not work.** RLS covers the tables holding tenant
content — `documents`, `document_pages`, `chunks` — and `audit_events`. It deliberately does
*not* cover `users` and `refresh_tokens`: authentication has to find an account by email, and a
token by its hash, before any tenant is known, so there is no org to bind to yet and those
lookups would return nothing. Nobody could log in.

That failure is invisible in development, because a superuser bypasses RLS entirely and
`FORCE ROW LEVEL SECURITY` does not apply to one — so policies on `users` would look correct
locally and break only on a hardened deployment. Those two tables are scoped in the application
instead: every admin query filters on the caller's `org_id`, taken from the token and never from
the request body, and the cross-tenant suite covers each of those endpoints. A test asserts the
authentication lookups succeed as a `NOBYPASSRLS` role with nothing bound, so this cannot regress
into something that only works as a superuser.

The audit log *is* under RLS, so the login path binds the session as soon as the account is
identified and writes its audit row after that.

Trusted background work — the ingestion worker, migrations, the eval, the operator CLI — uses
unbound sessions, because it legitimately spans tenants.

### Tokens

- **Access token:** short-lived HS256 JWT (15 min) carrying user, org and role, so authorization
  needs no database round trip. The algorithm list is pinned to one value, which is what stops
  the `alg: none` and RS256→HS256 confusion attacks. The secret must be ≥32 bytes (RFC 7518 §3.2)
  and is required outside local/test.
- **Refresh token:** 256 bits of randomness, *not* a JWT, stored only as a SHA-256 hash, rotated
  on every use. Presenting an already-used token means two parties hold it, so the entire token
  family is revoked. That is OAuth 2.0's reuse detection, and it converts a silent theft into a
  forced re-login the user can notice.
- **The token is a claim, not an authority.** Every request reloads the user and compares org and
  active state, so a token that outlived a deactivation, a role change or a move between orgs is
  rejected rather than honoured. This is what makes the 15-minute window acceptable.

### Roles

Three ordered roles — `viewer < member < admin` — enforced in one dependency
(`require_role`), which also performs the tenant binding. An endpoint cannot be written that
checks the role but forgets the tenant, because it is the same call. The matrix is in
[docs/permissions.md](../permissions.md).

An admin is an admin **of one organization**. There is no cross-tenant role and no
"superadmin" over HTTP. Creating organizations is an operator action (`nexus-admin org create`),
so nothing reachable over the network can create a tenant or plant a user in another one.

### Audit log

Append-only, enforced twice: the application role has no `UPDATE` or `DELETE` privilege on
`audit_events`, and a trigger rejects both for every role including the owner. Retention
therefore requires an operator to disable the trigger deliberately, which is the intent — an
audit log that the application can rewrite is not evidence. Records denormalise the actor's
email so they stay readable after the user is deleted.

An event is inserted in the same transaction as the action it describes, so the two commit
together or not at all, and an audit failure fails the request. The alternative — log the problem
and carry on — produces a trail with silent holes exactly when something is going wrong, which is
the worst time to have one. The audit log is itself under row-level security, so the login path
binds the session to the account's tenant before writing its event.

## Alternatives considered

- **OIDC via Keycloak.** The right answer for an organization that already has an identity
  provider, and a fair amount of infrastructure for a single-service project. The provider
  interface here is small, so this remains an additive change rather than a rewrite.
- **A schema or database per tenant.** Strongest isolation; migrations and connection pools then
  scale with tenant count. Already rejected in [0003](0003-tenant-isolation.md).
- **Stateful sessions in Redis** instead of JWTs: instant revocation, but a lookup on every
  request and a new hard dependency on Redis for serving reads. The reload-the-user step buys
  most of the revocation benefit at the cost of one query that was already being made.
- **Connecting as a dedicated low-privilege role** rather than `SET LOCAL ROLE`: equivalent
  security, but needs a second credential and a migration path for every existing deployment.
  `SET LOCAL ROLE` gets the same guarantee with no deployment change.
- **Cookie-based sessions:** would need SameSite plus CSRF tokens. Bearer tokens suit an API
  consumed by a SPA and by scripts, and carry no CSRF exposure.
- **Composition rules for passwords** ("one capital, one symbol"): advised against by
  NIST SP 800-63B; they push people to predictable substitutions. Length only, with Argon2id.

## Consequences

- Every tenant-scoped request pays two extra round trips (`SET LOCAL ROLE`, `set_config`) plus
  one user lookup. They pipeline on the same connection and are negligible beside retrieval.
- Isolation for `users` and `refresh_tokens` rests on the application layer alone. That is a
  real asymmetry with the rest of the schema, and the reason it is acceptable is that neither
  table holds customer content: the worst a missed filter there leaks is an email address or a
  token hash, not a document.
- `X-Org-ID` still exists, but now off by default and impossible outside `local`/`test`. It grants
  a tenant with no user and no role, so it is unusable for testing authorization — which is why
  the auth suite turns it off and uses real tokens.
- Revocation is not instant: an access token works until it expires. Role changes, deactivation
  and admin revocation all drop refresh tokens, bounding exposure to the access token's lifetime.
- The isolation guarantee is testable without trusting the application: the suite runs unfiltered
  `SELECT * FROM documents` on a bound session and asserts it sees one tenant
  (`tests/integration/test_auth.py`).
