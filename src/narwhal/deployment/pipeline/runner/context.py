"""Execution context passed to each stage action."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..run_record import (
    key,
)

if TYPE_CHECKING:
    from .run import Run


class StageContext:
    """Run handle passed to the action for a single stage instance."""

    def __init__(
        self,
        run: Run,
        stage: str,
        instance: str,
        attempt: int,
        directory: Path,
        previous: Mapping[str, Any] | None,
    ) -> None:
        self._run = run
        self.stage = stage
        self.instance = instance
        self.attempt = attempt
        self.directory = directory
        self.run_directory = run.directory
        self.run_id: str = run.record["run_id"]
        self.previous = previous

    @property
    def resumed(self) -> bool:
        """True when this attempt resumes an interrupted attempt."""
        return self.previous is not None and self.previous["attempt"] == self.attempt

    @property
    def cancelled(self) -> bool:
        """True when cancellation was requested for this stage."""
        stop = self._run.stop
        return stop is not None and stop.cancelled(self.stage)

    def record_jobs(self, names: Sequence[str]) -> None:
        """Record the Kubernetes Jobs created by this attempt."""
        self._run.records.record_jobs(key(self.stage, self.instance), names)

    def record_job_uid(self, name: str, uid: str) -> None:
        """Record the Kubernetes UID of a Job created by this attempt."""
        self._run.records.record_job_uid(key(self.stage, self.instance), name, uid)

    @property
    def job_uids(self) -> dict[str, str]:
        """Mapping of Job name to recorded Kubernetes UID for this attempt."""
        return dict(self._run.record["stages"][key(self.stage, self.instance)]["job_uids"])

    @property
    def stale_jobs(self) -> tuple[str, ...]:
        """Job names from prior attempts that have not been deleted yet."""
        return tuple(self._run.record["stages"][key(self.stage, self.instance)]["stale_jobs"])

    def jobs_deleted(self, names: Sequence[str]) -> None:
        """Remove deleted Job names from this stage's stale Job list."""
        self._run.records.jobs_deleted(key(self.stage, self.instance), names)

    def sibling(self, instance: str) -> Mapping[str, Any] | None:
        """Return the run record entry for another instance of this stage, if present."""
        return self._run.record["stages"].get(key(self.stage, instance))

    def forget(self, stage: str, instance: str = "") -> None:
        """Remove the run record entry for a departed stage instance."""
        self._run.records.forget(stage, instance)

    def product(self, fact: str, instance: str = "") -> Any:
        """Return the recorded value of `fact` produced by an upstream stage."""
        producer = self._run.graph.producer(fact)
        if producer not in self._run.graph.upstream(self.stage):
            raise ValueError(f"{self.stage} does not run after {producer}, which produces {fact}")
        return self._run.values[key(fact, instance)]

    def outputs(self, stage: str, instance: str = "") -> Path:
        """Return the attempt output directory for an upstream stage instance."""
        if stage not in self._run.graph.upstream(self.stage):
            raise ValueError(f"{self.stage} does not run after {stage}")
        return self._run.directory / self._run.record["stages"][key(stage, instance)]["directory"]

    def input_digest(self, name: str) -> str:
        """Return the keyed digest of run input `name` scoped to this stage instance."""
        spec = self._run.graph.stages[self.stage]
        return self._run.keyed_digest(self._run.inputs[name].digest_for(spec.scope, self.instance))

    def held_instances(self, stage: str) -> tuple[str, ...]:
        """Return instance names of `stage` whose recorded results held in this run."""
        return tuple(
            decision.key.partition("[")[2].rstrip("]")
            for decision in self._run.decisions
            if not decision.ran and decision.key.partition("[")[0] == stage
        )
