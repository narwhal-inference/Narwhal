"""Data records for engine drains, membership counts, and readmission checks."""

from __future__ import annotations

from dataclasses import dataclass, field


class LifecycleError(ValueError):
    """Error raised when the router rejects a lifecycle operation."""

    pass


@dataclass
class DrainRecord:
    """Lifecycle state for one engine across drain, restart, and readmission."""

    iid: str
    state: str
    requested_at: float
    deadline_at: float
    restart_required: bool = True
    wave_id: str = ""
    old_process_start: float | None = None
    new_process_start: float | None = None
    error: str = ""
    checks: list[str] = field(default_factory=list)
    leaving: bool = False


JOIN_OUTCOMES = ("joined", "refused")
LEAVE_OUTCOMES = ("left", "refused", "cancelled")


@dataclass
class MembershipCounts:
    """Outcome counters for dynamic engine join and leave requests."""

    joins: dict[str, int] = field(default_factory=lambda: dict.fromkeys(JOIN_OUTCOMES, 0))
    leaves: dict[str, int] = field(default_factory=lambda: dict.fromkeys(LEAVE_OUTCOMES, 0))


@dataclass
class ValidationOutcome:
    """Per-engine passed checks, failures, and process start times from validation."""

    starts: dict[str, float] = field(default_factory=dict)
    checks: dict[str, list[str]] = field(default_factory=dict)
    failures: dict[str, list[str]] = field(default_factory=dict)
    fabric: dict[str, int] = field(default_factory=dict)
    local: dict[str, int] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        """Overall pass status with zero engine failures."""
        return not self.failures

    @property
    def inconclusive(self) -> bool:
        """Status when every failed check hit router resource exhaustion."""
        return bool(self.failures) and all(
            len(failures) == self.local.get(iid, 0) for iid, failures in self.failures.items()
        )

    def ok(self, iid: str, message: str) -> None:
        """Record a passed validation check for an engine."""
        self.checks.setdefault(iid, []).append(message)

    def fail(self, iid: str, message: str) -> None:
        """Record a failed validation check for an engine."""
        self.failures.setdefault(iid, []).append(message)

    def fail_local(self, iid: str, message: str) -> None:
        """Record a check skipped due to router local resource exhaustion."""
        self.fail(iid, f"{message} (router out of local resources)")
        self.local[iid] = self.local.get(iid, 0) + 1

    def fail_fabric(self, iid: str, message: str) -> None:
        """Record a KV transfer-fabric handoff failure for an engine."""
        self.fail(iid, message)
        self.fabric[iid] = self.fabric.get(iid, 0) + 1

    def fabric_only(self, iid: str) -> bool:
        """Return True when every failure recorded for `iid` is a fabric failure."""
        failures = self.failures.get(iid, [])
        return bool(failures) and len(failures) == self.fabric.get(iid, 0)
