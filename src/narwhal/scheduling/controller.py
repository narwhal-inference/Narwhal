"""Reactive role controller and urgent TTFT or decode-slot recovery signals."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from dataclasses import dataclass

from ..config import EngineSpec
from ..profiling.model import Profile
from ..types import Instance, Request, Role
from .autoscaling import AutoscalingDecision, AutoscalingPolicy
from .consolidation import ConsolidationEvidence, ConsolidationSafety
from .demand import ArrivalObservation, Demand, DemandModel, OutputEstimates, rounded
from .monitor import InstanceMonitor
from .reactive import ReactivePolicy
from .scheduler.placement import GlobalScheduler
from .scoring import PrefillProjection, SplitScorer

log = logging.getLogger("narwhal.controller")


@dataclass
class PrefillUrgency:
    """Pending signal for a waiting request projected to miss the TTFT target."""

    signaled_at: float
    initial_projected_ttft_s: float
    signals: int = 1


@dataclass(frozen=True)
class PrefillRecovery:
    """Confirmed TTFT risk passed to an urgent evaluation."""

    signaled_at: float
    initial_projected_ttft_s: float
    signals: int
    projection: PrefillProjection

    def details(self, now: float) -> dict[str, object]:
        """Return TTFT recovery fields for a controller decision record."""
        return {
            **self.projection.details(),
            "initial_projected_ttft_s": rounded(self.initial_projected_ttft_s),
            "urgent_signals": self.signals,
            "event_to_evaluation_s": rounded(max(0.0, now - self.signaled_at)),
        }


@dataclass
class DecodeUrgency:
    """Pending signal for a request refused due to decode slot wait."""

    signaled_at: float
    signals: int = 1


@dataclass(frozen=True)
class DecodeRecovery:
    """Slot refusal signal passed to an urgent evaluation."""

    signaled_at: float
    signals: int

    def details(self, now: float) -> dict[str, object]:
        """Return decode recovery fields for a controller decision record."""
        return {
            "urgent_signals": self.signals,
            "event_to_evaluation_s": rounded(max(0.0, now - self.signaled_at)),
        }


class ReactiveController:
    """Role controller that moves engines between prefill and decode as demand changes."""

    def __init__(
        self,
        monitor: InstanceMonitor,
        scheduler: GlobalScheduler,
        *,
        clock: Callable[[], float],
        window_s: float,
        confirmations: int,
        utilization: float,
        min_arrivals: int,
        demand_floor: float,
        step_s: float = 5.0,
        monitor_interval_s: float = 1.0,
        movement_margin: float = 0.05,
        evidence_span_s: float = 60.0,
        evidence_max_span_s: float = 120.0,
        evidence_min_arrivals: int = 10,
        demand_rise_tolerance: float = 0.25,
        decode_recovery: bool = False,
        autoscaling: AutoscalingPolicy | None = None,
    ) -> None:
        self.monitor = monitor
        self.scheduler = scheduler
        self._clock = clock
        self.window_s = window_s
        self.confirmations_needed = confirmations
        self.utilization = utilization
        self.min_arrivals = min_arrivals
        self.demand_floor = demand_floor
        self.step_s = step_s
        self.monitor_interval_s = monitor_interval_s
        self.movement_margin = movement_margin
        self._last_step = clock()
        self.autoscaling = autoscaling
        self._last_evidence: tuple[float, ConsolidationEvidence] | None = None
        self.demand = DemandModel(
            monitor,
            scheduler,
            clock,
            window_s=window_s,
            bucket_s=min(1.0, step_s, evidence_span_s),
            track_p01=autoscaling is not None,
        )
        self.reactive = ReactivePolicy()
        self.scorer = SplitScorer(self.demand)
        self._prefill_urgency: PrefillUrgency | None = None
        self.decode_recovery_enabled = decode_recovery
        self._decode_urgency: DecodeUrgency | None = None
        self._decode_evaluated_at: float | None = None
        self.safety = ConsolidationSafety(
            self,
            evidence_span_s=evidence_span_s,
            evidence_max_span_s=evidence_max_span_s,
            evidence_min_arrivals=evidence_min_arrivals,
            demand_rise_tolerance=demand_rise_tolerance,
        )

    def advance_step(self, now: float) -> bool:
        """Advance the step timestamp and return True when a regular evaluation is due."""
        elapsed = now - self._last_step
        if elapsed < self.step_s:
            return False
        # Anchor timers and decode cooldowns to the step grid. Reset the grid to `now` when a
        # pass arrives more than 1.5 monitor intervals or a full step late.
        late = elapsed - self.step_s
        on_grid = late <= 1.5 * self.monitor_interval_s and late < self.step_s
        self._last_step = self._last_step + self.step_s if on_grid else now
        return True

    @property
    def step_at(self) -> float:
        """Start timestamp of the current regular evaluation step."""
        return self._last_step

    def membership_changed(self) -> None:
        """Reset pending proposals and role-switch state after fleet membership changes."""
        self.reactive.reset(self)
        self.scheduler.roles.membership_changed()
        if self.autoscaling is not None:
            self.autoscaling.membership_changed()

    def _clamp_prefill_target(self, want: int) -> int:
        return max(
            self.scheduler.min_prefill,
            min(want, len(self.monitor.instances) - self.scheduler.min_decode),
        )

    def saw_arrival(
        self,
        input_len: int,
        *,
        wanted_len: int | None = None,
        at: float | None = None,
        priority: str = "P0",
    ) -> ArrivalObservation:
        """Record an arriving request's prompt and requested output lengths."""
        if self.autoscaling is not None:
            return self.demand.saw_arrival(
                input_len, wanted_len=wanted_len, at=at, priority=priority
            )
        return self.demand.saw_arrival(input_len, wanted_len=wanted_len, at=at)

    def saw_completion(
        self, input_len: int, wanted_len: int, observed_len: int, *, at: float | None = None
    ) -> None:
        """Record a completed request's prompt, requested output, and generated output lengths."""
        self.demand.saw_completion(input_len, wanted_len, observed_len, at=at)

    def note_prefill_risk(self, request: Request, *, at: float | None = None) -> bool:
        """Arm an urgent evaluation when a request's projected TTFT exceeds the target."""
        if request.priority == "P2":
            return False
        seen = self._clock() if at is None else at
        projection = self.scorer.project_prefill(seen, request)
        if projection is None or not projection.breached:
            return False
        if self._prefill_urgency is None:
            self._prefill_urgency = PrefillUrgency(
                signaled_at=seen,
                initial_projected_ttft_s=projection.projected_ttft_s,
            )
        else:
            self._prefill_urgency.initial_projected_ttft_s = max(
                self._prefill_urgency.initial_projected_ttft_s,
                projection.projected_ttft_s,
            )
            self._prefill_urgency.signals += 1
        return True

    def consume_prefill_risk(self, now: float) -> PrefillRecovery | None:
        """Clear pending TTFT risk and return a `PrefillRecovery` if the breach persists."""
        urgency = self._prefill_urgency
        if urgency is None:
            return None
        self._prefill_urgency = None
        projection = self.scorer.project_prefill(now)
        if projection is None or not projection.breached:
            return None
        return PrefillRecovery(
            signaled_at=urgency.signaled_at,
            initial_projected_ttft_s=urgency.initial_projected_ttft_s,
            signals=urgency.signals,
            projection=projection,
        )

    def clear_prefill_risk(self) -> None:
        """Clear any pending TTFT risk signal."""
        self._prefill_urgency = None

    @property
    def prefill_risk_pending(self) -> bool:
        """True when a projected TTFT breach awaits evaluation."""
        return self._prefill_urgency is not None

    def _rearm_prefill_risk(self, now: float) -> bool:
        projection = self.scorer.project_prefill(now)
        if projection is None or not projection.breached:
            return False
        self._prefill_urgency = PrefillUrgency(
            signaled_at=now,
            initial_projected_ttft_s=projection.projected_ttft_s,
        )
        return True

    def note_slot_refusal(self, *, at: float | None = None) -> bool:
        """Arm an early decode evaluation after a slot wait refusal."""
        if self.decode_recovery_enabled and not self.scheduler.roles.decode_move_waits():
            if self._decode_urgency is None:
                self._decode_urgency = DecodeUrgency(
                    signaled_at=self._clock() if at is None else at
                )
            else:
                self._decode_urgency.signals += 1
        return self.decode_risk_pending

    def consume_decode_risk(self) -> DecodeRecovery | None:
        """Clear pending decode risk and return a `DecodeRecovery` if a refusal is recent."""
        urgency = self._decode_urgency
        if urgency is None or not self.decode_risk_pending:
            return None
        self._decode_urgency = None
        if self.scheduler.roles.decode_move_waits():
            return None
        now = self._clock()
        refused_at = self.scheduler.slot_refusals.latest_at()
        if refused_at is None or refused_at < now - self.step_s:
            return None
        self._decode_evaluated_at = now
        return DecodeRecovery(signaled_at=urgency.signaled_at, signals=urgency.signals)

    def clear_decode_risk(self) -> None:
        """Clear any pending decode slot-refusal signal."""
        self._decode_urgency = None

    @property
    def decode_risk_pending(self) -> bool:
        """True when a decode slot-refusal signal awaits evaluation."""
        return self._decode_urgency is not None and (
            self._decode_evaluated_at is None
            or self._clock() - self._decode_evaluated_at >= self.step_s
        )

    def sample(self) -> None:
        """Sample resident decode load across the fleet."""
        self.demand.sample()

    @property
    def last_demand(self) -> Demand:
        """Latest full-window demand estimate."""
        return self.demand.last_demand

    @last_demand.setter
    def last_demand(self, value: Demand) -> None:
        self.demand.last_demand = value

    def _demand(
        self,
        now: float,
        horizon_s: float | None = None,
        *,
        estimates: OutputEstimates | None = None,
        correction: float | None = None,
        p01_only: bool = False,
    ) -> tuple[float, float]:
        return self.demand.estimate(
            now,
            window_s=self.window_s,
            step_s=self.step_s,
            horizon_s=horizon_s,
            estimates=estimates,
            correction=correction,
            p01_only=p01_only,
        )

    def evaluate_autoscaling(
        self, *, now: float | None = None, evidence: ConsolidationEvidence | None = None
    ) -> AutoscalingDecision | None:
        """Evaluate the optional autoscaling policy and return its decision, or None."""
        if self.autoscaling is None:
            return None
        at = self._clock() if now is None else now
        if evidence is None:
            if (
                not self.demand.track_p01
                and now is None
                and self._last_evidence is not None
                and self._last_evidence[0] == self._last_step
            ):
                evidence = self._last_evidence[1]
            else:
                evidence = self.safety.capture(
                    at,
                    estimates=self.demand.current_estimates(),
                    p01_only=self.demand.track_p01,
                )
        decision = self.autoscaling.evaluate(self, now=at, evidence=evidence)
        if self.scheduler.on_control_event is not None:
            snap = decision.snapshot()
            self.scheduler.on_control_event(
                {
                    "event": "autoscaling_decision",
                    "at": at,
                    **{key: value for key, value in snap.items() if key != "at"},
                }
            )
        return decision

    def step(self, *, urgent: bool = False, scheduled: bool | None = None) -> Instance | None:
        """Run one role evaluation and return the switched engine, or None."""
        advances_cadence = not urgent if scheduled is None else scheduled
        prev_step = self._last_step
        self._last_evidence = None
        recovery = (
            self.consume_prefill_risk(self._clock())
            if urgent or self._prefill_urgency is not None
            else None
        )
        decode_recovery = (
            self.consume_decode_risk() if recovery is None and not advances_cadence else None
        )
        moved = self.reactive.step(
            self,
            prefill_recovery=recovery,
            decode_recovery=decode_recovery,
            advance_cadence=advances_cadence,
        )
        if advances_cadence and moved is not None and moved.role is Role.DECODE:
            # Start cooldown on the step timestamp so a late pass does not shift future steps.
            self.scheduler.roles.start_decode_cooldown(self.step_at)
        if recovery is not None and moved is not None and moved.role is Role.PREFILL:
            self._rearm_prefill_risk(self._clock())
        if self.autoscaling is not None and advances_cadence and self._last_step != prev_step:
            self.evaluate_autoscaling()
        return moved

    def within_floors(self, prefill: int) -> bool:
        """Return True when `prefill` satisfies both role minimums across live engines."""
        return (
            self.scheduler.min_prefill
            <= prefill
            <= (len(self.scheduler.live_instances()) - self.scheduler.min_decode)
        )

    def choose_join_role(
        self, spec: EngineSpec, profile: Profile | None = None
    ) -> tuple[Role, str]:
        """Choose the initial role for a joining engine against live floors and demand."""
        if spec.pin:
            return spec.role, "pinned"
        if spec.backfill:
            return spec.role, "backfill"
        if self.scheduler.advisory:
            return spec.role, "advisory"
        if self.scheduler.builds is not None:
            return spec.role, "dual_build"
        if (
            self.scheduler.availability.roles_bound
            and not self.scheduler.switch_requires_idle
            and self.scheduler.on_flip is None
        ):
            return spec.role, "roles_bound"

        live_prefill = len(self.scheduler.live_instances(Role.PREFILL, switching=True))
        live_decode = len(self.scheduler.live_instances(Role.DECODE, switching=True))
        if live_prefill < self.scheduler.min_prefill and live_decode >= self.scheduler.min_decode:
            return Role.PREFILL, "min_prefill_floor"
        if live_decode < self.scheduler.min_decode and live_prefill >= self.scheduler.min_prefill:
            return Role.DECODE, "min_decode_floor"
        if live_prefill == 0 and live_decode > 0:
            return Role.PREFILL, "min_prefill_floor"
        if live_decode == 0 and live_prefill > 0:
            return Role.DECODE, "min_decode_floor"

        now = self._clock()
        observed_load = (
            self.scheduler.pool_load(Role.PREFILL),
            self.scheduler.pool_load(Role.DECODE),
        )
        estimates = self.demand.refresh_output_estimates()
        correction = self.demand._decode_correction()
        confirmation_s = self.step_s * max(
            self.confirmations_needed, self.scheduler.th.sustained_intervals
        )
        horizon_s: float | None = None
        if confirmation_s < self.window_s and self.demand.arrival_count(now - confirmation_s) >= 2:
            short_profiles = tuple(
                row
                for inst in self.scheduler.live_instances()
                if (row := self.scheduler.profiles.get(inst.iid)) is not None
            )
            short_demand = self.demand.price_profiles(
                now,
                window_s=self.window_s,
                step_s=self.step_s,
                profiles=short_profiles,
                horizon_s=confirmation_s,
                estimates=estimates,
                correction=correction,
                prefill_iids={inst.iid for inst in self.scheduler.live_instances(Role.PREFILL)},
                resident_s=confirmation_s,
            )
            if short_demand.complete:
                horizon_s = confirmation_s

        resolved_profile = profile if profile is not None else self.scheduler.profiles.get(spec.iid)
        scores = self.scorer.score_join(
            now,
            profile=resolved_profile,
            utilization=self.utilization,
            observed_load=observed_load,
            window_s=self.window_s,
            step_s=self.step_s,
            horizon_s=horizon_s,
            estimates=estimates,
            correction=correction,
            refused_span_s=confirmation_s,
        )
        prefill_score = scores[Role.PREFILL]
        decode_score = scores[Role.DECODE]
        eps = 1e-9
        if math.isfinite(decode_score.objective) and (
            not math.isfinite(prefill_score.objective)
            or decode_score.objective + eps < prefill_score.objective
        ):
            return Role.DECODE, "decode_bottleneck"
        if math.isfinite(prefill_score.objective) and (
            not math.isfinite(decode_score.objective)
            or prefill_score.objective + eps < decode_score.objective
        ):
            return Role.PREFILL, "prefill_bottleneck"
        if (
            not math.isfinite(decode_score.objective)
            and not math.isfinite(prefill_score.objective)
            and not decode_score.decode_profile_covered
            and decode_score.decode_tokens_per_engine + eps < prefill_score.decode_tokens_per_engine
        ):
            return Role.DECODE, "decode_bottleneck"
        return spec.role, "requested_role"

    def restore_floor(self) -> int:
        """Switch a decode engine to prefill when live prefill falls below `min_prefill`."""
        live = self.scheduler.live_instances(switching=True)
        target = self._clamp_prefill_target(
            min(
                self.scheduler.min_prefill,
                max(0, len(live) - self.scheduler.min_decode),
            ),
        )
        prefill = [inst for inst in live if inst.role is Role.PREFILL]
        moved = 0
        decode = self.scheduler.live_instances(Role.DECODE)
        pool = [inst for inst in decode if inst.iid not in self.scheduler.pinned]
        if len(prefill) < target and len(decode) > self.scheduler.min_decode and pool:
            mover = min(pool, key=lambda inst: len(inst.prefill) + len(inst.decode))
            moved_engine = self.scheduler.roles.flip(
                Role.PREFILL,
                "floor_recovery",
                candidate=mover,
                bypass_cooldown=True,
                bypass_dwell=True,
            )
            moved = int(moved_engine is not None)
        self.scheduler.refresh_floor_state()
        if moved:
            log.warning(
                "CONTROL moved one engine to prefill to restore min_prefill: %d live prefill",
                self.scheduler.prefill_live(),
            )
        return moved
