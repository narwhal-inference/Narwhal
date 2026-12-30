"""Discrete-event virtual engine pool for placement, prefix caching, and role control."""

from __future__ import annotations

import contextlib
import gc
import heapq
import itertools
import math
from array import array
from collections import Counter, deque
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Generic, Literal, NamedTuple, TypeVar

from ..backends import DEFAULT_BACKEND, EngineBackend
from ..backends import load as load_backend
from ..engines.connector import KvHandoff
from ..engines.role_switch import RoleSwitcher
from ..profiling.fitting import cached_features, prefill_share, split_step
from ..profiling.model import Profile
from ..profiling.store import ProfileStore
from ..scheduling.autoscaling import (
    REFUSAL_CAUSES,
    AutoscalingConfig,
    AutoscalingDecision,
    AutoscalingPolicy,
)
from ..scheduling.control import SLO, Flip, Thresholds
from ..scheduling.controller import ReactiveController
from ..scheduling.demand import Arrival, Demand
from ..scheduling.health import DriftTracker
from ..scheduling.monitor import InstanceMonitor, _PrefillWindow, _Window
from ..scheduling.opening import open_fleet
from ..scheduling.prefill import (
    batched_prefill_seconds,
    prefill_seconds,
    prefill_terms,
    queue_seconds,
    queued_prefill_ends,
)
from ..scheduling.scheduler.occupancy import DecodeCheck, decode_check
from ..scheduling.scheduler.placement import GlobalScheduler
from ..scheduling.scoring import SplitSnapshot
from ..scheduling.window import Cohort
from ..serving.admission import AdmissionQueue, PlacementRefused, QueueExpired, QueueFull
from ..types import Instance, Phase, Request, Role, RoleModel
from .cache import SimulatedPrefixCache, _EngineCache
from .clock import EventHandle, EventLoop, VirtualClock
from .traces import TraceArrival, request_domain_violation

T = TypeVar("T")

SimulationMode = Literal["adaptive", "fixed", "aggregated", "elastic"]
AdmissionMode = Literal["predictive", "none"]
DecodeStepping = Literal["cohort", "token"]

_SLOT_HEADROOM_SHARE = 0.5
_DECODE_CHECKS = ("slot_wait", "kv_capacity", "tpot")
_EMPTY_INT_DICT: dict[str, int] = {}
_EMPTY_SEQ_DICT: dict[str, int] = {}
_EMPTY_ID_DICT: dict[str, dict[int, list[bytes]]] = {}
_NEW_OBJ = object.__new__
_TUPLE_NEW = tuple.__new__


class _SimRequest(Request):
    """Request subclass with class-level defaults for fast `object.__new__` allocation."""

    phase: Phase = Phase.PREFILL
    prefill_instance: str | None = None
    output_len: int = 0
    cached_tokens: dict[str, int] = _EMPTY_INT_DICT
    cache_sequences: dict[str, int] = _EMPTY_SEQ_DICT
    cache_identities: dict[str, dict[int, list[bytes]]] = _EMPTY_ID_DICT
    cache_checked_at: float | None = None
    cache_placement: dict[str, Any] | None = None
    demand_arrival: Any = None
    borrowed: bool = False
    single_leg: bool = False
    host_cached_tokens: dict[str, int] = _EMPTY_INT_DICT
    priority: str = "P0"


def _wanted_output_len(request: Request) -> int:
    return request.wanted_len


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
    min_engines: int | None = None
    max_engines: int | None = None
    boot_latency_s: float = 60.0
    autoscaling: AutoscalingConfig | None = None
    tp_size: int = 1
    decode_stepping: DecodeStepping = "cohort"
    retain_outcomes: bool = True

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
        if self.mode not in ("adaptive", "fixed", "aggregated", "elastic"):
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
        if self.min_engines is not None and (
            isinstance(self.min_engines, bool) or self.min_engines < 2
        ):
            raise ValueError("min_engines must be an integer >= 2")
        if self.max_engines is not None and (
            isinstance(self.max_engines, bool) or self.max_engines < 2 or self.max_engines > 64
        ):
            raise ValueError("max_engines must be an integer between 2 and 64")
        if (
            self.min_engines is not None
            and self.max_engines is not None
            and self.min_engines > self.max_engines
        ):
            raise ValueError("min_engines must not exceed max_engines")
        if self.mode == "elastic":
            if self.min_engines is not None and self.num_engines < self.min_engines:
                raise ValueError("num_engines must be at least min_engines in elastic mode")
            if self.max_engines is not None and self.num_engines > self.max_engines:
                raise ValueError("num_engines must not exceed max_engines in elastic mode")
        if (
            isinstance(self.boot_latency_s, bool)
            or not math.isfinite(self.boot_latency_s)
            or self.boot_latency_s < 0.0
        ):
            raise ValueError("boot_latency_s must be finite and nonnegative")
        if isinstance(self.tp_size, bool) or self.tp_size < 1:
            raise ValueError("tp_size must be a positive integer")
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
            "tp_size": int(getattr(env, "tp_size", 1) or 1) if env else 1,
            "handoff_base_s": handoff_base,
            "handoff_per_token_s": handoff_per_tok,
            "handoff_bandwidth_gb_s": bandwidth_gb_s,
        }
        params.update(overrides)
        return cls(**params)

    def handoff_seconds(self, input_tokens: int) -> float:
        """Return the predicted KV handoff duration in seconds for `input_tokens`."""
        delay = self.handoff_base_s + self.handoff_per_token_s * max(0, input_tokens)
        if self.kv_bytes_per_token > 0 and self.handoff_bandwidth_gb_s > 0.0:
            transfer_bytes = self.kv_bytes_per_token * max(0, input_tokens)
            delay += transfer_bytes / (self.handoff_bandwidth_gb_s * 1.0e9)
        return max(0.0, delay)


class RequestOutcome(NamedTuple):
    """Per-request execution, latency, cache, and SLO outcome from a simulation run."""

    index: int  # type: ignore[assignment]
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


class SplitSample(NamedTuple):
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
    """Aggregate counters, role timeline, and per-request outcomes for a simulation run."""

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
    active_gpu_hours: float = 0.0
    mean_active_engines: float = 0.0
    peak_active_engines: int = 0
    scale_up_events: int = 0
    scale_down_events: int = 0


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
    """FIFO `AdmissionQueue` subclass that runs timeouts and rechecks on `EventLoop`."""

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
        """Grant reservations in FIFO order until the head waiter cannot reserve."""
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
    """Virtual engine instance with O(1) `decode_tokens()` lookup and role-epoch tracking."""

    _token_map: dict[str, int] = field(default_factory=dict, repr=False, compare=False)
    _p2_token_map: dict[str, int] = field(default_factory=dict, repr=False, compare=False)
    _role_epoch: list[int] = field(default_factory=lambda: [0], repr=False, compare=False)
    _rt: _EngineRuntime | None = field(default=None, repr=False, compare=False)

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "role":
            epoch = self.__dict__.get("_role_epoch")
            if epoch is not None and self.__dict__.get("role") is not value:
                epoch[0] += 1
        object.__setattr__(self, name, value)

    def decode_tokens(self) -> int:
        """Return total tokens held by active decode requests on this engine."""
        rt = self._rt
        if rt is not None:
            return rt.decode_tokens
        return self._token_map.get(self.iid, 0)

    def p2_decode_tokens(self) -> int:
        """Return total tokens held by active `P2` decode requests on this engine."""
        rt = self._rt
        if rt is not None:
            return rt.p2_decode_tokens
        return self._p2_token_map.get(self.iid, 0)

    def non_p2_decode_tokens(self) -> int:
        """Return total tokens held by active non-`P2` decode requests on this engine."""
        rt = self._rt
        if rt is not None:
            return max(0, rt.decode_tokens - rt.p2_decode_tokens)
        return max(0, self.decode_tokens() - self.p2_decode_tokens())


class _SimProfileStore(ProfileStore):
    """ProfileStore with O(1) engine lookup when no colocated role-mix profiles exist."""

    def get(
        self,
        iid: str,
        *,
        role_mix: tuple[int, int] | None = None,
        role: Role | None = None,
    ) -> Profile | None:
        """Return the profile for engine `iid` directly when no device shares colocated mixes."""
        if not self._mix_iids:
            return self._by_id.get(iid)
        return super().get(iid, role_mix=role_mix, role=role)


@dataclass(frozen=True)
class _CachedProfile(Profile):
    """Profile subclass that memoizes per-engine prefill and decode latency curves."""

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
    _physical_cache: dict[tuple[int, int], tuple[float, float, float, float]] = field(
        default_factory=dict, init=False, repr=False, compare=False, hash=False
    )

    def prefill_time(self, input_len: int) -> float:
        """Return the predicted cold prefill duration in seconds for `input_len`."""
        found = self._prefill_cache.get(input_len)
        if found is None:
            found = super().prefill_time(input_len)
            if len(self._prefill_cache) < 4096:
                self._prefill_cache[input_len] = found
        return found

    def cached_prefill_time(self, prefix_tokens: int, suffix_tokens: int) -> float | None:
        """Return the predicted warm prefill time in seconds, or None outside the warm fit."""
        key = (prefix_tokens, suffix_tokens)
        if key in self._cached_prefill_cache:
            return self._cached_prefill_cache[key]
        found = super().cached_prefill_time(prefix_tokens, suffix_tokens)
        if len(self._cached_prefill_cache) < 8192:
            self._cached_prefill_cache[key] = found
        return found

    def max_tokens(self, tpot_slo_s: float, batch_requests: float = 0.0) -> float:
        """Return the largest KV token batch that keeps TPOT within `tpot_slo_s`."""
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
        """Return the predicted single-engine decode request rate within `tpot_slo_s`."""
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
        """Return memoized `(own_s, batched_s, own_c, queue_s)` prefill terms."""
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

    def physical_metrics(self, input_len: int, matched: int) -> tuple[float, float, float, float]:
        """Return memoized `(solo_s, batched_s, own_c, q_s)` terms with warm extrapolation."""
        key = (input_len, matched)
        found = self._physical_cache.get(key)
        if found is not None:
            return found
        result = _compute_physical_prefill_terms(self, input_len, matched)
        if len(self._physical_cache) < 8192:
            self._physical_cache[key] = result
        return result


