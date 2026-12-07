"""LLM providers.

The rest of the system talks to :class:`LLMProvider`, never to Ollama directly,
so a different runtime (vLLM, llama.cpp, a hosted API) is a new class and a
config value rather than a change to the answering code
(docs/adr/0004-llm-and-embedding-models.md).

Generation is streaming-first: :meth:`LLMProvider.stream` is the primitive and
:func:`collect` builds the non-streaming answer from it. That way the streaming
and non-streaming endpoints cannot drift apart.
"""

import contextlib
import json
import logging
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol

import httpx

from nexus.core.config import Settings
from nexus.observability.metrics import LLM_TOKENS, LLM_TOKENS_PER_SECOND

log = logging.getLogger(__name__)

Role = Literal["system", "user", "assistant"]


class LLMError(Exception):
    """Generation failed in a way that may succeed on retry (down, timeout, 5xx)."""


class LLMConfigError(Exception):
    """Misconfiguration that retrying can't fix (the model isn't pulled)."""


@dataclass(frozen=True, slots=True)
class Message:
    role: Role
    content: str


@dataclass(frozen=True, slots=True)
class GenerationOptions:
    temperature: float = 0.0
    max_tokens: int = 800
    num_ctx: int = 8192


class LLMProvider(Protocol):
    @property
    def model(self) -> str: ...

    async def ensure_ready(self) -> str:
        """Resolve (once) and return the versioned model name; raise if unusable."""
        ...

    def stream(self, messages: Sequence[Message], options: GenerationOptions) -> AsyncIterator[str]:
        """Yield answer text in order. Cancelling the iterator must stop generation."""
        ...


async def collect(
    provider: LLMProvider, messages: Sequence[Message], options: GenerationOptions
) -> str:
    return "".join([piece async for piece in provider.stream(messages, options)])


class OllamaLLM:
    """Ollama's ``/api/chat``, consumed as a stream of NDJSON lines."""

    def __init__(self, client: httpx.AsyncClient, *, model: str) -> None:
        self._client = client
        self._model = model
        self._version: str | None = None

    @property
    def model(self) -> str:
        return self._model

    async def ensure_ready(self) -> str:
        if self._version is not None:
            return self._version
        try:
            resp = await self._client.get("/api/tags")
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise LLMError(f"Ollama unreachable: {exc}") from exc
        wanted = self._model if ":" in self._model else f"{self._model}:latest"
        for m in resp.json().get("models", []):
            if m.get("name") == wanted or m.get("model") == wanted:
                self._version = f"{self._model}@{str(m.get('digest', 'unknown'))[:12]}"
                return self._version
        raise LLMConfigError(
            f"LLM {self._model!r} is not pulled in Ollama (run `make pull-models`)"
        )

    async def stream(
        self, messages: Sequence[Message], options: GenerationOptions
    ) -> AsyncIterator[str]:
        body = {
            "model": self._model,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "stream": True,
            "options": {
                "temperature": options.temperature,
                "num_predict": options.max_tokens,
                "num_ctx": options.num_ctx,
            },
        }
        try:
            # The context manager closes the HTTP stream on cancellation, which
            # is what tells Ollama to stop generating.
            async with self._client.stream("POST", "/api/chat", json=body) as resp:
                if resp.status_code == httpx.codes.NOT_FOUND:
                    raise LLMConfigError(f"Ollama: model {self._model!r} not found")
                if resp.is_error:
                    await resp.aread()
                    raise LLMError(f"Ollama returned {resp.status_code}: {resp.text[:200]}")
                async for line in resp.aiter_lines():
                    if not line.strip():
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        log.warning("ignoring malformed line from Ollama")
                        continue
                    if error := event.get("error"):
                        raise LLMError(f"Ollama: {error}")
                    if piece := event.get("message", {}).get("content"):
                        yield piece
                    if event.get("done"):
                        record_usage(event)
                        return
        except httpx.HTTPError as exc:
            raise LLMError(f"Ollama request failed: {exc!r}") from exc


def record_usage(event: dict[str, Any]) -> None:
    """Token counts and speed from Ollama's final event (durations are nanoseconds)."""
    prompt, completion = event.get("prompt_eval_count"), event.get("eval_count")
    if isinstance(prompt, int):
        LLM_TOKENS.labels("prompt").inc(prompt)
    if isinstance(completion, int):
        LLM_TOKENS.labels("completion").inc(completion)
        duration = event.get("eval_duration")
        if isinstance(duration, int) and duration > 0:
            LLM_TOKENS_PER_SECOND.observe(completion / (duration / 1e9))


class FakeLLM:
    """Scripted provider for tests, the demo and prompt experiments.

    ``replies`` are returned in order (the last one repeats). Each is streamed
    in small pieces so tests exercise the same chunked path as a real model.
    """

    def __init__(self, replies: Sequence[str] = ("I don't know.",), *, piece_size: int = 7) -> None:
        self._replies = list(replies) or ["I don't know."]
        self._piece_size = piece_size
        self.calls: list[list[Message]] = []

    @property
    def model(self) -> str:
        return "fake-llm"

    async def ensure_ready(self) -> str:
        return "fake-llm@1"

    async def stream(
        self, messages: Sequence[Message], options: GenerationOptions
    ) -> AsyncIterator[str]:
        self.calls.append(list(messages))
        reply = self._replies[min(len(self.calls) - 1, len(self._replies) - 1)]
        for i in range(0, len(reply), self._piece_size):
            yield reply[i : i + self._piece_size]


async def open_llm(settings: Settings, stack: contextlib.AsyncExitStack) -> LLMProvider:
    """Build the configured provider. Nothing connects here: the model is
    resolved on first use, so the API starts even when Ollama is down."""
    if settings.llm_provider == "fake":
        log.warning("using the FAKE LLM: answers are scripted (tests/demos only)")
        return FakeLLM()
    client = await stack.enter_async_context(
        httpx.AsyncClient(base_url=settings.ollama_base_url, timeout=settings.llm_timeout_s)
    )
    return OllamaLLM(client, model=settings.llm_model)
