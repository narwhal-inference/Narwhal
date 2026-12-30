"""Shared request phases, engine roles, and scheduler state models."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

LEG_CONNECTION = "connection"
LEG_TIMEOUT = "timeout"
LEG_OVERLOAD = "overload"
LEG_INFERENCE_STATUS = "inference_status"
LEG_KV_HANDOFF = "kv_handoff"
LEG_STREAM = "stream"
LIVENESS = "liveness"
LEG_CLASSES = (
    LEG_CONNECTION,
    LEG_TIMEOUT,
    LEG_OVERLOAD,
    LEG_INFERENCE_STATUS,
    LEG_KV_HANDOFF,
    LEG_STREAM,
)
FAILURE_CLASSES = (*LEG_CLASSES, LIVENESS)
PRIORITIES = ("P0", "P1", "P2")
PRIORITY_RANK = {"P0": 0, "P1": 1, "P2": 2}


class Phase(StrEnum):
    """Execution phase of an inference request."""

    PREFILL = "prefill"
    DECODE = "decode"


class Role(StrEnum):
    """Serving role assigned to an engine."""

    PREFILL = "prefill"
    DECODE = "decode"


class RoleModel(StrEnum):
    """Component that controls engine role switches (`fixed`, `router`, or `engine`)."""

    FIXED = "fixed"
    ROUTER = "router"
    ENGINE = "engine"


@dataclass
class Request:
    """In-flight request state tracked by the scheduler across prefill and decode."""

    rid: str
    input_len: int
    phase: Phase = Phase.PREFILL
    prefill_instance: str | None = None
    output_len: int = 0
    wanted_len: int = 0
    arrived_at: float | None = None
    cached_tokens: dict[str, int] = field(default_factory=dict)
    cache_sequences: dict[str, int] = field(default_factory=dict)
    cache_identities: dict[str, dict[int, list[bytes]]] = field(default_factory=dict)
    cache_checked_at: float | None = None
    cache_placement: dict[str, Any] | None = None
    demand_arrival: Any = None
    borrowed: bool = False
    single_leg: bool = False
    host_cached_tokens: dict[str, int] = field(default_factory=dict)
    priority: str = "P0"

    @property
    def length(self) -> int:
        """Sum of input and output tokens for the request."""
        return self.input_len + self.output_len


@dataclass
class Instance:
    """Engine endpoint, active role, and in-flight prefill and decode requests."""

    iid: str
    url: str
    role: Role = Role.DECODE
    prefill: dict[str, Request] = field(default_factory=dict)
    decode: dict[str, Request] = field(default_factory=dict)
    node: str = ""

    def decode_tokens(self) -> int:
        """Return total tokens across all decode requests placed on the engine."""
        return sum(r.length for r in self.decode.values())

    def p2_decode_tokens(self) -> int:
        """Return total tokens across `P2` decode requests placed on the engine."""
        return sum(r.length for r in self.decode.values() if r.priority == "P2")

    def non_p2_decode_tokens(self) -> int:
        """Return total tokens across `P0` and `P1` decode requests placed on the engine."""
        return sum(r.length for r in self.decode.values() if r.priority != "P2")

    def prefill_tokens(self) -> int:
        """Return total tokens across all prefill requests placed on the engine."""
        return sum(r.length for r in self.prefill.values())
