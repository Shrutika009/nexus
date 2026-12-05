"""Document upload and status endpoints. Every query is scoped to the caller's org."""

import logging
import re
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Annotated, Any
from urllib.parse import quote

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from nexus.api.deps import AnyRole, MemberOrAbove, QueueDep, SessionDep, SettingsDep, StoreDep
from nexus.auth import audit
from nexus.core.logging import request_id_ctx
from nexus.db.models import Chunk, Document, DocumentStatus
from nexus.ingest.pipeline import enqueue_safely, requeue
from nexus.ingest.queue import new_job_id
from nexus.storage import ObjectNotFoundError, StorageError, UploadTooLargeError

router = APIRouter(prefix="/v1/documents", tags=["documents"])
log = logging.getLogger(__name__)

PDF = "application/pdf"
_MAGIC_WINDOW = 1024  # the PDF header may legally appear anywhere in the first 1 KiB
_UNSAFE_NAME = re.compile(r"[\x00-\x1f\x7f/\\]")


class NotPdfError(Exception):
    pass


class DocumentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    filename: str
    title: str | None
    status: DocumentStatus
    error: str | None
    size_bytes: int
    sha256: str
    attempts: int
    page_count: int | None
    chunk_count: int | None
    embedding_model: str | None
    created_at: datetime
    updated_at: datetime
    ingested_at: datetime | None


class DocumentList(BaseModel):
    items: list[DocumentOut]
    total: int


class ChunkOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    ordinal: int
    text: str
    token_count: int
    page_start: int
    page_end: int
    char_start: int
    char_end: int
    heading_path: list[str]


def _clean_filename(name: str) -> str:
    name = _UNSAFE_NAME.sub("_", name.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]).strip()
    return name[:255] or "document.pdf"


async def _pdf_only(stream: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """Pass bytes through, rejecting the upload unless it starts like a PDF."""
    head = b""
    checked = False
    async for piece in stream:
        if not checked:
            head += piece
            if len(head) < _MAGIC_WINDOW and b"%PDF-" not in head:
                continue  # need more bytes to decide
            if b"%PDF-" not in head[:_MAGIC_WINDOW]:
                raise NotPdfError
            checked = True
            yield head
            head = b""
            continue
        yield piece
    if not checked:
        if b"%PDF-" not in head:
            raise NotPdfError
        yield head


async def _get_owned(session: SessionDep, org_id: uuid.UUID, document_id: uuid.UUID) -> Document:
    doc = await session.scalar(
        select(Document).where(Document.id == document_id, Document.org_id == org_id)
    )
    if doc is None:  # same answer whether it doesn't exist or belongs to another org
        raise HTTPException(status.HTTP_404_NOT_FOUND, "document not found")
    return doc


@router.post(
    "",
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        200: {"model": DocumentOut, "description": "Duplicate: this org already has this file"},
        413: {"description": "File too large"},
        415: {"description": "Not a PDF"},
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {PDF: {"schema": {"type": "string", "format": "binary"}}},
        }
    },
)
async def upload_document(
    *,
    request: Request,
    response: Response,
    caller: MemberOrAbove,
    session: SessionDep,
    store: StoreDep,
    queue: QueueDep,
    settings: SettingsDep,
    filename: Annotated[str, Query(min_length=1, max_length=1000)],
) -> DocumentOut:
    """Upload a PDF as the raw request body (``Content-Type: application/pdf``).

    The body is streamed to object storage while it is hashed; nothing is
    buffered whole in memory. Returns 202 and queues ingestion, or 200 with the
    existing document if this org already uploaded identical bytes.
    """
    org_id = caller.org_id
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type != PDF:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, f"Content-Type must be {PDF}")
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > settings.max_upload_bytes:
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE, f"limit is {settings.max_upload_bytes} bytes"
        )

    document_id = uuid.uuid4()
    key = f"orgs/{org_id}/documents/{document_id}/original.pdf"
    try:
        put = await store.put_stream(
            key,
            _pdf_only(request.stream()),
            max_bytes=settings.max_upload_bytes,
            content_type=PDF,
        )
    except UploadTooLargeError:
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE, f"limit is {settings.max_upload_bytes} bytes"
        ) from None
    except NotPdfError:
        raise HTTPException(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "body is not a PDF (missing %PDF- header)"
        ) from None
    except (BotoCoreError, ClientError, StorageError):
        log.exception("object storage write failed")
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "storage temporarily unavailable; retry the upload",
            headers={"Retry-After": "5"},
        ) from None

    async def existing_duplicate() -> Document | None:
        return await session.scalar(
            select(Document).where(Document.org_id == org_id, Document.sha256 == put.sha256)
        )

    async def discard_upload() -> None:
        # Best effort: a leftover object wastes space but loses nothing.
        try:
            await store.delete(key)
        except Exception:
            log.warning("could not delete duplicate upload", extra={"key": key}, exc_info=True)

    if (dup := await existing_duplicate()) is not None:
        await discard_upload()
        response.status_code = status.HTTP_200_OK
        return DocumentOut.model_validate(dup)

    doc = Document(
        id=document_id,
        org_id=org_id,
        filename=_clean_filename(filename),
        content_type=PDF,
        size_bytes=put.size,
        sha256=put.sha256,
        storage_key=key,
        status=DocumentStatus.PENDING,
        attempts=0,
        job_id=new_job_id(document_id),
    )
    session.add(doc)
    try:
        await session.commit()
    except IntegrityError:
        # Lost a race with a concurrent upload of the same bytes.
        await session.rollback()
        await discard_upload()
        if (dup := await existing_duplicate()) is None:
            raise
        response.status_code = status.HTTP_200_OK
        return DocumentOut.model_validate(dup)

    await session.refresh(doc)
    await audit.record(
        session,
        org_id=org_id,
        action=audit.Action.DOCUMENT_UPLOADED,
        actor_user_id=caller.user_id,
        actor_email=caller.email,
        resource_type="document",
        resource_id=str(doc.id),
        request=request,
        detail={"filename": doc.filename, "size_bytes": put.size, "sha256": put.sha256},
    )
    await session.commit()
    job_id = doc.job_id or new_job_id(doc.id)
    await enqueue_safely(queue, doc.id, job_id, request_id=request_id_ctx.get())
    response.headers["Location"] = f"/v1/documents/{doc.id}"
    log.info(
        "document uploaded",
        extra={"document_id": str(doc.id), "org_id": str(org_id), "size_bytes": put.size},
    )
    return DocumentOut.model_validate(doc)


