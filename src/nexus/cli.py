"""Operator CLI: ``nexus-admin``.

nexus-admin org create "Acme Corp" [--admin-email a@b.c --admin-password ...]
nexus-admin user create <org-id> <email> [--role admin|member|viewer] [--password ...]
nexus-admin user list <org-id>
nexus-admin dlq list [--limit 50]
nexus-admin dlq requeue <document-id>... | --all

Creating organizations and the first admin is an operator action on purpose:
nothing reachable over HTTP can create a tenant, so a compromised account
cannot grant itself a fresh one (docs/adr/0009-auth-and-rbac.md).
"""

import argparse
import asyncio
import contextlib
import secrets
import sys
import uuid
from collections.abc import AsyncIterator, Sequence

from arq.connections import ArqRedis
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from nexus.auth.passwords import check_policy, hash_password
from nexus.auth.service import normalize_email
from nexus.core.config import Settings, get_settings
from nexus.db.models import Document, DocumentStatus, Organization, Role, User
from nexus.db.session import create_engine, create_sessionmaker
from nexus.ingest.pipeline import requeue
from nexus.ingest.queue import ArqIngestQueue


@contextlib.asynccontextmanager
async def _session() -> AsyncIterator[AsyncSession]:
    """An unbound session: the CLI is an operator tool and works across tenants."""
    engine = create_engine(get_settings())
    try:
        async with create_sessionmaker(engine)() as s:
            yield s
    finally:
        await engine.dispose()


def _generated_password() -> str:
    return secrets.token_urlsafe(18)


async def _org_create(name: str, admin_email: str | None, admin_password: str | None) -> None:
    settings = get_settings()
    async with _session() as s:
        org = Organization(name=name)
        s.add(org)
        await s.flush()
        print(org.id)
        if admin_email:
            password = admin_password or _generated_password()
            await _add_user(
                s, org.id, admin_email, password=password, role=Role.ADMIN, settings=settings
            )
        await s.commit()


async def _add_user(
    s: AsyncSession,
    org_id: uuid.UUID,
    email: str,
    *,
    password: str,
    role: Role,
    settings: Settings,
) -> None:
    if problems := check_policy(password, settings):
        sys.exit("; ".join(problems))
    if await s.scalar(select(Organization.id).where(Organization.id == org_id)) is None:
        sys.exit(f"no such organization: {org_id}")
    user = User(
        org_id=org_id,
        email=normalize_email(email),
        password_hash=hash_password(password, settings),
        role=role.value,
        is_active=True,
    )
    s.add(user)
    try:
        await s.flush()
    except IntegrityError:
        await s.rollback()
        sys.exit(f"{email} is already registered")
    # Ids on stdout so they can be captured; the password is labelled on stderr
    # so it is obvious what it belongs to and is not piped into a variable.
    print(user.id)
    print(
        f"created {role.value} {user.email}\n  password (shown once): {password}",
        file=sys.stderr,
    )


async def _user_create(org_id: str, email: str, role: str, password: str | None) -> None:
    settings = get_settings()
    async with _session() as s:
        await _add_user(
            s,
            uuid.UUID(org_id),
            email,
            password=password or _generated_password(),
            role=Role(role),
            settings=settings,
        )
        await s.commit()


async def _user_list(org_id: str) -> None:
    async with _session() as s:
        users = (
            await s.scalars(
                select(User).where(User.org_id == uuid.UUID(org_id)).order_by(User.created_at)
            )
        ).all()
        for u in users:
            state = "active" if u.is_active else "disabled"
            print(f"{u.id}  {u.email:40} {u.role:8} {state}")
        print(f"{len(users)} user(s)", file=sys.stderr)


async def _dlq(action: str, ids: Sequence[str], *, all_: bool, limit: int) -> None:
    """The dead-letter queue is every document in ``failed`` state (ADR 0006)."""
    settings = get_settings()
    engine = create_engine(settings)
    redis = ArqRedis.from_url(settings.redis_url.get_secret_value())
    try:
        async with create_sessionmaker(engine)() as s:
            q = select(Document).where(Document.status == DocumentStatus.FAILED)
            if action == "requeue" and not all_:
                q = q.where(Document.id.in_([uuid.UUID(i) for i in ids]))
            docs = (await s.scalars(q.order_by(Document.updated_at.desc()).limit(limit))).all()
            if action == "list":
                for d in docs:
                    print(f"{d.id}  org={d.org_id}  attempts={d.attempts}  {d.filename}")
                    print(f"    {d.error}")
                print(f"{len(docs)} failed document(s)", file=sys.stderr)
                return
            queue = ArqIngestQueue(redis, settings.ingest_queue_name)
            for d in docs:
                await requeue(s, queue, d)
                print(f"requeued {d.id}")
    finally:
        await redis.aclose()
        await engine.dispose()


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="nexus-admin")
    sub = parser.add_subparsers(dest="cmd", required=True)

    org = sub.add_parser("org").add_subparsers(dest="action", required=True)
    org_create = org.add_parser("create")
    org_create.add_argument("name")
    org_create.add_argument("--admin-email", help="also create the org's first admin")
    org_create.add_argument("--admin-password", help="omit to generate one (printed to stderr)")

    user = sub.add_parser("user").add_subparsers(dest="action", required=True)
    user_create = user.add_parser("create")
    user_create.add_argument("org_id")
    user_create.add_argument("email")
    user_create.add_argument("--role", choices=[r.value for r in Role], default=Role.MEMBER.value)
    user_create.add_argument("--password", help="omit to generate one (printed to stderr)")
    user.add_parser("list").add_argument("org_id")

    dlq = sub.add_parser("dlq").add_subparsers(dest="action", required=True)
    dlq.add_parser("list").add_argument("--limit", type=int, default=50)
    rq = dlq.add_parser("requeue")
    rq.add_argument("ids", nargs="*")
    rq.add_argument("--all", action="store_true", dest="all_")
    rq.add_argument("--limit", type=int, default=1000)

    args = parser.parse_args(argv)
    if args.cmd == "org":
        asyncio.run(_org_create(args.name, args.admin_email, args.admin_password))
    elif args.cmd == "user":
        if args.action == "create":
            asyncio.run(_user_create(args.org_id, args.email, args.role, args.password))
        else:
            asyncio.run(_user_list(args.org_id))
    elif args.action == "requeue" and not (args.ids or args.all_):
        parser.error("give document ids or --all")
    else:
        asyncio.run(
            _dlq(
                args.action,
                getattr(args, "ids", []),
                all_=getattr(args, "all_", False),
                limit=args.limit,
            )
        )


if __name__ == "__main__":
    main()
