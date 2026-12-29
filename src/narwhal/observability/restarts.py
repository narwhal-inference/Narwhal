"""Container restart counts read from Docker and the kubelet."""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable, Iterator

from prometheus_client.core import Metric

from .metrics.families import gauge

CONTAINER_ENV = "NARWHAL_SUPERVISOR_CONTAINER"
CACHE_S = 15.0


def docker_restarts(container: str) -> int | None:
    """Read the restart count of `container` from Docker, or return None on failure."""
    try:
        output = subprocess.run(  # noqa: S603
            ["docker", "inspect", "--format", "{{.RestartCount}}", container],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout.strip()
        return int(output)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def pod_restarts(pod: dict) -> dict[str, int]:
    """Extract the restart count for each container in a Kubernetes `pod` status."""
    return {
        str(status["name"]): int(status.get("restartCount", 0))
        for status in pod.get("status", {}).get("containerStatuses") or []
        if "name" in status
    }


class Cached:
    """Cached restart-count reader that refreshes after `CACHE_S` seconds."""

    def __init__(
        self,
        read: Callable[[], dict[str, int]],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._read = read
        self._clock = clock
        self._value: dict[str, int] = {}
        self._at: float | None = None

    def __call__(self) -> dict[str, int]:
        """Return cached restart counts and refresh them after `CACHE_S` seconds."""
        now = self._clock()
        if self._at is None or now - self._at >= CACHE_S:
            try:
                self._value = self._read()
            except (OSError, ValueError, RuntimeError):
                self._value = {}
            self._at = now
        return self._value


def supervisor(process: str) -> Cached | None:
    """Build a cached restart reader for this process's Docker container, or return None."""
    container = os.environ.get(CONTAINER_ENV)
    if not container:
        return None

    def read() -> dict[str, int]:
        count = docker_restarts(container)
        return {} if count is None else {process: count}

    return Cached(read)


def render_restarts(
    supervised: dict[str, int], kubelet: dict[str, int] | None = None
) -> Iterator[Metric]:
    """Yield Prometheus gauge families for Docker supervisor and kubelet restart counts."""
    yield gauge(
        "narwhal_supervisor_restarts",
        "Times Docker's restart policy restarted this process's container since it was created",
        [({"process": name}, count) for name, count in sorted(supervised.items())],
    )
    if kubelet is not None:
        yield gauge(
            "narwhal_kubelet_restarts",
            "The kubelet's restart count of each container of this engine pod",
            [({"container": name}, count) for name, count in sorted(kubelet.items())],
        )
