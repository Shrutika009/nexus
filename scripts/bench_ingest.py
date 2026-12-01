"""Ingestion benchmark and data-loss check (Phase 1 exit criterion).

    python scripts/bench_ingest.py --corpus .corpus [--api http://127.0.0.1:8000]

1. Creates a fresh organization (or uses ``--org``).
2. Uploads every corpus file concurrently through the public API.
3. Waits until no document is pending/parsing/embedding.
4. Verifies against ``manifest.json`` and the database:
   * every expected-ready file is ``ready``; every unrecoverable one is ``failed``
     with a reason; duplicates resolved to their original; non-PDFs got 415;
   * nothing is stuck in flight;
   * for every ready document: page rows == page_count, chunk rows == chunk_count,
     every chunk has an embedding, and every chunk's text is exactly its
     ``[char_start, char_end)`` slice of the stored page text.
5. Reports throughput and per-stage latency, and appends a Markdown report.

Needs NEXUS_DATABASE_URL (from .env) to read timestamps and check integrity.
"""

import argparse
import asyncio
import json
import platform
import statistics
import sys
import time
import uuid
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import func, select

from nexus.core.config import get_settings
from nexus.db.models import Chunk, Document, DocumentPage, Organization
from nexus.db.session import create_engine, create_sessionmaker

INFLIGHT = ("pending", "parsing", "embedding")


def pct(values: list[float], p: float) -> float:
    if not values:
        return float("nan")
    values = sorted(values)
    k = (len(values) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(values) - 1)
    return values[lo] + (values[hi] - values[lo]) * (k - lo)


async def upload_all(
    api: str, org: uuid.UUID, corpus: Path, manifest: list[dict[str, Any]], concurrency: int
) -> dict[str, tuple[int, str | None]]:
    sem = asyncio.Semaphore(concurrency)
    results: dict[str, tuple[int, str | None]] = {}
    async with httpx.AsyncClient(base_url=api, timeout=120) as client:

        async def one(entry: dict[str, Any]) -> None:
            async with sem:
                data = (corpus / entry["file"]).read_bytes()
                for attempt in range(3):
                    try:
                        r = await client.post(
                            "/v1/documents",
                            params={"filename": entry["file"]},
                            content=data,
                            headers={"Content-Type": "application/pdf", "X-Org-ID": str(org)},
                        )
                        break
                    except httpx.TransportError:
                        if attempt == 2:
                            raise
                        await asyncio.sleep(1)
                doc_id = r.json().get("id") if r.status_code in (200, 202) else None
                results[entry["file"]] = (r.status_code, doc_id)

        await asyncio.gather(*(one(e) for e in manifest))
    return results


async def wait_until_settled(api: str, org: uuid.UUID, limit_s: float) -> float:
    start = time.monotonic()
    async with httpx.AsyncClient(base_url=api, timeout=30) as client:
        while True:
            counts = {}
            for st in INFLIGHT:
                r = await client.get(
                    "/v1/documents",
                    params={"status": st, "limit": 1},
                    headers={"X-Org-ID": str(org)},
                )
                counts[st] = r.json()["total"]
            remaining = sum(counts.values())
            print(f"  in flight: {remaining} {counts}", end="\r", flush=True)
            if remaining == 0:
                print()
                return time.monotonic() - start
            if time.monotonic() - start > limit_s:
                print()
                raise TimeoutError(f"{remaining} documents still in flight after {limit_s}s")
            await asyncio.sleep(2)


