"""Prefill and decode demand estimation from arrivals, completions, and resident load."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from statistics import median

from ..profiling.model import Profile, has_decode_model, has_prefill_model
from ..types import Request, Role
from .capacity import decode_token_weights, profiles_homogeneous
from .monitor import InstanceMonitor
from .prefill import batched_prefill_seconds, warm_prefill_time
from .scheduler.placement import GlobalScheduler
from .window import Cohort, DemandWindow, weighted_median

# Delivered output fraction per `(prompt_bucket, wanted_bucket)` and median output tokens
# per `prompt_bucket`.
OutputEstimates = tuple[dict[tuple[int, int], float], dict[int, float]]
CAPACITY_STEPS_PER_OCTAVE = 16


_PRICE_MEMO_LIMIT = 65536
_PRICE_MEMO_SETS = 64
# Decode correction changes on most steps, so older capacity cache entries rarely hit.
_CAPACITY_SETS = 8


@dataclass(frozen=True)
class Demand:
    """Estimated prefill and decode engine demand for the offered load."""

    prefill_engines: float
    decode_engines: float
    arrivals: int
    output_observations: int
    complete: bool = True
    arrivals_beyond_profile: int = 0
    unsized_offers: int = 0


@dataclass(frozen=True)
class Arrival:
    """Arriving request prompt length and per-engine GPU and host cached token counts."""

    input_len: int
    cached: tuple[tuple[str, int], ...] = ()
    host_cached: tuple[tuple[str, int], ...] = ()

    @classmethod
    def of(
        cls,
        input_len: int,
        cached_tokens: Mapping[str, int] | None = None,
        host_cached_tokens: Mapping[str, int] | None = None,
    ) -> Arrival:
        """Build an `Arrival` with sorted per-engine GPU and host cached token counts."""
        return cls(
            input_len,
            tuple(sorted((cached_tokens or {}).items())),
            tuple(sorted((host_cached_tokens or {}).items())),
        )


ArrivalObservation = tuple[Cohort[Arrival] | None, Cohort[tuple[int, int]] | None]


def _merge_arrivals(a: Arrival, b: Arrival) -> Arrival:
    return Arrival(max(a.input_len, b.input_len))


class DemandModel:
    """Demand estimator driven by arrivals, completions, and resident decode load."""

    def __init__(
        self,
        monitor: InstanceMonitor,
        scheduler: GlobalScheduler,
        clock: Callable[[], float],
        *,
        window_s: float,
        bucket_s: float,
        track_p01: bool = False,
    ) -> None:
        self.monitor = monitor
        self.scheduler = scheduler
        self._clock = clock
        self.window_s = window_s
        self._estimates: tuple[float, OutputEstimates, int] | None = None
        self._estimated: dict[tuple[int, int], int] = {}
        self._learned: OutputEstimates = ({}, {})
        self._arrival_prices: dict[
            tuple[tuple[int, ...], frozenset[str] | None],
            tuple[
                tuple[Profile, ...],
                dict[
                    tuple[int, tuple[tuple[str, int], ...], tuple[tuple[str, int], ...]],
                    tuple[float, bool],
                ],
            ],
        ] = {}
        self._pool_arrival_prices: dict[
            tuple[int, ...],
            tuple[
                tuple[Profile, ...],
                dict[
                    tuple[int, tuple[tuple[str, int], ...], tuple[tuple[str, int], ...]],
                    float,
                ],
            ],
        ] = {}
        self._capacities: dict[
            tuple[tuple[int, ...], float, float, float],
            tuple[tuple[Profile, ...], dict[tuple[int, int], float | None]],
        ] = {}
        self._decode_shapes: tuple[
            OutputEstimates | None,
            dict[tuple[int, int, bool], tuple[tuple[int, int], tuple[int, int]] | None],
        ] = (None, {})
        self.started_at = clock()
        self.track_p01 = track_p01
        self.unsized_pending = 0
        self.p01_unsized_pending = 0
        self.unsized = DemandWindow[bool](
            clock, retained_s=window_s, bucket_s=bucket_s, merge=lambda a, b: a, max_shapes=1
        )
        self.arrivals = DemandWindow[Arrival](
            clock, retained_s=window_s, bucket_s=bucket_s, merge=_merge_arrivals
        )
        self.expected_decode = DemandWindow[tuple[int, int]](
            clock,
            retained_s=window_s,
            bucket_s=bucket_s,
            merge=lambda a, b: (max(a[0], b[0]), max(a[1], b[1]) if a[1] and b[1] else 0),
        )
        self.observed_decode = DemandWindow[tuple[int, int, int]](
            clock,
            retained_s=4 * window_s,
            bucket_s=bucket_s,
            merge=lambda a, b: a,
        )
        self.residency = DemandWindow[float](
            clock, retained_s=window_s, bucket_s=bucket_s, merge=max
        )
        self.p01_unsized: DemandWindow[bool] | None = (
            DemandWindow[bool](
                clock, retained_s=window_s, bucket_s=bucket_s, merge=lambda a, b: a, max_shapes=1
            )
            if track_p01
            else None
        )
        self.p01_arrivals: DemandWindow[Arrival] | None = (
            DemandWindow[Arrival](
                clock, retained_s=window_s, bucket_s=bucket_s, merge=_merge_arrivals
            )
            if track_p01
            else None
        )
        self.p01_expected_decode: DemandWindow[tuple[int, int]] | None = (
            DemandWindow[tuple[int, int]](
                clock,
                retained_s=window_s,
                bucket_s=bucket_s,
                merge=lambda a, b: (max(a[0], b[0]), max(a[1], b[1]) if a[1] and b[1] else 0),
            )
            if track_p01
            else None
        )
        self.p01_residency: DemandWindow[float] | None = (
            DemandWindow[float](clock, retained_s=window_s, bucket_s=bucket_s, merge=max)
            if track_p01
            else None
        )
        self.last_demand = Demand(0.0, 0.0, 0, 0)

    def resolve_unsized(self, *, at: float, retain: bool, p01: bool = False) -> None:
        """Decrement pending unsized offers and optionally record one in the unsized window."""
        self.unsized_pending -= 1
        if retain:
            self.unsized.add(True, at=at)
        if p01 and self.p01_unsized is not None:
            self.p01_unsized_pending = max(0, self.p01_unsized_pending - 1)
            if retain:
                self.p01_unsized.add(True, at=at)

    def arrival_count(self, since: float | None = None, *, p01_only: bool = False) -> int:
        """Return sized, unsized, and pending arrival counts since `since` or within the window."""
        if p01_only and self.p01_arrivals is not None and self.p01_unsized is not None:
            return (
                self.p01_arrivals.count(since)
                + self.p01_unsized.count(since)
                + self.p01_unsized_pending
            )
        return self.arrivals.count(since) + self.unsized.count(since) + self.unsized_pending

    def saw_arrival(
        self,
        input_len: int,
        *,
        wanted_len: int | None = None,
        at: float | None = None,
        priority: str = "P0",
    ) -> ArrivalObservation:
        """Record an arriving request's prompt and requested output lengths."""
        seen = self._clock() if at is None else at
        arr_value = Arrival(input_len)
        arrival = self.arrivals.add(arr_value, at=seen)
        expected = None
        if wanted_len is not None:
            exp_value = (input_len, max(0, wanted_len))
            expected = self.expected_decode.add(exp_value, at=seen)
        if self.p01_arrivals is not None and priority != "P2":
            self.p01_arrivals.add(arr_value, at=seen)
            if wanted_len is not None and self.p01_expected_decode is not None:
                self.p01_expected_decode.add((input_len, max(0, wanted_len)), at=seen)
        return arrival, expected

    def resize_arrival(
        self,
        observation: ArrivalObservation,
        input_len: int,
        wanted_len: int,
        *,
        at: float,
        cached_tokens: dict[str, int] | None = None,
        host_cached_tokens: dict[str, int] | None = None,
        priority: str = "P0",
    ) -> Cohort[Arrival] | None:
        """Update a recorded arrival with its final size and GPU and host cached tokens."""
        arrival, expected = observation
        old_arrival = arrival.value if arrival is not None else None
        old_expected = expected.value if expected is not None else None
        new_arrival = Arrival.of(input_len, cached_tokens, host_cached_tokens)
        new_expected = (input_len, max(0, wanted_len))
        repriced = self.arrivals.replace(arrival, new_arrival, at=at)
        self.expected_decode.replace(expected, new_expected, at=at)
        if self.p01_arrivals is not None and priority != "P2":
            if old_arrival is not None:
                self.p01_arrivals.replace(
                    self.p01_arrivals.find(old_arrival, at=at), new_arrival, at=at
                )
            if old_expected is not None and self.p01_expected_decode is not None:
                self.p01_expected_decode.replace(
                    self.p01_expected_decode.find(old_expected, at=at), new_expected, at=at
                )
        return repriced

    def reprice_arrival(self, request: Request) -> None:
        """Update a request's recorded arrival with its latest prefix-cache counts."""
        if request.demand_arrival is None or request.arrived_at is None:
            return
        old_arrival = request.demand_arrival.value
        new_arrival = Arrival.of(
            request.input_len, request.cached_tokens, request.host_cached_tokens
        )
        request.demand_arrival = self.arrivals.replace(
            request.demand_arrival,
            new_arrival,
            at=request.arrived_at,
        )
        if self.p01_arrivals is not None and request.priority != "P2":
            self.p01_arrivals.replace(
                self.p01_arrivals.find(old_arrival, at=request.arrived_at),
                new_arrival,
                at=request.arrived_at,
            )

    def saw_completion(
        self,
        input_len: int,
        wanted_len: int,
        observed_len: int,
        *,
        at: float | None = None,
    ) -> None:
        """Record a completed request's prompt, requested output, and generated output lengths."""
        self.observed_decode.add((input_len, max(0, wanted_len), max(0, observed_len)), at=at)

    def sample(self) -> None:
        """Sample resident decode load across the fleet as a fraction of TPOT capacity."""
        live = tuple(self.scheduler.live_instances())
        live_profiles = tuple(
            profile
            for inst in live
            if (profile := self.scheduler.profiles.get(inst.iid)) is not None
        )
        eff_correction = self._decode_correction()
        weights = decode_token_weights(
            live_profiles, self.scheduler.slo.tpot_s, correction=eff_correction
        )
        budget = (
            self.scheduler.slo.tpot_s / eff_correction
            if eff_correction > 0.0
            else self.scheduler.slo.tpot_s
        )
        live_decode = tuple(p for p in live_profiles if has_decode_model(p))
        live_caps = [p.max_tokens(budget, 1) for p in live_decode]
        mean_live_cap = (
            math.fsum(live_caps) / len(live_caps)
            if live_caps and all(0.0 < cap < math.inf for cap in live_caps)
            else 0.0
        )
        resident = 0.0
        p01_resident = 0.0
        track_p01 = self.p01_residency is not None
        for inst in self.monitor.instances.values():
            profile = self.scheduler.profiles.get(inst.iid)
            if profile is None or not inst.decode or not has_decode_model(profile):
                continue
            correction = self.monitor.decode_correction(inst.iid)
            ceiling = profile.max_tokens(
                self.scheduler.slo.tpot_s / correction,
                len(inst.decode),
            )
            if ceiling > 0:
                if inst.iid in weights:
                    weight = weights[inst.iid]
                elif mean_live_cap > 0.0:
                    cap = profile.max_tokens(budget, 1)
                    weight = cap / mean_live_cap if 0.0 < cap < math.inf else 1.0
                else:
                    weight = 1.0
                resident += (inst.decode_tokens() / ceiling) * weight
                if track_p01:
                    p01_resident += (inst.non_p2_decode_tokens() / ceiling) * weight
        self.residency.add(resident)
        if self.p01_residency is not None:
            self.p01_residency.add(p01_resident)

    def _decode_correction(self) -> float:
        values = [
            self.monitor.decode_correction(inst.iid)
            for inst in self.monitor.instances.values()
            if inst.role is Role.DECODE
        ]
        return median(values) if values else 1.0

    def _prefill_correction(self) -> float:
        values = [
            self.monitor.prefill_correction(inst.iid)
            for inst in self.monitor.instances.values()
            if inst.role is Role.PREFILL
        ]
        return median(values) if values else 1.0

    def estimate(
        self,
        now: float,
        *,
        window_s: float,
        step_s: float,
        horizon_s: float | None = None,
        estimates: OutputEstimates | None = None,
        correction: float | None = None,
        resident_s: float | None = None,
        p01_only: bool = False,
    ) -> tuple[float, float]:
        """Estimate prefill and decode demand in engines over a time window."""
        window = horizon_s if horizon_s is not None else window_s
        profiles = tuple(
            row
            for inst in self.scheduler.live_instances()
            if (row := self.scheduler.profiles.get(inst.iid)) is not None
        )
        priced = self.price_profiles(
            now,
            window_s=window_s,
            step_s=step_s,
            profiles=profiles,
            horizon_s=window,
            estimates=estimates,
            correction=correction,
            prefill_iids={inst.iid for inst in self.scheduler.live_instances(Role.PREFILL)},
            resident_s=resident_s,
            p01_only=p01_only,
        )
        if horizon_s is None and not p01_only:
            self.last_demand = priced
        return priced.prefill_engines, priced.decode_engines

    def resident_demand(self, now: float, window_s: float, *, p01_only: bool = False) -> float:
        """Return mean resident decode load in engines over `window_s`."""
        source = (
            self.p01_residency if p01_only and self.p01_residency is not None else self.residency
        )
        residents = list(source.rows(now - window_s))
        count = sum(row.count for row in residents)
        return math.fsum(row.value * row.count for row in residents) / count if count else 0.0

    def price_profiles(
        self,
        now: float,
        *,
        window_s: float,
        step_s: float,
        profiles: tuple[Profile, ...],
        horizon_s: float | None = None,
        estimates: OutputEstimates | None = None,
        correction: float | None = None,
        prefill_iids: Collection[str] | None = None,
        resident_s: float | None = None,
        p01_only: bool = False,
    ) -> Demand:
        """Compute fleet demand over a window using the given engine profiles."""
        use_p01 = (
            p01_only
            and self.p01_arrivals is not None
            and self.p01_expected_decode is not None
            and self.p01_unsized is not None
        )
        arrivals_win = (
            self.p01_arrivals if use_p01 and self.p01_arrivals is not None else self.arrivals
        )
        expected_win = (
            self.p01_expected_decode
            if use_p01 and self.p01_expected_decode is not None
            else self.expected_decode
        )
        unsized_win = self.p01_unsized if use_p01 and self.p01_unsized is not None else self.unsized
        unsized_pend = self.p01_unsized_pending if use_p01 else self.unsized_pending
        window = horizon_s if horizon_s is not None else window_s
        span = min(window, max(step_s, now - self.started_at))
        h0 = now - window
        parsed = arrivals_win.count(h0)
        unsized = unsized_win.count(h0) + unsized_pend
        estimates = self._output_estimates() if estimates is None else estimates
        resident = self.resident_demand(
            now, window_s if resident_s is None else resident_s, p01_only=use_p01
        )
        arrivals = self.arrival_count(now - window_s, p01_only=use_p01)
        observations = self.observed_decode.count(now - 4 * window_s)
        if not profiles:
            return Demand(
                prefill_engines=0.0,
                decode_engines=resident,
                arrivals=arrivals,
                output_observations=observations,
                complete=False,
                arrivals_beyond_profile=0,
                unsized_offers=unsized,
            )
        demand_complete = parsed > 0 or not unsized
        prefill = 0.0
        beyond = 0
        prefill_profiles = tuple(p for p in profiles if has_prefill_model(p))
        prices = self._prices_for(profiles, prefill_iids)
        for row in arrivals_win.rows(h0):
            shape = (row.value.input_len, row.value.cached, row.value.host_cached)
            if shape not in prices:
                prices[shape] = (
                    self._arrival_price(profiles, *shape, prefill_iids),
                    not all(p.covers_prefill(shape[0]) for p in prefill_profiles),
                )
            cost, outside = prices[shape]
            if not prefill_profiles:
                demand_complete = False
            prefill += cost * row.count / span
            if outside:
                beyond += row.count
        expected_decode = 0.0
        correction = self._decode_correction() if correction is None else correction
        first_token_wait = round(self.scheduler.slot_lead_s() + self.scheduler.handoff_s(), 3)
        capacities = self._capacities_for(profiles, correction, first_token_wait)
        buckets = self._shapes_for(estimates)
        for expected_row in expected_win.rows(h0):
            input_len, wanted_len = expected_row.value
            expected_shape = (input_len, wanted_len, expected_row.overflow)
            if expected_shape not in buckets:
                output_len = (
                    wanted_len
                    if expected_row.overflow
                    else self._expected_output(input_len, wanted_len, estimates)
                )
                buckets[expected_shape] = (
                    (
                        (self._capacity_bucket(input_len), self._capacity_bucket(output_len)),
                        (input_len, output_len),
                    )
                    if output_len
                    else None
                )
            shapes = buckets[expected_shape]
            if shapes is None:
                demand_complete = False
                continue
            key, exact = shapes
            if key not in capacities:
                capacities[key] = self._shape_capacity(profiles, key, correction, first_token_wait)
            capacity = capacities[key]
            if not capacity:
                if exact not in capacities:
                    capacities[exact] = self._shape_capacity(
                        profiles, exact, correction, first_token_wait
                    )
                capacity = capacities[exact]
            if not capacity:
                demand_complete = False
                continue
            expected_decode += expected_row.count / (span * capacity)
        scale = (parsed + unsized) / parsed if parsed else 1.0
        return Demand(
            prefill_engines=prefill * scale * self._prefill_correction(),
            decode_engines=max(resident, expected_decode * scale),
            arrivals=arrivals,
            output_observations=observations,
            complete=demand_complete,
            arrivals_beyond_profile=beyond,
            unsized_offers=unsized,
        )

    def _prices_for(
        self, profiles: tuple[Profile, ...], prefill_iids: Collection[str] | None
    ) -> dict[
        tuple[int, tuple[tuple[str, int], ...], tuple[tuple[str, int], ...]],
        tuple[float, bool],
    ]:
        key = (
            tuple(id(p) for p in profiles),
            None if prefill_iids is None else frozenset(prefill_iids),
        )
        if key not in self._arrival_prices and len(self._arrival_prices) >= _PRICE_MEMO_SETS:
            self._arrival_prices.clear()
        prices = self._arrival_prices.setdefault(key, (profiles, {}))[1]
        if len(prices) > _PRICE_MEMO_LIMIT:
            prices.clear()
        return prices

    def _shapes_for(
        self, estimates: OutputEstimates
    ) -> dict[tuple[int, int, bool], tuple[tuple[int, int], tuple[int, int]] | None]:
        known, shapes = self._decode_shapes
        if known is not estimates or len(shapes) > _PRICE_MEMO_LIMIT:
            self._decode_shapes = (estimates, {})
        return self._decode_shapes[1]

    def _capacities_for(
        self, profiles: tuple[Profile, ...], correction: float, first_token_wait_s: float
    ) -> dict[tuple[int, int], float | None]:
        # The controller reprices the same profiles and correction several times per step.
        # Keeping the profile tuple in the cache prevents Python from recycling profile ids.
        key = (
            tuple(id(p) for p in profiles),
            correction,
            self.scheduler.slo.tpot_s,
            first_token_wait_s,
        )
        if key not in self._capacities and len(self._capacities) >= _CAPACITY_SETS:
            self._capacities.clear()
        capacities = self._capacities.setdefault(key, (profiles, {}))[1]
        if len(capacities) > _PRICE_MEMO_LIMIT:
            capacities.clear()
        return capacities

    def _shape_capacity(
        self,
        profiles: tuple[Profile, ...],
        key: tuple[int, int],
        correction: float,
        first_token_wait_s: float,
    ) -> float | None:
        decode_profiles = tuple(p for p in profiles if has_decode_model(p))
        if not decode_profiles:
            return 0.0
        input_len, output_len = key
        context = input_len + output_len / 2.0
        values = [
            p.decode_rps(
                self.scheduler.slo.tpot_s,
                context,
                output_len,
                correction=correction,
                first_token_wait_s=first_token_wait_s,
            )
            for p in decode_profiles
        ]
        return math.fsum(values) / len(values)

    def _pool_prices_for(
        self, prefill_profiles: tuple[Profile, ...]
    ) -> dict[tuple[int, tuple[tuple[str, int], ...], tuple[tuple[str, int], ...]], float]:
        key = tuple(id(p) for p in prefill_profiles)
        if (
            key not in self._pool_arrival_prices
            and len(self._pool_arrival_prices) >= _PRICE_MEMO_SETS
        ):
            self._pool_arrival_prices.clear()
        prices = self._pool_arrival_prices.setdefault(key, (prefill_profiles, {}))[1]
        if len(prices) > _PRICE_MEMO_LIMIT:
            prices.clear()
        return prices

    @staticmethod
    def _pool_arrival_price(
        prefill_profiles: tuple[Profile, ...],
        length: int,
        cached: tuple[tuple[str, int], ...],
        host_cached: tuple[tuple[str, int], ...] = (),
    ) -> float:
        capable = tuple(p for p in prefill_profiles if has_prefill_model(p))
        if not capable:
            return 0.0
        times = [batched_prefill_seconds(p, length) for p in capable]
        if any(t <= 0.0 for t in times):
            return 0.0
        cold = 1.0 / math.fsum(1.0 / t for t in times)
        if not cached and not host_cached:
            return cold
        gpu_tokens = dict(cached)
        host_tokens = dict(host_cached)
        warm = (
            cold
            * (
                batched_prefill_seconds(
                    p, length, gpu_tokens.get(p.iid, 0), host_tokens.get(p.iid, 0)
                )
                / t_cold
            )
            for p, t_cold in zip(capable, times, strict=True)
            if warm_prefill_time(p, length, gpu_tokens.get(p.iid, 0), host_tokens.get(p.iid, 0))
            is not None
        )
        return min((cold, *warm))

    def price_decode_pool_load(
        self,
        now: float,
        *,
        window_s: float,
        step_s: float,
        decode_profiles: tuple[Profile, ...],
        horizon_s: float | None = None,
        estimates: OutputEstimates | None = None,
        correction: float | None = None,
    ) -> tuple[float, bool]:
        """Compute arrival decode load as a fraction of `decode_profiles`' combined capacity."""
        capable_decode = tuple(p for p in decode_profiles if has_decode_model(p))
        if not capable_decode:
            return 0.0, False
        window = horizon_s if horizon_s is not None else window_s
        span = min(window, max(step_s, now - self.started_at))
        h0 = now - window
        parsed = self.arrivals.count(h0)
        unsized = self.unsized.count(h0) + self.unsized_pending
        complete = parsed > 0 or not unsized
        estimates = self._output_estimates() if estimates is None else estimates
        correction = self._decode_correction() if correction is None else correction
        first_token_wait = round(self.scheduler.slot_lead_s() + self.scheduler.handoff_s(), 3)
        capacities = self._capacities_for(capable_decode, correction, first_token_wait)
        buckets = self._shapes_for(estimates)
        expected_decode = 0.0
        pool_size = len(capable_decode)
        for expected_row in self.expected_decode.rows(h0):
            input_len, wanted_len = expected_row.value
            expected_shape = (input_len, wanted_len, expected_row.overflow)
            if expected_shape not in buckets:
                output_len = (
                    wanted_len
                    if expected_row.overflow
                    else self._expected_output(input_len, wanted_len, estimates)
                )
                buckets[expected_shape] = (
                    (
                        (self._capacity_bucket(input_len), self._capacity_bucket(output_len)),
                        (input_len, output_len),
                    )
                    if output_len
                    else None
                )
            shapes = buckets[expected_shape]
            if shapes is None:
                complete = False
                continue
            key, exact = shapes
            if key not in capacities:
                capacities[key] = self._shape_capacity(
                    capable_decode, key, correction, first_token_wait
                )
            capacity = capacities[key]
            if not capacity:
                if exact not in capacities:
                    capacities[exact] = self._shape_capacity(
                        capable_decode, exact, correction, first_token_wait
                    )
                capacity = capacities[exact]
            if not capacity:
                complete = False
                continue
            expected_decode += expected_row.count / (span * capacity * pool_size)
        scale = (parsed + unsized) / parsed if parsed else 1.0
        return expected_decode * scale, complete

    def price_pool_loads(
        self,
        now: float,
        *,
        window_s: float,
        step_s: float,
        prefill_profiles: tuple[Profile, ...],
        decode_profiles: tuple[Profile, ...],
        horizon_s: float | None = None,
        estimates: OutputEstimates | None = None,
        correction: float | None = None,
    ) -> tuple[float, float, bool]:
        """Compute arrival prefill and decode loads as fractions of each pool's capacity."""
        window = horizon_s if horizon_s is not None else window_s
        span = min(window, max(step_s, now - self.started_at))
        h0 = now - window
        parsed = self.arrivals.count(h0)
        unsized = self.unsized.count(h0) + self.unsized_pending
        scale = (parsed + unsized) / parsed if parsed else 1.0
        capable_prefill = tuple(p for p in prefill_profiles if has_prefill_model(p))
        prefill = 0.0
        if capable_prefill:
            prices = self._pool_prices_for(capable_prefill)
            for row in self.arrivals.rows(h0):
                shape = (row.value.input_len, row.value.cached, row.value.host_cached)
                if shape not in prices:
                    prices[shape] = self._pool_arrival_price(capable_prefill, *shape)
                prefill += prices[shape] * row.count / span
        decode_load, complete = self.price_decode_pool_load(
            now,
            window_s=window_s,
            step_s=step_s,
            decode_profiles=decode_profiles,
            horizon_s=horizon_s,
            estimates=estimates,
            correction=correction,
        )
        complete = complete and bool(capable_prefill)
        return prefill * scale * self._prefill_correction(), decode_load, complete

    @staticmethod
    def _arrival_price(
        profiles: tuple[Profile, ...],
        length: int,
        cached: tuple[tuple[str, int], ...],
        host_cached: tuple[tuple[str, int], ...],
        prefill_iids: Collection[str] | None,
    ) -> float:
        prefill_profiles = tuple(p for p in profiles if has_prefill_model(p))
        if not prefill_profiles:
            return 0.0
        gpu_tokens = dict(cached)
        host_tokens = dict(host_cached)
        if profiles_homogeneous(prefill_profiles):
            cold = batched_prefill_seconds(prefill_profiles[0], length)
            warm = (
                batched_prefill_seconds(
                    p, length, gpu_tokens.get(p.iid, 0), host_tokens.get(p.iid, 0)
                )
                for p in prefill_profiles
                if (prefill_iids is None or p.iid in prefill_iids)
                and warm_prefill_time(
                    p, length, gpu_tokens.get(p.iid, 0), host_tokens.get(p.iid, 0)
                )
                is not None
            )
            return min((cold, *warm))
        times = [batched_prefill_seconds(p, length) for p in prefill_profiles]
        if any(t <= 0.0 for t in times):
            return 0.0
        cold = len(prefill_profiles) / math.fsum(1.0 / t for t in times)
        warm = (
            cold
            * (
                batched_prefill_seconds(
                    p, length, gpu_tokens.get(p.iid, 0), host_tokens.get(p.iid, 0)
                )
                / t_cold
            )
            for p, t_cold in zip(prefill_profiles, times, strict=True)
            if (prefill_iids is None or p.iid in prefill_iids)
            and warm_prefill_time(p, length, gpu_tokens.get(p.iid, 0), host_tokens.get(p.iid, 0))
            is not None
        )
        return min((cold, *warm))

    @staticmethod
    def _shape_bucket(tokens: int) -> int:
        return 1 if tokens <= 1 else 1 << (tokens - 1).bit_length()

    @staticmethod
    def _capacity_bucket(tokens: int) -> int:
        if tokens <= 1:
            return 1
        step = math.ceil(math.log2(tokens) * CAPACITY_STEPS_PER_OCTAVE)
        return max(tokens, math.ceil(2 ** (step / CAPACITY_STEPS_PER_OCTAVE)))

    def _output_estimates(
        self,
    ) -> OutputEstimates:
        """Compute output-ratio and output-length medians from completion history."""
        rows = list(self.observed_decode.rows())
        if any(row.overflow for row in rows):
            return self._learned
        ratios: defaultdict[tuple[int, int], list[tuple[float, int]]] = defaultdict(list)
        outputs: defaultdict[int, list[tuple[float, int]]] = defaultdict(list)
        for row in rows:
            input_len, wanted_len, observed_len = row.value
            input_bucket = self._shape_bucket(input_len)
            if wanted_len > 0:
                key = (input_bucket, self._shape_bucket(wanted_len))
                ratios[key].append((observed_len / wanted_len, row.count))
            if observed_len > 0:
                outputs[input_bucket].append((observed_len, row.count))
        self._learned = (
            {
                key: weighted_median(values)
                for key, values in ratios.items()
                if sum(count for _, count in values) >= 3
            },
            {key: weighted_median(values) for key, values in outputs.items()},
        )
        return self._learned

    def history_summary(self) -> dict[str, dict[str, int | float]]:
        """Return cell counts and observation summaries for all demand windows."""
        return {
            "unsized": {**self.unsized.summary(), "pending": self.unsized_pending},
            "arrivals": self.arrivals.summary(),
            "expected_decode": self.expected_decode.summary(),
            "observed_decode": self.observed_decode.summary(),
            "residency": self.residency.summary(),
        }

    def refresh_output_estimates(self) -> OutputEstimates:
        """Recompute and return output length estimates from completion history."""
        return self._estimate_snapshot()[1]

    def _estimate_snapshot(self) -> tuple[float, OutputEstimates, int]:
        estimates = self._output_estimates()
        rows = list(self.observed_decode.rows())
        delivered = [(float(row.value[2]), row.count) for row in rows if row.value[2] > 0]
        fleet = (
            round(weighted_median(delivered))
            if delivered and not any(row.overflow for row in rows)
            else 0
        )
        self._estimates = (self._clock(), estimates, fleet)
        self._estimated = {}
        return self._estimates

    def output_estimator(self) -> Callable[[Request], int]:
        """Return a cached function that estimates expected output tokens for a request."""
        _, estimates, fleet = self._current_snapshot()
        estimated = self._estimated

        def estimate(r: Request) -> int:
            shape = (r.input_len, r.wanted_len)
            expected = estimated.get(shape)
            if expected is None:
                expected = self._expected_output(*shape, estimates) or fleet
                estimated[shape] = expected
            return expected

        return estimate

    def current_estimates(self) -> OutputEstimates:
        """Return output length estimates refreshed at most once per `window_s`."""
        return self._current_snapshot()[1]

    def _current_snapshot(self) -> tuple[float, OutputEstimates, int]:
        snapshot = self._estimates
        if snapshot is None or self._clock() - snapshot[0] >= self.window_s:
            snapshot = self._estimate_snapshot()
        return snapshot

    def _expected_output(
        self,
        input_len: int,
        wanted_len: int,
        estimates: OutputEstimates | None = None,
    ) -> int:
        """Estimate expected output tokens for `(input_len, wanted_len)`, or return 0."""
        input_bucket = self._shape_bucket(input_len)
        ratios, outputs = self._output_estimates() if estimates is None else estimates
        if wanted_len > 0:
            fraction = ratios.get((input_bucket, self._shape_bucket(wanted_len)))
            if fraction is None:
                return wanted_len
            return max(1, min(wanted_len, round(wanted_len * fraction)))
        observed = outputs.get(input_bucket)
        if observed is not None:
            return max(1, round(observed))
        return 0


def rounded(value: float, digits: int = 6) -> float | None:
    """Round `value` to `digits` decimal places, or return None when non-finite."""
    return round(value, digits) if math.isfinite(value) else None
