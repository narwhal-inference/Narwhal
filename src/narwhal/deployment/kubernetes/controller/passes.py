"""Reconciliation pass state, outcome records, and status message truncation."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from ...pipeline.runner.contract import Stop

MESSAGE_MAX = 32768


def message(text: str) -> str:
    """Truncate `text` to the maximum status message length."""
    return text if len(text) <= MESSAGE_MAX else text[: MESSAGE_MAX - 3] + "..."


@dataclass
class Pass:
    """Active reconciliation pass with input digests and cancellation handle."""

    key: str
    uid: str
    generation: int
    digests: dict[str, str]
    stop: Stop = field(default_factory=Stop)


@dataclass
class Outcome:
    """Reconciliation pass outcome covering stalled, retrying, stopping, or stopped state."""

    stalled: tuple[str, str] | None = None
    not_ready: str = "Stalled"
    retrying: str | None = None
    stopping: bool = False
    stopped: bool = False


def outcome_line(outcome: Outcome) -> tuple[int, str]:
    """Format `(log_level, summary_line)` for `outcome`."""
    if outcome.stalled is not None:
        return logging.WARNING, f"stalled: {outcome.stalled[1]}"
    if outcome.stopped:
        return logging.INFO, "the fleet is stopped"
    if outcome.stopping:
        return logging.INFO, "the fleet stops"
    if outcome.retrying:
        return logging.WARNING, f"retrying: {outcome.retrying}"
    return logging.INFO, "passed"


@dataclass
class Said:
    """Last logged lines for a fleet with timestamp and suppressed repeat count."""

    lines: tuple[str, ...]
    at: float
    quiet: int = 0


@dataclass
class PassNotes:
    """Start timestamp, activity flag, and diagnostic notes for the active pass."""

    started: float
    ran: bool = False
    notes: list[str] = field(default_factory=list)
