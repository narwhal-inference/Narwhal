"""Target-agnostic engine rollout ordering and split-pair preservation checks."""

from __future__ import annotations

import dataclasses
from collections.abc import Collection, Mapping, Sequence

from ..config import EngineSpec
from ..engines.builds import NEXT
from ..engines.validation import validation_pairs
from ..types import Role

MIN_ROLL_ENGINES = 5


class RollGateError(RuntimeError):
    """Gate refusal or compatibility failure during a rolling engine upgrade."""


@dataclasses.dataclass(frozen=True)
class RollOrder:
    """Ordered engine IDs and target roles on the next build."""

    first_prefill: str | None
    first_decode: str | None
    later: tuple[str, ...]
    target_roles: Mapping[str, str]
    order: tuple[str, ...]


def steps_preserve_split_pair(
    later: Sequence[str],
    target_roles: Mapping[str, str],
    specs_by_id: Mapping[str, EngineSpec],
    live_roles: Mapping[str, str],
    initial_next_roles: Mapping[str, str],
    active_current: set[str],
) -> bool:
    """Return True when every Phase 2 step keeps a live same-build `(prefill, decode)` pair."""
    upgraded = dict(initial_next_roles)
    remaining = set(active_current)
    for iid in later:
        remaining.discard(iid)
        cur_roles = {live_roles.get(other) for other in remaining}
        cur_serves = {"prefill", "decode"} <= cur_roles
        joining_role = target_roles[iid]
        joining_spec = dataclasses.replace(specs_by_id[iid], role=Role(joining_role))
        if not cur_serves:
            next_roles = set(upgraded.values())
            if not ({"prefill", "decode"} <= next_roles):
                return False
            peers = [
                peer
                for peer, peer_role in upgraded.items()
                if validation_pairs(
                    [
                        dataclasses.replace(specs_by_id[peer], role=Role(peer_role)),
                        joining_spec,
                    ],
                    mesh=True,
                )
            ]
            for peer in peers:
                kept_roles = {role for other, role in upgraded.items() if other != peer}
                if not ({"prefill", "decode"} <= kept_roles):
                    return False
        upgraded[iid] = joining_role
    return True


def order_remaining_current(
    candidates: Sequence[str],
    specs_by_id: Mapping[str, EngineSpec],
    live_roles: Mapping[str, str],
    existing_next_roles: Mapping[str, str],
    *,
    absent_from_router: Collection[str] = (),
) -> tuple[tuple[str, ...], dict[str, str]]:
    """Order remaining current-build engine IDs and choose their target roles on `next`."""
    absent_set = set(absent_from_router)
    absent = [iid for iid in candidates if iid in absent_set]
    present = [iid for iid in candidates if iid not in absent_set]
    cur_prefills = [iid for iid in present if live_roles.get(iid) == "prefill"]
    cur_decodes = [iid for iid in present if live_roles.get(iid) == "decode"]
    keep_tail: list[str] = []
    if cur_prefills and cur_decodes:
        keep_tail = [cur_prefills[-1], cur_decodes[-1]]
    middle = [*absent, *[iid for iid in present if iid not in set(keep_tail)]]

    def can_produce(iid: str) -> bool:
        spec = specs_by_id[iid]
        return not spec.pin or spec.role is Role.PREFILL

    def can_consume(iid: str) -> bool:
        spec = specs_by_id[iid]
        return not spec.pin or spec.role is Role.DECODE

    next_prefills = sum(role == "prefill" for role in existing_next_roles.values())
    next_decodes = sum(role == "decode" for role in existing_next_roles.values())
    target_roles: dict[str, str] = {}
    for iid in middle:
        if specs_by_id[iid].pin:
            chosen = specs_by_id[iid].role.value
            target_roles[iid] = chosen
            if chosen == "prefill":
                next_prefills += 1
            else:
                next_decodes += 1
    for iid in middle:
        if specs_by_id[iid].pin:
            continue
        if next_decodes < 2 and can_consume(iid):
            chosen = "decode"
        elif next_prefills < 2 and can_produce(iid):
            chosen = "prefill"
        else:
            chosen = live_roles.get(iid, specs_by_id[iid].role.value)
        target_roles[iid] = chosen
        if chosen == "prefill":
            next_prefills += 1
        else:
            next_decodes += 1

    if sum(role == "decode" for role in existing_next_roles.values()) < 2:
        first_mid_decode = next(
            (iid for iid in middle if target_roles.get(iid) == "decode"),
            None,
        )
        if first_mid_decode is not None and middle[0] != first_mid_decode:
            reordered = [first_mid_decode, *[iid for iid in middle if iid != first_mid_decode]]
            candidate_targets = dict(target_roles)
            if len(keep_tail) == 2:
                kp, kd = keep_tail
                candidate_targets[kp] = "prefill" if can_produce(kp) else "decode"
                candidate_targets[kd] = "decode" if can_consume(kd) else "prefill"
            if steps_preserve_split_pair(
                (*reordered, *keep_tail),
                candidate_targets,
                specs_by_id,
                live_roles,
                existing_next_roles,
                set(present),
            ):
                middle = reordered

    if len(keep_tail) == 2:
        kp, kd = keep_tail
        target_roles[kp] = "prefill" if can_produce(kp) else "decode"
        target_roles[kd] = "decode" if can_consume(kd) else "prefill"
        order_a = (*middle, kp, kd)
        order_b = (*middle, kd, kp)
        active_present = set(present)
        if not steps_preserve_split_pair(
            order_a,
            target_roles,
            specs_by_id,
            live_roles,
            existing_next_roles,
            active_present,
        ) and steps_preserve_split_pair(
            order_b,
            target_roles,
            specs_by_id,
            live_roles,
            existing_next_roles,
            active_present,
        ):
            return order_b, target_roles
        return order_a, target_roles

    return (*middle, *keep_tail), target_roles


