"""Discrete-event virtual engine pool driving scheduling and role control on a virtual clock."""

from __future__ import annotations

import contextlib
import heapq
import itertools
import math
from collections import Counter, deque
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Generic, Literal, TypeVar

from ..backends import DEFAULT_BACKEND, EngineBackend
from ..backends import load as load_backend
from ..engines.connector import KvHandoff
from ..engines.role_switch import RoleSwitcher
from ..profiling.fitting import cached_features, prefill_share, split_step
from ..profiling.model import Profile
from ..profiling.store import ProfileStore
from ..scheduling.control import SLO, Flip, Thresholds
from ..scheduling.controller import ReactiveController
from ..scheduling.health import DriftTracker
from ..scheduling.monitor import InstanceMonitor
from ..scheduling.opening import open_fleet
from ..scheduling.prefill import (
    batched_prefill_seconds,
    prefill_seconds,
    prefill_terms,
    queue_seconds,
)
from ..scheduling.scheduler.occupancy import DecodeCheck, decode_check, decode_occupancy
from ..scheduling.scheduler.placement import GlobalScheduler
from ..serving.admission import AdmissionQueue, PlacementRefused, QueueExpired, QueueFull
from ..types import Instance, Phase, Request, Role, RoleModel
from .cache import SimulatedPrefixCache
from .clock import EventHandle, EventLoop, VirtualClock
from .traces import TraceArrival, request_domain_violation

T = TypeVar("T")

SimulationMode = Literal["adaptive", "fixed", "aggregated"]
AdmissionMode = Literal["predictive", "none"]
DecodeStepping = Literal["cohort", "token"]

_SLOT_HEADROOM_SHARE = 0.5
_DECODE_CHECKS = ("slot_wait", "kv_capacity", "tpot")


@dataclass(frozen=True)
class SimulationConfig:
    """Fleet, profile, SLO, backend, and controller settings for one simulation run."""

    profile: Profile | Mapping[str, Profile]
    slo: SLO
    num_engines: int = 8
    instances: Sequence[str] | None = None
    mode: SimulationMode = "adaptive"
    admission: AdmissionMode = "predictive"
    admission_margin: float = 0.0
    router_overhead_s: float | None = None
    fixed_prefill: int | None = None
    opening_prefill: int = 0
    min_prefill: int = 1
    min_decode: int = 1
    max_num_seqs: int = 128
    block_size: int = 64
    backend: str = DEFAULT_BACKEND
    connector: str = ""
    handoff_base_s: float = 0.0
    handoff_per_token_s: float = 0.0
    kv_bytes_per_token: int = 0
    handoff_bandwidth_gb_s: float = 0.0
    role_switch_delay_s: float = 0.0
    prefill_on_decode: bool = False
    queue_capacity: int = 0
    queue_timeout_s: float = 0.0
    max_concurrent: int = 768
    request_timeout_s: float = 600.0
    first_token_timeout_s: float = 2.5
    thresholds: Thresholds = field(default_factory=Thresholds)
    monitor_interval_s: float = 1.0
    reactive_window_s: float = 120.0
    reactive_step_s: float = 5.0
    reactive_confirmations: int = 2
    reactive_utilization: float = 0.8
    reactive_min_arrivals: int = 10
    reactive_demand_floor: float = 0.5
    reactive_movement_margin: float = 0.05
    reactive_evidence_span_s: float = 60.0
    reactive_evidence_max_span_s: float = 120.0
    reactive_evidence_min_arrivals: int = 10
    reactive_demand_rise_tolerance: float = 0.25
    reactive_decode_recovery: bool = False
    decode_stepping: DecodeStepping = "cohort"

    def __post_init__(self) -> None:
        if self.instances is not None:
            names = tuple(str(iid) for iid in self.instances)
            if not names or any(not iid for iid in names) or len(set(names)) != len(names):
                raise ValueError("instances must be a nonempty sequence of unique engine IDs")
            object.__setattr__(self, "instances", names)
            object.__setattr__(self, "num_engines", len(names))
        if isinstance(self.num_engines, bool) or self.num_engines < 1:
            raise ValueError("num_engines must be at least 1")
        if self.router_overhead_s is not None and (
            isinstance(self.router_overhead_s, bool)
            or not math.isfinite(self.router_overhead_s)
            or self.router_overhead_s < 0.0
        ):
            raise ValueError("router_overhead_s must be finite and nonnegative")
        if self.mode not in ("adaptive", "fixed", "aggregated"):
            raise ValueError(f"unsupported simulation mode {self.mode!r}")
        if self.admission not in ("predictive", "none"):
            raise ValueError(f"unsupported admission mode {self.admission!r}")
        if self.decode_stepping not in ("cohort", "token"):
            raise ValueError(f"unsupported decode_stepping {self.decode_stepping!r}")
        if self.mode != "aggregated" and self.num_engines < 2:
            raise ValueError("disaggregated modes require at least 2 engines")
        if self.mode == "fixed" and (
            self.fixed_prefill is None or not (1 <= self.fixed_prefill < self.num_engines)
        ):
            raise ValueError("fixed mode requires 1 <= fixed_prefill < num_engines")
        if isinstance(self.max_num_seqs, bool) or self.max_num_seqs < 1:
            raise ValueError("max_num_seqs must be a positive integer")
        if isinstance(self.block_size, bool) or self.block_size < 1:
            raise ValueError("block_size must be a positive integer")
        if self.queue_capacity < 0:
            raise ValueError("queue_capacity must be nonnegative")
        if self.queue_capacity > 0 and self.queue_timeout_s <= 0.0:
            raise ValueError("positive queue_capacity requires positive queue_timeout_s")

    @property
    def effective_slo(self) -> SLO:
        """Effective SLO with any `router_overhead_s` override applied."""
        if self.router_overhead_s is None:
            return self.slo
        return replace(self.slo, router_overhead_s=float(self.router_overhead_s))

    @classmethod
    def from_card(
        cls,
        card: Any,
        *,
        slo: SLO,
        num_engines: int = 8,
        **overrides: Any,
    ) -> SimulationConfig:
        """Build a simulation configuration from a profile card and optional overrides."""
        env = getattr(card, "environment", None)
        handoff = getattr(card, "handoff", None)
        samples = getattr(card, "samples", None)
        handoff_base = 0.0
        handoff_per_tok = 0.0
        bandwidth_gb_s = 0.0
        if handoff is not None:
            for attr in ("fixed_s", "base_s", "handoff_s", "median_s", "overhead_s"):
                val = getattr(handoff, attr, None)
                if isinstance(val, int | float) and not isinstance(val, bool):
                    handoff_base = float(val)
                    break
            per_tok = getattr(handoff, "per_token_s", None)
            if isinstance(per_tok, int | float) and not isinstance(per_tok, bool):
                handoff_per_tok = float(per_tok)
            if handoff_per_tok <= 0.0:
                bw = getattr(handoff, "bandwidth_gb_s", None)
                if isinstance(bw, int | float) and not isinstance(bw, bool):
                    bandwidth_gb_s = float(bw)
                else:
                    bw_gbps = getattr(handoff, "bandwidth_gbps", None)
                    if isinstance(bw_gbps, int | float) and not isinstance(bw_gbps, bool):
                        bandwidth_gb_s = float(bw_gbps) / 8.0
                    else:
                        bps = getattr(handoff, "bytes_per_s", None)
                        if isinstance(bps, int | float) and not isinstance(bps, bool) and bps > 0:
                            bandwidth_gb_s = float(bps) / 1.0e9
        block_size = int(getattr(env, "block_size", 64)) if env else 64
        if isinstance(samples, Mapping):
            prefill_block = samples.get("prefill_block_tokens")
            if isinstance(prefill_block, int) and not isinstance(prefill_block, bool):
                block_size = max(block_size, prefill_block)
        params: dict[str, Any] = {
            "profile": card.profile,
            "slo": slo,
            "num_engines": num_engines,
            "backend": getattr(env, "backend", DEFAULT_BACKEND) if env else DEFAULT_BACKEND,
            "connector": getattr(env, "connector", "") if env else "",
            "max_num_seqs": int(getattr(env, "max_num_seqs", 128)) if env else 128,
            "block_size": block_size,
            "kv_bytes_per_token": int(getattr(env, "kv_bytes_per_token", 0) or 0) if env else 0,
            "handoff_base_s": handoff_base,
            "handoff_per_token_s": handoff_per_tok,
            "handoff_bandwidth_gb_s": bandwidth_gb_s,
        }
        params.update(overrides)
        return cls(**params)

    def handoff_seconds(self, input_tokens: int) -> float:
        """Predicted KV handoff duration in seconds for a prompt length."""
        delay = self.handoff_base_s + self.handoff_per_token_s * max(0, input_tokens)
        if self.kv_bytes_per_token > 0 and self.handoff_bandwidth_gb_s > 0.0:
            transfer_bytes = self.kv_bytes_per_token * max(0, input_tokens)
            delay += transfer_bytes / (self.handoff_bandwidth_gb_s * 1.0e9)
        return max(0.0, delay)


@dataclass(frozen=True, slots=True)
class RequestOutcome:
    """Per-request execution, latency, cache, and SLO outcome from a simulation run."""

    index: int
    request_id: str
    phase: str | None
    session_id: str | None
    arrived_at_s: float
    finished_at_s: float
    input_tokens: int
    output_tokens: int
    target_output_tokens: int
    cached_tokens: int
    status_code: int | None
    terminal: str
    reason: str | None
    ttft_s: float | None
    prefill_ttft_s: float | None
    tpot_s: float | None
    router_tpot_s: float | None
    ttft_ok: bool
    tpot_ok: bool
    within_slo: bool
    prefill_iid: str | None
    decode_iid: str | None
    queue_wait_s: float


@dataclass(frozen=True, slots=True)
class SplitSample:
    """Periodic 1 Hz fleet split, phase load, and cache eviction sample."""

    at_s: float
    prefill_engines: int
    decode_engines: int
    prefill_load: float
    decode_load: float
    active_prefill: int
    active_decode: int
    cache_evictions: int


@dataclass(frozen=True)
class SimulationResult:
    """Aggregate counters, role timeline, and per-request outcomes of a simulation run."""

    offered: int
    completed: int
    refused: int
    expired: int
    out_of_domain_requests: int
    out_of_domain_reasons: dict[str, int]
    refusal_reasons: dict[str, int]
    above_measured_requests: int
    above_measured_prefill_share: int
    within_slo: int
    attainment: float
    completed_output_tokens: int
    goodput_output_tokens: int
    duration_s: float
    opening_split: tuple[int, int]
    role_switches: tuple[Flip, ...]
    split_timeline: tuple[SplitSample, ...]
    cache_hits: int
    cached_prefix_tokens: int
    cache_evictions: int
    outcomes: tuple[RequestOutcome, ...]


@dataclass(slots=True, eq=False)
class _SimQueueWaiter(Generic[T]):
    """Waiter queued on `SimAdmissionQueue` and driven by virtual event-loop timers."""

    reserve: Callable[[], T | None]
    check: Callable[[], float | None] | None
    expires_s: float
    at_deadline: bool
    on_granted: Callable[[T], None]
    on_error: Callable[[Exception], None]
    timer: EventHandle | None = None
    rechecking: bool = False
    done: bool = False


class SimAdmissionQueue(AdmissionQueue[T]):
    """FIFO `AdmissionQueue` subclass executing timeouts and rechecks on `EventLoop`."""

    def __init__(self, capacity: int, wait_s: float, *, loop: EventLoop) -> None:
        super().__init__(capacity, wait_s, clock=loop.clock)
        self._loop = loop
        self._sim_waiters: deque[_SimQueueWaiter[T]] = deque()
        self._draining = False
        self._drain_again = False

    def __len__(self) -> int:
        return len(self._sim_waiters)

    def submit(
        self,
        reserve: Callable[[], T | None],
        *,
        deadline: float,
        wait_s: float | None = None,
        check: Callable[[], float | None] | None = None,
        on_granted: Callable[[T], None],
        on_error: Callable[[Exception], None],
    ) -> None:
        """Reserve immediately or enqueue a request on the virtual clock."""
        now = self._clock()
        if now >= deadline:
            on_error(QueueExpired(at_deadline=True))
            return
        if self._sim_waiters and len(self._sim_waiters) >= self.capacity:
            self.notify()
        if not self._sim_waiters:
            try:
                result = reserve()
            except Exception as exc:
                on_error(exc)
                return
            if result is not None:
                on_granted(result)
                return
        if len(self._sim_waiters) >= self.capacity:
            on_error(QueueFull())
            return
        try:
            recheck_at = self._eval_check(check)
        except Exception as exc:
            on_error(exc)
            return
        limit = self.wait_s if wait_s is None else min(self.wait_s, wait_s)
        if limit <= 0.0:
            on_error(QueueExpired(at_deadline=False))
            return
        at_deadline = deadline <= now + limit
        expires_s = min(deadline, now + limit)
        waiter = _SimQueueWaiter(
            reserve=reserve,
            check=check,
            expires_s=expires_s,
            at_deadline=at_deadline,
            on_granted=on_granted,
            on_error=on_error,
        )
        self._sim_waiters.append(waiter)
        self.high_water = max(self.high_water, len(self._sim_waiters))
        self._arm_timer(waiter, recheck_at)

    def notify(self) -> None:
        """Grant reservations in FIFO order until a head waiter cannot yet reserve."""
        if self._draining:
            self._drain_again = True
            return
        self._draining = True
        try:
            self._drain_again = True
            while self._drain_again:
                self._drain_again = False
                self._drain_once()
        finally:
            self._draining = False

    def wake_all(self) -> None:
        """Re-evaluate admission checks across all queued waiters."""
        for waiter in list(self._sim_waiters):
            if waiter.done:
                continue
            self._on_recheck(waiter)

    def _drain_once(self) -> None:
        while self._sim_waiters:
            waiter = self._sim_waiters[0]
            if waiter.done:
                self._sim_waiters.popleft()
                continue
            try:
                result = waiter.reserve()
            except Exception as exc:
                self._finish_waiter(waiter)
                waiter.on_error(exc)
                continue
            if result is None:
                self._on_recheck(waiter)
                if self._sim_waiters and self._sim_waiters[0] is waiter:
                    return
                continue
            self._finish_waiter(waiter)
            waiter.on_granted(result)

    def _arm_timer(self, waiter: _SimQueueWaiter[T], recheck_at: float | None) -> None:
        self._loop.cancel(waiter.timer)
        now = self._clock()
        rechecking = recheck_at is not None and recheck_at < waiter.expires_s
        waiter.rechecking = rechecking
        bound = recheck_at if recheck_at is not None and rechecking else waiter.expires_s
        delay = max(0.0, bound - now)
        waiter.timer = self._loop.after(delay, self._on_timer, waiter)

    def _on_timer(self, waiter: _SimQueueWaiter[T]) -> None:
        if waiter.done:
            return
        waiter.timer = None
        if not waiter.rechecking or self._clock() >= waiter.expires_s:
            self._finish_waiter(waiter)
            waiter.on_error(QueueExpired(at_deadline=waiter.at_deadline))
            self.notify()
            return
        self._on_recheck(waiter)

    def _on_recheck(self, waiter: _SimQueueWaiter[T]) -> None:
        if waiter.done:
            return
        if self._clock() >= waiter.expires_s:
            self._finish_waiter(waiter)
            waiter.on_error(QueueExpired(at_deadline=waiter.at_deadline))
            self.notify()
            return
        try:
            recheck_at = self._eval_check(waiter.check)
        except Exception as exc:
            self._finish_waiter(waiter)
            waiter.on_error(exc)
            self.notify()
            return
        self._arm_timer(waiter, recheck_at)

    def _finish_waiter(self, waiter: _SimQueueWaiter[T]) -> None:
        waiter.done = True
        self._loop.cancel(waiter.timer)
        waiter.timer = None
        with contextlib.suppress(ValueError):
            self._sim_waiters.remove(waiter)

    def _eval_check(self, check: Callable[[], float | None] | None) -> float | None:
        if check is None:
            return None
        due = check()
        return due if due is not None and due > self._clock() else None


