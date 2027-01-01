"""Engine split scoring and prefill TTFT projections."""

from __future__ import annotations

import math
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, replace

from ..profiling.model import Profile, has_decode_model
from ..types import Instance, Phase, Request, Role
from .capacity import (
    decode_token_weights,
    decode_weights,
    prefill_weights,
    profiles_homogeneous,
)
from .demand import Demand, DemandModel, OutputEstimates, rounded
from .prefill import prefill_terms, queue_seconds, resident_prefill_seconds
from .scheduler.occupancy import DecodeOccupancy, decode_occupancy, decode_span

CACHE_RECHECK_S = 0.25


def queue_prefill(
    rows: Iterable[Request],
    profiles: Mapping[str, Profile],
    loads: dict[str, float],
    constants: dict[str, float],
    prompts: dict[str, int],
    corrections: Mapping[str, float] | None = None,
) -> list[tuple[float, float]]:
    """Assign waiting prefill requests to the engine that finishes each earliest."""
    return [
        (completion, added)
        for completion, added, _ in _queue_prefill_assigned(
            rows, profiles, loads, constants, prompts, corrections
        )
    ]


def _queue_prefill_assigned(
    rows: Iterable[Request],
    profiles: Mapping[str, Profile],
    loads: dict[str, float],
    constants: dict[str, float],
    prompts: dict[str, int],
    corrections: Mapping[str, float] | None = None,
) -> list[tuple[float, float, str]]:
    """Assign waiting prefill requests and return `(completion_s, added_s, iid)` per request."""
    queued: list[tuple[float, float, str]] = []
    for row in rows:
        choices = []
        for iid, profile in profiles.items():
            batched, constant = prefill_terms(profile, row)
            if prompts.get(iid, 0) > 0:
                batched += queue_seconds(profile, row)
            correction = 1.0 if corrections is None else corrections.get(iid, 1.0)
            batched, constant = batched * correction, constant * correction
            choices.append((loads[iid] + batched + constant, iid, batched, constant))
        completion, iid, batched, constant = min(choices)
        added = batched + max(0.0, constant - constants[iid])
        constants[iid] = max(constants[iid], constant)
        loads[iid] += added
        prompts[iid] = prompts.get(iid, 0) + 1
        queued.append((completion, added, iid))
    return queued


@dataclass(frozen=True)
class CandidateSplit:
    """Capacity-weighted profiles, weights, and loads for one candidate role split."""

    prefill: int
    donor: str | None
    prefill_profiles: tuple[Profile, ...]
    decode_profiles: tuple[Profile, ...]
    prefill_capacity: float
    decode_capacity: float
    decode_token_capacity: float
    decode_token_weights: tuple[float, ...]
    prefill_load: float | None = None
    decode_load: float | None = None
    demand_complete: bool = True
    decode_wait_ratio: float = 0.0


@dataclass(frozen=True)
class SplitScore:
    """Projected SLO ratios and decode capacity metrics for a prefill/decode split."""

    prefill: int
    decode: int
    ttft_ratio: float
    tpot_ratio: float
    objective: float
    decode_queue_ratio: float = 0.0
    decode_tokens_per_engine: float = 0.0
    decode_slo_capacity_tokens: float | None = None
    decode_kv_capacity_tokens: float | None = None
    decode_request_limit: int | None = None
    decode_requests_per_engine: float = 0.0
    pending_decode_requests: int = 0
    pending_decode_tokens: float = 0.0
    decode_profile_covered: bool = True
    decode_correction: float = 1.0
    donor: str | None = None
    prefill_capacity: float | None = None
    decode_capacity: float | None = None
    decode_kv_capacity_safe: bool = True


@dataclass(frozen=True)
class PrefillProjection:
    """Projected TTFT for a waiting request across the live prefill pool."""

    rid: str
    at: float
    projected_ttft_s: float
    ttft_slo_s: float
    resident_prefill_s: float
    queued_prefill_s: float
    waiting_prefill: int

    @property
    def ratio(self) -> float:
        """Projected TTFT as a fraction of the TTFT target."""
        return self.projected_ttft_s / self.ttft_slo_s

    @property
    def breached(self) -> bool:
        """True when projected TTFT exceeds the TTFT target."""
        return self.projected_ttft_s > self.ttft_slo_s

    def details(self) -> dict[str, object]:
        """Return TTFT projection fields for a controller decision record."""
        return {
            "trigger_rid": self.rid,
            "projected_ttft_s": rounded(self.projected_ttft_s),
            "ttft_slo_s": rounded(self.ttft_slo_s),
            "trigger_projected_ttft_ratio": rounded(self.ratio),
            "resident_prefill_s": rounded(self.resident_prefill_s),
            "queued_prefill_s": rounded(self.queued_prefill_s),
            "waiting_prefill": self.waiting_prefill,
        }


