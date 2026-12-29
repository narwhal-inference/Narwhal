"""Transient failure classification, jittered backoff, and shared retry budget."""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction

import httpx

from ..engines.client import EngineError
from ..engines.connector import HandoffExpired
from ..engines.wire import local_resource_failure
from .outcomes import NoBuildDecode


def transient(exc: BaseException) -> bool:
    """Return True when `exc` is a transient failure that may succeed on retry."""
    if isinstance(exc, HandoffExpired | NoBuildDecode):
        return True
    if local_resource_failure(exc):
        return False
    if isinstance(exc, EngineError):
        return exc.status in (408, 429, 500, 502, 503, 504)
    if isinstance(exc, httpx.PoolTimeout):
        return False
    return isinstance(exc, httpx.NetworkError | httpx.TimeoutException | httpx.RemoteProtocolError)


@dataclass(frozen=True)
class RetryPolicy:
    """Attempt limit and exponential backoff bounds for request retries."""

    max_attempts: int = 2
    base_delay_s: float = 0.1
    max_delay_s: float = 1.0

    def delay(self, attempts: int, random_value: Callable[[], float] = random.random) -> float:
        """Compute the jittered backoff delay in seconds before the next attempt."""
        return random_value() * min(self.max_delay_s, self.base_delay_s * 2 ** (attempts - 1))


class RetryBudget:
    """Shared credit pool that bounds retries across requests."""

    def __init__(self, capacity: int, replenish: float) -> None:
        self.capacity = capacity
        self.replenish = Fraction(str(replenish))
        self._available = Fraction(capacity)
        self.reserved = 0
        self.spent = 0
        self.denied = 0

    @property
    def available(self) -> float:
        """Unreserved retry credits currently available."""
        return float(self._available - self.reserved)

    def reserve(self) -> bool:
        """Reserve one retry credit and return True when a credit was available."""
        if self._available - self.reserved < 1:
            self.denied += 1
            return False
        self.reserved += 1
        return True

    def spend(self) -> None:
        """Consume one reserved credit when the router dispatches the retry."""
        self.reserved -= 1
        self._available -= 1
        self.spent += 1

    def release(self) -> None:
        """Release an unused reserved credit back to the pool."""
        self.reserved -= 1

    def succeeded(self) -> None:
        """Replenish the credit pool when a request starts output or completes."""
        self._available = min(Fraction(self.capacity), self._available + self.replenish)


def leg_failure_reason(exc: BaseException) -> str | None:
    """Classify the engine fault for a failed leg, or return None for a client 4xx error."""
    if local_resource_failure(exc):
        return "local_resource"
    if isinstance(exc, EngineError):
        status = exc.status
        if 400 <= status < 500 and status not in (408, 429):
            return None
        return "overloaded" if status in (408, 429) else "engine_error"
    if isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout):
        return "engine_dead"
    if isinstance(exc, httpx.PoolTimeout):
        return "local_pool"
    if isinstance(exc, httpx.TimeoutException | TimeoutError):
        return "timeout"
    return "engine_dead"