def plan_fresh_order(
    configured_order: Sequence[str],
    specs_by_id: Mapping[str, EngineSpec],
    live_roles: Mapping[str, str],
    *,
    absent_from_router: Collection[str] = (),
    command_name: str = "narwhal deploy roll",
) -> RollOrder:
    """Plan the initial pair and follow-up order for a fresh rolling engine upgrade."""
    if len(configured_order) < MIN_ROLL_ENGINES:
        raise RollGateError(
            f"{command_name} requires at least {MIN_ROLL_ENGINES} engines (at least 6 "
            "unpinned, or 5 role-pinned) so a prefill and decode pair stays live during peer "
            "calibration"
        )
    absent_set = set(absent_from_router)
    absent = [iid for iid in configured_order if iid in absent_set]
    present = [iid for iid in configured_order if iid not in absent_set]
    if len(absent) > 2:
        raise RollGateError(
            f"router membership ({', '.join(present)}) differs from the fleet file; "
            "run narwhal fleet reset first"
        )
    live_prefills = [iid for iid in present if live_roles.get(iid) == "prefill"]
    live_decodes = [iid for iid in present if live_roles.get(iid) == "decode"]
    if not live_prefills or not live_decodes:
        raise RollGateError(
            "the running fleet must have at least one prefill and one decode engine"
        )

    def can_produce(iid: str) -> bool:
        spec = specs_by_id[iid]
        return not spec.pin or spec.role is Role.PREFILL

    def can_consume(iid: str) -> bool:
        spec = specs_by_id[iid]
        return not spec.pin or spec.role is Role.DECODE

    if sum(can_produce(iid) for iid in configured_order) < 2:
        raise RollGateError(f"{command_name} requires at least two prefill-capable engines")
    if sum(can_consume(iid) for iid in configured_order) < 2:
        raise RollGateError(f"{command_name} requires at least two decode-capable engines")

    keep_prefill = live_prefills[-1]
    keep_decode = live_decodes[-1]
    remaining_present = [iid for iid in present if iid not in {keep_prefill, keep_decode}]

    first_prefill: str | None = None
    first_decode: str | None = None
    if len(absent) == 2:
        a0, a1 = absent
        if (
            can_produce(a0)
            and can_consume(a1)
            and (specs_by_id[a0].role is Role.PREFILL or not (can_produce(a1) and can_consume(a0)))
        ):
            first_prefill, first_decode = a0, a1
        elif can_produce(a1) and can_consume(a0):
            first_prefill, first_decode = a1, a0
        else:
            raise RollGateError(
                f"absent engines ({a0}, {a1}) cannot form a prefill and decode pair; "
                "run narwhal fleet reset first"
            )
    elif len(absent) == 1:
        only = absent[0]
        prefer_decode = specs_by_id[only].role is Role.DECODE
        if not prefer_decode and can_produce(only):
            first_prefill = only
            first_decode = next(
                (
                    iid
                    for iid in remaining_present
                    if live_roles.get(iid) == "decode" and can_consume(iid)
                ),
                next((iid for iid in remaining_present if can_consume(iid)), None),
            )
        if first_decode is None and can_consume(only):
            first_decode = only
            first_prefill = next(
                (
                    iid
                    for iid in remaining_present
                    if live_roles.get(iid) == "prefill" and can_produce(iid)
                ),
                next((iid for iid in remaining_present if can_produce(iid)), None),
            )
            if first_prefill is None:
                first_decode = None
        if first_prefill is None and can_produce(only):
            first_prefill = only
            first_decode = next((iid for iid in remaining_present if can_consume(iid)), None)
        if first_prefill is None or first_decode is None:
            raise RollGateError(
                f"absent engine {only} cannot pair with the remaining engines; "
                "run narwhal fleet reset first"
            )
    else:
        first_prefill = next(
            (
                iid
                for iid in remaining_present
                if live_roles.get(iid) == "prefill" and can_produce(iid)
            ),
            next((iid for iid in remaining_present if can_produce(iid)), None),
        )
        if first_prefill is None:
            raise RollGateError(f"{command_name} requires at least two prefill-capable engines")
        pool_after_prefill = [iid for iid in remaining_present if iid != first_prefill]
        first_decode = next(
            (
                iid
                for iid in pool_after_prefill
                if live_roles.get(iid) == "decode" and can_consume(iid)
            ),
            next((iid for iid in pool_after_prefill if can_consume(iid)), None),
        )
        if first_decode is None:
            raise RollGateError(f"{command_name} requires at least two decode-capable engines")

    after_pair = [iid for iid in configured_order if iid not in {first_prefill, first_decode}]
    initial_next = {first_prefill: "prefill", first_decode: "decode"}
    later, later_roles = order_remaining_current(
        after_pair,
        specs_by_id,
        live_roles,
        initial_next,
        absent_from_router=absent_set - {first_prefill, first_decode},
    )
    if not steps_preserve_split_pair(
        later,
        later_roles,
        specs_by_id,
        live_roles,
        initial_next,
        set(after_pair) - absent_set,
    ):
        raise RollGateError(
            f"{command_name} requires at least 6 unpinned engines (or 5 role-pinned engines) "
            "so a prefill and decode pair stays live during peer calibration"
        )
    target_roles = {**initial_next, **later_roles}
    order = (first_prefill, first_decode, *later)
    return RollOrder(
        first_prefill=first_prefill,
        first_decode=first_decode,
        later=later,
        target_roles=target_roles,
        order=order,
    )


