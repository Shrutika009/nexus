"""OpenTelemetry tracing: API → retrieval → LLM, and the ingestion worker.

Off unless ``NEXUS_OTEL_ENDPOINT`` is set (an OTLP/HTTP collector such as
Jaeger's ``http://jaeger:4318``). Code calls :data:`tracer` unconditionally:
with no provider configured the OpenTelemetry API hands out no-op spans, so
instrumentation costs nothing when tracing is off.

Spans carry stage names, sizes and model names, never document text, queries
or answers: traces end up in a separate system with its own access rules.
"""

import logging
from typing import TYPE_CHECKING

from opentelemetry import propagate, trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
from opentelemetry.trace import Link, SpanContext

from nexus import __version__
from nexus.core.config import Settings

if TYPE_CHECKING:
    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import AsyncEngine

log = logging.getLogger(__name__)

tracer = trace.get_tracer("nexus", __version__)

_configured = False


def setup_tracing(settings: Settings, service_name: str) -> bool:
    """Install the global tracer provider. Returns whether tracing is on."""
    global _configured  # noqa: PLW0603 (one provider per process, by design)
    if not settings.otel_endpoint or _configured:
        return _configured

    provider = TracerProvider(
        resource=Resource.create(
            {
                "service.name": service_name,
                "service.version": __version__,
                "deployment.environment": settings.env.value,
            }
        ),
        sampler=ParentBased(TraceIdRatioBased(settings.otel_sample_ratio)),
    )
    endpoint = settings.otel_endpoint.rstrip("/") + "/v1/traces"
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
    trace.set_tracer_provider(provider)
    # Outgoing HTTP: the calls to Ollama (embeddings, generation) become child spans.
    HTTPXClientInstrumentor().instrument()
    _configured = True
    log.info("tracing on", extra={"endpoint": endpoint, "service": service_name})
    return True


def instrument_app(app: "FastAPI") -> None:
    if not _configured:
        return
    FastAPIInstrumentor.instrument_app(app, excluded_urls="health,ready,metrics")


def instrument_engine(engine: "AsyncEngine") -> None:
    if not _configured:
        return
    # Statements appear as spans with their SQL (bind parameters are not recorded).
    SQLAlchemyInstrumentor().instrument(engine=engine.sync_engine)


def current_traceparent() -> str | None:
    """The W3C ``traceparent`` of the current span, to hand to a background job."""
    carrier: dict[str, str] = {}
    propagate.inject(carrier)
    return carrier.get("traceparent")


def link_to(traceparent: str | None) -> list[Link]:
    """A link (not a parent) to the request that queued a job: ingestion may run
    long after the upload's trace has finished, so it gets its own trace."""
    if not traceparent:
        return []
    ctx = trace.get_current_span(propagate.extract({"traceparent": traceparent}))
    span_context: SpanContext = ctx.get_span_context()
    return [Link(span_context)] if span_context.is_valid else []
