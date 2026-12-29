"""Per-engine prefill and decode concurrency seat limits."""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from ..scheduling.prefill import batched_prefill_seconds
from ..scheduling.scheduler.occupancy import decode_check
from ..types import Phase, Request

if TYPE_CHECKING:
    from .router.routing import NarwhalRouter


class InputLengths:
    """Sliding-window tracker for observed prompt lengths and their mean."""

    def __init__(self, window_s: float, clock: Callable[[], float]) -> None:
        self.window_s, self._clock = window_s, clock
        self._rows: deque[tuple[float, int]] = deque()
        self._total = 0

    def add(self, input_len: int) -> None:
        """Record one prompt length."""
        self._rows.append((self._clock(), input_len))
        self._total += input_len

    def mean(self) -> float | None:
        """Return the mean prompt length in the active window, or None when empty."""
        cutoff = self._clock() - self.window_s
        while self._rows and self._rows[0][0] < cutoff:
            self._total -= self._rows.popleft()[1]
        return self._total / len(self._rows) if self._rows else None


def decode_seats(router: NarwhalRouter, iid: str) -> int:
    """Return the decode seat limit for `iid`, or 0 when unbounded."""
    profile = router.profiles.get(iid)
    limits = [
        limit
        for limit in (
            router.sequence_limits.get(iid),
            profile.decode_max_requests if profile is not None else None,
        )
        if limit is not None and limit > 0
    ]
    return min(limits) if limits else 0


def prefill_seats(router: NarwhalRouter, iid: str) -> int:
    """Estimate how many mean-length prompts `iid` can prefill within TTFT, or return 0."""
    profile = router.profiles.get(iid)
    mean = router.input_lengths.mean()
    if profile is None or mean is None:
        return 0
    correction = router.monitor.prefill_correction(iid)
    seconds = profile.prefill_time(max(1, round(mean))) * correction
    if seconds <= 0:
        return 0
    ttft_s = router.cfg.slo.ttft_s
    seats = max(1, math.floor(ttft_s / seconds))
    if profile.ttft_queue_c is None:
        return seats
    # Each queued prompt after the first adds batched prefill time (excluding the fixed curve
    # constant) plus `ttft_queue_c`, which can only lower the seat count.
    length = max(1, round(mean))
    step = batched_prefill_seconds(profile, length) * correction
    if step <= 0:
        return seats
    return min(seats, max(1, 1 + math.floor((ttft_s - seconds) / step)))


def decode_seat_map(router: NarwhalRouter) -> dict[str, int]:
    """Return a map of engine ID to decode seat limit across monitored engines."""
    return {iid: decode_seats(router, iid) for iid in router.monitor.instances}


def slot_wait_s(router: NarwhalRouter, request: Request, ready_s: float) -> float:
    """Estimate decode slot wait in seconds for a request finishing prefill in `ready_s`."""
    builds = router.scheduler.builds
    prefill = request.prefill_instance
    stale = (
        frozenset()
        if prefill is None
        else router.scheduler.stale_decode_engines(replace(request, phase=Phase.DECODE))
    )
    return decode_check(
        router.scheduler,
        request,
        ready_s=ready_s,
        seats=decode_seat_map(router),
        expected_output=router.controller.demand.output_estimator(),
        post_seat_s=ready_s if router.engines.kv.concurrent else 0.0,
        build=None if builds is None or prefill is None else builds.get(prefill),
        exclude=stale,
    ).slot_wait_s


def snapshot(router: NarwhalRouter) -> dict[str, Any]:
    """Build a snapshot of mean prompt length and per-engine seat limits."""
    mean = router.input_lengths.mean()
    return {
        "mean_input_len": None if mean is None else round(mean, 1),
        "engines": {
            iid: {
                "prefill": prefill_seats(router, iid),
                "decode": decode_seats(router, iid),
                "sequence_limit": router.sequence_limits.get(iid),
            }
            for iid in sorted(router.monitor.instances)
        },
    }