def _compute_physical_prefill_terms(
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


@dataclass(slots=True)
class _IncrementalPrefillQueue:
    """Amortized O(1) FIFO prefill queue summary for `sum(b + q)` and sliding `max(c)`."""

    order: deque[tuple[str, float, float, float]] = field(default_factory=deque)
    sum_bq: float = 0.0
    max_c: deque[tuple[str, float]] = field(default_factory=deque)
    head_rid: str = ""
    tail_rid: str = ""
    sole_b: float = 0.0
    sole_q: float = 0.0
    sole_c: float = 0.0
    count: int = 0
    res_total: float = 0.0
    res_const: float = 0.0

    def clear(self) -> None:
        if self.order:
            self.order.clear()
            self.max_c.clear()
            self.sum_bq = 0.0
        self.head_rid = ""
        self.tail_rid = ""
        self.count = 0
        self.res_total = 0.0
        self.res_const = 0.0

    def _materialize_sole(self) -> None:
        h_rid = self.head_rid
        sb, sq, sc = self.sole_b, self.sole_q, self.sole_c
        self.order.append((h_rid, sb, sq, sc))
        self.sum_bq = sb + sq
        self.max_c.append((h_rid, sc))

    def contains(self, rid: str) -> bool:
        if self.count == 0:
            return False
        if self.count == 1 and not self.order:
            return self.head_rid == rid
        return any(item[0] == rid for item in self.order)

    def _push_back(self, rid: str, b_s: float, q_s: float, c_s: float) -> None:
        if self.count == 0:
            self.head_rid = rid
            self.tail_rid = rid
            self.sole_b = b_s
            self.sole_q = q_s
            self.sole_c = c_s
            self.count = 1
            self.res_total = b_s if b_s > 0.0 else 0.0
            self.res_const = c_s
            return
        order = self.order
        if self.count == 1 and not order:
            self._materialize_sole()
        self.tail_rid = rid
        order.append((rid, b_s, q_s, c_s))
        self.sum_bq += b_s + q_s
        max_c = self.max_c
        while max_c and max_c[-1][1] < c_s:
            max_c.pop()
        max_c.append((rid, c_s))
        self.count += 1
        tot = self.sum_bq - order[0][2]
        self.res_total = tot if tot > 0.0 else 0.0
        self.res_const = max_c[0][1]

    def push_req(self, profile: Profile, req: Request, *, warm: bool) -> None:
        rid = req.rid
        if self.contains(rid):
            return
        b_s, c_s, q_s = _req_terms(profile, req, warm=warm)
        self._push_back(rid, b_s, q_s, c_s)

    def pop_head(self, rid: str) -> None:
        if self.count == 0:
            return
        if self.count == 1:
            if self.head_rid != rid:
                self.clear()
                return
            if self.order:
                self.order.clear()
                self.max_c.clear()
                self.sum_bq = 0.0
            self.head_rid = ""
            self.tail_rid = ""
            self.count = 0
            self.res_total = 0.0
            self.res_const = 0.0
            return
        order = self.order
        if not order or order[0][0] != rid:
            self.clear()
            return
        _, b_0, q_0, _ = order.popleft()
        self.sum_bq -= b_0 + q_0
        max_c = self.max_c
        if max_c and max_c[0][0] == rid:
            max_c.popleft()
        self.head_rid = order[0][0]
        self.count -= 1
        tot = self.sum_bq - order[0][2]
        self.res_total = tot if tot > 0.0 else 0.0
        self.res_const = max_c[0][1]

    def refresh_tail(self, rid: str, b_s: float, q_s: float, c_s: float) -> None:
        if self.count == 1 and not self.order:
            if self.tail_rid != rid:
                self.clear()
                return
            self.sole_b = b_s
            self.sole_q = q_s
            self.sole_c = c_s
            self.res_total = b_s if b_s > 0.0 else 0.0
            self.res_const = c_s
            return
        if not self.order or self.order[-1][0] != rid:
            self.clear()
            return
        _, old_b, old_q, _ = self.order.pop()
        self.sum_bq -= old_b + old_q
        if self.max_c and self.max_c[-1][0] == rid:
            self.max_c.pop()
        self.count -= 1
        if not self.order:
            self.head_rid = ""
            self.tail_rid = ""
        self._push_back(rid, b_s, q_s, c_s)

    def totals(self, profile: Profile, inst: Instance, *, warm: bool) -> tuple[float, float]:
        prefill = inst.prefill
        q_len = len(prefill)
        if q_len == 0:
            if self.count:
                self.clear()
            return (0.0, 0.0)
        if self.count == q_len and self.head_rid in prefill and self.tail_rid in prefill:
            return (self.res_total, self.res_const)
        if self.count == 1 and not self.order:
            self._materialize_sole()
        while self.order and self.order[0][0] not in prefill:
            rid, b_0, q_0, _ = self.order.popleft()
            self.sum_bq -= b_0 + q_0
            if self.max_c and self.max_c[0][0] == rid:
                self.max_c.popleft()
        self.count = len(self.order)
        if self.order:
            self.head_rid = self.order[0][0]
        else:
            self.head_rid = ""
            self.tail_rid = ""
            self.res_total = 0.0
            self.res_const = 0.0
        if self.count < q_len:
            known = {item[0] for item in self.order}
            added: list[Request] = []
            for rid in reversed(prefill):
                if rid in known:
                    break
                added.append(prefill[rid])
            if self.count + len(added) == q_len:
                for req in reversed(added):
                    b_s, c_s, q_s = _req_terms(profile, req, warm=warm)
                    self._push_back(req.rid, b_s, q_s, c_s)
            else:
                self._rebuild(profile, prefill, warm=warm)
        elif self.count > q_len or (
            self.order
            and (
                self.order[0][0] != next(iter(prefill))
                or self.order[-1][0] != next(reversed(prefill))
            )
        ):
            self._rebuild(profile, prefill, warm=warm)
        if not self.count:
            return (0.0, 0.0)
        if self.count == 1 and not self.order:
            return (self.res_total, self.res_const)
        tot = self.sum_bq - self.order[0][2]
        self.res_total = tot if tot > 0.0 else 0.0
        self.res_const = self.max_c[0][1]
        return (self.res_total, self.res_const)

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
    """InstanceMonitor with O(1) steady-state dispatch, seat, and prefill accounting."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._sim_scheduler: _SimScheduler | None = None
        self._sim_clock: VirtualClock | None = (
            self._clock if isinstance(self._clock, VirtualClock) else None
        )
        self._role_epoch: list[int] = [0]
        self._cached_role_epoch: int = -1
        self._role_tuples: dict[Role, tuple[Instance, ...]] = {
            Role.PREFILL: (),
            Role.DECODE: (),
        }
        self._runtimes_ref: dict[str, _EngineRuntime] = {}
        self._prefill_entries: tuple[
            tuple[str, Instance, _EngineRuntime, Profile, _PrefillWindow], ...
        ] = ()
        self._decode_entries: tuple[
            tuple[str, Instance, _EngineRuntime, Profile, _Window], ...
        ] = ()
        self._handoff_roll_epoch: int = 0
        self._cached_handoff_key: tuple[int, int] = (-1, -1)
        self._cached_handoff_s: float = 0.0
        self._seq_limits: dict[str, int] = {}
        self._seat_overflow_engines: set[str] = set()
        self._cached_seat_waiting: set[str] | None = None
        self._has_queue_waiters: Callable[[], bool] | None = None
        self._prefill_total: int = 0
        self._decode_total: int = 0
        self._lite_active: bool = False
        self._tpot_slo_s: float = 0.0
        self._min_headroom_base: float = 0.0

    def _recount_totals(self) -> None:
        self._prefill_total = sum(len(i.prefill) for i in self.instances.values())
        self._decode_total = sum(len(i.decode) for i in self.instances.values())

    def _flush_decode_wins(self) -> None:
        for rt in self._runtimes_ref.values():
            if rt.dec_count or rt.dec_overlap:
                w = rt.decode_win
                if rt.dec_count:
                    w.total_s += rt.dec_total_s
                    w.count += rt.dec_count
                    w.ratio_total += rt.dec_ratio_total
                    w.ratio_count += rt.dec_ratio_count
                    rt.dec_total_s = 0.0
                    rt.dec_count = 0
                    rt.dec_ratio_total = 0.0
                    rt.dec_ratio_count = 0
                if rt.dec_overlap:
                    w.prefill_overlap = True
                    rt.dec_overlap = False

    def _refresh_all_headrooms(self) -> None:
        tpot_slo = self._tpot_slo_s
        wins = self._windows
        min_hb = math.inf
        for iid, rt in self._runtimes_ref.items():
            rt.prefill_corr = rt.prefill_win.correction
            if tpot_slo > 0.0 and rt.inv_tpot_slope > 0.0:
                hb = (tpot_slo / wins[iid].correction - rt.tpot_intercept) * rt.inv_tpot_slope
                rt.headroom_base = hb
                if hb < min_hb:
                    min_hb = hb
        if tpot_slo > 0.0:
            self._min_headroom_base = min_hb if min_hb < math.inf else 0.0

    def roll_interval(self) -> None:
        """Roll per-interval windows and invalidate the cached decode handoff mean."""
        if self._lite_active:
            self._flush_decode_wins()
        self._handoff_roll_epoch += 1
        super().roll_interval()
        self._refresh_all_headrooms()

    def _mean_decode_handoff_s(self) -> float:
        re_cur = self._role_epoch[0]
        he_cur = self._handoff_roll_epoch
        if self._cached_handoff_key != (re_cur, he_cur):
            total_count = 0
            weighted_sum = 0.0
            handoffs = self._handoffs
            for inst in self._pool_tuple(Role.DECODE):
                w = handoffs[inst.iid]
                c = w.published_count
                if c:
                    total_count += c
                    weighted_sum += w.published * c
            self._cached_handoff_s = weighted_sum / total_count if total_count else 0.0
            self._cached_handoff_key = (re_cur, he_cur)
            self._cached_handoff_re = re_cur
            self._cached_handoff_he = he_cur
        return self._cached_handoff_s

    def cold_start(self, iid: str) -> None:
        """Reset the warm handoff watermark for an engine entering cold start."""
        super().cold_start(iid)
        rt = self._runtimes_ref.get(iid)
        if rt is not None:
            rt.warm_at = -math.inf

    def add(self, instance: Instance) -> None:
        """Start tracking an engine and invalidate cached role tuples."""
        self._role_epoch[0] += 1
        super().add(instance)
        self._recount_totals()

    def remove(self, iid: str) -> None:
        """Stop tracking an engine and invalidate cached role tuples."""
        self._role_epoch[0] += 1
        self._seat_overflow_engines.discard(iid)
        self._cached_seat_waiting = None
        rt = self._runtimes_ref.get(iid)
        if rt is not None:
            rt.inflight_decode_ctxs.clear()
            rt.sole_prefill_ctx = None
            rt.sent_prefills = 0
        super().remove(iid)
        self._recount_totals()

    def _refresh_role_tuples(self) -> None:
        prefills: list[Instance] = []
        decodes: list[Instance] = []
        p_entries: list[tuple[str, Instance, _EngineRuntime, Profile, _PrefillWindow]] = []
        d_entries: list[tuple[str, Instance, _EngineRuntime, Profile, _Window]] = []
        rts = self._runtimes_ref
        p_wins = self._prefill_windows
        d_wins = self._windows
        for inst in self.instances.values():
            iid = inst.iid
            rt = rts.get(iid)
            if inst.role is Role.PREFILL:
                prefills.append(inst)
                if rt is not None:
                    p_entries.append((iid, inst, rt, rt.profile, p_wins[iid]))
            elif inst.role is Role.DECODE:
                decodes.append(inst)
                if rt is not None:
                    d_entries.append((iid, inst, rt, rt.profile, d_wins[iid]))
        self._role_tuples[Role.PREFILL] = tuple(prefills)
        self._role_tuples[Role.DECODE] = tuple(decodes)
        self._prefill_entries = tuple(p_entries)
        self._decode_entries = tuple(d_entries)
        self._cached_role_epoch = self._role_epoch[0]

    def _pool_tuple(self, role: Role) -> tuple[Instance, ...]:
        if self._cached_role_epoch != self._role_epoch[0]:
            self._refresh_role_tuples()
        return self._role_tuples[role]

    def stalled_gap(self, iid: str) -> float:
        """Return the longest time since the last token across active streams on an engine."""
        if self._lite_active:
            rt = self._runtimes_ref.get(iid)
            if rt is None or (not rt.active_streams and not rt.pending_joins):
                return 0.0
            now = self._sim_clock._now if self._sim_clock is not None else self._clock()
            oldest = now
            for pctx in rt.pending_joins:
                if not pctx.finished and pctx.last_token_at_s < oldest:
                    oldest = pctx.last_token_at_s
            cursor = rt.cohort_cursor
            last_cohort = rt.last_cohort_token_at
            for stream in rt.active_streams:
                tok_at = last_cohort if stream.join_cursor < cursor else stream.last_token_at_s
                if tok_at < oldest:
                    oldest = tok_at
            gap = now - oldest
            return gap if gap > 0.0 else 0.0
        if not self._lent.get(iid) and not self._decode_ended:
            rt = self._runtimes_ref.get(iid)
            if rt is not None and rt.active_streams and rt.last_cohort_token_at > 0.0:
                now = self._sim_clock._now if self._sim_clock is not None else self._clock()
                gap = now - rt.last_cohort_token_at
                return gap if gap > 0.0 else 0.0
        return super().stalled_gap(iid)

    def seat_waiting(self) -> set[str]:
        """Return request IDs whose decode leg waits for a sequence seat."""
        if not self._seat_overflow_engines:
            return set()
        cached = self._cached_seat_waiting
        if cached is None:
            cached = super().seat_waiting()
            self._cached_seat_waiting = cached
        return cached

    def seat_legs(self, iid: str, unattested: int = 0) -> tuple[list[Request], list[Request]]:
        """Return seated decode requests and decode requests that wait for a sequence seat."""
        if not self._seat_overflow_engines and unattested == 0:
            return list(self.instances[iid].decode.values()), []
        return super().seat_legs(iid, unattested)

    def awaiting_first_token(self, iid: str) -> int:
        """Return how many decode legs on engine `iid` have not emitted a first token."""
        if self._lite_active:
            rt = self._runtimes_ref.get(iid)
            return len(rt.inflight_decode_ctxs) if rt is not None else 0
        return super().awaiting_first_token(iid)

    def pending_handoffs(self, producer: str) -> int:
        """Return how many remote decode legs still need KV cache from `producer`."""
        if self._lite_active:
            total = 0
            for rt in self._runtimes_ref.values():
                if rt.iid != producer and rt.inflight_decode_ctxs:
                    for ctx in rt.inflight_decode_ctxs.values():
                        if ctx.request.prefill_instance == producer:
                            total += 1
            if self.waiting:
                for request in self.waiting.values():
                    if request.phase is Phase.DECODE and request.prefill_instance == producer:
                        total += 1
            return total
        return super().pending_handoffs(producer)

    def pending_handoff_tokens(self, producer: str) -> int:
        """Return prompt tokens held on `producer` until remote decode legs pull KV cache."""
        if self._lite_active:
            total = 0
            for rt in self._runtimes_ref.values():
                if rt.iid != producer and rt.inflight_decode_ctxs:
                    for ctx in rt.inflight_decode_ctxs.values():
                        if ctx.request.prefill_instance == producer:
                            total += ctx.request.input_len
            if self.waiting:
                for request in self.waiting.values():
                    if request.phase is Phase.DECODE and request.prefill_instance == producer:
                        total += request.input_len
            return total
        return super().pending_handoff_tokens(producer)

    def remaining_handoff_s(
        self, iid: str, rid: str, handoff_s: float, *, prefilling: bool = False
    ) -> float:
        """Return remaining KV handoff seconds before request `rid` emits its first token."""
        if self._lite_active:
            if handoff_s <= 0.0:
                return 0.0
            rt = self._runtimes_ref.get(iid)
            if rt is None:
                return 0.0
            ctx = rt.inflight_decode_ctxs.get(rid)
            if ctx is None:
                return 0.0
            if prefilling or ctx.decode_seated_at_s < 0.0:
                return handoff_s
            now = self._sim_clock._now if self._sim_clock is not None else self._clock()
            pref = ctx.prefilled_at_s
            since = (
                pref
                if pref is not None and pref > ctx.decode_seated_at_s
                else ctx.decode_seated_at_s
            )
            elapsed = now - since
            if elapsed <= 0.0:
                return handoff_s
            rem = handoff_s - elapsed
            return rem if rem > 0.0 else 0.0
        return super().remaining_handoff_s(iid, rid, handoff_s, prefilling=prefilling)

    def decode_stalled(self, iid: str) -> bool:
        """Return True when engine `iid` missed a first-token deadline and has legs waiting."""
        if self._lite_active:
            rt = self._runtimes_ref.get(iid)
            return (
                rt is not None and iid in self._missed_first_token and bool(rt.inflight_decode_ctxs)
            )
        return super().decode_stalled(iid)

    def first_token_slack(self, iid: str) -> float:
        """Return seconds left before the earliest calibrated first-token deadline on `iid`."""
        if self._lite_active:
            rt = self._runtimes_ref.get(iid)
            if rt is None or not rt.inflight_decode_ctxs:
                return math.inf
            now = self._sim_clock._now if self._sim_clock is not None else self._clock()
            best = math.inf
            for ctx in rt.inflight_decode_ctxs.values():
                due = ctx.first_token_due_s
                if due <= 0.0:
                    continue
                if due <= now:
                    return 0.0
                cal = ctx.calibrated_due_s if ctx.calibrated_due_s > 0.0 else due
                rem = cal - now
                if rem <= 0.0:
                    return 0.0
                if rem < best:
                    best = rem
            return best
        return super().first_token_slack(iid)

    def current_token_interval(self, iid: str) -> float:
        """Return the mean token interval in seconds on engine `iid` for the open window."""
        window = self._windows[iid]
        if self._lite_active:
            rt = self._runtimes_ref.get(iid)
            if rt is not None and rt.dec_count:
                cnt = window.count + rt.dec_count
                return (window.total_s + rt.dec_total_s) / cnt if cnt else 0.0
        return window.total_s / window.count if window.count else 0.0

    def decode_profile_eligible(self, iid: str) -> bool:
        """Return True when decode timing on engine `iid` has no prefill overlap."""
        if self._lite_active:
            inst = self.instances[iid]
            rt = self._runtimes_ref.get(iid)
            if (
                inst.prefill
                or self._windows[iid].prefill_overlap
                or (rt is not None and rt.dec_overlap)
            ):
                return False
            if rt is None:
                return True
            boundary = rt.last_prefill_activity_s
            if boundary == -math.inf:
                return True
            for pctx in rt.pending_joins:
                if not pctx.finished and pctx.last_token_at_s < boundary:
                    return False
            cursor = rt.cohort_cursor
            last_cohort = rt.last_cohort_token_at
            if last_cohort >= boundary:
                for stream in rt.active_streams:
                    if stream.join_cursor == cursor and stream.last_token_at_s < boundary:
                        return False
                return True
            for stream in rt.active_streams:
                tok_at = last_cohort if stream.join_cursor < cursor else stream.last_token_at_s
                if tok_at < boundary:
                    return False
            return True
        return super().decode_profile_eligible(iid)

    def pool(self, role: Role) -> list[Instance]:
        """Return tracked engines currently assigned to `role`."""
        return list(self._pool_tuple(role))

    def running_prefill_seconds(self, iid: str, waiting: set[str] | None = None) -> float:
        """Return corrected remaining prefill seconds on `iid` without seat-waiting requests."""
        inst = self.instances[iid]
        p_len = len(inst.prefill)
        if p_len == 0:
            return 0.0
        if not waiting and not self._seat_overflow_engines:
            rt = self._runtimes_ref.get(iid)
            if rt is not None:
                q_warm = rt.prefill_q_warm
                if q_warm.count == p_len:
                    res_total = q_warm.res_total
                    res_const = q_warm.res_const
                else:
                    res_total, res_const = q_warm.totals(rt.profile, inst, warm=True)
                return (res_total + res_const) * self._prefill_windows[iid].correction
        return super().running_prefill_seconds(iid, waiting)

    def dispatched(self, iid: str, request: Request) -> None:
        """Record `request` as dispatched to engine `iid` for its current phase."""
        if request.phase is Phase.DECODE:
            inst_pre = self.instances[iid]
            limit_pre = self._seq_limits.get(iid, 0)
            is_new = request.rid not in inst_pre.decode
            will_overflow = limit_pre > 0 and (
                len(inst_pre.decode) > limit_pre or (len(inst_pre.decode) == limit_pre and is_new)
            )
            if will_overflow:
                self._seat_overflow_engines.add(iid)
                if self._cached_seat_waiting is not None and is_new:
                    self._cached_seat_waiting.add(request.rid)
                else:
                    self._cached_seat_waiting = None
            elif iid in self._seat_overflow_engines:
                self._cached_seat_waiting = None
        super().dispatched(iid, request)
        rt = self._runtimes_ref.get(iid)
        if rt is not None:
            if self._lite_active:
                rt.decode_tokens = self._decode_tokens.get(iid, 0)
                rt.p2_decode_tokens = self._p2_decode_tokens.get(iid, 0)
            if request.phase is Phase.PREFILL:
                rt.prefill_q_warm.clear()
        limit = self._seq_limits.get(iid, 0)
        if 0 < limit < len(self.instances[iid].decode):
            self._seat_overflow_engines.add(iid)
        self._recount_totals()

    def first_token(self, iid: str, rid: str) -> None:
        """Record the first token for request `rid` and finish its prefill phase."""
        super().first_token(iid, rid)
        rt = self._runtimes_ref.get(iid)
        if rt is not None:
            rt.prefill_q_warm.clear()
        self._recount_totals()

    def finished(self, iid: str, rid: str) -> None:
        """Remove a finished request from an engine."""
        if iid in self._seat_overflow_engines and self._cached_seat_waiting is not None:
            inst_pre = self.instances.get(iid)
            if inst_pre is not None and rid in inst_pre.decode:
                if rid in self._cached_seat_waiting:
                    self._cached_seat_waiting.discard(rid)
                else:
                    self._cached_seat_waiting = None
        super().finished(iid, rid)
        rt = self._runtimes_ref.get(iid)
        if rt is not None:
            if self._lite_active:
                rt.decode_tokens = self._decode_tokens.get(iid, 0)
                rt.p2_decode_tokens = self._p2_decode_tokens.get(iid, 0)
            rt.prefill_q_warm.clear()
        inst = self.instances.get(iid)
        if inst is not None:
            limit = self._seq_limits.get(iid, 0)
            if limit <= 0 or len(inst.decode) <= limit:
                self._seat_overflow_engines.discard(iid)
                if not self._seat_overflow_engines:
                    self._cached_seat_waiting = None
        self._recount_totals()


class _SimScheduler(GlobalScheduler):
    """GlobalScheduler subclass with amortized O(1) FIFO prefill queue accounting."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._queues: dict[tuple[str, bool], _IncrementalPrefillQueue] = {}
        self._profile_map: dict[str, Profile] = {}
        self._runtimes_map: dict[str, _EngineRuntime] = {}
        self._sim_monitor: _SimMonitor | None = (
            self.monitor if isinstance(self.monitor, _SimMonitor) else None
        )
        self._sim_clock: VirtualClock | None = (
            self._clock if isinstance(self._clock, VirtualClock) else None
        )
        self._failure_counters = tuple(self.availability.failures.values())
        self._has_probation: bool = False
        self._last_prefill_choice: tuple[str, str, float, float] = ("", "", 0.0, 0.0)
        self._last_prefill_metrics: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)

    def handoff_s(self) -> float:
        """Return the mean decode handoff delay from the last completed interval."""
        if self._sim_monitor is not None:
            return self._sim_monitor._mean_decode_handoff_s()
        return super().handoff_s()

    def record_answer(self, iid: str, evidence: str, *, via: str | None = None) -> None:
        """Clear failure streaks when any breaker or hold state is active."""
        av = self.availability
        if (
            av.ejected
            or av.quarantined
            or av.liveness_misses
            or av.inference_suspects
            or any(self._failure_counters)
        ):
            super().record_answer(iid, evidence, via=via)

    def invalidate_prefill(self, iid: str | None = None, req: Request | None = None) -> None:
        """Refresh or drop cached resident prefill totals after cache-hit updates."""
        if iid is None:
            self._queues.clear()
            for rt in self._runtimes_map.values():
                rt.prefill_q_warm.clear()
            return
        rt_opt = self._runtimes_map.get(iid)
        if req is not None:
            prof = self.profiles.get(iid)
            if prof is not None:
                if rt_opt is not None:
                    qw = rt_opt.prefill_q_warm
                    if qw.count and qw.tail_rid == req.rid:
                        b_s, c_s, q_s = _req_terms(prof, req, warm=True)
                        qw.refresh_tail(req.rid, b_s, q_s, c_s)
                    elif qw.count:
                        qw.clear()
                q_cold = self._queues.get((iid, False))
                if q_cold is not None and q_cold.count and q_cold.tail_rid == req.rid:
                    b_s, c_s, q_s = _req_terms(prof, req, warm=False)
                    q_cold.refresh_tail(req.rid, b_s, q_s, c_s)
                elif q_cold is not None:
                    q_cold.clear()
                return
        if rt_opt is not None:
            rt_opt.prefill_q_warm.clear()
        self._queues.pop((iid, True), None)
        self._queues.pop((iid, False), None)

    def _resident_totals(
        self, profile: Profile, inst: Instance, *, warm: bool
    ) -> tuple[float, float]:
        if warm:
            rt = self._runtimes_map.get(inst.iid)
            if rt is not None:
                qw = rt.prefill_q_warm
                if qw.count == len(inst.prefill):
                    return (qw.res_total, qw.res_const)
                return qw.totals(profile, inst, warm=True)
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
        """Return predicted seconds until engine `inst` finishes prefilling `request`."""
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
        if exclude or seated is not None or self.prefill_on_decode or self._has_probation:
            return False
        if self.switch_holds or self.stale_handoff is not None:
            return False
        av = self.availability
        return not (
            av.ejected
            or av.quarantined
            or av.draining
            or av.switching
            or av.unattested
            or av.switch_waits
            or self.monitor._missed_first_token
            or av.builds is not None
        )

    def place(
        self,
        request: Request,
        exclude: set[str] | None = None,
        seated: Any = None,
    ) -> Instance | None:
        """Select an engine for `request` in its current phase, or return None if unseated."""
        if not self._fast_place_ready(exclude, seated):
            return super().place(request, exclude, seated)

        mon = self.monitor
        sim_mon = self._sim_monitor
        if sim_mon is None:
            return super().place(request, exclude, seated)
        if sim_mon._cached_role_epoch != sim_mon._role_epoch[0]:
            sim_mon._refresh_role_tuples()
        now = self._sim_clock._now if self._sim_clock is not None else self._clock()

        if request.phase is Phase.PREFILL:
            p_entries = sim_mon._prefill_entries
            if not p_entries:
                return super().place(request, exclude, seated)
            request.cache_placement = None
            has_cached = bool(request.cached_tokens)
            if has_cached:
                self.recheck_evidence(request, 0.0)
                has_cached = bool(request.cached_tokens)
            ttft_slo = self.slo.ttft_s
            waited = 0.0 if request.arrived_at is None else (now - request.arrived_at)
            if waited < 0.0:
                waited = 0.0
            handoff_s = 0.0 if request.single_leg else sim_mon._mean_decode_handoff_s()
            max_p_s = ttft_slo * (1.0 + self.ttft_margin) - waited - handoff_s
            dec_toks = mon._decode_tokens
            lite = sim_mon._lite_active

            cold_metrics: tuple[float, float, float, float] | None = None
            if not has_cached:
                first_prof = p_entries[0][3]
                if isinstance(first_prof, _CachedProfile):
                    cold_metrics = first_prof.prefill_metrics(request.input_len, 0, warm=True)

            served = False
            min_p_s = math.inf
            best_any: Instance | None = None
            best_any_dtok = math.inf
            best_any_ps = math.inf
            best_any_iid = ""
            best_any_m = (0.0, 0.0, 0.0, 0.0)
            best_elig: Instance | None = None
            best_elig_dtok = math.inf
            best_elig_ps = math.inf
            best_elig_iid = ""
            best_elig_m = (0.0, 0.0, 0.0, 0.0)

            for iid, inst, rt, prof, p_win in p_entries:
                if cold_metrics is not None and isinstance(prof, _CachedProfile):
                    first_p = p_entries[0][3]
                    metrics = (
                        cold_metrics
                        if prof is first_p
                        or (prof.ttft_b == first_p.ttft_b and prof.ttft_c == first_p.ttft_c)
                        else prof.prefill_metrics(request.input_len, 0, warm=True)
                    )
                else:
                    metrics = _req_all_metrics(prof, request, warm=True)
                own, batched, own_c, q_s = metrics
                p_len = len(inst.prefill)
                if p_len == 0:
                    app_s = own
                else:
                    q_warm = rt.prefill_q_warm
                    if q_warm.count == p_len:
                        res_total = q_warm.res_total
                        res_const = q_warm.res_const
                    else:
                        res_total, res_const = q_warm.totals(prof, inst, warm=True)
                    alone = (res_total + res_const) + own
                    if prof.ttft_queue_c is None:
                        app_s = alone
                    else:
                        max_rc = res_const if res_const >= own_c else own_c
                        queued = res_total + batched + q_s + max_rc
                        app_s = alone if alone >= queued else queued
                p_s = app_s * p_win.correction
                if p_s <= ttft_slo:
                    served = True
                if p_s < min_p_s:
                    min_p_s = p_s
                d_tok = float(rt.decode_tokens if lite else dec_toks[iid])
                if d_tok < best_any_dtok or (
                    d_tok == best_any_dtok
                    and (p_s < best_any_ps or (p_s == best_any_ps and iid < best_any_iid))
                ):
                    best_any_dtok = d_tok
                    best_any_ps = p_s
                    best_any_iid = iid
                    best_any = inst
                    best_any_m = metrics
                if p_s <= max_p_s and (
                    d_tok < best_elig_dtok
                    or (
                        d_tok == best_elig_dtok
                        and (p_s < best_elig_ps or (p_s == best_elig_ps and iid < best_elig_iid))
                    )
                ):
                    best_elig_dtok = d_tok
                    best_elig_ps = p_s
                    best_elig_iid = iid
                    best_elig = inst
                    best_elig_m = metrics

            chosen: Instance | None
            if best_elig is not None:
                chosen = best_elig
                chosen_ps = best_elig_ps
                self._last_prefill_metrics = best_elig_m
            else:
                chosen = best_any
                chosen_ps = best_any_ps
                self._last_prefill_metrics = best_any_m
            if chosen is None:
                return super().place(request, exclude, seated)
            self._last_prefill_choice = (request.rid, chosen.iid, chosen_ps, min_p_s)
            request.borrowed = False
            if not served:
                self.unserved += 1
            return chosen

        d_entries = sim_mon._decode_entries
        if not d_entries:
            return super().place(request, exclude, seated)
        producer = request.prefill_instance
        skip_producer = producer is not None and len(d_entries) > 1
        tpot_slo = self.slo.tpot_s
        req_len = request.input_len + request.output_len
        dec_toks = mon._decode_tokens
        lite_d = sim_mon._lite_active

        best_dec_elig: Instance | None = None
        be_p0 = math.inf
        be_share = math.inf
        be_p1 = math.inf
        be_iid = ""
        best_dec_any: Instance | None = None
        ba_p0 = math.inf
        ba_p1 = math.inf
        ba_iid = ""
        matched_non_producer = False

        for iid, inst, rt, _prof, d_win in d_entries:
            if skip_producer and iid == producer:
                continue
            matched_non_producer = True
            unsynced = 0
            if rt.active_streams and rt.scheduled_steps > 0:
                dt = now - rt.cohort_synced_at
                if dt > 0.0 and rt.cohort_i0 > 0.0:
                    work = rt.step_progress_s + rt.cohort_rate * dt
                    if work >= rt.cohort_i0:
                        k_est = int(work / rt.cohort_i0)
                        if k_est > rt.scheduled_steps:
                            k_est = rt.scheduled_steps
                        unsynced = k_est * len(rt.active_streams)
            n_req = len(inst.decode) + 1
            if rt.dec_max_req and n_req > rt.dec_max_req:
                headroom = 0.0
            elif rt.inv_tpot_slope > 0.0:
                cap = rt.headroom_base - rt.headroom_step * n_req
                headroom = 0.0 if cap <= 0.0 else (cap if cap <= rt.dec_max_kv else rt.dec_max_kv)
            else:
                rem_t = tpot_slo / d_win.correction - (
                    rt.tpot_intercept + rt.tpot_req_slope * n_req
                )
                headroom = 0.0 if rem_t <= 0.0 else rt.dec_max_kv
            held = float((rt.decode_tokens if lite_d else dec_toks[iid]) + unsynced + req_len)
            p0 = 0.0 if not inst.prefill else float(inst.prefill_tokens())
            p1 = held - headroom
            if p0 < ba_p0 or (p0 == ba_p0 and (p1 < ba_p1 or (p1 == ba_p1 and iid < ba_iid))):
                ba_p0 = p0
                ba_p1 = p1
                ba_iid = iid
                best_dec_any = inst
            if p1 <= 0.0:
                share = math.inf if headroom <= 0.0 else held / headroom
                if p0 < be_p0 or (
                    p0 == be_p0
                    and (
                        share < be_share
                        or (share == be_share and (p1 < be_p1 or (p1 == be_p1 and iid < be_iid)))
                    )
                ):
                    be_p0 = p0
                    be_share = share
                    be_p1 = p1
                    be_iid = iid
                    best_dec_elig = inst

        if not matched_non_producer:
            return super().place(request, exclude, seated)
        if best_dec_elig is not None:
            return best_dec_elig
        self.unserved += 1
        return best_dec_any

    def cost(
        self,
        request: Request,
        inst: Instance,
        *,
        warm: bool = True,
        probation: Any = None,
    ) -> tuple[float, float]:
        """Return the placement cost tuple for `request` on engine `inst`."""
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

    def pool_load(self, role: Role) -> float:
        """Return the mean load across live engines in `role`."""
        sim_mon = self._sim_monitor
        if sim_mon is None or not sim_mon._lite_active or not self._fast_place_ready(None, None):
            return super().pool_load(role)
        if sim_mon._cached_role_epoch != sim_mon._role_epoch[0]:
            sim_mon._refresh_role_tuples()
        if role is Role.PREFILL:
            p_entries = sim_mon._prefill_entries
            if not p_entries:
                return 0.0
            now = self._sim_clock._now if self._sim_clock is not None else self._clock()
            ttft_s = self.slo.ttft_s
            total = 0.0
            for _iid, inst, rt, _prof, p_win in p_entries:
                p_len = len(inst.prefill)
                if p_len == 0:
                    resident = 0.0
                else:
                    q_warm = rt.prefill_q_warm
                    if q_warm.count == p_len:
                        res_t, res_c = q_warm.res_total, q_warm.res_const
                    else:
                        res_t, res_c = q_warm.totals(rt.profile, inst, warm=True)
                    resident = (res_t + res_c) * p_win.correction
                pw = rt.price_win
                span = now - pw.window_start
                mean_p = (
                    (pw.integral + pw.current * (now - pw.anchor)) / span
                    if span > 0.0
                    else pw.current
                )
                total += (resident if resident >= mean_p else mean_p) / ttft_s
            return total / len(p_entries)
        d_entries = sim_mon._decode_entries
        if not d_entries:
            return 0.0
        tpot_s = self.slo.tpot_s
        total_d = 0.0
        for iid, inst, rt, _prof, d_win in d_entries:
            if not inst.decode:
                continue
            obs = d_win.published
            if d_win.count == 0 and rt.dec_count == 0:
                gap = sim_mon.stalled_gap(iid)
                if gap > obs:
                    obs = gap
            floor_s = rt.tpot_intercept * d_win.correction
            if floor_s >= tpot_s:
                total_d += obs / tpot_s
            elif obs > floor_s:
                total_d += (obs - floor_s) / (tpot_s - floor_s)
        return total_d / len(d_entries)


class _ReqContext:
    """Mutable execution state for one simulated request across prefill, handoff, and decode."""

    __slots__ = (
        "admission_began_s",
        "admitted",
        "arrival",
        "base_output_len",
        "calibrated_due_s",
        "deadline_s",
        "decode_cache_held",
        "decode_iid",
        "decode_placed_at_s",
        "decode_placed_iid",
        "decode_rt",
        "decode_seat_at_s",
        "decode_seated",
        "decode_seated_at_s",
        "decode_started_on",
        "decode_tail_held",
        "finish_cursor",
        "finished",
        "first_token_at_s",
        "first_token_due_s",
        "index",
        "join_cursor",
        "last_token_at_s",
        "leg_began_at_s",
        "leg_began_iid",
        "placed_cached_tokens",
        "prefill_cache_held",
        "prefill_iid",
        "prefill_priced_s",
        "prefill_rt",
        "prefill_sent_on_rt",
        "prefill_started",
        "prefill_tail_held",
        "prefilled_at_s",
        "queue_wait_s",
        "request",
        "seat_deadline_handle",
        "served_prefill_s",
        "slot_wait_first_s",
    )

    def __init__(
        self,
        index: int,
        arrival: TraceArrival,
        request: Request,
        deadline_s: float,
        admission_began_s: float = 0.0,
        admitted: bool = False,
    ) -> None:
        self.index = index
        self.arrival = arrival
        self.request = request
        self.deadline_s = deadline_s
        self.admission_began_s = admission_began_s
        self.admitted = admitted
        self.queue_wait_s = 0.0
        self.prefill_iid: str | None = None
        self.decode_iid: str | None = None
        self.placed_cached_tokens = 0
        self.prefilled_at_s: float | None = None
        self.first_token_at_s: float | None = None
        self.slot_wait_first_s: float | None = None
        self.decode_seat_at_s: float | None = None
        self.decode_seated = False
        self.prefill_started = False
        self.prefill_cache_held = False
        self.decode_cache_held = False
        self.prefill_tail_held = 0
        self.decode_tail_held = 0
        self.finished = False
        self.prefill_priced_s = 0.0
        self.prefill_sent_on_rt = False
        self.decode_placed_iid = ""
        self.decode_placed_at_s = 0.0
        self.decode_seated_at_s = -1.0
        self.leg_began_iid = ""
        self.leg_began_at_s = -1.0
        self.first_token_due_s = 0.0
        self.calibrated_due_s = 0.0
        self.decode_started_on = ""
        self.last_token_at_s = 0.0
        self.served_prefill_s = 0.0
        self.prefill_rt: _EngineRuntime | None = None
        self.decode_rt: _EngineRuntime | None = None
        self.join_cursor = 0
        self.finish_cursor = -1
        self.base_output_len = 0
        self.seat_deadline_handle: EventHandle | None = None


@dataclass(slots=True)
class _EngineRuntime:
    """Per-engine prefill queue, slowdown window, and piecewise O(1) decode cohort state."""

    iid: str
    inst: Instance
    prefill_map: dict[str, Request]
    decode_map: dict[str, Request]
    profile: Profile
    cache_state: _EngineCache
    max_num_seqs: int
    kv_limit: int
    decode_win: _Window
    prefill_win: _PrefillWindow
    price_win: Any
    handoff_win: _Window
    slot_lead_win: _Window
    decoding_pair: list[int]
    decode_tokens: int = 0
    p2_decode_tokens: int = 0
    p2_active_streams: int = 0
    sent_delta: int = 0
    prefill_corr: float = 1.0
    dec_total_s: float = 0.0
    dec_count: int = 0
    dec_ratio_total: float = 0.0
    dec_ratio_count: int = 0
    dec_overlap: bool = False
    metrics_cache: dict[tuple[int, int, bool], tuple[float, float, float, float]] | None = None
    physical_cache: dict[tuple[int, int], tuple[float, float, float, float]] | None = None
    tpot_slope: float = 0.0
    tpot_req_slope: float = 0.0
    tpot_intercept: float = 0.0
    inv_tpot_slope: float = 0.0
    dec_max_req: int = 0
    pred_seat_limit: int = 0
    has_queue_c: bool = False
    dec_max_kv: float = math.inf
    headroom_base: float = 0.0
    headroom_step: float = 0.0
    cohort_due_s: float = math.inf
    cohort_seq: int = 0
    cohort_timer_gen: int = 0
    prefill_q_warm: _IncrementalPrefillQueue = field(default_factory=_IncrementalPrefillQueue)
    sent_prefills: int = 0
    sole_prefill_ctx: _ReqContext | None = None
    inflight_decode_ctxs: dict[str, _ReqContext] = field(default_factory=dict)
    warm_at: float = -math.inf
    served_began: float = -math.inf
    last_prefill_activity_s: float = -math.inf
    prefill_busy_until: float = 0.0
    prefill_batch_constant: float = 0.0
    active_prefills: int = 0
    slowdown_until: float = 0.0
    leftover_slowdown: float = 0.0
    slowdown_handle: EventHandle | None = None
    waiting_seats: deque[_ReqContext] = field(default_factory=deque)
    handoffs_inflight: int = 0
    pending_joins: deque[_ReqContext] = field(default_factory=deque)
    active_streams: set[_ReqContext] = field(default_factory=set)
    finish_heap: list[tuple[int, int, _ReqContext]] = field(default_factory=list)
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
    next_step_at_s: float = math.inf
    scheduled_steps: int = 0
    post_join_steps: int = 0
    cohort_handle: EventHandle | None = None

    @property
    def held_decode_seats(self) -> int:
        """Total decode execution seats currently held on the engine."""
        return len(self.active_streams) + len(self.pending_joins) + self.handoffs_inflight


