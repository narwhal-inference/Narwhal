"""Capacity-weighted P0 and P1 autoscaling policy with hysteresis and refusal tracking."""

from __future__ import annotations

import math
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, Literal

from ..profiling.model import Profile, has_decode_model
from ..types import Role
from .capacity import decode_token_weights, decode_weights, prefill_weights
from .consolidation import ConsolidationEvidence
from .demand import rounded

if TYPE_CHECKING:
    from .controller import ReactiveController
    from .scheduler.placement import GlobalScheduler

AutoscalingAction = Literal["hold", "scale_up", "scale_down"]

REFUSAL_CAUSES = frozenset(("queue", "slot_wait", "kv_capacity", "tpot"))

_FINITE_CONFIG_FLOATS = (
    "target_utilization",
    "kv_headroom_ratio",
    "refusal_window_s",
    "scale_up_cooldown_s",
    "scale_down_cooldown_s",
    "scale_down_stabilization_s",
    "poll_interval_s",
    "hysteresis_margin",
)
_CEIL_EPS = 1e-9
_MIN_UTILIZATION = 0.05


def _finite(value: float, digits: int = 6) -> float:
    """Return `value` rounded to `digits` decimal places, or 0.0 when non-finite."""
    found = rounded(value, digits)
    return 0.0 if found is None else found


def _engine_kv_cap(profile: Profile | None) -> int:
    """Return the effective KV token ceiling for `profile`, or 0 when unavailable."""
    if profile is None:
        return 0
    limit = profile.decode_token_limit
    if limit is not None and limit > 0:
        return limit
    for fallback in (profile.kv_capacity_tokens, profile.decode_max_kv_tokens):
        if fallback is not None and fallback > 0:
            return fallback
    return 0


def _ceil_engines(value: float) -> int:
    """Return the integer engine count covering `value` with floating-point tolerance."""
    if not math.isfinite(value) or value <= _CEIL_EPS:
        return 0
    return math.ceil(value - _CEIL_EPS)


@dataclass(frozen=True)
class AutoscalingConfig:
    """Elastic fleet sizing, hysteresis, cooldown, and KV headroom settings."""

    enabled: bool = False
    advisory: bool = True
    min_engines: int = 0
    max_engines: int = 0
    target_utilization: float = 0.75
    kv_headroom_ratio: float = 0.80
    refusal_window_s: float = 30.0
    refusal_count_trigger: int = 1
    scale_up_cooldown_s: float = 30.0
    scale_down_cooldown_s: float = 120.0
    scale_down_stabilization_s: float = 300.0
    poll_interval_s: float = 15.0
    hysteresis_margin: float = 0.10
    scale_up_confirmations: int = 2
    scale_down_confirmations: int = 3
    swing_shapes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in _FINITE_CONFIG_FLOATS:
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, int | float)
                or not math.isfinite(value)
            ):
                raise ValueError(f"autoscaling.{name} must be finite, got {value}")

    def fields(self) -> dict[str, bool | int | float | list[str]]:
        """Return all autoscaling configuration fields as a JSON-ready dictionary."""
        data = asdict(self)
        data["swing_shapes"] = list(self.swing_shapes)
        return data


class RefusalPressureTracker:
    """Sliding-window tracker of non-`P2` predictive admission refusals."""

    def __init__(self, window_s: float) -> None:
        if not math.isfinite(window_s) or window_s <= 0.0:
            raise ValueError(f"refusal_window_s must be finite and positive, got {window_s}")
        self.window_s = float(window_s)
        self._events: deque[tuple[float, str]] = deque()

    def prune(self, now: float) -> None:
        """Drop recorded refusals older than `window_s` before `now`."""
        cutoff = now - self.window_s
        while self._events and self._events[0][0] < cutoff:
            self._events.popleft()

    def record(self, cause: str, *, priority: str = "P0", at: float) -> bool:
        """Record one refusal when `priority` is not `P2` and `cause` signals overload."""
        if priority == "P2" or cause not in REFUSAL_CAUSES:
            return False
        self.prune(at)
        if self._events and at < self._events[-1][0]:
            ordered = sorted((*self._events, (at, cause)), key=lambda item: item[0])
            self._events = deque(ordered)
        else:
            self._events.append((at, cause))
        return True

    def count(self, now: float) -> int:
        """Return the number of active non-`P2` overload refusals within `window_s`."""
        self.prune(now)
        return len(self._events)

    def clear(self) -> None:
        """Drop all tracked refusal events."""
        self._events.clear()


