"""Object storage behind a small interface: S3 API (SeaweedFS locally, AWS S3 in prod).

Uploads are streamed: bytes are hashed and forwarded to S3 as they arrive
(multipart for anything over one part), so the API never holds a whole file
in memory and never writes it to local disk.
"""

import contextlib
import hashlib
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

import aioboto3
from aiobotocore.config import AioConfig
from botocore.exceptions import BotoCoreError, ClientError
from pydantic import SecretStr

from nexus.core.config import Settings

if TYPE_CHECKING:
    from types_aiobotocore_s3 import S3Client
    from types_aiobotocore_s3.type_defs import CompletedPartTypeDef

log = logging.getLogger(__name__)

PART_SIZE = 8 * 1024 * 1024  # S3 minimum is 5 MiB for all parts but the last


class StorageError(Exception):
    """Transient storage failure."""


class ObjectNotFoundError(StorageError):
    pass


class UploadTooLargeError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class PutResult:
    size: int
    sha256: str


@dataclass(frozen=True, slots=True)
class StoredObject:
    """An object being read. Consume ``chunks`` fully, or close it, to release the connection."""

    size: int
    chunks: AsyncIterator[bytes]


class ObjectStore(Protocol):
    async def put_stream(
        self,
        key: str,
        chunks: AsyncIterator[bytes],
        *,
        max_bytes: int,
        content_type: str,
    ) -> PutResult: ...

    async def get(self, key: str) -> bytes: ...

    async def open(self, key: str) -> StoredObject:
        """Start reading an object in pieces, so a large file is never held in memory.

        Raises :class:`ObjectNotFoundError` or :class:`StorageError` *before*
        the first byte, so a caller can still choose its HTTP status.
        """
        ...

    async def delete(self, key: str) -> None: ...

    async def check(self) -> None: ...


class S3ObjectStore:
    def __init__(self, client: "S3Client", bucket: str, *, part_size: int = PART_SIZE) -> None:
        self._s3 = client
        self._bucket = bucket
        self._part_size = part_size

    @classmethod
    @contextlib.asynccontextmanager
    async def connect(cls, settings: Settings) -> AsyncIterator["S3ObjectStore"]:
        session = aioboto3.Session()
        async with session.client(
            "s3",
            endpoint_url=settings.s3_endpoint_url,
            region_name=settings.s3_region,
            aws_access_key_id=_secret(settings.s3_access_key_id),
            aws_secret_access_key=_secret(settings.s3_secret_access_key),
            config=AioConfig(
                retries={"max_attempts": 3, "mode": "standard"},
                connect_timeout=5,
                read_timeout=60,
                s3={"addressing_style": "path"} if settings.s3_endpoint_url else {},
            ),
        ) as client:
            yield cls(client, settings.s3_bucket)

    async def ensure_bucket(self) -> None:
        try:
            await self._s3.create_bucket(Bucket=self._bucket)
            log.info("created bucket", extra={"bucket": self._bucket})
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") not in (
                "BucketAlreadyOwnedByYou",
                "BucketAlreadyExists",
            ):
                raise

    async def check(self) -> None:
        await self._s3.head_bucket(Bucket=self._bucket)

    async def put_stream(
        self,
        key: str,
        chunks: AsyncIterator[bytes],
        *,
        max_bytes: int,
        content_type: str,
    ) -> PutResult:
        digest = hashlib.sha256()
        size = 0
        buf = bytearray()
        upload_id: str | None = None
        parts: list[CompletedPartTypeDef] = []

        async def flush() -> None:
            nonlocal upload_id
            if upload_id is None:
                resp = await self._s3.create_multipart_upload(
                    Bucket=self._bucket, Key=key, ContentType=content_type
                )
                upload_id = resp["UploadId"]
            n = len(parts) + 1
            resp_part = await self._s3.upload_part(
                Bucket=self._bucket, Key=key, UploadId=upload_id, PartNumber=n, Body=bytes(buf)
            )
            parts.append({"ETag": resp_part["ETag"], "PartNumber": n})
            buf.clear()

        try:
            async for piece in chunks:
                size += len(piece)
                if size > max_bytes:
                    raise UploadTooLargeError(f"upload exceeds {max_bytes} bytes")
                digest.update(piece)
                buf += piece
                if len(buf) >= self._part_size:
                    await flush()
            if upload_id is None:
                await self._s3.put_object(
                    Bucket=self._bucket, Key=key, Body=bytes(buf), ContentType=content_type
                )
            else:
                if buf:
                    await flush()
                await self._s3.complete_multipart_upload(
                    Bucket=self._bucket,
                    Key=key,
                    UploadId=upload_id,
                    MultipartUpload={"Parts": parts},
                )
        except BaseException:
            if upload_id is not None:
                with contextlib.suppress(Exception):
                    await self._s3.abort_multipart_upload(
                        Bucket=self._bucket, Key=key, UploadId=upload_id
                    )
            raise
        return PutResult(size=size, sha256=digest.hexdigest())

    async def get(self, key: str) -> bytes:
        try:
            obj = await self._s3.get_object(Bucket=self._bucket, Key=key)
            async with obj["Body"] as body:
                return await body.read()
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                raise ObjectNotFoundError(key) from exc
            raise StorageError(str(exc)) from exc
        except BotoCoreError as exc:
            raise StorageError(str(exc)) from exc

    async def open(self, key: str) -> StoredObject:
        try:
            obj = await self._s3.get_object(Bucket=self._bucket, Key=key)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                raise ObjectNotFoundError(key) from exc
            raise StorageError(str(exc)) from exc
        except BotoCoreError as exc:
            raise StorageError(str(exc)) from exc

        body = obj["Body"]

        async def chunks() -> AsyncIterator[bytes]:
            # `async with body` would yield the raw HTTP response, not the
            # StreamingBody; use the body itself and release the connection after.
            async with body:
                async for piece in body.iter_chunks(256 * 1024):
                    yield piece

        return StoredObject(size=obj["ContentLength"], chunks=chunks())

    async def delete(self, key: str) -> None:
        await self._s3.delete_object(Bucket=self._bucket, Key=key)


class InMemoryObjectStore:
    """For unit tests."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    async def put_stream(
        self,
        key: str,
        chunks: AsyncIterator[bytes],
        *,
        max_bytes: int,
        content_type: str,
    ) -> PutResult:
        data = bytearray()
        async for piece in chunks:
            data += piece
            if len(data) > max_bytes:
                raise UploadTooLargeError(f"upload exceeds {max_bytes} bytes")
        self.objects[key] = bytes(data)
        return PutResult(len(data), hashlib.sha256(data).hexdigest())

    async def get(self, key: str) -> bytes:
        try:
            return self.objects[key]
        except KeyError:
            raise ObjectNotFoundError(key) from None

    async def open(self, key: str) -> StoredObject:
        data = await self.get(key)

        async def chunks() -> AsyncIterator[bytes]:
            for i in range(0, len(data), 64 * 1024):
                yield data[i : i + 64 * 1024]

        return StoredObject(size=len(data), chunks=chunks())

    async def delete(self, key: str) -> None:
        self.objects.pop(key, None)

    async def check(self) -> None:
        return None


def _secret(value: SecretStr | None) -> str | None:
    return value.get_secret_value() if value is not None else None
