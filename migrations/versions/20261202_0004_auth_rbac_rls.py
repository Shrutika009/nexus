"""Users, refresh tokens, an append-only audit log, and row-level security.

Three things happen here, and the order matters.

1. **Tables.** ``users`` (one org per user, one role), ``refresh_tokens`` (hashes
   only, with a family id for rotation and reuse detection) and ``audit_events``.

2. **An application role.** ``nexus_app`` is granted exactly the privileges the
   API needs and nothing else: no DDL, and no UPDATE or DELETE on the audit log.
   It is ``NOLOGIN`` on purpose, because the API never connects as it — each
   request does ``SET LOCAL ROLE nexus_app`` instead (see nexus/db/tenant.py).
   That is what makes RLS apply even though the connection owns the tables:
   policies are inert for a table owner and ignored entirely for a superuser.

3. **Row-level security** on every table holding tenant content, plus the audit
   log, keyed on ``current_setting('nexus.org_id')``. Unset, that reads as NULL
   and every policy denies, so forgetting to bind a session yields no rows
   rather than every tenant's rows. ``FORCE ROW LEVEL SECURITY`` keeps the owner
   subject to the policies too. ``users`` and ``refresh_tokens`` are excluded on
   purpose; the comment on ``AUTH_TABLES`` says why.

The audit log is append-only twice over: no UPDATE/DELETE privilege for the
application role, and a trigger that rejects both for everyone, owner included.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-02
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UUID = pg.UUID(as_uuid=True)
NOW = sa.text("now()")

APP_ROLE = "nexus_app"

# Put under row-level security: everything holding tenant *content*, plus the
# audit log.
RLS_TABLES = ("documents", "document_pages", "chunks", "audit_events")
# `users` and `refresh_tokens` are deliberately NOT in that list. Authentication
# has to find an account by email, and a token by its hash, *before* any tenant
# is known, so there is no org to bind the session to yet; under RLS those
# lookups return no rows and nobody can log in. That breakage is invisible when
# the application connects as a superuser, because superusers bypass RLS
# altogether -- which is exactly why it is written down here. These two tables
# are scoped in the application instead: every admin query filters on the
# caller's `org_id`, which comes from the access token, never from the request.
AUTH_TABLES = ("users", "refresh_tokens")
# Read/write for the API. `organizations` is read-only to it: orgs are created
# by an operator (`nexus-admin org create`), never by a request.
WRITABLE = ("documents", "document_pages", "chunks")


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", UUID, server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("org_id", UUID, nullable=False),
        sa.Column("email", sa.String(320), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
        sa.Column("last_login_at", sa.DateTime(timezone=True)),
        sa.PrimaryKeyConstraint("id", name="pk_users"),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name="fk_users_org_id_organizations",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("email", name="uq_users_email"),
        sa.CheckConstraint("role IN ('admin','member','viewer')", name="ck_users_role_valid"),
    )
    op.create_index("ix_users_org_id_created_at", "users", ["org_id", "created_at"])

    op.create_table(
        "refresh_tokens",
        sa.Column("id", UUID, server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("user_id", UUID, nullable=False),
        sa.Column("org_id", UUID, nullable=False),
        sa.Column("family_id", UUID, nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_reason", sa.String(100)),
        sa.PrimaryKeyConstraint("id", name="pk_refresh_tokens"),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_refresh_tokens_user_id_users", ondelete="CASCADE"
        ),
        sa.UniqueConstraint("token_hash", name="uq_refresh_tokens_token_hash"),
    )
    op.create_index("ix_refresh_tokens_user_id", "refresh_tokens", ["user_id"])
    op.create_index("ix_refresh_tokens_family_id", "refresh_tokens", ["family_id"])
    op.create_index("ix_refresh_tokens_expires_at", "refresh_tokens", ["expires_at"])

    op.create_table(
        "audit_events",
        sa.Column("id", UUID, server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("org_id", UUID, nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
        sa.Column("actor_user_id", UUID),
        sa.Column("actor_email", sa.String(320)),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("resource_type", sa.String(32)),
        sa.Column("resource_id", sa.String(64)),
        sa.Column("outcome", sa.String(16), server_default="success", nullable=False),
        sa.Column("request_id", sa.String(64)),
        sa.Column("ip", sa.String(45)),
        sa.Column("detail", pg.JSONB()),
        sa.PrimaryKeyConstraint("id", name="pk_audit_events"),
        # No foreign key to users: the record must outlive the user it names.
    )
    op.create_index("ix_audit_events_org_id_at", "audit_events", ["org_id", "at"])
    op.create_index("ix_audit_events_actor", "audit_events", ["org_id", "actor_user_id", "at"])

    # --- the audit log is append-only -------------------------------------
    op.execute(
        """
        CREATE OR REPLACE FUNCTION nexus_audit_append_only() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'audit_events is append-only (attempted %)', TG_OP;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        """
        CREATE TRIGGER audit_events_append_only
        BEFORE UPDATE OR DELETE ON audit_events
        FOR EACH ROW EXECUTE FUNCTION nexus_audit_append_only()
        """
    )

    # --- the application role ---------------------------------------------
    # NOLOGIN: reached only via SET LOCAL ROLE, never by connecting.
    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP_ROLE}') THEN
                CREATE ROLE {APP_ROLE} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
            END IF;
        END $$
        """
    )
    # The connecting role must be a member of it to SET ROLE (a superuser
    # already may; this makes a non-superuser owner work too).
    op.execute(f"GRANT {APP_ROLE} TO CURRENT_USER")
    op.execute(f"GRANT USAGE ON SCHEMA public TO {APP_ROLE}")
    op.execute(f"GRANT SELECT ON organizations TO {APP_ROLE}")
    for table in (*WRITABLE, *AUTH_TABLES):
        op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO {APP_ROLE}")
    # Deliberately no UPDATE or DELETE here.
    op.execute(f"GRANT SELECT, INSERT ON audit_events TO {APP_ROLE}")

    # --- row-level security ------------------------------------------------
    for table in RLS_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        # Without FORCE, the table owner silently bypasses every policy.
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        # NULL when unbound, so the comparison is NULL and the policy denies.
        op.execute(
            f"""
            CREATE POLICY {table}_tenant_isolation ON {table}
            USING (org_id = current_setting('nexus.org_id', true)::uuid)
            WITH CHECK (org_id = current_setting('nexus.org_id', true)::uuid)
            """
        )


def downgrade() -> None:
    for table in RLS_TABLES:
        op.execute(f"DROP POLICY IF EXISTS {table}_tenant_isolation ON {table}")
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")

    op.execute("DROP TRIGGER IF EXISTS audit_events_append_only ON audit_events")
    op.execute("DROP FUNCTION IF EXISTS nexus_audit_append_only()")

    op.drop_table("audit_events")
    op.drop_table("refresh_tokens")
    op.drop_table("users")

    # The role may still hold grants on tables this migration did not create.
    op.execute(f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {APP_ROLE}")
    op.execute(f"REVOKE USAGE ON SCHEMA public FROM {APP_ROLE}")
    op.execute(f"DROP ROLE IF EXISTS {APP_ROLE}")