@dataclass(frozen=True)
class AutoscalingDecision:
    """Target swing and total engine counts captured in one autoscaling evaluation."""

    desired_swing: int
    active_swing: int
    desired_total: int
    active_total: int
    pinned_total: int
    action: AutoscalingAction
    reason: str
    advisory: bool
    p01_prefill_work: float
    p01_decode_work: float
    p01_aggregate_work: float
    decode_kv_utilization: float
    refusal_count: int
    evidence_closed: bool
    cooldown_remaining_s: float
    at: float

    def snapshot(self) -> dict[str, Any]:
        """Return rounded decision fields for `/narwhal/state` and journal reporting."""
        return {
            "at": _finite(self.at, 6),
            "desired_swing": self.desired_swing,
            "active_swing": self.active_swing,
            "desired_total": self.desired_total,
            "active_total": self.active_total,
            "pinned_total": self.pinned_total,
            "action": self.action,
            "reason": self.reason,
            "advisory": self.advisory,
            "p01_prefill_work": _finite(self.p01_prefill_work, 6),
            "p01_decode_work": _finite(self.p01_decode_work, 6),
            "p01_aggregate_work": _finite(self.p01_aggregate_work, 6),
            "decode_kv_utilization": _finite(self.decode_kv_utilization, 6),
            "refusal_count": self.refusal_count,
            "evidence_closed": self.evidence_closed,
            "cooldown_remaining_s": _finite(self.cooldown_remaining_s, 3),
        }


def disabled_autoscaling_snapshot(scheduler: GlobalScheduler) -> dict[str, Any]:
    """Return a default disabled autoscaling snapshot derived from current live engines."""
    live = scheduler.live_instances(switching=True)
    active_total = len(live)
    pinned_total = sum(1 for inst in live if inst.iid in scheduler.pinned)
    active_swing = max(0, active_total - pinned_total)
    defaults = AutoscalingConfig()
    return {
        "enabled": False,
        "advisory": defaults.advisory,
        "min_engines": defaults.min_engines,
        "max_engines": defaults.max_engines,
        "target_utilization": defaults.target_utilization,
        "kv_headroom_ratio": defaults.kv_headroom_ratio,
        "desired_swing": active_swing,
        "active_swing": active_swing,
        "desired_total": active_total,
        "active_total": active_total,
        "pinned_total": pinned_total,
        "p01_prefill_work": 0.0,
        "p01_decode_work": 0.0,
        "p01_aggregate_work": 0.0,
        "decode_kv_utilization": 0.0,
        "refusal_count": 0,
        "decisions": {},
        "last_decision": None,
    }