def plan_resumed_order(
    configured_order: Sequence[str],
    specs_by_id: Mapping[str, EngineSpec],
    live_roles: Mapping[str, str],
    engine_builds_map: Mapping[str, str],
    *,
    absent_from_router: Collection[str] = (),
    command_name: str = "narwhal deploy roll",
) -> RollOrder:
    """Plan the remaining engine replacement order when resuming an accepted next build."""
    absent_set = set(absent_from_router)
    on_next = [
        iid
        for iid in configured_order
        if engine_builds_map.get(iid) == NEXT and iid not in absent_set
    ]
    next_roles = {live_roles.get(iid) for iid in on_next}
    if not ({"prefill", "decode"} <= next_roles):
        raise RollGateError(
            "the accepted next build does not have both a prefill and a decode engine in placement"
        )
    existing_next = {
        iid: (
            specs_by_id[iid].role.value
            if specs_by_id[iid].pin
            else live_roles.get(iid, specs_by_id[iid].role.value)
        )
        for iid in on_next
    }
    on_current = [iid for iid in configured_order if iid not in set(on_next)]
    later, later_roles = order_remaining_current(
        on_current,
        specs_by_id,
        live_roles,
        existing_next,
        absent_from_router=absent_set,
    )
    if not steps_preserve_split_pair(
        later,
        later_roles,
        specs_by_id,
        live_roles,
        existing_next,
        set(on_current) - absent_set,
    ):
        raise RollGateError(
            f"resuming {command_name} requires enough engines to keep a prefill and decode "
            "pair live during peer calibration"
        )
    target_roles = {**existing_next, **later_roles}
    return RollOrder(
        first_prefill=None,
        first_decode=None,
        later=later,
        target_roles=target_roles,
        order=(*on_next, *later),
    )
