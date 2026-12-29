"""In-memory activity tracker and Prometheus `/metrics` server for running Narwhal tools."""

from __future__ import annotations

import contextlib
import socket
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from http.server import ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from prometheus_client import MetricsHandler
from prometheus_client.core import Metric

from .metrics.families import gauge, registry

METRICS_URL_ENV = "NARWHAL_TOOL_METRICS_URL"
SweepReader = Callable[[], Mapping[str, Mapping[str, Any]]]


class ToolActivity:
    """Thread-safe progress and step state for a running Narwhal tool."""

    def __init__(self, operation: str) -> None:
        self.operation = operation
        self._lock = threading.Lock()
        self._engines: frozenset[str] = frozenset()
        self._engine_order: tuple[str, ...] = ()
        self._total = 0
        self._completed = 0
        self._started_at = time.monotonic()
        self._count: Callable[[], int] | None = None
        self._sweep_reader: SweepReader | None = None
        self._gates: dict[str, dict[str, str]] = {}
        self._pairs: dict[tuple[str, str], dict[str, Any]] = {}
        self._sweeps: dict[str, dict[str, Any]] = {}
        self._trial: dict[str, Any] | None = None

    def use(self, iids: Iterable[str]) -> None:
        """Record the engine IDs that receive requests during the operation."""
        items = tuple(iids)
        with self._lock:
            self._engines = frozenset(items)
            if not self._engine_order:
                self._engine_order = tuple(sorted(set(items)))

    def set_engines_order(self, iids: Sequence[str]) -> None:
        """Set the display order of engine IDs for matrices and tables."""
        with self._lock:
            self._engine_order = tuple(iids)

    def plan(self, total: int, count: Callable[[], int] | None = None) -> None:
        """Set the planned step total and reset the completed step counter."""
        with self._lock:
            self._total = total
            self._completed = 0
            self._started_at = time.monotonic()
            self._count = count

    def advance(self, steps: int = 1) -> None:
        """Increment the completed step count."""
        with self._lock:
            self._completed += steps

    def set_sweep_reader(self, reader: SweepReader | None) -> None:
        """Set the callback that reads per-engine sweep state from worker processes."""
        with self._lock:
            self._sweep_reader = reader

    def record_gate(self, name: str, status: str, detail: str = "") -> None:
        """Record the state of one preflight gate."""
        with self._lock:
            self._gates[name] = {"name": name, "status": status, "detail": detail}

    def record_pair(
        self,
        producer: str,
        consumer: str,
        status: str,
        *,
        latency_ms: float | None = None,
        done: int = 0,
        total: int = 0,
    ) -> None:
        """Record the status and latency of one directed KV-handoff pair."""
        with self._lock:
            self._pairs[(producer, consumer)] = {
                "producer": producer,
                "consumer": consumer,
                "status": status,
                "latency_ms": latency_ms,
                "done": done,
                "total": total,
            }

    def record_engine_sweep(
        self,
        iid: str,
        *,
        stage: str,
        completed: int,
        total: int,
        prefill_r2: float | None = None,
        decode_mape: float | None = None,
    ) -> None:
        """Record the progress and fit quality of one engine sweep."""
        with self._lock:
            self._sweeps[iid] = {
                "iid": iid,
                "stage": stage,
                "completed": completed,
                "total": total,
                "prefill_r2": prefill_r2,
                "decode_mape": decode_mape,
            }

    def record_trial(
        self,
        offered: int,
        total: int,
        *,
        completed: int,
        within_slo: int,
        refused: int,
        failed: int,
        required_attainment: float = 0.95,
        ttft_p50: float | None = None,
        ttft_p95: float | None = None,
        tpot_p50: float | None = None,
        tpot_p95: float | None = None,
    ) -> None:
        """Record request counters and rolling latency percentiles for a capacity trial."""
        with self._lock:
            self._completed = completed + refused + failed
            self._total = total
            self._trial = {
                "offered": offered,
                "total": total,
                "completed": completed,
                "within_slo": within_slo,
                "refused": refused,
                "failed": failed,
                "required_attainment": required_attainment,
                "ttft_p50": ttft_p50,
                "ttft_p95": ttft_p95,
                "tpot_p50": tpot_p50,
                "tpot_p95": tpot_p95,
            }

    def freeze(self) -> None:
        """Capture final worker readings and detach live progress callbacks."""
        completed, _ = self._progress()
        reader = None
        with self._lock:
            reader = self._sweep_reader
        if reader is not None:
            with contextlib.suppress(OSError, EOFError):
                loaded = {str(k): dict(v) for k, v in reader().items()}
                with self._lock:
                    self._sweeps.update(loaded)
        with self._lock:
            self._count = None
            self._sweep_reader = None
            self._completed = completed

    def snapshot(self, now: float | None = None) -> dict[str, Any]:
        """Capture a thread-safe snapshot of progress, gates, pairs, sweeps, and trials."""
        completed, total = self._progress()
        with self._lock:
            reader = self._sweep_reader
            sweeps = {iid: dict(row) for iid, row in self._sweeps.items()}
            operation = self.operation
            started_at = self._started_at
            engines_in_use = sorted(self._engines)
            engine_order = list(self._engine_order or engines_in_use)
            gates = [dict(row) for row in self._gates.values()]
            pairs = [dict(row) for row in self._pairs.values()]
            trial = dict(self._trial) if self._trial is not None else None
        if reader is not None:
            with contextlib.suppress(OSError, EOFError):
                for iid, row in reader().items():
                    sweeps[str(iid)] = {"iid": str(iid), **dict(row)}
        current = time.monotonic() if now is None else now
        return {
            "operation": operation,
            "completed": min(completed, total) if total > 0 else completed,
            "total": total,
            "elapsed_s": max(0.0, current - started_at),
            "engines_in_use": engines_in_use,
            "engine_order": engine_order,
            "gates": gates,
            "pairs": pairs,
            "engine_sweeps": sweeps,
            "trial": trial,
        }

    def _progress(self) -> tuple[int, int]:
        with self._lock:
            count, completed, total = self._count, self._completed, self._total
        if count is not None:
            with contextlib.suppress(OSError, EOFError):
                completed = count()
        return completed, total

    def render(self) -> Iterator[Metric]:
        """Yield Prometheus gauges for the active operation, target engines, and step counts."""
        with self._lock:
            engines = sorted(self._engines)
        completed, total = self._progress()
        operation = {"operation": self.operation}
        yield gauge(
            "narwhal_tool_operation", "Operation this Narwhal tool is running", [(operation, 1)]
        )
        yield gauge(
            "narwhal_tool_engine_in_use",
            "Engine the operation sends requests to",
            [({**operation, "iid": iid}, 1) for iid in engines],
        )
        yield gauge(
            "narwhal_tool_steps_completed",
            "Steps of the operation completed",
            [(operation, min(completed, total))],
        )
        yield gauge("narwhal_tool_steps_total", "Steps the operation plans", [(operation, total)])