@dataclass
class _SimInstance(Instance):
    """Virtual engine instance answering `decode_tokens()` in O(1) from monitor counters."""

    _token_map: dict[str, int] = field(default_factory=dict, repr=False, compare=False)

    def decode_tokens(self) -> int:
        """Total tokens of the decode requests on the engine."""
        return self._token_map.get(self.iid, 0)


@dataclass(frozen=True)
class _CachedProfile(Profile):
    """Profile subclass with per-instance memoization of pure prefill and decode curves."""

    _prefill_cache: dict[int, float] = field(
        default_factory=dict, init=False, repr=False, compare=False, hash=False
    )
    _cached_prefill_cache: dict[tuple[int, int], float | None] = field(
        default_factory=dict, init=False, repr=False, compare=False, hash=False
    )
    _max_tokens_cache: dict[tuple[float, float], float] = field(
        default_factory=dict, init=False, repr=False, compare=False, hash=False
    )
    _decode_rps_cache: dict[tuple[float, float, float, float, float], float] = field(
        default_factory=dict, init=False, repr=False, compare=False, hash=False
    )
    _metrics_cache: dict[tuple[int, int, bool], tuple[float, float, float, float]] = field(
        default_factory=dict, init=False, repr=False, compare=False, hash=False
    )

    def prefill_time(self, input_len: int) -> float:
        """Predicted cold prefill time of a prompt in seconds."""
        found = self._prefill_cache.get(input_len)
        if found is None:
            found = super().prefill_time(input_len)
            if len(self._prefill_cache) < 4096:
                self._prefill_cache[input_len] = found
        return found

    def cached_prefill_time(self, prefix_tokens: int, suffix_tokens: int) -> float | None:
        """Predicted prefill time of a prompt with a cached prefix, or None outside the warm fit."""
        key = (prefix_tokens, suffix_tokens)
        if key in self._cached_prefill_cache:
            return self._cached_prefill_cache[key]
        found = super().cached_prefill_time(prefix_tokens, suffix_tokens)
        if len(self._cached_prefill_cache) < 8192:
            self._cached_prefill_cache[key] = found
        return found

    def max_tokens(self, tpot_slo_s: float, batch_requests: float = 0.0) -> float:
        """Largest KV token batch that keeps the token interval within the TPOT target."""
        key = (tpot_slo_s, batch_requests)
        found = self._max_tokens_cache.get(key)
        if found is None:
            found = super().max_tokens(tpot_slo_s, batch_requests)
            if len(self._max_tokens_cache) < 4096:
                self._max_tokens_cache[key] = found
        return found

    def decode_rps(
        self,
        tpot_slo_s: float,
        context_tokens: float,
        output_tokens: float,
        *,
        correction: float = 1.0,
        first_token_wait_s: float = 0.0,
    ) -> float:
        """Predicted single-engine decode request rate at a context and output length."""
        key = (tpot_slo_s, context_tokens, output_tokens, correction, first_token_wait_s)
        found = self._decode_rps_cache.get(key)
        if found is None:
            found = super().decode_rps(
                tpot_slo_s,
                context_tokens,
                output_tokens,
                correction=correction,
                first_token_wait_s=first_token_wait_s,
            )
            if len(self._decode_rps_cache) < 4096:
                self._decode_rps_cache[key] = found
        return found

    def prefill_metrics(
        self, input_len: int, cached: int, *, warm: bool
    ) -> tuple[float, float, float, float]:
        """Memoized `(own_s, batched_s, own_c, queue_s)` tuple for one prompt and hit length."""
        eff_cached = cached if warm and cached > 0 else 0
        key = (input_len, eff_cached, warm)
        found = self._metrics_cache.get(key)
        if found is not None:
            return found
        cold_s = self.prefill_time(input_len)
        warm_s = (
            self.cached_prefill_time(eff_cached, input_len - eff_cached) if eff_cached > 0 else None
        )
        if warm and warm_s is not None:
            own_s = warm_s
            if self.cached_ttft_c is not None:
                batched_s = max(0.0, warm_s - self.cached_ttft_c)
                own_c = min(warm_s, self.cached_ttft_c)
            else:
                batched_s = max(0.0, cold_s - self.ttft_c)
                own_c = min(cold_s, self.ttft_c)
            uncached = max(0, input_len - eff_cached)
        else:
            own_s = warm_s if (warm and warm_s is not None) else cold_s
            batched_s = max(0.0, cold_s - self.ttft_c)
            own_c = min(cold_s, self.ttft_c)
            uncached = input_len
        q_s = (
            self.ttft_queue_c + (self.ttft_queue_b or 0.0) * uncached
            if self.ttft_queue_c is not None
            else 0.0
        )
        result = (own_s, batched_s, own_c, q_s)
        if len(self._metrics_cache) < 8192:
            self._metrics_cache[key] = result
        return result


@dataclass(slots=True)
class _IncrementalPrefillQueue:
    """Amortized O(1) FIFO prefill queue summary tracking sum(b+q) and sliding max(c)."""

    order: deque[tuple[str, float, float, float]] = field(default_factory=deque)
    known: set[str] = field(default_factory=set)
    sum_bq: float = 0.0
    max_c: deque[tuple[str, float]] = field(default_factory=deque)

    def clear(self) -> None:
        self.order.clear()
        self.known.clear()
        self.sum_bq = 0.0
        self.max_c.clear()

    def _push_back(self, rid: str, b_s: float, q_s: float, c_s: float) -> None:
        self.order.append((rid, b_s, q_s, c_s))
        self.known.add(rid)
        self.sum_bq += b_s + q_s
        while self.max_c and self.max_c[-1][1] < c_s:
            self.max_c.pop()
        self.max_c.append((rid, c_s))

    def refresh_tail(self, rid: str, b_s: float, q_s: float, c_s: float) -> None:
        if not self.order or self.order[-1][0] != rid:
            self.clear()
            return
        _, old_b, old_q, _ = self.order.pop()
        self.known.discard(rid)
        self.sum_bq -= old_b + old_q
        if self.max_c and self.max_c[-1][0] == rid:
            self.max_c.pop()
        self._push_back(rid, b_s, q_s, c_s)

    def totals(self, profile: Profile, inst: Instance, *, warm: bool) -> tuple[float, float]:
        prefill = inst.prefill
        q_len = len(prefill)
        if q_len == 0:
            if self.order:
                self.clear()
            return (0.0, 0.0)
        while self.order and self.order[0][0] not in prefill:
            rid, b_0, q_0, _ = self.order.popleft()
            self.known.discard(rid)
            self.sum_bq -= b_0 + q_0
            if self.max_c and self.max_c[0][0] == rid:
                self.max_c.popleft()
        if len(self.order) < q_len:
            added: list[Request] = []
            for rid in reversed(prefill):
                if rid in self.known:
                    break
                added.append(prefill[rid])
            if len(self.order) + len(added) == q_len:
                for req in reversed(added):
                    b_s, c_s, q_s = _req_terms(profile, req, warm=warm)
                    self._push_back(req.rid, b_s, q_s, c_s)
            else:
                self._rebuild(profile, prefill, warm=warm)
        elif len(self.order) > q_len or (
            self.order
            and (
                self.order[0][0] != next(iter(prefill))
                or self.order[-1][0] != next(reversed(prefill))
            )
        ):
            self._rebuild(profile, prefill, warm=warm)
        if not self.order:
            return (0.0, 0.0)
        return (max(0.0, self.sum_bq - self.order[0][2]), self.max_c[0][1])

    def _rebuild(self, profile: Profile, prefill: Mapping[str, Request], *, warm: bool) -> None:
        self.clear()
        for req in prefill.values():
            b_s, c_s, q_s = _req_terms(profile, req, warm=warm)
            self._push_back(req.rid, b_s, q_s, c_s)


def _req_terms(profile: Profile, req: Request, *, warm: bool) -> tuple[float, float, float]:
    if isinstance(profile, _CachedProfile):
        cached = req.cached_tokens.get(profile.iid, 0) if warm else 0
        _, b_s, c_s, q_s = profile.prefill_metrics(req.input_len, cached, warm=warm)
        return (b_s, c_s, q_s)
    b_s, c_s = prefill_terms(profile, req, warm=warm)
    q_s = queue_seconds(profile, req, warm=warm)
    return (b_s, c_s, q_s)


def _req_all_metrics(
    profile: Profile, req: Request, *, warm: bool
) -> tuple[float, float, float, float]:
    if isinstance(profile, _CachedProfile):
        cached = req.cached_tokens.get(profile.iid, 0) if warm else 0
        return profile.prefill_metrics(req.input_len, cached, warm=warm)
    own = prefill_seconds(profile, req) if warm else profile.prefill_time(req.input_len)
    b_s, c_s = prefill_terms(profile, req, warm=warm)
    q_s = queue_seconds(profile, req, warm=warm)
    return (own, b_s, c_s, q_s)


class _SimMonitor(InstanceMonitor):
    """InstanceMonitor answering uncontested `running_prefill_seconds` in O(1)."""

    _sim_scheduler: _SimScheduler | None = None

    def running_prefill_seconds(self, iid: str, waiting: set[str] | None = None) -> float:
        """Corrected prefill time remaining on an engine, excluding seat-waiting requests."""
        inst = self.instances[iid]
        if not inst.prefill:
            return 0.0
        sched = self._sim_scheduler
        if sched is not None and waiting is None:
            any_seat_wait = any(
                0 < self.sequence_limit(k) < len(i.decode) for k, i in self.instances.items()
            )
            if not any_seat_wait:
                prof = sched._profile_map.get(iid) or (
                    self.profiles.get(iid) if self.profiles is not None else None
                )
                if prof is not None:
                    res_total, res_const = sched._resident_totals(prof, inst, warm=True)
                    return (res_total + res_const) * self.prefill_correction(iid)
        return super().running_prefill_seconds(iid, waiting)


