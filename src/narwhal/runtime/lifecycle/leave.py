"""Graceful drain and removal of engines leaving fleet membership."""

from __future__ import annotations

import math
import time
from typing import TYPE_CHECKING

import httpx

from ...engines.validation import can_consume, can_produce
from ...scheduling.scale_in import ScaleInPlan, select_scale_in_victim
from ...types import Role, RoleModel
from .. import state as handoff_state
from ..standby import controls_fleet
from .identity import capture_process_identities
from .records import DrainRecord, LifecycleError

if TYPE_CHECKING:
    from ...serving.router.routing import NarwhalRouter


TAKEN_OVER = frozenset({"drained", "deadline_exceeded", "blocked"})


def _held_alone(router: NarwhalRouter, iid: str) -> bool:
    """Return True when `iid` is the sole non-active engine and outside any wave."""
    records = router.lifecycle.records
    record = records.get(iid)
    others = [i for i, rec in records.items() if i != iid and rec.state != "active"]
    return record is not None and not record.wave_id and record.state in TAKEN_OVER and not others


def leave_refusal(router: NarwhalRouter, iid: str) -> str:
    """Return a refusal reason if `iid` cannot leave membership, or `""`."""
    cfg = router.cfg
    membership = router.membership
    if cfg.engine_restart_policy == "whole_wave":
        return "engine_restart_policy whole_wave changes engines only as one managed wave"
    if cfg.engine_contract is None or cfg.contract_missing():
        return "removing an engine requires a complete engine_contract"
    if iid not in membership:
        return f"unknown engine: {iid}"
    if membership.spec(iid).shared_device is not None:
        return "an engine in a shared-device group cannot leave"
    held = sorted(i for i, rec in router.lifecycle.records.items() if rec.state != "active")
    if held and not _held_alone(router, iid):
        return f"lifecycle action already active for {', '.join(held)}"
    if not router.scheduler.live_instances(exclude={iid}):
        return "the last schedulable engine cannot leave"
    floor = router.scheduler.min_prefill + router.scheduler.min_decode
    if len(membership) - 1 < floor:
        return (
            f"leaving would keep {len(membership) - 1} engine(s), fewer than "
            f"min_prefill + min_decode = {floor}"
        )
    surviving = [spec for spec in membership if spec.iid != iid]
    if sum(can_produce(spec) for spec in surviving) < router.scheduler.min_prefill:
        return (
            f"leaving would keep fewer than min_prefill = {router.scheduler.min_prefill} "
            "prefill-capable engine(s)"
        )
    if sum(can_consume(spec) for spec in surviving) < router.scheduler.min_decode:
        return (
            f"leaving would keep fewer than min_decode = {router.scheduler.min_decode} "
            "decode-capable engine(s)"
        )
    return ""


async def begin_leave(
    router: NarwhalRouter,
    iid: str,
    *,
    deadline_s: float,
    transport: httpx.AsyncBaseTransport | None = None,
) -> DrainRecord:
    """Start draining an engine for membership removal and return its drain record."""
    manager = router.lifecycle
    retry = (record := manager.records.get(iid)) is not None and record.leaving
    try:
        if not retry and (refusal := leave_refusal(router, iid)):
            raise LifecycleError(refusal)
        if retry and record is not None and record.state == "draining":
            pass
        elif _held_alone(router, iid):
            record = manager.records[iid]
            if record.state == "blocked":
                record.state = "draining"
                record.error = ""
                record.deadline_at = time.time() + deadline_s
        else:
            manager.begin([iid], wave=False, deadline_s=deadline_s)
    except LifecycleError:
        manager.membership_counts.leaves["refused"] += 1
        raise
    record = manager.records[iid]
    if not record.leaving:
        record.leaving = True
        manager._emit("leave_started", iid=iid, generation=router.membership.generation)
    if record.old_process_start is None:
        starts, failures = await capture_process_identities(
            router.cfg, [iid], specs=router.membership.by_id(), transport=transport
        )
        manager.bind_drain_identities([iid], starts, failures)
    manager.refresh()
    if controls_fleet(router):
        complete_leaves(router)
    return record


def complete_leaves(router: NarwhalRouter) -> list[str]:
    """Remove drained, idle leaving engines from membership and return their IDs."""
    if not controls_fleet(router):
        return []
    manager = router.lifecycle
    manager.refresh()
    monitor = router.monitor
    done = [
        iid
        for iid, record in sorted(manager.records.items())
        if record.leaving
        and record.state == "drained"
        and iid in router.membership
        and not monitor.instances[iid].prefill
        and not monitor.instances[iid].decode
        and not monitor.pending_handoffs(iid)
    ]
    for iid in done:
        process_start = manager.records[iid].old_process_start
        membership = router.membership.left(iid)
        router.apply_membership(membership)
        manager.membership_counts.leaves["left"] += 1
        manager._emit(
            "left",
            iid=iid,
            generation=membership.generation,
            process_start=process_start,
        )
    if done:
        handoff_state.persist(router)
        router.control_wakeup.set()
    return done


