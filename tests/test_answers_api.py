"""The answering endpoints, including the Server-Sent Events contract."""

import json
import uuid
from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.orm import Session

from nexus.api import answers as answers_api
from nexus.api.deps import Principal, get_llm, principal
from nexus.core.config import Settings
from nexus.db.models import Role
from nexus.db.session import get_session
from nexus.generation.answer import Answer, Delta, Plan
from nexus.generation.prompt import select_sources
from nexus.generation.provider import FakeLLM, LLMError
from nexus.main import create_app
from nexus.retrieval.search import Mode, SearchResult
from tests.test_prompt import hit

ORG = uuid.uuid4()


class FakeSession:
    """Enough of a session for tenant binding and audit writes.

    Answering's database access is covered by the integration tests; these
    exercise the endpoints' own behaviour.
    """

    def __init__(self) -> None:
        self.statements: list[str] = []
        self.added: list[object] = []
        # Never bound to an engine; holds the tenant binding and its event hook.
        self.sync_session = Session()

    async def execute(self, statement: object, _params: object = None) -> None:
        self.statements.append(str(statement))

    def add(self, obj: object) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def __aenter__(self) -> "FakeSession":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None


@pytest.fixture
def app(settings: Settings) -> FastAPI:
    async def _ok() -> None:
        return None

    app = create_app(settings)
    app.state.readiness_checks = {"database": _ok}
    # The streaming endpoint opens its own session, because FastAPI closes
    # dependency-provided ones before the body is streamed.
    app.state.sessionmaker = FakeSession
    # Answering touches neither storage nor the queue; skip connecting to them.
    app.state.store = None
    app.state.queue = None
    # Authentication has its own suite (test_auth.py and the integration
    # tests); here only the answering endpoints are under test.
    app.dependency_overrides[principal] = lambda: Principal(
        org_id=ORG, role=Role.MEMBER, user_id=uuid.uuid4(), email="someone@example.com"
    )
    app.dependency_overrides[get_session] = FakeSession
    app.dependency_overrides[get_llm] = lambda: FakeLLM(["Five days [1]."])
    return app


def plan() -> Plan:
    sources = select_sources(
        [hit("Carry-over is capped at five days.")], max_chunks=1, max_chars=5000
    )
    return Plan(
        retrieval=SearchResult(hits=[s.hit for s in sources], mode=Mode.HYBRID),
        sources=sources,
        messages=[],
        abstain_reason=None,
    )


def answer(
    text: str = "Five days [1].",
    *,
    abstained: bool = False,
    warnings: list[str] | None = None,
) -> Answer:
    return Answer(
        answer=text,
        abstained=abstained,
        sources=plan().sources,
        cited=(1,),
        fabricated=(),
        mode=Mode.HYBRID,
        degraded=None,
        warnings=warnings or [],
        timings_ms={"total": 12.0, "ttft": 3.0},
    )


def events(body: str) -> list[tuple[str, dict[str, object]]]:
    """Parse an SSE body into (event name, payload) pairs."""
    out = []
    for block in body.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines())
        out.append((lines["event"], json.loads(lines["data"])))
    return out


# --- POST /v1/answers ---------------------------------------------------------


async def test_an_answer_carries_its_sources_and_citations(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake(*_a: object, **_k: object) -> Answer:
        return answer()

    monkeypatch.setattr(answers_api, "answer_question", fake)

    resp = await client.post("/v1/answers", json={"question": "How much leave carries over?"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["answer"] == "Five days [1]."
    assert body["cited"] == [1]
    assert body["abstained"] is False
    assert len(body["sources"]) == 1
    source = body["sources"][0]
    assert source["index"] == 1
    assert source["page_start"] == 3
    assert source["filename"] == "handbook.pdf"
    assert "text" in source


async def test_the_model_being_down_is_a_503_with_retry_after(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*_a: object, **_k: object) -> Answer:
        raise LLMError("connection refused")

    monkeypatch.setattr(answers_api, "answer_question", boom)

    resp = await client.post("/v1/answers", json={"question": "q"})

    assert resp.status_code == 503
    assert resp.headers["Retry-After"] == "10"


@pytest.mark.parametrize("question", ["", "x" * 2001])
async def test_an_unusable_question_is_rejected(client: httpx.AsyncClient, question: str) -> None:
    assert (await client.post("/v1/answers", json={"question": question})).status_code == 422


# --- POST /v1/answers/stream --------------------------------------------------


async def test_the_event_sequence_is_meta_then_deltas_then_done(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake(*_a: object, **_k: object) -> AsyncIterator[Plan | Delta | Answer]:
        yield plan()
        yield Delta("Five ")
        yield Delta("days [1].")
        yield answer()

    monkeypatch.setattr(answers_api, "stream_answer", fake)

    resp = await client.post("/v1/answers/stream", json={"question": "q"})

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.headers["x-accel-buffering"] == "no"
    names = [name for name, _ in events(resp.text)]
    assert names == ["meta", "delta", "delta", "done"]


async def test_meta_names_the_sources_before_any_text_arrives(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake(*_a: object, **_k: object) -> AsyncIterator[Plan | Delta | Answer]:
        yield plan()
        yield Delta("Five days [1].")
        yield answer()

    monkeypatch.setattr(answers_api, "stream_answer", fake)

    resp = await client.post("/v1/answers/stream", json={"question": "q"})
    name, meta = events(resp.text)[0]

    assert name == "meta"
    assert meta["mode"] == "hybrid"
    assert isinstance(meta["sources"], list)
    assert meta["sources"][0]["index"] == 1


async def test_done_carries_the_verified_answer(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake(*_a: object, **_k: object) -> AsyncIterator[Plan | Delta | Answer]:
        yield plan()
        yield Delta("Five days.")
        yield answer(
            text="I don't know based on the available documents.",
            abstained=True,
            warnings=["abstained: the model's answer cited no source"],
        )

    monkeypatch.setattr(answers_api, "stream_answer", fake)

    resp = await client.post("/v1/answers/stream", json={"question": "q"})
    _, done = events(resp.text)[-1]

    assert done["abstained"] is True
    assert done["answer"] == "I don't know based on the available documents."
    assert done["warnings"]


async def test_a_failure_mid_stream_is_an_error_event_not_a_broken_response(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake(*_a: object, **_k: object) -> AsyncIterator[Plan | Delta | Answer]:
        yield plan()
        yield Delta("Five ")
        raise LLMError("the model died")

    monkeypatch.setattr(answers_api, "stream_answer", fake)

    resp = await client.post("/v1/answers/stream", json={"question": "q"})

    # The status line was sent long before the failure, so it stays 200.
    assert resp.status_code == 200
    name, payload = events(resp.text)[-1]
    assert name == "error"
    assert "the model died" in str(payload["detail"])


async def test_an_unexpected_failure_does_not_leak_internals(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake(*_a: object, **_k: object) -> AsyncIterator[Plan | Delta | Answer]:
        yield plan()
        raise RuntimeError("password=hunter2")

    monkeypatch.setattr(answers_api, "stream_answer", fake)

    resp = await client.post("/v1/answers/stream", json={"question": "q"})
    name, payload = events(resp.text)[-1]

    assert name == "error"
    assert payload["detail"] == "internal error"
    assert "hunter2" not in resp.text


def test_each_event_is_a_single_data_line() -> None:
    # A newline inside `data:` would split one event into two.
    raw = answers_api.sse("delta", {"text": "line one\nline two"}).decode()

    assert raw.count("data: ") == 1
    assert raw.endswith("\n\n")
    assert json.loads(raw.split("data: ", 1)[1])["text"] == "line one\nline two"
