"""Router endpoint selection backed by Kubernetes Lease and Pod watch state."""

from __future__ import annotations

import threading
import time
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..runtime.lease import DEFAULT_SAFETY_MARGIN_S, holder_router

ROUTER_CONTAINER = "router"
EVENT_DELAY_S = 0.5

NO_LEASE = "no_lease"
RELEASED = "released"
UNCONFIRMED = "lease_unconfirmed"
STALE = "lease_stale"
UNKNOWN_HOLDER = "holder_unknown"
NOT_READY = "holder_not_ready"
RESTARTED = "holder_restarted"
OUTSIDE_SUBSET = "holder_outside_subset"
REASONS = (
    NO_LEASE,
    RELEASED,
    UNCONFIRMED,
    STALE,
    UNKNOWN_HOLDER,
    NOT_READY,
    RESTARTED,
    OUTSIDE_SUBSET,
)


@dataclass(frozen=True)
class LeaseView:
    """Snapshot of the router Kubernetes Lease observed by the picker."""

    uid: str
    version: str
    holder: str
    epoch: int
    duration_s: float
    written_at: float | None

    @property
    def pod(self) -> str:
        """Router pod name extracted from `holder`."""
        return holder_router(self.holder)

    @property
    def term(self) -> tuple[str, str, int]:
        """Tuple `(uid, holder, epoch)` identifying one Lease term."""
        return (self.uid, self.holder, self.epoch)


@dataclass(frozen=True)
class PodView:
    """Pod endpoint, readiness flag, and running router container ID."""

    endpoint: str
    ready: bool
    container: str


@dataclass(frozen=True)
class Pick:
    """Selected router and endpoint for a request, or the refusal reason."""

    router: str
    endpoint: str = ""
    reason: str = ""


def endpoint(address: str, port: int) -> str:
    """Format `address` and `port` as `host:port` (with brackets around IPv6 addresses)."""
    return f"[{address}]:{port}" if ":" in address else f"{address}:{port}"


def pod_view(pod: Mapping[str, Any], port: int) -> PodView:
    """Extract a `PodView` from a Kubernetes Pod resource mapping."""
    metadata = pod.get("metadata") or {}
    status = pod.get("status") or {}
    address = str(status.get("podIP") or "")
    container = next(
        (
            str(item.get("containerID") or "")
            for item in status.get("containerStatuses") or []
            if item.get("name") == ROUTER_CONTAINER and "running" in (item.get("state") or {})
        ),
        "",
    )
    ready = (
        not metadata.get("deletionTimestamp")
        and status.get("phase") == "Running"
        and any(
            condition.get("type") == "Ready" and condition.get("status") == "True"
            for condition in status.get("conditions") or []
        )
    )
    found = endpoint(address, port) if address else ""
    return PodView(found, bool(ready and address and container), container)


def lease_view(lease: Mapping[str, Any], written_at: float | None) -> LeaseView:
    """Extract a `LeaseView` from a Kubernetes Lease resource mapping."""
    metadata = lease.get("metadata") or {}
    spec = lease.get("spec") or {}
    holder = spec.get("holderIdentity") or ""
    epoch = spec.get("leaseTransitions") or 0
    duration = spec.get("leaseDurationSeconds") or 0
    if not isinstance(holder, str):
        holder = ""
    if not isinstance(epoch, int) or isinstance(epoch, bool):
        epoch = -1
    if not isinstance(duration, int | float) or isinstance(duration, bool) or duration < 0:
        duration = 0
    return LeaseView(
        str(metadata.get("uid") or ""),
        str(metadata.get("resourceVersion") or ""),
        holder,
        epoch,
        float(duration),
        written_at,
    )