class _SimScheduler(GlobalScheduler):
    """GlobalScheduler maintaining amortized O(1) incremental FIFO prefill queue totals."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._queues: dict[tuple[str, bool], _IncrementalPrefillQueue] = {}
        self._profile_map: dict[str, Profile] = {}

    def invalidate_prefill(self, iid: str | None = None, req: Request | None = None) -> None:
        """Refresh or drop cached resident prefill totals after cache-hit updates."""
        if iid is None:
            self._queues.clear()
            return
        if req is not None:
            prof = self.profiles.get(iid)
            if prof is not None:
                for warm in (True, False):
                    q = self._queues.get((iid, warm))
                    if q is not None and q.order and q.order[-1][0] == req.rid:
                        b_s, c_s, q_s = _req_terms(prof, req, warm=warm)
                        q.refresh_tail(req.rid, b_s, q_s, c_s)
                    elif q is not None:
                        q.clear()
                return
        self._queues.pop((iid, True), None)
        self._queues.pop((iid, False), None)

    def _resident_totals(
        self, profile: Profile, inst: Instance, *, warm: bool
    ) -> tuple[float, float]:
        key = (inst.iid, warm)
        q = self._queues.get(key)
        if q is None:
            q = _IncrementalPrefillQueue()
            self._queues[key] = q
        return q.totals(profile, inst, warm=warm)

    def _appended_s(
        self, profile: Profile, inst: Instance, request: Request, *, warm: bool
    ) -> float:
        own, batched, own_c, q_s = _req_all_metrics(profile, request, warm=warm)
        if not inst.prefill:
            return own
        res_total, res_const = self._resident_totals(profile, inst, warm=warm)
        alone = (res_total + res_const) + own
        if profile.ttft_queue_c is None:
            return alone
        queued = res_total + batched + q_s + max(res_const, own_c)
        return alone if alone >= queued else queued

    def prefill_ready_s(self, request: Request, inst: Instance) -> float:
        """Seconds until an engine would finish the prefill of a request."""
        profile = self.profiles.get(inst.iid)
        if profile is None:
            return 0.0
        return self._appended_s(
            profile, inst, request, warm=True
        ) * self.monitor.prefill_correction(inst.iid)

    def _fast_place_ready(
        self,
        exclude: set[str] | None,
        seated: Any,
    ) -> bool:
        av = self.availability
        return (
            not exclude
            and seated is None
            and not self.prefill_on_decode
            and self.builds is None
            and self.stale_handoff is None
            and not self.switch_holds
            and not av.ejected
            and not av.quarantined
            and not av.draining
            and not av.switching
            and not av.unattested
            and not av.switch_waits
            and not (self.health is not None and self.health.probation_set())
            and not self.monitor._missed_first_token
        )

    def place(
        self,
        request: Request,
        exclude: set[str] | None = None,
        seated: Any = None,
    ) -> Instance | None:
        """Choose an engine for `request` in its phase, or None when it must wait for a seat."""
        if not self._fast_place_ready(exclude, seated):
            return super().place(request, exclude, seated)

        if request.phase is Phase.PREFILL:
            candidates = [
                inst for inst in self.monitor.instances.values() if inst.role is Role.PREFILL
            ]
            if not candidates:
                return super().place(request, exclude, seated)
            request.cache_placement = None
            if request.cached_tokens:
                self.recheck_evidence(request, 0.0)
            prices: dict[str, tuple[float, float]] = {}
            ttft_slo = self.slo.ttft_s
            served = False
            for inst in candidates:
                prof = self._profile_map.get(inst.iid) or self.profiles.get(inst.iid)
                if prof is None:
                    return super().place(request, exclude, seated)
                p_s = self._appended_s(
                    prof, inst, request, warm=True
                ) * self.monitor.prefill_correction(inst.iid)
                if p_s <= ttft_slo:
                    served = True
                prices[inst.iid] = (float(inst.decode_tokens()), p_s)
            waited = (
                0.0 if request.arrived_at is None else max(0.0, self._clock() - request.arrived_at)
            )
            handoff_s = 0.0 if request.single_leg else self.handoff_s()
            budget = ttft_slo * (1.0 + self.ttft_margin)
            eligible = [
                inst for inst in candidates if waited + prices[inst.iid][1] + handoff_s <= budget
            ]
            pool = eligible if eligible else candidates
            chosen = min(pool, key=lambda i: (prices[i.iid], i.iid))
            request.borrowed = False
            if not served:
                self.unserved += 1
            if request.cached_tokens:
                request.cache_placement = self._cache_placement(
                    request, chosen, candidates, prices, None, set()
                )
            return chosen

        decodes = [inst for inst in self.monitor.instances.values() if inst.role is Role.DECODE]
        if not decodes:
            return super().place(request, exclude, seated)
        producer = request.prefill_instance
        if producer is not None and len(decodes) > 1:
            filtered = [inst for inst in decodes if inst.iid != producer]
            candidates = filtered if filtered else decodes
        else:
            candidates = decodes
        tpot_slo = self.slo.tpot_s
        req_len = request.length
        dec_prices: dict[str, tuple[float, float]] = {}
        dec_shares: dict[str, float] = {}
        dec_eligible: list[Instance] = []
        for inst in candidates:
            prof = self._profile_map.get(inst.iid) or self.profiles.get(inst.iid)
            if prof is None:
                return super().place(request, exclude, seated)
            corr = self.monitor.decode_correction(inst.iid)
            headroom = prof.max_tokens(tpot_slo / corr, len(inst.decode) + 1)
            held = float(inst.decode_tokens() + req_len)
            p0 = float(len(inst.prefill)) if not inst.prefill else float(inst.prefill_tokens())
            p1 = held - headroom
            cost_val = (p0, p1)
            dec_prices[inst.iid] = cost_val
            if p1 <= 0.0:
                dec_shares[inst.iid] = math.inf if headroom <= 0.0 else held / headroom
                dec_eligible.append(inst)
        if dec_eligible:
            return min(
                dec_eligible,
                key=lambda i: (
                    dec_prices[i.iid][0],
                    dec_shares[i.iid],
                    dec_prices[i.iid],
                    i.iid,
                ),
            )
        self.unserved += 1
        return min(candidates, key=lambda i: (dec_prices[i.iid], i.iid))

    def cost(
        self,
        request: Request,
        inst: Instance,
        *,
        warm: bool = True,
        probation: Any = None,
    ) -> tuple[float, float]:
        """Placement cost of a request on an engine for its phase."""
        if request.phase is not Phase.PREFILL:
            return super().cost(request, inst, warm=warm, probation=probation)
        profile = self.profiles.get(inst.iid)
        if profile is None:
            raise KeyError(f"no profile for instance {inst.iid}; profile before scheduling")
        penalty = (
            self.health.penalty_s
            if self.health is not None
            and inst.iid in (self.health.probation_set() if probation is None else probation)
            else 0.0
        )
        appended = self._appended_s(profile, inst, request, warm=warm)
        prefill_s = appended * self.monitor.prefill_correction(inst.iid)
        return (float(inst.decode_tokens()), prefill_s + penalty)


@dataclass(slots=True)
class _ReqContext:
    """Mutable execution state of one simulated request across prefill, handoff, and decode."""

    index: int
    arrival: TraceArrival
    request: Request
    deadline_s: float
    admitted: bool = False
    queue_wait_s: float = 0.0
    admission_began_s: float = 0.0
    prefill_iid: str | None = None
    decode_iid: str | None = None
    placed_cached_tokens: int = 0
    prefilled_at_s: float | None = None
    first_token_at_s: float | None = None
    slot_wait_first_s: float | None = None
    decode_seat_at_s: float | None = None
    decode_seated: bool = False
    prefill_started: bool = False
    prefill_cache_held: bool = False
    decode_cache_held: bool = False
    finished: bool = False


@dataclass(slots=True)
class _ActiveStream:
    """One active decode stream inside an engine's lockstep cohort."""

    ctx: _ReqContext
    join_cursor: int
    finish_cursor: int
    base_output_len: int


@dataclass(slots=True)
class _EngineRuntime:
    """Per-engine prefill queue, slowdown window, and piecewise O(1) decode cohort state."""

    iid: str
    profile: Profile
    max_num_seqs: int
    kv_limit: int
    prefill_busy_until: float = 0.0
    prefill_batch_constant: float = 0.0
    active_prefills: int = 0
    slowdown_until: float = 0.0
    slowdown_handle: EventHandle | None = None
    waiting_seats: deque[_ReqContext] = field(default_factory=deque)
    handoffs_inflight: int = 0
    pending_joins: deque[_ReqContext] = field(default_factory=deque)
    active_streams: dict[str, _ActiveStream] = field(default_factory=dict)
    finish_heap: list[tuple[int, str]] = field(default_factory=list)
    cohort_cursor: int = 0
    last_cohort_token_at: float = 0.0
    cohort_tokens: int = 0
    generated_tokens: int = 0
    cohort_synced_at: float = 0.0
    batch_wall_start_s: float = 0.0
    step_progress_s: float = 0.0
    cohort_rate: float = 1.0
    cohort_i0: float = 0.0
    cohort_delta: float = 0.0
    scheduled_steps: int = 0
    cohort_handle: EventHandle | None = None

    @property
    def held_decode_seats(self) -> int:
        """Total decode execution seats currently held on the engine."""
        return len(self.active_streams) + len(self.pending_joins) + self.handoffs_inflight


