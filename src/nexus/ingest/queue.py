"""The ingestion job queue (arq on Redis).

Postgres is the source of truth for a document's state; the queue is only a
trigger. Losing a job is recoverable (the reconciler re-enqueues), and running
a job twice is harmless (the pipeline is idempotent and takes a per-document lock).
"""

import secrets
import uuid
from typing import Protocol

from arq.connections import ArqRedis
from arq.jobs import Job, JobStatus

from nexus.observability.tracing import current_traceparent

INGEST_FUNCTION = "ingest_document"


def new_job_id(document_id: uuid.UUID) -> str:
    # A fresh suffix per (re)enqueue: arq refuses a job id it has seen recently.
    return f"ingest:{document_id}:{secrets.token_hex(4)}"


class IngestQueue(Protocol):
    async def enqueue(
        self, document_id: uuid.UUID, job_id: str, *, request_id: str | None = None
    ) -> bool: ...

    async def is_active(self, job_id: str) -> bool:
        """True if the job is queued, deferred (awaiting retry) or running."""
        ...


class ArqIngestQueue:
    def __init__(self, redis: ArqRedis, queue_name: str) -> None:
        self._redis = redis
        self._queue = queue_name

    async def enqueue(
        self, document_id: uuid.UUID, job_id: str, *, request_id: str | None = None
    ) -> bool:
        job = await self._redis.enqueue_job(
            INGEST_FUNCTION,
            str(document_id),
            request_id,
            # The upload's trace, so the job's trace can link back to it.
            current_traceparent(),
            _job_id=job_id,
            _queue_name=self._queue,
        )
        return job is not None

    async def is_active(self, job_id: str) -> bool:
        status = await Job(job_id, self._redis, _queue_name=self._queue).status()
        return status in (JobStatus.queued, JobStatus.deferred, JobStatus.in_progress)


class RecordingQueue:
    """For tests: remembers what was enqueued, runs nothing."""

    def __init__(self) -> None:
        self.jobs: dict[str, uuid.UUID] = {}
        self.active: set[str] = set()
        self.fail = False

    async def enqueue(
        self, document_id: uuid.UUID, job_id: str, *, request_id: str | None = None
    ) -> bool:
        if self.fail:
            raise ConnectionError("queue unavailable")
        self.jobs[job_id] = document_id
        self.active.add(job_id)
        return True

    async def is_active(self, job_id: str) -> bool:
        return job_id in self.active
