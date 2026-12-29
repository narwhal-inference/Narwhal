"""Monotonic virtual clock and deterministic priority-queue event loop."""

from __future__ import annotations

import heapq
import itertools
import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


class VirtualClock:
    """Monotonic virtual clock callable as a router and scheduler time source."""

    def __init__(self, start_s: float = 0.0) -> None:
        if isinstance(start_s, bool) or not math.isfinite(start_s) or start_s < 0.0:
            raise ValueError("start_s must be a finite nonnegative number")
        self._now = float(start_s)

    @property
    def now(self) -> float:
        """Current virtual timestamp in seconds."""
        return self._now

    def __call__(self) -> float:
        """Return the current virtual timestamp in seconds."""
        return self._now

    def advance(self, delta_s: float) -> float:
        """Advance virtual time by a nonnegative duration and return the new timestamp."""
        if isinstance(delta_s, bool) or not math.isfinite(delta_s) or delta_s < 0.0:
            raise ValueError("virtual clock advance must be finite and monotonic")
        self._now += float(delta_s)
        return self._now

    def advance_to(self, target_s: float) -> float:
        """Advance virtual time to `target_s` and return the new timestamp."""
        if isinstance(target_s, bool) or not math.isfinite(target_s) or target_s < self._now:
            raise ValueError("virtual clock target must be finite and monotonic")
        self._now = float(target_s)
        return self._now


@dataclass(slots=True, eq=False)
class EventHandle:
    """Handle to one scheduled event with O(1) lazy cancellation."""

    at_s: float
    sequence: int
    callback: Callable[..., Any]
    args: tuple[Any, ...] = ()
    cancelled: bool = False

    def cancel(self) -> None:
        """Cancel the scheduled callback if it has not yet run."""
        self.cancelled = True
        self.args = ()


class EventLoop:
    """Deterministic min-heap event loop ordered by timestamp and insertion sequence."""

    def __init__(self, clock: VirtualClock | None = None) -> None:
        self.clock = VirtualClock() if clock is None else clock
        self._heap: list[tuple[float, int, EventHandle]] = []
        self._sequence = itertools.count()
        self._active_count = 0
        self.executed_events = 0

    def __len__(self) -> int:
        return self._active_count

    def has_pending(self) -> bool:
        """Return True when at least one uncancelled event remains scheduled."""
        self._discard_cancelled_head()
        return bool(self._heap)

    def next_time(self) -> float | None:
        """Return the timestamp of the earliest pending event, or None when empty."""
        self._discard_cancelled_head()
        return self._heap[0][0] if self._heap else None

    def at(self, when_s: float, callback: Callable[..., Any], *args: Any) -> EventHandle:
        """Schedule a callback at an absolute virtual timestamp and return its handle."""
        if isinstance(when_s, bool) or not math.isfinite(when_s):
            raise ValueError("event timestamp must be finite")
        target = float(when_s)
        if target < self.clock._now:
            raise ValueError("cannot schedule an event in the past")
        seq = next(self._sequence)
        handle = EventHandle(target, seq, callback, args)
        heapq.heappush(self._heap, (target, seq, handle))
        self._active_count += 1
        return handle

    def _at_fast(self, target: float, callback: Callable[..., Any], *args: Any) -> EventHandle:
        """Schedule a callback at a pre-validated timestamp `>= clock.now`."""
        seq = next(self._sequence)
        handle = EventHandle(target, seq, callback, args)
        heapq.heappush(self._heap, (target, seq, handle))
        self._active_count += 1
        return handle

    def after(self, delay_s: float, callback: Callable[..., Any], *args: Any) -> EventHandle:
        """Schedule a callback after a nonnegative delay and return its handle."""
        if isinstance(delay_s, bool) or not math.isfinite(delay_s) or delay_s < 0.0:
            raise ValueError("event delay must be finite and nonnegative")
        return self._at_fast(self.clock._now + float(delay_s), callback, *args)

    def cancel(self, handle: EventHandle | None) -> None:
        """Cancel a handle if present and decrement the active event count once."""
        if handle is not None and not handle.cancelled:
            handle.cancelled = True
            handle.args = ()
            self._active_count = max(0, self._active_count - 1)

    def step(self) -> bool:
        """Run the next pending event and return True if an event ran."""
        self._discard_cancelled_head()
        if not self._heap:
            return False
        when_s, _, handle = heapq.heappop(self._heap)
        self._active_count = max(0, self._active_count - 1)
        self.clock._now = when_s
        self.executed_events += 1
        args = handle.args
        handle.args = ()
        handle.callback(*args)
        return True

    def run_until(self, until_s: float) -> int:
        """Run events scheduled through `until_s`, advance the clock, and return the count."""
        if isinstance(until_s, bool) or not math.isfinite(until_s) or until_s < self.clock._now:
            raise ValueError("until_s must be finite and at least the current clock time")
        limit = float(until_s)
        ran = 0
        while True:
            self._discard_cancelled_head()
            if not self._heap or self._heap[0][0] > limit:
                break
            when_s, _, handle = heapq.heappop(self._heap)
            self._active_count = max(0, self._active_count - 1)
            self.clock._now = when_s
            self.executed_events += 1
            ran += 1
            args = handle.args
            handle.args = ()
            handle.callback(*args)
        if self.clock._now < limit:
            self.clock._now = limit
        return ran

    def run(self, *, max_events: int | None = None) -> int:
        """Run pending events until the queue drains and return the executed event count."""
        if max_events is not None and max_events < 0:
            raise ValueError("max_events must be nonnegative")
        heap = self._heap
        heappop = heapq.heappop
        clock = self.clock
        ran = 0
        while heap:
            when_s, _, handle = heappop(heap)
            if handle.cancelled:
                self._active_count = max(0, self._active_count - 1)
                continue
            if max_events is not None and ran >= max_events:
                heapq.heappush(heap, (when_s, handle.sequence, handle))
                raise RuntimeError(f"event loop exceeded max_events={max_events}")
            if self._active_count > 0:
                self._active_count -= 1
            clock._now = when_s
            self.executed_events += 1
            ran += 1
            args = handle.args
            handle.args = ()
            handle.callback(*args)
        return ran

    def _discard_cancelled_head(self) -> None:
        while self._heap and self._heap[0][2].cancelled:
            heapq.heappop(self._heap)
            self._active_count = max(0, self._active_count - 1)