class VirtualEnginePool:
    """Discrete-event fleet simulator wiring scheduler and controller to `VirtualClock`."""

    def __init__(
        self,
        config: SimulationConfig,
        *,
        clock: VirtualClock | None = None,
        loop: EventLoop | None = None,
    ) -> None:
        self.config = config
        self.slo = config.effective_slo
        self.clock = clock if clock is not None else (loop.clock if loop else VirtualClock())
        self.loop = loop if loop is not None else EventLoop(self.clock)
        self.backend: EngineBackend = load_backend(config.backend)
        connector_name = config.connector or self.backend.default_connector
        self.kv_handoff: KvHandoff = self.backend.connector(connector_name)
        self.role_switcher: RoleSwitcher = self.backend.role_switcher(connector_name)
        self._token_stepping = config.decode_stepping == "token"

        self.profiles = ProfileStore(Path("__simulation_profiles__.json"), load=False)
        engine_iids = (
            tuple(config.instances)
            if config.instances is not None
            else tuple(f"e{i}" for i in range(config.num_engines))
        )
        engine_profiles = self._build_profiles(config.profile, engine_iids)
        if config.mode == "aggregated" and any(
            p.decode_prefill_slowdown is None or p.decode_prefill_max_share is None
            for p in engine_profiles.values()
        ):
            raise ValueError(
                "aggregated mode requires measured decode_prefill_slowdown and "
                "decode_prefill_max_share on every engine profile"
            )
        for profile in engine_profiles.values():
            self.profiles._insert(profile)

        capacities = {
            iid: self._resolve_kv_capacity(profile) for iid, profile in engine_profiles.items()
        }
        self.cache = SimulatedPrefixCache(
            block_size=config.block_size,
            kv_capacity_tokens=capacities,
        )
        self.monitor: InstanceMonitor = _SimMonitor(clock=self.clock, profiles=self.profiles)
        self._runtimes: dict[str, _EngineRuntime] = {}
        for index, iid in enumerate(engine_iids):
            initial_role = self._initial_role(index)
            self.monitor.add(
                _SimInstance(
                    iid=iid,
                    url=f"sim://{iid}",
                    role=initial_role,
                    _token_map=self.monitor._decode_tokens,
                )
            )
            prof = engine_profiles[iid]
            kv_limit = prof.decode_token_limit or capacities[iid]
            self._runtimes[iid] = _EngineRuntime(
                iid=iid,
                profile=prof,
                max_num_seqs=config.max_num_seqs,
                kv_limit=kv_limit,
            )

        self._max_num_seqs = dict.fromkeys(engine_iids, config.max_num_seqs)
        self.monitor.sequence_limit = lambda iid: self._max_num_seqs.get(iid, 0)

        min_prefill, min_decode, pinned = self._role_bounds(engine_iids)
        self.scheduler: GlobalScheduler = _SimScheduler(
            self.monitor,
            self.profiles,
            self.slo,
            config.thresholds,
            clock=self.clock,
            pinned=pinned,
            min_prefill=min_prefill,
            min_decode=min_decode,
            advisory=config.mode != "adaptive",
            outcome_bucket_s=config.monitor_interval_s,
            outcome_retained_s=4.0 * config.reactive_window_s,
            prefill_on_decode=config.prefill_on_decode and config.mode != "aggregated",
            health=DriftTracker(clock=self.clock),
        )
        if isinstance(self.scheduler, _SimScheduler):
            self.scheduler._profile_map = dict(engine_profiles)
            if isinstance(self.monitor, _SimMonitor):
                self.monitor._sim_scheduler = self.scheduler
        self.scheduler.recheck_cache_evidence = self._recheck_cache_evidence

        self._producer_generations: dict[str, int] = dict.fromkeys(engine_iids, 0)
        self._consumer_received: dict[str, dict[str, int]] = {iid: {} for iid in engine_iids}
        role_model = self.role_switcher.model
        self.scheduler.availability.roles_bound = role_model is not RoleModel.ROUTER
        if role_model is RoleModel.FIXED and config.mode == "adaptive":
            self.scheduler.pinned = frozenset(engine_iids)
        elif role_model is RoleModel.ENGINE and config.mode == "adaptive":
            self.scheduler.switch_requires_idle = self.role_switcher.requires_idle
            self.scheduler.on_flip = self._on_engine_flip
            self.scheduler.stale_handoff = self._stale_handoff

        self.controller = ReactiveController(
            self.monitor,
            self.scheduler,
            clock=self.clock,
            window_s=config.reactive_window_s,
            confirmations=config.reactive_confirmations,
            utilization=config.reactive_utilization,
            min_arrivals=config.reactive_min_arrivals,
            demand_floor=config.reactive_demand_floor,
            step_s=config.reactive_step_s,
            monitor_interval_s=config.monitor_interval_s,
            movement_margin=config.reactive_movement_margin,
            evidence_span_s=config.reactive_evidence_span_s,
            evidence_max_span_s=config.reactive_evidence_max_span_s,
            evidence_min_arrivals=config.reactive_evidence_min_arrivals,
            demand_rise_tolerance=config.reactive_demand_rise_tolerance,
            decode_recovery=config.reactive_decode_recovery,
        )
        self.scheduler.switch_hold_s = 3.0 * config.reactive_step_s
        self.scheduler.output_estimator = self.controller.demand.output_estimator
        self.scheduler.slot_wait = self._slot_wait_s
        self.scheduler.ttft_margin = config.admission_margin

        if config.mode == "adaptive":
            open_fleet(self.scheduler, config.opening_prefill)
        self._opening_split = (
            (config.num_engines, 0)
            if config.mode == "aggregated"
            else (
                len(self.monitor.pool(Role.PREFILL)),
                len(self.monitor.pool(Role.DECODE)),
            )
        )

        self.admission_queue = SimAdmissionQueue[bool](
            config.queue_capacity,
            config.queue_timeout_s,
            loop=self.loop,
        )
        self._phase_queues: dict[Phase, SimAdmissionQueue[Instance]] = {
            phase: SimAdmissionQueue[Instance](
                config.max_concurrent,
                config.request_timeout_s,
                loop=self.loop,
            )
            for phase in Phase
        }
        self.monitor.on_capacity_change = self._notify_queues
        self.scheduler.on_availability_change = self._notify_queues

        self._input_lengths: deque[tuple[float, int]] = deque()
        self._input_lengths_sum = 0
        self._request_hashes: dict[str, tuple[int, ...]] = {}
        self._inflight = 0
        self._active_requests = 0
        self._active_input_sum = 0
        self._max_seen_output = 0
        self._decode_seat_limits = {iid: self._decode_seats(iid) for iid in engine_iids}
        self._next_index = itertools.count()
        self._stream_iter: Iterator[TraceArrival] | None = None
        self._stream_pending = False
        self._monitor_handle: EventHandle | None = None
        self._urgent_handle: EventHandle | None = None
        self._switching_count = 0

        self.above_measured_requests = 0
        self.above_measured_prefill_share = 0
        self.out_of_domain_requests = 0
        self.out_of_domain_reasons: Counter[str] = Counter()
        self._refusal_reasons: Counter[str] = Counter()
        self._outcomes: dict[int, RequestOutcome] = {}
        self._split_timeline: list[SplitSample] = []
        self._offered = 0
        self._first_arrival_s: float | None = None
        self._last_finish_s = 0.0

    def submit(self, arrival: TraceArrival, *, index: int | None = None) -> None:
        """Schedule one arrival onto the virtual event loop."""
        req_index = next(self._next_index) if index is None else index
        when_s = max(self.clock.now, arrival.at_s)
        self.loop.at(when_s, self._handle_arrival, req_index, arrival)
        self._ensure_monitor()

    def run(self, arrivals: Iterable[TraceArrival] = ()) -> SimulationResult:
        """Stream all arrivals through the virtual engine pool until every request drains."""
        self._stream_iter = iter(arrivals)
        self._schedule_next_from_stream()
        self._ensure_monitor()
        self.loop.run()
        return self.result()

    def result(self) -> SimulationResult:
        """Compiled summary, timeline, and ordered outcomes of the simulation."""
        ordered = tuple(self._outcomes[idx] for idx in sorted(self._outcomes))
        completed = 0
        refused = 0
        expired = 0
        within_slo = 0
        completed_tokens = 0
        goodput_tokens = 0
        cache_hits = 0
        cached_prefix_tokens = 0
        for item in ordered:
            if item.cached_tokens > 0:
                cache_hits += 1
                cached_prefix_tokens += item.cached_tokens
            if item.terminal == "completed":
                completed += 1
                completed_tokens += item.output_tokens
                if item.within_slo:
                    within_slo += 1
                    goodput_tokens += item.output_tokens
            elif item.terminal == "refused":
                refused += 1
            elif item.terminal == "expired":
                expired += 1
        attainment = within_slo / self._offered if self._offered > 0 else 0.0
        start_s = 0.0 if self._first_arrival_s is None else self._first_arrival_s
        duration_s = max(0.0, self._last_finish_s - start_s)
        live_flips = tuple(f for f in self.scheduler.roles.flips if f.by != "opening")
        return SimulationResult(
            offered=self._offered,
            completed=completed,
            refused=refused,
            expired=expired,
            out_of_domain_requests=self.out_of_domain_requests,
            out_of_domain_reasons=dict(self.out_of_domain_reasons),
            refusal_reasons=dict(self._refusal_reasons),
            above_measured_requests=self.above_measured_requests,
            above_measured_prefill_share=self.above_measured_prefill_share,
            within_slo=within_slo,
            attainment=attainment,
            completed_output_tokens=completed_tokens,
            goodput_output_tokens=goodput_tokens,
            duration_s=duration_s,
            opening_split=self._opening_split,
            role_switches=live_flips,
            split_timeline=tuple(self._split_timeline),
            cache_hits=cache_hits,
            cached_prefix_tokens=cached_prefix_tokens,
            cache_evictions=self.cache.evictions(),
            outcomes=ordered,
        )

    def _schedule_next_from_stream(self) -> None:
        if self._stream_iter is None:
            self._stream_pending = False
            return
        try:
            arrival = next(self._stream_iter)
        except StopIteration:
            self._stream_iter = None
            self._stream_pending = False
            return
        self._stream_pending = True
        req_index = next(self._next_index)
        when_s = max(self.clock.now, arrival.at_s)
        self.loop.at(when_s, self._on_stream_arrival, req_index, arrival)

    def _on_stream_arrival(self, req_index: int, arrival: TraceArrival) -> None:
        self._schedule_next_from_stream()
        self._handle_arrival(req_index, arrival)

    @staticmethod
    def _wrap_cached_profile(prof: Profile, iid: str) -> Profile:
        from dataclasses import fields as dc_fields

        values = {f.name: getattr(prof, f.name) for f in dc_fields(Profile)}
        values["iid"] = iid
        return _CachedProfile(**values)

    def _build_profiles(
        self,
        raw: Profile | Mapping[str, Profile],
        engine_iids: tuple[str, ...],
    ) -> dict[str, Profile]:
        if isinstance(raw, Profile):
            return {iid: self._wrap_cached_profile(raw, iid) for iid in engine_iids}
        built: dict[str, Profile] = {}
        for iid in engine_iids:
            prof = raw.get(iid)
            if prof is None:
                raise ValueError(f"missing profile for engine {iid!r}")
            built[iid] = self._wrap_cached_profile(prof, iid)
        return built

    @staticmethod
    def _resolve_kv_capacity(profile: Profile) -> int:
        for candidate in (profile.kv_capacity_tokens, profile.decode_max_kv_tokens):
            if candidate is not None and candidate > 0:
                return candidate
        raise ValueError(
            f"profile {profile.iid!r} lacks kv_capacity_tokens and decode_max_kv_tokens"
        )

    def _initial_role(self, index: int) -> Role:
        if self.config.mode == "aggregated":
            return Role.PREFILL
        if self.config.mode == "fixed":
            fixed = self.config.fixed_prefill or 1
            return Role.PREFILL if index < fixed else Role.DECODE
        return Role.PREFILL if index < self.config.min_prefill else Role.DECODE

    def _role_bounds(self, engine_iids: tuple[str, ...]) -> tuple[int, int, frozenset[str]]:
        fixed_pins = (
            frozenset(engine_iids) if self.role_switcher.model is RoleModel.FIXED else frozenset()
        )
        if self.config.mode == "aggregated":
            return (self.config.num_engines, 1, frozenset(engine_iids))
        if self.config.mode == "fixed":
            prefill_n = self.config.fixed_prefill or 1
            return (prefill_n, self.config.num_engines - prefill_n, fixed_pins)
        min_p = max(1, min(self.config.min_prefill, self.config.num_engines - 1))
        min_d = max(1, min(self.config.min_decode, self.config.num_engines - min_p))
        return (min_p, min_d, fixed_pins)

    def _has_active_work(self) -> bool:
        if self._stream_pending or self._active_requests > 0 or self._switching_count > 0:
            return True
        if len(self.admission_queue) > 0:
            return True
        return any(len(q) > 0 for q in self._phase_queues.values())

    def _ensure_monitor(self) -> None:
        if self._monitor_handle is not None and not self._monitor_handle.cancelled:
            return
        if not self._has_active_work():
            return
        self._monitor_handle = self.loop.after(
            self.config.monitor_interval_s,
            self._on_monitor_tick,
        )

    def _arm_urgent_control(self) -> None:
        if self.config.mode != "adaptive":
            return
        if self._urgent_handle is not None and not self._urgent_handle.cancelled:
            return
        self._urgent_handle = self.loop.after(0.0, self._on_urgent_control)

    def _on_urgent_control(self) -> None:
        self._urgent_handle = None
        if self.config.mode != "adaptive":
            return
        self._sync_all_cohorts(materialize=True)
        self._run_controller(urgent=True, scheduled=False)
        self._rearm_urgent_if_pending()
        self._notify_queues()

    def _on_monitor_tick(self) -> None:
        self._monitor_handle = None
        now = self.clock.now
        self._sync_all_cohorts(materialize=True)
        urgent = self.controller.prefill_risk_pending or self.controller.decode_risk_pending
        if self._urgent_handle is not None:
            self.loop.cancel(self._urgent_handle)
            self._urgent_handle = None
        self._run_controller(urgent=urgent, scheduled=True)
        self.scheduler.health_pass()
        self.scheduler.roles.settle_drains()
        self.monitor.roll_interval()
        self._refresh_idle_stale_consumers()
        self.scheduler.refresh_floor_state()
        self._record_split_sample(now)
        self._rearm_urgent_if_pending()
        self._notify_queues()
        if self._has_active_work():
            self._monitor_handle = self.loop.after(
                self.config.monitor_interval_s,
                self._on_monitor_tick,
            )

    def _run_controller(self, *, urgent: bool, scheduled: bool) -> Instance | None:
        if self.config.mode != "adaptive":
            return None
        below_floor = self.scheduler.roles.below_decode_floor()
        moved: Instance | None = None
        if below_floor:
            moved = self.scheduler.roles.restore_decode_floor()
        if moved is not None:
            self.controller.safety.note_risk_event("p_to_d_recovery")
        if scheduled:
            self.controller.sample()
        if not below_floor:
            moved = self.controller.step(urgent=urgent, scheduled=scheduled)
        return moved

    def _rearm_urgent_if_pending(self) -> None:
        pending = self.controller.prefill_risk_pending or self.controller.decode_risk_pending
        if pending and not self.scheduler.roles.below_decode_floor():
            self._arm_urgent_control()

    def _record_split_sample(self, now: float) -> None:
        if self.config.mode == "aggregated":
            prefill_n, decode_n = self.config.num_engines, 0
        else:
            prefill_n = len(self.monitor.pool(Role.PREFILL))
            decode_n = len(self.monitor.pool(Role.DECODE))
        active_prefill = sum(rt.active_prefills for rt in self._runtimes.values())
        active_decode = sum(rt.held_decode_seats for rt in self._runtimes.values())
        self._split_timeline.append(
            SplitSample(
                at_s=now,
                prefill_engines=prefill_n,
                decode_engines=decode_n,
                prefill_load=self.scheduler.pool_load(Role.PREFILL),
                decode_load=self.scheduler.pool_load(Role.DECODE),
                active_prefill=active_prefill,
                active_decode=active_decode,
                cache_evictions=self.cache.evictions(),
            )
        )

    def _on_engine_flip(self, inst: Instance, role: Role) -> None:
        self._consumer_received[inst.iid] = {}
        if role is Role.PREFILL:
            self._producer_generations[inst.iid] = self._producer_generations.get(inst.iid, 0) + 1
        delay_s = self.config.role_switch_delay_s
        if delay_s <= 0.0:
            self._notify_queues()
            return
        self.scheduler.availability.switching.add(inst.iid)
        self._switching_count += 1
        self.scheduler.refresh_floor_state()

        def finish_switch() -> None:
            self._switching_count = max(0, self._switching_count - 1)
            self.scheduler.availability.switching.discard(inst.iid)
            self.scheduler.refresh_floor_state()
            self._notify_queues()

        self.loop.after(delay_s, finish_switch)

    def _stale_handoff(self, producer: str, consumer: str) -> bool:
        if not self.role_switcher.engine_held:
            return False
        received = self._consumer_received.get(consumer)
        generation = self._producer_generations.get(producer, 0)
        return received is None or received.get(producer, generation) != generation

    def _note_handoff(self, producer: str, consumer: str) -> None:
        if not self.role_switcher.engine_held:
            return
        if not self._stale_handoff(producer, consumer):
            self._consumer_received.setdefault(consumer, {})[producer] = (
                self._producer_generations.get(producer, 0)
            )

    def _refresh_idle_stale_consumers(self) -> None:
        if not self.role_switcher.engine_held:
            return
        producers = [
            inst.iid for inst in self.scheduler.live_instances() if inst.role is Role.PREFILL
        ]
        for inst in self.scheduler.live_instances():
            if inst.role is not Role.DECODE or inst.prefill or inst.decode:
                continue
            if any(self._stale_handoff(p, inst.iid) for p in producers):
                self._consumer_received[inst.iid] = {}

    def _recheck_cache_evidence(self, request: Request, fresh_s: float = 0.0) -> None:
        now = self.clock.now
        if request.cache_checked_at is not None and 0.0 <= now - request.cache_checked_at < fresh_s:
            return
        hashes = self._request_hashes.get(request.rid)
        if not hashes:
            return
        before = dict(request.cached_tokens)
        self.cache.update_request(request, hashes)
        request.cache_checked_at = now
        if request.cached_tokens != before:
            if isinstance(self.scheduler, _SimScheduler):
                self.scheduler.invalidate_prefill()
            self.controller.demand.reprice_arrival(request)

    def _notify_queues(self) -> None:
        for queue in self._phase_queues.values():
            if queue._sim_waiters:
                queue.notify()
        if self.admission_queue._sim_waiters:
            self.admission_queue.notify()
        if not self._has_active_work() and self._monitor_handle is not None:
            self.loop.cancel(self._monitor_handle)
            self._monitor_handle = None

    def _record_input_length(self, input_len: int) -> None:
        now = self.clock.now
        self._input_lengths.append((now, input_len))
        self._input_lengths_sum += input_len
        cutoff = now - self.config.reactive_window_s
        while self._input_lengths and self._input_lengths[0][0] < cutoff:
            self._input_lengths_sum -= self._input_lengths.popleft()[1]

    def _mean_input_length(self) -> float | None:
        cutoff = self.clock.now - self.config.reactive_window_s
        while self._input_lengths and self._input_lengths[0][0] < cutoff:
            self._input_lengths_sum -= self._input_lengths.popleft()[1]
        return self._input_lengths_sum / len(self._input_lengths) if self._input_lengths else None

    def _decode_seats(self, iid: str) -> int:
        profile = self.profiles.get(iid)
        limits = [
            limit
            for limit in (
                self._max_num_seqs.get(iid),
                profile.decode_max_requests if profile is not None else None,
            )
            if limit is not None and limit > 0
        ]
        return min(limits) if limits else 0

    def _decode_seat_map(self) -> dict[str, int]:
        return self._decode_seat_limits

    def _prefill_seats(self, iid: str) -> int:
        profile = self.profiles.get(iid)
        mean = self._mean_input_length()
        if profile is None or mean is None:
            return 0
        correction = self.monitor.prefill_correction(iid)
        length = max(1, round(mean))
        seconds = profile.prefill_time(length) * correction
        if seconds <= 0.0:
            return 0
        ttft_s = self.config.slo.ttft_s
        seats = max(1, math.floor(ttft_s / seconds))
        if profile.ttft_queue_c is None:
            return seats
        step = batched_prefill_seconds(profile, length) * correction
        if step <= 0.0:
            return seats
        return min(seats, max(1, 1 + math.floor((ttft_s - seconds) / step)))

    def _fast_decode_admits(
        self,
        request: Request,
        stale: Collection[str],
    ) -> DecodeCheck | None:
        if stale or self.scheduler.builds is not None:
            return None
        engines = self.scheduler.live_instances(Role.DECODE)
        if not engines:
            return DecodeCheck(None, 0.0)
        slots = 0
        tokens = 0.0
        resident_count = 0
        for inst in engines:
            rt = self._runtimes[inst.iid]
            max_req = rt.profile.decode_max_requests
            if max_req is None:
                return DecodeCheck(None, 0.0)
            seq_lim = self._max_num_seqs.get(inst.iid, 0)
            dec_len = len(inst.decode)
            if seq_lim > 0 and dec_len > seq_lim:
                return None
            seat = self._decode_seat_limits[inst.iid]
            limit = min(max_req, seat) if seat > 0 else max_req
            slots += limit
            tok_lim = rt.profile.decode_token_limit
            tokens += math.inf if tok_lim is None else tok_lim
            resident_count += dec_len
        prefill_count = sum(len(inst.prefill) for inst in self.monitor.instances.values())
        total_reqs = resident_count + prefill_count + len(self.monitor.waiting) + 1
        if total_reqs > slots:
            return None
        max_out = max(self._max_seen_output, request.wanted_len)
        if self._active_input_sum + total_reqs * max_out > tokens:
            return None
        probation = self.scheduler.health.probation_set() if self.scheduler.health else None
        tpot_slo = self.slo.tpot_s
        req_len = request.length
        for inst in engines:
            rt = self._runtimes[inst.iid]
            unsynced = rt.scheduled_steps * len(rt.active_streams)
            corr = self.monitor.decode_correction(inst.iid)
            headroom = rt.profile.max_tokens(tpot_slo / corr, len(inst.decode) + 1)
            pen_tok = (
                self.scheduler.health.penalty_s / tpot_slo
                if self.scheduler.health is not None
                and probation is not None
                and inst.iid in probation
                else 0.0
            )
            if float(inst.decode_tokens() + unsynced + req_len) + pen_tok <= headroom:
                return DecodeCheck(None, 0.0)
        return None

    def _slot_wait_s(self, request: Request, ready_s: float) -> float:
        prefill = request.prefill_instance
        stale = (
            frozenset()
            if prefill is None or self.scheduler.stale_handoff is None
            else self.scheduler.stale_decode_engines(replace(request, phase=Phase.DECODE))
        )
        fast = self._fast_decode_admits(request, stale)
        if fast is not None:
            return 0.0
        self._sync_all_cohorts(materialize=True)
        return decode_check(
            self.scheduler,
            request,
            ready_s=ready_s,
            seats=self._decode_seat_map(),
            expected_output=self.controller.demand.output_estimator(),
            post_seat_s=ready_s if self.kv_handoff.concurrent else 0.0,
            exclude=stale,
        ).slot_wait_s

    def _domain_violation(self, input_tokens: int, output_tokens: int) -> str | None:
        for rt in self._runtimes.values():
            reason = request_domain_violation(rt.profile, input_tokens, output_tokens)
            if reason is not None:
                return reason
        return None

    def _handle_arrival(self, req_index: int, arrival: TraceArrival) -> None:
        now = self.clock.now
        self._offered += 1
        if self._first_arrival_s is None:
            self._first_arrival_s = now
        req_id = arrival.request_id or f"sim-{req_index}"

        violation = self._domain_violation(arrival.input_tokens, arrival.output_tokens)
        if violation is not None:
            self.out_of_domain_requests += 1
            self.out_of_domain_reasons[violation] += 1
            self._last_finish_s = max(self._last_finish_s, now)
            self._outcomes[req_index] = RequestOutcome(
                index=req_index,
                request_id=req_id,
                phase=arrival.phase,
                session_id=arrival.session_id,
                arrived_at_s=now,
                finished_at_s=now,
                input_tokens=arrival.input_tokens,
                output_tokens=0,
                target_output_tokens=arrival.output_tokens,
                cached_tokens=0,
                status_code=None,
                terminal="out_of_domain",
                reason=violation,
                ttft_s=None,
                prefill_ttft_s=None,
                tpot_s=None,
                router_tpot_s=None,
                ttft_ok=False,
                tpot_ok=False,
                within_slo=False,
                prefill_iid=None,
                decode_iid=None,
                queue_wait_s=0.0,
            )
            return

        single = self._is_single_leg(arrival.output_tokens)
        req = Request(
            rid=req_id,
            input_len=arrival.input_tokens,
            wanted_len=arrival.output_tokens,
            arrived_at=now,
            single_leg=single,
        )
        if arrival.hash_ids:
            self._request_hashes[req_id] = arrival.hash_ids
            self.cache.update_request(req, arrival.hash_ids)
            req.cache_checked_at = now
        self._record_input_length(req.input_len)

        if self.config.mode == "adaptive":
            obs = self.controller.saw_arrival(req.input_len, wanted_len=req.wanted_len, at=now)
            if req.cached_tokens:
                req.demand_arrival = self.controller.demand.resize_arrival(
                    obs,
                    req.input_len,
                    req.wanted_len,
                    at=now,
                    cached_tokens=req.cached_tokens,
                )
            else:
                req.demand_arrival = obs[0]

        ctx = _ReqContext(
            index=req_index,
            arrival=arrival,
            request=req,
            deadline_s=now + self.config.request_timeout_s,
            admission_began_s=now,
        )
        self._active_requests += 1
        self._active_input_sum += req.input_len
        if arrival.output_tokens > self._max_seen_output:
            self._max_seen_output = arrival.output_tokens
        self._ensure_monitor()

        if self.config.admission == "none":
            ctx.admitted = True
            self._inflight += 1
            self._begin_placement(ctx)
            return

        if self.config.mode == "adaptive" and not self._idle_prefill_covers(req):
            self.monitor.waiting[req.rid] = req
            if self.controller.note_prefill_risk(req, at=now):
                self._arm_urgent_control()
            self.monitor.waiting.pop(req.rid, None)

        if (
            self.config.queue_capacity == 0
            and not self.admission_queue._sim_waiters
            and now < ctx.deadline_s
            and self._inflight < self.config.max_concurrent
        ):
            ctx.admitted = True
            self._inflight += 1
            self._begin_placement(ctx)
            return

        self.monitor.waiting[req.rid] = req

        def reserve() -> bool | None:
            if self._inflight >= self.config.max_concurrent:
                return None
            ctx.admitted = True
            self._inflight += 1
            return True

        def on_granted(_: bool) -> None:
            self.monitor.waiting.pop(req.rid, None)
            ctx.queue_wait_s += self.clock.now - ctx.admission_began_s
            self._begin_placement(ctx)

        def on_error(exc: Exception) -> None:
            self.monitor.waiting.pop(req.rid, None)
            ctx.queue_wait_s += self.clock.now - ctx.admission_began_s
            self._fail_admission_or_queue(ctx, exc)

        self.admission_queue.submit(
            reserve,
            deadline=ctx.deadline_s,
            wait_s=self.config.queue_timeout_s,
            check=lambda: self._price_waiting(ctx),
            on_granted=on_granted,
            on_error=on_error,
        )

    def _is_single_leg(self, output_tokens: int) -> bool:
        if self.config.mode == "aggregated":
            return True
        return (
            0 < output_tokens < self.kv_handoff.min_output_tokens
            and not self.kv_handoff.concurrent
            and not self.kv_handoff.staged
        )

    def _price_admission(
        self, ctx: _ReqContext, prefill_inst: Instance
    ) -> tuple[float, float | None]:
        req = ctx.request
        placement = self.scheduler.prefill_admission_price(req, prefill_inst)
        profile = self.profiles.get(prefill_inst.iid)
        lends = self.scheduler.prefill_on_decode and prefill_inst.role is Role.DECODE
        correction = self.monitor.prefill_correction(prefill_inst.iid)
        own = (
            None
            if profile is None
            else correction
            * (profile.prefill_time(req.input_len) if lends else prefill_seconds(profile, req))
        )
        waits = self.scheduler.lent_waits()
        finite = math.isfinite(placement)
        price = (
            self.scheduler.first_token_s(req, prefill_inst, placement, waits)
            if finite
            else math.inf
        )
        return price, own

    def _ttft_refusal_cause(self, req: Request, priced_s: float) -> str:
        if math.isinf(priced_s):
            return "aggregate_unpriced"
        budget = self.scheduler.slo.ttft_s * (1.0 + self.config.admission_margin)
        floor_s = self.scheduler.cheapest_own_prefill(req)
        return "prompt" if floor_s is not None and floor_s > budget else "queue"

    def _check_ttft(self, req: Request, priced_s: float) -> None:
        if not self.scheduler.meets_slo(
            req, (0.0, priced_s), ttft_margin=self.config.admission_margin
        ):
            raise PlacementRefused(priced_s, cause=self._ttft_refusal_cause(req, priced_s))

    def _idle_prefill_covers(self, req: Request) -> bool:
        if self.monitor.waiting:
            return False
        probation = self.scheduler.health.probation_set() if self.scheduler.health else ()
        handoff_s = 0.0 if req.single_leg else self.scheduler.handoff_s()
        limit_s = self.slo.ttft_s
        prev_phase = req.phase
        req.phase = Phase.PREFILL
        try:
            for inst in self.scheduler.live_instances(Role.PREFILL):
                if inst.iid in probation:
                    continue
                if (
                    self.scheduler.cost(req, inst, warm=True, probation=probation)[1] + handoff_s
                    < limit_s
                ):
                    return True
        finally:
            req.phase = prev_phase
        return False

    def _decode_slot_check(
        self,
        ctx: _ReqContext,
        prefill_inst: Instance,
        priced_s: float,
        own_prefill_s: float | None,
    ) -> DecodeCheck:
        req = ctx.request
        stale = (
            frozenset()
            if self.scheduler.stale_handoff is None
            else self.scheduler.stale_decode_engines(
                replace(req, phase=Phase.DECODE, prefill_instance=prefill_inst.iid)
            )
        )
        fast = self._fast_decode_admits(req, stale)
        if fast is not None:
            ctx.decode_seat_at_s = None
            return fast
        self._sync_all_cohorts(materialize=True)
        headroom = self.scheduler.slot_headroom.seconds(_SLOT_HEADROOM_SHARE * self.slo.ttft_s)
        ready_s = self.scheduler.prefill_ready_s(req, prefill_inst)
        check = decode_check(
            self.scheduler,
            req,
            ready_s=ready_s,
            ttft_s=priced_s,
            ttft_margin=self.config.admission_margin,
            seats=self._decode_seat_map(),
            expected_output=self.controller.demand.output_estimator(),
            post_seat_s=(
                own_prefill_s if own_prefill_s is not None and self.kv_handoff.concurrent else 0.0
            ),
            slot_headroom_s=headroom,
            exclude=stale,
        )
        ctx.decode_seat_at_s = None
        if check.slot_wait_s > 0.0:
            deadline = ctx.arrival.at_s + self.config.slo.ttft_s * (
                1.0 + self.config.admission_margin
            )
            seat_at = self.clock.now + ready_s + check.slot_wait_s + headroom
            ctx.decode_seat_at_s = min(seat_at, deadline)
        return check

    def _note_slot_refusal(self, req: Request) -> None:
        self.scheduler.slot_refusals.note(req)
        if self.controller.note_slot_refusal(at=self.clock.now):
            self._arm_urgent_control()

    def _price_waiting(self, ctx: _ReqContext) -> float | None:
        if self.config.admission != "predictive":
            return None
        req = ctx.request
        probation = self.scheduler.health.probation_set() if self.scheduler.health else None
        prev_phase, req.phase = req.phase, Phase.PREFILL
        try:
            stale = self.scheduler.stale_prefill_engines(req)
            live = self.scheduler.live_instances(exclude=stale)
            candidates, borrowed = self.scheduler.prefill_pool(req, live)
            if not candidates:
                switching_live = self.scheduler.live_instances(exclude=stale, switching=True)
                candidates, borrowed = self.scheduler.prefill_pool(
                    req, switching_live, switching=True
                )
            if not candidates:
                return None
            if borrowed:
                prices = {
                    i.iid: self.scheduler.cost(
                        req, i, warm=i.iid not in borrowed, probation=probation
                    )
                    for i in candidates
                }
                placed = self.scheduler.prefill_choice(req, candidates, prices, borrowed)
                if placed is None:
                    return None
                cheapest = placed[0]
                placement_s = self.scheduler.prefill_admission_price(req, cheapest, borrowed)
            else:
                placements = {
                    inst.iid: self.scheduler.prefill_admission_price(req, inst, borrowed)
                    for inst in candidates
                }
                cheapest = min(candidates, key=lambda inst: (placements[inst.iid], inst.iid))
                placement_s = placements[cheapest.iid]
            priced, own = self._price_admission(ctx, cheapest)
            self._check_ttft(req, priced)
            wait_s = 0.0
            if not req.single_leg:
                check = self._decode_slot_check(ctx, cheapest, priced, own)
                if check.refusal is not None:
                    if check.refusal == "slot_wait":
                        self._note_slot_refusal(req)
                    raise PlacementRefused(priced, cause=check.refusal)
                headroom = (
                    self.scheduler.slot_headroom.seconds(
                        _SLOT_HEADROOM_SHARE * self.config.slo.ttft_s
                    )
                    if check.slot_wait_s > 0.0
                    else 0.0
                )
                wait_s = check.slot_wait_s + headroom
        finally:
            req.phase = prev_phase
        budget = self.config.slo.ttft_s * (1.0 + self.config.admission_margin)
        return ctx.arrival.at_s + budget - placement_s - wait_s

    def _begin_placement(self, ctx: _ReqContext) -> None:
        req = ctx.request
        req.phase = Phase.PREFILL

        def claim_prefill(prefill_inst: Instance) -> None:
            priced, own = self._price_admission(ctx, prefill_inst)
            if self.config.admission == "predictive":
                self._check_ttft(req, priced)
                if not req.single_leg:
                    check = self._decode_slot_check(ctx, prefill_inst, priced, own)
                    if check.refusal is not None:
                        if check.refusal == "slot_wait":
                            self._note_slot_refusal(req)
                        raise PlacementRefused(priced, cause=check.refusal)
                    ctx.slot_wait_first_s = (
                        priced + check.slot_wait_s if check.slot_wait_s > 0.0 else None
                    )
            self.monitor.dispatched(prefill_inst.iid, req)
            ctx.prefill_iid = prefill_inst.iid

        self._place_phase(
            ctx,
            phase=Phase.PREFILL,
            claim=claim_prefill,
            on_placed=lambda inst: self._on_prefill_placed(ctx, inst),
        )

    def _place_phase(
        self,
        ctx: _ReqContext,
        *,
        phase: Phase,
        claim: Callable[[Instance], None],
        on_placed: Callable[[Instance], None],
    ) -> None:
        req = ctx.request
        req.phase = phase
        if phase is Phase.DECODE:
            self._sync_all_cohorts(materialize=False)
        if self.config.queue_capacity > 0:
            wait_began = self.clock.now
            wait_limit = (
                max(0.0, self.config.queue_timeout_s - ctx.queue_wait_s)
                if phase is Phase.PREFILL
                else None
            )

            def reserve() -> Instance | None:
                req.phase = phase
                if phase is Phase.DECODE:
                    self._sync_all_cohorts(materialize=True)
                live = self.scheduler.live_instances()
                if not live:
                    return None
                role = Role.PREFILL if phase is Phase.PREFILL else Role.DECODE
                base = self.scheduler.stale_prefill_engines(
                    req
                ) | self.scheduler.stale_decode_engines(req)
                seat_fn = self._prefill_seats if phase is Phase.PREFILL else self._decode_seats
                full = {
                    inst.iid
                    for inst in self.scheduler.role_pool(role, live)
                    if (lim := seat_fn(inst.iid)) > 0
                    and len(inst.prefill if phase is Phase.PREFILL else inst.decode) >= lim
                }
                unusable = base | self.scheduler.decode_exclusion(req, base | full)

                def seated(pool: list[Instance]) -> set[str]:
                    return {
                        inst.iid
                        for inst in pool
                        if (lim := seat_fn(inst.iid)) <= 0
                        or len(inst.prefill if phase is Phase.PREFILL else inst.decode) < lim
                    } - unusable

                if phase is Phase.PREFILL and self.scheduler.prefill_on_decode:
                    self.scheduler.recheck_evidence(req, 0.0)
                    pool = self.scheduler.prefill_pool(req, live)[0]
                    cands = seated(pool)
                    if not cands:
                        return None
                    usable = {inst.iid for inst in pool} - unusable
                    placed = self.scheduler.place(
                        req,
                        exclude=set(self.monitor.instances) - usable,
                        seated=cands,
                    )
                    if placed is None:
                        return None
                    claim(placed)
                    return placed
                pool = (
                    self.scheduler.prefill_pool(req, live)[0]
                    if phase is Phase.PREFILL
                    else self.scheduler.role_pool(role, live)
                )
                cands = seated(pool)
                if not cands:
                    return None
                chosen = self.scheduler.schedule(req, exclude=set(self.monitor.instances) - cands)
                claim(chosen)
                return chosen

            def on_granted(inst: Instance) -> None:
                self.monitor.waiting.pop(req.rid, None)
                ctx.queue_wait_s += self.clock.now - wait_began
                on_placed(inst)

            def on_error(exc: Exception) -> None:
                self.monitor.waiting.pop(req.rid, None)
                ctx.queue_wait_s += self.clock.now - wait_began
                self._fail_admission_or_queue(ctx, exc)

            self.monitor.waiting[req.rid] = req
            self._phase_queues[phase].submit(
                reserve,
                deadline=ctx.deadline_s,
                wait_s=wait_limit,
                check=(lambda: self._price_waiting(ctx)) if phase is Phase.PREFILL else None,
                on_granted=on_granted,
                on_error=on_error,
            )
            return

        exclude: set[str] = set()
        if phase is Phase.DECODE:
            exclude |= self.scheduler.stale_decode_engines(req, exclude)
            exclude |= self._seated_decode_engines(req, exclude)
        try:
            chosen = self.scheduler.schedule(req, exclude=exclude)
            claim(chosen)
        except Exception as exc:
            self._fail_admission_or_queue(ctx, exc)
            return
        on_placed(chosen)

    def _seated_decode_engines(self, request: Request, exclude: set[str]) -> set[str]:
        pool = self.scheduler.live_instances(Role.DECODE, exclude=exclude)
        if self.config.admission != "predictive":
            seats = {inst.iid: self._max_num_seqs.get(inst.iid, 0) for inst in pool}
        else:
            seats = {inst.iid: self._decode_seats(inst.iid) for inst in pool}
        full = {
            inst.iid for inst in pool if seats[inst.iid] and len(inst.decode) >= seats[inst.iid]
        }
        if len(full) < len(pool) or not pool:
            return full
        occupancy = decode_occupancy(
            self.scheduler,
            request.input_len,
            seats=seats,
            expected_output=self.controller.demand.output_estimator(),
            queue_unattested=True,
        )
        if occupancy is None:
            return set()

        def frees(inst: Instance) -> tuple[float, int]:
            ends = sorted(end for (iid, _), end in occupancy.ends.items() if iid == inst.iid)
            behind = len(inst.decode) - seats[inst.iid]
            return ends[behind] if behind < len(ends) else math.inf, behind

        first = min(pool, key=lambda inst: (*frees(inst), inst.iid))
        return full - {first.iid}

    def _on_prefill_placed(self, ctx: _ReqContext, prefill_inst: Instance) -> None:
        req = ctx.request
        if req.single_leg:
            ctx.decode_iid = prefill_inst.iid
            if self.config.mode == "aggregated":
                rt = self._runtimes[prefill_inst.iid]
                if self._can_take_decode_seat(rt, req.input_len + 1):
                    ctx.decode_seated = True
                    self._start_prefill_execution(ctx, prefill_inst.iid)
                else:
                    rt.waiting_seats.append(ctx)
            else:
                ctx.decode_seated = True
                self._start_prefill_execution(ctx, prefill_inst.iid)
            return

        if self.kv_handoff.concurrent:

            def claim_decode(decode_inst: Instance) -> None:
                self.monitor.dispatched(decode_inst.iid, req)
                ctx.decode_iid = decode_inst.iid

            self._place_phase(
                ctx,
                phase=Phase.DECODE,
                claim=claim_decode,
                on_placed=lambda decode_inst: self._on_concurrent_decode_placed(
                    ctx, prefill_inst, decode_inst
                ),
            )
            return

        self._start_prefill_execution(ctx, prefill_inst.iid)

    def _on_concurrent_decode_placed(
        self,
        ctx: _ReqContext,
        prefill_inst: Instance,
        decode_inst: Instance,
    ) -> None:
        self._note_handoff(prefill_inst.iid, decode_inst.iid)
        decode_rt = self._runtimes[decode_inst.iid]
        if self._can_take_decode_seat(decode_rt, ctx.request.input_len + 1):
            ctx.decode_seated = True
            decode_rt.handoffs_inflight += 1
            self._arm_leg_started(ctx, decode_inst.iid)
            self._start_prefill_execution(ctx, prefill_inst.iid)
        else:
            decode_rt.waiting_seats.append(ctx)

    def _start_prefill_execution(self, ctx: _ReqContext, prefill_iid: str) -> None:
        if ctx.finished or ctx.prefill_started:
            return
        now = self.clock.now
        if now >= ctx.deadline_s:
            self._expire_request(ctx)
            return
        ctx.prefill_started = True
        req = ctx.request
        rt = self._runtimes[prefill_iid]
        hashes = self._request_hashes.get(req.rid, ())
        warm = not req.borrowed
        matched = self.cache.acquire(prefill_iid, req.rid, hashes, req.input_len)
        ctx.prefill_cache_held = True
        if warm and matched > 0:
            req.cached_tokens[prefill_iid] = matched
        elif prefill_iid in req.cached_tokens and not warm:
            pass
        else:
            req.cached_tokens.pop(prefill_iid, None)
        ctx.placed_cached_tokens = matched if warm else 0
        if isinstance(self.scheduler, _SimScheduler):
            self.scheduler.invalidate_prefill(prefill_iid, req)

        self.monitor.prefill_sent(prefill_iid, req.rid)

        profile = rt.profile
        solo_s, batched_s, own_c, q_s = self._physical_prefill_terms(
            profile, req.input_len, matched if warm else 0
        )
        if (
            rt.active_streams
            and self.config.mode == "adaptive"
            and self.monitor.instances[prefill_iid].role is Role.PREFILL
            and profile.decode_prefill_slowdown is None
        ):
            share = min(0.75, len(rt.active_streams) / max(1, rt.max_num_seqs))
            stretch = 1.0 / (1.0 - share)
            solo_s *= stretch
            batched_s *= stretch
            own_c *= stretch
            q_s *= stretch

        prev_busy = rt.prefill_busy_until
        if prev_busy <= now:
            rt.prefill_batch_constant = own_c
            end_s = now + solo_s
            added_stall_s = solo_s
        else:
            if profile.ttft_queue_c is not None:
                extra_c = max(0.0, own_c - rt.prefill_batch_constant)
                rt.prefill_batch_constant = max(rt.prefill_batch_constant, own_c)
                marginal_s = batched_s + q_s + extra_c
            else:
                marginal_s = solo_s
            end_s = max(now + solo_s, prev_busy + marginal_s)
            added_stall_s = max(0.0, end_s - prev_busy)

        rt.prefill_busy_until = end_s
        rt.active_prefills += 1
        self._apply_prefill_slowdown(rt, now, end_s, added_stall_s)
        served_s = max(0.0, end_s - now)
        ingress_s = 0.5 * self.slo.router_overhead_s
        self.loop.at(end_s + ingress_s, self._on_prefill_complete, ctx, prefill_iid, served_s)

    @staticmethod
    def _physical_prefill_terms(
        profile: Profile,
        input_len: int,
        matched: int,
    ) -> tuple[float, float, float, float]:
        cold_s = profile.prefill_time(input_len)
        warm_s: float | None = None
        if 0 < matched < input_len:
            suffix_len = input_len - matched
            warm_s = profile.cached_prefill_time(matched, suffix_len)
            if (
                warm_s is None
                and profile.cached_ttft_a is not None
                and profile.cached_ttft_b is not None
                and profile.cached_ttft_c is not None
                and profile.cached_ttft_d is not None
            ):
                att, suf_f, _, pre_f = cached_features(float(matched), float(suffix_len))
                raw = max(
                    0.0,
                    profile.cached_ttft_a * att
                    + profile.cached_ttft_b * suf_f
                    + profile.cached_ttft_d * pre_f
                    + profile.cached_ttft_c
                    + split_step(suffix_len, profile.ttft_split, profile.ttft_block_tokens),
                )
                warm_s = min(cold_s, raw)
        if warm_s is not None and profile.cached_ttft_c is not None:
            solo_s = warm_s
            own_c = min(warm_s, profile.cached_ttft_c)
            batched_s = max(0.0, warm_s - profile.cached_ttft_c)
            uncached = input_len - matched
        else:
            solo_s = cold_s
            own_c = min(cold_s, profile.ttft_c)
            batched_s = max(0.0, cold_s - profile.ttft_c)
            uncached = input_len
        q_s = (
            profile.ttft_queue_c + (profile.ttft_queue_b or 0.0) * uncached
            if profile.ttft_queue_c is not None
            else 0.0
        )
        return (solo_s, batched_s, own_c, q_s)

    def _apply_prefill_slowdown(
        self,
        rt: _EngineRuntime,
        now: float,
        prefill_end_s: float,
        added_stall_s: float,
    ) -> None:
        slowdown = rt.profile.decode_prefill_slowdown
        if slowdown is None or slowdown <= 0.0 or added_stall_s <= 0.0:
            return
        if rt.active_streams and rt.profile.decode_prefill_max_share is not None:
            interval = rt.profile.token_interval(
                min(rt.cohort_tokens, rt.kv_limit), len(rt.active_streams)
            )
            cursor = rt.cohort_cursor
            rem_s = (
                sum(max(0, s.finish_cursor - cursor) for s in rt.active_streams.values())
                / len(rt.active_streams)
                * interval
            )
            if (
                rem_s > 0.0
                and prefill_share(added_stall_s, rem_s) > rt.profile.decode_prefill_max_share
            ):
                self.above_measured_prefill_share += 1

        self._sync_cohort(rt, now)
        if slowdown < 1.0:
            rt.slowdown_until = max(rt.slowdown_until, prefill_end_s)
        else:
            base = max(now, rt.slowdown_until)
            rt.slowdown_until = base + slowdown * added_stall_s
        self.loop.cancel(rt.slowdown_handle)
        rt.slowdown_handle = self.loop.at(rt.slowdown_until, self._on_slowdown_end, rt)
        self._schedule_cohort(rt, reschedule=True)

    def _on_slowdown_end(self, rt: _EngineRuntime) -> None:
        rt.slowdown_handle = None
        now = self.clock.now
        self._sync_cohort(rt, now)
        self._schedule_cohort(rt, reschedule=True)

    def _on_prefill_complete(
        self,
        ctx: _ReqContext,
        prefill_iid: str,
        served_s: float,
    ) -> None:
        rt = self._runtimes[prefill_iid]
        rt.active_prefills = max(0, rt.active_prefills - 1)
        if ctx.finished:
            if ctx.prefill_cache_held:
                self.cache.release(prefill_iid, ctx.request.rid)
                ctx.prefill_cache_held = False
            return
        now = self.clock.now
        ctx.prefilled_at_s = now
        self.scheduler.record_answer(prefill_iid, "prefill")
        self.monitor.prefill_served(prefill_iid, ctx.request.rid, served_s, attempt=1)
        self.monitor.first_token(prefill_iid, ctx.request.rid)

        if now >= ctx.deadline_s:
            self._expire_request(ctx)
            return

        req = ctx.request
        if req.single_leg:
            if self.config.mode == "aggregated":
                self.monitor.dispatched(prefill_iid, replace(req, phase=Phase.DECODE))
                inst = self.monitor.instances[prefill_iid]
                inst.decode[req.rid] = req
            ctx.decode_iid = prefill_iid
            ctx.decode_cache_held = ctx.prefill_cache_held
            ctx.prefill_cache_held = False
            self._emit_first_decode_token(ctx, prefill_iid, single_leg=True)
            return

        if self.kv_handoff.concurrent:
            if ctx.decode_iid is None:
                raise RuntimeError("concurrent handoff requires pre-placed decode engine")
            self._start_kv_handoff(ctx, ctx.decode_iid)
            return

        def claim_decode(decode_inst: Instance) -> None:
            self.monitor.dispatched(decode_inst.iid, req)
            ctx.decode_iid = decode_inst.iid

        self._place_phase(
            ctx,
            phase=Phase.DECODE,
            claim=claim_decode,
            on_placed=lambda decode_inst: self._on_sequential_decode_placed(ctx, decode_inst),
        )

    def _on_sequential_decode_placed(self, ctx: _ReqContext, decode_inst: Instance) -> None:
        if ctx.prefill_iid is None:
            raise RuntimeError("sequential decode placement requires prefill engine")
        self._note_handoff(ctx.prefill_iid, decode_inst.iid)
        decode_rt = self._runtimes[decode_inst.iid]
        self._arm_leg_started(ctx, decode_inst.iid)
        if self._can_take_decode_seat(decode_rt, ctx.request.input_len + 1):
            ctx.decode_seated = True
            decode_rt.handoffs_inflight += 1
            self._start_kv_handoff(ctx, decode_inst.iid)
        else:
            decode_rt.waiting_seats.append(ctx)

    def _arm_leg_started(self, ctx: _ReqContext, decode_iid: str) -> None:
        limit = self.config.first_token_timeout_s
        if limit <= 0.0:
            self.monitor.leg_started(decode_iid, ctx.request.rid, None)
            return
        seat_wait_s = (
            0.0
            if self.kv_handoff.concurrent or ctx.decode_seat_at_s is None
            else max(0.0, ctx.decode_seat_at_s - self.clock.now)
        )
        lent_s = self.monitor.lent_prefill_s(decode_iid)
        calibrated = self.kv_handoff.first_token_bound(limit + lent_s)
        total_limit = self.kv_handoff.first_token_bound(limit + lent_s + seat_wait_s)
        self.monitor.leg_started(
            decode_iid,
            ctx.request.rid,
            total_limit,
            calibrated_s=calibrated if calibrated and seat_wait_s > 0.0 else None,
        )

    def _can_take_decode_seat(self, rt: _EngineRuntime, initial_tokens: int) -> bool:
        if rt.held_decode_seats >= rt.max_num_seqs:
            return False
        if rt.held_decode_seats == 0:
            return True
        pending_tokens = sum(c.request.input_len + 1 for c in rt.pending_joins)
        return rt.cohort_tokens + pending_tokens + initial_tokens <= rt.kv_limit

    def _start_kv_handoff(self, ctx: _ReqContext, decode_iid: str) -> None:
        if ctx.finished:
            return
        now = self.clock.now
        if now >= ctx.deadline_s:
            self._expire_request(ctx)
            return
        cross_engine = ctx.prefill_iid != decode_iid
        handoff_s = self.config.handoff_seconds(ctx.request.input_len) if cross_engine else 0.0
        if handoff_s <= 0.0:
            self._on_handoff_complete(ctx, decode_iid)
        else:
            self.loop.after(handoff_s, self._on_handoff_complete, ctx, decode_iid)

    def _on_handoff_complete(self, ctx: _ReqContext, decode_iid: str) -> None:
        rt = self._runtimes[decode_iid]
        rt.handoffs_inflight = max(0, rt.handoffs_inflight - 1)
        if ctx.prefill_cache_held and ctx.prefill_iid is not None:
            self.cache.release(ctx.prefill_iid, ctx.request.rid)
            ctx.prefill_cache_held = False
        if ctx.finished:
            self._promote_waiting_seats(rt)
            return
        if self.clock.now >= ctx.deadline_s:
            self._expire_request(ctx)
            self._promote_waiting_seats(rt)
            return
        hashes = self._request_hashes.get(ctx.request.rid, ())
        self.cache.acquire(decode_iid, ctx.request.rid, hashes, ctx.request.input_len + 1)
        ctx.decode_cache_held = True
        self._emit_first_decode_token(ctx, decode_iid, single_leg=False)

    def _emit_first_decode_token(
        self,
        ctx: _ReqContext,
        decode_iid: str,
        *,
        single_leg: bool,
    ) -> None:
        now = self.clock.now
        ctx.first_token_at_s = now
        if ctx.slot_wait_first_s is not None:
            self.scheduler.slot_headroom.note(now - ctx.arrival.at_s - ctx.slot_wait_first_s)
            ctx.slot_wait_first_s = None

        if single_leg and self.config.mode != "aggregated":
            ctx.request.output_len = 1
        else:
            self.monitor.output_token(decode_iid, ctx.request.rid)
            if single_leg and self.config.mode == "aggregated":
                self.cache.update_request_tokens(
                    decode_iid, ctx.request.rid, ctx.request.input_len + 1
                )

        remaining = ctx.arrival.output_tokens - 1
        if remaining <= 0:
            self._complete_request(ctx, decode_iid, single_leg=single_leg)
            return

        rt = self._runtimes[decode_iid]
        self._sync_cohort(rt, now)
        if not rt.active_streams or rt.step_progress_s == 0.0:
            self._admit_into_cohort(rt, ctx, remaining, now)
            self._schedule_cohort(rt, reschedule=True)
        else:
            rt.pending_joins.append(ctx)
            if rt.scheduled_steps != 1 or rt.cohort_handle is None:
                self._schedule_cohort(rt, reschedule=True)

    def _admit_into_cohort(
        self,
        rt: _EngineRuntime,
        ctx: _ReqContext,
        remaining: int,
        now: float,
    ) -> None:
        if not rt.active_streams:
            rt.cohort_synced_at = now
            rt.batch_wall_start_s = now
            rt.step_progress_s = 0.0
            rt.cohort_cursor = 0
            rt.finish_heap.clear()
        rid = ctx.request.rid
        finish_cursor = rt.cohort_cursor + remaining
        rt.active_streams[rid] = _ActiveStream(
            ctx=ctx,
            join_cursor=rt.cohort_cursor,
            finish_cursor=finish_cursor,
            base_output_len=ctx.request.output_len,
        )
        heapq.heappush(rt.finish_heap, (finish_cursor, rid))
        rt.cohort_tokens += ctx.request.length

    def _materialize_cohort(self, rt: _EngineRuntime) -> None:
        if not rt.active_streams:
            return
        cursor = rt.cohort_cursor
        last_at = rt.last_cohort_token_at
        last_tokens = self.monitor._last_token
        for rid, stream in rt.active_streams.items():
            delta = cursor - stream.join_cursor
            if delta > 0:
                stream.ctx.request.output_len = stream.base_output_len + delta
                stream.base_output_len = stream.ctx.request.output_len
                stream.join_cursor = cursor
                if last_at > 0.0:
                    last_tokens[rid] = last_at

    def _pop_finished_streams(self, rt: _EngineRuntime, done_s: float) -> list[_ActiveStream]:
        finished: list[_ActiveStream] = []
        cursor = rt.cohort_cursor
        heap = rt.finish_heap
        active = rt.active_streams
        while heap and heap[0][0] <= cursor:
            _, rid = heapq.heappop(heap)
            stream = active.get(rid)
            if stream is not None and stream.finish_cursor <= cursor:
                finished.append(stream)
        if finished:
            last_tokens = self.monitor._last_token
            for stream in finished:
                delta = cursor - stream.join_cursor
                if delta > 0:
                    stream.ctx.request.output_len = stream.base_output_len + delta
                    stream.base_output_len = stream.ctx.request.output_len
                    stream.join_cursor = cursor
                last_tokens[stream.ctx.request.rid] = done_s
        return finished

    def _min_cohort_remaining(self, rt: _EngineRuntime) -> int:
        heap = rt.finish_heap
        active = rt.active_streams
        cursor = rt.cohort_cursor
        while heap:
            fc, rid = heap[0]
            stream = active.get(rid)
            if stream is not None and stream.finish_cursor == fc:
                return max(1, fc - cursor)
            heapq.heappop(heap)
        return 1

    def _decode_rate(self, rt: _EngineRuntime, now: float) -> float:
        if now < rt.slowdown_until:
            slowdown = rt.profile.decode_prefill_slowdown or 0.0
            if slowdown >= 1.0:
                return 0.0
            if slowdown > 0.0:
                return 1.0 - slowdown
        return 1.0

    def _sync_all_cohorts(self, *, materialize: bool = False) -> None:
        now = self.clock.now
        for rt in self._runtimes.values():
            if rt.active_streams:
                dt = now - rt.cohort_synced_at
                if dt > 0.0 and (
                    materialize or rt.step_progress_s + rt.cohort_rate * dt >= rt.cohort_i0
                ):
                    self._sync_cohort(rt, now)
                if materialize:
                    self._materialize_cohort(rt)

    def _sync_cohort(self, rt: _EngineRuntime, now: float) -> None:
        if not rt.active_streams:
            rt.cohort_synced_at = now
            rt.batch_wall_start_s = now
            rt.step_progress_s = 0.0
            return
        dt = now - rt.cohort_synced_at
        if dt <= 0.0:
            return
        rate = rt.cohort_rate
        if rate <= 0.0:
            rt.cohort_synced_at = now
            return

        work_acc = rt.step_progress_s + rate * dt
        i0 = rt.cohort_i0
        delta = rt.cohort_delta
        max_k = rt.scheduled_steps
        if max_k <= 0 or work_acc < i0:
            rt.step_progress_s = work_acc
            rt.cohort_synced_at = now
            return

        if delta <= 0.0:
            k = min(max_k, int(work_acc / i0)) if i0 > 0.0 else max_k
        else:
            b = i0 - 0.5 * delta
            disc = max(0.0, b * b + 2.0 * delta * work_acc)
            k = min(max_k, max(0, int((-b + math.sqrt(disc)) / delta)))
        while k < max_k and ((k + 1) * i0 + 0.5 * (k + 1) * k * delta) <= work_acc:
            k += 1
        while k > 0 and (k * i0 + 0.5 * k * (k - 1) * delta) > work_acc:
            k -= 1

        rt.cohort_synced_at = now
        if k <= 0:
            rt.step_progress_s = work_acc
            return

        consumed = k * i0 + 0.5 * k * (k - 1) * delta
        leftover = max(0.0, work_acc - consumed)
        t_k_done = now - (leftover / rate)
        self._apply_cohort_tokens(rt, k, since_s=rt.batch_wall_start_s, done_s=t_k_done)
        rt.batch_wall_start_s = t_k_done
        rt.step_progress_s = leftover
        rt.scheduled_steps = max(0, max_k - k)
        rt.cohort_i0 = i0 + k * delta

        finished = self._pop_finished_streams(rt, t_k_done)
        if finished:
            self.loop.cancel(rt.cohort_handle)
            rt.cohort_handle = None
            rt.step_progress_s = 0.0
            for stream in finished:
                self._remove_and_complete_stream(rt, stream, t_k_done)
            self._drain_pending_joins(rt, now)
            self._schedule_cohort(rt, reschedule=True)

    def _schedule_cohort(self, rt: _EngineRuntime, *, reschedule: bool = False) -> None:
        now = self.clock.now
        if reschedule:
            self.loop.cancel(rt.cohort_handle)
            rt.cohort_handle = None
        if rt.step_progress_s == 0.0 and rt.pending_joins:
            self._drain_pending_joins(rt, now)
        if not rt.active_streams:
            rt.step_progress_s = 0.0
            rt.scheduled_steps = 0
            return

        rate = self._decode_rate(rt, now)
        rt.cohort_rate = rate
        r_count = len(rt.active_streams)
        eff_tokens = min(rt.cohort_tokens, rt.kv_limit)
        i0 = rt.profile.token_interval(eff_tokens, r_count)
        delta = rt.profile.tpot_slope * r_count if rt.cohort_tokens < rt.kv_limit else 0.0
        rt.cohort_i0 = i0
        rt.cohort_delta = delta

        if rate <= 0.0:
            rt.scheduled_steps = 0
            return

        if rt.pending_joins or self._token_stepping:
            steps = 1
        else:
            steps = self._min_cohort_remaining(rt)
            if delta > 0.0 and rt.cohort_tokens + steps * r_count > rt.kv_limit:
                until_cap = max(1, (rt.kv_limit - rt.cohort_tokens + r_count - 1) // r_count)
                steps = min(steps, until_cap)
        rt.scheduled_steps = steps
        total_work = steps * i0 + 0.5 * steps * (steps - 1) * delta
        needed_work = max(0.0, total_work - rt.step_progress_s)
        delay_s = needed_work / rate
        rt.cohort_handle = self.loop.after(delay_s, self._on_cohort_timer, rt)

    def _on_cohort_timer(self, rt: _EngineRuntime) -> None:
        rt.cohort_handle = None
        now = self.clock.now
        k = rt.scheduled_steps
        if k > 0 and rt.active_streams:
            self._apply_cohort_tokens(rt, k, since_s=rt.batch_wall_start_s, done_s=now)
        rt.cohort_synced_at = now
        rt.batch_wall_start_s = now
        rt.step_progress_s = 0.0
        rt.scheduled_steps = 0

        finished = self._pop_finished_streams(rt, now)
        for stream in finished:
            self._remove_and_complete_stream(rt, stream, now)
        self._drain_pending_joins(rt, now)
        self._schedule_cohort(rt, reschedule=False)

    def _drain_pending_joins(self, rt: _EngineRuntime, now: float) -> None:
        while rt.pending_joins:
            ctx = rt.pending_joins.popleft()
            if ctx.finished:
                continue
            rem = ctx.arrival.output_tokens - ctx.request.output_len
            if rem <= 0:
                self._complete_request(ctx, rt.iid, single_leg=ctx.request.single_leg)
            else:
                self._admit_into_cohort(rt, ctx, rem, now)

    def _apply_cohort_tokens(
        self,
        rt: _EngineRuntime,
        steps: int,
        *,
        since_s: float,
        done_s: float,
    ) -> None:
        r_count = len(rt.active_streams)
        if steps <= 0 or r_count <= 0:
            return
        max_measured = rt.profile.decode_max_requests
        if max_measured is not None and r_count > max_measured:
            self.above_measured_requests += steps

        total_added = steps * r_count
        rt.cohort_cursor += steps
        rt.last_cohort_token_at = done_s
        rt.cohort_tokens += total_added
        rt.generated_tokens += total_added
        self.cache.set_generated_tokens(rt.iid, rt.generated_tokens)

        window = self.monitor._windows[rt.iid]
        overlap = since_s < self.monitor._last_prefill_activity.get(rt.iid, float("-inf"))
        if self.monitor.instances[rt.iid].prefill or overlap:
            window.prefill_overlap = True
        unpriced = self.monitor._unpriced_gap(rt.iid, since_s, done_s)
        mean_expected = rt.cohort_i0 + 0.5 * (steps - 1) * rt.cohort_delta
        window.add(r_count * unpriced, mean_expected if mean_expected > 0.0 else None, total_added)

        self.monitor._decode_tokens[rt.iid] += total_added
        self.monitor._decoding[rt.iid][1] += total_added

    def _remove_and_complete_stream(
        self,
        rt: _EngineRuntime,
        stream: _ActiveStream,
        done_s: float,
    ) -> None:
        rid = stream.ctx.request.rid
        delta = rt.cohort_cursor - stream.join_cursor
        if delta > 0:
            stream.ctx.request.output_len = stream.base_output_len + delta
            stream.base_output_len = stream.ctx.request.output_len
            stream.join_cursor = rt.cohort_cursor
        rt.active_streams.pop(rid, None)
        rt.cohort_tokens = max(0, rt.cohort_tokens - stream.ctx.request.length)
        generated_by_stream = max(0, stream.ctx.request.output_len - 1)
        rt.generated_tokens = max(0, rt.generated_tokens - generated_by_stream)
        self.cache.set_generated_tokens(rt.iid, rt.generated_tokens)
        self._complete_request(
            stream.ctx,
            rt.iid,
            single_leg=stream.ctx.request.single_leg,
            finished_at_s=done_s,
        )

    def _promote_waiting_seats(self, rt: _EngineRuntime) -> None:
        while rt.waiting_seats:
            candidate = rt.waiting_seats[0]
            if candidate.finished:
                rt.waiting_seats.popleft()
                continue
            if self.clock.now >= candidate.deadline_s:
                rt.waiting_seats.popleft()
                self._expire_request(candidate)
                continue
            if not self._can_take_decode_seat(rt, candidate.request.input_len + 1):
                break
            rt.waiting_seats.popleft()
            candidate.decode_seated = True
            if candidate.request.single_leg and self.config.mode == "aggregated":
                self._start_prefill_execution(candidate, rt.iid)
            elif self.kv_handoff.concurrent and not candidate.prefill_started:
                rt.handoffs_inflight += 1
                self._arm_leg_started(candidate, rt.iid)
                if candidate.prefill_iid is None:
                    raise RuntimeError("concurrent waiting seat requires prefill engine")
                self._start_prefill_execution(candidate, candidate.prefill_iid)
            else:
                rt.handoffs_inflight += 1
                self._start_kv_handoff(candidate, rt.iid)

    def _complete_request(
        self,
        ctx: _ReqContext,
        decode_iid: str,
        *,
        single_leg: bool,
        finished_at_s: float | None = None,
    ) -> None:
        if ctx.finished:
            return
        ctx.finished = True
        now = self.clock.now if finished_at_s is None else finished_at_s
        req = ctx.request

        if not single_leg or self.config.mode == "aggregated":
            self.monitor.output_ended(req.rid)
            self.monitor.finished(decode_iid, req.rid)
            self.scheduler.record_answer(decode_iid, "decode")
        if ctx.prefill_iid is not None and ctx.prefill_iid != decode_iid:
            self.monitor.finished(ctx.prefill_iid, req.rid)

        if ctx.decode_cache_held:
            self.cache.release(decode_iid, req.rid)
            ctx.decode_cache_held = False
        if ctx.prefill_cache_held and ctx.prefill_iid is not None:
            self.cache.release(ctx.prefill_iid, req.rid)
            ctx.prefill_cache_held = False
        self._request_hashes.pop(req.rid, None)

        if ctx.admitted:
            ctx.admitted = False
            self._inflight = max(0, self._inflight - 1)
        self._active_requests = max(0, self._active_requests - 1)
        self._active_input_sum = max(0, self._active_input_sum - req.input_len)

        delivered = ctx.arrival.output_tokens
        self.controller.saw_completion(req.input_len, req.wanted_len, delivered, at=now)

        arrived = ctx.arrival.at_s
        first_at = ctx.first_token_at_s if ctx.first_token_at_s is not None else now
        prefilled_at = ctx.prefilled_at_s if ctx.prefilled_at_s is not None else first_at
        ttft_s = max(0.0, first_at - arrived) + 0.5 * self.slo.router_overhead_s
        prefill_ttft_s = max(0.0, prefilled_at - arrived)
        tpot_s = (now - first_at) / (delivered - 1) if delivered > 1 else None
        router_tpot_s = (now - prefilled_at) / (delivered - 1) if delivered > 1 else None

        router_ttft_ok = prefill_ttft_s <= self.config.slo.ttft_s
        router_tpot_ok = router_tpot_s is None or router_tpot_s <= self.config.slo.tpot_s
        self.scheduler.note_outcome(router_ttft_ok, router_tpot_ok, at=now)

        ttft_ok = ttft_s <= self.config.slo.ttft_s
        tpot_ok = tpot_s is None or tpot_s <= self.config.slo.tpot_s
        self._last_finish_s = max(self._last_finish_s, now)
        self._outcomes[ctx.index] = RequestOutcome(
            index=ctx.index,
            request_id=req.rid,
            phase=ctx.arrival.phase,
            session_id=ctx.arrival.session_id,
            arrived_at_s=arrived,
            finished_at_s=now,
            input_tokens=req.input_len,
            output_tokens=delivered,
            target_output_tokens=delivered,
            cached_tokens=ctx.placed_cached_tokens,
            status_code=200,
            terminal="completed",
            reason=None,
            ttft_s=ttft_s,
            prefill_ttft_s=prefill_ttft_s,
            tpot_s=tpot_s,
            router_tpot_s=router_tpot_s,
            ttft_ok=ttft_ok,
            tpot_ok=tpot_ok,
            within_slo=ttft_ok and tpot_ok,
            prefill_iid=ctx.prefill_iid,
            decode_iid=decode_iid,
            queue_wait_s=ctx.queue_wait_s,
        )

        rt = self._runtimes[decode_iid]
        self._promote_waiting_seats(rt)
        self._notify_queues()

    def _fail_admission_or_queue(self, ctx: _ReqContext, exc: Exception) -> None:
        if ctx.finished:
            return
        if isinstance(exc, QueueExpired):
            self._expire_request(ctx, reason="deadline" if exc.at_deadline else "queue_timeout")
            return
        ctx.finished = True
        now = self.clock.now
        req = ctx.request
        self._cleanup_failed_context(ctx)

        if isinstance(exc, QueueFull):
            status = 429
            terminal = "refused"
            reason = "inflight_limit"
        elif isinstance(exc, PlacementRefused):
            reason = exc.cause
            status = (
                400
                if reason == "prompt"
                and not self.scheduler.fleet_may_prefill_within(
                    req, self.config.slo.ttft_s * (1.0 + self.config.admission_margin)
                )
                else 429
            )
            terminal = "refused"
        else:
            status = 503
            terminal = "refused"
            reason = "no_schedulable_engines"

        self._refusal_reasons[reason] += 1
        self.scheduler.note_outcome(False, True, at=now)
        self._last_finish_s = max(self._last_finish_s, now)
        self._outcomes[ctx.index] = RequestOutcome(
            index=ctx.index,
            request_id=req.rid,
            phase=ctx.arrival.phase,
            session_id=ctx.arrival.session_id,
            arrived_at_s=ctx.arrival.at_s,
            finished_at_s=now,
            input_tokens=req.input_len,
            output_tokens=0,
            target_output_tokens=ctx.arrival.output_tokens,
            cached_tokens=ctx.placed_cached_tokens,
            status_code=status,
            terminal=terminal,
            reason=reason,
            ttft_s=None,
            prefill_ttft_s=None,
            tpot_s=None,
            router_tpot_s=None,
            ttft_ok=False,
            tpot_ok=True,
            within_slo=False,
            prefill_iid=ctx.prefill_iid,
            decode_iid=ctx.decode_iid,
            queue_wait_s=ctx.queue_wait_s,
        )
        self._notify_queues()

    def _expire_request(self, ctx: _ReqContext, *, reason: str = "deadline") -> None:
        if ctx.finished:
            return
        ctx.finished = True
        now = self.clock.now
        req = ctx.request
        self._cleanup_failed_context(ctx)
        self.scheduler.note_outcome(False, True, at=now)
        self._last_finish_s = max(self._last_finish_s, now)
        self._outcomes[ctx.index] = RequestOutcome(
            index=ctx.index,
            request_id=req.rid,
            phase=ctx.arrival.phase,
            session_id=ctx.arrival.session_id,
            arrived_at_s=ctx.arrival.at_s,
            finished_at_s=now,
            input_tokens=req.input_len,
            output_tokens=0,
            target_output_tokens=ctx.arrival.output_tokens,
            cached_tokens=ctx.placed_cached_tokens,
            status_code=504,
            terminal="expired",
            reason=reason,
            ttft_s=None,
            prefill_ttft_s=None,
            tpot_s=None,
            router_tpot_s=None,
            ttft_ok=False,
            tpot_ok=True,
            within_slo=False,
            prefill_iid=ctx.prefill_iid,
            decode_iid=ctx.decode_iid,
            queue_wait_s=ctx.queue_wait_s,
        )
        self._notify_queues()

    def _cleanup_failed_context(self, ctx: _ReqContext) -> None:
        req = ctx.request
        self.monitor.waiting.pop(req.rid, None)
        if ctx.prefill_iid is not None:
            self.monitor.finished(ctx.prefill_iid, req.rid)
            if ctx.prefill_cache_held:
                self.cache.release(ctx.prefill_iid, req.rid)
                ctx.prefill_cache_held = False
        if ctx.decode_iid is not None:
            if ctx.decode_iid != ctx.prefill_iid:
                self.monitor.finished(ctx.decode_iid, req.rid)
            if ctx.decode_cache_held:
                self.cache.release(ctx.decode_iid, req.rid)
                ctx.decode_cache_held = False
        self._request_hashes.pop(req.rid, None)
        if ctx.admitted:
            ctx.admitted = False
            self._inflight = max(0, self._inflight - 1)
        self._active_requests = max(0, self._active_requests - 1)
        self._active_input_sum = max(0, self._active_input_sum - req.input_len)