@dataclass(frozen=True)
class SplitSnapshot:
    """Fleet state and demand captured for scoring splits in one evaluation."""

    at: float
    demand: Demand
    current_prefill: int
    current_decode: int
    profiles: tuple[Profile, ...]
    profiles_complete: bool
    ttft_slo: float
    tpot_slo: float
    utilization: float
    prefill_pressure: float
    decode_pressure: float
    resident_prefill_s: float
    resident_decode_tokens: float
    resident_decode_requests: int
    pending_decode_tokens: float
    pending_decode_requests: int
    pending_decode_shapes: tuple[tuple[int, int], ...]
    decode_correction: float
    resident_profile_covered: bool
    queued_prefill_s: float = 0.0
    active_decode_instances: int = 0
    profile_options: tuple[tuple[int, tuple[Profile, ...]], ...] = ()
    demand_options: tuple[tuple[int, Demand], ...] = ()
    offered_outputs: tuple[int, ...] = ()
    decode_wait_ratios: tuple[tuple[int, float], ...] = ()
    candidates: tuple[CandidateSplit, ...] = ()
    current_candidate: CandidateSplit | None = None
    weighted_resident_prefill_s: float | None = None
    active_decode_token_capacity: float | None = None

    @property
    def prefill_recovery_ratio(self) -> float:
        """Prefill pressure ratio including queued prefill work."""
        if self.queued_prefill_s <= 0 or self.current_prefill <= 0:
            return self.prefill_pressure
        if (
            self.current_candidate is not None
            and self.weighted_resident_prefill_s is not None
            and self.current_candidate.prefill_capacity > 0.0
        ):
            return max(
                self.prefill_pressure,
                self.weighted_resident_prefill_s
                / (self.current_candidate.prefill_capacity * self.ttft_slo),
            )
        return max(
            self.prefill_pressure,
            self.resident_prefill_s / (self.current_prefill * self.ttft_slo),
        )

    def candidate_for(self, prefill: int, donor: str | None = None) -> CandidateSplit | None:
        """Return the `CandidateSplit` matching `(prefill, donor)`, or None."""
        if donor is None and prefill == self.current_prefill and self.current_candidate is not None:
            return self.current_candidate
        for cand in self.candidates:
            if cand.prefill == prefill and (donor is None or cand.donor == donor):
                return cand
        return None

    def score(
        self,
        prefill: int,
        demand: Demand | None = None,
        *,
        include_resident: bool = True,
        donor: str | None = None,
        min_decode_load: float | None = None,
    ) -> SplitScore:
        """Score the candidate split with `prefill` prefill engines and optional `donor`."""
        cand = self.candidate_for(prefill, donor)
        if cand is not None:
            return self._score_candidate(
                cand,
                demand=demand,
                include_resident=include_resident,
                min_decode_load=min_decode_load,
            )
        decode = self.current_prefill + self.current_decode - prefill
        priced = next(
            (row for candidate_prefill, row in self.demand_options if candidate_prefill == prefill),
            None,
        )
        if demand is None:
            demand = priced or self.demand
        elif priced is not None and prefill != self.current_prefill:
            demand = replace(
                demand,
                prefill_engines=priced.prefill_engines,
                decode_engines=max(priced.decode_engines, demand.decode_engines),
                complete=priced.complete and demand.complete,
            )
        if prefill <= 0 or decode <= 0:
            return SplitScore(prefill, decode, float("inf"), float("inf"), float("inf"))
        ttft_ratio = demand.prefill_engines / (prefill * self.utilization)
        if include_resident:
            ttft_ratio = max(
                ttft_ratio,
                self.prefill_pressure * self.current_prefill / prefill,
                self.resident_prefill_s / (prefill * self.ttft_slo),
            )
        tpot_ratio = demand.decode_engines / (decode * self.utilization)
        resident_engines = max(decode, self.active_decode_instances or self.current_decode)
        tokens = self.resident_decode_tokens / resident_engines
        requests = self.resident_decode_requests / resident_engines
        active_requests = 1.0 if 0 < requests < 1 else requests
        active_tokens = tokens / requests if 0 < requests < 1 else tokens
        profiles = next(
            (
                rows
                for candidate_prefill, rows in self.profile_options
                if candidate_prefill == prefill
            ),
            self.profiles,
        )
        decode_profiles = tuple(p for p in profiles if has_decode_model(p))
        correction = self.decode_correction
        pending_covered = bool(decode_profiles)
        if include_resident:
            for input_len, output_len in self.pending_decode_shapes:
                context = input_len + output_len / 2.0
                if not all(
                    p.decode_rps(
                        self.tpot_slo,
                        context,
                        output_len,
                        correction=correction,
                    )
                    and p.covers_decode(1, context)
                    for p in decode_profiles
                ):
                    pending_covered = False
        capacity = (
            math.fsum(
                p.max_tokens(self.tpot_slo / correction, active_requests) for p in decode_profiles
            )
            / len(decode_profiles)
            if decode_profiles
            else None
        )
        kv = [p.kv_capacity_tokens for p in decode_profiles]
        kv_capacity = (
            float(min(value for value in kv if value is not None))
            if kv and all(value is not None for value in kv)
            else None
        )
        request_limit = (
            min(p.decode_request_limit(tokens / requests) for p in decode_profiles)
            if requests > 0 and decode_profiles
            else None
        )
        covered = not include_resident or (
            bool(decode_profiles)
            and pending_covered
            and all(
                profile.covers_output(length)
                for profile in decode_profiles
                for length in self.offered_outputs
            )
            and all(p.covers_decode(active_requests, active_tokens) for p in decode_profiles)
        )
        if include_resident and prefill > self.current_prefill:
            covered = covered and self.resident_profile_covered
        if not covered:
            tpot_ratio = float("inf")
        decode_queue_ratio = (
            next((ratio for engines, ratio in self.decode_wait_ratios if engines == decode), 0.0)
            if include_resident
            else 0.0
        )
        if include_resident:
            tpot_ratio = max(
                tpot_ratio,
                self.decode_pressure * self.current_decode / decode,
            )
            if decode_profiles:
                interval = (
                    math.fsum(
                        p.token_interval(math.ceil(active_tokens), active_requests)
                        for p in decode_profiles
                    )
                    / len(decode_profiles)
                    * correction
                )
                floor = (
                    math.fsum(p.token_interval(0) for p in decode_profiles)
                    / len(decode_profiles)
                    * correction
                )
                modeled = (
                    interval / self.tpot_slo
                    if floor >= self.tpot_slo
                    else max(0.0, interval - floor) / (self.tpot_slo - floor)
                )
                tpot_ratio = max(tpot_ratio, modeled)
        kv_safe = kv_capacity is None or tokens <= kv_capacity
        return SplitScore(
            prefill=prefill,
            decode=decode,
            ttft_ratio=ttft_ratio,
            tpot_ratio=tpot_ratio,
            objective=max(ttft_ratio, tpot_ratio, decode_queue_ratio),
            decode_queue_ratio=decode_queue_ratio,
            decode_tokens_per_engine=tokens,
            decode_slo_capacity_tokens=(
                capacity if capacity is not None and math.isfinite(capacity) else None
            ),
            decode_kv_capacity_tokens=kv_capacity,
            decode_request_limit=request_limit,
            decode_requests_per_engine=requests,
            pending_decode_requests=self.pending_decode_requests,
            pending_decode_tokens=self.pending_decode_tokens,
            decode_profile_covered=covered,
            decode_correction=correction,
            decode_kv_capacity_safe=kv_safe,
        )

    def _score_candidate(
        self,
        cand: CandidateSplit,
        *,
        demand: Demand | None,
        include_resident: bool,
        min_decode_load: float | None,
    ) -> SplitScore:
        """Score a capacity-weighted `CandidateSplit`."""
        prefill = cand.prefill
        decode = self.current_prefill + self.current_decode - prefill
        if (
            prefill <= 0
            or decode <= 0
            or cand.prefill_capacity <= 0.0
            or cand.decode_capacity <= 0.0
        ):
            return SplitScore(
                prefill,
                decode,
                float("inf"),
                float("inf"),
                float("inf"),
                donor=cand.donor,
            )
        base_demand = self.demand if demand is None else demand
        current = self.current_candidate
        current_p_cap = (
            current.prefill_capacity if current is not None else float(self.current_prefill)
        )
        current_d_cap = (
            current.decode_capacity if current is not None else float(self.current_decode)
        )
        current_tok_cap = (
            current.decode_token_capacity if current is not None else float(self.current_decode)
        )

        if cand.prefill_load is not None:
            ttft_ratio = cand.prefill_load / self.utilization
        else:
            ttft_ratio = base_demand.prefill_engines / (cand.prefill_capacity * self.utilization)
        if include_resident:
            resident_work = (
                self.weighted_resident_prefill_s
                if self.weighted_resident_prefill_s is not None
                else self.resident_prefill_s
            )
            ttft_ratio = max(
                ttft_ratio,
                self.prefill_pressure * current_p_cap / cand.prefill_capacity,
                resident_work / (cand.prefill_capacity * self.ttft_slo),
            )

        if cand.decode_load is not None:
            decode_load = cand.decode_load
            if min_decode_load is not None:
                decode_load = max(decode_load, min_decode_load)
            elif demand is not None and demand.decode_engines > self.demand.decode_engines:
                if self.demand.decode_engines > 0.0:
                    decode_load = max(
                        decode_load,
                        decode_load * (demand.decode_engines / self.demand.decode_engines),
                    )
                else:
                    decode_load = max(decode_load, demand.decode_engines / cand.decode_capacity)
            tpot_ratio = decode_load / self.utilization
        else:
            tpot_ratio = base_demand.decode_engines / (cand.decode_capacity * self.utilization)

        decode_profiles = cand.decode_profiles
        tok_weights = cand.decode_token_weights
        resident_cap = max(
            cand.decode_token_capacity,
            self.active_decode_token_capacity or current_tok_cap,
        )
        per_tokens = [
            self.resident_decode_tokens * (w / resident_cap) if resident_cap > 0.0 else 0.0
            for w in tok_weights
        ]
        per_requests = [
            self.resident_decode_requests * (w / resident_cap) if resident_cap > 0.0 else 0.0
            for w in tok_weights
        ]
        mean_tokens = math.fsum(per_tokens) / len(decode_profiles) if decode_profiles else 0.0
        mean_requests = math.fsum(per_requests) / len(decode_profiles) if decode_profiles else 0.0
        active_pairs = [
            (
                1.0 if 0 < req_p < 1 else req_p,
                tok_p / req_p if 0 < req_p < 1 else tok_p,
            )
            for tok_p, req_p in zip(per_tokens, per_requests, strict=True)
        ]

        correction = self.decode_correction
        pending_covered = bool(decode_profiles)
        if include_resident:
            for input_len, output_len in self.pending_decode_shapes:
                context = input_len + output_len / 2.0
                if not any(
                    p.decode_rps(
                        self.tpot_slo,
                        context,
                        output_len,
                        correction=correction,
                    )
                    and p.covers_decode(1, context)
                    for p in decode_profiles
                ):
                    pending_covered = False

        capacity = (
            math.fsum(
                p.max_tokens(self.tpot_slo / correction, active_req)
                for p, (active_req, _) in zip(decode_profiles, active_pairs, strict=True)
            )
            / len(decode_profiles)
            if decode_profiles
            else None
        )
        kv = [p.kv_capacity_tokens for p in decode_profiles]
        kv_capacity = (
            float(min(value for value in kv if value is not None))
            if kv and all(value is not None for value in kv)
            else None
        )
        steady_tokens = [
            self.resident_decode_tokens * (w / cand.decode_token_capacity)
            if cand.decode_token_capacity > 0.0
            else (float("inf") if self.resident_decode_tokens > 0.0 else 0.0)
            for w in tok_weights
        ]
        kv_safe = all(
            p.kv_capacity_tokens is None or tok_p <= p.kv_capacity_tokens
            for p, tok_p in zip(decode_profiles, steady_tokens, strict=True)
        )
        mean_context = (
            self.resident_decode_tokens / self.resident_decode_requests
            if self.resident_decode_requests > 0
            else 0.0
        )
        request_limit = (
            min(p.decode_request_limit(mean_context) for p in decode_profiles)
            if mean_requests > 0 and decode_profiles
            else None
        )
        covered = not include_resident or (
            bool(decode_profiles)
            and pending_covered
            and all(
                profile.covers_output(length)
                for profile in decode_profiles
                for length in self.offered_outputs
            )
            and all(
                p.covers_decode(active_req, active_tok)
                for p, (active_req, active_tok) in zip(decode_profiles, active_pairs, strict=True)
            )
        )
        if include_resident and prefill > self.current_prefill:
            covered = covered and self.resident_profile_covered
        if not covered:
            tpot_ratio = float("inf")
        decode_queue_ratio = cand.decode_wait_ratio if include_resident else 0.0
        if include_resident:
            tpot_ratio = max(
                tpot_ratio,
                self.decode_pressure * current_d_cap / cand.decode_capacity,
            )
            if decode_profiles and cand.decode_token_capacity > 0.0:
                weighted_modeled = 0.0
                for p, w, (active_req, active_tok) in zip(
                    decode_profiles, tok_weights, active_pairs, strict=True
                ):
                    interval = p.token_interval(math.ceil(active_tok), active_req) * correction
                    floor = p.token_interval(0) * correction
                    modeled_p = (
                        interval / self.tpot_slo
                        if floor >= self.tpot_slo
                        else max(0.0, interval - floor) / (self.tpot_slo - floor)
                    )
                    weighted_modeled += w * modeled_p
                tpot_ratio = max(tpot_ratio, weighted_modeled / cand.decode_token_capacity)
        return SplitScore(
            prefill=prefill,
            decode=decode,
            ttft_ratio=ttft_ratio,
            tpot_ratio=tpot_ratio,
            objective=max(ttft_ratio, tpot_ratio, decode_queue_ratio),
            decode_queue_ratio=decode_queue_ratio,
            decode_tokens_per_engine=mean_tokens,
            decode_slo_capacity_tokens=(
                capacity if capacity is not None and math.isfinite(capacity) else None
            ),
            decode_kv_capacity_tokens=kv_capacity,
            decode_request_limit=request_limit,
            decode_requests_per_engine=mean_requests,
            pending_decode_requests=self.pending_decode_requests,
            pending_decode_tokens=self.pending_decode_tokens,
            decode_profile_covered=covered,
            decode_correction=correction,
            donor=cand.donor,
            prefill_capacity=cand.prefill_capacity,
            decode_capacity=cand.decode_capacity,
            decode_kv_capacity_safe=kv_safe,
        )