class Picker:
    """Thread-safe selector for the ready router pod holding the active Kubernetes Lease."""

    def __init__(
        self,
        pods: Sequence[str],
        port: int,
        *,
        safety_margin_s: float = DEFAULT_SAFETY_MARGIN_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not pods or len(set(pods)) != len(pods):
            raise ValueError("the picker needs the distinct names of the router pods")
        if not 0 < port < 65536:
            raise ValueError(f"router port {port} is out of range")
        if not safety_margin_s >= 0:
            raise ValueError("the safety margin must be a non-negative number of seconds")
        self.pods = tuple(pods)
        self.port = port
        self.safety_margin_s = safety_margin_s
        self._clock = clock
        self._lock = threading.Lock()
        self._lease: LeaseView | None = None
        self._lease_read = False
        self._pods: dict[str, PodView | None] = {}
        self._bound: tuple[tuple[str, str, int], str] | None = None
        self.picks: Counter[str] = Counter()
        self.refusals: Counter[str] = Counter()
        self.lease_changes = 0
        self.held = 0

    def stale_after(self, duration_s: float) -> float:
        """Return seconds after a Lease write before the picker treats the holder as stale."""
        return duration_s - self.safety_margin_s - EVENT_DELAY_S

    @property
    def synced(self) -> bool:
        """Sync status flag after reading the Lease and every configured router pod."""
        with self._lock:
            return self._lease_read and all(name in self._pods for name in self.pods)

    def observe_lease(self, lease: Mapping[str, Any] | None, *, written: bool) -> None:
        """Update cached Lease state from a direct read or watch event."""
        with self._lock:
            now = self._clock()
            old = self._lease
            if lease is None:
                new = None
            else:
                new = lease_view(lease, now if written else None)
                if old is not None and (old.uid, old.version) == (new.uid, new.version):
                    self._lease_read = True
                    return
            if self._lease_read and (old and old.term) != (new and new.term):
                self.lease_changes += 1
            self._lease = new
            self._lease_read = True
            self._bind()

    def observe_pod(self, name: str, pod: Mapping[str, Any] | None) -> None:
        """Update cached state for router pod `name`."""
        if name not in self.pods:
            raise ValueError(f"{name} is not a router pod the picker follows")
        with self._lock:
            self._pods[name] = None if pod is None else pod_view(pod, self.port)
            self._bind()

    def _bind(self) -> None:
        """Pin the current Lease term to the container ID of the first ready holder pod."""
        lease = self._lease
        if lease is None or not lease.holder:
            return
        if self._bound is not None and self._bound[0] == lease.term:
            return
        pod = self._pods.get(lease.pod)
        if pod is not None and pod.ready:
            self._bound = (lease.term, pod.container)

    def pick(self, subset: Collection[str] | None = None, *, count: bool = True) -> Pick:
        """Select the active ready router within `subset`, or return a refusal `Pick`."""
        with self._lock:
            found = self._choose(subset)
            if count:
                self._count(found)
            return found

    def record(self, found: Pick, *, held: bool = False) -> None:
        """Increment pick, refusal, and held-request counters for `found`."""
        with self._lock:
            self._count(found)
            if held:
                self.held += 1

    def _count(self, found: Pick) -> None:
        if found.reason:
            self.refusals[found.reason] += 1
        else:
            self.picks[found.router] += 1

    def _choose(self, subset: Collection[str] | None) -> Pick:
        lease = self._lease
        if lease is None:
            return Pick("", reason=NO_LEASE)
        if not lease.holder:
            return Pick("", reason=RELEASED)
        holder = lease.pod
        if lease.written_at is None:
            return Pick(holder, reason=UNCONFIRMED)
        if self._clock() - lease.written_at >= self.stale_after(lease.duration_s):
            return Pick(holder, reason=STALE)
        if holder not in self.pods:
            return Pick(holder, reason=UNKNOWN_HOLDER)
        pod = self._pods.get(holder)
        if pod is None or not pod.ready:
            return Pick(holder, reason=NOT_READY)
        self._bind()
        if self._bound is None or self._bound != (lease.term, pod.container):
            return Pick(holder, reason=RESTARTED)
        if subset is not None and pod.endpoint not in subset:
            return Pick(holder, reason=OUTSIDE_SUBSET)
        return Pick(holder, pod.endpoint)

    def counts(self) -> tuple[dict[str, int], dict[str, int], int, int]:
        """Return copies of picks by router, refusals by reason, Lease changes, and held count."""
        with self._lock:
            return dict(self.picks), dict(self.refusals), self.lease_changes, self.held
