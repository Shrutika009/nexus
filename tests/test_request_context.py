import json
import logging

import httpx
import pytest
from fastapi import FastAPI

from nexus.core.logging import JsonFormatter, request_id_ctx
from nexus.core.middleware import _VALID_ID


async def test_generates_request_id_when_absent(client: httpx.AsyncClient) -> None:
    resp = await client.get("/health")
    rid = resp.headers["X-Request-ID"]
    assert len(rid) == 32
    assert rid.isalnum()


async def test_echoes_valid_incoming_request_id(client: httpx.AsyncClient) -> None:
    resp = await client.get("/health", headers={"X-Request-ID": "abc-123.def_4"})
    assert resp.headers["X-Request-ID"] == "abc-123.def_4"


@pytest.mark.parametrize("bad", ["has space", "x" * 129, "<script>", ""])
async def test_replaces_unsafe_incoming_request_id(client: httpx.AsyncClient, bad: str) -> None:
    resp = await client.get("/health", headers={"X-Request-ID": bad})
    assert resp.headers["X-Request-ID"] != bad


def test_request_id_pattern_rejects_trailing_newline() -> None:
    # `re.match(r"...$")` would accept this; HTTP clients won't send it, so test the regex.
    assert _VALID_ID.fullmatch("abc\n") is None
    assert _VALID_ID.fullmatch("abc") is not None


async def test_unhandled_error_returns_500_with_request_id_and_logs_traceback(
    app: FastAPI, client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("secret internal detail")

    with caplog.at_level(logging.ERROR, logger="nexus.error"):
        resp = await client.get("/boom", headers={"X-Request-ID": "err-1"})

    assert resp.status_code == 500
    assert resp.headers["X-Request-ID"] == "err-1"
    assert resp.json() == {"detail": "Internal Server Error", "request_id": "err-1"}
    assert "secret internal detail" not in resp.text

    [record] = [r for r in caplog.records if r.name == "nexus.error"]
    line = json.loads(JsonFormatter().format(record))
    assert line["request_id"] == "err-1"
    assert "secret internal detail" in line["exc"]


async def test_access_log_carries_request_id(
    client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="nexus.access"):
        await client.get("/health", headers={"X-Request-ID": "trace-me"})

    records = [r for r in caplog.records if r.name == "nexus.access"]
    assert len(records) == 1
    line = json.loads(JsonFormatter().format(records[0]))
    assert line["request_id"] == "trace-me"
    assert line["path"] == "/health"
    assert line["status"] == 200
    assert line["method"] == "GET"
    assert isinstance(line["duration_ms"], float)


def test_json_formatter_includes_request_id_and_extras() -> None:
    record = logging.LogRecord("t", logging.INFO, __file__, 1, "hello %s", ("world",), None)
    record.org_id = "org_1"
    token = request_id_ctx.set("rid-1")
    try:
        line = json.loads(JsonFormatter().format(record))
    finally:
        request_id_ctx.reset(token)

    assert line["msg"] == "hello world"
    assert line["level"] == "INFO"
    assert line["request_id"] == "rid-1"
    assert line["org_id"] == "org_1"