class SplitScorer:
    """Split snapshot builder and prefill TTFT projector."""

    def __init__(self, demand: DemandModel) -> None:
        self.demand = demand
        self.monitor = demand.monitor
        self.scheduler = demand.scheduler

    def recheck(self, waiting: Iterable[Request]) -> None:
        """Refresh prefix-cache evidence for waiting requests."""
        for row in waiting:
            self.scheduler.recheck_evidence(row, CACHE_RECHECK_S)

    def _occupancy_inputs(
        self, refused_s: float = 0.0, refused_span_s: float = 0.0
    ) -> tuple[DecodeOccupancy | None, tuple[tuple[float, float, int], ...], float]:
        queued = [r for inst in self.monitor.instances.values() for r in inst.prefill.values()]
        estimate = self.demand.output_estimator()
        occupancy = decode_occupancy(
            self.scheduler,
            round(sum(r.input_len for r in queued) / len(queued)) if queued else 0,
            expected_output=estimate,
        )
        refused = (
            self.scheduler.slot_refusals.busiest(refused_s, max(refused_s, refused_span_s))
            if refused_s > 0
            else []
        )
        last = max((first for first, _, _ in occupancy.queued), default=0.0) if occupancy else 0.0
        refused_spans = (
            tuple(
                decode_span(r, last, occupancy.step, estimate, handoff_s=occupancy.handoff_s)
                for r in refused
            )
            if occupancy is not None
            else ()
        )
        return occupancy, refused_spans, last

    def _wait_ratio_for_slots(
        self,
        occupancy: DecodeOccupancy | None,
        refused_spans: tuple[tuple[float, float, int], ...],
        last: float,
        *,
        base_ratio: float,
        slots: int,
    ) -> float:
        ratio = base_ratio
        if occupancy is not None:
            started, joined = occupancy.schedule(slots, refused_spans)
            ratio = max(
                [
                    ratio,
                    *((start - last) / self.scheduler.slo.ttft_s for start, _, _ in joined),
                    *(
                        (start - ready) / (deadline - ready)
                        for (ready, _, _), (start, _, _), deadline in zip(
                            occupancy.queued, started, occupancy.deadlines, strict=True
                        )
                        if start > ready and deadline > ready
                    ),
                ]
            )
        return ratio

    def decode_wait_ratios(
        self, decodes: Iterable[int], refused_s: float = 0.0, refused_span_s: float = 0.0
    ) -> tuple[tuple[int, float], ...]:
        """Project decode slot-wait ratios for each candidate decode engine count."""
        current = len(self.monitor.pool(Role.DECODE))
        handoff = self.scheduler.handoff_s() * current / self.scheduler.slo.ttft_s
        occupancy, refused_spans, last = self._occupancy_inputs(refused_s, refused_span_s)
        rows = []
        for decode in decodes:
            base = handoff / decode if decode > 0 else 0.0
            slots = (
                occupancy.slots * decode // len(occupancy.engines) if occupancy is not None else 0
            )
            rows.append(
                (
                    decode,
                    self._wait_ratio_for_slots(
                        occupancy, refused_spans, last, base_ratio=base, slots=slots
                    ),
                )
            )
        return tuple(rows)

    def project_prefill(
        self,
        now: float,
        request: Request | None = None,
        *,
        additional_prefill: tuple[Instance, ...] = (),
    ) -> PrefillProjection | None:
        """Project TTFT on the prefill pool for `request` or the worst waiting request."""
        pool = [*self.scheduler.live_instances(Role.PREFILL), *additional_prefill]
        if not pool:
            return None
        profiles: dict[str, Profile] = {}
        for inst in pool:
            profile = self.scheduler.profiles.get(inst.iid)
            if profile is None:
                return None
            profiles[inst.iid] = profile

        waiting = [
            row
            for row in self.monitor.waiting.values()
            if row.phase is Phase.PREFILL and row.priority != "P2"
        ]
        if request is not None and request.priority != "P2":
            queued = self.monitor.waiting.get(request.rid)
            if queued is None or queued.phase is not Phase.PREFILL:
                waiting.append(request)
        self.recheck(waiting)
        if not waiting:
            return None
        waiting.sort(key=lambda row: row.arrived_at if row.arrived_at is not None else now)

        health = self.scheduler.health
        probation = health.probation_set() if health is not None else set()
        loads: dict[str, float] = {}
        constants: dict[str, float] = {}
        prompts: dict[str, int] = {}
        resident_prefill = 0.0
        corrections = {inst.iid: self.monitor.prefill_correction(inst.iid) for inst in pool}
        for inst in pool:
            profile = profiles[inst.iid]
            correction = corrections[inst.iid]
            resident = resident_prefill_seconds(profile, inst) * correction
            penalty = health.penalty_s if health is not None and inst.iid in probation else 0.0
            loads[inst.iid] = resident + penalty
            prompts[inst.iid] = len(inst.prefill)
            constants[inst.iid] = correction * max(
                (prefill_terms(profile, r)[1] for r in inst.prefill.values()), default=0.0
            )
            resident_prefill += resident

        focus = request.rid if request is not None else None
        projected: list[tuple[float, Request]] = []
        queued_prefill = 0.0
        for row, (completion, added) in zip(
            waiting,
            queue_prefill(waiting, profiles, loads, constants, prompts, corrections),
            strict=True,
        ):
            queued_prefill += added
            elapsed = max(0.0, now - (row.arrived_at if row.arrived_at is not None else now))
            projected.append((elapsed + completion, row))

        if focus is not None:
            selected = next((entry for entry in projected if entry[1].rid == focus), None)
            if selected is None:
                return None
        else:
            selected = max(projected, key=lambda entry: (entry[0], entry[1].rid))
        ttft_s, row = selected
        return PrefillProjection(
            rid=row.rid,
            at=now,
            projected_ttft_s=ttft_s,
            ttft_slo_s=self.scheduler.slo.ttft_s,
            resident_prefill_s=resident_prefill,
            queued_prefill_s=queued_prefill,
            waiting_prefill=len(waiting),
        )

    def _build_mixed_candidates(
        self,
        now: float,
        instances: tuple[Instance, ...],
        profiles: tuple[Profile, ...],
        *,
        current_prefill: int,
        estimates: OutputEstimates,
        correction: float,
        window_s: float | None,
        step_s: float | None,
        resident_s: float | None,
        prefills: Collection[int] | None,
        refused_span_s: float,
    ) -> tuple[CandidateSplit, tuple[CandidateSplit, ...], dict[str, float], float]:
        """Build current and adjacent `CandidateSplit` records for a mixed-capacity fleet."""
        by_id = {profile.iid: profile for profile in profiles}
        p_weights = prefill_weights(profiles)
        d_weights = decode_weights(profiles, self.scheduler.slo.tpot_s, correction=correction)
        tok_weights = decode_token_weights(
            profiles, self.scheduler.slo.tpot_s, correction=correction
        )
        base_roles = {inst.iid: inst.role for inst in instances}
        current_d_cap = math.fsum(
            d_weights.get(inst.iid, 1.0) for inst in instances if inst.role is Role.DECODE
        )
        active_tok_cap = math.fsum(
            tok_weights.get(inst.iid, 1.0) for inst in instances if inst.decode
        )
        handoff_base = self.scheduler.handoff_s() * current_d_cap / self.scheduler.slo.ttft_s
        occupancy, refused_spans, last = self._occupancy_inputs(step_s or 0.0, refused_span_s)
        resident = (
            self.demand.resident_demand(now, window_s if resident_s is None else resident_s)
            if window_s is not None
            else 0.0
        )

        def make_candidate(
            prefill_count: int, donor_iid: str | None, roles_map: Mapping[str, Role]
        ) -> CandidateSplit:
            p_rows = tuple(by_id[iid] for iid, r in roles_map.items() if r is Role.PREFILL)
            d_rows = tuple(by_id[iid] for iid, r in roles_map.items() if r is Role.DECODE)
            p_cap = math.fsum(p_weights.get(p.iid, 1.0) for p in p_rows)
            d_cap = math.fsum(d_weights.get(p.iid, 1.0) for p in d_rows)
            d_tok_weights = tuple(tok_weights.get(p.iid, 1.0) for p in d_rows)
            d_tok_cap = math.fsum(d_tok_weights)
            p_load: float | None = None
            d_load: float | None = None
            complete = True
            if window_s is not None and step_s is not None:
                p_load, exp_d_load, complete = self.demand.price_pool_loads(
                    now,
                    window_s=window_s,
                    step_s=step_s,
                    prefill_profiles=p_rows,
                    decode_profiles=d_rows,
                    estimates=estimates,
                    correction=correction,
                )
                res_load = resident / d_tok_cap if d_tok_cap > 0.0 else 0.0
                d_load = max(res_load, exp_d_load)
            base_wait = handoff_base / d_cap if d_cap > 0.0 else 0.0
            if occupancy is not None:
                if d_rows and all(p.decode_max_requests is not None for p in d_rows):
                    slots = sum(
                        p.decode_max_requests for p in d_rows if p.decode_max_requests is not None
                    )
                else:
                    slots = occupancy.slots * len(d_rows) // len(occupancy.engines)
            else:
                slots = 0
            wait_ratio = self._wait_ratio_for_slots(
                occupancy, refused_spans, last, base_ratio=base_wait, slots=slots
            )
            return CandidateSplit(
                prefill=prefill_count,
                donor=donor_iid,
                prefill_profiles=p_rows,
                decode_profiles=d_rows,
                prefill_capacity=p_cap,
                decode_capacity=d_cap,
                decode_token_capacity=d_tok_cap,
                decode_token_weights=d_tok_weights,
                prefill_load=p_load,
                decode_load=d_load,
                demand_complete=complete,
                decode_wait_ratio=wait_ratio,
            )

        current_cand = make_candidate(current_prefill, None, base_roles)
        adjacent_cands: list[CandidateSplit] = []
        for target_prefill in (current_prefill - 1, current_prefill + 1):
            if not (0 < target_prefill < len(instances)):
                continue
            if prefills is not None and target_prefill not in prefills:
                continue
            target = Role.PREFILL if target_prefill > current_prefill else Role.DECODE
            donors = self.scheduler.roles.candidate_donors(target)
            if not donors:
                continue
            for donor in donors:
                roles_map = dict(base_roles)
                roles_map[donor.iid] = target
                adjacent_cands.append(make_candidate(target_prefill, donor.iid, roles_map))
        return current_cand, tuple(adjacent_cands), p_weights, active_tok_cap

    def capture(
        self,
        now: float,
        demand: Demand,
        *,
        utilization: float,
        observed_load: tuple[float, float],
        estimates: OutputEstimates | None = None,
        correction: float | None = None,
        window_s: float | None = None,
        step_s: float | None = None,
        resident_s: float | None = None,
        prefills: Collection[int] | None = None,
        refused_span_s: float = 0.0,
    ) -> SplitSnapshot:
        """Capture live fleet state and demand into a `SplitSnapshot`."""
        instances = tuple(self.scheduler.live_instances())
        profiles = tuple(
            profile
            for inst in instances
            if (profile := self.scheduler.profiles.get(inst.iid)) is not None
        )
        profiles_complete = len(profiles) == len(instances)
        colocated = any(profile.colocated_group for profile in profiles)
        mixed = profiles_complete and not colocated and not profiles_homogeneous(profiles)
        p_weights = prefill_weights(profiles) if mixed else {}

        prefill_profiles = {
            inst.iid: profile
            for inst in instances
            if inst.role is Role.PREFILL
            and (profile := self.scheduler.profiles.get(inst.iid)) is not None
        }
        waiting = tuple(self.monitor.waiting.values())
        resident_prefill = 0.0
        weighted_resident_prefill = 0.0
        resident_covered = True
        seat_waiting = self.monitor.seat_waiting()
        seated_requests, seated_tokens = 0, 0
        constants: dict[str, float] = {}
        loads: dict[str, float] = {}
        prompts: dict[str, int] = {}
        health = self.scheduler.health
        probation = health.probation_set() if health is not None else set()
        for inst in instances:
            profile = self.scheduler.profiles.get(inst.iid)
            running = self.monitor.running_prefill_seconds(inst.iid, seat_waiting)
            resident_prefill += running
            if mixed:
                weighted_resident_prefill += running * p_weights.get(inst.iid, 1.0)
            penalty = health.penalty_s if health is not None and inst.iid in probation else 0.0
            loads[inst.iid] = running + penalty
            prompts[inst.iid] = sum(1 for r in inst.prefill.values() if r.rid not in seat_waiting)
            if profile is not None:
                constants[inst.iid] = self.monitor.prefill_correction(inst.iid) * max(
                    (
                        prefill_terms(profile, r)[1]
                        for r in inst.prefill.values()
                        if r.rid not in seat_waiting
                    ),
                    default=0.0,
                )
            if inst.decode:
                seated = self.monitor.seat_legs(inst.iid)[0]
                tokens = sum(leg.length for leg in seated)
                seated_requests += len(seated)
                seated_tokens += tokens
                resident_covered = (
                    resident_covered
                    and profile is not None
                    and profile.covers_decode(len(seated), tokens)
                )
        queued_prefill = 0.0
        if prefill_profiles:
            arrivals = sorted(
                (r for r in waiting if r.phase is Phase.PREFILL),
                key=lambda r: r.arrived_at if r.arrived_at is not None else now,
            )
            corrections = {iid: self.monitor.prefill_correction(iid) for iid in prefill_profiles}
            queue = _queue_prefill_assigned(
                arrivals, prefill_profiles, loads, constants, prompts, corrections
            )
            queued_prefill = math.fsum(added for _, added, _ in queue)
            resident_prefill += queued_prefill
            if mixed:
                weighted_resident_prefill += math.fsum(
                    added * p_weights.get(iid, 1.0) for _, added, iid in queue
                )
        pending = [r for inst in instances for r in inst.prefill.values()] + list(waiting)
        estimates = self.demand._output_estimates() if estimates is None else estimates
        pending_shapes = tuple(
            (r.input_len, self.demand._expected_output(r.input_len, r.wanted_len, estimates))
            for r in pending
        )
        current_prefill = sum(inst.role is Role.PREFILL for inst in instances)
        eff_correction = self.demand._decode_correction() if correction is None else correction

        current_cand: CandidateSplit | None = None
        mixed_cands: tuple[CandidateSplit, ...] = ()
        active_tok_cap: float | None = None
        profile_options: tuple[tuple[int, tuple[Profile, ...]], ...] = ()
        demand_options: tuple[tuple[int, Demand], ...] = ()
        wait_ratios: tuple[tuple[int, float], ...] = ()

        if mixed:
            current_cand, mixed_cands, _, active_tok_cap = self._build_mixed_candidates(
                now,
                instances,
                profiles,
                current_prefill=current_prefill,
                estimates=estimates,
                correction=eff_correction,
                window_s=window_s,
                step_s=step_s,
                resident_s=resident_s,
                prefills=prefills,
                refused_span_s=refused_span_s,
            )
        else:
            profile_options_list: list[tuple[int, tuple[Profile, ...]]] = []
            prefill_iids: dict[int, set[str]] = {}
            for prefill in range(1, len(instances)):
                if prefills is not None and prefill not in prefills:
                    continue
                roles = {inst.iid: inst.role for inst in instances}
                rows: tuple[Profile, ...]
                if abs(prefill - current_prefill) > 1:
                    rows = ()
                else:
                    if prefill != current_prefill:
                        target = Role.PREFILL if prefill > current_prefill else Role.DECODE
                        donor, _ = self.scheduler.roles.planned_donor(target)
                        if donor is not None:
                            roles[donor.iid] = target
                    rows = self.scheduler.profiles.profiles_for_split(
                        roles, prefill, len(instances) - prefill, roles
                    )
                profile_options_list.append((prefill, rows))
                prefill_iids[prefill] = {iid for iid, role in roles.items() if role is Role.PREFILL}
            profile_options = tuple(profile_options_list)
            demand_options = (
                tuple(
                    (
                        prefill,
                        self.demand.price_profiles(
                            now,
                            window_s=window_s,
                            step_s=step_s,
                            profiles=rows,
                            estimates=estimates,
                            correction=correction,
                            prefill_iids=prefill_iids[prefill],
                            resident_s=resident_s,
                        ),
                    )
                    for prefill, rows in profile_options
                )
                if window_s is not None and step_s is not None
                else ()
            )
            wait_ratios = self.decode_wait_ratios(
                (len(instances) - prefill for prefill, _ in profile_options),
                refused_s=step_s or 0.0,
                refused_span_s=refused_span_s,
            )

        return SplitSnapshot(
            at=now,
            demand=demand,
            current_prefill=current_prefill,
            current_decode=sum(inst.role is Role.DECODE for inst in instances),
            profiles=profiles,
            profiles_complete=profiles_complete,
            ttft_slo=self.scheduler.slo.ttft_s,
            tpot_slo=self.scheduler.slo.tpot_s,
            utilization=utilization,
            prefill_pressure=observed_load[0],
            decode_pressure=observed_load[1],
            resident_prefill_s=resident_prefill,
            resident_decode_tokens=seated_tokens,
            resident_decode_requests=seated_requests,
            decode_wait_ratios=wait_ratios,
            pending_decode_tokens=math.fsum(
                input_len + output / 2.0 for input_len, output in pending_shapes
            ),
            pending_decode_requests=len(pending),
            pending_decode_shapes=pending_shapes,
            decode_correction=eff_correction,
            resident_profile_covered=resident_covered,
            queued_prefill_s=queued_prefill,
            active_decode_instances=sum(bool(inst.decode) for inst in instances),
            profile_options=profile_options,
            demand_options=demand_options,
            offered_outputs=tuple(
                (
                    row.value[1]
                    if row.overflow
                    else self.demand._expected_output(row.value[0], row.value[1], estimates)
                )
                for row in self.demand.expected_decode.rows(
                    now - (window_s if window_s is not None else 0.0)
                )
                if row.value[1] > 0
            ),
            candidates=mixed_cands,
            current_candidate=current_cand,
            weighted_resident_prefill_s=weighted_resident_prefill if mixed else None,
            active_decode_token_capacity=active_tok_cap,
        )

    def score_join(
        self,
        now: float,
        *,
        profile: Profile | None,
        utilization: float,
        observed_load: tuple[float, float],
        window_s: float,
        step_s: float,
        horizon_s: float | None = None,
        estimates: OutputEstimates | None = None,
        correction: float | None = None,
        refused_span_s: float = 0.0,
    ) -> dict[Role, SplitScore]:
        """Score adding one engine with `profile` to prefill versus decode."""
        instances = tuple(self.scheduler.live_instances())
        current_prefill = sum(inst.role is Role.PREFILL for inst in instances)
        current_decode = sum(inst.role is Role.DECODE for inst in instances)
        estimates = self.demand._output_estimates() if estimates is None else estimates
        eff_correction = self.demand._decode_correction() if correction is None else correction
        live_profiles = tuple(
            row for inst in instances if (row := self.scheduler.profiles.get(inst.iid)) is not None
        )
        all_profiles = (*live_profiles, profile) if profile is not None else live_profiles
        profiles_complete = profile is not None and len(live_profiles) == len(instances)
        colocated = any(row.colocated_group for row in all_profiles)
        mixed = profiles_complete and not colocated and not profiles_homogeneous(all_profiles)

        demand = self.demand.price_profiles(
            now,
            window_s=window_s,
            step_s=step_s,
            profiles=live_profiles,
            horizon_s=horizon_s,
            estimates=estimates,
            correction=eff_correction,
            prefill_iids={inst.iid for inst in instances if inst.role is Role.PREFILL},
            resident_s=horizon_s,
        )
        snapshot = self.capture(
            now,
            demand,
            utilization=utilization,
            observed_load=observed_load,
            estimates=estimates,
            correction=eff_correction,
            window_s=window_s,
            step_s=step_s,
            resident_s=horizon_s,
            prefills=(),
            refused_span_s=refused_span_s,
        )
        occupancy, refused_spans, last = self._occupancy_inputs(step_s, refused_span_s)
        tpot_slo = self.scheduler.slo.tpot_s
        ttft_slo = self.scheduler.slo.ttft_s
        scores: dict[Role, SplitScore] = {}

        if mixed and profile is not None:
            p_weights = prefill_weights(all_profiles)
            d_weights = decode_weights(all_profiles, tpot_slo, correction=eff_correction)
            tok_weights = decode_token_weights(all_profiles, tpot_slo, correction=eff_correction)
            current_p_cap = math.fsum(
                p_weights.get(inst.iid, 1.0) for inst in instances if inst.role is Role.PREFILL
            )
            current_d_cap = math.fsum(
                d_weights.get(inst.iid, 1.0) for inst in instances if inst.role is Role.DECODE
            )
            active_tok_cap = math.fsum(
                tok_weights.get(inst.iid, 1.0) for inst in instances if inst.decode
            )
            handoff_base = self.scheduler.handoff_s() * current_d_cap / ttft_slo
            resident_window = horizon_s if horizon_s is not None else window_s
            resident_load = self.demand.resident_demand(now, resident_window)
            live_p = tuple(
                row
                for inst in instances
                if inst.role is Role.PREFILL
                and (row := self.scheduler.profiles.get(inst.iid)) is not None
            )
            live_d = tuple(
                row
                for inst in instances
                if inst.role is Role.DECODE
                and (row := self.scheduler.profiles.get(inst.iid)) is not None
            )
            for target_role in (Role.PREFILL, Role.DECODE):
                new_p = current_prefill + (1 if target_role is Role.PREFILL else 0)
                new_d = current_decode + (1 if target_role is Role.DECODE else 0)
                if new_p <= 0 or new_d <= 0:
                    scores[target_role] = SplitScore(
                        new_p, new_d, float("inf"), float("inf"), float("inf")
                    )
                    continue
                p_rows = (*live_p, profile) if target_role is Role.PREFILL else live_p
                d_rows = (*live_d, profile) if target_role is Role.DECODE else live_d
                p_cap = math.fsum(p_weights.get(row.iid, 1.0) for row in p_rows)
                d_cap = math.fsum(d_weights.get(row.iid, 1.0) for row in d_rows)
                d_tok_w = tuple(tok_weights.get(row.iid, 1.0) for row in d_rows)
                d_tok_cap = math.fsum(d_tok_w)
                p_load, exp_d_load, _ = self.demand.price_pool_loads(
                    now,
                    window_s=window_s,
                    step_s=step_s,
                    prefill_profiles=p_rows,
                    decode_profiles=d_rows,
                    horizon_s=horizon_s,
                    estimates=estimates,
                    correction=eff_correction,
                )
                d_load = max(resident_load / d_tok_cap if d_tok_cap > 0.0 else 0.0, exp_d_load)
                resident_work = (
                    snapshot.weighted_resident_prefill_s
                    if snapshot.weighted_resident_prefill_s is not None
                    else snapshot.resident_prefill_s
                )
                ttft_ratio = max(
                    p_load / utilization,
                    observed_load[0] * current_p_cap / p_cap if p_cap > 0.0 else float("inf"),
                    resident_work / (p_cap * ttft_slo) if p_cap > 0.0 else float("inf"),
                )
                tpot_ratio = max(
                    d_load / utilization,
                    observed_load[1] * current_d_cap / d_cap if d_cap > 0.0 else float("inf"),
                )
                resident_cap = max(d_tok_cap, active_tok_cap or d_tok_cap)
                per_tokens = [
                    snapshot.resident_decode_tokens * (w / resident_cap)
                    if resident_cap > 0.0
                    else 0.0
                    for w in d_tok_w
                ]
                per_requests = [
                    snapshot.resident_decode_requests * (w / resident_cap)
                    if resident_cap > 0.0
                    else 0.0
                    for w in d_tok_w
                ]
                active_pairs = [
                    (1.0 if 0 < rq < 1 else rq, tk / rq if 0 < rq < 1 else tk)
                    for tk, rq in zip(per_tokens, per_requests, strict=True)
                ]
                covered = bool(d_rows) and all(
                    row.covers_decode(active_rq, active_tk)
                    for row, (active_rq, active_tk) in zip(d_rows, active_pairs, strict=True)
                )
                if not covered:
                    tpot_ratio = float("inf")
                elif d_rows and d_tok_cap > 0.0:
                    weighted_modeled = 0.0
                    for row, w, (active_rq, active_tk) in zip(
                        d_rows, d_tok_w, active_pairs, strict=True
                    ):
                        interval = (
                            row.token_interval(math.ceil(active_tk), active_rq) * eff_correction
                        )
                        floor = row.token_interval(0) * eff_correction
                        modeled_row = (
                            interval / tpot_slo
                            if floor >= tpot_slo
                            else max(0.0, interval - floor) / (tpot_slo - floor)
                        )
                        weighted_modeled += w * modeled_row
                    tpot_ratio = max(tpot_ratio, weighted_modeled / d_tok_cap)
                base_wait = handoff_base / d_cap if d_cap > 0.0 else 0.0
                if occupancy is not None:
                    if d_rows and all(row.decode_max_requests is not None for row in d_rows):
                        slots = sum(
                            row.decode_max_requests
                            for row in d_rows
                            if row.decode_max_requests is not None
                        )
                    elif occupancy.engines:
                        slots = occupancy.slots * len(d_rows) // len(occupancy.engines)
                    else:
                        slots = 0
                else:
                    slots = 0
                wait_ratio = self._wait_ratio_for_slots(
                    occupancy, refused_spans, last, base_ratio=base_wait, slots=slots
                )
                mean_tokens = math.fsum(per_tokens) / len(d_rows) if d_rows else 0.0
                mean_requests = math.fsum(per_requests) / len(d_rows) if d_rows else 0.0
                scores[target_role] = SplitScore(
                    prefill=new_p,
                    decode=new_d,
                    ttft_ratio=ttft_ratio,
                    tpot_ratio=tpot_ratio,
                    objective=max(ttft_ratio, tpot_ratio, wait_ratio),
                    decode_queue_ratio=wait_ratio,
                    decode_tokens_per_engine=mean_tokens,
                    decode_requests_per_engine=mean_requests,
                    decode_profile_covered=covered,
                    decode_correction=eff_correction,
                    prefill_capacity=p_cap,
                    decode_capacity=d_cap,
                )
            return scores

        handoff_total = self.scheduler.handoff_s() * current_decode / ttft_slo
        for target_role in (Role.PREFILL, Role.DECODE):
            new_p = current_prefill + (1 if target_role is Role.PREFILL else 0)
            new_d = current_decode + (1 if target_role is Role.DECODE else 0)
            if new_p <= 0 or new_d <= 0:
                scores[target_role] = SplitScore(
                    new_p, new_d, float("inf"), float("inf"), float("inf")
                )
                continue
            ttft_ratio = max(
                demand.prefill_engines / (new_p * utilization),
                observed_load[0] * current_prefill / new_p,
                snapshot.resident_prefill_s / (new_p * ttft_slo),
            )
            tpot_ratio = max(
                demand.decode_engines / (new_d * utilization),
                observed_load[1] * current_decode / new_d,
            )
            resident_engines = max(new_d, snapshot.active_decode_instances or current_decode)
            tokens = snapshot.resident_decode_tokens / resident_engines
            requests = snapshot.resident_decode_requests / resident_engines
            active_requests = 1.0 if 0 < requests < 1 else requests
            active_tokens = tokens / requests if 0 < requests < 1 else tokens
            decode_profiles = tuple(row for row in all_profiles if has_decode_model(row))
            covered = (
                bool(decode_profiles)
                and all(
                    row.covers_decode(active_requests, active_tokens) for row in decode_profiles
                )
                if snapshot.resident_decode_requests > 0
                else True
            )
            if not covered and decode_profiles:
                tpot_ratio = float("inf")
            elif decode_profiles:
                interval = (
                    math.fsum(
                        row.token_interval(math.ceil(active_tokens), active_requests)
                        for row in decode_profiles
                    )
                    / len(decode_profiles)
                    * eff_correction
                )
                floor = (
                    math.fsum(row.token_interval(0) for row in decode_profiles)
                    / len(decode_profiles)
                    * eff_correction
                )
                modeled = (
                    interval / tpot_slo
                    if floor >= tpot_slo
                    else max(0.0, interval - floor) / (tpot_slo - floor)
                )
                tpot_ratio = max(tpot_ratio, modeled)
            base_wait = handoff_total / new_d
            slots = (
                occupancy.slots * new_d // len(occupancy.engines)
                if occupancy is not None and occupancy.engines
                else 0
            )
            wait_ratio = self._wait_ratio_for_slots(
                occupancy, refused_spans, last, base_ratio=base_wait, slots=slots
            )
            scores[target_role] = SplitScore(
                prefill=new_p,
                decode=new_d,
                ttft_ratio=ttft_ratio,
                tpot_ratio=tpot_ratio,
                objective=max(ttft_ratio, tpot_ratio, wait_ratio),
                decode_queue_ratio=wait_ratio,
                decode_tokens_per_engine=tokens,
                decode_requests_per_engine=requests,
                decode_profile_covered=covered,
                decode_correction=eff_correction,
            )
        return scores


