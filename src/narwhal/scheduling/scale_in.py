"""Low-residency prefill-first scale-in victim selection and replacement planning."""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..types import Instance, Role
from .prefill import resident_prefill_seconds

if TYPE_CHECKING:
    from .scheduler.placement import GlobalScheduler

_FALLBACK_PREFILL_TOKEN_S = 1e-4
_FALLBACK_PENDING_HANDOFF_S = 0.01
_FALLBACK_DECODE_OUTPUT_TOKENS = 128


@dataclass(frozen=True)
class ScaleInPlan:
    """Selected scale-in victim, optional replacement flip donor, and drain cost estimates."""

    victim_iid: str
    victim_role: Role
    replacement_flip_iid: str | None
    drain_horizon_s: float
    eviction_cost_blocks: int
    reason: str


def _prefill_drain_horizon_s(scheduler: GlobalScheduler, inst: Instance) -> float:
    """Estimate seconds for resident prefill work and pending handoffs on `inst` to finish."""
    prefill_s = 0.0
    if inst.prefill:
        profile = scheduler.profiles.get(inst.iid)
        if profile is not None:
            prefill_s = resident_prefill_seconds(profile, inst) * (
                scheduler.monitor.prefill_correction(inst.iid)
            )
        else:
            prefill_s = float(inst.prefill_tokens()) * _FALLBACK_PREFILL_TOKEN_S
    pending = scheduler.monitor.pending_handoffs(inst.iid)
    if pending > 0:
        per_handoff = scheduler.handoff_s() or _FALLBACK_PENDING_HANDOFF_S
        prefill_s += per_handoff * pending
    return max(0.0, prefill_s)


def _decode_drain_horizon_s(scheduler: GlobalScheduler, inst: Instance) -> float:
    """Estimate seconds for resident decode streams on `inst` to complete."""
    if not inst.decode:
        return 0.0
    estimate = scheduler.output_estimator()
    remaining_tokens: list[int] = []
    for request in inst.decode.values():
        expected = estimate(request)
        target = expected if expected > 0 else request.wanted_len
        if target > 0:
            remaining_tokens.append(max(1, target - request.output_len))
        else:
            remaining_tokens.append(max(1, _FALLBACK_DECODE_OUTPUT_TOKENS - request.output_len))
    profile = scheduler.profiles.get(inst.iid)
    batch_requests = len(inst.decode)
    batch_tokens = inst.decode_tokens()
    if profile is not None:
        interval_s = profile.token_interval(batch_tokens, batch_requests) * (
            scheduler.monitor.decode_correction(inst.iid)
        )
    else:
        observed = scheduler.monitor.mean_token_interval(
            inst.iid
        ) or scheduler.monitor.current_token_interval(inst.iid)
        interval_s = observed if observed > 0.0 else scheduler.slo.tpot_s
    limit = scheduler.monitor.sequence_limit(inst.iid)
    steps = float(max(remaining_tokens))
    if 0 < limit < batch_requests:
        steps = max(steps, sum(remaining_tokens) / float(limit))
    return max(0.0, steps * interval_s)


def _drain_horizon_s(scheduler: GlobalScheduler, inst: Instance) -> float:
    """Estimate seconds until every resident request and pending handoff on `inst` completes."""
    return max(
        _prefill_drain_horizon_s(scheduler, inst),
        _decode_drain_horizon_s(scheduler, inst),
    )


def _can_replace_role(scheduler: GlobalScheduler) -> bool:
    """Return True when the scheduler can flip a surviving swing engine in place."""
    if scheduler.advisory or scheduler.builds is not None or scheduler.availability.switch_waits:
        return False
    if (
        scheduler.availability.roles_bound
        and not scheduler.switch_requires_idle
        and scheduler.on_flip is None
    ):
        return False
    return not any(profile.colocated_group for profile in scheduler.profiles.all_profiles())


