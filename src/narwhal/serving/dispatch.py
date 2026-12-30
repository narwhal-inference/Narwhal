"""Prefill and decode queue dispatch onto engines with free seats."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING

from ..runtime.standby import control_ready
from ..types import PRIORITIES, Instance, Phase, Request, Role
from .admission import AdmissionQueue
from .outcomes import RouterHeld
from .records import monitoring_degraded_reason
from .seats import decode_seats, prefill_seats

if TYPE_CHECKING:
    from .router.routing import NarwhalRouter


def placement_hold(router: NarwhalRouter, phase: Phase) -> str:
    """Return why the router holds placement in `phase`, or an empty string."""
    if router.lifecycle_blocked:
        return router.lifecycle_blocked
    if phase is Phase.PREFILL and (router.failover_blocked or not control_ready(router)):
        return (
            router.failover_blocked
            or monitoring_degraded_reason(router)
            or "standby: the primary router is serving"
        )
    return ""


class Dispatcher:
    """Per-phase admission queues that place requests onto engines with free seats."""

    def __init__(self, router: NarwhalRouter) -> None:
        self.router = router
        self.queues = {
            phase: AdmissionQueue[Instance](
                router.max_concurrent,
                router.cfg.request_timeout_s,
                clock=router._clock,
                capacities=dict.fromkeys(PRIORITIES, router.max_concurrent),
            )
            for phase in Phase
        }
        self._switch_wake = asyncio.Event()
        self._switch_waiting = False

    def notify(self) -> None:
        """Try to place queued prefill and decode requests."""
        self._wake_switches()
        for queue in self.queues.values():
            queue.notify()

    def wake_all(self) -> None:
        """Wake every queued prefill and decode request."""
        self._wake_switches()
        for queue in self.queues.values():
            queue.wake_all()

    def switch_wake(self) -> asyncio.Event:
        """Return an event signaled when engine availability, capacity, or holds change."""
        self._switch_waiting = True
        return self._switch_wake

    def _wake_switches(self) -> None:
        if self._switch_waiting:
            self._switch_wake.set()
            self._switch_wake = asyncio.Event()
            self._switch_waiting = False

    async def place(
        self,
        request: Request,
        *,
        deadline: float,
        claim: Callable[[Instance], None],
        exclude: Callable[[], set[str]] | None = None,
        wait_s: float | None = None,
        check: Callable[[], float | None] | None = None,
    ) -> Instance:
        """Wait for a free seat in the request's phase and schedule an engine."""
        router = self.router
        phase = request.phase
        role = Role.PREFILL if phase is Phase.PREFILL else Role.DECODE
        seats = prefill_seats if phase is Phase.PREFILL else decode_seats

        def reserve() -> Instance | None:
            if placement_hold(router, phase):
                return None
            live = router.scheduler.live_instances()
            base = exclude() if exclude is not None else set()
            # Exclude stale handoff paths before checking seats so requests wait for a fresh engine.
            base = (
                base
                | router.scheduler.stale_prefill_engines(request, base)
                | router.scheduler.stale_decode_engines(request, base)
            )
            full = {
                inst.iid
                for inst in router.scheduler.role_pool(role, live)
                if (limit := seats(router, inst.iid))
                and len(inst.prefill if phase is Phase.PREFILL else inst.decode) >= limit
            }
            unusable = base | router.scheduler.decode_exclusion(request, base | full)

            def seated(pool: list[Instance]) -> set[str]:
                return {
                    inst.iid
                    for inst in pool
                    if not (limit := seats(router, inst.iid))
                    or len(inst.prefill if phase is Phase.PREFILL else inst.decode) < limit
                } - unusable

            scheduler = router.scheduler
            if phase is Phase.PREFILL and scheduler.prefill_on_decode:
                # The scheduler compares decode lending against all prefill engines, even full ones.
                # If the chosen engine has no free seat, the request waits in the queue.
                scheduler.recheck_evidence(request, 0.0)
                pool = scheduler.prefill_pool(request, live)[0]
                candidates = seated(pool)
                if not candidates:
                    return None
                usable = {inst.iid for inst in pool} - unusable
                placed = scheduler.place(
                    request, exclude=set(router.monitor.instances) - usable, seated=candidates
                )
                if placed is None:
                    return None
                claim(placed)
                return placed
            if phase is not Phase.PREFILL:
                pool = scheduler.role_pool(role, live)
                candidates = seated(pool)
                if not candidates and request.priority == "P0" and router.preemptible_decodes:
                    eligible = {inst.iid for inst in pool} - unusable
                    with router.defer_capacity_notify():
                        if router.preempt_p2_decodes(1, engines=eligible, reason="p0_slot_wait"):
                            candidates = seated(pool)
                            if candidates:
                                excluded = set(router.monitor.instances) - candidates
                                inst = scheduler.schedule(request, exclude=excluded)
                                claim(inst)
                                return inst
            else:
                candidates = seated(scheduler.prefill_pool(request, live)[0])
            if not candidates:
                return None
            excluded = set(router.monitor.instances) - candidates
            inst = scheduler.schedule(request, exclude=excluded)
            claim(inst)
            return inst

        def recheck() -> float | None:
            hold = placement_hold(router, phase)
            if hold:
                raise RouterHeld(hold)
            return check() if check is not None else None

        router.monitor.waiting[request.rid] = request
        try:
            return await self.queues[phase].acquire(
                reserve,
                deadline=deadline,
                wait_s=wait_s,
                check=recheck,
                priority=request.priority,
            )
        finally:
            router.monitor.waiting.pop(request.rid, None)
