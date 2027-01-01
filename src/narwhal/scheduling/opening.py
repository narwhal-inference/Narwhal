"""Initial prefill/decode engine split when a router starts without state handoff."""

from __future__ import annotations

import itertools
import logging
import math
from collections import Counter
from collections.abc import Sequence
from statistics import fmean
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from ..profiling.model import Profile
from ..types import Instance, Role
from .capacity import (
    REFERENCE_INPUT_TOKENS,
    REFERENCE_OUTPUT_TOKENS,
    profile_shape,
    profiles_homogeneous,
    reference_prompts,
)
from .prefill import batched_prefill_seconds

if TYPE_CHECKING:
    from .scheduler.placement import GlobalScheduler

log = logging.getLogger("narwhal.scheduler")

_MAX_EXACT_COMBINATIONS = 4096

__all__ = [
    "REFERENCE_INPUT_TOKENS",
    "REFERENCE_OUTPUT_TOKENS",
    "open_fleet",
    "open_split",
    "opening_target",
    "profiled_prefill",
    "reference_prompts",
]


def _served_rps(profiles: Sequence[Profile], tpot_s: float, prompt: int) -> list[float] | None:
    """Return reference throughput in requests/s for each prefill count, or None if unpriced."""
    # Match the prefill and decode capacity formulas used by DemandModel.
    if not all(
        p.covers_prefill(prompt) and p.covers_output(REFERENCE_OUTPUT_TOKENS) for p in profiles
    ):
        return None
    seconds = fmean(batched_prefill_seconds(p, prompt) for p in profiles)
    context = prompt + REFERENCE_OUTPUT_TOKENS / 2.0
    decode_rps = fmean(p.decode_rps(tpot_s, context, REFERENCE_OUTPUT_TOKENS) for p in profiles)
    if not (seconds > 0 and decode_rps > 0):
        return None
    engines = len(profiles)
    return [
        min(prefill / seconds, (engines - prefill) * decode_rps) for prefill in range(engines + 1)
    ]


def _prompt_rates(
    profiles: Sequence[Profile],
    tpot_s: float,
    prompts: Sequence[int],
    *,
    need_prefill: Sequence[bool] | None = None,
    need_decode: Sequence[bool] | None = None,
) -> list[tuple[list[float], list[float]]] | None:
    """Return `(prefill_rates, decode_rates)` per prompt for `profiles`, or None if unpriced."""
    req_p = need_prefill or (True,) * len(profiles)
    req_d = need_decode or (True,) * len(profiles)
    table: list[tuple[list[float], list[float]]] = []
    for prompt in prompts:
        for profile, want_p, want_d in zip(profiles, req_p, req_d, strict=True):
            if want_p and not profile.covers_prefill(prompt):
                return None
            if want_d and not profile.covers_output(REFERENCE_OUTPUT_TOKENS):
                return None
        context = prompt + REFERENCE_OUTPUT_TOKENS / 2.0
        prefills: list[float] = []
        decodes: list[float] = []
        for profile, want_p, want_d in zip(profiles, req_p, req_d, strict=True):
            seconds = batched_prefill_seconds(profile, prompt) if want_p else 0.0
            decode = profile.decode_rps(tpot_s, context, REFERENCE_OUTPUT_TOKENS) if want_d else 0.0
            if (want_p and not seconds > 0.0) or (want_d and not decode > 0.0):
                return None
            prefills.append(1.0 / seconds if seconds > 0.0 else 0.0)
            decodes.append(decode)
        table.append((prefills, decodes))
    return table


