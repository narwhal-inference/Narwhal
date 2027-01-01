"""Request placement and shared scheduling state for role control."""

from __future__ import annotations

import logging
import math
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterable
from dataclasses import replace
from typing import Any

from ...profiling.store import ProfileStore
from ...types import LEG_CONNECTION, Instance, Phase, Request, Role
from .. import costs
from ..availability import EngineAvailability
from ..capacity import decode_weights, prefill_weights
from ..control import SLO, PrefillFloor, Thresholds
from ..costs import Cost
from ..health import DriftTracker
from ..monitor import InstanceMonitor
from ..outcomes import OutcomeWindow
from ..prefill import appended_prefill_seconds, prefill_seconds, resident_prefill_seconds
from .occupancy import SlotRefusals, SlotWaitHeadroom
from .roles import RoleChanges

log = logging.getLogger("narwhal.scheduler")

# Fraction of `slo.ttft_s` by which a lending decode engine must beat prefill engines
# so prediction noise alone does not divert prompts onto decode engines.
LEND_MARGIN = 0.05
# Maximum share of a waiting decode leg's first-token slack that borrowed prefill plus KV
# handoff may consume. Concurrent decode streams slow borrowed prefill beyond the idle curve.
LENT_SLACK_SHARE = 0.8


class GlobalScheduler:
    """Scheduler that places each request on the cheapest engine for its phase."""

    def __init__(
        self,
        monitor: InstanceMonitor,
        profiles: ProfileStore,
        slo: SLO,
        thresholds: Thresholds | None = None,
        clock: Callable[[], float] = time.monotonic,
        eject_after: int = 3,
        flip_history: int = 1000,
        health: DriftTracker | None = None,
        pinned: frozenset[str] = frozenset(),
        min_prefill: int = 1,
        min_decode: int = 1,
        advisory: bool = False,
        on_floor_event: Callable[[dict], None] | None = None,
        on_control_event: Callable[[dict], None] | None = None,
        on_availability_event: Callable[[dict], None] | None = None,
        outcome_bucket_s: float = 1.0,
        outcome_retained_s: float = 480.0,
        prefill_on_decode: bool = False,
    ) -> None:
        self.monitor = monitor
        self.profiles = profiles
        self.slo = slo
        self.th = thresholds or Thresholds()
        self._clock = clock
        self.health = health
        self.min_prefill = max(1, min_prefill)
        self.min_decode = max(1, min_decode)
        self.advisory = advisory
        self.prefill_on_decode = prefill_on_decode
        self.output_estimator: Callable[[], Callable[[Request], int]] = lambda: lambda r: 0
        self.slot_wait: Callable[[Request, float], float] | None = None
        self.ttft_margin = 0.0
        self.on_floor_event = on_floor_event
        self.on_control_event = on_control_event
        self.on_availability_change: Callable[[], None] | None = None
        self.on_eject: Callable[[str], None] | None = None
        self.switch_requires_idle = False
        self.on_flip: Callable[[Instance, Role], None] | None = None
        self.switch_holds: dict[str, float] = {}
        self.backfill_engines: frozenset[str] = frozenset()
        self.switch_hold_s = 15.0
        self.stale_handoff: Callable[[str, str], bool] | None = None
        self.recheck_cache_evidence: Callable[[Request, float], None] | None = None
        self.unbacked_gpu_locality: Callable[[str], int] | None = None
        self.roles = RoleChanges(self, flip_history)
        self.unserved = 0
        self.outcomes = OutcomeWindow(clock, outcome_bucket_s, outcome_retained_s)
        self.slot_headroom = SlotWaitHeadroom(clock)
        self.slot_refusals = SlotRefusals(clock)
        self.availability = EngineAvailability(
            monitor,
            clock,
            eject_after=eject_after,
            on_change=self.refresh_floor_state,
            on_eject=self._notify_eject,
            pinned=pinned,
            on_event=on_availability_event,
        )
        self.prefill_floor = PrefillFloor(
            clock,
            self.prefill_live,
            self.quarantine_list,
            self.ejected,
            self.min_prefill,
            on_floor_event,
        )

    def forget(self, iid: str) -> None:
        """Remove all scheduling state for an engine that left the fleet."""
        self.switch_holds.pop(iid, None)
        self.roles.forget(iid)
        if self.health is not None:
            self.health.evicted(iid)
        self.availability.forget(iid)

    def _notify_eject(self, iid: str) -> None:
        if self.on_eject is not None:
            self.on_eject(iid)

    @property
    def pinned(self) -> frozenset[str]:
        """IDs of engines with pinned roles."""
        return self.availability.pinned

    @pinned.setter
    def pinned(self, pinned: frozenset[str]) -> None:
        self.availability.pinned = pinned

    @property
    def builds(self) -> dict[str, str] | None:
        """Engine-to-build map while the router accepts two builds, or None."""
        return self.availability.builds

    @builds.setter
    def builds(self, builds: dict[str, str] | None) -> None:
        self.availability.builds = builds

    def other_builds(self, iid: str | None) -> set[str]:
        """Return engine IDs on a different build than `iid` during dual-build routing."""
        builds = self.builds
        if builds is None or iid is None:
            return set()
        own = builds.get(iid)
        return {other for other in self.monitor.instances if builds.get(other) != own}

    def decodable(self, pool: list[Instance], *, switching: bool = False) -> list[Instance]:
        """Filter `pool` to engines whose build has at least one live decode engine."""
        builds = self.builds
        if builds is None:
            return pool
        exclude = frozenset(self.availability.switch_waits) if switching else frozenset()
        found = {
            builds.get(inst.iid)
            for inst in self.live_instances(Role.DECODE, exclude=exclude, switching=switching)
        }
        return [inst for inst in pool if builds.get(inst.iid) in found]

    @property
    def ejected(self) -> dict[str, float]:
        """Ejected engine IDs mapped to their ejection or last probe timestamp."""
        return self.availability.ejected

    @property
    def draining(self) -> set[str]:
        """IDs of draining engines."""
        return self.availability.draining

    @property
    def quarantined(self) -> dict[str, float]:
        """Held engine IDs mapped to their hold expiration timestamp."""
        return self.availability.quarantined

    @property
    def liveness_misses(self) -> dict[str, int]:
        """Consecutive missed liveness checks per engine."""
        return self.availability.liveness_misses

    @property
    def verifying(self) -> set[tuple[str, str]]:
        """Active `(iid, kind)` verification probes."""
        return self.availability.verifying

    @property
    def inference_suspects(self) -> set[str]:
        """IDs of engines awaiting inference verification before readmission."""
        return self.availability.inference_suspects

    def record_failure(self, iid: str, klass: str = LEG_CONNECTION) -> str | None:
        """Record a failed request leg for an engine and return any threshold verdict."""
        return self.availability.record_failure(iid, klass)

    def quarantine(self, iid: str, seconds: float) -> bool:
        """Place an engine on a timed or inference-verified hold when its role stays covered."""
        return self.availability.quarantine(iid, seconds)

    def quarantine_list(self) -> list[str]:
        """Return sorted IDs of engines currently on hold."""
        return self.availability.quarantine_list()

    def eject(self, iid: str, cause: str) -> bool:
        """Eject an engine from placement."""
        return self.availability.eject(iid, cause)

    def release_hold(self, iid: str, cause: str) -> bool:
        """End the placement hold on an engine and return True if one ended."""
        return self.availability.release_hold(iid, cause)

    def holds_snapshot(self) -> dict[str, list[dict[str, Any]]]:
        """Return active holds grouped by kind with elapsed and remaining durations."""
        return self.availability.holds_snapshot()

    def drain(self, iid: str) -> None:
        """Exclude an engine from new placements while it drains."""
        self.availability.drain(iid)

    def finish_drain(self, iid: str) -> None:
        """Finish draining an engine and readmit it to placement."""
        self.availability.finish_drain(iid)

    def record_answer(self, iid: str, evidence: str, *, via: str | None = None) -> None:
        """Clear failure streaks disproved by `evidence` and readmit the engine if recovered."""
        self.availability.record_answer(iid, evidence, via=via)

    def breaker_snapshot(self) -> dict[str, Any]:
        """Return failure streaks and counts of ejections, holds, and readmissions."""
        return self.availability.breaker_snapshot()

    def sweep_due(self, after_s: float) -> bool:
        """Return True and advance the sweep timer once `after_s` elapses."""
        return self.availability.sweep_due(after_s)

    def probe_due(self, after_s: float) -> list[str]:
        """Return non-draining ejected engines due for a readmission probe."""
        return self.availability.probe_due(after_s)

    def live_instances(
        self,
        role: Role | None = None,
        *,
        exclude: set[str] | frozenset[str] = frozenset(),
        switching: bool = False,
    ) -> list[Instance]:
        """Return engines currently available for placement."""
        return self.availability.live_instances(role, exclude=exclude, switching=switching)

    def role_pool(self, role: Role, instances: list[Instance]) -> list[Instance]:
        """Return engines in `instances` eligible to serve `role`."""
        return self.availability.role_pool(role, instances)

    def role_covered_without(self, iid: str) -> bool:
        """Return True when other live engines cover the roles `iid` can serve."""
        return self.availability.role_covered_without(iid)

    def cost(
        self,
        request: Request,
        inst: Instance,
        *,
        warm: bool = True,
        probation: Collection[str] | None = None,
    ) -> Cost:
        """Compute the placement cost tuple for `request` on `inst` in its current phase."""
        return costs.cost(
            request,
            inst,
            monitor=self.monitor,
            profiles=self.profiles,
            slo=self.slo,
            health=self.health,
            warm=warm,
            probation=probation,
        )

    def decode_price(
        self,
        request: Request,
        iid: str,
        requests: int,
        tokens: int,
        *,
        probation: Collection[str] | None = None,
    ) -> float:
        """Estimate the decode placement cost for `request` on `iid` at a given load."""
        return costs.decode_price(
            request,
            iid,
            requests,
            tokens,
            monitor=self.monitor,
            profiles=self.profiles,
            slo=self.slo,
            health=self.health,
            probation=probation,
        )

    def decode_share(
        self, request: Request, inst: Instance, *, probation: Collection[str] | None = None
    ) -> float:
        """Return the fraction of `inst`'s TPOT token headroom consumed after adding `request`."""
        return costs.decode_share(
            request,
            inst,
            monitor=self.monitor,
            profiles=self.profiles,
            slo=self.slo,
            health=self.health,
            probation=probation,
        )

    def meets_slo(self, request: Request, cost: Cost, *, ttft_margin: float = 0.0) -> bool:
        """Return True when `cost` fits within the request phase's SLO budget."""
        return costs.meets_slo(request, cost, slo=self.slo, ttft_margin=ttft_margin)

    def handoff_s(self) -> float:
        """Return mean KV handoff delay across decode engines from the last closed window."""
        return self.monitor.mean_handoff_delay(inst.iid for inst in self.monitor.pool(Role.DECODE))

    def slot_lead_s(self) -> float:
        """Return mean time decode legs held a slot before prefill finished in the last window."""
        return self.monitor.mean_slot_lead(inst.iid for inst in self.monitor.pool(Role.DECODE))

    def prefill_load(self, inst: Instance) -> float:
        """Return `inst`'s prefill load as a fraction of `slo.ttft_s`."""
        return costs.prefill_load(inst, monitor=self.monitor, profiles=self.profiles, slo=self.slo)

    def decode_load(self, inst: Instance) -> float:
        """Return `inst`'s token interval above the idle floor as a share of TPOT headroom."""
        return costs.decode_load(inst, monitor=self.monitor, profiles=self.profiles, slo=self.slo)

    @property
    def outcome_bucket_s(self) -> float:
        """Outcome history bucket width in seconds."""
        return self.outcomes.bucket_s

    @property
    def outcome_retained_s(self) -> float:
        """Outcome history retention window in seconds."""
        return self.outcomes.retained_s

    def note_outcome(self, ttft_ok: bool, tpot_ok: bool, *, at: float | None = None) -> None:
        """Record whether one finished request met its TTFT and TPOT targets."""
        self.outcomes.note_outcome(ttft_ok, tpot_ok, at=at)

    def outcome_counts(self, since_s: float) -> tuple[int, int, int]:
        """Return `(ttft_ok, tpot_ok, total)` outcome counts since `since_s`."""
        return self.outcomes.outcome_counts(since_s)

    def outcome_summary(self) -> dict[str, int | float]:
        """Return bucket counts, outcome totals, and time coverage for retained history."""
        return self.outcomes.outcome_summary()

    def refresh_floor_state(self) -> None:
        """Update the prefill floor tracker with the current live prefill count."""
        self.prefill_floor.minimum = self.min_prefill
        self.prefill_floor.on_event = self.on_floor_event
        self.prefill_floor.refresh()
        if self.on_availability_change is not None:
            self.on_availability_change()

    def floor_snapshot(self) -> dict:
        """Return current `min_prefill` breach state and cumulative duration."""
        return self.prefill_floor.snapshot()

    def prefill_live(self) -> int:
        """Return the count of live prefill engines."""
        return len(self.live_instances(Role.PREFILL))

    def decode_live(self) -> int:
        """Return the count of live decode engines."""
        return len(self.live_instances(Role.DECODE))

    def _prefill_candidates(self) -> list[Instance]:
        live = self.live_instances()
        return [i for i in live if i.role is Role.PREFILL] or live

    def prefill_admission_price(
        self, request: Request, inst: Instance, borrowed: Collection[str] | None = None
    ) -> float:
        """Compute prefill admission cost on `inst`, or `inf` if `inst` cannot lend prefill."""
        if (
            not self.live_instances(Role.PREFILL)
            and inst.role is Role.DECODE
            and inst.decode
            and not (inst.iid in borrowed if borrowed is not None else self.borrows(request, inst))
        ):
            return float("inf")
        lends = self.prefill_on_decode and inst.role is Role.DECODE
        return self.cost(request, inst, warm=not lends)[1]

    def role_placeable(self, role: Role, *, switching: bool = False) -> bool:
        """Return True when at least one live engine can serve `role`."""
        return bool(self.role_pool(role, self.live_instances(switching=switching)))

    def role_switching(self, role: Role, *, exclude: Collection[str] = ()) -> bool:
        """Return True when `role` lacks live engines solely because an idle engine is switching."""
        excluded = set(exclude)
        if self.role_pool(role, self.live_instances(exclude=excluded)):
            return False
        waiting = excluded | set(self.availability.switch_waits)
        return bool(self.role_pool(role, self.live_instances(exclude=waiting, switching=True)))

    def attempt_switching(
        self,
        *,
        single_leg: bool,
        failed_prefill: Collection[str] = (),
        failed_decode: Collection[str] = (),
    ) -> bool:
        """Return True when placement fails solely because an idle engine is switching roles."""
        return not self._attempt_placeable(
            single_leg=single_leg,
            failed_prefill=failed_prefill,
            failed_decode=failed_decode,
            switching=False,
        ) and self._attempt_placeable(
            single_leg=single_leg,
            failed_prefill=failed_prefill,
            failed_decode=failed_decode,
            switching=True,
        )

    def _attempt_placeable(
        self,
        *,
        single_leg: bool,
        failed_prefill: Collection[str],
        failed_decode: Collection[str],
        switching: bool,
    ) -> bool:
        exclude = set(self.availability.switch_waits) if switching else set()
        live_prefills = self.live_instances(
            exclude=exclude | set(failed_prefill), switching=switching
        )
        if single_leg:
            return bool(self.role_pool(Role.PREFILL, live_prefills))
        decodes = self.role_pool(
            Role.DECODE,
            self.live_instances(exclude=exclude | set(failed_decode), switching=switching),
        )
        if self.builds is None:
            return bool(self.role_pool(Role.PREFILL, live_prefills)) and bool(decodes)
        served = {self.builds.get(inst.iid) for inst in decodes}
        candidates = [inst for inst in live_prefills if self.builds.get(inst.iid) in served]
        return bool(self.role_pool(Role.PREFILL, candidates))

    def prefill_ready_s(self, request: Request, inst: Instance) -> float:
        """Predict seconds until `inst` finishes prefill for `request`."""
        profile = self.profiles.get(inst.iid)
        if profile is None:
            return 0.0
        return appended_prefill_seconds(profile, inst, request) * self.monitor.prefill_correction(
            inst.iid
        )

    def cheapest_own_prefill(self, request: Request) -> float | None:
        """Return the shortest standalone prefill time for `request` across prefill candidates."""
        candidates = self._prefill_candidates()
        if request.priority == "P2" and self.backfill_engines:
            candidates = [inst for inst in candidates if inst.iid in self.backfill_engines]
        floors = [
            prefill_seconds(profile, request) * self.monitor.prefill_correction(inst.iid)
            for inst in candidates
            if (profile := self.profiles.get(inst.iid)) is not None
        ]
        return min(floors) if floors else None

    def fleet_may_prefill_within(
        self,
        request: Request,
        budget_s: float,
        unknown_caches: Collection[str] = (),
        *,
        unknown_host_caches: Collection[str] = (),
    ) -> bool:
        """Return True when any eligible engine can prefill `request` within `budget_s`."""
        for iid, inst in self.monitor.instances.items():
            if iid in self.pinned and inst.role is not Role.PREFILL:
                continue
            if (
                request.priority == "P2"
                and self.backfill_engines
                and iid not in self.backfill_engines
            ):
                continue
            profiles = self.profiles.profiles_for_engine(iid)
            correction = self.monitor.prefill_correction(iid)
            if not profiles or any(
                prefill_seconds(profile, request) * correction <= budget_s
                or (iid in unknown_caches and profile.cached_ttft_a is not None)
                or (iid in unknown_host_caches and profile.host_cached_ttft_a is not None)
                for profile in profiles
            ):
                return True
        return False

    def pool_load(self, role: Role) -> float:
        """Return capacity-weighted phase load across live engines in `role`, including lenders."""
        live = self.live_instances()
        doing = [
            instance
            for instance in live
            if instance.role is role or (role is Role.PREFILL and instance.prefill)
        ]
        if not doing:
            return 0.0
        phase_load = self.prefill_load if role is Role.PREFILL else self.decode_load
        profiles = tuple(
            profile for instance in live if (profile := self.profiles.get(instance.iid)) is not None
        )
        weights = (
            prefill_weights(profiles)
            if role is Role.PREFILL
            else decode_weights(profiles, self.slo.tpot_s)
        )
        denom = (
            math.fsum(
                weights.get(instance.iid, 1.0)
                for instance in doing
                if not (
                    instance.role is Role.DECODE
                    and all(leg.borrowed for leg in instance.prefill.values())
                )
            )
            if role is Role.PREFILL
            else math.fsum(weights.get(instance.iid, 1.0) for instance in doing)
        )
        total_weight = math.fsum(weights.get(instance.iid, 1.0) for instance in doing)
        load = math.fsum(
            phase_load(instance) * weights.get(instance.iid, 1.0) for instance in doing
        )
        scale = denom or total_weight
        return load / scale if scale > 0.0 else 0.0

    def decode_exclusion(self, request: Request, exclude: Collection[str] = ()) -> set[str]:
        """Return engine IDs excluded from decode placement for `request`."""
        if request.phase is not Phase.DECODE:
            return set()
        producer = request.prefill_instance
        builds = self.builds
        if builds is not None:
            other = self.other_builds(producer)
            exclude = {*exclude, *other}
        pool = self.role_pool(Role.DECODE, self.live_instances(exclude=set(exclude)))
        excluded = {producer} if producer is not None and len(pool) > 1 else set()
        excluded &= {inst.iid for inst in pool}
        excluded |= self.stale_decode_engines(request, exclude)
        stalled = {inst.iid for inst in pool if self.monitor.decode_stalled(inst.iid)}
        if any(inst.iid not in excluded | stalled for inst in pool):
            excluded |= stalled
        return excluded if builds is None else excluded | other

    def stale_decode_engines(self, request: Request, exclude: Collection[str] = ()) -> set[str]:
        """Return decode engines with stale handoffs when a fresh decode peer exists."""
        stale, producer = self.stale_handoff, request.prefill_instance
        if stale is None or producer is None or request.phase is not Phase.DECODE:
            return set()
        exclude = {*exclude, *self.other_builds(producer)}
        pool = self.role_pool(Role.DECODE, self.live_instances(exclude=exclude))
        held = {inst.iid for inst in pool if stale(producer, inst.iid)}
        return held if any(inst.iid not in held | {producer} for inst in pool) else set()

    def stale_prefill_engines(self, request: Request, exclude: Collection[str] = ()) -> set[str]:
        """Return prefill engines without a fresh decode path when another candidate has one."""
        if self.stale_handoff is None or request.phase is not Phase.PREFILL or request.single_leg:
            return set()
        live = self.live_instances(exclude=set(exclude))
        if self.builds is not None:
            live = self.decodable(live)
        if request.priority == "P2" and self.backfill_engines:
            live = [inst for inst in live if inst.iid in self.backfill_engines]
        pool = self.role_pool(Role.PREFILL, live)
        fresh = {inst.iid for inst in self._fresh_producers(pool)}
        return {inst.iid for inst in pool} - fresh

    def has_fresh_consumer(self, producer: str, decodes: list[Instance]) -> bool:
        """Return True when a peer decode engine has a fresh handoff path from `producer`."""
        stale = self.stale_handoff
        if stale is None:
            return True
        return any(d.iid != producer and not stale(producer, d.iid) for d in decodes)

    def _fresh_producers(self, candidates: list[Instance]) -> list[Instance]:
        if self.stale_handoff is None:
            return candidates
        decodes = self.role_pool(Role.DECODE, self.live_instances())
        fresh = [
            inst
            for inst in candidates
            if self.has_fresh_consumer(
                inst.iid, [d for d in decodes if d.iid not in self.other_builds(inst.iid)]
            )
        ]
        return fresh or candidates

    def borrows(self, request: Request, inst: Instance) -> bool:
        """Return True when decode engine `inst` can lend prefill to `request`."""
        return self.lender(request)(inst)

    def lender(self, request: Request) -> Callable[[Instance], bool]:
        """Build a predicate that tests whether a decode engine can lend prefill to `request`."""
        if not self.prefill_on_decode or self._decode_seats_full():
            return lambda inst: False
        unusable = self.held_for_switch() | self.pinned
        if self.health is not None:
            unusable |= self.health.probation_set()
        decode_pool = {inst.iid for inst in self.role_pool(Role.DECODE, self.live_instances())}
        estimate = self.output_estimator()
        handoff = self.handoff_s()
        builds = self.builds
        if builds is not None:
            per_build = Counter(builds.get(iid) for iid in decode_pool)

        def borrows(inst: Instance) -> bool:
            pool = len(decode_pool) if builds is None else per_build[builds.get(inst.iid)]
            return (
                inst.role is Role.DECODE
                and inst.iid not in unusable
                and pool > (inst.iid in decode_pool)
                and not self.monitor.decode_stalled(inst.iid)
                and self._legs_keep_deadlines(request, inst, handoff)
                and costs.decode_engine_prefill(
                    request,
                    inst,
                    monitor=self.monitor,
                    profiles=self.profiles,
                    slo=self.slo,
                    expected_output=estimate,
                )
            )

        return borrows

    def _legs_keep_deadlines(self, request: Request, inst: Instance, handoff_s: float) -> bool:
        """Return True when lent prefill and handoff fit within `LENT_SLACK_SHARE` of slack."""
        slack = self.monitor.first_token_slack(inst.iid)
        if slack == float("inf"):
            return True
        lent = self.monitor.lent_prefill_s(inst.iid, request)
        return lent + handoff_s <= LENT_SLACK_SHARE * slack

    def _decode_seats_full(self) -> bool:
        """Return True when any decode leg waits in the queue or awaits a sequence seat."""
        return bool(self.monitor.seat_waiting()) or any(
            r.phase is Phase.DECODE for r in self.monitor.waiting.values()
        )

    def prefill_pool(
        self, request: Request, instances: list[Instance], *, switching: bool = False
    ) -> tuple[list[Instance], set[str]]:
        """Return `(candidates, lender_iids)` eligible to prefill `request`."""
        candidates = (
            self.decodable(instances, switching=switching)
            if self.builds is not None and not request.single_leg
            else instances
        )
        if request.priority == "P2" and self.backfill_engines:
            candidates = [inst for inst in candidates if inst.iid in self.backfill_engines]
        pool = self.role_pool(Role.PREFILL, candidates)
        if not self.prefill_on_decode:
            return pool, set()
        own = [inst for inst in pool if inst.role is Role.PREFILL]
        borrows = self.lender(request)
        borrowed = [inst for inst in candidates if borrows(inst)]
        if not own and not borrowed:
            return pool, set()
        return own + borrowed, {inst.iid for inst in borrowed}

    def lent_waits(self) -> dict[str, float]:
        """Return remaining borrowed-prefill seconds for each live decode engine."""
        if not self.prefill_on_decode:
            return {}
        return {
            inst.iid: self.monitor.lent_prefill_s(inst.iid)
            for inst in self.live_instances(Role.DECODE)
        }

    def decode_wait_s(self, iid: str, waits: dict[str, float] | None = None) -> float:
        """Return the shortest borrowed-prefill wait across decode engines other than `iid`."""
        waits = self.lent_waits() if waits is None else waits
        return min((wait for other, wait in waits.items() if other != iid), default=0.0)

    def first_token_s(
        self,
        request: Request,
        inst: Instance,
        prefill_s: float,
        waits: dict[str, float] | None = None,
    ) -> float:
        """Project total TTFT in seconds for `request` when prefill on `inst` takes `prefill_s`."""
        waited = 0.0 if request.arrived_at is None else max(0.0, self._clock() - request.arrived_at)
        if request.single_leg:
            return waited + prefill_s
        decode = self.decode_wait_s(inst.iid, waits)
        return waited + max(prefill_s, decode) + self.handoff_s()

    def lending_pays(
        self,
        request: Request,
        inst: Instance,
        price_s: float,
        own_first_s: float,
        waits: dict[str, float] | None = None,
    ) -> bool:
        """Return True when lending on `inst` saves more TTFT than it adds in decode delay."""
        profile = self.profiles.get(inst.iid)
        if profile is None or profile.decode_prefill_slowdown is None:
            return False
        resident = resident_prefill_seconds(profile, inst, warm=False)
        added = max(0.0, price_s - resident * self.monitor.prefill_correction(inst.iid))
        awaiting = self.monitor.awaiting_first_token(inst.iid)
        decoding = len(inst.decode) - awaiting
        delay = added * (profile.decode_prefill_slowdown * decoding + awaiting)
        gain = own_first_s - self.first_token_s(request, inst, price_s, waits)
        return gain > delay + LEND_MARGIN * self.slo.ttft_s

    def prefill_tier(
        self,
        request: Request,
        candidates: list[Instance],
        prices: dict[str, Cost],
        borrowed: Collection[str],
        waits: dict[str, float] | None = None,
    ) -> list[Instance]:
        """Return prefill engines plus lending decode engines that beat them without slot wait."""
        own = [inst for inst in candidates if inst.iid not in borrowed]
        lent = [inst for inst in candidates if inst.iid in borrowed]
        if not lent or not own:
            return own or lent
        waits = self.lent_waits() if waits is None else waits
        first = min(self.first_token_s(request, i, prices[i.iid][1], waits) for i in own)
        return own + [
            inst
            for inst in lent
            if self.lending_pays(request, inst, prices[inst.iid][1], first, waits)
            and (
                request.single_leg
                or self.slot_wait is None
                or self.slot_wait(replace(request, prefill_instance=inst.iid), prices[inst.iid][1])
                <= 0
            )
        ]

    def earliest_prefill(
        self,
        request: Request,
        tier: list[Instance],
        prices: dict[str, Cost],
        borrowed: Collection[str],
        waits: dict[str, float] | None = None,
    ) -> tuple[Instance | None, bool]:
        """Select the best prefill engine in `tier` and report whether any candidate meets SLO."""
        waits = self.lent_waits() if waits is None else waits
        served = any(self.meets_slo(request, prices[i.iid]) for i in tier)
        first = {i.iid: self.first_token_s(request, i, prices[i.iid][1], waits) for i in tier}
        eligible = [
            i
            for i in tier
            if self.meets_slo(request, (0.0, first[i.iid]), ttft_margin=self.ttft_margin)
        ]
        if eligible and any(i.iid in borrowed for i in tier):
            return min(eligible, key=lambda i: (first[i.iid], i.iid in borrowed, i.iid)), served
        if eligible:
            return min(eligible, key=lambda i: (prices[i.iid], i.iid)), served
        own = [i for i in tier if i.iid not in borrowed]
        if not own:
            return None, served
        return min(own, key=lambda i: (prices[i.iid], i.iid)), served

    def schedule(self, request: Request, exclude: set[str] | None = None) -> Instance:
        """Select an engine for `request` in its phase or raise if none can place it."""
        chosen = self.place(request, exclude)
        if chosen is None:
            raise RuntimeError("no schedulable instances")
        return chosen

    def place(
        self,
        request: Request,
        exclude: set[str] | None = None,
        seated: Collection[str] | None = None,
    ) -> Instance | None:
        """Select an engine for `request` in its phase, or return None to wait for a seat."""
        exclude = set(exclude or ())
        exclude |= self.decode_exclusion(request, exclude)
        instances = self.live_instances(exclude=exclude)
        if not instances:
            raise RuntimeError("no schedulable instances")

        probation = self.health.probation_set() if self.health is not None else None
        borrowed: set[str] = set()
        if request.phase is Phase.PREFILL:
            request.cache_placement = None
            self.recheck_evidence(request, 0.0)
            candidates, borrowed = self.prefill_pool(request, instances)
        else:
            candidates = self.role_pool(Role.DECODE, instances)
        if not candidates:
            raise RuntimeError("no schedulable instances for the pinned roles")
        held = self.held_for_switch()
        if held and any(inst.iid not in held for inst in candidates):
            candidates = [inst for inst in candidates if inst.iid not in held]
        if request.phase is Phase.PREFILL:
            candidates = self._fresh_producers(candidates)
        prices = {
            i.iid: self.cost(request, i, warm=i.iid not in borrowed, probation=probation)
            for i in candidates
        }

        if request.phase is Phase.PREFILL:
            placed = self.prefill_choice(request, candidates, prices, borrowed, seated)
            if placed is None:
                return None
            chosen, served = placed
        else:
            chosen, served = self._cheapest(request, candidates, prices, borrowed, probation)
        if request.phase is Phase.PREFILL:
            request.borrowed = chosen.iid in borrowed
        if not served:
            self.unserved += 1
        if request.phase is Phase.PREFILL and (request.cached_tokens or request.host_cached_tokens):
            request.cache_placement = self._cache_placement(
                request, chosen, candidates, prices, probation, borrowed
            )
        return chosen

    def hold_for_switch(self, iid: str) -> None:
        """Hold an engine out of new placements until its role switch."""
        self.switch_holds = {iid: self._clock()}

    def renew_draining_holds(self) -> None:
        """Extend the role-switch hold on each held engine that still carries active work."""
        now = self._clock()
        for iid in self.held_for_switch():
            inst = self.monitor.instances.get(iid)
            if inst is not None and (inst.prefill or inst.decode):
                self.switch_holds[iid] = now

    def held_for_switch(self) -> set[str]:
        """Return IDs of engines currently held out of new placements for a role switch."""
        now = self._clock()
        self.switch_holds = {
            iid: at for iid, at in self.switch_holds.items() if now - at <= self.switch_hold_s
        }
        return set(self.switch_holds)

    def recheck_evidence(self, request: Request, fresh_s: float) -> None:
        """Refresh prefix-cache evidence for a prefill request."""
        if (
            request.phase is Phase.PREFILL
            and (request.cached_tokens or request.host_cached_tokens)
            and self.recheck_cache_evidence is not None
        ):
            self.recheck_cache_evidence(request, fresh_s)

    def _cheapest(
        self,
        request: Request,
        candidates: list[Instance],
        prices: dict[str, Cost],
        borrowed: Collection[str] = frozenset(),
        probation: Collection[str] | None = None,
    ) -> tuple[Instance, bool]:
        if request.phase is Phase.PREFILL:
            placed = self.prefill_choice(request, candidates, prices, borrowed)
            if placed is None:
                raise RuntimeError("no schedulable instances")
            return placed
        eligible = [i for i in candidates if self.meets_slo(request, prices[i.iid])]
        if eligible:
            if probation is None and self.health is not None:
                probation = self.health.probation_set()
            shares = {i.iid: self.decode_share(request, i, probation=probation) for i in eligible}
            return min(
                eligible, key=lambda i: (prices[i.iid][0], shares[i.iid], prices[i.iid], i.iid)
            ), True
        return min(candidates, key=lambda i: (prices[i.iid], i.iid)), False

    def prefill_choice(
        self,
        request: Request,
        candidates: list[Instance],
        prices: dict[str, Cost],
        borrowed: Collection[str],
        seated: Collection[str] | None = None,
    ) -> tuple[Instance, bool] | None:
        """Select a seated prefill engine for `request` from `candidates`, or return None."""
        waits = self.lent_waits()
        tier = self.prefill_tier(request, candidates, prices, borrowed, waits)
        if seated is not None:
            tier = [inst for inst in tier if inst.iid in seated]
        if not tier:
            return None
        chosen, served = self.earliest_prefill(request, tier, prices, borrowed, waits)
        if chosen is not None:
            return chosen, served
        if any(inst.iid not in borrowed for inst in candidates):
            return None
        return min(tier, key=lambda i: (prices[i.iid], i.iid)), served

    def _cache_placement(
        self,
        request: Request,
        chosen: Instance,
        candidates: list[Instance],
        prices: dict[str, Cost],
        probation: Collection[str] | None,
        borrowed: Collection[str],
    ) -> dict[str, Any] | None:
        """Build a diagnostic summary comparing a cache-aware placement against its cold choice."""
        profile = self.profiles.get(chosen.iid)
        if profile is None:
            return None
        correction = self.monitor.prefill_correction(chosen.iid)
        summary: dict[str, Any] = {
            "placed_iid": chosen.iid,
            "placed_cached_tokens": request.cached_tokens.get(chosen.iid, 0),
            "evidence_sequence": request.cache_sequences.get(chosen.iid),
            "predicted_prefill_s": prefill_seconds(profile, request) * correction,
            "cold_prefill_s": profile.prefill_time(request.input_len) * correction,
            "prefill_correction": correction,
            "cold_choice_iid": self._cold_choice(request, candidates, prices, probation, borrowed),
        }
        if request.host_cached_tokens:
            summary["placed_host_cached_tokens"] = request.host_cached_tokens.get(chosen.iid, 0)
        return summary

    def _cold_choice(
        self,
        request: Request,
        candidates: list[Instance],
        prices: dict[str, Cost],
        probation: Collection[str] | None,
        borrowed: Collection[str],
    ) -> str:
        """Return the engine ID `request` would choose without prefix-cache evidence."""
        cold = self._cold_prices(request, candidates, prices, probation)
        return self._cheapest(request, candidates, cold, borrowed)[0].iid

    def _cold_prices(
        self,
        request: Request,
        candidates: list[Instance],
        prices: dict[str, Cost],
        probation: Collection[str] | None,
    ) -> dict[str, Cost]:
        return {
            i.iid: (
                self.cost(request, i, warm=False, probation=probation)
                if _cached_on(i.iid, request, i.prefill.values())
                else prices[i.iid]
            )
            for i in candidates
        }

    def health_pass(self) -> None:
        """Sample decode drift across engines and eject covered engines that reach eviction."""
        if self.health is None:
            return
        for inst in self.monitor.instances.values():
            if inst.iid in self.ejected:
                continue
            if inst.role is Role.PREFILL and not inst.decode:
                self.health.end_probation(inst.iid)
            if not self.monitor.decode_profile_eligible(inst.iid):
                self.health.pause_for_prefill(inst.iid)
                continue
            observed = self.monitor.current_token_interval(inst.iid) or self.monitor.stalled_gap(
                inst.iid
            )
            profile = self.profiles.get(inst.iid)
            if profile is None:
                continue
            requests, tokens = self.monitor.decoding(inst.iid)
            expected = profile.token_interval(tokens, requests)
            if observed > 0.0 and expected > 0.0:
                self.health.note(inst.iid, observed / expected)
        for verdict, iid in self.health.tick(self.ejected):
            if verdict == "evict" and self.role_covered_without(iid) and self.eject(iid, "drift"):
                self.health.evicted(iid)
                log.warning(
                    "ejected %s after sustained drift",
                    iid,
                )
            elif verdict == "evict":
                log.warning(
                    "health: %s drifts past the band but alone serves its role; "
                    "probation stands, eviction refused",
                    iid,
                )


def _cached_on(iid: str, request: Request, residents: Iterable[Request]) -> bool:
    return (
        request.cached_tokens.get(iid, 0) > 0
        or request.host_cached_tokens.get(iid, 0) > 0
        or any(
            r.cached_tokens.get(iid, 0) > 0 or r.host_cached_tokens.get(iid, 0) > 0
            for r in residents
        )
    )
