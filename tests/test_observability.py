"""The dashboard and the code agree on metric names; traces stay off unless configured."""

import json
import re
from pathlib import Path

from prometheus_client import REGISTRY

from nexus.core.config import get_settings
from nexus.observability import metrics, tracing

DASHBOARD = Path(__file__).resolve().parent.parent / "deploy/grafana/dashboards/nexus-overview.json"


def _exported_names() -> set[str]:
    # Every series name the registry can produce (with _total, _bucket, _count, ...).
    _ = metrics  # importing the module registers its metrics
    return set(REGISTRY._names_to_collectors)


def test_every_metric_the_dashboard_queries_is_exported() -> None:
    dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
    exprs = [t["expr"] for p in dashboard["panels"] for t in p["targets"]]
    used = {m for e in exprs for m in re.findall(r"\bnexus_[a-z_]+", e)}

    missing = used - _exported_names()

    assert used, "the dashboard queries no NEXUS metrics"
    assert not missing, f"dashboard queries metrics the code never exports: {sorted(missing)}"


def test_metrics_are_registered_once_in_the_default_registry() -> None:
    names = [n for n in REGISTRY._names_to_collectors if n.startswith("nexus_")]
    assert "nexus_http_requests_total" in names
    assert "nexus_stage_duration_seconds" in names


def test_tracing_is_off_without_an_endpoint() -> None:
    settings = get_settings().model_copy(update={"otel_endpoint": ""})
    assert tracing.setup_tracing(settings, "test") is False
    # No provider installed: spans are no-ops and cost nothing.
    with tracing.tracer.start_as_current_span("x") as span:
        assert not span.get_span_context().is_valid
    assert tracing.current_traceparent() is None
    assert tracing.link_to(None) == []