async def scale_in_engine(
    router: NarwhalRouter,
    *,
    deadline_s: float = 300.0,
    transport: httpx.AsyncBaseTransport | None = None,
    target_iid: str | None = None,
) -> tuple[ScaleInPlan | None, str]:
    """Select a victim (or target `target_iid`), run any replacement flip, and begin draining it."""
    if not math.isfinite(deadline_s) or deadline_s <= 0:
        router.lifecycle.membership_counts.leaves["refused"] += 1
        return None, "deadline_s must be positive"
    async with router.lifecycle.lock:
        if not controls_fleet(router):
            return None, "this router does not control the fleet"
        cfg = router.cfg
        if cfg.engine_restart_policy == "whole_wave":
            router.lifecycle.membership_counts.leaves["refused"] += 1
            return None, "engine_restart_policy whole_wave changes engines only as one managed wave"
        if cfg.engine_contract is None or cfg.contract_missing():
            router.lifecycle.membership_counts.leaves["refused"] += 1
            return None, "removing an engine requires a complete engine_contract"
        if target_iid is not None and target_iid not in router.membership:
            router.lifecycle.membership_counts.leaves["refused"] += 1
            return None, f"unknown engine: {target_iid}"
        held = sorted(iid for iid, rec in router.lifecycle.records.items() if rec.state != "active")
        if held:
            router.lifecycle.membership_counts.leaves["refused"] += 1
            return None, f"lifecycle action already active for {', '.join(held)}"
        excluded = {spec.iid for spec in router.membership if spec.shared_device is not None} | {
            iid
            for iid, rec in router.lifecycle.records.items()
            if rec.leaving or rec.state != "active"
        }
        live_ids = {inst.iid for inst in router.scheduler.live_instances()}
        plan = select_scale_in_victim(
            router.scheduler,
            excluded=excluded,
            eviction_cost=lambda iid: router.residency.unbacked_eviction_blocks(
                iid, surviving_peers=live_ids - {iid}
            ),
            target_iid=target_iid,
        )
        if plan is None:
            router.lifecycle.membership_counts.leaves["refused"] += 1
            floor = router.scheduler.min_prefill + router.scheduler.min_decode
            if len(router.membership) - 1 < floor:
                return (
                    None,
                    f"leaving would keep {len(router.membership) - 1} engine(s), fewer than "
                    f"min_prefill + min_decode = {floor}",
                )
            if target_iid is not None:
                return (
                    None,
                    f"engine {target_iid} cannot leave without breaching role floors or pins",
                )
            return None, "no eligible engine can leave without breaching role floors or pins"
        if refusal := leave_refusal(router, plan.victim_iid):
            router.lifecycle.membership_counts.leaves["refused"] += 1
            return None, refusal
        flipped_donor = None
        flipped_from_role: Role | None = None
        if plan.replacement_flip_iid is not None:
            target_role = plan.victim_role
            donor_role = Role.DECODE if target_role is Role.PREFILL else Role.PREFILL
            donor = router.monitor.instances.get(plan.replacement_flip_iid)
            if donor is None or donor.role is not donor_role:
                router.lifecycle.membership_counts.leaves["refused"] += 1
                return None, f"replacement donor {plan.replacement_flip_iid} is unavailable"
            if router.role_switch.model is RoleModel.ENGINE:
                if donor.prefill or donor.decode:
                    router.lifecycle.membership_counts.leaves["refused"] += 1
                    return (
                        None,
                        f"replacement donor {donor.iid} is busy for an engine-side role switch",
                    )
                error = await router.switch_role(donor.iid, target_role)
                if error is not None:
                    router.lifecycle.membership_counts.leaves["refused"] += 1
                    return None, f"replacement role switch of {donor.iid} failed: {error}"
                if not controls_fleet(router):
                    return None, "router control was fenced during scale-in"
                moved = router.scheduler.roles.flip(
                    target_role,
                    "scale_in_replacement",
                    candidate=donor,
                    bypass_cooldown=True,
                    bypass_dwell=True,
                    notify=False,
                )
                if moved is None:
                    await router.switch_role(donor.iid, donor_role)
                    router.lifecycle.membership_counts.leaves["refused"] += 1
                    return (
                        None,
                        f"replacement flip of {donor.iid} to {target_role.value} was blocked",
                    )
                flipped_donor = moved
                flipped_from_role = donor_role
            else:
                moved = router.scheduler.roles.flip(
                    target_role,
                    "scale_in_replacement",
                    candidate=donor,
                    bypass_cooldown=True,
                    bypass_dwell=True,
                )
                if moved is None:
                    router.lifecycle.membership_counts.leaves["refused"] += 1
                    return (
                        None,
                        f"replacement flip of {donor.iid} to {target_role.value} was blocked",
                    )
                flipped_donor = moved
                flipped_from_role = donor_role
        try:
            record = await begin_leave(
                router, plan.victim_iid, deadline_s=deadline_s, transport=transport
            )
        except LifecycleError as exc:
            if flipped_donor is not None and flipped_from_role is not None:
                if router.role_switch.model is RoleModel.ENGINE:
                    await router.switch_role(flipped_donor.iid, flipped_from_role)
                router.scheduler.roles.flip(
                    flipped_from_role,
                    "scale_in_rollback",
                    candidate=flipped_donor,
                    bypass_cooldown=True,
                    bypass_dwell=True,
                    notify=False,
                )
            return None, str(exc)
        handoff_state.persist(router)
        if not controls_fleet(router):
            return plan, "router control was fenced during scale-in"
        if record.state == "blocked":
            return plan, record.error
        return plan, ""
