"""Role-switch execution, safety guards, and controller decision records."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Mapping
from typing import TYPE_CHECKING

from ...types import Instance, Phase, Role
from ..capacity import profile_shape
from ..control import Flip
from ..costs import Cost
from ..prefill import resident_prefill_seconds

if TYPE_CHECKING:
    from .placement import GlobalScheduler

log = logging.getLogger("narwhal.scheduler")


class RoleChanges:
    """Role-switch executor with cooldown, dwell, and role-floor guards."""

    def __init__(self, scheduler: GlobalScheduler, flip_history: int) -> None:
        self.scheduler = scheduler
        self._last_p2d_flip = scheduler._clock()
        self.panic_bypasses = 0
        self._panic_sustained = 0
        self._last_flip: dict[str, float] = {}
        self._flip_history = flip_history
        self.flips: list[Flip] = []
        self.flips_refused: list[tuple[float, str, str]] = []
        self._flip_counts: Counter[tuple[str, str]] = Counter()
        self._flip_reversals = 0
        self._flip_refusals = 0
        self._flip_inflight: Counter[str] = Counter()
        self._last_flip_role: dict[str, Role] = {}
        self._decode_floor_restores = 0
        self._last_decision: dict | None = None
        self._decision_counts: Counter[tuple[str, str]] = Counter()
        self.held_donor: str | None = None

    def joined(self, iid: str) -> None:
        """Start the role-dwell timer for an engine joining the fleet."""
        self._last_flip[iid] = self.scheduler._clock()

    def membership_changed(self) -> None:
        """Reset the decode panic streak and held donor after fleet membership changes."""
        self._panic_sustained = 0
        self.held_donor = None

    def forget(self, iid: str) -> None:
        """Remove role-switch history for an engine that left the fleet."""
        self._last_flip.pop(iid, None)
        self._last_flip_role.pop(iid, None)
        self.flips[:] = [flip for flip in self.flips if flip.iid != iid]
        if self.held_donor == iid:
            self.held_donor = None

    def decode_floor_snapshot(self) -> dict:
        """Return current `min_decode` status and the count of floor-restoration switches."""
        live_decode = self.scheduler.decode_live()
        return {
            "min_decode": self.scheduler.min_decode,
            "live_decode": live_decode,
            "below_floor": live_decode < self.scheduler.min_decode,
            "restoration_moves": self._decode_floor_restores,
        }

    def control_snapshot(self) -> dict:
        """Return the latest controller decision and counts of decisions, switches, and refusals."""
        return {
            "advisory": self.scheduler.advisory,
            "last_decision": dict(self._last_decision) if self._last_decision else None,
            "decisions": {
                f"{by}:{result}": count
                for (by, result), count in sorted(self._decision_counts.items())
            },
            "flips": {f"{by}:{to}": n for (by, to), n in sorted(self._flip_counts.items())},
            "flip_reversals": self._flip_reversals,
            "flips_refused": self._flip_refusals,
            "flip_inflight": {phase.value: self._flip_inflight[phase.value] for phase in Phase},
        }

    def _record_flip_refusal(self, target: Role, reason: str) -> None:
        self._flip_refusals += 1
        self.flips_refused.append((self.scheduler._clock(), target.value, reason))
        del self.flips_refused[: -self._flip_history]

    def _control_event(self, event: str, **fields: object) -> None:
        if self.scheduler.on_control_event is not None:
            self.scheduler.on_control_event(
                {"event": event, "at": self.scheduler._clock(), **fields}
            )

    def record_decision(
        self,
        *,
        prefill: int,
        decode: int,
        by: str,
        reason: str,
        result: str,
        details: dict[str, object] | None = None,
    ) -> None:
        """Record a controller decision and emit it as a control event."""
        self._decision_counts[(by, result)] += 1
        self._last_decision = {
            "at": self.scheduler._clock(),
            "prefill": prefill,
            "decode": decode,
            "by": by,
            "reason": reason,
            "result": result,
            "applied": result == "applied",
            **(details or {}),
        }
        self._control_event(
            "controller_decision",
            **{key: value for key, value in self._last_decision.items() if key != "at"},
        )

    def allow_decode_scale_down(
        self, by: str, *, decision_details: dict[str, object] | None = None
    ) -> bool:
        """Return True when removing one decode engine still satisfies `min_decode`."""
        if self.scheduler.decode_live() - 1 >= self.scheduler.min_decode:
            return True
        reason = f"min_decode keeps {self.scheduler.min_decode} live decode engines"
        proposed_prefill = len(self.scheduler.monitor.pool(Role.PREFILL)) + 1
        self.record_decision(
            prefill=proposed_prefill,
            decode=len(self.scheduler.monitor.instances) - proposed_prefill,
            by=by,
            reason=reason,
            result="blocked",
            details=decision_details,
        )
        self._record_flip_refusal(Role.PREFILL, reason)
        return False

    def flip_cost(self, inst: Instance) -> Cost:
        """Compute the drain cost tuple for switching `inst`, lowest for the least busy engine."""
        profile = self.scheduler.profiles.get(inst.iid)
        if inst.role is Role.PREFILL:
            indicator = 0.0 if inst.decode else 1.0
            resident = (
                resident_prefill_seconds(profile, inst) if profile else float(inst.prefill_tokens())
            )
            return (indicator, resident)
        indicator = 0.0 if inst.prefill else 1.0
        return (indicator, float(inst.decode_tokens()))

    def _donor_key(self, inst: Instance) -> tuple[float, float, int]:
        indicator, work = self.flip_cost(inst)
        locality = (
            self.scheduler.unbacked_gpu_locality(inst.iid)
            if inst.role is Role.PREFILL and self.scheduler.unbacked_gpu_locality is not None
            else 0
        )
        return (indicator, work, locality)

    def planned_donor(
        self,
        target: Role,
        *,
        candidate: Instance | None = None,
        bypass_dwell: bool = False,
        hold: bool = False,
    ) -> tuple[Instance | None, str]:
        """Select the donor engine for switching into `target`, or return the blocking reason."""
        source = Role.DECODE if target is Role.PREFILL else Role.PREFILL
        pool = [
            inst
            for inst in self.scheduler.live_instances(source)
            if inst.iid not in self.scheduler.pinned and (candidate is None or inst is candidate)
        ]
        if not pool:
            return None, "pins or nominated engine exclude every source candidate"
        if self.scheduler.th.dwell_s > 0.0 and not bypass_dwell:
            now = self.scheduler._clock()
            pool = [
                inst
                for inst in pool
                if now - self._last_flip.get(inst.iid, float("-inf")) >= self.scheduler.th.dwell_s
            ]
            if not pool:
                return None, "source engine dwell has not elapsed"
        if any(profile.colocated_group for profile in self.scheduler.profiles.all_profiles()):
            roles = {iid: inst.role for iid, inst in self.scheduler.monitor.instances.items()}
            prefill = sum(role is Role.PREFILL for role in roles.values())
            prefill += 1 if target is Role.PREFILL else -1
            pool = [
                inst
                for inst in pool
                if self.scheduler.profiles.profiles_for_split(
                    roles, prefill, len(roles) - prefill, roles | {inst.iid: target}
                )
            ]
            if not pool:
                return None, "measured shared-device profiles exclude every source candidate"
        if self.scheduler.switch_requires_idle:
            idle = [inst for inst in pool if not inst.prefill and not inst.decode]
            if not idle:
                held = [inst for inst in pool if inst.iid in self.scheduler.held_for_switch()]
                donor = held[0] if held else min(pool, key=self._donor_key)
                if not hold:
                    return None, f"no idle {source.value} engine for an engine-side role switch"
                self.scheduler.hold_for_switch(donor.iid)
                self.held_donor = donor.iid
                return None, (
                    f"holding {donor.iid} out of new placements until it is idle "
                    "for an engine-side role switch"
                )
            pool = idle
        return min(pool, key=self._donor_key), ""

    def candidate_donors(self, target: Role) -> list[Instance]:
        """Return one least-busy eligible donor per profile shape for switching into `target`."""
        source = Role.DECODE if target is Role.PREFILL else Role.PREFILL
        unpinned = [
            inst
            for inst in self.scheduler.live_instances(source)
            if inst.iid not in self.scheduler.pinned
        ]
        if not unpinned:
            return []
        pool = unpinned
        if self.scheduler.th.dwell_s > 0.0:
            now = self.scheduler._clock()
            elapsed = [
                inst
                for inst in pool
                if now - self._last_flip.get(inst.iid, float("-inf")) >= self.scheduler.th.dwell_s
            ]
            if elapsed:
                pool = elapsed
        if any(profile.colocated_group for profile in self.scheduler.profiles.all_profiles()):
            roles = {iid: inst.role for iid, inst in self.scheduler.monitor.instances.items()}
            prefill = sum(role is Role.PREFILL for role in roles.values())
            prefill += 1 if target is Role.PREFILL else -1
            pool = [
                inst
                for inst in pool
                if self.scheduler.profiles.profiles_for_split(
                    roles, prefill, len(roles) - prefill, roles | {inst.iid: target}
                )
            ]
            if not pool:
                return []
        groups: dict[object, list[Instance]] = {}
        for inst in pool:
            profile = self.scheduler.profiles.get(inst.iid)
            key: object = profile_shape(profile) if profile is not None else None
            groups.setdefault(key, []).append(inst)
        held = self.scheduler.held_for_switch() if self.scheduler.switch_requires_idle else set()
        donors: list[Instance] = []
        for group in groups.values():
            if self.scheduler.switch_requires_idle:
                idle = [inst for inst in group if not inst.prefill and not inst.decode]
                if idle:
                    donors.append(min(idle, key=self._donor_key))
                else:
                    held_group = [inst for inst in group if inst.iid in held]
                    donors.append(held_group[0] if held_group else min(group, key=self._donor_key))
            else:
                donors.append(min(group, key=self._donor_key))
        return donors

    def flip(
        self,
        target: Role,
        by: str = "?",
        *,
        candidate: Instance | None = None,
        bypass_cooldown: bool = False,
        bypass_dwell: bool = False,
        decision_details: dict[str, object] | None = None,
        notify: bool = True,
    ) -> Instance | None:
        """Switch one donor engine into `target` when all safety guards pass."""
        take_from = Role.DECODE if target is Role.PREFILL else Role.PREFILL
        now = self.scheduler._clock()
        self.held_donor = None

        def blocked(reason: str) -> None:
            self._record_flip_refusal(target, reason)
            current_prefill = len(self.scheduler.monitor.pool(Role.PREFILL))
            proposed_prefill = current_prefill + (1 if target is Role.PREFILL else -1)
            self.record_decision(
                prefill=proposed_prefill,
                decode=len(self.scheduler.monitor.instances) - proposed_prefill,
                by=by,
                reason=reason,
                result="blocked",
                details=decision_details,
            )

        if self.scheduler.builds is not None:
            blocked("roles hold while the router accepts two engine builds")
            return None
        if waiting := self.scheduler.availability.switch_waits:
            blocked(f"role switch of {min(waiting)} waits for the router's own resources")
            return None
        if (
            target is Role.DECODE
            and not bypass_cooldown
            and now - self._last_p2d_flip < self.scheduler.th.cooldown_s
        ):
            if not self._panic_now():
                blocked("decode cooldown has not elapsed")
                return None
            self.panic_bypasses += 1
            log.info(
                "decode cooldown bypass: load %.2f >= %.1fx expand, "
                "prefill %.2f <= shrink, sustained %d passes",
                self.scheduler.pool_load(Role.DECODE),
                self.scheduler.th.panic_ratio,
                self.scheduler.pool_load(Role.PREFILL),
                self._panic_sustained,
            )

        live = self.scheduler.live_instances(take_from)
        if len(live) <= 1:
            blocked(f"{take_from.value} floor keeps the last live engine")
            return None
        if take_from is Role.PREFILL and len(live) - 1 < self.scheduler.min_prefill:
            blocked(f"min_prefill keeps {self.scheduler.min_prefill} live prefill engines")
            return None
        if take_from is Role.DECODE and not self.allow_decode_scale_down(
            by, decision_details=decision_details
        ):
            return None
        chosen, donor_block = self.planned_donor(
            target,
            candidate=candidate,
            bypass_dwell=bypass_dwell,
            hold=not self.scheduler.advisory,
        )
        if chosen is None:
            blocked(donor_block)
            return None
        if (
            target is Role.PREFILL
            and self.scheduler.th.flip_resident_guard > 0
            and len(chosen.decode) > self.scheduler.th.flip_resident_guard
        ):
            blocked(
                f"lightest decode donor carries {len(chosen.decode)} residents, "
                f"above flip_resident_guard {self.scheduler.th.flip_resident_guard}"
            )
            return None
        current_prefill = len(self.scheduler.monitor.pool(Role.PREFILL))
        proposed_prefill = current_prefill + (1 if target is Role.PREFILL else -1)
        reason = {
            "decode_floor": "restore min_decode",
            "floor_recovery": "restore min_prefill",
            "reactive": "post-move objective improved",
            "opening": "opening split",
            "scale_in_replacement": "scale-in prefill replacement",
        }.get(by, by)
        if self.scheduler.advisory:
            self.record_decision(
                prefill=proposed_prefill,
                decode=len(self.scheduler.monitor.instances) - proposed_prefill,
                by=by,
                reason=reason,
                result="advisory",
                details=decision_details,
            )
            self._record_flip_refusal(target, "advisory mode")
            return None
        self._flip_counts[(by, target.value)] += 1
        if self._last_flip_role.get(chosen.iid) not in (None, target):
            self._flip_reversals += 1
        self._last_flip_role[chosen.iid] = target
        self._flip_inflight[Phase.PREFILL.value] += len(chosen.prefill)
        self._flip_inflight[Phase.DECODE.value] += len(chosen.decode)
        chosen.role = target
        if target is Role.DECODE:
            self.scheduler.monitor.cold_start(chosen.iid)
        self.scheduler.switch_holds.clear()
        self._last_flip[chosen.iid] = now
        if target is Role.DECODE:
            self._last_p2d_flip = now
        self.flips.append(
            Flip(
                at=now,
                iid=chosen.iid,
                to=target,
                by=by,
                prefill_inflight=len(chosen.prefill),
                decode_inflight=len(chosen.decode),
                resident_ids=frozenset(chosen.decode if target is Role.PREFILL else chosen.prefill),
            )
        )
        self.record_decision(
            prefill=proposed_prefill,
            decode=len(self.scheduler.monitor.instances) - proposed_prefill,
            by=by,
            reason=reason,
            result="applied",
            details=decision_details,
        )
        del self.flips[: -self._flip_history]
        log.info(
            "FLIP %s %s -> %s | carrying %dP %dD",
            by,
            chosen.iid,
            target.value,
            len(chosen.prefill),
            len(chosen.decode),
        )
        if notify and self.scheduler.on_flip is not None:
            self.scheduler.on_flip(chosen, target)
        self.scheduler.refresh_floor_state()
        return chosen

    def can_assign(self, changes: Mapping[str, Role]) -> bool:
        """Return True when ejected engines can take the proposed role assignments."""
        fixed = self.scheduler.pinned | self.scheduler.availability.switching
        if self.scheduler.advisory or self.scheduler.builds is not None:
            return False
        if not fixed.isdisjoint(changes):
            return False
        profiles = self.scheduler.profiles
        if not any(profile.colocated_group for profile in profiles.all_profiles()):
            return True
        roles = {iid: inst.role for iid, inst in self.scheduler.monitor.instances.items()}
        roles |= changes
        prefill = sum(role is Role.PREFILL for role in roles.values())
        return bool(profiles.profiles_for_split(roles, prefill, len(roles) - prefill, roles))

    def assign(self, changes: Mapping[str, Role]) -> None:
        """Assign roles to ejected engines before readmission."""
        for iid, role in changes.items():
            self.scheduler.monitor.instances[iid].role = role
            if role is Role.DECODE:
                self.scheduler.monitor.cold_start(iid)
            self._last_flip[iid] = self.scheduler._clock()
            log.info("assigning %s to the %s role during fleet recovery", iid, role.value)

    def below_decode_floor(self) -> bool:
        """Return True when live and switching decode engines fall below `min_decode`."""
        decode = self.scheduler.live_instances(Role.DECODE, switching=True)
        return len(decode) < self.scheduler.min_decode

    def busy_donors(self, role: Role) -> list[Instance]:
        """Return busy donor engines blocking an idle-only switch to restore `role`'s floor."""
        scheduler = self.scheduler
        if not scheduler.switch_requires_idle or scheduler.advisory:
            return []
        floors = {Role.PREFILL: scheduler.min_prefill, Role.DECODE: scheduler.min_decode}
        other = Role.DECODE if role is Role.PREFILL else Role.PREFILL
        donors = scheduler.live_instances(other)
        if (
            len(scheduler.live_instances(role, switching=True)) >= floors[role]
            or len(donors) <= floors[other]
        ):
            return []
        donors = [inst for inst in donors if inst.iid not in scheduler.pinned]
        return donors if all(inst.prefill or inst.decode for inst in donors) else []

    def restore_decode_floor(self) -> Instance | None:
        """Switch a prefill engine to decode when live decode engines fall below `min_decode`."""
        if not self.below_decode_floor():
            return None
        moved = self.flip(
            Role.DECODE,
            "decode_floor",
            bypass_cooldown=True,
            bypass_dwell=True,
        )
        if moved is None:
            return None
        self._decode_floor_restores += 1
        self._control_event(
            "decode_floor_restored",
            iid=moved.iid,
            live_decode=self.scheduler.decode_live(),
            min_decode=self.scheduler.min_decode,
        )
        return moved

    def settle_drains(self) -> None:
        """Record drain durations for past role switches once their carried requests finish."""
        now = self.scheduler._clock()
        for f in self.flips:
            if f.drained_s is not None:
                continue
            inst = self.scheduler.monitor.instances.get(f.iid)
            if inst is None:
                continue
            stale = inst.decode if f.to is Role.PREFILL else inst.prefill
            if not f.resident_ids.intersection(stale):
                f.drained_s = now - f.at

    def observe_control_load(self, prefill: float, decode: float) -> None:
        """Update the consecutive streak of decode panic while prefill stays at most `shrink`."""
        armed = (
            self.scheduler.th.panic_ratio > 0.0
            and decode >= self.scheduler.th.panic_ratio * self.scheduler.th.expand
            and prefill <= self.scheduler.th.shrink
        )
        self._panic_sustained = self._panic_sustained + 1 if armed else 0

    def start_decode_cooldown(self, at: float) -> None:
        """Anchor the prefill-to-decode cooldown timer at step timestamp `at`."""
        self._last_p2d_flip = at

    def decode_move_waits(self) -> bool:
        """Return True when decode cooldown or donor dwell blocks a switch to decode."""
        now = self.scheduler._clock()
        if now - self._last_p2d_flip < self.scheduler.th.cooldown_s and not self._panic_now():
            return True
        pool = [
            inst
            for inst in self.scheduler.live_instances(Role.PREFILL)
            if inst.iid not in self.scheduler.pinned
        ]
        return (
            self.scheduler.th.dwell_s > 0.0
            and bool(pool)
            and all(
                now - self._last_flip.get(inst.iid, float("-inf")) < self.scheduler.th.dwell_s
                for inst in pool
            )
        )

    def _panic_now(self) -> bool:
        """Return True when sustained decode overload bypasses the decode cooldown."""
        if self.scheduler.th.panic_ratio <= 0.0:
            return False
        if self._panic_sustained < self.scheduler.th.sustained_intervals:
            return False
        return (
            self.scheduler.pool_load(Role.DECODE)
            >= self.scheduler.th.panic_ratio * self.scheduler.th.expand
            and self.scheduler.pool_load(Role.PREFILL) <= self.scheduler.th.shrink
        )