def _select_mixed_counts(
    fixed_prefill: Sequence[Profile],
    fixed_decode: Sequence[Profile],
    movable_decode: Sequence[Profile],
    tpot_s: float,
    *,
    low: int,
    high: int,
) -> tuple[dict[tuple[object, ...], int], int] | None:
    """Pick counts per profile shape to move from `movable_decode` into prefill."""
    all_profiles = (*fixed_prefill, *fixed_decode, *movable_decode)
    engines = len(all_profiles)
    if not all_profiles or low > high or high >= engines or low < 1:
        return None
    prefill_capable = (*fixed_prefill, *movable_decode)
    prompts = reference_prompts(prefill_capable or all_profiles)
    if prompts is None:
        return None
    need_p = (
        *((True,) * len(fixed_prefill)),
        *((False,) * len(fixed_decode)),
        *((True,) * len(movable_decode)),
    )
    need_d = (
        *((False,) * len(fixed_prefill)),
        *((True,) * len(fixed_decode)),
        *((True,) * len(movable_decode)),
    )
    rates = _prompt_rates(all_profiles, tpot_s, prompts, need_prefill=need_p, need_decode=need_d)
    if rates is None:
        return None

    base_p = len(fixed_prefill)
    base_d = len(fixed_decode)
    fixed_p_rates = [math.fsum(p_rates[:base_p]) for p_rates, _ in rates]
    fixed_d_rates = [math.fsum(d_rates[base_p : base_p + base_d]) for _, d_rates in rates]

    groups: list[tuple[tuple[object, ...], int, list[float], list[float]]] = []
    group_index: dict[tuple[object, ...], int] = {}
    for offset, profile in enumerate(movable_decode):
        idx = base_p + base_d + offset
        shape = profile_shape(profile)
        slot = group_index.get(shape)
        if slot is None:
            group_index[shape] = len(groups)
            groups.append(
                (
                    shape,
                    1,
                    [p_rates[idx] for p_rates, _ in rates],
                    [d_rates[idx] for _, d_rates in rates],
                )
            )
        else:
            s_key, count, p_vec, d_vec = groups[slot]
            groups[slot] = (s_key, count + 1, p_vec, d_vec)

    total_p_cap = [math.fsum(p_rates) for p_rates, _ in rates]
    total_d_cap = [math.fsum(d_rates) for _, d_rates in rates]
    min_add = max(0, low - base_p)
    max_add = min(len(movable_decode), high - base_p)
    if min_add > max_add:
        return None

    combos = 1
    for _, count, _, _ in groups:
        combos *= count + 1
        if combos > _MAX_EXACT_COMBINATIONS:
            break

    candidates: list[tuple[tuple[int, ...], int, list[float], float]] = []
    if combos <= _MAX_EXACT_COMBINATIONS:
        for counts in itertools.product(*(range(count + 1) for _, count, _, _ in groups)):
            added = sum(counts)
            if not (min_add <= added <= max_add):
                continue
            served: list[float] = []
            shares_cap: list[float] = []
            for p_idx in range(len(prompts)):
                p_sum = fixed_p_rates[p_idx] + math.fsum(
                    taken * p_vec[p_idx]
                    for taken, (_, _, p_vec, _) in zip(counts, groups, strict=True)
                )
                d_sum = fixed_d_rates[p_idx] + math.fsum(
                    (avail - taken) * d_vec[p_idx]
                    for taken, (_, avail, _, d_vec) in zip(counts, groups, strict=True)
                )
                served.append(min(p_sum, d_sum))
                p_share = p_sum / total_p_cap[p_idx] if total_p_cap[p_idx] > 0.0 else 0.5
                d_share = d_sum / total_d_cap[p_idx] if total_d_cap[p_idx] > 0.0 else 0.5
                shares_cap.append((p_share + (1.0 - d_share)) / 2.0)
            candidates.append((counts, base_p + added, served, fmean(shares_cap)))
    else:
        # Greedy capacity-aware fallback when there are too many distinct profiles to enumerate.
        current = [0] * len(groups)
        avail_counts = [count for _, count, _, _ in groups]

        def eval_counts(counts: Sequence[int]) -> tuple[list[float], float]:
            served_row: list[float] = []
            cap_row: list[float] = []
            for p_idx in range(len(prompts)):
                p_sum = fixed_p_rates[p_idx] + math.fsum(
                    taken * p_vec[p_idx]
                    for taken, (_, _, p_vec, _) in zip(counts, groups, strict=True)
                )
                d_sum = fixed_d_rates[p_idx] + math.fsum(
                    (avail - taken) * d_vec[p_idx]
                    for taken, (_, avail, _, d_vec) in zip(counts, groups, strict=True)
                )
                served_row.append(min(p_sum, d_sum))
                p_share = p_sum / total_p_cap[p_idx] if total_p_cap[p_idx] > 0.0 else 0.5
                d_share = d_sum / total_d_cap[p_idx] if total_d_cap[p_idx] > 0.0 else 0.5
                cap_row.append((p_share + (1.0 - d_share)) / 2.0)
            return served_row, fmean(cap_row)

        if min_add == 0:
            served0, cap0 = eval_counts(current)
            candidates.append((tuple(current), base_p, served0, cap0))
        for step in range(1, max_add + 1):
            step_options: list[tuple[tuple[int, ...], list[float], float]] = []
            for g_idx, avail in enumerate(avail_counts):
                if current[g_idx] >= avail:
                    continue
                nxt = list(current)
                nxt[g_idx] += 1
                served_row, cap_share = eval_counts(nxt)
                step_options.append((tuple(nxt), served_row, cap_share))
            if not step_options:
                break
            best_p = [max(opt[1][p_idx] for opt in step_options) for p_idx in range(len(prompts))]
            best_step = max(
                step_options,
                key=lambda opt: (
                    min(
                        opt[1][i] / best_p[i] if best_p[i] > 0.0 else 0.0
                        for i in range(len(prompts))
                    ),
                    fmean(
                        opt[1][i] / best_p[i] if best_p[i] > 0.0 else 0.0
                        for i in range(len(prompts))
                    ),
                    -abs(opt[2] - 0.5),
                ),
            )
            current = list(best_step[0])
            if step >= min_add:
                candidates.append((best_step[0], base_p + step, best_step[1], best_step[2]))

    if not candidates:
        return None
    best_per_prompt = [max(row[2][i] for row in candidates) for i in range(len(prompts))]
    if any(value <= 0.0 for value in best_per_prompt):
        return None
    best = max(
        candidates,
        key=lambda row: (
            min(row[2][i] / best_per_prompt[i] for i in range(len(prompts))),
            fmean(row[2][i] / best_per_prompt[i] for i in range(len(prompts))),
            -abs(row[3] - 0.5),
            -abs(2 * row[1] - engines),
        ),
    )
    chosen = {groups[idx][0]: taken for idx, taken in enumerate(best[0]) if taken > 0}
    return chosen, best[1]


