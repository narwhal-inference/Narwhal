"""Data types, exceptions, and protocols shared by the pipeline runner."""

from __future__ import annotations

import os
import stat
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from narwhal.contracts import canonical_digest
from narwhal.files import regular_file_digest

from ...launch_engine.evidence import CheckFailed
from ...provision.reuse import Check as ReuseCheck
from .. import run_record
from ..graph import Stage
from ..run_record import (
    TIMEOUT,
    key,
)

if TYPE_CHECKING:
    from .context import StageContext


@dataclass(frozen=True)
class Input:
    """Digest, source label, and optional per-instance digests for a run input."""

    digest: str
    source: str
    instances: Mapping[str, str] = field(default_factory=dict)

    def digest_for(self, scope: str, instance: str) -> str:
        """Return the input digest scoped to `(scope, instance)`, or the global digest."""
        if instance:
            scoped = self.instances.get(f"{scope}:{instance}")
            if scoped is not None:
                return scoped
        return self.digest

    @classmethod
    def value(
        cls,
        value: Any,
        source: str,
        *,
        instances: Mapping[str, Any] | None = None,
    ) -> Input:
        """Build an `Input` by hashing `value` and optional per-instance slices."""
        sliced = (
            {name: canonical_digest(item) for name, item in instances.items()} if instances else {}
        )
        return cls(canonical_digest(value), source, sliced)

    @classmethod
    def file(cls, path: Path) -> Input:
        """Build an `Input` from the SHA-256 digest of a regular file."""
        return cls("sha256:" + regular_file_digest(path), str(path))


@dataclass(frozen=True)
class Outcome:
    """Products, supervised processes, and live output paths from a stage action."""

    products: Mapping[str, Any] = field(default_factory=dict)
    processes: tuple[Mapping[str, Any], ...] = ()
    live: tuple[Path, ...] = ()


@dataclass(frozen=True)
class Command:
    """Stage action that runs a local command under supervision."""

    argv: Callable[[StageContext], Sequence[str]]
    env: Callable[[StageContext], Mapping[str, str]] | None = None
    timeout: float | None = None
    default_timeout: float = 300
    outcome: Callable[[StageContext], Outcome] | None = None


@dataclass(frozen=True)
class Refreshed:
    """Probe result carrying a restarted process identity and its verification status."""

    value: Any
    checked: bool = True


@dataclass(frozen=True)
class Unobserved:
    """Probe result for a live fact that the probe did not observe."""

    value: Any


@dataclass(frozen=True)
class Held:
    """Probe result preserving a recorded live-fact value without re-observing it."""

    value: Any


@dataclass(frozen=True)
class Adoptable:
    """Stage action wrapper that can adopt in-flight work from an interrupted attempt."""

    action: Callable[[StageContext], Outcome | None]
    adopt: Callable[[Mapping[str, Any]], bool]

    def __call__(self, context: StageContext) -> Outcome | None:
        """Execute the wrapped stage action."""
        return self.action(context)


