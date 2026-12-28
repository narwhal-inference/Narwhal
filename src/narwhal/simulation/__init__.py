"""Discrete-event simulation of fleet placement, prefix residency, and role control."""

from __future__ import annotations

from .cache import SimulatedPrefixCache
from .clock import EventHandle, EventLoop, VirtualClock
from .engine import (
    RequestOutcome,
    SimAdmissionQueue,
    SimulationConfig,
    SimulationResult,
    SplitSample,
    VirtualEnginePool,
)
from .traces import (
    TRACE_FORMATS,
    DomainCheck,
    PhaseSpec,
    TraceArrival,
    WorkloadShape,
    check_request_domain,
    filter_in_domain,
    generate_shape,
    parse_shape,
    parse_window,
    read_trace,
    request_domain_violation,
    transform_arrivals,
)

__all__ = [
    "TRACE_FORMATS",
    "DomainCheck",
    "EventHandle",
    "EventLoop",
    "PhaseSpec",
    "RequestOutcome",
    "SimAdmissionQueue",
    "SimulatedPrefixCache",
    "SimulationConfig",
    "SimulationResult",
    "SplitSample",
    "TraceArrival",
    "VirtualClock",
    "VirtualEnginePool",
    "WorkloadShape",
    "check_request_domain",
    "filter_in_domain",
    "generate_shape",
    "parse_shape",
    "parse_window",
    "read_trace",
    "request_domain_violation",
    "transform_arrivals",
]