def profiled_prefill(
    profiles: Sequence[Profile], tpot_s: float, *, low: int, high: int
) -> int | None:
    """Choose the prefill count in `[low, high]` that maximizes worst-case throughput share."""
    engines = len(profiles)
    if not profiles or low > high or high >= engines or low < 1:
        return None
    if not profiles_homogeneous(profiles):
        chosen = _select_mixed_counts((), (), profiles, tpot_s, low=low, high=high)
        return None if chosen is None else chosen[1]
    prompts = reference_prompts(profiles)
    if prompts is None:
        return None
    shares: dict[int, list[float]] = {prefill: [] for prefill in range(low, high + 1)}
    for prompt in prompts:
        served = _served_rps(profiles, tpot_s, prompt)
        if served is None:
            return None
        best = max(served[low : high + 1])
        for prefill in shares:
            shares[prefill].append(served[prefill] / best)
    return max(
        shares,
        key=lambda prefill: (
            min(shares[prefill]),
            fmean(shares[prefill]),
            -abs(2 * prefill - engines),
        ),
    )


def _opening_partitions(
    scheduler: GlobalScheduler,
) -> tuple[list[Instance], list[Instance], list[Instance]]:
    """Split tracked engines into `(prefill, fixed_decode, movable_decode)`."""
    live_decode = {
        inst.iid
        for inst in scheduler.live_instances(Role.DECODE)
        if inst.iid not in scheduler.pinned
    }
    prefill: list[Instance] = []
    fixed_decode: list[Instance] = []
    movable_decode: list[Instance] = []
    for inst in scheduler.monitor.instances.values():
        if inst.role is Role.PREFILL:
            prefill.append(inst)
        elif inst.iid in live_decode:
            movable_decode.append(inst)
        else:
            fixed_decode.append(inst)
    return prefill, fixed_decode, movable_decode


def _pick_donors_by_shape(
    scheduler: GlobalScheduler,
    movable_decode: Sequence[Instance],
    counts_by_shape: dict[tuple[object, ...], int],
) -> list[Instance]:
    """Select `counts_by_shape` donors from `movable_decode`, spreading prefill across hosts."""
    prefill = Counter(_host(inst) for inst in scheduler.monitor.pool(Role.PREFILL))
    remaining = list(movable_decode)
    needed = dict(counts_by_shape)
    chosen: list[Instance] = []
    while any(count > 0 for count in needed.values()):
        pool = [
            inst
            for inst in remaining
            if (profile := scheduler.profiles.get(inst.iid)) is not None
            and needed.get(profile_shape(profile), 0) > 0
        ]
        if not pool:
            break
        donor = min(pool, key=lambda inst: prefill[_host(inst)])
        profile = scheduler.profiles.get(donor.iid)
        if profile is None:
            remaining.remove(donor)
            continue
        needed[profile_shape(profile)] -= 1
        prefill[_host(donor)] += 1
        remaining.remove(donor)
        chosen.append(donor)
    return chosen


