"""Authentication, RBAC and tenant isolation against real Postgres.

The isolation tests here are the point of the suite: each one *tries* to cross a
tenant boundary and must fail. They run with row-level security active, so a
failure here means either the application filter or the database policy has a
hole.
"""

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from typing import Protocol

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.auth.passwords import hash_password
from nexus.auth.tokens import issue_access_token
from nexus.core.config import Settings
from nexus.db.models import Organization, Role, User
from nexus.db.tenant import bind_tenant, current_tenant
from nexus.devtools.pdfgen import PdfWriter
from nexus.ingest.pipeline import IngestContext, Outcome, ingest_document

pytestmark = pytest.mark.integration

PASSWORD = "a-perfectly-fine-passphrase"  # noqa: S105 (a test fixture)


@pytest.fixture
def settings(settings: Settings) -> Settings:
    """Real tokens only: the X-Org-ID escape hatch is off for this module."""
    return settings.model_copy(update={"dev_org_header": False})


@dataclass
class Account:
    org_id: uuid.UUID
    user_id: uuid.UUID
    email: str
    role: Role
    access: str
    refresh: str

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.access}"}


class MakeAccount(Protocol):
    """Creates an organization (or joins one) with a user of ``role``, and logs in."""

    async def __call__(
        self, role: Role = Role.ADMIN, *, org_id: uuid.UUID | None = None
    ) -> Account: ...


@pytest.fixture
def make_account(
    sessionmaker: async_sessionmaker[AsyncSession],
    client: httpx.AsyncClient,
    settings: Settings,
) -> MakeAccount:
    async def make(role: Role = Role.ADMIN, *, org_id: uuid.UUID | None = None) -> Account:
        async with sessionmaker() as s:
            if org_id is None:
                org = Organization(name=f"test-{secrets.token_hex(3)}")
                s.add(org)
                await s.flush()
                org_id = org.id
            user = User(
                org_id=org_id,
                email=f"{secrets.token_hex(4)}@example.com",
                password_hash=hash_password(PASSWORD, settings),
                role=role.value,
                is_active=True,
            )
            s.add(user)
            await s.commit()
            user_id, email = user.id, user.email

        resp = await client.post("/v1/auth/login", json={"email": email, "password": PASSWORD})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        return Account(
            org_id=org_id,
            user_id=user_id,
            email=email,
            role=role,
            access=body["access_token"],
            refresh=body["refresh_token"],
        )

    return make


def _pdf(topic: str, secret: str) -> bytes:
    w = PdfWriter()
    w.heading(f"{topic} Handbook", 1)
    w.paragraph(f"The {topic} codeword is {secret}.")
    return w.to_bytes()


async def _upload(
    client: httpx.AsyncClient, ctx: IngestContext, account: Account, topic: str, secret: str
) -> uuid.UUID:
    resp = await client.post(
        "/v1/documents",
        params={"filename": f"{topic}.pdf"},
        content=_pdf(topic, secret),
        headers={**account.headers, "Content-Type": "application/pdf"},
    )
    assert resp.status_code == 202, resp.text
    doc_id = uuid.UUID(resp.json()["id"])
    assert await ingest_document(ctx, doc_id) == Outcome.READY
    return doc_id


# --- logging in ---------------------------------------------------------------


async def test_a_correct_password_returns_a_usable_token(
    client: httpx.AsyncClient, make_account: MakeAccount
) -> None:
    account = await make_account(Role.MEMBER)

    resp = await client.get("/v1/auth/me", headers=account.headers)

    assert resp.status_code == 200
    body = resp.json()
    assert body["email"] == account.email
    assert body["org_id"] == str(account.org_id)
    assert body["role"] == "member"
    assert body["authenticated_by"] == "access-token"


async def test_a_wrong_password_and_an_unknown_email_are_indistinguishable(
    client: httpx.AsyncClient, make_account: MakeAccount
) -> None:
    account = await make_account()

    wrong = await client.post(
        "/v1/auth/login", json={"email": account.email, "password": "not-the-password"}
    )
    unknown = await client.post(
        "/v1/auth/login", json={"email": "nobody@example.com", "password": PASSWORD}
    )

    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json()["detail"] == unknown.json()["detail"]