async def main() -> int:  # noqa: PLR0912, PLR0915
    ap = argparse.ArgumentParser()
    ap.add_argument("--corpus", type=Path, default=Path(".corpus"))
    ap.add_argument("--api", default="http://127.0.0.1:8000")
    ap.add_argument("--org", type=uuid.UUID)
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--timeout", type=float, default=3 * 3600)
    ap.add_argument("--report", type=Path, default=Path("docs/benchmarks/ingestion.md"))
    ap.add_argument("--label", default="")
    args = ap.parse_args()

    manifest: list[dict[str, Any]] = json.loads((args.corpus / "manifest.json").read_text())
    settings = get_settings()
    engine = create_engine(settings)
    sm = create_sessionmaker(engine)

    org = args.org
    if org is None:
        async with sm() as s:
            o = Organization(name=f"bench-{datetime.now(UTC):%Y%m%d-%H%M%S}")
            s.add(o)
            await s.commit()
            org = o.id
    print(f"org {org}: uploading {len(manifest)} files (concurrency {args.concurrency})")

    t0 = time.monotonic()
    started_at = datetime.now(UTC)
    uploads = await upload_all(args.api, org, args.corpus, manifest, args.concurrency)
    upload_s = time.monotonic() - t0
    print(f"uploads done in {upload_s:.1f}s; waiting for ingestion")
    await wait_until_settled(args.api, org, args.timeout)

    # ------------------------------------------------------------- verification
    problems: list[str] = []
    by_file = {e["file"]: e for e in manifest}
    for name, (code, doc_id) in uploads.items():
        exp = by_file[name]["expect"]
        if exp == "rejected" and code != 415:
            problems.append(f"{name}: expected 415, got {code}")
        elif exp == "duplicate":
            orig = uploads[by_file[name]["duplicate_of"]][1]
            if code != 200 or doc_id != orig:
                problems.append(f"{name}: expected duplicate of {orig}, got {code} {doc_id}")
        elif exp in ("ready", "failed", "terminal") and code != 202:
            problems.append(f"{name}: expected 202, got {code}")

    async with sm() as s:
        docs = {
            str(d.id): d
            for d in (await s.scalars(select(Document).where(Document.org_id == org))).all()
        }
        page_counts = dict(
            (
                await s.execute(
                    select(DocumentPage.document_id, func.count())
                    .where(DocumentPage.org_id == org)
                    .group_by(DocumentPage.document_id)
                )
            ).all()
        )
        chunk_rows = (
            await s.execute(
                select(
                    Chunk.document_id,
                    Chunk.ordinal,
                    Chunk.text,
                    Chunk.char_start,
                    Chunk.char_end,
                    Chunk.embedding.is_(None),
                ).where(Chunk.org_id == org)
            )
        ).all()
        pages = (
            await s.execute(
                select(
                    DocumentPage.document_id,
                    DocumentPage.char_start,
                    DocumentPage.char_end,
                    DocumentPage.text,
                ).where(DocumentPage.org_id == org)
            )
        ).all()
    await engine.dispose()

    for name, (code, doc_id) in uploads.items():
        exp = by_file[name]["expect"]
        if code != 202 or doc_id is None:
            continue
        d = docs.get(doc_id)
        if d is None:
            problems.append(f"{name}: accepted as {doc_id} but missing from the database")
        elif d.status in INFLIGHT:
            problems.append(f"{name}: stuck in {d.status}")
        elif exp == "ready" and d.status != "ready":
            problems.append(f"{name}: expected ready, got {d.status}: {d.error}")
        elif exp == "failed" and (d.status != "failed" or not d.error):
            problems.append(f"{name}: expected failed with a reason, got {d.status}")

    texts: dict[str, list[str]] = {}
    for page_doc, start, end, text in pages:
        buf = texts.setdefault(str(page_doc), [])
        if len(buf) < end:
            buf.extend("\n" * (end - len(buf)))
        buf[start:end] = text
    chunks_per_doc: Counter[str] = Counter()
    bad_spans = missing_vectors = 0
    for chunk_doc, _ordinal, text, start, end, no_vec in chunk_rows:
        chunks_per_doc[str(chunk_doc)] += 1
        if "".join(texts.get(str(chunk_doc), []))[start:end] != text:
            bad_spans += 1
        missing_vectors += bool(no_vec)
    ready = [d for d in docs.values() if d.status == "ready"]
    for d in ready:
        if chunks_per_doc[str(d.id)] != d.chunk_count:
            problems.append(
                f"{d.filename}: {chunks_per_doc[str(d.id)]} chunk rows != {d.chunk_count}"
            )
        if page_counts.get(d.id) != d.page_count:
            problems.append(f"{d.filename}: page rows != page_count {d.page_count}")
    if bad_spans:
        problems.append(f"{bad_spans} chunks whose text != their source span")
    if missing_vectors:
        problems.append(f"{missing_vectors} chunks without an embedding")

    # ---------------------------------------------------------------- metrics
    done_at = [d.ingested_at for d in docs.values() if d.ingested_at is not None]
    last = max(done_at) if done_at else started_at
    wall_s = (last - started_at).total_seconds()
    proc_s = [
        (d.ingested_at - d.ingest_started_at).total_seconds()
        for d in ready
        if d.ingested_at and d.ingest_started_at
    ]
    total_pages = sum(d.page_count or 0 for d in ready)
    total_chunks = sum(d.chunk_count or 0 for d in ready)
    stage_ms: dict[str, list[float]] = {}
    for d in ready:
        for k, v in (d.timings_ms or {}).items():
            stage_ms.setdefault(k, []).append(v)
    statuses = Counter(d.status for d in docs.values())
    failures = Counter((d.error or "").split(":")[0] for d in docs.values() if d.status == "failed")
    embed_model = Counter(d.embedding_model for d in ready).most_common(1)
    model = embed_model[0][0] if embed_model else "-"

    per_min = 60 / wall_s if wall_s else float("nan")
    lines = [
        f"## {datetime.now(UTC):%Y-%m-%d %H:%M} UTC {args.label}".rstrip(),
        "",
        f"- Corpus: {len(manifest)} files ({sum(e['bytes'] for e in manifest) / 1e6:.1f} MB), "
        f"seed in `{args.corpus}/manifest.json`",
        f"- Embedding model: `{model}`; worker concurrency {settings.worker_concurrency}; "
        f"upload concurrency {args.concurrency}",
        f"- Host: {platform.system()} {platform.machine()}, Python {platform.python_version()} "
        "(client); services in Docker",
        "",
        "| Result | Value |",
        "|---|---|",
        f"| Documents accepted / ready / failed | {len(docs)} / {statuses['ready']} / "
        f"{statuses['failed']} |",
        f"| Failure reasons | {', '.join(f'{k} x{v}' for k, v in failures.most_common()) or '-'} |",
        f"| Duplicates detected / non-PDFs rejected | "
        f"{sum(1 for c, _ in uploads.values() if c == 200)} / "
        f"{sum(1 for c, _ in uploads.values() if c == 415)} |",
        f"| Pages / chunks ingested | {total_pages} / {total_chunks} |",
        f"| **Data-loss / integrity problems** | **{len(problems)}** |",
        f"| Wall time (first upload → last ready) | {wall_s:.0f} s |",
        f"| **Throughput** | **{len(ready) * per_min:.1f} docs/min**, "
        f"{total_pages * per_min:.0f} pages/min, {total_chunks * per_min:.0f} chunks/min |",
        f"| Per-document processing p50 / p95 | {pct(proc_s, 0.5):.2f} s / "
        f"{pct(proc_s, 0.95):.2f} s |",
        "| Stage p50 (ms) | "
        + ", ".join(f"{k} {statistics.median(v):.0f}" for k, v in stage_ms.items())
        + " |",
        "",
    ]
    report = "\n".join(lines)
    print("\n" + report)
    if problems:
        print("PROBLEMS:")
        for p in problems[:50]:
            print("  -", p)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    header = (
        ""
        if args.report.exists()
        else "# Ingestion benchmark results\n\n"
        "Generated by `scripts/bench_ingest.py`. Newest last.\n\n"
    )
    with args.report.open("a", encoding="utf-8") as f:
        f.write(header + report + "\n")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