def _opening_plan(
    scheduler: GlobalScheduler, configured: int
) -> tuple[int, str, list[Instance] | None] | None:
    """Return `(prefill_count, source, donors)` for the opening split, or None to keep roles."""
    # The router counts unavailable engines in the split by their current role.
    instances = list(scheduler.monitor.instances.values())
    engines = len(instances)
    if engines < 2 or _donor(scheduler) is None:
        return None
    if any(profile.colocated_group for profile in scheduler.profiles.all_profiles()):
        return None
    profiles = [scheduler.profiles.get(inst.iid) for inst in instances]
    low = max(scheduler.min_prefill, len(scheduler.monitor.pool(Role.PREFILL)))
    high = engines - scheduler.min_decode
    if low > high:
        return None
    priced = [profile for profile in profiles if profile is not None]
    all_profiled = len(priced) == engines
    homogeneous = all_profiled and profiles_homogeneous(priced)
    if configured:
        target = min(max(configured, low), high)
        donors: list[Instance] | None = None
        if all_profiled and not homogeneous and target > len(scheduler.monitor.pool(Role.PREFILL)):
            prefill_insts, fixed_decode, movable_decode = _opening_partitions(scheduler)
            fixed_p = [p for i in prefill_insts if (p := scheduler.profiles.get(i.iid)) is not None]
            fixed_d = [p for i in fixed_decode if (p := scheduler.profiles.get(i.iid)) is not None]
            movable_d = [
                p for i in movable_decode if (p := scheduler.profiles.get(i.iid)) is not None
            ]
            selected = _select_mixed_counts(
                fixed_p, fixed_d, movable_d, scheduler.slo.tpot_s, low=target, high=target
            )
            if selected is not None:
                donors = _pick_donors_by_shape(scheduler, movable_decode, selected[0])
        return target, "configured", donors
    if not all_profiled:
        return None
    if homogeneous:
        found = profiled_prefill(priced, scheduler.slo.tpot_s, low=low, high=high)
        return None if found is None else (found, "profiles", None)
    prefill_insts, fixed_decode, movable_decode = _opening_partitions(scheduler)
    fixed_p = [p for i in prefill_insts if (p := scheduler.profiles.get(i.iid)) is not None]
    fixed_d = [p for i in fixed_decode if (p := scheduler.profiles.get(i.iid)) is not None]
    movable_d = [p for i in movable_decode if (p := scheduler.profiles.get(i.iid)) is not None]
    selected = _select_mixed_counts(
        fixed_p, fixed_d, movable_d, scheduler.slo.tpot_s, low=low, high=high
    )
    if selected is None:
        return None
    donors = _pick_donors_by_shape(scheduler, movable_decode, selected[0])
    return selected[1], "profiles", donors


def opening_target(scheduler: GlobalScheduler, configured: int) -> tuple[int, str] | None:
    """Return `(prefill_count, source)` for the opening split, or None to keep current roles."""
    planned = _opening_plan(scheduler, configured)
    return None if planned is None else (planned[0], planned[1])


def _host(inst: Instance) -> str:
    return inst.node or urlsplit(inst.url).hostname or inst.url


def _donor(scheduler: GlobalScheduler) -> Instance | None:
    """Select a live unpinned decode engine on the host with the fewest prefill engines."""
    prefill = Counter(_host(inst) for inst in scheduler.monitor.pool(Role.PREFILL))
    donors = [
        inst for inst in scheduler.live_instances(Role.DECODE) if inst.iid not in scheduler.pinned
    ]
    return min(donors, key=lambda inst: prefill[_host(inst)], default=None)


def open_split(
    scheduler: GlobalScheduler, prefill: int, *, donors: Sequence[Instance] | None = None
) -> int:
    """Switch live decode engines to prefill up to `prefill` and return the final prefill count."""
    if donors is None and prefill > len(scheduler.monitor.pool(Role.PREFILL)):
        planned = _opening_plan(scheduler, prefill)
        if planned is not None and planned[2] is not None:
            donors = planned[2]
    if donors is not None:
        for donor in donors:
            if len(scheduler.monitor.pool(Role.PREFILL)) >= prefill:
                break
            if scheduler.roles.flip(Role.PREFILL, "opening", candidate=donor) is None:
                break
        return len(scheduler.monitor.pool(Role.PREFILL))
    for _ in scheduler.monitor.instances:
        chosen = _donor(scheduler)
        if len(scheduler.monitor.pool(Role.PREFILL)) >= prefill or chosen is None:
            break
        if scheduler.roles.flip(Role.PREFILL, "opening", candidate=chosen) is None:
            break
    return len(scheduler.monitor.pool(Role.PREFILL))


def open_fleet(scheduler: GlobalScheduler, configured: int) -> None:
    """Apply the opening prefill/decode split from configuration or engine profiles."""
    planned = _opening_plan(scheduler, configured)
    if planned is None:
        log.info("opening split: keeping the current roles")
        return
    prefill, source, donors = planned
    reached = open_split(scheduler, prefill, donors=donors)
    log.info(
        "opening split: %d prefill engines from the %s, %d reached",
        prefill,
        "fleet file" if source == "configured" else "profiles",
        reached,
    )