@router.get("")
async def list_documents(
    caller: AnyRole,
    session: SessionDep,
    status_: Annotated[DocumentStatus | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> DocumentList:
    where: list[Any] = [Document.org_id == caller.org_id]
    if status_ is not None:
        where.append(Document.status == status_)
    total = await session.scalar(select(func.count()).select_from(Document).where(*where)) or 0
    rows = await session.scalars(
        select(Document)
        .where(*where)
        .order_by(Document.created_at.desc(), Document.id)
        .limit(limit)
        .offset(offset)
    )
    return DocumentList(items=[DocumentOut.model_validate(d) for d in rows], total=total)


@router.get("/{document_id}")
async def get_document(document_id: uuid.UUID, caller: AnyRole, session: SessionDep) -> DocumentOut:
    return DocumentOut.model_validate(await _get_owned(session, caller.org_id, document_id))


@router.get("/{document_id}/chunks")
async def list_chunks(
    document_id: uuid.UUID,
    caller: AnyRole,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[ChunkOut]:
    await _get_owned(session, caller.org_id, document_id)
    rows = await session.scalars(
        select(Chunk)
        .where(Chunk.document_id == document_id, Chunk.org_id == caller.org_id)
        .order_by(Chunk.ordinal)
        .limit(limit)
        .offset(offset)
    )
    return [ChunkOut.model_validate(c) for c in rows]


@router.post("/{document_id}/retry", status_code=status.HTTP_202_ACCEPTED)
async def retry_document(
    document_id: uuid.UUID, caller: MemberOrAbove, session: SessionDep, queue: QueueDep
) -> DocumentOut:
    """Move a failed (dead-lettered) document back into the queue."""
    doc = await _get_owned(session, caller.org_id, document_id)
    if doc.status != DocumentStatus.FAILED:
        raise HTTPException(status.HTTP_409_CONFLICT, f"document is {doc.status}, not failed")
    await requeue(session, queue, doc, request_id=request_id_ctx.get())
    await session.refresh(doc)
    return DocumentOut.model_validate(doc)


@router.get(
    "/{document_id}/file",
    response_class=StreamingResponse,
    responses={
        200: {"content": {PDF: {}}, "description": "The original PDF, streamed"},
        404: {"description": "No such document in your organization"},
        503: {"description": "Object storage unavailable"},
    },
)
async def download_document(
    document_id: uuid.UUID,
    request: Request,
    caller: AnyRole,
    session: SessionDep,
    store: StoreDep,
) -> StreamingResponse:
    """The original file, so a client can show a cited page. Streamed, never buffered whole.

    Served inline as ``application/pdf`` with ``nosniff``: the bytes were checked
    to be a PDF at upload, and a browser must not reinterpret them as anything else.
    """
    doc = await _get_owned(session, caller.org_id, document_id)
    try:
        obj = await store.open(doc.storage_key)
    except ObjectNotFoundError as exc:
        log.error("stored object missing", extra={"document_id": str(doc.id)})
        raise HTTPException(status.HTTP_404_NOT_FOUND, "document file not found") from exc
    except StorageError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "storage unavailable", headers={"Retry-After": "5"}
        ) from exc
    await audit.record(
        session,
        org_id=caller.org_id,
        action=audit.Action.DOCUMENT_VIEWED,
        actor_user_id=caller.user_id,
        actor_email=caller.email,
        resource_type="document",
        resource_id=str(doc.id),
        request=request,
        detail={"filename": doc.filename},
    )
    await session.commit()
    return StreamingResponse(
        obj.chunks,
        media_type=PDF,
        headers={
            "Content-Length": str(obj.size),
            "Content-Disposition": f"inline; filename*=UTF-8''{quote(doc.filename)}",
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
