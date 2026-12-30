"""Serving policy settings."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

from .retry import RetryPolicy

MIN_JOURNAL_BYTES = 1024 * 1024
_LABEL = r"[a-z0-9]([-a-z0-9]*[a-z0-9])?"
_HOST = re.compile(rf"{_LABEL}(\.{_LABEL})*")
_HEADER = re.compile(r"[a-z][a-z0-9-]*")
_ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]*")


def check_media_domains(name: str, value: Any) -> None:
    """Validate that `value` is a list of bare lowercase hostnames."""
    if not isinstance(value, list) or not all(
        isinstance(host, str) and _HOST.fullmatch(host) for host in value
    ):
        raise ValueError(f"{name} must be a list of lowercase host names without a scheme or port")


@dataclass(frozen=True)
class ServingPolicy:
    """Queue, retry, payload size, prefill lending, and media policy settings."""

    queue_capacity: int = 0
    queue_timeout_s: float = 0.0
    max_attempts: int = 2
    retry_base_s: float = 0.1
    retry_cap_s: float = 1.0
    retry_budget: int = 10
    retry_replenish: float = 0.1
    max_request_bytes: int = 4 * 1024 * 1024
    max_response_bytes: int = 16 * 1024 * 1024
    max_journal_bytes: int = 256 * 1024 * 1024
    prefill_on_decode: bool = False
    media_domains: list[str] = field(default_factory=list)
    media_min_pixels: int = 0
    media_max_pixels: int = 0
    priority_header: str = ""
    priority_auth_env: str = ""
    p1_queue_capacity: int = 0
    p1_queue_timeout_s: float = 0.0
    p1_max_pressure: float = 0.0
    p2_queue_capacity: int = 0
    p2_queue_timeout_s: float = 0.0
    p2_max_pressure: float = 0.0

    def validate(self) -> None:
        """Validate all serving policy fields and raise `ValueError` on invalid settings."""
        for name in (
            "queue_capacity",
            "p1_queue_capacity",
            "p2_queue_capacity",
            "retry_budget",
            "media_min_pixels",
            "media_max_pixels",
        ):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"serving.{name} must be a nonnegative integer")
        if type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 3:
            raise ValueError("serving.max_attempts must be an integer between 1 and 3")
        for name in ("max_request_bytes", "max_response_bytes", "max_journal_bytes"):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise ValueError(f"serving.{name} must be a positive integer")
        if self.max_journal_bytes < MIN_JOURNAL_BYTES:
            raise ValueError(f"serving.max_journal_bytes must be at least {MIN_JOURNAL_BYTES}")
        for name in (
            "queue_timeout_s",
            "p1_queue_timeout_s",
            "p1_max_pressure",
            "p2_queue_timeout_s",
            "p2_max_pressure",
            "retry_base_s",
            "retry_cap_s",
            "retry_replenish",
        ):
            value = getattr(self, name)
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError(f"serving.{name} must be finite and nonnegative")
        if self.queue_capacity and self.queue_timeout_s <= 0:
            raise ValueError("serving.queue_capacity requires positive serving.queue_timeout_s")
        if self.p1_queue_capacity and self.p1_queue_timeout_s <= 0 and self.queue_timeout_s <= 0:
            raise ValueError(
                "serving.p1_queue_capacity requires positive serving.p1_queue_timeout_s "
                "or serving.queue_timeout_s"
            )
        if self.p2_queue_capacity and self.p2_queue_timeout_s <= 0 and self.queue_timeout_s <= 0:
            raise ValueError(
                "serving.p2_queue_capacity requires positive serving.p2_queue_timeout_s "
                "or serving.queue_timeout_s"
            )
        if 0 < self.p1_max_pressure < self.p2_max_pressure:
            raise ValueError("serving.p2_max_pressure must not exceed serving.p1_max_pressure")
        if type(self.priority_header) is not str or (
            self.priority_header and not _HEADER.fullmatch(self.priority_header)
        ):
            raise ValueError(
                "serving.priority_header must be empty or a lowercase HTTP header name"
            )
        if type(self.priority_auth_env) is not str or (
            self.priority_auth_env and not _ENV_NAME.fullmatch(self.priority_auth_env)
        ):
            raise ValueError(
                "serving.priority_auth_env must be empty or an uppercase environment variable name"
            )
        if self.retry_base_s <= 0 or self.retry_cap_s < self.retry_base_s:
            raise ValueError("serving retry delays require 0 < retry_base_s <= retry_cap_s")
        if self.retry_replenish > 1:
            raise ValueError("serving.retry_replenish must not exceed one credit per request")
        if type(self.prefill_on_decode) is not bool:
            raise ValueError("serving.prefill_on_decode must be a boolean")
        check_media_domains("serving.media_domains", self.media_domains)
        if 0 < self.media_max_pixels < self.media_min_pixels:
            raise ValueError(
                f"serving.media_max_pixels {self.media_max_pixels} is below "
                f"serving.media_min_pixels {self.media_min_pixels}"
            )

    def priority_enabled(self) -> bool:
        """Return True when any multi-priority tagging, queue, or pressure gate is configured."""
        return bool(
            self.priority_header
            or self.priority_auth_env
            or self.p1_queue_capacity
            or self.p2_queue_capacity
            or self.p1_max_pressure
            or self.p2_max_pressure
        )

    def total_queue_capacity(self) -> int:
        """Return total admission queue slots across P0, P1, and P2 classes."""
        return self.queue_capacity + self.p1_queue_capacity + self.p2_queue_capacity

    def queue_capacity_for(self, priority: str) -> int:
        """Return the admission queue slot limit for `priority`."""
        if priority == "P1":
            return self.p1_queue_capacity
        if priority == "P2":
            return self.p2_queue_capacity
        return self.queue_capacity

    def queue_timeout_for(self, priority: str) -> float:
        """Return the queue wait timeout in seconds for `priority`."""
        if priority == "P1":
            return self.p1_queue_timeout_s or self.queue_timeout_s
        if priority == "P2":
            return self.p2_queue_timeout_s or self.queue_timeout_s
        return self.queue_timeout_s

    def max_pressure_for(self, priority: str) -> float | None:
        """Return the pool-pressure admission ceiling for `priority`, or None when unbounded."""
        if priority == "P1" and self.p1_max_pressure > 0:
            return self.p1_max_pressure
        if priority == "P2" and self.p2_max_pressure > 0:
            return self.p2_max_pressure
        return None

    def retry_policy(self) -> RetryPolicy:
        """Build a `RetryPolicy` from the configured attempt limit and backoff bounds."""
        return RetryPolicy(self.max_attempts, self.retry_base_s, self.retry_cap_s)