def select_scale_in_victim(
    scheduler: GlobalScheduler,
    *,
    excluded: Collection[str] = (),
    eviction_cost: Callable[[str], int] | None = None,
    target_iid: str | None = None,
) -> ScaleInPlan | None:
    """Select an unpinned engine to drain (or validate `target_iid`) and plan any role switch."""
    all_live = scheduler.live_instances()
    floor = scheduler.min_prefill + scheduler.min_decode
    if len(all_live) - 1 < floor or len(scheduler.monitor.instances) - 1 < floor:
        return None
    blocked = set(excluded) | scheduler.pinned
    live_prefill = [inst for inst in all_live if inst.role is Role.PREFILL]
    live_decode = [inst for inst in all_live if inst.role is Role.DECODE]
    prefill_victims = [inst for inst in live_prefill if inst.iid not in blocked]
    decode_victims = [inst for inst in live_decode if inst.iid not in blocked]

    def cost_of(iid: str) -> int:
        return 0 if eviction_cost is None else max(0, int(eviction_cost(iid)))

    def pick_decode_donor(exclude_iid: str | None = None) -> Instance | None:
        guard = scheduler.th.flip_resident_guard
        donors = [
            inst
            for inst in decode_victims
            if inst.iid != exclude_iid
            and (not scheduler.switch_requires_idle or (not inst.prefill and not inst.decode))
            and (guard <= 0 or len(inst.decode) <= guard)
        ]
        if not donors:
            return None
        return min(
            donors,
            key=lambda inst: (
                _decode_drain_horizon_s(scheduler, inst),
                len(inst.decode),
                inst.decode_tokens(),
                cost_of(inst.iid),
                inst.iid,
            ),
        )

    def pick_prefill_donor(exclude_iid: str | None = None) -> Instance | None:
        donors = [
            inst
            for inst in prefill_victims
            if inst.iid != exclude_iid
            and (not scheduler.switch_requires_idle or (not inst.prefill and not inst.decode))
        ]
        if not donors:
            return None
        return min(
            donors,
            key=lambda inst: (
                _prefill_drain_horizon_s(scheduler, inst),
                len(inst.prefill),
                inst.prefill_tokens(),
                cost_of(inst.iid),
                inst.iid,
            ),
        )

    if target_iid is not None:
        target = next((inst for inst in all_live if inst.iid == target_iid), None)
        if target is None or target.iid in blocked:
            return None
        horizon = _drain_horizon_s(scheduler, target)
        eviction = cost_of(target.iid)
        if target.role is Role.PREFILL:
            if len(live_prefill) > scheduler.min_prefill:
                return ScaleInPlan(
                    victim_iid=target.iid,
                    victim_role=Role.PREFILL,
                    replacement_flip_iid=None,
                    drain_horizon_s=horizon,
                    eviction_cost_blocks=eviction,
                    reason="prefill_direct_drain",
                )
            if (
                len(live_prefill) == scheduler.min_prefill
                and len(live_decode) > scheduler.min_decode
                and _can_replace_role(scheduler)
            ):
                donor = pick_decode_donor(exclude_iid=target.iid)
                if donor is not None:
                    return ScaleInPlan(
                        victim_iid=target.iid,
                        victim_role=Role.PREFILL,
                        replacement_flip_iid=donor.iid,
                        drain_horizon_s=horizon,
                        eviction_cost_blocks=eviction,
                        reason="prefill_with_decode_replacement",
                    )
            return None
        if target.role is Role.DECODE:
            if len(live_decode) > scheduler.min_decode:
                return ScaleInPlan(
                    victim_iid=target.iid,
                    victim_role=Role.DECODE,
                    replacement_flip_iid=None,
                    drain_horizon_s=horizon,
                    eviction_cost_blocks=eviction,
                    reason="decode_fallback_drain",
                )
            if (
                len(live_decode) == scheduler.min_decode
                and len(live_prefill) > scheduler.min_prefill
                and _can_replace_role(scheduler)
            ):
                donor = pick_prefill_donor(exclude_iid=target.iid)
                if donor is not None:
                    return ScaleInPlan(
                        victim_iid=target.iid,
                        victim_role=Role.DECODE,
                        replacement_flip_iid=donor.iid,
                        drain_horizon_s=horizon,
                        eviction_cost_blocks=eviction,
                        reason="decode_with_prefill_replacement",
                    )
            return None
        return None

    candidates: list[tuple[tuple[int, float, int, str], ScaleInPlan]] = []

    if len(live_prefill) > scheduler.min_prefill and prefill_victims:
        for inst in prefill_victims:
            horizon = _drain_horizon_s(scheduler, inst)
            eviction = cost_of(inst.iid)
            plan = ScaleInPlan(
                victim_iid=inst.iid,
                victim_role=Role.PREFILL,
                replacement_flip_iid=None,
                drain_horizon_s=horizon,
                eviction_cost_blocks=eviction,
                reason="prefill_direct_drain",
            )
            candidates.append(((0, horizon, eviction, inst.iid), plan))
    elif (
        len(live_prefill) == scheduler.min_prefill
        and len(live_decode) > scheduler.min_decode
        and prefill_victims
        and _can_replace_role(scheduler)
    ):
        donor = pick_decode_donor()
        if donor is not None:
            for inst in prefill_victims:
                horizon = _drain_horizon_s(scheduler, inst)
                eviction = cost_of(inst.iid)
                plan = ScaleInPlan(
                    victim_iid=inst.iid,
                    victim_role=Role.PREFILL,
                    replacement_flip_iid=donor.iid,
                    drain_horizon_s=horizon,
                    eviction_cost_blocks=eviction,
                    reason="prefill_with_decode_replacement",
                )
                candidates.append(((0, horizon, eviction, inst.iid), plan))

    if not candidates and len(live_decode) > scheduler.min_decode and decode_victims:
        for inst in decode_victims:
            horizon = _drain_horizon_s(scheduler, inst)
            eviction = cost_of(inst.iid)
            plan = ScaleInPlan(
                victim_iid=inst.iid,
                victim_role=Role.DECODE,
                replacement_flip_iid=None,
                drain_horizon_s=horizon,
                eviction_cost_blocks=eviction,
                reason="decode_fallback_drain",
            )
            candidates.append(((1, horizon, eviction, inst.iid), plan))

    if not candidates:
        return None
    return min(candidates, key=lambda entry: entry[0])[1]