def decision_details(
    current: SplitScore,
    candidate: SplitScore,
    demand: Demand,
) -> dict[str, object]:
    """Build decision record fields comparing `candidate` against `current`."""
    return {
        "current_prefill": current.prefill,
        "current_decode": current.decode,
        "decision_basis": "demand_projection"
        if demand.complete
        else (
            "prefill_pressure_recovery"
            if candidate.prefill > current.prefill
            else "decode_pressure_recovery"
        ),
        "prefill_work": rounded(demand.prefill_engines),
        "decode_work": rounded(demand.decode_engines),
        "projected_ttft_ratio": rounded(candidate.ttft_ratio),
        "projected_tpot_ratio": rounded(candidate.tpot_ratio),
        "projected_decode_wait_ratio": rounded(candidate.decode_queue_ratio),
        "objective": rounded(candidate.objective),
        "objective_delta": rounded(current.objective - candidate.objective),
        "decode_tokens_per_engine": rounded(candidate.decode_tokens_per_engine, 3),
        "decode_slo_capacity_tokens": (
            round(candidate.decode_slo_capacity_tokens, 3)
            if candidate.decode_slo_capacity_tokens is not None
            else None
        ),
        "decode_kv_capacity_tokens": candidate.decode_kv_capacity_tokens,
        "decode_request_limit": candidate.decode_request_limit,
        "decode_requests_per_engine": rounded(
            candidate.decode_requests_per_engine,
            3,
        ),
        "pending_decode_requests": candidate.pending_decode_requests,
        "pending_decode_tokens": rounded(candidate.pending_decode_tokens, 3),
        "decode_profile_covered": candidate.decode_profile_covered,
        "decode_correction": rounded(candidate.decode_correction),
        "arrivals": demand.arrivals,
        "output_observations": demand.output_observations,
        "demand_complete": demand.complete,
        "arrivals_beyond_profile": demand.arrivals_beyond_profile,
        "unsized_offers": demand.unsized_offers,
    }
