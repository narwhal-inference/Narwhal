"""Prometheus metric family builders, ASGI exposition, and text parsers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Any

from prometheus_client import (
    CONTENT_TYPE_PLAIN_0_0_4,
    CollectorRegistry,
    Histogram,
    disable_created_metrics,
    generate_latest,
    make_asgi_app,
)
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily, Metric
from prometheus_client.parser import text_string_to_metric_families
from prometheus_client.registry import Collector
from prometheus_client.samples import Sample

CONTENT_TYPE = CONTENT_TYPE_PLAIN_0_0_4
Samples = Iterable[tuple[Mapping[str, str], float]]

_SLO_FRACTIONS = (0.025, 0.05, 0.1, 0.2, 0.35, 0.5, 0.7, 1.0, 1.5, 3.0, 10.0)

# Suppress `_created` histogram series so exported metrics match the Narwhal metrics contract.
disable_created_metrics()


def gauge(name: str, help_text: str, samples: Samples) -> GaugeMetricFamily:
    """Build a `GaugeMetricFamily` with one series per labeled sample."""
    family = GaugeMetricFamily(name, help_text)
    for labels, value in samples:
        family.add_sample(name, dict(labels), value)
    return family


def counter(name: str, help_text: str, samples: Samples) -> CounterMetricFamily:
    """Build a `CounterMetricFamily` for a `_total` metric name from `samples`."""
    if not name.endswith("_total"):
        raise ValueError(f"counter {name} must end in _total")
    family = CounterMetricFamily(name, help_text)
    for labels, value in samples:
        family.add_sample(name, dict(labels), value)
    return family


def buckets_for(slo_s: float) -> tuple[float, ...]:
    """Compute histogram bucket upper bounds at fixed fractions of `slo_s`."""
    return tuple(round(f * slo_s, 6) for f in _SLO_FRACTIONS)


def slo_label(slo_s: float) -> str:
    """Format `slo_s` as the string value for the `slo` metric label."""
    return f"{slo_s:g}"


def slo_histogram(name: str, help_text: str, slo_s: float, labels: Iterable[str] = ()) -> Histogram:
    """Create an unregistered `Histogram` with SLO-scaled buckets and a `slo` label."""
    return Histogram(name, help_text, (*labels, "slo"), buckets=buckets_for(slo_s), registry=None)


class _Snapshot(Collector):
    def __init__(self, collect: Callable[[], Iterable[Metric]]) -> None:
        self._collect = collect

    def collect(self) -> Iterable[Metric]:
        return self._collect()


def registry(collect: Callable[[], Iterable[Metric]]) -> CollectorRegistry:
    """Create a `CollectorRegistry` that invokes `collect` on each scrape."""
    found = CollectorRegistry()
    found.register(_Snapshot(collect))
    return found


def text(found: CollectorRegistry) -> bytes:
    """Encode all metric families in `found` into Prometheus text exposition format."""
    return generate_latest(found)


class _Exposition:
    def __init__(self, collect: Callable[[], Awaitable[Iterable[Metric]]]) -> None:
        self._collect = collect

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        found = list(await self._collect())
        app = make_asgi_app(registry(lambda: found), disable_compression=True)
        await app(scope, receive, send)


def add_metrics_route(app: Any, collect: Callable[[], Awaitable[Iterable[Metric]]]) -> None:
    """Mount the `GET /metrics` exposition endpoint on a Starlette `app`."""
    # Starlette redirects a mount at /metrics to /metrics/ and gives a function route no ASGI scope.
    app.add_route("/metrics", _Exposition(collect), methods=["GET"])


def samples(document: str) -> list[Sample]:
    """Parse every valid metric line in `document` into `Sample` records."""
    found: list[Sample] = []
    for line in document.splitlines():
        try:
            for family in text_string_to_metric_families(line):
                found += [sample._replace(value=float(sample.value)) for sample in family.samples]
        except ValueError:
            continue
    return found


def values(
    found: Iterable[Sample], name: str, labels: Mapping[str, str] | None = None
) -> list[float]:
    """Return sample values matching `name` and all key-value pairs in `labels`."""
    wanted = (labels or {}).items()
    return [
        sample.value
        for sample in found
        if sample.name == name and all(sample.labels.get(k) == v for k, v in wanted)
    ]
