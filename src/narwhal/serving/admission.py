"""Bounded priority-ordered admission queue and refusal exceptions."""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Generic, TypeVar, cast

from ..types import PRIORITIES

T = TypeVar("T")


class QueueFull(Exception):
    """Admission refusal raised when the queue is at capacity."""

    pass


class PlacementRefused(Exception):
    """Admission refusal raised when the cheapest placement fails an admission check."""

    def __init__(self, predicted_s: float, *, cause: str) -> None:
        super().__init__(f"{cause} refusal; cheapest placement prices TTFT at {predicted_s:.2f}s")
        self.predicted_s = predicted_s
        self.cause = cause


class QueueExpired(Exception):
    """Timeout raised when a queued request reaches its wait limit or deadline."""

    def __init__(self, *, at_deadline: bool = False) -> None:
        super().__init__()
        self.at_deadline = at_deadline


@dataclass(eq=False)
class _Waiter(Generic[T]):
    reserve: Callable[[], T | None]
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    granted: bool = False
    result: T | None = None
    error: Exception | None = None


class AdmissionQueue(Generic[T]):
    """Strict priority-ordered wait queue with FIFO ordering within each priority class."""

    def __init__(
        self,
        capacity: int,
        wait_s: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        capacities: Mapping[str, int] | None = None,
        waits: Mapping[str, float] | None = None,
    ) -> None:
        self.capacity = capacity
        self.wait_s = wait_s
        self._clock = clock
        self._pending: OrderedDict[_Waiter[T], None] = OrderedDict()
        self._by_priority: dict[str, OrderedDict[_Waiter[T], None]] = {
            "P0": self._pending,
            "P1": OrderedDict(),
            "P2": OrderedDict(),
        }
        self._capacities: dict[str, int] = {
            "P0": capacities.get("P0", capacity) if capacities is not None else capacity,
            "P1": capacities.get("P1", 0) if capacities is not None else 0,
            "P2": capacities.get("P2", 0) if capacities is not None else 0,
        }
        self._waits: dict[str, float] = {
            "P0": waits.get("P0", wait_s) if waits is not None else wait_s,
            "P1": waits.get("P1", wait_s) if waits is not None else wait_s,
            "P2": waits.get("P2", wait_s) if waits is not None else wait_s,
        }
        self._passing = False
        self._again = False
        self.high_water = 0
        self.high_water_by_priority: dict[str, int] = dict.fromkeys(PRIORITIES, 0)

    def __len__(self) -> int:
        return len(self._pending) + len(self._by_priority["P1"]) + len(self._by_priority["P2"])

    def depth(self, priority: str) -> int:
        """Return the number of queued waiters in `priority`."""
        return len(self._by_priority[priority])

    def depths(self) -> dict[str, int]:
        """Return queued waiter counts keyed by priority class."""
        return {level: len(self._by_priority[level]) for level in PRIORITIES}

    def has_higher_priority(self, priority: str) -> bool:
        """Return True when any strictly higher-priority waiter is currently queued."""
        if priority == "P0":
            return False
        if priority == "P1":
            return bool(self._pending)
        return bool(self._pending or self._by_priority["P1"])

    def notify(self) -> None:
        """Grant reservations in priority order until the next waiter cannot reserve."""
        if self._passing:
            self._again = True
            return
        self._passing = True
        try:
            self._again = True
            while self._again:
                self._again = False
                self._pass()
        finally:
            self._passing = False

    def _pass(self) -> None:
        for level in PRIORITIES:
            queue = self._by_priority[level]
            while queue:
                waiter = next(iter(queue))
                try:
                    result = waiter.reserve()
                except Exception as exc:
                    waiter.error = exc
                else:
                    if result is None:
                        waiter.wake.set()
                        return
                    waiter.granted, waiter.result = True, result
                del queue[waiter]
                waiter.wake.set()

    def wake_all(self) -> None:
        """Wake every queued waiter across all priorities to re-run its admission check."""
        for level in PRIORITIES:
            for waiter in self._by_priority[level]:
                waiter.wake.set()

    async def acquire(
        self,
        reserve: Callable[[], T | None],
        *,
        deadline: float,
        wait_s: float | None = None,
        check: Callable[[], float | None] | None = None,
        priority: str = "P0",
    ) -> T:
        """Acquire a reservation immediately or wait in `priority`'s queue until one opens."""
        now = self._clock()
        if now >= deadline:
            raise QueueExpired(at_deadline=True)
        queue = self._by_priority[priority]
        cap = self._capacities[priority]
        if queue and len(queue) >= cap:
            self.notify()
        if not queue and not self.has_higher_priority(priority):
            result = reserve()
            if result is not None:
                return result
        if len(queue) >= cap:
            raise QueueFull
        recheck = self._recheck(check)
        class_wait = self._waits[priority]
        limit = class_wait if wait_s is None else min(class_wait, wait_s)
        if limit <= 0:
            raise QueueExpired
        at_deadline = deadline <= now + limit
        expires = min(deadline, now + limit)
        waiter = _Waiter(reserve)
        queue[waiter] = None
        self.high_water = max(self.high_water, len(self))
        self.high_water_by_priority[priority] = max(
            self.high_water_by_priority[priority], len(queue)
        )
        try:
            while True:
                if waiter.error is not None:
                    raise waiter.error
                if waiter.granted:
                    return cast(T, waiter.result)
                rechecking = recheck is not None and recheck < expires
                bound = recheck if recheck is not None and rechecking else expires
                remaining = bound - self._clock()
                if remaining <= 0 and not rechecking:
                    raise QueueExpired(at_deadline=at_deadline)
                waiter.wake.clear()
                if remaining > 0:
                    try:
                        async with asyncio.timeout(remaining):
                            await waiter.wake.wait()
                    except TimeoutError as exc:
                        if not (rechecking or waiter.granted or waiter.error is not None):
                            raise QueueExpired(at_deadline=at_deadline) from exc
                if not (waiter.granted or waiter.error is not None):
                    recheck = self._recheck(check)
        finally:
            if waiter in queue:
                del queue[waiter]
                self.notify()

    def _recheck(self, check: Callable[[], float | None] | None) -> float | None:
        if check is None:
            return None
        recheck = check()
        return recheck if recheck is not None and recheck > self._clock() else None
