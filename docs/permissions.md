# Permissions

Three roles, ordered: **admin** can do everything **member** can, which can do everything
**viewer** can. A user belongs to exactly one organization and holds exactly one role there.

Both checks happen in one dependency (`require_role` in `src/nexus/api/deps.py`), which also
binds the database session to the caller's tenant — so an endpoint cannot be written that
verifies the role but forgets the tenant. See
[ADR 0009](adr/0009-auth-and-rbac.md).

## Matrix

| Endpoint | viewer | member | admin |
|---|:--:|:--:|:--:|
| `POST /v1/auth/login`, `/refresh`, `/logout` | — | — | — |
| `GET /v1/auth/me` | ✅ | ✅ | ✅ |
| `GET /v1/documents` | ✅ | ✅ | ✅ |
| `GET /v1/documents/{id}` | ✅ | ✅ | ✅ |
| `GET /v1/documents/{id}/chunks` | ✅ | ✅ | ✅ |
| `GET /v1/documents/{id}/file` (the original PDF; audited) | ✅ | ✅ | ✅ |
| `POST /v1/search` | ✅ | ✅ | ✅ |
| `POST /v1/answers`, `/answers/stream` | ✅ | ✅ | ✅ |
| `POST /v1/documents` (upload) | ❌ | ✅ | ✅ |
| `POST /v1/documents/{id}/retry` | ❌ | ✅ | ✅ |
| `GET /v1/admin/users` | ❌ | ❌ | ✅ |
| `POST /v1/admin/users` | ❌ | ❌ | ✅ |
| `PATCH /v1/admin/users/{id}` | ❌ | ❌ | ✅ |
| `POST /v1/admin/users/{id}/revoke-sessions` | ❌ | ❌ | ✅ |
| `GET /v1/admin/audit` | ❌ | ❌ | ✅ |

"—" means no authentication is required: the login endpoints are how a caller gets a token in
the first place. Everything else returns **401** without a valid token and **403** with a token
whose role is too low.

## What no role can do

These are not permissions anyone can be granted, because there is no code path for them:

| Action | Why not |
|---|---|
| Read, search or answer over another org's documents | Row-level security plus an `org_id` filter on every query. An unfiltered `SELECT` on a bound session returns only the caller's tenant. |
| Create, read or modify a user in another org | The org always comes from the caller's access token, never from the request body or a path parameter. Enforced in the application: `users` and `refresh_tokens` are the two tables outside RLS, because authentication has to find an account before any tenant is known ([ADR 0009](adr/0009-auth-and-rbac.md)). |
| Read another org's audit log | Row-level security, same as the content tables. |
| Create an organization | Operator action only: `nexus-admin org create`. Nothing reachable over HTTP creates a tenant. |
| Edit or delete an audit record | No privilege for the application role, and a trigger refuses `UPDATE`/`DELETE` for every role including the table owner. |
| Grant itself more database privileges, or run DDL | `nexus_app` is `NOLOGIN`, `NOSUPERUSER`, `NOCREATEROLE`, `NOBYPASSRLS`, with table grants only. |

A request for another org's resource returns **404**, not 403: whether a document exists is
itself information.

## Self-lockout guards

An admin cannot remove their own admin role or deactivate their own account (both **409**), so an
organization cannot be left with no administrator through a single mistake. Removing the *last*
admin by deactivating a different account is still possible and is not currently prevented.

## What takes effect when

| Change | Effect on existing sessions |
|---|---|
| Role changed | Refresh tokens revoked; the current access token still works until it expires (≤15 min by default), but carries the **new** role, because the role is reloaded from the database on every request. |
| Account deactivated | Rejected on the next request, immediately. |
| `revoke-sessions` | Refresh tokens revoked; the access token works until it expires. |
| Refresh token reused | The whole token family is revoked and the user must sign in again. |

## How this is tested

`tests/integration/test_auth.py` runs with row-level security active and real tokens (the
`X-Org-ID` development header is switched off for that module). Every isolation test *attempts*
to cross a boundary and asserts it fails, including ones that bypass the application entirely
and query Postgres directly on a bound session.

Two tests exist specifically to stop a silent regression: one asserts the authentication lookups
work as a `NOBYPASSRLS` role with no tenant bound, and one asserts the login audit row is
accepted by the audit log's policy. Without them, putting `users` under RLS would pass every
test locally — a superuser bypasses RLS — and break login on a hardened deployment.