class Stop:
    """Thread-safe signal to halt a run between instances or cancel specific stages."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requested = False
        self._cancelled: set[str] = set()

    def request(self) -> None:
        """Request that the run stop before starting the next stage instance."""
        with self._lock:
            self._requested = True

    def cancel(self, *names: str) -> None:
        """Cancel the named stages and stop the run."""
        with self._lock:
            self._cancelled.update(names)
            self._requested = True

    @property
    def requested(self) -> bool:
        """True when a stop has been requested."""
        with self._lock:
            return self._requested

    def cancelled(self, stage: str) -> bool:
        """Return True when `stage` has been cancelled."""
        with self._lock:
            return stage in self._cancelled


class Cancelled(Exception):
    """Exception raised by a stage action when its stage is cancelled."""

    pass


class Interrupted(Exception):
    """Exception raised when a stage stops mid-attempt and remains resumable."""

    pass


def check_source(directory: Path, run: Path) -> None:
    """Validate that `directory` is a distinct, private prior run directory."""
    if directory.resolve() == run.resolve():
        raise ValueError(f"{directory} is the run directory itself, not an earlier run")
    if not directory.is_dir():
        raise ValueError(f"{directory} is not a run directory to reuse")
    check_directory(directory)


def check_directory(directory: Path) -> None:
    """Validate that `directory` and its run record belong solely to the current user."""
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError(f"{directory} must be a directory this user owns")
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise ValueError(
            f"{directory} has mode {stat.S_IMODE(info.st_mode):04o}, which lets other "
            "users in; run chmod 700 on it"
        )
    record = directory / run_record.RECORD
    if record.exists() or record.is_symlink():
        found = record.lstat()
        if not stat.S_ISREG(found.st_mode) or found.st_uid != os.getuid():
            raise ValueError(f"{record} must be a regular file this user owns")


Action = Callable[["StageContext"], "Outcome | None"] | Command


Probe = Callable[[str, Any], Any]


@dataclass(frozen=True)
class LiveCheck:
    """Liveness check result for one recorded live fact."""

    key: str
    stage: str
    state: str
    detail: str = ""


class Topology(Protocol):
    """Protocol providing scope instances, capabilities, and cross-scope relations."""

    def instances(self, scope: str) -> Sequence[str]:
        """Return instance names belonging to `scope`."""
        ...

    def capable(self, capability: str, instance: str) -> bool:
        """Return True when `instance` supports `capability`."""
        ...

    def related(self, relation: str, instance: str) -> Sequence[str]:
        """Return target instances linked from `instance` via `relation`."""
        ...


@dataclass(frozen=True)
class StaticTopology:
    """Fixed in-memory fleet topology for stage scheduling and testing."""

    scopes: Mapping[str, Sequence[str]]
    relations: Mapping[str, Mapping[str, Sequence[str]]] = field(default_factory=dict)
    capabilities: Mapping[str, Sequence[str]] = field(default_factory=dict)

    def instances(self, scope: str) -> Sequence[str]:
        """Return instance names belonging to `scope`."""
        if scope not in self.scopes:
            raise ValueError(f"topology has no instances for scope {scope}")
        return tuple(self.scopes[scope])

    def known(self, scope: str) -> bool:
        """Return True because all scopes in a static topology are known upfront."""
        return True

    def capable(self, capability: str, instance: str) -> bool:
        """Return True when `instance` supports `capability`."""
        if capability not in self.capabilities:
            raise ValueError(f"topology does not describe capability {capability}")
        return instance in self.capabilities[capability]

    def related(self, relation: str, instance: str) -> Sequence[str]:
        """Return target instances linked from `instance` via `relation`."""
        if instance not in self.relations.get(relation, {}):
            raise ValueError(f"topology relation {relation} has no entry for {instance}")
        return tuple(self.relations[relation][instance])


@dataclass(frozen=True)
class Decision:
    """Execution or skip decision for a stage instance, with reasons and reuse status."""

    key: str
    ran: bool
    reasons: tuple[str, ...]
    unobserved: tuple[str, ...] = ()
    reuse: ReuseCheck | None = None


def copied(decision: Decision) -> bool:
    """Return True when `decision` reuses verified evidence from an earlier run."""
    return decision.reuse is not None and decision.reuse.reusable


class Observer:
    """No-op base listener for stage lifecycle events during a run."""

    def begin(
        self,
        stages: Sequence[Stage],
        record: Mapping[str, Any],
        instances: Mapping[str, Sequence[str]],
    ) -> None:
        """Record run startup with ordered stages, the run record, and known instances."""
        pass

    def stage(self, name: str, instances: Sequence[str]) -> None:
        """Record that execution reached stage `name` with `instances`."""
        pass

    def decided(self, decision: Decision) -> None:
        """Record the scheduling decision for a stage instance."""
        pass

    def started(self, stage: str, instance: str, attempt: int) -> None:
        """Record the start of an attempt for a stage instance."""
        pass

    def passed(self, stage: str, instance: str) -> None:
        """Record that a stage instance passed."""
        pass

    def ended(self, stage: str, instance: str, status: str) -> None:
        """Record that a stage instance stopped with `status`."""
        pass


@dataclass(frozen=True)
class RunResult:
    """Outcome of a run or dry-run plan, including stage decisions and stale-lock metadata."""

    run_id: str
    decisions: tuple[Decision, ...]
    stale_lock: Mapping[str, Any] | None
    notes: tuple[str, ...] = ()
    stopped: bool = False


class StageFailed(RuntimeError):
    """Failure or timeout of a stage instance, with its record entry."""

    def __init__(self, key: str, record: Mapping[str, Any]) -> None:
        self.key = key
        self.record = record
        self.stale_lock: Mapping[str, Any] | None = None
        self.others: tuple[str, ...] = ()
        failure = record["failure"]
        detail = f"{failure['message']}; see {failure['recovery']}"
        super().__init__(f"{key} {record['status']}: {detail}")


def stage_result(
    entry: Mapping[str, Any], cause: BaseException | None = None
) -> tuple[str, str, int]:
    """Classify a non-passing stage entry into `(status, error_code, exit_code)`."""
    if entry["status"] == TIMEOUT:
        return "error", "stage_timeout", 4
    context = (entry.get("failure") or {}).get("context") or {}
    if (
        isinstance(cause, CheckFailed)
        or context.get("exit_status") == 1
        or "required_gbps" in context
    ):
        return "failed_gate", "gate_failed", 1
    return "error", "operation_failed", 4


class RunCancelled(KeyboardInterrupt):
    """Run cancellation triggered during a stage instance."""

    def __init__(self, key: str, record: Mapping[str, Any]) -> None:
        self.key = key
        self.record = record
        self.stale_lock: Mapping[str, Any] | None = None
        super().__init__(f"{key} cancelled; inspect {record['directory']}")


class Spent(RuntimeError):
    """Error indicating an upstream fact was invalidated and its producer must rerun."""

    def __init__(self, fact: str, instance: str, reason: str) -> None:
        self.fact = fact
        self.instance = instance
        super().__init__(f"{key(fact, instance)} is spent: {reason}")


class Restart(Exception):
    """Internal signal to restart stage traversal after upstream facts are spent."""

    def __init__(self, *facts: str) -> None:
        self.facts = facts
        super().__init__(", ".join(facts))


class Stopped(Exception):
    """Internal signal ending stage traversal after a stop request."""

    pass


class HelpersSurvived(RuntimeError):
    """Error raised when helper processes from an interrupted stage survive cleanup."""

    def __init__(self, key: str, survivors: Mapping[str, Any], holder: str) -> None:
        self.key = key
        self.survivors = survivors
        self.stale_lock: Mapping[str, Any] | None = None
        super().__init__(
            f"{key}: helper processes {dict(survivors)} of {holder} survived cleanup; "
            "stop them and run again"
        )