def listen_address(url: str, source: str = METRICS_URL_ENV) -> tuple[str, int]:
    """Parse and validate the `(host, port)` bind address from a tool metrics URL."""
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"{source}: invalid URL {url!r}: {exc}") from None
    if (
        parsed.scheme != "http"
        or parsed.hostname is None
        or port is None
        or port == 0
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(f"{source} must be http://host:port, got {url!r}")
    return parsed.hostname, port


class _Server(ThreadingHTTPServer):
    daemon_threads = True


class _Server6(_Server):
    address_family = socket.AF_INET6


@contextlib.contextmanager
def serve_tool_metrics(activity: ToolActivity, url: str | None) -> Iterator[None]:
    """Serve tool activity metrics at /metrics on `url` while the block runs."""
    if not url:
        yield
        return
    host, port = listen_address(url)

    found = registry(activity.render)

    class Handler(MetricsHandler):
        registry = found

        def do_GET(self) -> None:
            if urlsplit(self.path).path != "/metrics":
                self.send_error(404)
                return
            super().do_GET()

    try:
        server = (_Server6 if ":" in host else _Server)((host, port), Handler)
    except OSError as exc:
        print(f"tool metrics: cannot listen on {url}: {exc}", file=sys.stderr)
        yield
        return
    thread = threading.Thread(target=server.serve_forever, name="tool-metrics", daemon=True)
    thread.start()
    try:
        yield
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
