"""Binding a database session to one tenant.

Second layer of defence for tenant isolation (docs/adr/0003-tenant-isolation.md).
Each table holding tenant content, and the audit log, has row-level security
keyed on ``nexus.org_id``, so a query that forgets its ``WHERE org_id = ...``
returns nothing instead of another company's rows. (``users`` and
``refresh_tokens`` are outside it so that logging in is possible at all;
migration 0004 explains that.)

Two statements make that real:

* ``SET LOCAL ROLE`` switches into a role without ``BYPASSRLS``. Without it the
  policies are inert whenever the application connects as the table owner or a
  superuser, which is the normal case in development and in many deployments.
* ``SET LOCAL nexus.org_id`` tells the policies which tenant this transaction
  is. Unset, it reads as NULL and every policy denies, so the failure mode of
  forgetting to bind is "no rows", never "all rows".

Both are ``LOCAL``: they last until the end of the transaction and cannot leak
to the next request that borrows the same pooled connection.

Trusted background work (the ingestion worker, migrations, the eval) uses
plain sessions and is not bound, because it legitimately spans tenants.
"""

import re
import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from nexus.core.config import Settings

ORG_SETTING = "nexus.org_id"
_SAFE_ROLE = re.compile(r"\A[a-z_][a-z0-9_]{0,62}\Z")


class TenantBindingError(RuntimeError):
    """The session could not be restricted to one tenant, so the request must fail."""


def _check_role(role: str) -> str:
    # A role name can't be parameterised in SET ROLE, so it is validated
    # instead. It comes from configuration, not from a request.
    if not _SAFE_ROLE.match(role):
        raise TenantBindingError(f"invalid NEXUS_DB_APP_ROLE {role!r}")
    return role


async def bind_tenant(session: AsyncSession, org_id: uuid.UUID, settings: Settings) -> None:
    """Restrict ``session``'s current transaction to ``org_id``.

    Call this before any tenant-scoped query, on every session that serves a
    request. Safe to call more than once per transaction.
    """
    if role := settings.db_app_role:
        try:
            await session.execute(text(f"SET LOCAL ROLE {_check_role(role)}"))
        except Exception as exc:  # the role is missing or not granted
            raise TenantBindingError(
                f"cannot switch to database role {role!r}: {exc}. Run migrations, or set "
                "NEXUS_DB_APP_ROLE='' to rely on application-level filtering alone."
            ) from exc
    # set_config(..., is_local=true) is SET LOCAL, but takes a bind parameter.
    await session.execute(
        text(f"SELECT set_config('{ORG_SETTING}', :org, true)"), {"org": str(org_id)}
    )


async def current_tenant(session: AsyncSession) -> uuid.UUID | None:
    """The tenant this transaction is bound to, for assertions and tests."""
    value = await session.scalar(text(f"SELECT current_setting('{ORG_SETTING}', true)"))
    return uuid.UUID(value) if value else None