async def test_a_deactivated_account_cannot_log_in_or_use_its_old_token(
    client: httpx.AsyncClient,
    make_account: MakeAccount,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    account = await make_account()
    async with sessionmaker() as s:
        await s.execute(
            text("UPDATE users SET is_active = false WHERE id = :id"), {"id": account.user_id}
        )
        await s.commit()

    # The token is still cryptographically valid, but the account is reloaded.
    assert (await client.get("/v1/auth/me", headers=account.headers)).status_code == 401
    login = await client.post("/v1/auth/login", json={"email": account.email, "password": PASSWORD})
    assert login.status_code == 401


async def test_a_request_with_no_credentials_is_challenged(client: httpx.AsyncClient) -> None:
    resp = await client.get("/v1/documents")

    assert resp.status_code == 401
    assert resp.headers["WWW-Authenticate"] == "Bearer"


async def test_the_dev_org_header_is_refused_when_it_is_not_enabled(
    client: httpx.AsyncClient, make_account: MakeAccount
) -> None:
    account = await make_account()

    resp = await client.get("/v1/documents", headers={"X-Org-ID": str(account.org_id)})

    assert resp.status_code == 401
    assert "not accepted" in resp.json()["detail"]


async def test_a_token_signed_by_someone_else_is_refused(
    client: httpx.AsyncClient, make_account: MakeAccount, settings: Settings
) -> None:
    account = await make_account()
    forged, _ = issue_access_token(
        settings.model_copy(update={"jwt_secret": settings.jwt_secret.__class__("z" * 40)}),
        user_id=account.user_id,
        org_id=account.org_id,
        role=Role.ADMIN,
        email=account.email,
    )

    resp = await client.get("/v1/auth/me", headers={"Authorization": f"Bearer {forged}"})

    assert resp.status_code == 401


async def test_a_token_claiming_another_org_is_refused(
    client: httpx.AsyncClient, make_account: MakeAccount, settings: Settings
) -> None:
    mine, theirs = await make_account(), await make_account()
    # Correctly signed, but the org claim disagrees with the user's real org.
    lie, _ = issue_access_token(
        settings,
        user_id=mine.user_id,
        org_id=theirs.org_id,
        role=Role.ADMIN,
        email=mine.email,
    )

    resp = await client.get("/v1/auth/me", headers={"Authorization": f"Bearer {lie}"})

    assert resp.status_code == 401
    assert "no longer matches" in resp.json()["detail"]


# --- refresh rotation ---------------------------------------------------------


async def test_refreshing_returns_a_new_pair(
    client: httpx.AsyncClient, make_account: MakeAccount
) -> None:
    account = await make_account()

    resp = await client.post("/v1/auth/refresh", json={"refresh_token": account.refresh})

    assert resp.status_code == 200
    body = resp.json()
    assert body["refresh_token"] != account.refresh
    assert (
        await client.get("/v1/auth/me", headers={"Authorization": f"Bearer {body['access_token']}"})
    ).status_code == 200


async def test_reusing_a_refresh_token_ends_the_whole_session(
    client: httpx.AsyncClient, make_account: MakeAccount
) -> None:
    account = await make_account()
    rotated = (
        await client.post("/v1/auth/refresh", json={"refresh_token": account.refresh})
    ).json()

    # Someone replays the old token: both copies must stop working.
    replay = await client.post("/v1/auth/refresh", json={"refresh_token": account.refresh})
    after = await client.post("/v1/auth/refresh", json={"refresh_token": rotated["refresh_token"]})

    assert replay.status_code == 401
    assert "sign in again" in replay.json()["detail"]
    assert after.status_code == 401  # the legitimate client is logged out too


async def test_logging_out_invalidates_the_refresh_token(
    client: httpx.AsyncClient, make_account: MakeAccount
) -> None:
    account = await make_account()

    assert (
        await client.post("/v1/auth/logout", json={"refresh_token": account.refresh})
    ).status_code == 204
    assert (
        await client.post("/v1/auth/refresh", json={"refresh_token": account.refresh})
    ).status_code == 401


async def test_logging_out_an_unknown_token_still_succeeds(client: httpx.AsyncClient) -> None:
    # Reporting otherwise would reveal which tokens exist.
    resp = await client.post("/v1/auth/logout", json={"refresh_token": "nope"})

    assert resp.status_code == 204


async def test_changing_a_users_role_ends_their_sessions(
    client: httpx.AsyncClient, make_account: MakeAccount
) -> None:
    admin = await make_account(Role.ADMIN)
    member = await make_account(Role.MEMBER, org_id=admin.org_id)

    patch = await client.patch(
        f"/v1/admin/users/{member.user_id}", json={"role": "viewer"}, headers=admin.headers
    )

    assert patch.status_code == 200
    assert (
        await client.post("/v1/auth/refresh", json={"refresh_token": member.refresh})
    ).status_code == 401


# --- roles --------------------------------------------------------------------


async def test_a_viewer_can_read_but_not_upload(
    client: httpx.AsyncClient, make_account: MakeAccount
) -> None:
    viewer = await make_account(Role.VIEWER)

    assert (await client.get("/v1/documents", headers=viewer.headers)).status_code == 200
    resp = await client.post(
        "/v1/documents",
        params={"filename": "x.pdf"},
        content=_pdf("x", "SECRET"),
        headers={**viewer.headers, "Content-Type": "application/pdf"},
    )

    assert resp.status_code == 403
    assert "requires the member role" in resp.json()["detail"]


async def test_a_viewer_can_search_and_ask(
    client: httpx.AsyncClient, make_account: MakeAccount
) -> None:
    viewer = await make_account(Role.VIEWER)

    assert (
        await client.post("/v1/search", json={"query": "anything"}, headers=viewer.headers)
    ).status_code == 200
    assert (
        await client.post("/v1/answers", json={"question": "anything?"}, headers=viewer.headers)
    ).status_code == 200


@pytest.mark.parametrize("role", [Role.VIEWER, Role.MEMBER])
async def test_only_an_admin_reaches_the_admin_endpoints(
    client: httpx.AsyncClient, make_account: MakeAccount, role: Role
) -> None:
    account = await make_account(role)

    assert (await client.get("/v1/admin/users", headers=account.headers)).status_code == 403
    assert (await client.get("/v1/admin/audit", headers=account.headers)).status_code == 403


async def test_an_admin_can_create_a_user_who_can_then_log_in(
    client: httpx.AsyncClient, make_account: MakeAccount
) -> None:
    admin = await make_account(Role.ADMIN)
    # Unique: email is unique across the deployment and the test database persists.
    email = f"newcomer-{secrets.token_hex(4)}@example.com"

    created = await client.post(
        "/v1/admin/users",
        json={"email": email, "password": PASSWORD, "role": "member"},
        headers=admin.headers,
    )

    assert created.status_code == 201
    assert created.json()["role"] == "member"
    login = await client.post("/v1/auth/login", json={"email": email, "password": PASSWORD})
    assert login.status_code == 200
    assert login.json()["org_id"] == str(admin.org_id)


async def test_a_weak_password_is_refused_when_creating_a_user(
    client: httpx.AsyncClient, make_account: MakeAccount
) -> None:
    admin = await make_account(Role.ADMIN)

    resp = await client.post(
        "/v1/admin/users",
        json={"email": f"weak-{secrets.token_hex(4)}@example.com", "password": "short"},
        headers=admin.headers,
    )

    assert resp.status_code == 422


async def test_an_admin_cannot_lock_themselves_out(
    client: httpx.AsyncClient, make_account: MakeAccount
) -> None:
    admin = await make_account(Role.ADMIN)

    demote = await client.patch(
        f"/v1/admin/users/{admin.user_id}", json={"role": "viewer"}, headers=admin.headers
    )
    disable = await client.patch(
        f"/v1/admin/users/{admin.user_id}", json={"is_active": False}, headers=admin.headers
    )

    assert demote.status_code == 409
    assert disable.status_code == 409


# --- tenant isolation: every one of these must fail to cross ------------------


async def test_a_token_cannot_read_another_orgs_document(
    client: httpx.AsyncClient, ingest_ctx: IngestContext, make_account: MakeAccount
) -> None:
    mine, theirs = await make_account(), await make_account()
    doc_id = await _upload(client, ingest_ctx, theirs, "payroll", "ZEPPELIN")

    direct = await client.get(f"/v1/documents/{doc_id}", headers=mine.headers)
    chunks = await client.get(f"/v1/documents/{doc_id}/chunks", headers=mine.headers)
    file = await client.get(f"/v1/documents/{doc_id}/file", headers=mine.headers)
    listing = await client.get("/v1/documents", headers=mine.headers)

    # 404, not 403: existence is itself information.
    assert direct.status_code == 404
    assert chunks.status_code == 404
    assert file.status_code == 404
    assert b"ZEPPELIN" not in file.content
    assert listing.json()["total"] == 0


async def test_any_role_in_the_org_can_open_the_original_pdf_and_it_is_audited(
    client: httpx.AsyncClient, ingest_ctx: IngestContext, make_account: MakeAccount
) -> None:
    admin = await make_account(Role.ADMIN)
    viewer = await make_account(Role.VIEWER, org_id=admin.org_id)
    doc_id = await _upload(client, ingest_ctx, admin, "travel", "MERIDIAN")

    resp = await client.get(f"/v1/documents/{doc_id}/file", headers=viewer.headers)
    anonymous = await client.get(f"/v1/documents/{doc_id}/file")

    assert resp.status_code == 200
    stored = (await client.get(f"/v1/documents/{doc_id}", headers=viewer.headers)).json()
    assert hashlib.sha256(resp.content).hexdigest() == stored["sha256"]
    assert resp.headers["content-type"] == "application/pdf"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["content-disposition"].startswith("inline;")
    assert anonymous.status_code == 401
    events = (
        await client.get(
            "/v1/admin/audit", params={"action": "document.viewed"}, headers=admin.headers
        )
    ).json()["items"]
    assert [(e["resource_id"], e["actor_email"]) for e in events] == [(str(doc_id), viewer.email)]


async def test_a_token_cannot_retry_another_orgs_document(
    client: httpx.AsyncClient, ingest_ctx: IngestContext, make_account: MakeAccount
) -> None:
    mine, theirs = await make_account(), await make_account()
    doc_id = await _upload(client, ingest_ctx, theirs, "fleet", "CARAVAN")

    resp = await client.post(f"/v1/documents/{doc_id}/retry", headers=mine.headers)

    assert resp.status_code == 404


@pytest.mark.parametrize("mode", ["hybrid", "dense", "sparse"])
async def test_search_never_crosses_a_tenant_boundary(
    client: httpx.AsyncClient, ingest_ctx: IngestContext, make_account: MakeAccount, mode: str
) -> None:
    mine, theirs = await make_account(), await make_account()
    await _upload(client, ingest_ctx, theirs, "payroll", "ZEPPELIN")

    resp = await client.post(
        "/v1/search",
        json={"query": "payroll codeword ZEPPELIN", "mode": mode},
        headers=mine.headers,
    )

    assert resp.status_code == 200
    assert resp.json()["hits"] == []
    assert "ZEPPELIN" not in resp.text


async def test_answering_never_crosses_a_tenant_boundary(
    client: httpx.AsyncClient, ingest_ctx: IngestContext, make_account: MakeAccount
) -> None:
    mine, theirs = await make_account(), await make_account()
    await _upload(client, ingest_ctx, theirs, "payroll", "ZEPPELIN")

    resp = await client.post(
        "/v1/answers", json={"question": "What is the payroll codeword?"}, headers=mine.headers
    )

    assert resp.json()["sources"] == []
    assert resp.json()["abstained"] is True
    assert "ZEPPELIN" not in resp.text


async def test_naming_another_orgs_document_id_does_not_reach_it(
    client: httpx.AsyncClient, ingest_ctx: IngestContext, make_account: MakeAccount
) -> None:
    mine, theirs = await make_account(), await make_account()
    doc_id = await _upload(client, ingest_ctx, theirs, "payroll", "ZEPPELIN")

    resp = await client.post(
        "/v1/search",
        json={"query": "codeword", "document_ids": [str(doc_id)]},
        headers=mine.headers,
    )

    assert resp.json()["hits"] == []


async def test_an_admin_cannot_see_or_touch_another_orgs_users(
    client: httpx.AsyncClient, make_account: MakeAccount
) -> None:
    mine, theirs = await make_account(Role.ADMIN), await make_account(Role.ADMIN)

    listing = await client.get("/v1/admin/users", headers=mine.headers)
    patch = await client.patch(
        f"/v1/admin/users/{theirs.user_id}", json={"role": "viewer"}, headers=mine.headers
    )
    revoke = await client.post(
        f"/v1/admin/users/{theirs.user_id}/revoke-sessions", headers=mine.headers
    )

    assert {u["id"] for u in listing.json()["items"]} == {str(mine.user_id)}
    assert patch.status_code == 404
    assert revoke.status_code == 404


async def test_an_admin_cannot_read_another_orgs_audit_log(
    client: httpx.AsyncClient, make_account: MakeAccount
) -> None:
    mine, theirs = await make_account(Role.ADMIN), await make_account(Role.ADMIN)

    resp = await client.get("/v1/admin/audit", headers=mine.headers)

    assert resp.status_code == 200
    actors = {e["actor_email"] for e in resp.json()["items"]}
    assert theirs.email not in actors


async def test_a_new_user_created_by_an_admin_lands_in_that_admins_org(
    client: httpx.AsyncClient,
    make_account: MakeAccount,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    mine, theirs = await make_account(Role.ADMIN), await make_account(Role.ADMIN)
    email = f"planted-{secrets.token_hex(4)}@example.com"

    await client.post(
        "/v1/admin/users",
        json={"email": email, "password": PASSWORD, "role": "admin"},
        headers=mine.headers,
    )

    async with sessionmaker() as s:
        org_id = await s.scalar(text("SELECT org_id FROM users WHERE email = :e"), {"e": email})
    assert org_id == mine.org_id
    assert org_id != theirs.org_id


# --- the database layer on its own ---------------------------------------------


async def test_row_level_security_hides_other_tenants_from_a_bound_session(
    client: httpx.AsyncClient,
    ingest_ctx: IngestContext,
    make_account: MakeAccount,
    sessionmaker: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> None:
    """The application filter removed: the database alone must still isolate."""
    mine, theirs = await make_account(), await make_account()
    await _upload(client, ingest_ctx, theirs, "payroll", "ZEPPELIN")
    await _upload(client, ingest_ctx, mine, "travel", "MERIDIAN")

    async with sessionmaker() as s:
        await bind_tenant(s, mine.org_id, settings)
        # Deliberately unfiltered queries: only RLS stands between them and
        # the other tenant's rows.
        docs = (await s.execute(text("SELECT filename FROM documents"))).scalars().all()
        chunks = await s.scalar(text("SELECT count(*) FROM chunks"))
        others = await s.scalar(
            text("SELECT count(*) FROM documents WHERE org_id = :o"), {"o": theirs.org_id}
        )

    assert set(docs) == {"travel.pdf"}
    assert chunks and chunks > 0
    assert others == 0


async def test_the_tenant_binding_survives_commit_and_rollback(
    client: httpx.AsyncClient,
    ingest_ctx: IngestContext,
    make_account: MakeAccount,
    sessionmaker: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> None:
    """Endpoints commit an audit row and then keep querying on the same session.

    The binding is SET LOCAL, so it would end with the first transaction; every
    later transaction must be bound again, or RLS silently stops applying.
    """
    mine, theirs = await make_account(), await make_account()
    await _upload(client, ingest_ctx, theirs, "payroll", "ZEPPELIN")
    await _upload(client, ingest_ctx, mine, "travel", "MERIDIAN")

    async def visible(s: AsyncSession) -> set[str]:
        return set((await s.execute(text("SELECT filename FROM documents"))).scalars().all())

    async with sessionmaker() as s:
        await bind_tenant(s, mine.org_id, settings)
        assert await visible(s) == {"travel.pdf"}
        await s.commit()
        assert await current_tenant(s) == mine.org_id
        assert await s.scalar(text("SELECT current_user")) == settings.db_app_role
        assert await visible(s) == {"travel.pdf"}
        await s.rollback()
        assert await visible(s) == {"travel.pdf"}

    async with sessionmaker() as s:  # a fresh session from the pool is not bound
        assert await current_tenant(s) is None


async def test_an_unbound_session_sees_no_tenant_rows_at_all(
    client: httpx.AsyncClient,
    ingest_ctx: IngestContext,
    make_account: MakeAccount,
    sessionmaker: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> None:
    """Forgetting to bind must fail closed."""
    account = await make_account()
    await _upload(client, ingest_ctx, account, "travel", "MERIDIAN")

    async with sessionmaker() as s:
        # The role, but no org: every policy evaluates against NULL.
        await s.execute(text(f"SET LOCAL ROLE {settings.db_app_role}"))
        visible = await s.scalar(text("SELECT count(*) FROM documents"))

    assert visible == 0


async def test_a_bound_session_cannot_write_into_another_tenant(
    make_account: MakeAccount, sessionmaker: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    mine, theirs = await make_account(), await make_account()

    async with sessionmaker() as s:
        await bind_tenant(s, mine.org_id, settings)
        with pytest.raises(Exception, match="row-level security"):
            await s.execute(
                text(
                    "INSERT INTO documents (id, org_id, filename, content_type, size_bytes,"
                    " sha256, storage_key, status) VALUES (gen_random_uuid(), :o, 'evil.pdf',"
                    " 'application/pdf', 1, 'x', 'k', 'ready')"
                ),
                {"o": theirs.org_id},
            )


# --- the audit log ------------------------------------------------------------


async def test_logging_in_searching_and_being_denied_are_all_recorded(
    client: httpx.AsyncClient, make_account: MakeAccount
) -> None:
    admin = await make_account(Role.ADMIN)
    viewer = await make_account(Role.VIEWER, org_id=admin.org_id)
    await client.post("/v1/search", json={"query": "anything"}, headers=viewer.headers)
    await client.post(
        "/v1/documents",
        params={"filename": "x.pdf"},
        content=_pdf("x", "S"),
        headers={**viewer.headers, "Content-Type": "application/pdf"},
    )

    events = (await client.get("/v1/admin/audit", headers=admin.headers)).json()["items"]
    by_action = {e["action"] for e in events}

    assert "auth.login" in by_action
    assert "search.query" in by_action
    assert "access.denied" in by_action
    denial = next(e for e in events if e["action"] == "access.denied")
    assert denial["outcome"] == "denied"
    assert denial["actor_email"] == viewer.email
    assert denial["detail"]["needed"] == "member"
    assert denial["request_id"]


async def test_a_failed_login_is_recorded_against_the_account(
    client: httpx.AsyncClient, make_account: MakeAccount
) -> None:
    admin = await make_account(Role.ADMIN)
    await client.post("/v1/auth/login", json={"email": admin.email, "password": "wrong"})

    events = (
        await client.get(
            "/v1/admin/audit", params={"action": "auth.login_failed"}, headers=admin.headers
        )
    ).json()["items"]

    assert len(events) == 1
    assert events[0]["outcome"] == "failure"
    assert events[0]["detail"]["reason"] == "bad_password"


async def test_an_uploaded_document_is_recorded(
    client: httpx.AsyncClient, ingest_ctx: IngestContext, make_account: MakeAccount
) -> None:
    admin = await make_account(Role.ADMIN)
    doc_id = await _upload(client, ingest_ctx, admin, "travel", "MERIDIAN")

    events = (
        await client.get(
            "/v1/admin/audit", params={"action": "document.uploaded"}, headers=admin.headers
        )
    ).json()["items"]

    assert [e["resource_id"] for e in events] == [str(doc_id)]
    assert events[0]["detail"]["filename"] == "travel.pdf"


async def test_the_audit_log_cannot_be_edited_or_deleted(
    client: httpx.AsyncClient,
    make_account: MakeAccount,
    sessionmaker: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> None:
    account = await make_account()

    async with sessionmaker() as s:
        await bind_tenant(s, account.org_id, settings)
        with pytest.raises(Exception, match=r"permission denied|append-only"):
            await s.execute(text("UPDATE audit_events SET action = 'tampered'"))
    async with sessionmaker() as s:
        await bind_tenant(s, account.org_id, settings)
        with pytest.raises(Exception, match=r"permission denied|append-only"):
            await s.execute(text("DELETE FROM audit_events"))


async def test_even_the_owning_role_cannot_rewrite_history(
    client: httpx.AsyncClient,
    make_account: MakeAccount,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    await make_account()  # produces at least one login event

    async with sessionmaker() as s:
        # No SET ROLE: this is the table owner, and the trigger still refuses.
        with pytest.raises(Exception, match="append-only"):
            await s.execute(text("UPDATE audit_events SET action = 'tampered'"))


async def test_authentication_works_without_the_superuser_rls_bypass(
    client: httpx.AsyncClient,
    make_account: MakeAccount,
    sessionmaker: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> None:
    """Logging in must not depend on connecting as a superuser.

    Superusers bypass row-level security entirely, so a policy on `users` looks
    harmless locally and makes login impossible on a hardened deployment where
    the owner is not a superuser. This asserts the lookups authentication needs
    succeed as a NOBYPASSRLS role with no tenant bound, which is the strictest
    case any deployment can present.
    """
    account = await make_account()

    async with sessionmaker() as s:
        await s.execute(text(f"SET LOCAL ROLE {settings.db_app_role}"))
        # Exactly the two lookups login and refresh perform, unbound.
        by_email = await s.scalar(
            text("SELECT count(*) FROM users WHERE email = :e"), {"e": account.email}
        )
        tokens = await s.scalar(
            text("SELECT count(*) FROM refresh_tokens WHERE org_id = :o"), {"o": account.org_id}
        )
        bypasses = await s.scalar(
            text("SELECT rolbypassrls FROM pg_roles WHERE rolname = :r"),
            {"r": settings.db_app_role},
        )

    assert bypasses is False  # the role really is subject to RLS
    assert by_email == 1
    assert tokens >= 1


async def test_the_audit_log_is_written_while_bound_so_its_policy_is_satisfied(
    client: httpx.AsyncClient,
    make_account: MakeAccount,
    sessionmaker: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> None:
    """`audit_events` IS under RLS, so a login's audit row has to be inserted
    after the session is bound. Reading it back as a NOBYPASSRLS role proves the
    row carries the right org and was accepted by the policy."""
    account = await make_account()

    async with sessionmaker() as s:
        await bind_tenant(s, account.org_id, settings)
        logins = await s.scalar(
            text("SELECT count(*) FROM audit_events WHERE action = 'auth.login'")
        )

    assert logins and logins >= 1


async def test_the_app_role_cannot_create_tables_or_grant_itself_more(
    sessionmaker: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    async with sessionmaker() as s:
        await s.execute(text(f"SET LOCAL ROLE {settings.db_app_role}"))
        with pytest.raises(Exception, match="permission denied"):
            await s.execute(text("CREATE TABLE should_not_exist (id int)"))
