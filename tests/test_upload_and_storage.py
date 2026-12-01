import hashlib
from collections.abc import AsyncIterator
from typing import Any, cast

import pytest

from nexus.api.documents import NotPdfError, _clean_filename, _pdf_only
from nexus.ingest.pipeline import backoff_delay
from nexus.storage import InMemoryObjectStore, S3ObjectStore, UploadTooLargeError


async def _stream(*pieces: bytes) -> AsyncIterator[bytes]:
    for p in pieces:
        yield p


async def _collect(it: AsyncIterator[bytes]) -> bytes:
    return b"".join([p async for p in it])


# --- PDF sniffing ----------------------------------------------------------


@pytest.mark.parametrize(
    "pieces",
    [
        (b"%PDF-1.7\nrest",),
        (b"%P", b"DF-1.4", b" more", b" bytes"),  # header split across reads
        (b"\x00" * 100 + b"%PDF-1.7",),  # header may appear within the first 1 KiB
    ],
)
async def test_pdf_sniffing_accepts_and_passes_bytes_through(pieces: tuple[bytes, ...]) -> None:
    assert await _collect(_pdf_only(_stream(*pieces))) == b"".join(pieces)


@pytest.mark.parametrize(
    "pieces",
    [(b"hello",), (b"x" * 2000,), (b"x" * 1100 + b"%PDF-",), ()],
)
async def test_pdf_sniffing_rejects_non_pdfs(pieces: tuple[bytes, ...]) -> None:
    with pytest.raises(NotPdfError):
        await _collect(_pdf_only(_stream(*pieces)))


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("report.pdf", "report.pdf"),
        ("../../etc/passwd", "passwd"),
        ("C:\\Users\\me\\file.pdf", "file.pdf"),
        ("bad\x00name\n.pdf", "bad_name_.pdf"),
        ("   ", "document.pdf"),
        ("a" * 400, "a" * 255),
    ],
)
def test_clean_filename(raw: str, clean: str) -> None:
    assert _clean_filename(raw) == clean


# --- retries ----------------------------------------------------------------


def test_backoff_grows_exponentially_and_is_capped() -> None:
    mid = [backoff_delay(n, base=5, cap=300, rand=lambda: 0.5) for n in range(1, 9)]
    assert mid == [5, 10, 20, 40, 80, 160, 300, 300]


def test_backoff_jitter_is_within_20_percent() -> None:
    assert backoff_delay(3, base=5, cap=300, rand=lambda: 0.0) == pytest.approx(16)
    assert backoff_delay(3, base=5, cap=300, rand=lambda: 1.0) == pytest.approx(24)


# --- S3 streaming upload ------------------------------------------------------


class FakeS3:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.parts: list[bytes] = []
        self.objects: dict[str, bytes] = {}

    async def create_multipart_upload(self, **kw: Any) -> dict[str, Any]:
        self.calls.append("create")
        return {"UploadId": "u1"}

    async def upload_part(self, **kw: Any) -> dict[str, Any]:
        self.calls.append(f"part{kw['PartNumber']}")
        self.parts.append(kw["Body"])
        return {"ETag": f"e{kw['PartNumber']}"}

    async def complete_multipart_upload(self, **kw: Any) -> None:
        self.calls.append("complete")
        assert [p["PartNumber"] for p in kw["MultipartUpload"]["Parts"]] == list(
            range(1, len(self.parts) + 1)
        )
        self.objects[kw["Key"]] = b"".join(self.parts)

    async def abort_multipart_upload(self, **kw: Any) -> None:
        self.calls.append("abort")

    async def put_object(self, **kw: Any) -> None:
        self.calls.append("put")
        self.objects[kw["Key"]] = kw["Body"]


def _store(fake: FakeS3, part_size: int) -> S3ObjectStore:
    return S3ObjectStore(cast(Any, fake), "bucket", part_size=part_size)


async def test_small_upload_is_a_single_put() -> None:
    fake = FakeS3()
    res = await _store(fake, 100).put_stream(
        "k", _stream(b"abc", b"def"), max_bytes=1000, content_type="application/pdf"
    )
    assert fake.calls == ["put"]
    assert fake.objects["k"] == b"abcdef"
    assert res.size == 6
    assert res.sha256 == hashlib.sha256(b"abcdef").hexdigest()


async def test_large_upload_streams_as_multipart() -> None:
    fake = FakeS3()
    data = [bytes([i]) * 40 for i in range(7)]  # 280 bytes, 100-byte parts
    res = await _store(fake, 100).put_stream(
        "k", _stream(*data), max_bytes=1000, content_type="application/pdf"
    )
    assert fake.calls[0] == "create"
    assert fake.calls[-1] == "complete"
    assert all(len(p) >= 100 for p in fake.parts[:-1])
    assert fake.objects["k"] == b"".join(data)
    assert res.sha256 == hashlib.sha256(b"".join(data)).hexdigest()


async def test_oversized_upload_aborts_multipart_and_raises() -> None:
    fake = FakeS3()
    with pytest.raises(UploadTooLargeError):
        await _store(fake, 100).put_stream(
            "k", _stream(*[b"x" * 60] * 10), max_bytes=250, content_type="application/pdf"
        )
    assert "abort" in fake.calls
    assert "complete" not in fake.calls
    assert "k" not in fake.objects


async def test_in_memory_store_round_trip() -> None:
    store = InMemoryObjectStore()
    res = await store.put_stream("a", _stream(b"12", b"34"), max_bytes=10, content_type="x")
    assert (res.size, await store.get("a")) == (4, b"1234")
    await store.delete("a")
    assert store.objects == {}