class VirtualEnginePool:
    """Discrete-event fleet simulator that runs scheduling and role control on `VirtualClock`."""

    _FAST_ADMIT_OK = DecodeCheck(None, 0.0)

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
        self._default_first_token_bound: float | None = (
            self.kv_handoff.first_token_bound(config.first_token_timeout_s)
            if config.first_token_timeout_s > 0.0
            else None
        )

        self.profiles: ProfileStore = _SimProfileStore(
            Path("__simulation_profiles__.json"), load=False
        )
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
        sim_monitor = _SimMonitor(clock=self.clock, profiles=self.profiles)
        self.monitor: InstanceMonitor = sim_monitor
        self._sim_monitor = sim_monitor
        self._runtimes: dict[str, _EngineRuntime] = {}
        sim_monitor._runtimes_ref = self._runtimes
        sim_monitor._tpot_slo_s = self.slo.tpot_s
        self._homogeneous_profiles = isinstance(config.profile, Profile)
        self._template_profile: Profile = (
            config.profile
            if isinstance(config.profile, Profile)
            else next(iter(engine_profiles.values()))
        )
        self._template_kv_capacity: int = self._resolve_kv_capacity(self._template_profile)
        self._next_elastic_id = itertools.count(len(engine_iids))
        self._is_elastic = config.mode == "elastic"
        self._is_adaptive = config.mode in ("adaptive", "elastic")
        self._is_aggregated = config.mode == "aggregated"
        self._handoff_base_s = max(0.0, config.handoff_base_s)
        bw_term = (
            config.kv_bytes_per_token / (config.handoff_bandwidth_gb_s * 1.0e9)
            if config.kv_bytes_per_token > 0 and config.handoff_bandwidth_gb_s > 0.0
            else 0.0
        )
        self._handoff_per_tok_s = max(0.0, config.handoff_per_token_s + bw_term)
        for index, iid in enumerate(engine_iids):
            initial_role = self._initial_role(index)
            self.monitor.add(
                _SimInstance(
                    iid=iid,
                    url=f"sim://{iid}",
                    role=initial_role,
                    _token_map=self.monitor._decode_tokens,
                    _p2_token_map=self.monitor._p2_decode_tokens,
                    _role_epoch=sim_monitor._role_epoch,
                )
            )
            prof = engine_profiles[iid]
            kv_limit = prof.decode_token_limit or capacities[iid]
            inv_slope = 1.0 / prof.tpot_slope if prof.tpot_slope > 0.0 else 0.0
            inst_obj = sim_monitor.instances[iid]
            self._runtimes[iid] = _EngineRuntime(
                iid=iid,
                inst=inst_obj,
                prefill_map=inst_obj.prefill,
                decode_map=inst_obj.decode,
                profile=prof,
                cache_state=self.cache._engines[iid],
                max_num_seqs=config.max_num_seqs,
                kv_limit=kv_limit,
                decode_win=sim_monitor._windows[iid],
                prefill_win=sim_monitor._prefill_windows[iid],
                price_win=sim_monitor._prices[iid],
                handoff_win=sim_monitor._handoffs[iid],
                slot_lead_win=sim_monitor._slot_leads[iid],
                decoding_pair=sim_monitor._decoding[iid],
                metrics_cache=(prof._metrics_cache if isinstance(prof, _CachedProfile) else None),
                physical_cache=(prof._physical_cache if isinstance(prof, _CachedProfile) else None),
                tpot_slope=prof.tpot_slope,
                tpot_req_slope=prof.tpot_request_slope,
                tpot_intercept=prof.tpot_intercept,
                inv_tpot_slope=inv_slope,
                dec_max_req=prof.decode_max_requests or 0,
                has_queue_c=prof.ttft_queue_c is not None,
                dec_max_kv=(
                    float(prof.decode_max_kv_tokens)
                    if prof.decode_max_kv_tokens is not None
                    else math.inf
                ),
                headroom_base=(self.slo.tpot_s - prof.tpot_intercept) * inv_slope,
                headroom_step=prof.tpot_request_slope * inv_slope,
            )

        self._max_num_seqs = dict.fromkeys(engine_iids, config.max_num_seqs)
        sim_monitor._seq_limits = self._max_num_seqs
        self.monitor.sequence_limit = lambda iid: self._max_num_seqs.get(iid, 0)

        min_prefill, min_decode, pinned = self._role_bounds(engine_iids)
        sim_scheduler = _SimScheduler(
            self.monitor,
            self.profiles,
            self.slo,
            config.thresholds,
            clock=self.clock,
            pinned=pinned,
            min_prefill=min_prefill,
            min_decode=min_decode,
            advisory=not self._is_adaptive,
            outcome_bucket_s=config.monitor_interval_s,
            outcome_retained_s=4.0 * config.reactive_window_s,
            prefill_on_decode=config.prefill_on_decode and config.mode != "aggregated",
            health=DriftTracker(clock=self.clock),
        )
        self.scheduler: GlobalScheduler = sim_scheduler
        self._sim_scheduler = sim_scheduler
        sim_scheduler._profile_map = dict(engine_profiles)
        sim_scheduler._runtimes_map = self._runtimes
        sim_monitor._sim_scheduler = sim_scheduler
        self.scheduler.recheck_cache_evidence = self._recheck_cache_evidence

        p_bounds = [
            p.prefill_max_tokens
            for p in engine_profiles.values()
            if p.prefill_max_tokens is not None
        ]
        kv_bounds = [
            b
            for p in engine_profiles.values()
            for b in (p.decode_max_kv_tokens, p.kv_capacity_tokens)
            if b is not None
        ]
        self._domain_max_input: int | None = min(p_bounds) if p_bounds else None
        self._domain_max_kv: int | None = min(kv_bounds) if kv_bounds else None

        self._producer_generations: dict[str, int] = dict.fromkeys(engine_iids, 0)
        self._consumer_received: dict[str, dict[str, int]] = {iid: {} for iid in engine_iids}
        role_model = self.role_switcher.model
        self.scheduler.availability.roles_bound = role_model is not RoleModel.ROUTER
        if role_model is RoleModel.FIXED and self._is_adaptive:
            self.scheduler.pinned = frozenset(engine_iids)
        elif role_model is RoleModel.ENGINE and self._is_adaptive:
            self.scheduler.switch_requires_idle = self.role_switcher.requires_idle
            self.scheduler.stale_handoff = self._stale_handoff

        if self._is_elastic:
            base_auto = config.autoscaling or AutoscalingConfig(advisory=False)
            eff_min = (
                config.min_engines
                if config.min_engines is not None
                else (base_auto.min_engines or max(2, min_prefill + min_decode))
            )
            eff_max = (
                config.max_engines
                if config.max_engines is not None
                else (base_auto.max_engines or max(config.num_engines, eff_min))
            )
            auto_cfg = replace(
                base_auto,
                advisory=False,
                min_engines=eff_min,
                max_engines=eff_max,
            )
            self.autoscaling: AutoscalingPolicy | None = AutoscalingPolicy(
                auto_cfg, clock=self.clock
            )
        else:
            self.autoscaling = (
                AutoscalingPolicy(config.autoscaling, clock=self.clock)
                if config.autoscaling is not None
                else None
            )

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
            autoscaling=self.autoscaling,
        )
        self.scheduler.switch_hold_s = 3.0 * config.reactive_step_s
        self.scheduler.output_estimator = lambda: _wanted_output_len
        self.controller.demand.output_estimator = lambda: _wanted_output_len  # type: ignore[method-assign]
        self.scheduler.slot_wait = self._slot_wait_s
        self.scheduler.ttft_margin = config.admission_margin

        self._lite_monitor = (
            not self.scheduler.prefill_on_decode
            and config.mode != "aggregated"
            and not self.kv_handoff.concurrent
        )
        sim_monitor._lite_active = self._lite_monitor
        if self._lite_monitor:
            for rt_init in self._runtimes.values():
                if isinstance(rt_init.inst, _SimInstance):
                    rt_init.inst._rt = rt_init
        self._queues_enabled = config.queue_capacity > 0
        self._ttft_budget = self.slo.ttft_s * (1.0 + config.admission_margin)
        self._single_leg_min_out = (
            0
            if (self.kv_handoff.concurrent or self.kv_handoff.staged)
            else self.kv_handoff.min_output_tokens
        )
        self._block_size = config.block_size
        self._ever_had_hashes = False
        self._last_cache_check: tuple[str, int] = ("", -1)
        self._completed_count = 0
        self._sample_epoch = 0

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
        self._sim_monitor._has_queue_waiters = self._any_queue_waiters

        self._input_lengths: deque[tuple[float, int]] = deque()
        self._input_lengths_sum = 0
        self._request_hashes: dict[str, tuple[int, ...]] = {}
        self._inflight = 0
        self._active_requests = 0
        self._active_kv_bound = 0
        self._decode_seat_limits = {iid: self._decode_seats(iid) for iid in engine_iids}
        for iid, rt in self._runtimes.items():
            rt.pred_seat_limit = self._decode_seat_limits[iid]
        self._last_admit_rt: _EngineRuntime | None = None
        self._min_decode_seat_limit = min(
            (lim for lim in self._decode_seat_limits.values() if lim > 0),
            default=0,
        )
        self._min_seq_limit = min(
            (lim for lim in self._max_num_seqs.values() if lim > 0),
            default=0,
        )
        first_iid = engine_iids[0]
        first_prof = self._runtimes[first_iid].profile
        first_max_req = first_prof.decode_max_requests
        if first_max_req is None:
            self._homo_decode_unbounded = True
            self._homo_decode_slot = 0
            self._homo_decode_tok = math.inf
        else:
            self._homo_decode_unbounded = False
            first_seat = self._decode_seat_limits[first_iid]
            self._homo_decode_slot = (
                min(first_max_req, first_seat) if first_seat > 0 else first_max_req
            )
            first_tok_lim = first_prof.decode_token_limit
            self._homo_decode_tok = math.inf if first_tok_lim is None else float(first_tok_lim)
        self._next_index = itertools.count()
        self._stream_pending = False
        self._monitor_handle: EventHandle | None = None
        self._urgent_handle: EventHandle | None = None
        self._switching_count = 0
        self._cb_prefill_complete = self._on_prefill_complete
        self._cb_handoff_complete = self._on_handoff_complete
        self._cb_cohort_timer = self._on_cohort_timer
        self._cb_monitor_tick = self._on_monitor_tick
        self._cb_urgent_control = self._on_urgent_control
        self._cb_slowdown_end = self._on_slowdown_end
        self._fast_heap: list[tuple[float, int, int, Any, Any]] = []
        self._runtimes_tup = tuple(self._runtimes.values())
        sim_monitor._refresh_all_headrooms()
        self._cohort_min_due = math.inf
        self._cohort_min_seq = 0
        self._cohort_min_rt: _EngineRuntime | None = None
        self._cohort_dirty = False
        self._in_fast_run = False
        self._next_seq = self.loop._sequence.__next__
        self._is_predictive = config.admission == "predictive"
        self._booting_engines: dict[str, EventHandle] = {}
        self._elastic_draining: set[str] = set()
        self._scale_up_events = 0
        self._scale_down_events = 0
        self._active_engine_seconds = 0.0
        self._gpu_clock_at: float | None = None
        self._current_billed_engines = len(engine_iids)
        self._peak_active_engines = len(engine_iids)
        if self._is_adaptive:
            self._install_demand_memoizer()
            open_fleet(self.scheduler, config.opening_prefill)
            if role_model is RoleModel.ENGINE:
                self.scheduler.on_flip = self._on_engine_flip
        self._opening_split = (
            (config.num_engines, 0)
            if config.mode == "aggregated"
            else (
                len(self.monitor.pool(Role.PREFILL)),
                len(self.monitor.pool(Role.DECODE)),
            )
        )
        self._fast_steady = False
        self._refresh_fast_steady()

        self.above_measured_requests = 0
        self.above_measured_prefill_share = 0
        self.out_of_domain_requests = 0
        self.out_of_domain_reasons: Counter[str] = Counter()
        self._refusal_reasons: Counter[str] = Counter()
        self._retain_outcomes = bool(config.retain_outcomes)
        self._sum_completed = 0
        self._sum_refused = 0
        self._sum_expired = 0
        self._sum_within_slo = 0
        self._sum_completed_tokens = 0
        self._sum_goodput_tokens = 0
        self._sum_cache_hits = 0
        self._sum_cached_prefix_tokens = 0
        self._outcomes_list: list[RequestOutcome | None] = []
        self._outcomes_extra: dict[int, RequestOutcome] = {}
        self._outcomes_win = self.scheduler.outcomes
        self._outcome_bucket_s = self._outcomes_win.bucket_s
        self._outcome_cur_idx = -1_000_000_000
        self._outcome_cur_bucket: list[int] | None = None
        self._obs_decode_add: Callable[..., Any] = self.controller.demand.observed_decode.add
        self._arrivals_add: Callable[..., Any] = self.controller.demand.arrivals.add
        self._exp_decode_add: Callable[..., Any] = self.controller.demand.expected_decode.add
        self._p01_arrivals_add: Callable[..., Any] | None = (
            self.controller.demand.p01_arrivals.add
            if self.controller.demand.p01_arrivals is not None
            else None
        )
        self._p01_exp_decode_add: Callable[..., Any] | None = (
            self.controller.demand.p01_expected_decode.add
            if self.controller.demand.p01_expected_decode is not None
            else None
        )
        self._last_cold_in_tok = -1
        self._last_cold_metrics: tuple[float, float, float, float] | None = None
        self._last_cold_arrival: Arrival | None = None
        self._ctx_pool: list[_ReqContext] = []
        self._req_timeout_s = config.request_timeout_s
        self._split_timeline: list[SplitSample] = []
        self._offered = 0
        self._first_arrival_s: float | None = None
        self._last_finish_s = 0.0

    def _refresh_fast_steady(self) -> None:
        self._fast_steady = (
            self._lite_monitor
            and not self._queues_enabled
            and self._homogeneous_profiles
            and self._switching_count == 0
            and not self._sim_monitor._seat_overflow_engines
            and self._sim_scheduler._fast_place_ready(None, None)
        )

    def submit(self, arrival: TraceArrival, *, index: int | None = None) -> None:
        """Schedule one arrival onto the virtual event loop."""
        req_index = next(self._next_index) if index is None else index
        when_s = max(self.clock.now, arrival.at_s)
        self.loop.at(when_s, self._handle_arrival, req_index, arrival)
        self._ensure_monitor()

    def run(self, arrivals: Iterable[TraceArrival] = ()) -> SimulationResult:
        """Stream all arrivals through the virtual engine pool until every request drains."""
        it = iter(arrivals)
        next_arr: TraceArrival | None = next(it, None)
        loop_heap = self.loop._heap
        fast_heap = self._fast_heap
        if next_arr is None and not loop_heap and not fast_heap:
            return self.result()

        heappop = heapq.heappop
        clock = self.clock
        next_idx = self._next_index.__next__
        handle_arrival = self._handle_arrival
        handle_steady = self._handle_arrival_steady
        on_prefill_fast = self._on_prefill_complete
        on_handoff_fast = self._on_handoff_complete
        on_cohort_fast = self._on_cohort_timer
        rts_tup = self._runtimes_tup
        is_elastic = self._is_elastic
        inf = math.inf
        executed = 0
        self._in_fast_run = True
        was_gc = gc.isenabled()
        if was_gc:
            gc.disable()
        try:
            while True:
                while loop_heap and loop_heap[0][2].cancelled:
                    heappop(loop_heap)
                    if self.loop._active_count > 0:
                        self.loop._active_count -= 1

                if self._cohort_dirty:
                    if is_elastic:
                        rts_tup = self._runtimes_tup
                    best_due = inf
                    best_seq = 0
                    best_rt: _EngineRuntime | None = None
                    for r_cand in rts_tup:
                        d_s = r_cand.cohort_due_s
                        if d_s < best_due or (
                            d_s < inf and d_s == best_due and r_cand.cohort_seq < best_seq
                        ):
                            best_due = d_s
                            best_seq = r_cand.cohort_seq
                            best_rt = r_cand
                    self._cohort_min_due = best_due
                    self._cohort_min_seq = best_seq
                    self._cohort_min_rt = best_rt
                    self._cohort_dirty = False

                cohort_t = self._cohort_min_due
                if next_arr is None and not fast_heap and not loop_heap and cohort_t == inf:
                    break

                fast_t = fast_heap[0][0] if fast_heap else inf
                loop_t = loop_heap[0][0] if loop_heap else inf
                heap_min_t = fast_t if fast_t <= loop_t else loop_t
                min_heap_t = cohort_t if cohort_t < heap_min_t else heap_min_t

                if next_arr is not None:
                    arr_at = next_arr.at_s if next_arr.at_s >= clock._now else clock._now
                    if arr_at <= min_heap_t:
                        clock._now = arr_at
                        executed += 1
                        idx = next_idx()
                        cur_arr = next_arr
                        next_arr = next(it, None)
                        self._stream_pending = next_arr is not None
                        if self._fast_steady:
                            handle_steady(idx, cur_arr, arr_at)
                        else:
                            handle_arrival(idx, cur_arr)
                        continue

                self._stream_pending = next_arr is not None
                cohort_rt = self._cohort_min_rt
                if cohort_rt is not None and cohort_t < heap_min_t:
                    cohort_rt.cohort_due_s = inf
                    self._cohort_dirty = True
                    clock._now = cohort_t
                    executed += 1
                    on_cohort_fast(cohort_rt)
                elif fast_t < cohort_t and fast_t < loop_t:
                    when_s, _, kind, obj_a, obj_b = heappop(fast_heap)
                    clock._now = when_s
                    executed += 1
                    if kind == 0:
                        on_prefill_fast(obj_a, obj_b.iid, obj_a.served_prefill_s, obj_b)
                    else:
                        on_handoff_fast(obj_a, obj_b.iid, obj_b)
                elif (
                    cohort_rt is not None
                    and cohort_t < inf
                    and (
                        not fast_heap
                        or cohort_t < fast_t
                        or (cohort_t == fast_t and self._cohort_min_seq < fast_heap[0][1])
                    )
                    and (
                        not loop_heap
                        or cohort_t < loop_t
                        or (cohort_t == loop_t and self._cohort_min_seq < loop_heap[0][1])
                    )
                ):
                    cohort_rt.cohort_due_s = inf
                    self._cohort_dirty = True
                    clock._now = cohort_t
                    executed += 1
                    on_cohort_fast(cohort_rt)
                elif fast_heap and (
                    not loop_heap
                    or (fast_t < loop_t)
                    or (fast_t == loop_t and fast_heap[0][1] < loop_heap[0][1])
                ):
                    when_s, _, kind, obj_a, obj_b = heappop(fast_heap)
                    clock._now = when_s
                    executed += 1
                    if kind == 0:
                        on_prefill_fast(obj_a, obj_b.iid, obj_a.served_prefill_s, obj_b)
                    else:
                        on_handoff_fast(obj_a, obj_b.iid, obj_b)
                else:
                    when_s, _, handle = heappop(loop_heap)
                    if self.loop._active_count > 0:
                        self.loop._active_count -= 1
                    clock._now = when_s
                    executed += 1
                    args = handle.args
                    handle.args = ()
                    handle.callback(*args)
        finally:
            if was_gc:
                gc.enable()
            self._in_fast_run = False
            self._stream_pending = False
            self.loop.executed_events += executed
            if self._lite_monitor:
                self._flush_lite_counters()

        return self.result()

    def _flush_lite_counters(self) -> None:
        mon = self._sim_monitor
        mon._flush_decode_wins()
        for r in self._runtimes_tup:
            iid = r.iid
            if r.sent_delta:
                mon.requests_sent[iid] += r.sent_delta
                r.sent_delta = 0
            mon._decode_tokens[iid] = r.decode_tokens
            if r.p2_decode_tokens:
                mon._p2_decode_tokens[iid] = r.p2_decode_tokens
            elif iid in mon._p2_decode_tokens:
                mon._p2_decode_tokens[iid] = 0
            if r.last_prefill_activity_s > -math.inf:
                mon._last_prefill_activity[iid] = r.last_prefill_activity_s

    def _store_outcome(self, idx: int, outcome: RequestOutcome) -> None:
        out_list = self._outcomes_list
        n_out = len(out_list)
        if 0 <= idx < n_out:
            out_list[idx] = outcome
        elif 0 <= idx < n_out + 4096:
            if idx > n_out:
                out_list.extend([None] * (idx - n_out))
            out_list.append(outcome)
        else:
            self._outcomes_extra[idx] = outcome

    def result(self) -> SimulationResult:
        """Compile and return aggregate counters, role timeline, and request outcomes."""
        if self._lite_monitor:
            self._flush_lite_counters()
        if not self._retain_outcomes:
            ordered: tuple[RequestOutcome, ...] = ()
            completed = self._sum_completed
            refused = self._sum_refused
            expired = self._sum_expired
            within_slo = self._sum_within_slo
            completed_tokens = self._sum_completed_tokens
            goodput_tokens = self._sum_goodput_tokens
            cache_hits = self._sum_cache_hits
            cached_prefix_tokens = self._sum_cached_prefix_tokens
        else:
            if not self._outcomes_extra:
                out_l = self._outcomes_list
                if len(out_l) == self._offered and None not in out_l:
                    ordered = tuple(out_l)  # type: ignore[arg-type]
                else:
                    ordered = tuple(item for item in out_l if item is not None)
            else:
                dense = {
                    idx: item for idx, item in enumerate(self._outcomes_list) if item is not None
                }
                merged = {**self._outcomes_extra, **dense}
                ordered = tuple(merged[idx] for idx in sorted(merged))
            completed = 0
            refused = 0
            expired = 0
            within_slo = 0
            completed_tokens = 0
            goodput_tokens = 0
            cache_hits = 0
            cached_prefix_tokens = 0
            for item in ordered:
                c_tok = item[9]
                if c_tok > 0:
                    cache_hits += 1
                    cached_prefix_tokens += c_tok
                term = item[11]
                if term == "completed":
                    completed += 1
                    out_t = item[7]
                    completed_tokens += out_t
                    if item[19]:
                        within_slo += 1
                        goodput_tokens += out_t
                elif term == "refused":
                    refused += 1
                elif term == "expired":
                    expired += 1
        attainment = within_slo / self._offered if self._offered > 0 else 0.0
        start_s = 0.0 if self._first_arrival_s is None else self._first_arrival_s
        duration_s = max(0.0, self._last_finish_s - start_s)
        if self._gpu_clock_at is None:
            engine_seconds = float(self.config.num_engines) * duration_s
        else:
            self._advance_billed_time(self._last_finish_s)
            engine_seconds = self._active_engine_seconds
        mean_active_engines = (
            engine_seconds / duration_s if duration_s > 0.0 else float(len(self._runtimes))
        )
        active_gpu_hours = (engine_seconds * self.config.tp_size) / 3600.0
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
            active_gpu_hours=active_gpu_hours,
            mean_active_engines=mean_active_engines,
            peak_active_engines=self._peak_active_engines,
            scale_up_events=self._scale_up_events,
            scale_down_events=self._scale_down_events,
        )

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
            self._cb_monitor_tick,
        )

    def _arm_urgent_control(self) -> None:
        if not self._is_adaptive:
            return
        if self._urgent_handle is not None and not self._urgent_handle.cancelled:
            return
        self._urgent_handle = self.loop.after(0.0, self._cb_urgent_control)

    def _on_urgent_control(self) -> None:
        self._urgent_handle = None
        if not self._is_adaptive:
            return
        self._sync_all_cohorts(materialize=False)
        self._run_controller(urgent=True, scheduled=False)
        self._refresh_fast_steady()
        self._rearm_urgent_if_pending()
        self._notify_queues()

    def _on_monitor_tick(self) -> None:
        self._monitor_handle = None
        now = self.clock._now
        self._sync_all_cohorts(materialize=False)
        urgent = self.controller.prefill_risk_pending or self.controller.decode_risk_pending
        if (
            self._fast_steady
            and not urgent
            and self._urgent_handle is None
            and (not self._is_adaptive or now - self.controller._last_step < self.controller.step_s)
        ):
            sim_mon = self._sim_monitor
            if sim_mon._cached_role_epoch != sim_mon._role_epoch[0]:
                sim_mon._refresh_role_tuples()
            p_n = len(sim_mon._prefill_entries)
            d_n = len(sim_mon._decode_entries)
            if p_n >= self.scheduler.min_prefill and d_n >= self.scheduler.min_decode:
                p_load = self._sim_scheduler.pool_load(Role.PREFILL)
                d_load = self._sim_scheduler.pool_load(Role.DECODE)
                if self._is_adaptive:
                    self.controller.sample()
                    self._sample_epoch += 1
                    self.scheduler.roles.observe_control_load(p_load, d_load)
                sim_mon.roll_interval()
                active_p = 0
                active_d = 0
                for rt_i in self._runtimes_tup:
                    active_p += rt_i.active_prefills
                    active_d += (
                        len(rt_i.active_streams) + len(rt_i.pending_joins) + rt_i.handoffs_inflight
                    )
                self._split_timeline.append(
                    SplitSample(
                        now,
                        p_n,
                        d_n,
                        p_load,
                        d_load,
                        active_p,
                        active_d,
                        self.cache._total_evictions,
                    )
                )
                if self._stream_pending or self._active_requests > 0:
                    self._monitor_handle = self.loop._at_fast(
                        now + self.config.monitor_interval_s,
                        self._cb_monitor_tick,
                    )
                return

        if self._urgent_handle is not None:
            self.loop.cancel(self._urgent_handle)
            self._urgent_handle = None
        self._run_controller(urgent=urgent, scheduled=True)
        self.scheduler.health_pass()
        self._sim_scheduler._has_probation = bool(
            self.scheduler.health is not None
            and self.scheduler.health._engines
            and self.scheduler.health.probation_set()
        )
        self.scheduler.roles.settle_drains()
        if self._elastic_draining:
            self._settle_elastic_drains()
        self.monitor.roll_interval()
        self._refresh_idle_stale_consumers()
        self.scheduler.refresh_floor_state()
        self._refresh_fast_steady()
        self._record_split_sample(now)
        self._rearm_urgent_if_pending()
        if self._any_queue_waiters() or not self._has_active_work():
            self._notify_queues()
        if self._has_active_work():
            self._monitor_handle = self.loop._at_fast(
                now + self.config.monitor_interval_s,
                self._cb_monitor_tick,
            )
        elif self._booting_engines:
            self._cancel_pending_boots()

    def _install_demand_memoizer(self) -> None:
        demand = self.controller.demand
        sim_mon = self._sim_monitor
        clock = self.clock

        def accelerate_window(win: Any) -> None:
            orig_add = win.add
            orig_replace = win.replace
            orig_clear = win.clear
            orig_prune = win.prune
            orig_cut = win._cut
            orig_count = win.count
            bucket_s = win.bucket_s
            retention_steps = math.ceil(win.retained_s / bucket_s)
            max_shapes = win.max_shapes
            merge_fn = win._merge
            buckets = win._buckets
            overflow_map = win._overflow
            totals = win._totals
            floor = math.floor

            cur_idx = -1_000_000_000
            cur_bucket: dict[Any, Any] | None = None
            cur_overflow: Cohort[Any] | None = None
            last_val: Any = object()
            last_row: Any = None
            last_seen = -math.inf
            mut_epoch = 0
            rows_stamp: tuple[float, int] = (-1.0, -1)
            rows_memo: dict[float | None, tuple[Any, ...]] = {}

            def fast_add(value: Any, at: float | None = None) -> Any:
                nonlocal cur_idx, cur_bucket, cur_overflow, last_val, last_row, last_seen, mut_epoch
                mut_epoch += 1
                now = clock._now
                seen = now if at is None else at
                if seen == now and seen >= last_seen and seen >= 0.0:
                    idx = int(seen / bucket_s)
                    if idx != cur_idx or cur_bucket is None:
                        if idx > win._head:
                            orig_prune(seen)
                        if idx >= win._head - retention_steps:
                            b = buckets.get(idx)
                            if b is None:
                                b = {}
                                buckets[idx] = b
                                totals[idx] = 0
                            cur_idx = idx
                            cur_bucket = b
                            cur_overflow = overflow_map.get(idx)
                            last_row = None
                    if idx == cur_idx and cur_bucket is not None:
                        if value == last_val and last_row is not None:
                            totals[idx] += 1
                            last_row.count += 1
                            t_arr = last_row.times
                            if t_arr is None:
                                last_row.times = array("d", (last_row.first, seen))
                            else:
                                t_arr.append(seen)
                            last_row.last = seen
                            last_seen = seen
                            return last_row
                        row = cur_bucket.get(value)
                        if row is not None:
                            totals[idx] += 1
                            row.count += 1
                            t_arr = row.times
                            if t_arr is None:
                                row.times = array("d", (row.first, seen))
                            else:
                                t_arr.append(seen)
                            row.last = seen
                            last_val = value
                            last_row = row
                            last_seen = seen
                            return row
                        if len(cur_bucket) < max_shapes:
                            totals[idx] += 1
                            row = Cohort(value, seen, seen)
                            cur_bucket[value] = row
                            last_val = value
                            last_row = row
                            last_seen = seen
                            return row
                        totals[idx] += 1
                        ov = cur_overflow
                        if ov is None:
                            ov = Cohort(value, seen, seen, overflow=True)
                            overflow_map[idx] = ov
                            cur_overflow = ov
                            last_seen = seen
                            return ov
                        ov.value = merge_fn(ov.value, value)
                        ov.count += 1
                        t_ov = ov.times
                        if t_ov is None:
                            ov.times = array("d", (ov.first, seen))
                        else:
                            t_ov.append(seen)
                        ov.last = seen
                        last_seen = seen
                        return ov
                cur_bucket = None
                cur_overflow = None
                last_row = None
                return orig_add(value, at=at)

            def fast_replace(row: Any, value: Any, *, at: float) -> Any:
                nonlocal cur_bucket, cur_overflow, last_row, mut_epoch
                mut_epoch += 1
                cur_bucket = None
                cur_overflow = None
                last_row = None
                return orig_replace(row, value, at=at)

            def fast_clear() -> None:
                nonlocal cur_idx, cur_bucket, cur_overflow, last_row, last_seen, mut_epoch
                mut_epoch += 1
                cur_idx = -1_000_000_000
                cur_bucket = None
                cur_overflow = None
                last_row = None
                last_seen = -math.inf
                rows_memo.clear()
                orig_clear()

            def fast_rows(since: float | None = None) -> Any:
                nonlocal rows_stamp
                now = clock._now
                stamp = (now, mut_epoch)
                if stamp != rows_stamp:
                    rows_stamp = stamp
                    rows_memo.clear()
                else:
                    cached_tup = rows_memo.get(since)
                    if cached_tup is not None:
                        return iter(cached_tup)
                idx_now = int(now / bucket_s) if now >= 0.0 else floor(now / bucket_s)
                if idx_now > win._head:
                    orig_prune(now)
                cutoff = now - win.retained_s if since is None else since
                position = cutoff / bucket_s
                out: list[Any] = []
                ext = out.extend
                if not overflow_map:
                    for index, bucket in buckets.items():
                        if index > position:
                            ext(bucket.values())
                        elif index + 1 > position:
                            ext(orig_cut(index, cutoff))
                else:
                    append = out.append
                    get_ov = overflow_map.get
                    for index, bucket in buckets.items():
                        if index > position:
                            ext(bucket.values())
                            ov = get_ov(index)
                            if ov is not None:
                                append(ov)
                        elif index + 1 > position:
                            ext(orig_cut(index, cutoff))
                res_tup = tuple(out)
                if len(rows_memo) < 8:
                    rows_memo[since] = res_tup
                return iter(res_tup)

            def fast_count(since: float | None = None) -> int:
                now = clock._now
                idx_now = int(now / bucket_s) if now >= 0.0 else floor(now / bucket_s)
                if idx_now > win._head:
                    orig_prune(now)
                cutoff = now - win.retained_s if since is None else since
                pos = cutoff / bucket_s
                if not math.isfinite(pos):
                    return int(orig_count(since))
                edge = floor(pos)
                min_retained = win._head - retention_steps
                if edge <= min_retained:
                    total = sum(totals.values())
                    if edge == min_retained and edge in totals:
                        total -= totals[edge]
                else:
                    total = sum(c for idx, c in totals.items() if idx > edge)
                if edge in buckets:
                    for row in orig_cut(edge, cutoff):
                        total += row.count
                return total

            win.add = fast_add
            win.replace = fast_replace
            win.clear = fast_clear
            win.rows = fast_rows
            win.count = fast_count

        for target_win in (
            demand.arrivals,
            demand.expected_decode,
            demand.observed_decode,
            demand.residency,
        ):
            accelerate_window(target_win)
        for p01_win in (
            demand.p01_arrivals,
            demand.p01_expected_decode,
            demand.p01_residency,
        ):
            if p01_win is not None:
                accelerate_window(p01_win)

        first_dec_max_req = next(iter(self._runtimes.values())).dec_max_req
        scorer = self.controller.scorer
        orig_wait_ratios = scorer.decode_wait_ratios
        orig_capture = scorer.capture

        def fast_decode_wait_ratios(
            decodes: Iterable[int], refused_s: float = 0.0, refused_span_s: float = 0.0
        ) -> tuple[tuple[int, float], ...]:
            dec_tup = tuple(decodes)
            if (
                self._fast_steady
                and not self._homo_decode_unbounded
                and first_dec_max_req > 0
                and dec_tup
            ):
                min_dec = min(dec_tup)
                if min_dec > 0:
                    if sim_mon._cached_role_epoch != sim_mon._role_epoch[0]:
                        sim_mon._refresh_role_tuples()
                    cur_dec = len(sim_mon._decode_entries)
                    n_refused = (
                        len(self.scheduler.slot_refusals._rows)
                        if refused_s > 0.0 and self.scheduler.slot_refusals._rows
                        else 0
                    )
                    total_active = (
                        sim_mon._decode_total
                        + sim_mon._prefill_total
                        + len(sim_mon.waiting)
                        + n_refused
                    )
                    if cur_dec > 0 and min_dec * first_dec_max_req >= total_active:
                        handoff = self.scheduler.handoff_s() * cur_dec / self.scheduler.slo.ttft_s
                        return tuple((d, handoff / d) for d in dec_tup)
            return orig_wait_ratios(dec_tup, refused_s=refused_s, refused_span_s=refused_span_s)

        all_profiles_tup = tuple(rt.profile for rt in self._runtimes.values())
        n_total_engines = len(all_profiles_tup)
        homogeneous_split_cache: dict[int, tuple[tuple[int, tuple[Profile, ...]], ...]] = {}
        if self._homogeneous_profiles:
            for cp in range(1, n_total_engines):
                homogeneous_split_cache[cp] = tuple(
                    (p_cand, all_profiles_tup if abs(p_cand - cp) <= 1 else ())
                    for p_cand in range(1, n_total_engines)
                )

        def fast_capture(
            now: float,
            dem: Demand,
            *,
            utilization: float,
            observed_load: tuple[float, float],
            estimates: Any = None,
            correction: float | None = None,
            window_s: float | None = None,
            step_s: float | None = None,
            resident_s: float | None = None,
            prefills: Collection[int] | None = None,
            refused_span_s: float = 0.0,
        ) -> Any:
            if (
                not self._is_elastic
                and self._fast_steady
                and not sim_mon.waiting
                and prefills is None
            ):
                if sim_mon._cached_role_epoch != sim_mon._role_epoch[0]:
                    sim_mon._refresh_role_tuples()
                p_entries = sim_mon._prefill_entries
                d_entries = sim_mon._decode_entries
                cur_p = len(p_entries)
                cur_d = len(d_entries)
                if cur_p + cur_d == n_total_engines and cur_p in homogeneous_split_cache:
                    resident_prefill = 0.0
                    pending_shapes_list: list[tuple[int, int]] = []
                    pending_tok_sum = 0.0
                    for _iid, p_inst, p_rt, _prof, p_win in p_entries:
                        p_len = len(p_inst.prefill)
                        if p_len:
                            q_warm = p_rt.prefill_q_warm
                            if q_warm.count == p_len:
                                res_t, res_c = q_warm.res_total, q_warm.res_const
                            else:
                                res_t, res_c = q_warm.totals(p_rt.profile, p_inst, warm=True)
                            resident_prefill += (res_t + res_c) * p_win.correction
                            for r in p_inst.prefill.values():
                                out_l = r.wanted_len if r.wanted_len > 0 else 0
                                pending_shapes_list.append((r.input_len, out_l))
                                pending_tok_sum += r.input_len + out_l * 0.5
                    seated_requests = 0
                    seated_tokens = 0
                    active_dec_insts = 0
                    resident_covered = True
                    for _d_iid, d_inst, d_rt, _prof, _d_win in d_entries:
                        d_cnt = len(d_inst.decode)
                        if d_cnt:
                            active_dec_insts += 1
                            d_tok = d_rt.decode_tokens
                            seated_requests += d_cnt
                            seated_tokens += d_tok
                            if resident_covered and not d_rt.profile.covers_decode(d_cnt, d_tok):
                                resident_covered = False
                    prof_opts = homogeneous_split_cache[cur_p]
                    eff_corr = demand._decode_correction() if correction is None else correction
                    if window_s is not None and step_s is not None:
                        p_iids_map: dict[int, set[str] | None] = {}
                        if self._ever_had_hashes:
                            base_p = {iid for iid, _i, _r, _p, _w in p_entries}
                            p_iids_map[cur_p] = base_p
                            if cur_p + 1 < n_total_engines:
                                d_up, _ = self.scheduler.roles.planned_donor(Role.PREFILL)
                                p_iids_map[cur_p + 1] = (
                                    {*base_p, d_up.iid} if d_up is not None else base_p
                                )
                            if cur_p - 1 >= 1:
                                d_dn, _ = self.scheduler.roles.planned_donor(Role.DECODE)
                                p_iids_map[cur_p - 1] = (
                                    base_p - {d_dn.iid} if d_dn is not None else base_p
                                )
                        dem_opts = tuple(
                            (
                                p_cand,
                                demand.price_profiles(
                                    now,
                                    window_s=window_s,
                                    step_s=step_s,
                                    profiles=rows,
                                    estimates=estimates,
                                    correction=eff_corr,
                                    prefill_iids=p_iids_map.get(p_cand),
                                    resident_s=resident_s,
                                ),
                            )
                            for p_cand, rows in prof_opts
                        )
                    else:
                        dem_opts = ()
                    seen_outs: dict[int, None] = {}
                    for row in demand.expected_decode.rows(
                        now - (window_s if window_s is not None else 0.0)
                    ):
                        v1 = row.value[1]
                        if v1 > 0:
                            seen_outs[v1] = None
                    return SplitSnapshot(
                        at=now,
                        demand=dem,
                        current_prefill=cur_p,
                        current_decode=cur_d,
                        profiles=all_profiles_tup,
                        profiles_complete=True,
                        ttft_slo=self.slo.ttft_s,
                        tpot_slo=self.slo.tpot_s,
                        utilization=utilization,
                        prefill_pressure=observed_load[0],
                        decode_pressure=observed_load[1],
                        resident_prefill_s=resident_prefill,
                        resident_decode_tokens=seated_tokens,
                        resident_decode_requests=seated_requests,
                        decode_wait_ratios=fast_decode_wait_ratios(
                            (n_total_engines - p_cand for p_cand, _ in prof_opts),
                            refused_s=step_s or 0.0,
                            refused_span_s=refused_span_s,
                        ),
                        pending_decode_tokens=pending_tok_sum,
                        pending_decode_requests=len(pending_shapes_list),
                        pending_decode_shapes=tuple(pending_shapes_list),
                        decode_correction=eff_corr,
                        resident_profile_covered=resident_covered,
                        queued_prefill_s=0.0,
                        active_decode_instances=active_dec_insts,
                        profile_options=prof_opts,
                        demand_options=dem_opts,
                        offered_outputs=tuple(seen_outs),
                    )
            snap = orig_capture(
                now,
                dem,
                utilization=utilization,
                observed_load=observed_load,
                estimates=estimates,
                correction=correction,
                window_s=window_s,
                step_s=step_s,
                resident_s=resident_s,
                prefills=prefills,
                refused_span_s=refused_span_s,
            )
            outs = snap.offered_outputs
            if len(outs) > 1:
                object.__setattr__(snap, "offered_outputs", tuple(dict.fromkeys(outs)))
            return snap

        scorer.decode_wait_ratios = fast_decode_wait_ratios  # type: ignore[method-assign]
        scorer.capture = fast_capture  # type: ignore[method-assign,assignment]

        state_stamp: tuple[float, int, int, int, int, int] = (-1.0, -1, -1, -1, -1, -1)
        shapes_by_est: dict[int, tuple[Any, dict[Any, Any]]] = {}
        stage_a_cache: dict[tuple[float, float, float, float | None, bool], Any] = {}
        stage_b_cache: dict[tuple[Any, ...], Any] = {}
        price_cache: dict[tuple[Any, ...], Demand] = {}

        def multi_shapes_for(estimates: Any) -> dict[Any, Any]:
            eid = id(estimates)
            entry = shapes_by_est.get(eid)
            if entry is None or entry[0] is not estimates or len(entry[1]) > 65536:
                if len(shapes_by_est) >= 4:
                    shapes_by_est.clear()
                entry = (estimates, {})
                shapes_by_est[eid] = entry
            return entry[1]

        unit_estimates: tuple[dict[tuple[int, int], float], dict[int, float]] = ({}, {})

        def memo_output_estimates() -> Any:
            return unit_estimates

        def fast_expected_output(
            input_len: int,
            wanted_len: int,
            estimates: Any = None,
        ) -> int:
            _ = (input_len, estimates)
            return wanted_len if wanted_len > 0 else 0

        def fast_resident_demand(now: float, window_s: float, *, p01_only: bool = False) -> float:
            res_win = (
                demand.p01_residency
                if p01_only and demand.p01_residency is not None
                else demand.residency
            )
            total_w = 0.0
            total_c = 0
            for row in res_win.rows(now - window_s):
                c = row.count
                total_c += c
                total_w += row.value * c
            return total_w / total_c if total_c else 0.0

        orig_sample = demand.sample

        def fast_sample() -> None:
            if self._fast_steady:
                if sim_mon._cached_role_epoch != sim_mon._role_epoch[0]:
                    sim_mon._refresh_role_tuples()
                resident = 0.0
                p01_resident = 0.0
                track_p01 = demand.p01_residency is not None
                for _iid, _inst, rt, _p, d_win in sim_mon._decode_entries:
                    n_dec = len(rt.decode_map)
                    if not n_dec:
                        continue
                    if rt.inv_tpot_slope > 0.0:
                        ceiling = rt.headroom_base - rt.headroom_step * n_dec
                        if ceiling > rt.dec_max_kv:
                            ceiling = rt.dec_max_kv
                    else:
                        ceiling = rt.profile.max_tokens(self.slo.tpot_s / d_win.correction, n_dec)
                    if ceiling > 0.0:
                        resident += rt.decode_tokens / ceiling
                        if track_p01:
                            non_p2 = rt.decode_tokens - rt.p2_decode_tokens
                            if non_p2 > 0:
                                p01_resident += non_p2 / ceiling
                demand.residency.add(resident)
                if demand.p01_residency is not None:
                    demand.p01_residency.add(p01_resident)
                return
            orig_sample()

        demand._shapes_for = multi_shapes_for  # type: ignore[method-assign]
        demand.current_estimates = memo_output_estimates  # type: ignore[method-assign]
        demand.refresh_output_estimates = memo_output_estimates  # type: ignore[method-assign]
        demand._expected_output = fast_expected_output  # type: ignore[method-assign]
        demand.resident_demand = fast_resident_demand  # type: ignore[method-assign]
        demand.sample = fast_sample  # type: ignore[method-assign]

        def memo_price_profiles(
            now: float,
            *,
            window_s: float,
            step_s: float,
            profiles: tuple[Profile, ...],
            horizon_s: float | None = None,
            estimates: Any = None,
            correction: float | None = None,
            prefill_iids: Collection[str] | None = None,
            resident_s: float | None = None,
            p01_only: bool = False,
        ) -> Demand:
            nonlocal state_stamp
            stamp = (
                now,
                self._offered,
                self._completed_count,
                sim_mon._role_epoch[0],
                sim_mon._handoff_roll_epoch,
                self._sample_epoch,
            )
            if stamp != state_stamp:
                state_stamp = stamp
                stage_a_cache.clear()
                stage_b_cache.clear()
                price_cache.clear()

            if (
                p01_only
                and demand.p01_arrivals is not None
                and demand.p01_expected_decode is not None
                and demand.p01_unsized is not None
            ):
                use_p01 = True
                arr_win = demand.p01_arrivals
                exp_win = demand.p01_expected_decode
                unsized_win = demand.p01_unsized
                unsized_pend = demand.p01_unsized_pending
            else:
                use_p01 = False
                arr_win = demand.arrivals
                exp_win = demand.expected_decode
                unsized_win = demand.unsized
                unsized_pend = demand.unsized_pending

            eff_horizon = horizon_s if horizon_s is not None else window_s
            a_key = (window_s, step_s, eff_horizon, resident_s, use_p01)
            stage_a = stage_a_cache.get(a_key)
            if stage_a is None:
                span = min(eff_horizon, max(step_s, now - demand.started_at))
                h0 = now - eff_horizon
                parsed = arr_win.count(h0)
                unsized = unsized_win.count(h0) + unsized_pend
                res_val = demand.resident_demand(
                    now, window_s if resident_s is None else resident_s, p01_only=use_p01
                )
                arr_cnt = (
                    parsed + unsized
                    if eff_horizon == window_s
                    else demand.arrival_count(now - window_s, p01_only=use_p01)
                )
                obs_cnt = demand.observed_decode.count(now - 4.0 * window_s)
                stage_a = [span, h0, parsed, unsized, res_val, arr_cnt, obs_cnt, None, None]
                stage_a_cache[a_key] = stage_a

            span, h0, parsed, unsized, res_val, arr_cnt, obs_cnt, arr_rows, exp_rows = stage_a
            if not profiles:
                return Demand(
                    prefill_engines=0.0,
                    decode_engines=res_val,
                    arrivals=arr_cnt,
                    output_observations=obs_cnt,
                    complete=False,
                    arrivals_beyond_profile=0,
                    unsized_offers=unsized,
                )

            eff_est = memo_output_estimates() if estimates is None else estimates
            p_ids = tuple(id(p) for p in profiles)
            p_iids_key = (
                frozenset(prefill_iids)
                if (prefill_iids is not None and self._ever_had_hashes)
                else None
            )
            full_key = (a_key, id(eff_est), correction, p_ids, p_iids_key)
            found = price_cache.get(full_key)
            if found is not None:
                return found

            eff_corr = demand._decode_correction() if correction is None else correction
            b_key = (a_key, id(eff_est), eff_corr, p_ids)
            stage_b = stage_b_cache.get(b_key)
            if stage_b is None:
                if arr_rows is None:
                    arr_rows = tuple(arr_win.rows(h0))
                    exp_rows = tuple(exp_win.rows(h0))
                    stage_a[7] = arr_rows
                    stage_a[8] = exp_rows

                cold_prices = demand._prices_for(profiles, None)
                cold_prefill = 0.0
                cold_beyond = 0
                warm_counts: dict[
                    tuple[int, tuple[tuple[str, int], ...], tuple[tuple[str, int], ...]], int
                ] = {}
                for row in arr_rows:
                    val = row.value
                    if not val.cached and not val.host_cached:
                        c_shape = (val.input_len, (), ())
                        c_entry = cold_prices.get(c_shape)
                        if c_entry is None:
                            c_entry = (
                                demand._arrival_price(profiles, val.input_len, (), (), None),
                                not all(p.covers_prefill(val.input_len) for p in profiles),
                            )
                            cold_prices[c_shape] = c_entry
                        cold_prefill += c_entry[0] * row.count / span
                        if c_entry[1]:
                            cold_beyond += row.count
                    else:
                        w_shape = (val.input_len, val.cached, val.host_cached)
                        warm_counts[w_shape] = warm_counts.get(w_shape, 0) + row.count

                first_token_wait = round(
                    self.scheduler.slot_lead_s() + self.scheduler.handoff_s(), 3
                )
                capacities = demand._capacities_for(profiles, eff_corr, first_token_wait)
                buckets = multi_shapes_for(eff_est)
                exp_decode = 0.0
                dec_ok = True
                for expected_row in exp_rows:
                    in_len, want_len = expected_row.value
                    exp_shape = (in_len, want_len, expected_row.overflow)
                    if exp_shape not in buckets:
                        out_len = (
                            want_len
                            if expected_row.overflow
                            else demand._expected_output(in_len, want_len, eff_est)
                        )
                        buckets[exp_shape] = (
                            (
                                (
                                    demand._capacity_bucket(in_len),
                                    demand._capacity_bucket(out_len),
                                ),
                                (in_len, out_len),
                            )
                            if out_len
                            else None
                        )
                    shapes = buckets[exp_shape]
                    if shapes is None:
                        dec_ok = False
                        continue
                    cap_key, exact_key = shapes
                    if cap_key not in capacities:
                        capacities[cap_key] = demand._shape_capacity(
                            profiles, cap_key, eff_corr, first_token_wait
                        )
                    cap = capacities[cap_key]
                    if not cap:
                        if exact_key not in capacities:
                            capacities[exact_key] = demand._shape_capacity(
                                profiles, exact_key, eff_corr, first_token_wait
                            )
                        cap = capacities[exact_key]
                    if not cap:
                        dec_ok = False
                        continue
                    exp_decode += expected_row.count / (span * cap)

                stage_b = (
                    cold_prefill,
                    cold_beyond,
                    tuple(warm_counts.items()),
                    exp_decode,
                    dec_ok,
                    demand._prefill_correction(),
                )
                stage_b_cache[b_key] = stage_b

            cold_prefill, cold_beyond, warm_items, exp_decode, dec_ok, p_corr = stage_b
            prefill_sum = cold_prefill
            beyond_sum = cold_beyond
            if warm_items:
                prices = demand._prices_for(profiles, p_iids_key)
                for w_shape, cnt in warm_items:
                    w_entry = prices.get(w_shape)
                    if w_entry is None:
                        w_entry = (
                            demand._arrival_price(
                                profiles, w_shape[0], w_shape[1], w_shape[2], p_iids_key
                            ),
                            not all(p.covers_prefill(w_shape[0]) for p in profiles),
                        )
                        prices[w_shape] = w_entry
                    prefill_sum += w_entry[0] * cnt / span
                    if w_entry[1]:
                        beyond_sum += cnt

            scale = (parsed + unsized) / parsed if parsed else 1.0
            demand_complete = (parsed > 0 or not unsized) and dec_ok
            computed = Demand(
                prefill_engines=prefill_sum * scale * p_corr,
                decode_engines=max(res_val, exp_decode * scale),
                arrivals=arr_cnt,
                output_observations=obs_cnt,
                complete=demand_complete,
                arrivals_beyond_profile=beyond_sum,
                unsized_offers=unsized,
            )
            price_cache[full_key] = computed
            return computed

        demand._output_estimates = memo_output_estimates  # type: ignore[method-assign]
        demand.price_profiles = memo_price_profiles  # type: ignore[method-assign]

    def _run_controller(self, *, urgent: bool, scheduled: bool) -> Instance | None:
        if not self._is_adaptive:
            return None
        below_floor = self.scheduler.roles.below_decode_floor()
        moved: Instance | None = None
        if below_floor:
            moved = self.scheduler.roles.restore_decode_floor()
        if moved is not None:
            self.controller.safety.note_risk_event("p_to_d_recovery")
        if scheduled:
            self.controller.sample()
            self._sample_epoch += 1
        if not below_floor:
            moved = self.controller.step(urgent=urgent, scheduled=scheduled)
        elif (
            self.autoscaling is not None
            and scheduled
            and self.controller.advance_step(self.clock._now)
        ):
            self.controller.evaluate_autoscaling()
        if self._is_elastic and scheduled and self.autoscaling is not None:
            self._reconcile_elastic(self.autoscaling.last_decision)
        return moved

    def _advance_billed_time(self, now: float) -> None:
        """Integrate active billed engine-seconds up to timestamp `now`."""
        if self._gpu_clock_at is None:
            if self._first_arrival_s is None:
                return
            self._gpu_clock_at = self._first_arrival_s
        if now > self._gpu_clock_at:
            self._active_engine_seconds += self._current_billed_engines * (now - self._gpu_clock_at)
            self._gpu_clock_at = now

    def _allocate_elastic_iid(self) -> str:
        """Allocate the next unused virtual engine identifier for elastic scale-out."""
        while True:
            iid = f"e{next(self._next_elastic_id)}"
            if iid not in self._runtimes and iid not in self._booting_engines:
                return iid

    def _choose_join_role(self) -> Role:
        """Pick the initial role for a newly booted elastic engine."""
        live = self.scheduler.live_instances(switching=True)
        live_p = sum(1 for inst in live if inst.role is Role.PREFILL)
        live_d = sum(1 for inst in live if inst.role is Role.DECODE)
        if live_p < self.scheduler.min_prefill:
            return Role.PREFILL
        if live_d < self.scheduler.min_decode:
            return Role.DECODE
        last = self.autoscaling.last_decision if self.autoscaling is not None else None
        if (
            last is not None
            and self.autoscaling is not None
            and last.decode_kv_utilization > self.autoscaling.config.kv_headroom_ratio
        ):
            return Role.DECODE
        p_load = self.scheduler.pool_load(Role.PREFILL)
        d_load = self.scheduler.pool_load(Role.DECODE)
        if last is not None:
            p_pressure = max(p_load, last.p01_prefill_work / max(1, live_p))
            d_pressure = max(d_load, last.p01_decode_work / max(1, live_d))
            return Role.PREFILL if p_pressure > d_pressure else Role.DECODE
        return Role.PREFILL if p_load > d_load else Role.DECODE

    def _join_elastic_engine(self, iid: str) -> None:
        """Add a booted virtual engine to the scheduler, monitor, and prefix cache."""
        now = self.clock._now
        self._advance_billed_time(now)
        join_role = self._choose_join_role()
        prof = self._wrap_cached_profile(self._template_profile, iid)
        self.profiles._insert(prof)
        self._sim_scheduler._profile_map[iid] = prof
        kv_cap = self._template_kv_capacity
        self.cache.add_engine(iid, kv_cap)
        sim_mon = self._sim_monitor
        inst_obj = _SimInstance(
            iid=iid,
            url=f"sim://{iid}",
            role=join_role,
            _token_map=self.monitor._decode_tokens,
            _p2_token_map=self.monitor._p2_decode_tokens,
            _role_epoch=sim_mon._role_epoch,
        )
        self.monitor.add(inst_obj)
        kv_limit = prof.decode_token_limit or kv_cap
        inv_slope = 1.0 / prof.tpot_slope if prof.tpot_slope > 0.0 else 0.0
        rt = _EngineRuntime(
            iid=iid,
            inst=inst_obj,
            prefill_map=inst_obj.prefill,
            decode_map=inst_obj.decode,
            profile=prof,
            cache_state=self.cache._engines[iid],
            max_num_seqs=self.config.max_num_seqs,
            kv_limit=kv_limit,
            decode_win=sim_mon._windows[iid],
            prefill_win=sim_mon._prefill_windows[iid],
            price_win=sim_mon._prices[iid],
            handoff_win=sim_mon._handoffs[iid],
            slot_lead_win=sim_mon._slot_leads[iid],
            decoding_pair=sim_mon._decoding[iid],
            metrics_cache=(prof._metrics_cache if isinstance(prof, _CachedProfile) else None),
            physical_cache=(prof._physical_cache if isinstance(prof, _CachedProfile) else None),
            tpot_slope=prof.tpot_slope,
            tpot_req_slope=prof.tpot_request_slope,
            tpot_intercept=prof.tpot_intercept,
            inv_tpot_slope=inv_slope,
            dec_max_req=prof.decode_max_requests or 0,
            has_queue_c=prof.ttft_queue_c is not None,
            dec_max_kv=(
                float(prof.decode_max_kv_tokens)
                if prof.decode_max_kv_tokens is not None
                else math.inf
            ),
            headroom_base=(self.slo.tpot_s - prof.tpot_intercept) * inv_slope,
            headroom_step=prof.tpot_request_slope * inv_slope,
        )
        self._runtimes[iid] = rt
        if self._lite_monitor:
            inst_obj._rt = rt
        self._max_num_seqs[iid] = self.config.max_num_seqs
        seat_lim = self._decode_seats(iid)
        self._decode_seat_limits[iid] = seat_lim
        rt.pred_seat_limit = seat_lim
        self._producer_generations[iid] = 0
        self._consumer_received[iid] = {}
        self.scheduler.roles.joined(iid)
        self._runtimes_tup = tuple(self._runtimes.values())
        self._current_billed_engines = len(self._runtimes)
        if self._current_billed_engines > self._peak_active_engines:
            self._peak_active_engines = self._current_billed_engines
        sim_mon._refresh_all_headrooms()
        sim_mon._refresh_role_tuples()
        self.scheduler.refresh_floor_state()
        self.controller.membership_changed()
        self._refresh_fast_steady()
        self._notify_queues()

    def _on_elastic_boot_ready(self, iid: str) -> None:
        """Join an elastic engine when its simulated startup delay finishes."""
        self._booting_engines.pop(iid, None)
        if not self._has_active_work():
            return
        self._join_elastic_engine(iid)

    def _cancel_pending_boots(self) -> None:
        """Cancel pending elastic boot timers when the simulated workload drains."""
        if not self._booting_engines:
            return
        for handle in list(self._booting_engines.values()):
            self.loop.cancel(handle)
        self._booting_engines.clear()

    def _is_engine_idle_for_removal(self, iid: str) -> bool:
        """Return True when draining engine `iid` has no active work or pending handoffs."""
        rt = self._runtimes.get(iid)
        inst = self.monitor.instances.get(iid)
        if rt is None or inst is None:
            return False
        return not (
            inst.prefill
            or inst.decode
            or rt.active_prefills > 0
            or rt.held_decode_seats > 0
            or rt.waiting_seats
            or rt.inflight_decode_ctxs
            or self.monitor.pending_handoffs(iid) > 0
        )

    def _remove_elastic_engine(self, iid: str) -> None:
        """Remove a drained virtual engine from the fleet and update billed time."""
        now = self.clock._now
        self._advance_billed_time(now)
        self._elastic_draining.discard(iid)
        rt = self._runtimes.pop(iid, None)
        if rt is not None:
            if rt.cohort_handle is not None:
                self.loop.cancel(rt.cohort_handle)
                rt.cohort_handle = None
            if rt.slowdown_handle is not None:
                self.loop.cancel(rt.slowdown_handle)
                rt.slowdown_handle = None
            if self._cohort_min_rt is rt:
                self._cohort_dirty = True
            if self._last_admit_rt is rt:
                self._last_admit_rt = None
        self.scheduler.availability.draining.discard(iid)
        self.scheduler.forget(iid)
        self.monitor.remove(iid)
        self.profiles._by_id.pop(iid, None)
        self._sim_scheduler._profile_map.pop(iid, None)
        self.cache.remove_engine(iid)
        self._max_num_seqs.pop(iid, None)
        self._decode_seat_limits.pop(iid, None)
        self._producer_generations.pop(iid, None)
        self._consumer_received.pop(iid, None)
        for peer_map in self._consumer_received.values():
            peer_map.pop(iid, None)
        self._runtimes_tup = tuple(self._runtimes.values())
        self._cohort_dirty = True
        self._current_billed_engines = len(self._runtimes)
        self._sim_monitor._refresh_all_headrooms()
        self._sim_monitor._refresh_role_tuples()
        self.scheduler.refresh_floor_state()
        self.controller.membership_changed()
        self._refresh_fast_steady()

    def _check_elastic_drain_complete(self, iid: str) -> None:
        """Remove draining engine `iid` immediately once it becomes idle."""
        if iid in self._elastic_draining and self._is_engine_idle_for_removal(iid):
            self._remove_elastic_engine(iid)

    def _settle_elastic_drains(self) -> None:
        """Finalize removal for any elastic engines that finished draining."""
        for iid in list(self._elastic_draining):
            self._check_elastic_drain_complete(iid)

    def _pick_scale_in_victim(self) -> Instance | None:
        """Select a spare unpinned engine to drain, preferring prefill engines first."""
        live = self.scheduler.live_instances(switching=True)
        live_p = sum(1 for inst in live if inst.role is Role.PREFILL)
        live_d = sum(1 for inst in live if inst.role is Role.DECODE)
        candidates: list[Instance] = []
        for inst in live:
            if (
                inst.iid in self.scheduler.pinned
                or inst.iid in self.scheduler.availability.draining
                or inst.iid in self.scheduler.availability.switching
            ):
                continue
            if (inst.role is Role.PREFILL and live_p > self.scheduler.min_prefill) or (
                inst.role is Role.DECODE and live_d > self.scheduler.min_decode
            ):
                candidates.append(inst)
        if not candidates:
            return None
        return min(
            candidates,
            key=lambda inst: (
                0 if inst.role is Role.PREFILL else 1,
                len(inst.decode),
                len(inst.prefill),
                inst.decode_tokens(),
                inst.iid,
            ),
        )

    def _reconcile_elastic(self, decision: AutoscalingDecision | None) -> None:
        """Schedule elastic boot timers or prefill-first drains toward `decision`."""
        if decision is None or not self._is_elastic:
            return
        live = self.scheduler.live_instances(switching=True)
        effective_total = len(live) + len(self._booting_engines)
        desired_total = decision.desired_total
        if desired_total > effective_total:
            needed = desired_total - effective_total
            for iid in sorted(self._elastic_draining):
                if needed <= 0:
                    break
                if iid in self._runtimes:
                    self._elastic_draining.discard(iid)
                    self.scheduler.availability.draining.discard(iid)
                    needed -= 1
            if needed < desired_total - effective_total:
                self.scheduler.refresh_floor_state()
                self._refresh_fast_steady()
                self._notify_queues()
            for _ in range(needed):
                new_iid = self._allocate_elastic_iid()
                self._scale_up_events += 1
                if self.config.boot_latency_s <= 0.0:
                    self._join_elastic_engine(new_iid)
                else:
                    handle = self.loop.after(
                        self.config.boot_latency_s,
                        self._on_elastic_boot_ready,
                        new_iid,
                    )
                    self._booting_engines[new_iid] = handle
        elif decision.action == "scale_down" and desired_total < effective_total:
            excess = effective_total - desired_total
            while excess > 0 and self._booting_engines:
                iid_cancel, handle = self._booting_engines.popitem()
                _ = iid_cancel
                self.loop.cancel(handle)
                excess -= 1
            while excess > 0:
                victim = self._pick_scale_in_victim()
                if victim is None:
                    break
                self._elastic_draining.add(victim.iid)
                self.scheduler.availability.draining.add(victim.iid)
                self._scale_down_events += 1
                self.scheduler.refresh_floor_state()
                self._refresh_fast_steady()
                self._check_elastic_drain_complete(victim.iid)
                excess -= 1

    def _rearm_urgent_if_pending(self) -> None:
        pending = self.controller.prefill_risk_pending or self.controller.decode_risk_pending
        if pending and not self.scheduler.roles.below_decode_floor():
            self._arm_urgent_control()

    def _record_split_sample(self, now: float) -> None:
        if self.config.mode == "aggregated":
            prefill_n, decode_n = self.config.num_engines, 0
        else:
            prefill_n = len(self._sim_monitor._pool_tuple(Role.PREFILL))
            decode_n = len(self._sim_monitor._pool_tuple(Role.DECODE))
        active_prefill = 0
        active_decode = 0
        for rt in self._runtimes.values():
            active_prefill += rt.active_prefills
            active_decode += rt.held_decode_seats
        self._split_timeline.append(
            SplitSample(
                now,
                prefill_n,
                decode_n,
                self.scheduler.pool_load(Role.PREFILL),
                self.scheduler.pool_load(Role.DECODE),
                active_prefill,
                active_decode,
                self.cache.evictions(),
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
            self._refresh_fast_steady()
            self._notify_queues()

        self._refresh_fast_steady()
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
        now = self.clock._now
        if request.cache_checked_at is not None and 0.0 <= now - request.cache_checked_at < fresh_s:
            return
        rid = request.rid
        epoch = self.cache._mutation_epoch
        if self._last_cache_check[0] == rid and self._last_cache_check[1] == epoch:
            request.cache_checked_at = now
            return
        hashes = self._request_hashes.get(rid)
        if not hashes:
            return
        before = dict(request.cached_tokens) if request.cached_tokens else {}
        self.cache.update_request(request, hashes)
        request.cache_checked_at = now
        self._last_cache_check = (rid, epoch)
        if request.cached_tokens != before:
            self._sim_scheduler.invalidate_prefill()
            self.controller.demand.reprice_arrival(request)
            self._sample_epoch += 1

    def _notify_queues(self) -> None:
        self._refresh_fast_steady()
        for queue in self._phase_queues.values():
            if queue._sim_waiters:
                queue.notify()
        if self.admission_queue._sim_waiters:
            self.admission_queue.notify()
        if not self._has_active_work():
            if self._monitor_handle is not None:
                self.loop.cancel(self._monitor_handle)
                self._monitor_handle = None
            if self._booting_engines:
                self._cancel_pending_boots()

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

    def _any_queue_waiters(self) -> bool:
        if self.admission_queue._sim_waiters:
            return True
        return any(q._sim_waiters for q in self._phase_queues.values())

    def _fast_decode_admits(
        self,
        request: Request,
        stale: Collection[str],
    ) -> DecodeCheck | None:
        if stale or self.scheduler.builds is not None:
            return None
        engines = self.scheduler.live_instances(Role.DECODE)
        if not engines:
            return self._FAST_ADMIT_OK
        slots = 0
        tokens = 0.0
        resident_count = 0
        for inst in engines:
            rt = self._runtimes[inst.iid]
            max_req = rt.profile.decode_max_requests
            if max_req is None:
                return self._FAST_ADMIT_OK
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
        if self._active_kv_bound > tokens:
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
                return self._FAST_ADMIT_OK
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
        if (
            input_tokens >= 1
            and output_tokens >= 1
            and (self._domain_max_input is None or input_tokens <= self._domain_max_input)
            and (self._domain_max_kv is None or input_tokens + output_tokens <= self._domain_max_kv)
        ):
            return None
        for rt in self._runtimes.values():
            reason = request_domain_violation(rt.profile, input_tokens, output_tokens)
            if reason is not None:
                return reason
        return None

    def _handle_arrival_steady(self, req_index: int, arrival: TraceArrival, now: float) -> None:
        in_tok = arrival.input_tokens
        out_tok = arrival.output_tokens
        if (
            in_tok < 1
            or out_tok < 1
            or (self._domain_max_input is not None and in_tok > self._domain_max_input)
            or (self._domain_max_kv is not None and in_tok + out_tok > self._domain_max_kv)
            or (0 < out_tok < self._single_leg_min_out)
            or self._inflight >= self.config.max_concurrent
            or self.monitor.waiting
            or self.admission_queue._sim_waiters
        ):
            self._handle_arrival(req_index, arrival)
            return

        sim_mon = self._sim_monitor
        if sim_mon._cached_role_epoch != sim_mon._role_epoch[0]:
            sim_mon._refresh_role_tuples()
        p_entries = sim_mon._prefill_entries
        if not p_entries:
            self._handle_arrival(req_index, arrival)
            return

        self._offered += 1
        if self._first_arrival_s is None:
            self._first_arrival_s = now
            self._gpu_clock_at = now
        if self._retain_outcomes and req_index == len(self._outcomes_list):
            self._outcomes_list.append(None)
        req_id = arrival.request_id or f"sim-{req_index}"
        pool = self._ctx_pool
        if pool:
            ctx = pool.pop()
            req = ctx.request
            req.rid = req_id
            req.input_len = in_tok
            req.wanted_len = out_tok
            req.arrived_at = now
            if req.priority != arrival.priority:
                req.priority = arrival.priority
            ctx.index = req_index
            ctx.arrival = arrival
            ctx.deadline_s = now + self._req_timeout_s
            ctx.admission_began_s = now
            ctx.admitted = True
            ctx.finished = False
        else:
            sim_req: _SimRequest = _NEW_OBJ(_SimRequest)
            sim_req.rid = req_id
            sim_req.input_len = in_tok
            sim_req.wanted_len = out_tok
            sim_req.arrived_at = now
            if arrival.priority != "P0":
                sim_req.priority = arrival.priority
            req = sim_req
            ctx = _ReqContext(
                req_index,
                arrival,
                req,
                now + self._req_timeout_s,
                now,
                True,
            )
        hashes = arrival.hash_ids
        has_cached = False
        cached_map = _EMPTY_INT_DICT
        if hashes:
            self._ever_had_hashes = True
            cached_map = self.cache.update_request(req, hashes)
            has_cached = bool(cached_map)
            req.cache_checked_at = now
            self._last_cache_check = (req_id, self.cache._mutation_epoch)

        if self._is_adaptive:
            if has_cached:
                arr_val = Arrival(in_tok, tuple(cached_map.items()))
            elif in_tok == self._last_cold_in_tok and self._last_cold_arrival is not None:
                arr_val = self._last_cold_arrival
            else:
                arr_val = Arrival(in_tok)
                self._last_cold_arrival = arr_val
            req.demand_arrival = self._arrivals_add(arr_val)
            self._exp_decode_add((in_tok, out_tok))
            if self._p01_arrivals_add is not None and req.priority != "P2":
                self._p01_arrivals_add(arr_val)
                if self._p01_exp_decode_add is not None:
                    self._p01_exp_decode_add((in_tok, out_tok))
        self._active_requests += 1
        self._active_kv_bound += in_tok + out_tok
        self._inflight += 1
        if self._monitor_handle is None or self._monitor_handle.cancelled:
            self._ensure_monitor()

        ttft_slo = self.slo.ttft_s
        handoff_mean = (
            sim_mon._cached_handoff_s
            if getattr(sim_mon, "_cached_handoff_re", -1) == sim_mon._role_epoch[0]
            and getattr(sim_mon, "_cached_handoff_he", -1) == sim_mon._handoff_roll_epoch
            else sim_mon._mean_decode_handoff_s()
        )
        max_p_s = self._ttft_budget - handoff_mean
        if not has_cached:
            if in_tok == self._last_cold_in_tok:
                cold_metrics = self._last_cold_metrics
            else:
                first_prof = p_entries[0][3]
                cold_metrics = (
                    first_prof.prefill_metrics(in_tok, 0, warm=True)
                    if isinstance(first_prof, _CachedProfile)
                    else None
                )
                self._last_cold_in_tok = in_tok
                self._last_cold_metrics = cold_metrics
        else:
            cold_metrics = None

        served = False
        min_p_s = math.inf
        best_any_inst: Instance = p_entries[0][1]
        best_any_rt: _EngineRuntime = p_entries[0][2]
        best_any_dtok = math.inf
        best_any_ps = math.inf
        best_any_iid = ""
        best_any_m = (0.0, 0.0, 0.0, 0.0)
        best_elig_inst: Instance | None = None
        best_elig_rt: _EngineRuntime | None = None
        best_elig_dtok = math.inf
        best_elig_ps = math.inf
        best_elig_iid = ""
        best_elig_m = (0.0, 0.0, 0.0, 0.0)

        for iid, inst, rt, prof, _p_win in p_entries:
            if cold_metrics is not None:
                metrics = cold_metrics
            else:
                m_cache = rt.metrics_cache
                if m_cache is not None:
                    c_tok = cached_map.get(iid, 0)
                    eff_c = c_tok if c_tok > 0 else 0
                    found_m = m_cache.get((in_tok, eff_c, True))
                    metrics = (
                        found_m
                        if found_m is not None
                        else prof.prefill_metrics(in_tok, eff_c, warm=True)  # type: ignore[attr-defined]
                    )
                else:
                    metrics = _req_all_metrics(prof, req, warm=True)
            own, batched, own_c, q_s = metrics
            p_len = len(rt.prefill_map)
            if p_len == 0:
                app_s = own
            else:
                q_warm = rt.prefill_q_warm
                if q_warm.count == p_len:
                    res_total = q_warm.res_total
                    res_const = q_warm.res_const
                else:
                    res_total, res_const = q_warm.totals(prof, inst, warm=True)
                alone = (res_total + res_const) + own
                if not rt.has_queue_c:
                    app_s = alone
                else:
                    max_rc = res_const if res_const >= own_c else own_c
                    queued = res_total + batched + q_s + max_rc
                    app_s = alone if alone >= queued else queued
            p_s = app_s * rt.prefill_corr
            if p_s <= ttft_slo:
                served = True
            if p_s < min_p_s:
                min_p_s = p_s
            d_tok = 0 if not rt.decode_map else rt.decode_tokens
            if p_s <= max_p_s:
                if d_tok < best_elig_dtok or (
                    d_tok == best_elig_dtok
                    and (p_s < best_elig_ps or (p_s == best_elig_ps and iid < best_elig_iid))
                ):
                    best_elig_dtok = d_tok
                    best_elig_ps = p_s
                    best_elig_iid = iid
                    best_elig_inst = inst
                    best_elig_rt = rt
                    best_elig_m = metrics
            elif best_elig_inst is None and (
                d_tok < best_any_dtok
                or (
                    d_tok == best_any_dtok
                    and (p_s < best_any_ps or (p_s == best_any_ps and iid < best_any_iid))
                )
            ):
                best_any_dtok = d_tok
                best_any_ps = p_s
                best_any_iid = iid
                best_any_inst = inst
                best_any_rt = rt
                best_any_m = metrics

        if best_elig_inst is not None and best_elig_rt is not None:
            chosen_inst = best_elig_inst
            chosen_rt = best_elig_rt
            chosen_ps = best_elig_ps
            chosen_m = best_elig_m
        else:
            chosen_inst = best_any_inst
            chosen_rt = best_any_rt
            chosen_ps = best_any_ps
            chosen_m = best_any_m

        chosen_iid = chosen_inst.iid
        sim_sched = self._sim_scheduler
        sim_sched._last_prefill_choice = (req_id, chosen_iid, chosen_ps, min_p_s)
        sim_sched._last_prefill_metrics = chosen_m
        if not served:
            sim_sched.unserved += 1

        if self._is_adaptive and min_p_s > ttft_slo:
            sim_mon.waiting[req_id] = req
            if self.controller.note_prefill_risk(req, at=now):
                self._arm_urgent_control()
            sim_mon.waiting.pop(req_id, None)

        if self._is_predictive:
            priced = chosen_ps + handoff_mean
            if priced > self._ttft_budget:
                self._fail_admission_or_queue(
                    ctx, PlacementRefused(priced, cause=self._ttft_refusal_cause(req, priced))
                )
                return
            admitted_fast = False
            d_entries = sim_mon._decode_entries
            n_dec = len(d_entries)
            if not n_dec or self._homo_decode_unbounded:
                admitted_fast = True
            else:
                total_reqs = sim_mon._decode_total + sim_mon._prefill_total + 1
                if total_reqs <= n_dec * self._homo_decode_slot:
                    worst_tok = self._active_kv_bound
                    if worst_tok <= n_dec * self._homo_decode_tok:
                        d_rt0 = d_entries[0][2]
                        if total_reqs <= self._homo_decode_slot and d_rt0.inv_tpot_slope > 0.0:
                            g_cap = sim_mon._min_headroom_base - d_rt0.headroom_step * total_reqs
                            if g_cap > d_rt0.dec_max_kv:
                                g_cap = d_rt0.dec_max_kv
                            if worst_tok <= g_cap:
                                admitted_fast = True
                        if not admitted_fast:
                            last_rt = self._last_admit_rt
                            if last_rt is not None and last_rt.inst.role is Role.DECODE:
                                n_req_l = len(last_rt.decode_map) + 1
                                if not last_rt.dec_max_req or n_req_l <= last_rt.dec_max_req:
                                    if last_rt.inv_tpot_slope > 0.0:
                                        cap_l = (
                                            last_rt.headroom_base - last_rt.headroom_step * n_req_l
                                        )
                                        hr_l = (
                                            0.0
                                            if cap_l <= 0.0
                                            else (
                                                cap_l
                                                if cap_l <= last_rt.dec_max_kv
                                                else last_rt.dec_max_kv
                                            )
                                        )
                                    else:
                                        rem_l = self.slo.tpot_s / last_rt.decode_win.correction - (
                                            last_rt.tpot_intercept
                                            + last_rt.tpot_req_slope * n_req_l
                                        )
                                        hr_l = 0.0 if rem_l <= 0.0 else last_rt.dec_max_kv
                                    if hr_l > 0.0:
                                        uns_l = last_rt.scheduled_steps * len(
                                            last_rt.active_streams
                                        )
                                        if last_rt.decode_tokens + uns_l + in_tok <= hr_l:
                                            admitted_fast = True
                        if not admitted_fast:
                            tpot_slo_a = self.slo.tpot_s
                            for _d_iid, _d_inst, d_rt, _p, d_win in d_entries:
                                if d_rt is last_rt:
                                    continue
                                n_req = len(d_rt.decode_map) + 1
                                if d_rt.dec_max_req and n_req > d_rt.dec_max_req:
                                    continue
                                if d_rt.inv_tpot_slope > 0.0:
                                    cap = d_rt.headroom_base - d_rt.headroom_step * n_req
                                    if cap <= 0.0:
                                        continue
                                    headroom = cap if cap <= d_rt.dec_max_kv else d_rt.dec_max_kv
                                else:
                                    rem_t = tpot_slo_a / d_win.correction - (
                                        d_rt.tpot_intercept + d_rt.tpot_req_slope * n_req
                                    )
                                    if rem_t <= 0.0:
                                        continue
                                    headroom = d_rt.dec_max_kv
                                unsynced = d_rt.scheduled_steps * len(d_rt.active_streams)
                                if d_rt.decode_tokens + unsynced + in_tok <= headroom:
                                    self._last_admit_rt = d_rt
                                    admitted_fast = True
                                    break
            if not admitted_fast:
                check = self._decode_slot_check(ctx, chosen_inst, priced, None)
                if check.refusal is not None:
                    if check.refusal == "slot_wait":
                        self._note_slot_refusal(req)
                    self._fail_admission_or_queue(
                        ctx, PlacementRefused(priced, cause=check.refusal)
                    )
                    return
                ctx.slot_wait_first_s = (
                    priced + check.slot_wait_s if check.slot_wait_s > 0.0 else None
                )

        chosen_rt.sent_delta += 1
        sim_mon._prefill_total += 1
        chosen_rt.prefill_map[req_id] = req
        req.prefill_instance = chosen_iid
        q_warm = chosen_rt.prefill_q_warm
        _, b_s, c_s, q_s = chosen_m
        q_warm._push_back(req_id, b_s, q_s, c_s)
        chosen_rt.last_prefill_activity_s = now
        w = chosen_rt.price_win
        w.integral += w.current * (now - w.anchor)
        w.anchor = now
        w.current = (q_warm.res_total + q_warm.res_const) * chosen_rt.prefill_corr
        ctx.prefill_iid = chosen_iid
        ctx.prefill_rt = chosen_rt
        ctx.prefill_started = True

        profile = chosen_rt.profile
        if not hashes:
            matched = 0
            cs = chosen_rt.cache_state
            cs.tail_tokens += in_tok
            ctx.prefill_tail_held = in_tok
            if cs.unpinned and (
                (len(cs.unpinned) + len(cs.pins)) * self._block_size
                + cs.tail_tokens
                + cs.generated_tokens
                > cs.kv_capacity_tokens
            ):
                self.cache._evict_overflow(cs)
            solo_s, batched_s, own_c, q_s = chosen_m
            priced_own = solo_s
        else:
            known_hit = cached_map.get(chosen_iid, 0)
            matched = self.cache.acquire(
                chosen_iid, req_id, hashes, in_tok, known_matched=known_hit
            )
            ctx.prefill_cache_held = True
            ctx.placed_cached_tokens = matched
            ph_cache = chosen_rt.physical_cache
            if ph_cache is not None:
                found_ph = ph_cache.get((in_tok, matched))
                solo_s, batched_s, own_c, q_s = (
                    found_ph if found_ph is not None else profile.physical_metrics(in_tok, matched)  # type: ignore[attr-defined]
                )
                priced_own = chosen_m[0]
            else:
                solo_s, batched_s, own_c, q_s = _compute_physical_prefill_terms(
                    profile, in_tok, matched
                )
                priced_own = prefill_seconds(profile, req)

        if chosen_rt.sent_prefills == 0 and not chosen_rt.decode_map:
            ctx.prefill_priced_s = priced_own
            chosen_rt.sole_prefill_ctx = ctx
        else:
            chosen_rt.sole_prefill_ctx = None
        chosen_rt.sent_prefills += 1
        ctx.prefill_sent_on_rt = True

        leftover_slow: float | None = None
        if (
            chosen_rt.active_streams
            and self._is_adaptive
            and chosen_inst.role is Role.PREFILL
            and profile.decode_prefill_slowdown is None
        ):
            rem_un = in_tok - matched
            uncached = rem_un if rem_un > 1 else 1
            chunks = (uncached + 511) // 512
            if chunks < 1:
                chunks = 1
            eff_tok = (
                chosen_rt.cohort_tokens
                if chosen_rt.cohort_tokens <= chosen_rt.kv_limit
                else chosen_rt.kv_limit
            )
            raw_step = (
                chosen_rt.tpot_slope * eff_tok
                + chosen_rt.tpot_req_slope * len(chosen_rt.active_streams)
                + chosen_rt.tpot_intercept
            )
            decode_step_s = raw_step if raw_step > 0.0 else 0.0
            extra_s = chunks * decode_step_s
            if solo_s > 0.0 and extra_s > 0.0:
                stretch = (solo_s + extra_s) / solo_s
                solo_s *= stretch
                batched_s *= stretch
                own_c *= stretch
                q_s *= stretch
                leftover_slow = 1.0 / stretch

        prev_busy = chosen_rt.prefill_busy_until
        if prev_busy <= now:
            chosen_rt.prefill_batch_constant = own_c
            end_s = now + solo_s
            added_stall_s = solo_s
        else:
            if profile.ttft_queue_c is not None:
                diff_c = own_c - chosen_rt.prefill_batch_constant
                extra_c = diff_c if diff_c > 0.0 else 0.0
                if own_c > chosen_rt.prefill_batch_constant:
                    chosen_rt.prefill_batch_constant = own_c
                marginal_s = batched_s + q_s + extra_c
            else:
                marginal_s = solo_s
            solo_end = now + solo_s
            q_end = prev_busy + marginal_s
            end_s = solo_end if solo_end >= q_end else q_end
            diff_stall = end_s - prev_busy
            added_stall_s = diff_stall if diff_stall > 0.0 else 0.0

        chosen_rt.prefill_busy_until = end_s
        chosen_rt.active_prefills += 1
        if profile.decode_prefill_slowdown is not None or leftover_slow is not None:
            self._apply_prefill_slowdown(
                chosen_rt, now, end_s, added_stall_s, effective_slowdown=leftover_slow
            )
        diff_served = end_s - now
        ctx.served_prefill_s = diff_served if diff_served > 0.0 else 0.0
        heapq.heappush(self._fast_heap, (end_s, self._next_seq(), 0, ctx, chosen_rt))

    def _handle_arrival(self, req_index: int, arrival: TraceArrival) -> None:
        now = self.clock._now
        self._offered += 1
        if self._first_arrival_s is None:
            self._first_arrival_s = now
            self._gpu_clock_at = now
        req_id = arrival.request_id or f"sim-{req_index}"

        in_tok = arrival.input_tokens
        out_tok = arrival.output_tokens
        if not (
            in_tok >= 1
            and out_tok >= 1
            and (self._domain_max_input is None or in_tok <= self._domain_max_input)
            and (self._domain_max_kv is None or in_tok + out_tok <= self._domain_max_kv)
        ):
            violation = self._domain_violation(in_tok, out_tok)
            if violation is not None:
                self.out_of_domain_requests += 1
                self.out_of_domain_reasons[violation] += 1
                if now > self._last_finish_s:
                    self._last_finish_s = now
                if self._retain_outcomes:
                    self._store_outcome(
                        req_index,
                        RequestOutcome(
                            req_index,
                            req_id,
                            arrival.phase,
                            arrival.session_id,
                            now,
                            now,
                            in_tok,
                            0,
                            out_tok,
                            0,
                            None,
                            "out_of_domain",
                            violation,
                            None,
                            None,
                            None,
                            None,
                            False,
                            False,
                            False,
                            None,
                            None,
                            0.0,
                        ),
                    )
                return

        single = self._is_aggregated or (0 < out_tok < self._single_leg_min_out)
        req = Request(
            req_id,
            in_tok,
            Phase.PREFILL,
            None,
            0,
            out_tok,
            now,
            {},
            _EMPTY_SEQ_DICT,
            _EMPTY_ID_DICT,
            None,
            None,
            None,
            False,
            single,
            priority=arrival.priority,
        )
        if arrival.hash_ids:
            self._ever_had_hashes = True
            if self._queues_enabled or not self._lite_monitor:
                self._request_hashes[req_id] = arrival.hash_ids
            self.cache.update_request(req, arrival.hash_ids)
            req.cache_checked_at = now
            self._last_cache_check = (req_id, self.cache._mutation_epoch)
        if self._queues_enabled:
            self._record_input_length(in_tok)

        if self._is_adaptive:
            demand = self.controller.demand
            arr_val = (
                Arrival.of(in_tok, req.cached_tokens) if req.cached_tokens else Arrival(in_tok)
            )
            req.demand_arrival = demand.arrivals.add(arr_val, at=now)
            demand.expected_decode.add((in_tok, out_tok), at=now)
            if demand.p01_arrivals is not None and req.priority != "P2":
                demand.p01_arrivals.add(arr_val, at=now)
                if demand.p01_expected_decode is not None:
                    demand.p01_expected_decode.add((in_tok, out_tok), at=now)

        ctx = _ReqContext(
            req_index,
            arrival,
            req,
            now + self.config.request_timeout_s,
            now,
        )
        self._active_requests += 1
        self._active_kv_bound += req.input_len + arrival.output_tokens
        if self._monitor_handle is None or self._monitor_handle.cancelled:
            self._ensure_monitor()

        if self.config.admission == "none":
            ctx.admitted = True
            self._inflight += 1
            self._begin_placement(ctx)
            return

        if (
            self.config.queue_capacity == 0
            and not self.admission_queue._sim_waiters
            and not self.monitor.waiting
            and now < ctx.deadline_s
            and self._inflight < self.config.max_concurrent
        ):
            ctx.admitted = True
            self._inflight += 1
            self._begin_placement(ctx, check_risk=self._is_adaptive)
            return

        if self._is_adaptive and not self._idle_prefill_covers(req):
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
        sim_sched = self.scheduler if isinstance(self.scheduler, _SimScheduler) else None
        if (
            sim_sched is not None
            and not self.scheduler.prefill_on_decode
            and sim_sched._last_prefill_choice[0] == req.rid
            and sim_sched._last_prefill_choice[1] == prefill_inst.iid
        ):
            placement = sim_sched._last_prefill_choice[2]
            waited = 0.0 if req.arrived_at is None else max(0.0, self.clock._now - req.arrived_at)
            price = (
                waited + placement
                if req.single_leg
                else waited + placement + self.scheduler.handoff_s()
            )
            if not self.kv_handoff.concurrent:
                return price, None
            profile = sim_sched._profile_map.get(prefill_inst.iid)
            own = (
                None
                if profile is None
                else self.monitor._prefill_windows[prefill_inst.iid].correction
                * prefill_seconds(profile, req)
            )
            return price, own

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
        if priced_s > self._ttft_budget:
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

    def _dispatch_prefill(self, ctx: _ReqContext, prefill_inst: Instance) -> None:
        iid = prefill_inst.iid
        req = ctx.request
        if not self._lite_monitor:
            self.monitor.dispatched(iid, req)
            ctx.prefill_iid = iid
            return
        mon = self._sim_monitor
        rid = req.rid
        if mon.waiting:
            mon.waiting.pop(rid, None)
        rt = self._runtimes[iid]
        rt.sent_delta += 1
        if rid not in prefill_inst.prefill:
            mon._prefill_total += 1
        prefill_inst.prefill[rid] = req
        req.prefill_instance = iid
        q_warm = rt.prefill_q_warm
        if not q_warm.contains(rid):
            sim_sched = self._sim_scheduler
            if (
                sim_sched._last_prefill_choice[0] == rid
                and sim_sched._last_prefill_choice[1] == iid
            ):
                _, b_s, c_s, q_s = sim_sched._last_prefill_metrics
                q_warm._push_back(rid, b_s, q_s, c_s)
            else:
                q_warm.push_req(rt.profile, req, warm=True)
        now = self.clock._now
        rt.last_prefill_activity_s = now
        w = mon._prices[iid]
        w.integral += w.current * (now - w.anchor)
        w.anchor = now
        p_len = len(prefill_inst.prefill)
        if q_warm.count == p_len:
            res_total = q_warm.res_total
            res_const = q_warm.res_const
        else:
            res_total, res_const = q_warm.totals(rt.profile, prefill_inst, warm=True)
        w.current = (res_total + res_const) * mon._prefill_windows[iid].correction
        ctx.prefill_iid = iid

    def _dispatch_decode(self, ctx: _ReqContext, decode_inst: Instance) -> None:
        iid = decode_inst.iid
        req = ctx.request
        if not self._lite_monitor:
            self.monitor.dispatched(iid, req)
            ctx.decode_iid = iid
            return
        mon = self._sim_monitor
        rid = req.rid
        if rid in decode_inst.decode:
            mon.dispatched(iid, req)
            ctx.decode_iid = iid
            return
        if mon.waiting:
            mon.waiting.pop(rid, None)
        rt = self._runtimes[iid]
        rt.sent_delta += 1
        if rt.sole_prefill_ctx is not None:
            rt.sole_prefill_ctx = None
        now = self.clock._now
        decode_inst.decode[rid] = req
        mon._decode_total += 1
        rt.decode_tokens += req.length
        if req.priority == "P2":
            rt.p2_decode_tokens += req.length
        ctx.decode_placed_iid = iid
        ctx.decode_placed_at_s = now
        limit = rt.max_num_seqs
        dec_len = len(decode_inst.decode)
        if limit <= 0 or dec_len <= limit:
            ctx.decode_seated_at_s = now
        else:
            ctx.decode_seated_at_s = -1.0
            mon._seat_overflow_engines.add(iid)
            if mon._cached_seat_waiting is not None:
                mon._cached_seat_waiting.add(rid)
            self._fast_steady = False
        rt.inflight_decode_ctxs[rid] = ctx
        ctx.decode_iid = iid

    def _begin_placement(self, ctx: _ReqContext, *, check_risk: bool = False) -> None:
        req = ctx.request
        req.phase = Phase.PREFILL

        if not self._queues_enabled:
            try:
                prefill_inst = self._sim_scheduler.place(req)
                if prefill_inst is None:
                    raise RuntimeError("no schedulable instances")
                if check_risk and (
                    self._sim_scheduler._last_prefill_choice[0] != req.rid
                    or self._sim_scheduler._last_prefill_choice[3] > self.slo.ttft_s
                ):
                    self.monitor.waiting[req.rid] = req
                    if self.controller.note_prefill_risk(req, at=self.clock._now):
                        self._arm_urgent_control()
                    self.monitor.waiting.pop(req.rid, None)
                if self.config.admission == "predictive":
                    priced, own = self._price_admission(ctx, prefill_inst)
                    if priced > self._ttft_budget:
                        raise PlacementRefused(priced, cause=self._ttft_refusal_cause(req, priced))
                    if not req.single_leg:
                        if (
                            self.scheduler.stale_handoff is None
                            and self._fast_decode_admits(req, ()) is not None
                        ):
                            ctx.decode_seat_at_s = None
                            ctx.slot_wait_first_s = None
                        else:
                            check = self._decode_slot_check(ctx, prefill_inst, priced, own)
                            if check.refusal is not None:
                                if check.refusal == "slot_wait":
                                    self._note_slot_refusal(req)
                                raise PlacementRefused(priced, cause=check.refusal)
                            ctx.slot_wait_first_s = (
                                priced + check.slot_wait_s if check.slot_wait_s > 0.0 else None
                            )
                self._dispatch_prefill(ctx, prefill_inst)
            except Exception as exc:
                self._fail_admission_or_queue(ctx, exc)
                return
            if not req.single_leg and not self.kv_handoff.concurrent:
                self._start_prefill_execution(ctx, prefill_inst.iid)
            else:
                self._on_prefill_placed(ctx, prefill_inst)
            return

        def claim_prefill(prefill_inst: Instance) -> None:
            if check_risk and (
                self._sim_scheduler._last_prefill_choice[0] != req.rid
                or self._sim_scheduler._last_prefill_choice[3] > self.slo.ttft_s
            ):
                self.monitor.waiting[req.rid] = req
                if self.controller.note_prefill_risk(req, at=self.clock._now):
                    self._arm_urgent_control()
                self.monitor.waiting.pop(req.rid, None)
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
            self._dispatch_prefill(ctx, prefill_inst)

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

        exclude: set[str] | None = None
        if phase is Phase.DECODE:
            if self.scheduler.stale_handoff is not None:
                stale_ex = self.scheduler.stale_decode_engines(req, set())
                if stale_ex:
                    exclude = stale_ex
            seated_ex = self._seated_decode_engines(req, exclude or set())
            if seated_ex:
                exclude = seated_ex if exclude is None else (exclude | seated_ex)
        try:
            chosen = self.scheduler.schedule(req, exclude=exclude)
            claim(chosen)
        except Exception as exc:
            self._fail_admission_or_queue(ctx, exc)
            return
        on_placed(chosen)

    def _seated_decode_engines(self, request: Request, exclude: set[str]) -> set[str]:
        if not exclude and self._sim_scheduler._fast_place_ready(None, None):
            min_lim = (
                self._min_decode_seat_limit
                if self.config.admission == "predictive"
                else self._min_seq_limit
            )
            if min_lim > 0 and self._sim_monitor._decode_total < min_lim:
                return set()
            decodes = self._sim_monitor._pool_tuple(Role.DECODE)
            seat_map = (
                self._decode_seat_limits
                if self.config.admission == "predictive"
                else self._max_num_seqs
            )
            has_full = False
            for inst in decodes:
                lim = seat_map.get(inst.iid, 0)
                if lim > 0 and len(inst.decode) >= lim:
                    has_full = True
                    break
            if not has_full:
                return set()
        pool = self.scheduler.live_instances(Role.DECODE, exclude=exclude)
        if self.config.admission != "predictive":
            seats = {inst.iid: self._max_num_seqs.get(inst.iid, 0) for inst in pool}
        else:
            seats = {inst.iid: self._decode_seat_limits.get(inst.iid, 0) for inst in pool}
        full = {
            inst.iid for inst in pool if seats[inst.iid] and len(inst.decode) >= seats[inst.iid]
        }
        if len(full) < len(pool) or len(pool) <= 1:
            return set() if len(pool) <= 1 else full
        first_iid = self._first_free_decode_iid(pool, seats, request.input_len)
        if first_iid is None:
            return set()
        return full - {first_iid}

    def _first_free_decode_iid(
        self,
        pool: Sequence[Instance],
        seats: Mapping[str, int],
        input_len: int,
    ) -> str | None:
        steps: dict[str, float] = {}
        seated_by_iid: dict[str, list[Request]] = {}
        unseated_by_iid: dict[str, list[Request]] = {}
        mon = self.monitor
        profiles = self.scheduler.profiles
        for inst in pool:
            iid = inst.iid
            profile = profiles.get(iid)
            if profile is None or profile.decode_max_requests is None:
                return None
            limit = profile.decode_max_requests
            seat = seats.get(iid, 0)
            limit = min(limit, seat) if seat > 0 else limit
            seated_legs, unseated_legs = mon.seat_legs(iid, limit)
            seated_by_iid[iid] = seated_legs
            unseated_by_iid[iid] = unseated_legs
            running = inst.decode_tokens() - sum(r.length for r in unseated_legs)
            context = (running + input_len) / (len(seated_legs) + 1)
            token_limit = profile.decode_token_limit
            batch = limit * context if token_limit is None else min(limit * context, token_limit)
            steps[iid] = profile.token_interval(batch, limit) * mon.decode_correction(iid)

        handoff_mean = mon.mean_handoff_delay(inst.iid for inst in pool)
        gated = {r.rid for legs in unseated_by_iid.values() for r in legs}
        prefilled: dict[str, float] = {}
        own_prefill: dict[str, float] = {}
        for p_inst in mon.instances.values():
            if not p_inst.prefill:
                continue
            p_prof = profiles.get(p_inst.iid)
            p_corr = mon.prefill_correction(p_inst.iid)
            queue: list[Request] = []
            for r in p_inst.prefill.values():
                if r.rid in gated:
                    if p_prof is None:
                        own_prefill[r.rid] = 0.0
                    elif not r.cached_tokens:
                        own_prefill[r.rid] = p_prof.prefill_time(r.input_len) * p_corr
                    else:
                        own_prefill[r.rid] = prefill_seconds(p_prof, r) * p_corr
                else:
                    queue.append(r)
            if queue:
                prefill_ends = (
                    [end * p_corr for end in queued_prefill_ends(p_prof, queue)]
                    if p_prof is not None
                    else [0.0] * len(queue)
                )
                for done, r in zip(prefill_ends, queue, strict=True):
                    prefilled[r.rid] = done

        estimate = self.controller.demand.output_estimator() if self._is_adaptive else None
        best_key: tuple[float, int, str] | None = None
        best_iid: str | None = None
        for inst in pool:
            iid = inst.iid
            step_i = steps[iid]
            handoff_i = mon.handoff_delay(iid) or handoff_mean
            free: list[float] = []
            for r in seated_by_iid[iid]:
                rem_h = mon.remaining_handoff_s(
                    iid, r.rid, handoff_i, prefilling=r.rid in prefilled
                )
                start_s = prefilled.get(r.rid, 0.0)
                if estimate is not None:
                    exp = estimate(r)
                    left = (
                        exp - r.output_len
                        if exp > r.output_len
                        else (max(0, r.wanted_len - r.output_len) if r.wanted_len > 0 else None)
                    )
                else:
                    left = max(0, r.wanted_len - r.output_len) if r.wanted_len > 0 else None
                free.append(math.inf if left is None else (start_s + rem_h + left * step_i))
            unseated_legs = unseated_by_iid[iid]
            if unseated_legs and free:
                heapq.heapify(free)
                for r in unseated_legs:
                    start_u = own_prefill.get(r.rid, 0.0)
                    if estimate is not None:
                        exp = estimate(r)
                        left = (
                            exp - r.output_len
                            if exp > r.output_len
                            else (max(0, r.wanted_len - r.output_len) if r.wanted_len > 0 else None)
                        )
                    else:
                        left = max(0, r.wanted_len - r.output_len) if r.wanted_len > 0 else None
                    last_u = math.inf if left is None else (start_u + handoff_i + left * step_i)
                    heapq.heapreplace(free, free[0] + last_u)
            behind = len(inst.decode) - seats[iid]
            idx_in_free = behind - len(unseated_legs)
            if idx_in_free <= 0:
                if idx_in_free == 0 and free:
                    first_end = free[0] if unseated_legs else min(free)
                else:
                    first_end = math.inf
            elif idx_in_free < len(free):
                first_end = sorted(free)[idx_in_free]
            else:
                first_end = math.inf
            cand_key = (first_end, behind, iid)
            if best_key is None or cand_key < best_key:
                best_key = cand_key
                best_iid = iid
        return best_iid

    def _enqueue_waiting_seat(self, rt: _EngineRuntime, ctx: _ReqContext) -> None:
        rt.waiting_seats.append(ctx)
        if ctx.seat_deadline_handle is None and 0.0 <= ctx.deadline_s < math.inf:
            ctx.seat_deadline_handle = self.loop.at(
                max(self.clock._now, ctx.deadline_s), self._on_waiting_seat_deadline, ctx
            )

    def _on_waiting_seat_deadline(self, ctx: _ReqContext) -> None:
        ctx.seat_deadline_handle = None
        if not ctx.finished and not ctx.decode_seated:
            self._expire_request(ctx)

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
                    self._enqueue_waiting_seat(rt, ctx)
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
            self._enqueue_waiting_seat(decode_rt, ctx)

    def _start_prefill_execution(self, ctx: _ReqContext, prefill_iid: str) -> None:
        if ctx.finished or ctx.prefill_started:
            return
        now = self.clock._now
        if now >= ctx.deadline_s:
            self._expire_request(ctx)
            return
        ctx.prefill_started = True
        req = ctx.request
        rt = self._runtimes[prefill_iid]
        hashes = ctx.arrival.hash_ids
        warm = not req.borrowed
        reused_cold = False
        if not hashes and not self._is_aggregated:
            matched = 0
            cs = rt.cache_state
            cs.tail_tokens += req.input_len
            ctx.prefill_tail_held = req.input_len
            if cs.unpinned and (
                (len(cs.unpinned) + len(cs.pins)) * self._block_size
                + cs.tail_tokens
                + cs.generated_tokens
                > cs.kv_capacity_tokens
            ):
                self.cache._evict_overflow(cs)
            if req.cached_tokens:
                req.cached_tokens.pop(prefill_iid, None)
            ctx.placed_cached_tokens = 0
            sim_sched = self._sim_scheduler
            if (
                warm
                and sim_sched._last_prefill_choice[0] == req.rid
                and sim_sched._last_prefill_choice[1] == prefill_iid
            ):
                solo_s, batched_s, own_c, q_s = sim_sched._last_prefill_metrics
                reused_cold = True
        else:
            matched = self.cache.acquire(prefill_iid, req.rid, hashes, req.input_len)
            ctx.prefill_cache_held = True
            prev_cached = req.cached_tokens.get(prefill_iid, 0)
            if warm and matched > 0:
                req.cached_tokens[prefill_iid] = matched
            elif prefill_iid in req.cached_tokens and not warm:
                pass
            else:
                req.cached_tokens.pop(prefill_iid, None)
            ctx.placed_cached_tokens = matched if warm else 0
            if req.cached_tokens.get(prefill_iid, 0) != prev_cached:
                self._sim_scheduler.invalidate_prefill(prefill_iid, req)

        profile = rt.profile
        eff_matched = matched if warm else 0
        if not reused_cold:
            if isinstance(profile, _CachedProfile):
                solo_s, batched_s, own_c, q_s = profile.physical_metrics(req.input_len, eff_matched)
            else:
                solo_s, batched_s, own_c, q_s = _compute_physical_prefill_terms(
                    profile, req.input_len, eff_matched
                )

        if self._lite_monitor:
            p_inst = self.monitor.instances[prefill_iid]
            if rt.sent_prefills == 0 and not p_inst.decode:
                if reused_cold:
                    ctx.prefill_priced_s = solo_s
                elif isinstance(profile, _CachedProfile):
                    ctx.prefill_priced_s = profile.prefill_metrics(
                        req.input_len, eff_matched, warm=True
                    )[0]
                else:
                    ctx.prefill_priced_s = prefill_seconds(profile, req)
                rt.sole_prefill_ctx = ctx
            else:
                rt.sole_prefill_ctx = None
            rt.sent_prefills += 1
            ctx.prefill_sent_on_rt = True
        else:
            self.monitor.prefill_sent(prefill_iid, req.rid)

        leftover_slow: float | None = None
        if (
            rt.active_streams
            and self._is_adaptive
            and self.monitor.instances[prefill_iid].role is Role.PREFILL
            and profile.decode_prefill_slowdown is None
        ):
            rem_un = req.input_len - eff_matched
            uncached = rem_un if rem_un > 1 else 1
            chunks = (uncached + 511) // 512
            if chunks < 1:
                chunks = 1
            eff_tok = rt.cohort_tokens if rt.cohort_tokens <= rt.kv_limit else rt.kv_limit
            raw_step = (
                rt.tpot_slope * eff_tok
                + rt.tpot_req_slope * len(rt.active_streams)
                + rt.tpot_intercept
            )
            decode_step_s = raw_step if raw_step > 0.0 else 0.0
            extra_s = chunks * decode_step_s
            if solo_s > 0.0 and extra_s > 0.0:
                stretch = (solo_s + extra_s) / solo_s
                solo_s *= stretch
                batched_s *= stretch
                own_c *= stretch
                q_s *= stretch
                leftover_slow = 1.0 / stretch

        prev_busy = rt.prefill_busy_until
        if prev_busy <= now:
            rt.prefill_batch_constant = own_c
            end_s = now + solo_s
            added_stall_s = solo_s
        else:
            if profile.ttft_queue_c is not None:
                diff_c = own_c - rt.prefill_batch_constant
                extra_c = diff_c if diff_c > 0.0 else 0.0
                if own_c > rt.prefill_batch_constant:
                    rt.prefill_batch_constant = own_c
                marginal_s = batched_s + q_s + extra_c
            else:
                marginal_s = solo_s
            solo_end = now + solo_s
            q_end = prev_busy + marginal_s
            end_s = solo_end if solo_end >= q_end else q_end
            diff_stall = end_s - prev_busy
            added_stall_s = diff_stall if diff_stall > 0.0 else 0.0

        rt.prefill_busy_until = end_s
        rt.active_prefills += 1
        if profile.decode_prefill_slowdown is not None or leftover_slow is not None:
            self._apply_prefill_slowdown(
                rt, now, end_s, added_stall_s, effective_slowdown=leftover_slow
            )
        diff_served = end_s - now
        served_s = diff_served if diff_served > 0.0 else 0.0
        if self._in_fast_run:
            ctx.served_prefill_s = served_s
            heapq.heappush(self._fast_heap, (end_s, self._next_seq(), 0, ctx, rt))
        else:
            self.loop._at_fast(end_s, self._cb_prefill_complete, ctx, prefill_iid, served_s)

    def _apply_prefill_slowdown(
        self,
        rt: _EngineRuntime,
        now: float,
        prefill_end_s: float,
        added_stall_s: float,
        *,
        effective_slowdown: float | None = None,
    ) -> None:
        slowdown = (
            rt.profile.decode_prefill_slowdown
            if rt.profile.decode_prefill_slowdown is not None
            else effective_slowdown
        )
        if slowdown is None or slowdown <= 0.0 or added_stall_s <= 0.0:
            return
        rt.leftover_slowdown = effective_slowdown or 0.0
        if rt.active_streams and rt.profile.decode_prefill_max_share is not None:
            interval = rt.profile.token_interval(
                min(rt.cohort_tokens, rt.kv_limit), len(rt.active_streams)
            )
            cursor = rt.cohort_cursor
            rem_s = (
                sum(max(0, s.finish_cursor - cursor) for s in rt.active_streams)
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
        rt.slowdown_handle = self.loop._at_fast(rt.slowdown_until, self._cb_slowdown_end, rt)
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
        prefill_rt: _EngineRuntime | None = None,
    ) -> None:
        rt = self._runtimes[prefill_iid] if prefill_rt is None else prefill_rt
        if rt.active_prefills > 0:
            rt.active_prefills -= 1
        if ctx.finished:
            if ctx.prefill_tail_held:
                cs = rt.cache_state
                cs.tail_tokens = max(0, cs.tail_tokens - ctx.prefill_tail_held)
                ctx.prefill_tail_held = 0
            if ctx.prefill_cache_held:
                self.cache.release(prefill_iid, ctx.request.rid)
                ctx.prefill_cache_held = False
            return
        now = self.clock._now
        ctx.prefilled_at_s = now
        ctx.last_token_at_s = now
        if self._lite_monitor:
            mon = self._sim_monitor
            rid = ctx.request.rid
            if rt.sole_prefill_ctx is ctx:
                if ctx.prefill_priced_s > 0.0:
                    pw = rt.prefill_win
                    pw.served_s += served_s
                    pw.priced_s += ctx.prefill_priced_s
                    pw.count += 1
                rt.sole_prefill_ctx = None
            p_map = rt.prefill_map
            if p_map.pop(rid, None) is not None:
                mon._prefill_total -= 1
                if ctx.prefill_sent_on_rt:
                    if rt.sent_prefills > 0:
                        rt.sent_prefills -= 1
                    ctx.prefill_sent_on_rt = False
                q_warm = rt.prefill_q_warm
                q_warm.pop_head(rid)
                rt.last_prefill_activity_s = now
            w = rt.price_win
            w.integral += w.current * (now - w.anchor)
            w.anchor = now
            p_len = len(p_map)
            if p_len == 0:
                if rt.prefill_q_warm.count:
                    rt.prefill_q_warm.clear()
                w.current = 0.0
            else:
                q_warm = rt.prefill_q_warm
                if q_warm.count == p_len:
                    res_total = q_warm.res_total
                    res_const = q_warm.res_const
                else:
                    res_total, res_const = q_warm.totals(rt.profile, rt.inst, warm=True)
                w.current = (res_total + res_const) * rt.prefill_corr
            if self._queues_enabled and self._any_queue_waiters():
                self._notify_queues()
        else:
            self._sim_scheduler.record_answer(prefill_iid, "prefill")
            self.monitor.prefill_served(prefill_iid, ctx.request.rid, served_s, attempt=1)
            self.monitor.first_token(prefill_iid, ctx.request.rid)

        if now >= ctx.deadline_s:
            self._expire_request(ctx)
            return

        req = ctx.request
        if req.single_leg:
            if self._is_aggregated:
                self.monitor.dispatched(prefill_iid, replace(req, phase=Phase.DECODE))
                inst = self.monitor.instances[prefill_iid]
                inst.decode[req.rid] = req
            ctx.decode_iid = prefill_iid
            ctx.decode_cache_held = ctx.prefill_cache_held
            ctx.prefill_cache_held = False
            ctx.decode_tail_held = ctx.prefill_tail_held
            ctx.prefill_tail_held = 0
            self._emit_first_decode_token(ctx, prefill_iid, single_leg=True)
            return

        if self.kv_handoff.concurrent:
            if ctx.decode_iid is None:
                raise RuntimeError("concurrent handoff requires pre-placed decode engine")
            self._start_kv_handoff(ctx, ctx.decode_iid)
            return

        if not self._queues_enabled:
            req.phase = Phase.DECODE
            min_lim = self._min_decode_seat_limit if self._is_predictive else self._min_seq_limit
            if self._fast_steady and self._in_fast_run:
                sim_mon = self._sim_monitor
                if sim_mon._cached_role_epoch != sim_mon._role_epoch[0]:
                    sim_mon._refresh_role_tuples()
                d_entries = sim_mon._decode_entries
                d_len_e = len(d_entries)
                if d_len_e > 0:
                    skip_prod = d_len_e > 1
                    is_pred = self._is_predictive
                    tpot_slo_p = self.slo.tpot_s
                    req_len = req.input_len
                    be_rt: _EngineRuntime | None = None
                    be_inst: Instance | None = None
                    be_p0 = math.inf
                    be_share = math.inf
                    be_p1 = math.inf
                    be_iid = ""
                    ba_rt: _EngineRuntime | None = None
                    ba_inst: Instance | None = None
                    ba_p0 = math.inf
                    ba_p1 = math.inf
                    ba_iid = ""
                    for d_iid, d_inst, d_rt, _p, d_win in d_entries:
                        if skip_prod and d_iid == prefill_iid:
                            continue
                        d_cnt_cur = len(d_rt.decode_map)
                        seat_lim = d_rt.pred_seat_limit if is_pred else d_rt.max_num_seqs
                        if seat_lim > 0 and d_cnt_cur >= seat_lim:
                            continue
                        unsynced = 0
                        if (
                            now >= d_rt.next_step_at_s
                            and d_rt.active_streams
                            and d_rt.scheduled_steps > 0
                        ):
                            dt = now - d_rt.cohort_synced_at
                            if dt > 0.0 and d_rt.cohort_i0 > 0.0:
                                work = d_rt.step_progress_s + d_rt.cohort_rate * dt
                                if work >= d_rt.cohort_i0:
                                    k_est = int(work / d_rt.cohort_i0)
                                    if k_est > d_rt.scheduled_steps:
                                        k_est = d_rt.scheduled_steps
                                    unsynced = k_est * len(d_rt.active_streams)
                        n_req = d_cnt_cur + 1
                        if d_rt.dec_max_req and n_req > d_rt.dec_max_req:
                            headroom = 0.0
                        elif d_rt.inv_tpot_slope > 0.0:
                            cap = d_rt.headroom_base - d_rt.headroom_step * n_req
                            headroom = (
                                0.0
                                if cap <= 0.0
                                else (cap if cap <= d_rt.dec_max_kv else d_rt.dec_max_kv)
                            )
                        else:
                            rem_t = tpot_slo_p / d_win.correction - (
                                d_rt.tpot_intercept + d_rt.tpot_req_slope * n_req
                            )
                            headroom = 0.0 if rem_t <= 0.0 else d_rt.dec_max_kv
                        held = d_rt.decode_tokens + unsynced + req_len
                        p0 = 0 if not d_rt.prefill_map else d_inst.prefill_tokens()
                        p1 = held - headroom
                        if p1 <= 0.0:
                            share = math.inf if headroom <= 0.0 else held / headroom
                            if p0 < be_p0 or (
                                p0 == be_p0
                                and (
                                    share < be_share
                                    or (
                                        share == be_share
                                        and (p1 < be_p1 or (p1 == be_p1 and d_iid < be_iid))
                                    )
                                )
                            ):
                                be_p0 = p0
                                be_share = share
                                be_p1 = p1
                                be_iid = d_iid
                                be_inst = d_inst
                                be_rt = d_rt
                        elif be_inst is None and (
                            p0 < ba_p0
                            or (p0 == ba_p0 and (p1 < ba_p1 or (p1 == ba_p1 and d_iid < ba_iid)))
                        ):
                            ba_p0 = p0
                            ba_p1 = p1
                            ba_iid = d_iid
                            ba_inst = d_inst
                            ba_rt = d_rt

                    if be_inst is not None and be_rt is not None:
                        c_inst, c_rt = be_inst, be_rt
                    else:
                        if ba_inst is not None:
                            self._sim_scheduler.unserved += 1
                        c_inst, c_rt = ba_inst, ba_rt  # type: ignore[assignment]
                    if c_inst is not None and c_rt is not None:
                        c_iid = c_inst.iid
                        c_dmap = c_rt.decode_map
                        already_in_dec = ctx.decode_iid is not None and req.rid in c_dmap
                        if not already_in_dec:
                            c_rt.sent_delta += 1
                            if c_rt.sole_prefill_ctx is not None:
                                c_rt.sole_prefill_ctx = None
                            c_dmap[req.rid] = req
                            sim_mon._decode_total += 1
                            c_rt.decode_tokens += req_len
                            if req.priority == "P2":
                                c_rt.p2_decode_tokens += req_len
                            ctx.decode_placed_iid = c_iid
                            ctx.decode_placed_at_s = now
                            dec_cnt = len(c_dmap)
                            if c_rt.max_num_seqs <= 0 or dec_cnt <= c_rt.max_num_seqs:
                                ctx.decode_seated_at_s = now
                            else:
                                ctx.decode_seated_at_s = -1.0
                                sim_mon._seat_overflow_engines.add(c_iid)
                                if sim_mon._cached_seat_waiting is not None:
                                    sim_mon._cached_seat_waiting.add(req.rid)
                                self._fast_steady = False
                            ctx.decode_iid = c_iid
                            ctx.decode_rt = c_rt
                        else:
                            self._dispatch_decode(ctx, c_inst)
                        if self.role_switcher.engine_held:
                            self._note_handoff(prefill_iid, c_iid)
                        ctx.leg_began_iid = c_iid
                        ctx.leg_began_at_s = now
                        if ctx.decode_seat_at_s is None:
                            bound = self._default_first_token_bound
                            if bound is not None and bound > 0.0:
                                ctx.first_token_due_s = now + bound
                        else:
                            self._arm_leg_started(ctx, c_iid)
                        held_seats = (
                            len(c_rt.active_streams)
                            + len(c_rt.pending_joins)
                            + c_rt.handoffs_inflight
                        )
                        init_tok = req_len + 1
                        can_seat = held_seats < c_rt.max_num_seqs and (
                            held_seats == 0
                            or (
                                c_rt.cohort_tokens
                                + (
                                    sum(c.request.input_len + 1 for c in c_rt.pending_joins)
                                    if c_rt.pending_joins
                                    else 0
                                )
                                + init_tok
                                <= c_rt.kv_limit
                            )
                        )
                        if can_seat:
                            ctx.decode_seated = True
                            c_rt.handoffs_inflight += 1
                            if prefill_iid == c_iid:
                                self._on_handoff_complete(ctx, c_iid, c_rt)
                            else:
                                h_s = self._handoff_base_s + self._handoff_per_tok_s * req_len
                                if h_s <= 0.0:
                                    self._on_handoff_complete(ctx, c_iid, c_rt)
                                else:
                                    if not already_in_dec:
                                        c_rt.inflight_decode_ctxs[req.rid] = ctx
                                    heapq.heappush(
                                        self._fast_heap,
                                        (now + h_s, self._next_seq(), 1, ctx, c_rt),
                                    )
                        else:
                            if not already_in_dec:
                                c_rt.inflight_decode_ctxs[req.rid] = ctx
                            self._enqueue_waiting_seat(c_rt, ctx)
                        return

            exclude: set[str] | None = None
            if self.scheduler.stale_handoff is not None:
                stale_ex = self.scheduler.stale_decode_engines(req, set())
                if stale_ex:
                    exclude = stale_ex
            if exclude is not None or not (
                min_lim > 0 and self._sim_monitor._decode_total < min_lim
            ):
                seated_ex = self._seated_decode_engines(req, exclude or set())
                if seated_ex:
                    exclude = seated_ex if exclude is None else (exclude | seated_ex)
            try:
                decode_inst = self._sim_scheduler.place(req, exclude)
                if decode_inst is None:
                    raise RuntimeError("no schedulable instances")
                self._dispatch_decode(ctx, decode_inst)
            except Exception as exc:
                self._fail_admission_or_queue(ctx, exc)
                return
            self._on_sequential_decode_placed(ctx, decode_inst)
            return

        def claim_decode(decode_inst: Instance) -> None:
            self._dispatch_decode(ctx, decode_inst)

        self._place_phase(
            ctx,
            phase=Phase.DECODE,
            claim=claim_decode,
            on_placed=lambda decode_inst: self._on_sequential_decode_placed(ctx, decode_inst),
        )

    def _on_sequential_decode_placed(self, ctx: _ReqContext, decode_inst: Instance) -> None:
        if ctx.prefill_iid is None:
            raise RuntimeError("sequential decode placement requires prefill engine")
        if self.role_switcher.engine_held:
            self._note_handoff(ctx.prefill_iid, decode_inst.iid)
        decode_rt = self._runtimes[decode_inst.iid]
        self._arm_leg_started(ctx, decode_inst.iid)
        if self._can_take_decode_seat(decode_rt, ctx.request.input_len + 1):
            ctx.decode_seated = True
            decode_rt.handoffs_inflight += 1
            self._start_kv_handoff(ctx, decode_inst.iid)
        else:
            self._enqueue_waiting_seat(decode_rt, ctx)

    def _arm_leg_started(self, ctx: _ReqContext, decode_iid: str) -> None:
        limit = self.config.first_token_timeout_s
        now = self.clock._now
        if self._lite_monitor:
            if ctx.decode_started_on:
                return
            ctx.leg_began_iid = decode_iid
            ctx.leg_began_at_s = now
            if limit <= 0.0:
                return
            if ctx.decode_seat_at_s is None:
                bound = self._default_first_token_bound
                if bound is not None and bound > 0.0:
                    ctx.first_token_due_s = now + bound
                return
            seat_wait_s = max(0.0, ctx.decode_seat_at_s - now)
            total_limit = self.kv_handoff.first_token_bound(limit + seat_wait_s)
            if total_limit is not None and 0.0 < total_limit < math.inf:
                ctx.first_token_due_s = now + total_limit
                if seat_wait_s > 0.0:
                    calibrated = self._default_first_token_bound
                    if calibrated is not None and calibrated > 0.0:
                        ctx.calibrated_due_s = now + calibrated
            return

        rid = ctx.request.rid
        if limit <= 0.0:
            self.monitor.leg_started(decode_iid, rid, None)
            return
        if (
            self.kv_handoff.concurrent or ctx.decode_seat_at_s is None
        ) and not self.monitor.instances[decode_iid].prefill:
            if rid not in self.monitor._decode_started:
                self.monitor._leg_began[rid] = (decode_iid, now)
                bound = self._default_first_token_bound
                if bound is not None and bound > 0.0:
                    self.monitor._first_token_due[rid] = (decode_iid, now + bound)
            return
        seat_wait_s = (
            0.0
            if self.kv_handoff.concurrent or ctx.decode_seat_at_s is None
            else max(0.0, ctx.decode_seat_at_s - now)
        )
        lent_s = self.monitor.lent_prefill_s(decode_iid)
        calibrated = self.kv_handoff.first_token_bound(limit + lent_s)
        total_limit = self.kv_handoff.first_token_bound(limit + lent_s + seat_wait_s)
        self.monitor.leg_started(
            decode_iid,
            rid,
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
        now = self.clock._now
        if now >= ctx.deadline_s:
            self._expire_request(ctx)
            return
        if ctx.prefill_iid == decode_iid:
            self._on_handoff_complete(ctx, decode_iid)
            return
        handoff_s = self._handoff_base_s + self._handoff_per_tok_s * ctx.request.input_len
        if handoff_s <= 0.0:
            self._on_handoff_complete(ctx, decode_iid)
        elif self._in_fast_run:
            heapq.heappush(
                self._fast_heap,
                (now + handoff_s, self._next_seq(), 1, ctx, self._runtimes[decode_iid]),
            )
        else:
            self.loop._at_fast(now + handoff_s, self._cb_handoff_complete, ctx, decode_iid)

    def _on_handoff_complete(
        self,
        ctx: _ReqContext,
        decode_iid: str,
        decode_rt: _EngineRuntime | None = None,
    ) -> None:
        rt = self._runtimes[decode_iid] if decode_rt is None else decode_rt
        if rt.handoffs_inflight > 0:
            rt.handoffs_inflight -= 1
        if ctx.prefill_tail_held and ctx.prefill_iid is not None:
            p_rt = ctx.prefill_rt
            p_cs = (
                p_rt.cache_state
                if p_rt is not None
                else self._runtimes[ctx.prefill_iid].cache_state
            )
            rem_pt = p_cs.tail_tokens - ctx.prefill_tail_held
            p_cs.tail_tokens = rem_pt if rem_pt > 0 else 0
            ctx.prefill_tail_held = 0
        if ctx.prefill_cache_held and ctx.prefill_iid is not None:
            self.cache.release(ctx.prefill_iid, ctx.request.rid)
            ctx.prefill_cache_held = False
        if self._elastic_draining and ctx.prefill_iid is not None:
            self._check_elastic_drain_complete(ctx.prefill_iid)
        if ctx.finished:
            if rt.waiting_seats:
                self._promote_waiting_seats(rt)
            return
        now = self.clock._now
        if now >= ctx.deadline_s:
            self._expire_request(ctx)
            if rt.waiting_seats:
                self._promote_waiting_seats(rt)
            return
        req = ctx.request
        dec_tokens = req.input_len + 1
        if not self._is_aggregated:
            cs = rt.cache_state
            cs.tail_tokens += dec_tokens
            ctx.decode_tail_held = dec_tokens
            if cs.unpinned and (
                (len(cs.unpinned) + len(cs.pins)) * self._block_size
                + cs.tail_tokens
                + cs.generated_tokens
                > cs.kv_capacity_tokens
            ):
                self.cache._evict_overflow(cs)
            if self._lite_monitor:
                ctx.first_token_at_s = now
                ctx.last_token_at_s = now
                if ctx.slot_wait_first_s is not None:
                    self.scheduler.slot_headroom.note(
                        now - ctx.arrival.at_s - ctx.slot_wait_first_s
                    )
                    ctx.slot_wait_first_s = None
                mon = self._sim_monitor
                if rt.inflight_decode_ctxs:
                    rt.inflight_decode_ctxs.pop(req.rid, None)
                prev = ctx.prefilled_at_s
                if prev is not None:
                    if mon._cold and decode_iid in mon._cold:
                        mon._cold.discard(decode_iid)
                        mon._warm_at[decode_iid] = now
                        rt.warm_at = now
                    elif prev >= rt.warm_at:
                        cal = ctx.calibrated_due_s
                        if cal <= 0.0 or now <= cal:
                            hw = rt.handoff_win
                            hw.total_s += now - prev
                            hw.count += 1
                            lw = rt.slot_lead_win
                            if ctx.decode_placed_iid == decode_iid:
                                lead = prev - ctx.decode_placed_at_s
                                if lead > 0.0:
                                    lw.total_s += lead
                            lw.count += 1
                if ctx.leg_began_iid == decode_iid and ctx.leg_began_at_s > rt.served_began:
                    rt.served_began = ctx.leg_began_at_s
                    mon._served_began[decode_iid] = ctx.leg_began_at_s
                if mon._missed_first_token and decode_iid in mon._missed_first_token:
                    mon._missed_first_token.discard(decode_iid)
                    if self._any_queue_waiters():
                        self._notify_queues()
                ctx.first_token_due_s = 0.0
                ctx.calibrated_due_s = 0.0
                ctx.decode_started_on = decode_iid
                req.output_len += 1
                rt.decode_tokens += 1
                if req.priority == "P2":
                    rt.p2_decode_tokens += 1
                decoding = rt.decoding_pair
                decoding[0] += 1
                decoding[1] += req.input_len + req.output_len
                remaining = ctx.arrival.output_tokens - 1
                if remaining <= 0:
                    self._complete_request(ctx, decode_iid, False, now, rt)
                    return
                self._enter_decode_cohort(rt, ctx, remaining, now)
                return
        else:
            self.cache.acquire(decode_iid, req.rid, ctx.arrival.hash_ids, dec_tokens)
            ctx.decode_cache_held = True
        self._emit_first_decode_token(ctx, decode_iid, False, rt)

    def _emit_first_decode_token(
        self,
        ctx: _ReqContext,
        decode_iid: str,
        single_leg: bool = False,
        decode_rt: _EngineRuntime | None = None,
    ) -> None:
        now = self.clock._now
        ctx.first_token_at_s = now
        ctx.last_token_at_s = now
        if ctx.slot_wait_first_s is not None:
            self.scheduler.slot_headroom.note(now - ctx.arrival.at_s - ctx.slot_wait_first_s)
            ctx.slot_wait_first_s = None

        rt = self._runtimes[decode_iid] if decode_rt is None else decode_rt
        req = ctx.request
        if single_leg and not self._is_aggregated:
            req.output_len = 1
        else:
            self.monitor.output_token(decode_iid, req.rid)
            if single_leg and self._is_aggregated:
                self.cache.update_request_tokens(decode_iid, req.rid, req.input_len + 1)

        remaining = ctx.arrival.output_tokens - 1
        if remaining <= 0:
            self._complete_request(ctx, decode_iid, single_leg, now, rt)
            return
        self._enter_decode_cohort(rt, ctx, remaining, now)

    def _enter_decode_cohort(
        self,
        rt: _EngineRuntime,
        ctx: _ReqContext,
        remaining: int,
        now: float,
    ) -> None:

        if rt.active_streams and rt.cohort_rate > 0.0:
            dt = now - rt.cohort_synced_at
            if dt >= 0.0:
                work = rt.step_progress_s + rt.cohort_rate * dt
                if work < rt.cohort_i0:
                    rt.step_progress_s = work
                    rt.cohort_synced_at = now
                    if work > 0.0:
                        had_joins = bool(rt.pending_joins)
                        rt.pending_joins.append(ctx)
                        if not (had_joins and rt.post_join_steps == 0 and rt.scheduled_steps == 1):
                            self._schedule_cohort(rt, reschedule=True)
                        return

        self._sync_cohort(rt, now)
        if not rt.active_streams or rt.step_progress_s == 0.0:
            self._admit_into_cohort(rt, ctx, remaining, now)
            self._schedule_cohort(rt, reschedule=True)
        else:
            rt.pending_joins.append(ctx)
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
        finish_cursor = rt.cohort_cursor + remaining
        ctx.join_cursor = rt.cohort_cursor
        ctx.finish_cursor = finish_cursor
        ctx.base_output_len = ctx.request.output_len
        rt.active_streams.add(ctx)
        if ctx.request.priority == "P2":
            rt.p2_active_streams += 1
        heapq.heappush(rt.finish_heap, (finish_cursor, ctx.index, ctx))
        rt.cohort_tokens += ctx.request.input_len + ctx.request.output_len

    def _materialize_cohort(self, rt: _EngineRuntime) -> None:
        if not rt.active_streams:
            return
        cursor = rt.cohort_cursor
        last_at = rt.last_cohort_token_at
        if self._lite_monitor:
            for stream in rt.active_streams:
                delta = cursor - stream.join_cursor
                if delta > 0:
                    stream.request.output_len = stream.base_output_len + delta
                    stream.base_output_len = stream.request.output_len
                    stream.join_cursor = cursor
                    if last_at > 0.0:
                        stream.last_token_at_s = last_at
            return
        last_tokens = self.monitor._last_token
        for stream in rt.active_streams:
            delta = cursor - stream.join_cursor
            if delta > 0:
                stream.request.output_len = stream.base_output_len + delta
                stream.base_output_len = stream.request.output_len
                stream.join_cursor = cursor
                if last_at > 0.0:
                    last_tokens[stream.request.rid] = last_at

    def _pop_finished_streams(self, rt: _EngineRuntime, done_s: float) -> list[_ReqContext]:
        finished: list[_ReqContext] = []
        cursor = rt.cohort_cursor
        heap = rt.finish_heap
        while heap and heap[0][0] <= cursor:
            fc, idx_h, stream = heapq.heappop(heap)
            if not stream.finished and stream.index == idx_h and stream.finish_cursor == fc:
                finished.append(stream)
        if finished:
            if self._lite_monitor:
                for stream in finished:
                    delta = cursor - stream.join_cursor
                    if delta > 0:
                        stream.request.output_len = stream.base_output_len + delta
                        stream.base_output_len = stream.request.output_len
                        stream.join_cursor = cursor
                    stream.last_token_at_s = done_s
            else:
                last_tokens = self.monitor._last_token
                for stream in finished:
                    delta = cursor - stream.join_cursor
                    if delta > 0:
                        stream.request.output_len = stream.base_output_len + delta
                        stream.base_output_len = stream.request.output_len
                        stream.join_cursor = cursor
                    last_tokens[stream.request.rid] = done_s
        return finished

    def _decode_rate(self, rt: _EngineRuntime, now: float) -> float:
        if now < rt.slowdown_until:
            slowdown = (
                rt.profile.decode_prefill_slowdown
                if rt.profile.decode_prefill_slowdown is not None
                else rt.leftover_slowdown
            )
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

        if rt.pending_joins and rt.post_join_steps > 0:
            work_1 = rt.step_progress_s + rate * dt
            i0_1 = rt.cohort_i0
            if work_1 < i0_1:
                rt.step_progress_s = work_1
                rt.cohort_synced_at = now
                return
            leftover_1 = max(0.0, work_1 - i0_1)
            t_join = now - (leftover_1 / rate)
            self._apply_cohort_tokens(rt, 1, rt.batch_wall_start_s, t_join)
            rt.cohort_synced_at = t_join
            rt.batch_wall_start_s = t_join
            rt.step_progress_s = 0.0
            if rt.finish_heap and rt.finish_heap[0][0] <= rt.cohort_cursor:
                finished_1 = self._pop_finished_streams(rt, t_join)
                if finished_1:
                    rt.cohort_timer_gen += 1
                    if rt.cohort_due_s < math.inf:
                        rt.cohort_due_s = math.inf
                        if self._cohort_min_rt is rt:
                            self._cohort_dirty = True
                    if rt.cohort_handle is not None:
                        self.loop.cancel(rt.cohort_handle)
                        rt.cohort_handle = None
                    for stream in finished_1:
                        self._complete_request(
                            stream, rt.iid, stream.request.single_leg, t_join, rt
                        )
            self._drain_pending_joins(rt, t_join)
            if not rt.active_streams:
                rt.cohort_synced_at = now
                rt.batch_wall_start_s = now
                rt.scheduled_steps = 0
                rt.post_join_steps = 0
                rt.next_step_at_s = math.inf
                return
            r_post = len(rt.active_streams)
            eff_post = rt.cohort_tokens if rt.cohort_tokens <= rt.kv_limit else rt.kv_limit
            i0_p = rt.tpot_slope * eff_post + rt.tpot_req_slope * r_post + rt.tpot_intercept
            rt.cohort_i0 = i0_p if i0_p > 0.0 else 0.0
            rt.cohort_delta = rt.tpot_slope * r_post if rt.cohort_tokens < rt.kv_limit else 0.0
            rt.scheduled_steps = rt.post_join_steps
            rt.post_join_steps = 0
            rt.next_step_at_s = t_join + (rt.cohort_i0 / rate)
            dt = now - t_join
            if dt <= 0.0:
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
        self._apply_cohort_tokens(rt, k, rt.batch_wall_start_s, t_k_done)
        rt.batch_wall_start_s = t_k_done
        rt.step_progress_s = leftover
        rt.scheduled_steps = max(0, max_k - k)
        rt.cohort_i0 = i0 + k * delta
        if rt.scheduled_steps > 0:
            rem_next = rt.cohort_i0 - leftover
            rt.next_step_at_s = now + (rem_next / rate) - 1e-12 if rem_next > 0.0 else now
        else:
            rt.next_step_at_s = math.inf
        if rt.scheduled_steps == 0 and rt.pending_joins and leftover == 0.0:
            self._drain_pending_joins(rt, t_k_done)

        if rt.finish_heap and rt.finish_heap[0][0] <= rt.cohort_cursor:
            finished = self._pop_finished_streams(rt, t_k_done)
            if finished:
                rt.cohort_timer_gen += 1
                if rt.cohort_due_s < math.inf:
                    rt.cohort_due_s = math.inf
                    if self._cohort_min_rt is rt:
                        self._cohort_dirty = True
                if rt.cohort_handle is not None:
                    self.loop.cancel(rt.cohort_handle)
                    rt.cohort_handle = None
                rt.step_progress_s = 0.0
                for stream in finished:
                    self._complete_request(stream, rt.iid, stream.request.single_leg, t_k_done, rt)
                if rt.pending_joins:
                    self._drain_pending_joins(rt, now)
                self._schedule_cohort(rt, reschedule=True)

    def _schedule_cohort(self, rt: _EngineRuntime, *, reschedule: bool = False) -> None:
        now = self.clock._now
        if reschedule:
            rt.cohort_timer_gen += 1
            if rt.cohort_due_s < math.inf:
                rt.cohort_due_s = math.inf
                if self._cohort_min_rt is rt:
                    self._cohort_dirty = True
            if rt.cohort_handle is not None:
                self.loop.cancel(rt.cohort_handle)
                rt.cohort_handle = None
        rt.post_join_steps = 0
        if rt.step_progress_s == 0.0 and rt.pending_joins:
            self._drain_pending_joins(rt, now)
        if not rt.active_streams:
            rt.step_progress_s = 0.0
            rt.scheduled_steps = 0
            rt.next_step_at_s = math.inf
            return

        rate = self._decode_rate(rt, now) if now < rt.slowdown_until else 1.0
        rt.cohort_rate = rate
        r_count = len(rt.active_streams)
        eff_tokens = rt.cohort_tokens if rt.cohort_tokens <= rt.kv_limit else rt.kv_limit
        raw_i0 = rt.tpot_slope * eff_tokens + rt.tpot_req_slope * r_count + rt.tpot_intercept
        i0 = raw_i0 if raw_i0 > 0.0 else 0.0
        delta = rt.tpot_slope * r_count if rt.cohort_tokens < rt.kv_limit else 0.0
        rt.cohort_i0 = i0
        rt.cohort_delta = delta

        if rate <= 0.0:
            rt.scheduled_steps = 0
            rt.next_step_at_s = math.inf
            return
        rem_first = i0 - rt.step_progress_s
        rt.next_step_at_s = now + (rem_first / rate) - 1e-12 if rem_first > 0.0 else now

        if rt.pending_joins and not self._token_stepping and now >= rt.slowdown_until:
            heap_m = rt.finish_heap
            cur_m = rt.cohort_cursor
            min_existing = 1
            while heap_m:
                fc_m, idx_m, st_m = heap_m[0]
                if not st_m.finished and st_m.index == idx_m and st_m.finish_cursor == fc_m:
                    diff_m = fc_m - cur_m
                    min_existing = diff_m if diff_m > 1 else 1
                    break
                heapq.heappop(heap_m)
            if min_existing > 1:
                join_count = 0
                join_tokens = 0
                min_join_rem = min_existing - 1
                for pctx in rt.pending_joins:
                    if not pctx.finished:
                        rem = pctx.arrival.output_tokens - pctx.request.output_len
                        if rem > 0:
                            join_count += 1
                            join_tokens += pctx.request.input_len + pctx.request.output_len
                            if rem < min_join_rem:
                                min_join_rem = rem
                if join_count > 0:
                    r_post = r_count + join_count
                    tok_post = rt.cohort_tokens + r_count + join_tokens
                    eff_post = tok_post if tok_post <= rt.kv_limit else rt.kv_limit
                    raw_i0_p = (
                        rt.tpot_slope * eff_post + rt.tpot_req_slope * r_post + rt.tpot_intercept
                    )
                    i0_post = raw_i0_p if raw_i0_p > 0.0 else 0.0
                    delta_post = rt.tpot_slope * r_post if tok_post < rt.kv_limit else 0.0
                    k_post = min_join_rem
                    if delta_post > 0.0 and tok_post + k_post * r_post > rt.kv_limit:
                        until_cap = max(1, (rt.kv_limit - tok_post + r_post - 1) // r_post)
                        if until_cap < k_post:
                            k_post = until_cap
                    rem_step1 = i0 - rt.step_progress_s
                    if rem_step1 < 0.0:
                        rem_step1 = 0.0
                    work_post = k_post * i0_post + 0.5 * k_post * (k_post - 1) * delta_post
                    rt.scheduled_steps = 1
                    rt.post_join_steps = k_post
                    delay_s = (rem_step1 + work_post) / rate
                    if self._in_fast_run:
                        due_p = now + delay_s
                        seq_p = self._next_seq()
                        rt.cohort_due_s = due_p
                        rt.cohort_seq = seq_p
                        if not self._cohort_dirty:
                            if due_p < self._cohort_min_due or (
                                due_p == self._cohort_min_due and seq_p < self._cohort_min_seq
                            ):
                                self._cohort_min_due = due_p
                                self._cohort_min_seq = seq_p
                                self._cohort_min_rt = rt
                            elif self._cohort_min_rt is rt:
                                self._cohort_dirty = True
                    else:
                        rt.cohort_handle = self.loop._at_fast(
                            now + delay_s, self._cb_cohort_timer, rt
                        )
                    return

        if rt.pending_joins or self._token_stepping:
            steps = 1
            total_work = i0
        else:
            heap_s = rt.finish_heap
            cur_s = rt.cohort_cursor
            steps = 1
            while heap_s:
                fc_s, idx_s, st_s = heap_s[0]
                if not st_s.finished and st_s.index == idx_s and st_s.finish_cursor == fc_s:
                    diff_s = fc_s - cur_s
                    steps = diff_s if diff_s > 1 else 1
                    break
                heapq.heappop(heap_s)
            if delta > 0.0 and rt.cohort_tokens + steps * r_count > rt.kv_limit:
                until_cap = (rt.kv_limit - rt.cohort_tokens + r_count - 1) // r_count
                if until_cap < 1:
                    until_cap = 1
                if until_cap < steps:
                    steps = until_cap
            total_work = steps * i0 + 0.5 * steps * (steps - 1) * delta
        rt.scheduled_steps = steps
        needed_work = total_work - rt.step_progress_s
        delay_s = (needed_work / rate) if needed_work > 0.0 else 0.0
        if self._in_fast_run:
            due_s = now + delay_s
            seq_s = self._next_seq()
            rt.cohort_due_s = due_s
            rt.cohort_seq = seq_s
            if not self._cohort_dirty:
                if due_s < self._cohort_min_due or (
                    due_s == self._cohort_min_due and seq_s < self._cohort_min_seq
                ):
                    self._cohort_min_due = due_s
                    self._cohort_min_seq = seq_s
                    self._cohort_min_rt = rt
                elif self._cohort_min_rt is rt:
                    self._cohort_dirty = True
        else:
            rt.cohort_handle = self.loop._at_fast(now + delay_s, self._cb_cohort_timer, rt)

    def _on_cohort_timer(self, rt: _EngineRuntime) -> None:
        rt.cohort_handle = None
        now = self.clock._now
        if rt.pending_joins and rt.post_join_steps > 0 and rt.active_streams:
            rem_1 = rt.cohort_i0 - rt.step_progress_s
            rate = rt.cohort_rate
            t_join = (
                rt.cohort_synced_at + (rem_1 / rate)
                if rem_1 > 0.0 and rate > 0.0
                else rt.cohort_synced_at
            )
            if t_join > now:
                t_join = now
            self._apply_cohort_tokens(rt, 1, rt.batch_wall_start_s, t_join)
            rt.cohort_synced_at = t_join
            rt.batch_wall_start_s = t_join
            rt.step_progress_s = 0.0
            self._drain_pending_joins(rt, t_join)
            k_post = rt.post_join_steps
            rt.post_join_steps = 0
            if rt.active_streams and k_post > 0:
                r_post = len(rt.active_streams)
                eff_post = rt.cohort_tokens if rt.cohort_tokens <= rt.kv_limit else rt.kv_limit
                raw_i0_p2 = (
                    rt.tpot_slope * eff_post + rt.tpot_req_slope * r_post + rt.tpot_intercept
                )
                rt.cohort_i0 = raw_i0_p2 if raw_i0_p2 > 0.0 else 0.0
                rt.cohort_delta = rt.tpot_slope * r_post if rt.cohort_tokens < rt.kv_limit else 0.0
                self._apply_cohort_tokens(rt, k_post, t_join, now)
            rt.cohort_synced_at = now
            rt.batch_wall_start_s = now
            rt.scheduled_steps = 0
            if rt.finish_heap and rt.finish_heap[0][0] <= rt.cohort_cursor:
                cursor_c = rt.cohort_cursor
                heap_c = rt.finish_heap
                while heap_c and heap_c[0][0] <= cursor_c:
                    fc_c, idx_c, st_c = heapq.heappop(heap_c)
                    if not st_c.finished and st_c.index == idx_c and st_c.finish_cursor == fc_c:
                        st_c.last_token_at_s = now
                        if not self._lite_monitor:
                            self.monitor._last_token[st_c.request.rid] = now
                        self._complete_request(st_c, rt.iid, st_c.request.single_leg, now, rt)
            if rt.pending_joins:
                self._drain_pending_joins(rt, now)
            self._schedule_cohort(rt, reschedule=False)
            return

        k = rt.scheduled_steps
        rt.post_join_steps = 0
        if k > 0 and rt.active_streams:
            self._apply_cohort_tokens(rt, k, rt.batch_wall_start_s, now)
        rt.cohort_synced_at = now
        rt.batch_wall_start_s = now
        rt.step_progress_s = 0.0
        rt.scheduled_steps = 0

        if rt.finish_heap and rt.finish_heap[0][0] <= rt.cohort_cursor:
            cursor_2 = rt.cohort_cursor
            heap_2 = rt.finish_heap
            while heap_2 and heap_2[0][0] <= cursor_2:
                fc_2, idx_2, st_2 = heapq.heappop(heap_2)
                if not st_2.finished and st_2.index == idx_2 and st_2.finish_cursor == fc_2:
                    st_2.last_token_at_s = now
                    if not self._lite_monitor:
                        self.monitor._last_token[st_2.request.rid] = now
                    self._complete_request(st_2, rt.iid, st_2.request.single_leg, now, rt)
        if rt.pending_joins:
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
        since_s: float,
        done_s: float,
    ) -> None:
        r_count = len(rt.active_streams)
        if steps <= 0 or r_count <= 0:
            return
        max_measured = rt.dec_max_req
        if max_measured and r_count > max_measured:
            self.above_measured_requests += steps

        total_added = steps * r_count
        rt.cohort_cursor += steps
        rt.last_cohort_token_at = done_s
        rt.cohort_tokens += total_added
        rt.generated_tokens += total_added
        cs = rt.cache_state
        cs.generated_tokens = rt.generated_tokens
        if cs.unpinned and (
            (len(cs.unpinned) + len(cs.pins)) * self._block_size
            + cs.tail_tokens
            + rt.generated_tokens
            > cs.kv_capacity_tokens
        ):
            self.cache._evict_overflow(cs)

        mean_expected = rt.cohort_i0 + 0.5 * (steps - 1) * rt.cohort_delta
        if self._lite_monitor:
            if rt.prefill_map or since_s < rt.last_prefill_activity_s:
                rt.dec_overlap = True
            el_total = r_count * (done_s - since_s)
            rt.dec_total_s += el_total
            rt.dec_count += total_added
            if mean_expected > 0.0:
                rt.dec_ratio_total += el_total / mean_expected
                rt.dec_ratio_count += total_added
            rt.decode_tokens += total_added
            if rt.p2_active_streams:
                rt.p2_decode_tokens += steps * rt.p2_active_streams
        else:
            mon = self.monitor
            window = rt.decode_win
            if rt.inst.prefill or since_s < mon._last_prefill_activity.get(rt.iid, -math.inf):
                window.prefill_overlap = True
            unpriced = (
                (done_s - since_s)
                if not mon._lent.get(rt.iid)
                else mon._unpriced_gap(rt.iid, since_s, done_s)
            )
            el_total = r_count * unpriced
            window.total_s += el_total
            window.count += total_added
            if mean_expected > 0.0:
                window.ratio_total += el_total / mean_expected
                window.ratio_count += total_added
            mon._decode_tokens[rt.iid] += total_added
            if rt.p2_active_streams:
                mon._p2_decode_tokens[rt.iid] = (
                    mon._p2_decode_tokens.get(rt.iid, 0) + steps * rt.p2_active_streams
                )
        rt.decoding_pair[1] += total_added

    def _promote_waiting_seats(self, rt: _EngineRuntime) -> None:
        while rt.waiting_seats:
            candidate = rt.waiting_seats[0]
            if candidate.finished:
                rt.waiting_seats.popleft()
                if candidate.seat_deadline_handle is not None:
                    self.loop.cancel(candidate.seat_deadline_handle)
                    candidate.seat_deadline_handle = None
                continue
            if self.clock._now >= candidate.deadline_s:
                rt.waiting_seats.popleft()
                if candidate.seat_deadline_handle is not None:
                    self.loop.cancel(candidate.seat_deadline_handle)
                    candidate.seat_deadline_handle = None
                self._expire_request(candidate)
                continue
            if not self._can_take_decode_seat(rt, candidate.request.input_len + 1):
                break
            rt.waiting_seats.popleft()
            if candidate.seat_deadline_handle is not None:
                self.loop.cancel(candidate.seat_deadline_handle)
                candidate.seat_deadline_handle = None
            candidate.decode_seated = True
            if self._lite_monitor:
                candidate.decode_seated_at_s = self.clock._now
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

    def _lite_finish_on_engine(self, ctx: _ReqContext, iid: str) -> None:
        mon = self._sim_monitor
        inst = mon.instances.get(iid)
        rt = self._runtimes.get(iid)
        rid = ctx.request.rid
        if rt is not None:
            rt.inflight_decode_ctxs.pop(rid, None)
            if rt.sole_prefill_ctx is ctx:
                rt.sole_prefill_ctx = None
        if inst is None:
            return
        decoding = inst.decode.pop(rid, None)
        if decoding is not None:
            mon._decode_total -= 1
            if rt is not None:
                rt.decode_tokens -= decoding.length
                if decoding.priority == "P2":
                    rt.p2_decode_tokens = max(0, rt.p2_decode_tokens - decoding.length)
            else:
                mon._decode_tokens[iid] -= decoding.length
                if decoding.priority == "P2":
                    mon._p2_decode_tokens[iid] = max(
                        0, mon._p2_decode_tokens.get(iid, 0) - decoding.length
                    )
            if ctx.decode_started_on == iid:
                ctx.decode_started_on = ""
                counts = mon._decoding[iid]
                counts[0] = max(0, counts[0] - 1)
                counts[1] = max(0, counts[1] - decoding.length)
            if mon._cached_seat_waiting is not None:
                if rid in mon._cached_seat_waiting:
                    mon._cached_seat_waiting.discard(rid)
                elif iid in mon._seat_overflow_engines:
                    mon._cached_seat_waiting = None
            if (
                mon._seat_overflow_engines
                and rt is not None
                and (rt.max_num_seqs <= 0 or len(inst.decode) <= rt.max_num_seqs)
            ):
                mon._seat_overflow_engines.discard(iid)
                if not mon._seat_overflow_engines:
                    mon._cached_seat_waiting = None
        if inst.prefill.pop(rid, None) is not None:
            mon._prefill_total -= 1
            now = self.clock._now
            if rt is not None:
                if ctx.prefill_sent_on_rt:
                    if rt.sent_prefills > 0:
                        rt.sent_prefills -= 1
                    ctx.prefill_sent_on_rt = False
                rt.prefill_q_warm.pop_head(rid)
                rt.last_prefill_activity_s = now
            mon._last_prefill_activity[iid] = now
            w = mon._prices[iid]
            w.integral += w.current * (now - w.anchor)
            w.anchor = now
            w.current = mon.running_prefill_seconds(iid)

    def _complete_request(
        self,
        ctx: _ReqContext,
        decode_iid: str,
        single_leg: bool = False,
        finished_at_s: float | None = None,
        decode_rt: _EngineRuntime | None = None,
    ) -> None:
        if ctx.finished:
            return
        req = ctx.request
        rt = self._runtimes[decode_iid] if decode_rt is None else decode_rt
        if ctx.finish_cursor >= 0:
            delta = rt.cohort_cursor - ctx.join_cursor
            if delta > 0:
                req.output_len = ctx.base_output_len + delta
                ctx.base_output_len = req.output_len
                ctx.join_cursor = rt.cohort_cursor
            ctx.finish_cursor = -1
            rt.active_streams.discard(ctx)
            if req.priority == "P2" and rt.p2_active_streams > 0:
                rt.p2_active_streams -= 1
            req_total_len = req.input_len + req.output_len
            rem_tok = rt.cohort_tokens - req_total_len
            rt.cohort_tokens = rem_tok if rem_tok > 0 else 0
            gen_stream = req.output_len - 1
            if gen_stream > 0:
                rem_gen = rt.generated_tokens - gen_stream
                rt.generated_tokens = rem_gen if rem_gen > 0 else 0
            rt.cache_state.generated_tokens = rt.generated_tokens
        ctx.finished = True
        now = self.clock._now if finished_at_s is None else finished_at_s

        if not single_leg or self._is_aggregated:
            if self._lite_monitor:
                if rt.inflight_decode_ctxs:
                    rt.inflight_decode_ctxs.pop(req.rid, None)
                mon = self._sim_monitor
                d_map = rt.decode_map
                decoding = d_map.pop(req.rid, None)
                if decoding is not None:
                    mon._decode_total -= 1
                    dec_len = decoding.input_len + decoding.output_len
                    rt.decode_tokens -= dec_len
                    if decoding.priority == "P2":
                        rt.p2_decode_tokens = max(0, rt.p2_decode_tokens - dec_len)
                    if ctx.decode_started_on == decode_iid:
                        ctx.decode_started_on = ""
                        counts = rt.decoding_pair
                        c0 = counts[0] - 1
                        counts[0] = c0 if c0 > 0 else 0
                        c1 = counts[1] - dec_len
                        counts[1] = c1 if c1 > 0 else 0
                    if mon._cached_seat_waiting is not None:
                        if req.rid in mon._cached_seat_waiting:
                            mon._cached_seat_waiting.discard(req.rid)
                        elif decode_iid in mon._seat_overflow_engines:
                            mon._cached_seat_waiting = None
                    if mon._seat_overflow_engines and (
                        rt.max_num_seqs <= 0 or len(d_map) <= rt.max_num_seqs
                    ):
                        mon._seat_overflow_engines.discard(decode_iid)
                        if not mon._seat_overflow_engines:
                            mon._cached_seat_waiting = None
                            self._refresh_fast_steady()
            else:
                if req.rid in self.monitor._untimed:
                    self.monitor.output_ended(req.rid)
                self.monitor.finished(decode_iid, req.rid)
                self._sim_scheduler.record_answer(decode_iid, "decode")
        if (
            ctx.prefill_iid is not None
            and ctx.prefill_iid != decode_iid
            and ctx.prefilled_at_s is None
        ):
            if self._lite_monitor:
                self._lite_finish_on_engine(ctx, ctx.prefill_iid)
            else:
                self.monitor.finished(ctx.prefill_iid, req.rid)

        if ctx.decode_tail_held:
            d_cs = rt.cache_state
            rem_dt = d_cs.tail_tokens - ctx.decode_tail_held
            d_cs.tail_tokens = rem_dt if rem_dt > 0 else 0
            ctx.decode_tail_held = 0
        if ctx.decode_cache_held:
            self.cache.release(decode_iid, req.rid)
            ctx.decode_cache_held = False
        if ctx.prefill_tail_held and ctx.prefill_iid is not None:
            p_rt = ctx.prefill_rt
            p_cs = (
                p_rt.cache_state
                if p_rt is not None
                else self._runtimes[ctx.prefill_iid].cache_state
            )
            rem_pt2 = p_cs.tail_tokens - ctx.prefill_tail_held
            p_cs.tail_tokens = rem_pt2 if rem_pt2 > 0 else 0
            ctx.prefill_tail_held = 0
        if ctx.prefill_cache_held and ctx.prefill_iid is not None:
            self.cache.release(ctx.prefill_iid, req.rid)
            ctx.prefill_cache_held = False
        if self._request_hashes:
            self._request_hashes.pop(req.rid, None)

        if ctx.admitted:
            ctx.admitted = False
            if self._inflight > 0:
                self._inflight -= 1
        if self._active_requests > 0:
            self._active_requests -= 1
        arr = ctx.arrival
        delivered = arr.output_tokens
        rem_kv = self._active_kv_bound - (req.input_len + delivered)
        self._active_kv_bound = rem_kv if rem_kv > 0 else 0
        self._completed_count += 1
        if self._is_adaptive:
            self._obs_decode_add(
                (req.input_len, req.wanted_len if req.wanted_len > 0 else 0, delivered),
                now,
            )

        arrived = arr.at_s
        first_at = ctx.first_token_at_s if ctx.first_token_at_s is not None else now
        prefilled_at = ctx.prefilled_at_s if ctx.prefilled_at_s is not None else first_at
        raw_ttft = first_at - arrived
        ttft_s = (raw_ttft if raw_ttft > 0.0 else 0.0) + self.slo.router_overhead_s
        raw_p_ttft = prefilled_at - arrived
        prefill_ttft_s = raw_p_ttft if raw_p_ttft > 0.0 else 0.0
        if delivered > 1:
            denom = delivered - 1
            tpot_s: float | None = (now - first_at) / denom
            router_tpot_s: float | None = (now - prefilled_at) / denom
        else:
            tpot_s = None
            router_tpot_s = None

        slo_ttft = self.config.slo.ttft_s
        slo_tpot = self.config.slo.tpot_s
        if self._is_adaptive:
            r_ttft_ok = prefill_ttft_s <= slo_ttft
            r_tpot_ok = router_tpot_s is None or router_tpot_s <= slo_tpot
            o_idx = int(now / self._outcome_bucket_s) if now >= 0.0 else -1
            if (
                o_idx >= 0
                and o_idx == self._outcome_cur_idx
                and self._outcome_cur_bucket is not None
            ):
                ob = self._outcome_cur_bucket
                ob[0] += r_ttft_ok
                ob[1] += r_tpot_ok
                ob[2] += 1
            else:
                self._outcomes_win.note_outcome(r_ttft_ok, r_tpot_ok, at=now)
                if o_idx >= 0 and o_idx == self._outcomes_win._head:
                    self._outcome_cur_idx = o_idx
                    self._outcome_cur_bucket = self._outcomes_win.buckets.get(o_idx)

        ttft_ok = ttft_s <= slo_ttft
        tpot_ok = tpot_s is None or tpot_s <= slo_tpot
        within_ok = ttft_ok and tpot_ok
        if now > self._last_finish_s:
            self._last_finish_s = now
        placed_cached = ctx.placed_cached_tokens
        if placed_cached > 0:
            self._sum_cache_hits += 1
            self._sum_cached_prefix_tokens += placed_cached
        self._sum_completed += 1
        self._sum_completed_tokens += delivered
        if within_ok:
            self._sum_within_slo += 1
            self._sum_goodput_tokens += delivered
        if self._retain_outcomes:
            idx_c = ctx.index
            out_item: RequestOutcome = _TUPLE_NEW(
                RequestOutcome,
                (
                    idx_c,
                    req.rid,
                    arr.phase,
                    arr.session_id,
                    arrived,
                    now,
                    req.input_len,
                    delivered,
                    delivered,
                    placed_cached,
                    200,
                    "completed",
                    None,
                    ttft_s,
                    prefill_ttft_s,
                    tpot_s,
                    router_tpot_s,
                    ttft_ok,
                    tpot_ok,
                    within_ok,
                    ctx.prefill_iid,
                    decode_iid,
                    ctx.queue_wait_s,
                ),
            )
            out_list = self._outcomes_list
            if 0 <= idx_c < len(out_list):
                out_list[idx_c] = out_item
            else:
                self._store_outcome(idx_c, out_item)

        if (
            self._in_fast_run
            and self._lite_monitor
            and not self._queues_enabled
            and len(self._ctx_pool) < 512
            and isinstance(req, _SimRequest)
        ):
            req.phase = Phase.PREFILL
            req.prefill_instance = None
            req.output_len = 0
            if req.cached_tokens is not _EMPTY_INT_DICT:
                req.cached_tokens = _EMPTY_INT_DICT
                req.cache_checked_at = None
            if req.cache_sequences is not _EMPTY_SEQ_DICT:
                req.cache_sequences = _EMPTY_SEQ_DICT
            if req.cache_identities is not _EMPTY_ID_DICT:
                req.cache_identities = _EMPTY_ID_DICT
            if req.cache_placement is not None:
                req.cache_placement = None
            req.demand_arrival = None
            if req.borrowed:
                req.borrowed = False
            if req.single_leg:
                req.single_leg = False
            if ctx.queue_wait_s:
                ctx.queue_wait_s = 0.0
            ctx.prefill_iid = None
            ctx.decode_iid = None
            ctx.placed_cached_tokens = 0
            ctx.prefilled_at_s = None
            ctx.first_token_at_s = None
            if ctx.slot_wait_first_s is not None:
                ctx.slot_wait_first_s = None
            if ctx.decode_seat_at_s is not None:
                ctx.decode_seat_at_s = None
            ctx.decode_seated = False
            ctx.prefill_started = False
            ctx.prefill_priced_s = 0.0
            if ctx.prefill_sent_on_rt:
                ctx.prefill_sent_on_rt = False
            ctx.decode_placed_iid = ""
            ctx.decode_placed_at_s = 0.0
            ctx.decode_seated_at_s = -1.0
            ctx.leg_began_iid = ""
            ctx.leg_began_at_s = -1.0
            ctx.first_token_due_s = 0.0
            if ctx.calibrated_due_s:
                ctx.calibrated_due_s = 0.0
            ctx.last_token_at_s = 0.0
            ctx.served_prefill_s = 0.0
            ctx.prefill_rt = None
            ctx.decode_rt = None
            ctx.join_cursor = 0
            ctx.base_output_len = 0
            if ctx.seat_deadline_handle is not None:
                self.loop.cancel(ctx.seat_deadline_handle)
                ctx.seat_deadline_handle = None
            self._ctx_pool.append(ctx)

        if rt.waiting_seats:
            self._promote_waiting_seats(rt)
        if self._elastic_draining:
            self._check_elastic_drain_complete(decode_iid)
            if ctx.prefill_iid is not None and ctx.prefill_iid != decode_iid:
                self._check_elastic_drain_complete(ctx.prefill_iid)
        if self._queues_enabled:
            if self._any_queue_waiters() or not self._has_active_work():
                self._notify_queues()
        elif not self._stream_pending and self._active_requests == 0 and self._switching_count == 0:
            if self._monitor_handle is not None:
                self.loop.cancel(self._monitor_handle)
                self._monitor_handle = None
            if self._booting_engines:
                self._cancel_pending_boots()

    def _fail_admission_or_queue(self, ctx: _ReqContext, exc: Exception) -> None:
        if ctx.finished:
            return
        if isinstance(exc, QueueExpired):
            self._expire_request(ctx, reason="deadline" if exc.at_deadline else "queue_timeout")
            return
        ctx.finished = True
        now = self.clock._now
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
            if (
                self.autoscaling is not None
                and status == 429
                and req.priority != "P2"
                and reason in REFUSAL_CAUSES
            ):
                self.autoscaling.note_refusal(reason, priority=req.priority, at=now)
        else:
            status = 503
            terminal = "refused"
            reason = "no_schedulable_engines"

        self._refusal_reasons[reason] += 1
        self._sum_refused += 1
        if ctx.placed_cached_tokens > 0:
            self._sum_cache_hits += 1
            self._sum_cached_prefix_tokens += ctx.placed_cached_tokens
        self._outcomes_win.note_outcome(False, True, at=now)
        if now > self._last_finish_s:
            self._last_finish_s = now
        if self._retain_outcomes:
            self._store_outcome(
                ctx.index,
                RequestOutcome(
                    ctx.index,
                    req.rid,
                    ctx.arrival.phase,
                    ctx.arrival.session_id,
                    ctx.arrival.at_s,
                    now,
                    req.input_len,
                    0,
                    ctx.arrival.output_tokens,
                    ctx.placed_cached_tokens,
                    status,
                    terminal,
                    reason,
                    None,
                    None,
                    None,
                    None,
                    False,
                    True,
                    False,
                    ctx.prefill_iid,
                    ctx.decode_iid,
                    ctx.queue_wait_s,
                ),
            )
        if self._any_queue_waiters() or not self._has_active_work():
            self._notify_queues()

    def _expire_request(self, ctx: _ReqContext, *, reason: str = "deadline") -> None:
        if ctx.finished:
            return
        ctx.finished = True
        now = self.clock._now
        req = ctx.request
        self._cleanup_failed_context(ctx)
        self._sum_expired += 1
        if ctx.placed_cached_tokens > 0:
            self._sum_cache_hits += 1
            self._sum_cached_prefix_tokens += ctx.placed_cached_tokens
        self._outcomes_win.note_outcome(False, True, at=now)
        if now > self._last_finish_s:
            self._last_finish_s = now
        if self._retain_outcomes:
            self._store_outcome(
                ctx.index,
                RequestOutcome(
                    ctx.index,
                    req.rid,
                    ctx.arrival.phase,
                    ctx.arrival.session_id,
                    ctx.arrival.at_s,
                    now,
                    req.input_len,
                    0,
                    ctx.arrival.output_tokens,
                    ctx.placed_cached_tokens,
                    504,
                    "expired",
                    reason,
                    None,
                    None,
                    None,
                    None,
                    False,
                    True,
                    False,
                    ctx.prefill_iid,
                    ctx.decode_iid,
                    ctx.queue_wait_s,
                ),
            )
        if self._any_queue_waiters() or not self._has_active_work():
            self._notify_queues()

    def _cleanup_failed_context(self, ctx: _ReqContext) -> None:
        if ctx.seat_deadline_handle is not None:
            self.loop.cancel(ctx.seat_deadline_handle)
            ctx.seat_deadline_handle = None
        req = ctx.request
        if self.monitor.waiting:
            self.monitor.waiting.pop(req.rid, None)
        if ctx.prefill_iid is not None:
            if self._lite_monitor:
                self._lite_finish_on_engine(ctx, ctx.prefill_iid)
            else:
                self.monitor.finished(ctx.prefill_iid, req.rid)
            if ctx.prefill_tail_held:
                p_cs = self._runtimes[ctx.prefill_iid].cache_state
                p_cs.tail_tokens = max(0, p_cs.tail_tokens - ctx.prefill_tail_held)
                ctx.prefill_tail_held = 0
            if ctx.prefill_cache_held:
                self.cache.release(ctx.prefill_iid, req.rid)
                ctx.prefill_cache_held = False
        if ctx.decode_iid is not None:
            if ctx.decode_iid != ctx.prefill_iid:
                if self._lite_monitor:
                    self._lite_finish_on_engine(ctx, ctx.decode_iid)
                else:
                    self.monitor.finished(ctx.decode_iid, req.rid)
            if ctx.decode_tail_held:
                d_cs = self._runtimes[ctx.decode_iid].cache_state
                d_cs.tail_tokens = max(0, d_cs.tail_tokens - ctx.decode_tail_held)
                ctx.decode_tail_held = 0
            if ctx.decode_cache_held:
                self.cache.release(ctx.decode_iid, req.rid)
                ctx.decode_cache_held = False
        if self._request_hashes:
            self._request_hashes.pop(req.rid, None)
        if ctx.admitted:
            ctx.admitted = False
            self._inflight = max(0, self._inflight - 1)
        self._active_requests = max(0, self._active_requests - 1)
        self._active_kv_bound = max(
            0, self._active_kv_bound - (req.input_len + ctx.arrival.output_tokens)
        )
        if self._elastic_draining:
            if ctx.prefill_iid is not None:
                self._check_elastic_drain_complete(ctx.prefill_iid)
            if ctx.decode_iid is not None and ctx.decode_iid != ctx.prefill_iid:
                self._check_elastic_drain_complete(ctx.decode_iid)
