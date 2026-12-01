"""Operator CLI: ``nexus-admin``.

nexus-admin org create "Acme Corp"
nexus-admin dlq list [--limit 50]
nexus-admin dlq requeue <document-id>... | --all
"""

import argparse
import asyncio
import sys
import uuid
from collections.abc import Sequence

from arq.connections import ArqRedis
from sqlalchemy import select

from nexus.core.config import get_settings
from nexus.db.models import Document, DocumentStatus, Organization
from nexus.db.session import create_engine, create_sessionmaker
from nexus.ingest.pipeline import requeue
from nexus.ingest.queue import ArqIngestQueue


async def _org_create(name: str) -> None:
    engine = create_engine(get_settings())
    try:
        async with create_sessionmaker(engine)() as s:
            org = Organization(name=name)
            s.add(org)
            await s.commit()
            print(org.id)
    finally:
        await engine.dispose()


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
    org.add_parser("create").add_argument("name")

    dlq = sub.add_parser("dlq").add_subparsers(dest="action", required=True)
    dlq.add_parser("list").add_argument("--limit", type=int, default=50)
    rq = dlq.add_parser("requeue")
    rq.add_argument("ids", nargs="*")
    rq.add_argument("--all", action="store_true", dest="all_")
    rq.add_argument("--limit", type=int, default=1000)

    args = parser.parse_args(argv)
    if args.cmd == "org":
        asyncio.run(_org_create(args.name))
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