class AutoscalingPolicy:
    """Capacity-weighted P0 and P1 autoscaling policy with hysteresis, cooldowns, and KV bounds."""

    def __init__(
        self,
        config: AutoscalingConfig,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.config = config
        self._clock = clock
        self.refusals = RefusalPressureTracker(config.refusal_window_s)
        self._last_scale_up_at: float | None = None
        self._last_scale_down_at: float | None = None
        self._pending_direction: str | None = None
        self._pending_confirmations = 0
        self._committed_swing: int | None = None
        self._last_active_swing: int | None = None
        self._last_decision: AutoscalingDecision | None = None
        self._decision_counts: Counter[tuple[str, str]] = Counter()

    @property
    def last_decision(self) -> AutoscalingDecision | None:
        """Latest autoscaling decision, or None before the first evaluation."""
        return self._last_decision

    def note_refusal(self, cause: str, *, priority: str = "P0", at: float | None = None) -> bool:
        """Record a predictive refusal for scale-up pressure when priority is not `P2`."""
        seen = (self._clock() if self._clock is not None else 0.0) if at is None else at
        return self.refusals.record(cause, priority=priority, at=seen)

    def membership_changed(self) -> None:
        """Clear pending confirmation streaks after fleet membership changes."""
        self._pending_direction = None
        self._pending_confirmations = 0

    def _sync_baseline(self, active_swing: int) -> int:
        """Return the baseline swing target, keeping committed progress during transitions."""
        if self._committed_swing is None:
            self._committed_swing = active_swing
        elif self._last_active_swing is not None and active_swing != self._last_active_swing:
            lo = min(self._last_active_swing, self._committed_swing)
            hi = max(self._last_active_swing, self._committed_swing)
            if not (lo <= active_swing <= hi):
                self._committed_swing = active_swing
        self._last_active_swing = active_swing
        return self._committed_swing

    def evaluate(
        self,
        controller: ReactiveController,
        *,
        now: float | None = None,
        evidence: ConsolidationEvidence | None = None,
    ) -> AutoscalingDecision:
        """Evaluate capacity-weighted P0 and P1 demand and return an `AutoscalingDecision`."""
        at = controller._clock() if now is None else now
        scheduler = controller.scheduler
        monitor = controller.monitor
        demand_model = controller.demand
        live = scheduler.live_instances(switching=True)
        live_profiles = tuple(
            prof for inst in live if (prof := scheduler.profiles.get(inst.iid)) is not None
        )
        estimates = demand_model.current_estimates()
        correction = demand_model._decode_correction()
        p01_demand = demand_model.price_profiles(
            at,
            window_s=controller.window_s,
            step_s=controller.step_s,
            profiles=live_profiles,
            estimates=estimates,
            correction=correction,
            prefill_iids={inst.iid for inst in scheduler.live_instances(Role.PREFILL)},
            p01_only=True,
        )
        p01_prefill_work = max(0.0, p01_demand.prefill_engines)
        p01_decode_work = max(0.0, p01_demand.decode_engines)
        p01_aggregate_work = p01_prefill_work + p01_decode_work

        p_weights = prefill_weights(live_profiles)
        d_weights = decode_weights(live_profiles, scheduler.slo.tpot_s, correction=correction)
        dt_weights = decode_token_weights(
            live_profiles, scheduler.slo.tpot_s, correction=correction
        )

        pinned_live = [inst for inst in live if inst.iid in scheduler.pinned]
        swing_live = [inst for inst in live if inst.iid not in scheduler.pinned]
        pinned_total = len(pinned_live)
        active_total = len(live)
        active_swing = len(swing_live)

        pinned_prefill_count = sum(1 for inst in pinned_live if inst.role is Role.PREFILL)
        pinned_prefill_cap = math.fsum(
            p_weights.get(inst.iid, 1.0) for inst in pinned_live if inst.role is Role.PREFILL
        )
        pinned_decode_cap = math.fsum(
            d_weights.get(inst.iid, 1.0) for inst in pinned_live if inst.role is Role.DECODE
        )
        swing_p_unit = (
            math.fsum(p_weights.get(inst.iid, 1.0) for inst in swing_live) / len(swing_live)
            if swing_live
            else 1.0
        )
        swing_d_unit = (
            math.fsum(d_weights.get(inst.iid, 1.0) for inst in swing_live) / len(swing_live)
            if swing_live
            else 1.0
        )
        swing_dt_unit = (
            math.fsum(dt_weights.get(inst.iid, 1.0) for inst in swing_live) / len(swing_live)
            if swing_live
            else 1.0
        )
        if swing_p_unit <= 0.0:
            swing_p_unit = 1.0
        if swing_d_unit <= 0.0:
            swing_d_unit = 1.0
        if swing_dt_unit <= 0.0:
            swing_dt_unit = 1.0

        p01_decode_tokens = sum(inst.non_p2_decode_tokens() for inst in monitor.instances.values())
        live_decode_kv_cap = sum(
            _engine_kv_cap(scheduler.profiles.get(inst.iid))
            for inst in live
            if inst.role is Role.DECODE
        )
        decode_kv_utilization = (
            p01_decode_tokens / live_decode_kv_cap if live_decode_kv_cap > 0 else 0.0
        )
        pinned_decode_kv = sum(
            _engine_kv_cap(scheduler.profiles.get(inst.iid))
            for inst in pinned_live
            if inst.role is Role.DECODE
        )
        swing_kv_caps = [
            cap
            for inst in swing_live
            if (prof := scheduler.profiles.get(inst.iid)) is not None
            and has_decode_model(prof)
            and (cap := _engine_kv_cap(prof)) > 0
        ]
        if swing_kv_caps:
            effective_kv_per_engine = math.fsum(swing_kv_caps) / len(swing_kv_caps)
        else:
            live_decode_kv_caps = [
                cap
                for inst in live
                if (prof := scheduler.profiles.get(inst.iid)) is not None
                and has_decode_model(prof)
                and (cap := _engine_kv_cap(prof)) > 0
            ]
            live_kv_caps = live_decode_kv_caps or [
                cap
                for inst in live
                if (cap := _engine_kv_cap(scheduler.profiles.get(inst.iid))) > 0
            ]
            effective_kv_per_engine = (
                (math.fsum(live_kv_caps) / len(live_kv_caps)) * swing_dt_unit
                if live_kv_caps
                else 0.0
            )

        cfg = self.config
        target_util = cfg.target_utilization
        down_util = max(_MIN_UTILIZATION, target_util - cfg.hysteresis_margin)
        kv_ratio = cfg.kv_headroom_ratio
        down_kv_ratio = max(_MIN_UTILIZATION, kv_ratio - cfg.hysteresis_margin)

        # Size swing capacity from aggregate P0+P1 work so pure ratio shifts stay flat.
        up_swing_p = max(0.0, p01_prefill_work - pinned_prefill_cap * target_util) / (
            target_util * swing_p_unit
        )
        up_swing_d = max(0.0, p01_decode_work - pinned_decode_cap * target_util) / (
            target_util * swing_d_unit
        )
        up_work_swing = up_swing_p + up_swing_d

        down_swing_p = max(0.0, p01_prefill_work - pinned_prefill_cap * down_util) / (
            down_util * swing_p_unit
        )
        down_swing_d = max(0.0, p01_decode_work - pinned_decode_cap * down_util) / (
            down_util * swing_d_unit
        )
        down_work_swing = down_swing_p + down_swing_d

        unpinned_min_p = max(0, scheduler.min_prefill - pinned_prefill_count)
        up_kv_swing = 0.0
        down_kv_swing = 0.0
        if effective_kv_per_engine > 0.0 and p01_decode_tokens > 0:
            up_kv_tokens = max(0.0, p01_decode_tokens - pinned_decode_kv * kv_ratio)
            up_kv_decode = up_kv_tokens / (kv_ratio * effective_kv_per_engine)
            if up_kv_decode > 0.0:
                up_kv_swing = max(float(unpinned_min_p), up_swing_p) + up_kv_decode
            down_kv_tokens = max(0.0, p01_decode_tokens - pinned_decode_kv * down_kv_ratio)
            down_kv_decode = down_kv_tokens / (down_kv_ratio * effective_kv_per_engine)
            if down_kv_decode > 0.0:
                down_kv_swing = max(float(unpinned_min_p), down_swing_p) + down_kv_decode

        pinned_decode_count = sum(1 for inst in pinned_live if inst.role is Role.DECODE)
        min_total = max(
            pinned_total,
            scheduler.min_prefill + scheduler.min_decode,
            pinned_decode_count + scheduler.min_prefill,
            pinned_prefill_count + scheduler.min_decode,
            cfg.min_engines,
        )
        min_swing = max(0, min_total - pinned_total)
        max_swing = max(min_swing, cfg.max_engines - pinned_total) if cfg.max_engines > 0 else None

        def clamp_swing(count: int) -> int:
            bounded = max(min_swing, count)
            return min(max_swing, bounded) if max_swing is not None else bounded

        baseline = self._sync_baseline(active_swing)
        refusal_count = self.refusals.count(at)
        refusal_triggered = refusal_count >= cfg.refusal_count_trigger

        demand_up = _ceil_engines(max(up_work_swing, up_kv_swing))
        raw_up = max(demand_up, active_swing + 1) if refusal_triggered else demand_up
        target_up = clamp_swing(raw_up)

        demand_down = _ceil_engines(max(down_work_swing, down_kv_swing))
        target_down = clamp_swing(demand_down)

        idle_closed = bool(
            evidence is not None
            and evidence.blocked_gate == "evidence"
            and evidence.risk_kind is None
            and (at - controller.demand.started_at) >= evidence.max_span_s
        )
        evidence_closed = bool(evidence is not None and (evidence.closed or idle_closed))
        evidence_allowed = bool(evidence is not None and (evidence.allowed or idle_closed))

        action: AutoscalingAction = "hold"
        reason = "within_band"
        desired_swing = baseline
        cooldown_remaining_s = 0.0

        if baseline < min_swing:
            self._pending_direction = None
            self._pending_confirmations = 0
            self._last_scale_up_at = at
            self._committed_swing = min_swing
            action = "scale_up"
            reason = "min_engines"
            desired_swing = min_swing
        elif max_swing is not None and baseline > max_swing:
            self._pending_direction = None
            self._pending_confirmations = 0
            self._last_scale_down_at = at
            self._committed_swing = max_swing
            action = "scale_down"
            reason = "max_engines"
            desired_swing = max_swing
        elif target_up > baseline:
            if refusal_triggered and demand_up <= baseline:
                up_reason = "refusal_pressure"
            elif up_kv_swing > up_work_swing and _ceil_engines(up_kv_swing) > baseline:
                up_reason = "kv_headroom"
            else:
                up_reason = "utilization"
            if self._last_scale_up_at is not None:
                cooldown_remaining_s = max(
                    0.0, cfg.scale_up_cooldown_s - (at - self._last_scale_up_at)
                )
            if cooldown_remaining_s > 0.0:
                self._pending_direction = None
                self._pending_confirmations = 0
                action = "hold"
                reason = "scale_up_cooldown"
                desired_swing = baseline
            else:
                if self._pending_direction == "scale_up":
                    self._pending_confirmations += 1
                else:
                    self._pending_direction = "scale_up"
                    self._pending_confirmations = 1
                if self._pending_confirmations < cfg.scale_up_confirmations:
                    action = "hold"
                    reason = "confirming_scale_up"
                    desired_swing = baseline
                else:
                    self._pending_direction = None
                    self._pending_confirmations = 0
                    self._last_scale_up_at = at
                    self._committed_swing = target_up
                    action = "scale_up"
                    reason = up_reason
                    desired_swing = target_up
        elif target_down < baseline and not refusal_triggered:
            if not evidence_closed:
                self._pending_direction = None
                self._pending_confirmations = 0
                action = "hold"
                reason = "evidence_open"
                desired_swing = baseline
            elif not evidence_allowed:
                self._pending_direction = None
                self._pending_confirmations = 0
                action = "hold"
                gate = evidence.blocked_gate if evidence is not None else "evidence"
                reason = f"evidence_{gate}"
                desired_swing = baseline
            else:
                last_scale = max(
                    (
                        t
                        for t in (self._last_scale_up_at, self._last_scale_down_at)
                        if t is not None
                    ),
                    default=None,
                )
                if last_scale is not None:
                    cooldown_remaining_s = max(0.0, cfg.scale_down_cooldown_s - (at - last_scale))
                if cooldown_remaining_s > 0.0:
                    self._pending_direction = None
                    self._pending_confirmations = 0
                    action = "hold"
                    reason = "scale_down_cooldown"
                    desired_swing = baseline
                else:
                    if self._pending_direction == "scale_down":
                        self._pending_confirmations += 1
                    else:
                        self._pending_direction = "scale_down"
                        self._pending_confirmations = 1
                    if self._pending_confirmations < cfg.scale_down_confirmations:
                        action = "hold"
                        reason = "confirming_scale_down"
                        desired_swing = baseline
                    else:
                        self._pending_direction = None
                        self._pending_confirmations = 0
                        self._last_scale_down_at = at
                        self._committed_swing = target_down
                        action = "scale_down"
                        reason = "underutilized"
                        desired_swing = target_down
        else:
            self._pending_direction = None
            self._pending_confirmations = 0
            action = "hold"
            if max_swing is not None and baseline == max_swing and raw_up > max_swing:
                reason = "at_max_engines"
            elif refusal_triggered:
                reason = "refusal_hold"
            else:
                reason = "within_band"
            desired_swing = baseline

        decision = AutoscalingDecision(
            desired_swing=desired_swing,
            active_swing=active_swing,
            desired_total=desired_swing + pinned_total,
            active_total=active_total,
            pinned_total=pinned_total,
            action=action,
            reason=reason,
            advisory=cfg.advisory,
            p01_prefill_work=p01_prefill_work,
            p01_decode_work=p01_decode_work,
            p01_aggregate_work=p01_aggregate_work,
            decode_kv_utilization=decode_kv_utilization,
            refusal_count=refusal_count,
            evidence_closed=evidence_closed,
            cooldown_remaining_s=cooldown_remaining_s,
            at=at,
        )
        self._last_decision = decision
        self._decision_counts[(action, reason)] += 1
        return decision

    def snapshot(self, scheduler: GlobalScheduler) -> dict[str, Any]:
        """Return live autoscaling status, demand totals, and decision counts."""
        live = scheduler.live_instances(switching=True)
        active_total = len(live)
        pinned_total = sum(1 for inst in live if inst.iid in scheduler.pinned)
        active_swing = max(0, active_total - pinned_total)
        now = self._clock() if self._clock is not None else scheduler._clock()
        last = self._last_decision
        return {
            "enabled": True,
            "advisory": self.config.advisory,
            "min_engines": self.config.min_engines,
            "max_engines": self.config.max_engines,
            "target_utilization": self.config.target_utilization,
            "kv_headroom_ratio": self.config.kv_headroom_ratio,
            "desired_swing": last.desired_swing if last is not None else active_swing,
            "active_swing": active_swing,
            "desired_total": (
                last.desired_swing + pinned_total if last is not None else active_total
            ),
            "active_total": active_total,
            "pinned_total": pinned_total,
            "p01_prefill_work": _finite(last.p01_prefill_work, 6) if last is not None else 0.0,
            "p01_decode_work": _finite(last.p01_decode_work, 6) if last is not None else 0.0,
            "p01_aggregate_work": (
                _finite(last.p01_aggregate_work, 6) if last is not None else 0.0
            ),
            "decode_kv_utilization": (
                _finite(last.decode_kv_utilization, 6) if last is not None else 0.0
            ),
            "refusal_count": self.refusals.count(now),
            "decisions": {
                f"{action}:{reason}": count
                for (action, reason), count in sorted(self._decision_counts.items())
            },
            "last_decision": last.snapshot() if last is not None else None,
        }
