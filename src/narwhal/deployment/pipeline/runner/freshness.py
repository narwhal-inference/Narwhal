"""Stage freshness checks across outputs, inputs, upstream products, and live probes."""

from __future__ import annotations

import json
import re
import stat
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from narwhal.contracts import canonical_digest
from narwhal.files import regular_file_digest

from .. import run_record
from ..graph import INPUT, LIVE, PRODUCT, Fact, Rerun, Stage
from ..run_record import (
    INTERRUPTED,
    INVALIDATED,
    PASSED,
    key,
)
from .contract import (
    Held,
    Refreshed,
    Unobserved,
)

if TYPE_CHECKING:
    from .run import Run

_NODE_VAR = re.compile(r"^NARWHAL_NODE_[0-9]+_")


def refresh_identity(
    entry: dict[str, Any], fact_key: str, fact: str, value: Any, observed: float
) -> None:
    """Update a stage entry with the new identity of a restarted live process."""
    value = json.loads(json.dumps(value))
    old = entry["products"][fact]
    entry["products"][fact] = value
    entry["observed_at"][fact] = observed
    if fact_key in entry["input_digests"]:
        entry["input_digests"][fact_key] = canonical_digest(value)
    if not isinstance(old, Mapping) or not isinstance(value, Mapping):
        return
    for index, process in enumerate(entry["processes"]):
        if {name: item for name, item in process.items() if name != "name"} == old:
            entry["processes"][index] = {"name": process["name"], **value}


class Freshness:
    """Evaluator comparing recorded stage entries against current inputs and live probes."""

    def __init__(self, run: Run) -> None:
        self.run = run

    def reasons(self, spec: Stage, instance: str, previous: Mapping[str, Any] | None) -> list[str]:
        """Return reasons a stage instance must rerun, or an empty list when it holds."""
        if previous is None:
            return ["no attempt yet"]
        if previous["status"] == INVALIDATED:
            return [previous["invalidation"]]
        if previous["status"] != PASSED:
            return [f"attempt {previous['attempt']} {previous['status']}"]
        changed = [output["path"] for output in previous["outputs"] if not self._matches(output)]
        if changed and not self.run.dry:
            self._invalidate_later(spec, instance)
        reasons = [f"output {path} changed" for path in changed]
        if previous["definition"] != self.run.graph.definition(spec.name):
            return [*reasons, "the stage definition changed"]
        refreshed = {"input_digests": dict(previous["input_digests"])}
        for fact in spec.produces:
            if self.run.graph.facts[fact].kind == LIVE:
                fact_key = key(fact, instance)
                if self.fresh(previous, fact):
                    self.run.values[fact_key] = previous["products"][fact]
                    continue
                try:
                    current = self.run.probe(fact, instance, previous["products"][fact])
                except Exception as error:
                    error.add_note(f"live check of {fact_key} for {key(spec.name, instance)}")
                    raise
                if isinstance(current, Held):
                    self.run.values[fact_key] = previous["products"][fact]
                    if not self.run.dry:
                        entry = self.run.record["stages"][key(spec.name, instance)]
                        entry["observed_at"].pop(fact, None)
                    continue
                if isinstance(current, Unobserved):
                    if self.run.dry:
                        self.run.unobserved.setdefault(key(spec.name, instance), []).append(
                            fact_key
                        )
                        current = current.value
                    else:
                        current = None
                if isinstance(current, Refreshed) and not current.checked:
                    if self.run.dry:
                        self.run.notes.append(
                            f"{fact_key} restarted; run checks it first and reruns "
                            f"{key(spec.name, instance)} if the check fails"
                        )
                    else:
                        current = None
                if isinstance(current, Refreshed):
                    current = json.loads(json.dumps(current.value))
                    if self.run.dry:
                        if fact_key in refreshed["input_digests"]:
                            refreshed["input_digests"][fact_key] = canonical_digest(current)
                    else:
                        with self.run.writing():
                            entry = self.run.record["stages"][key(spec.name, instance)]
                            refresh_identity(
                                entry, fact_key, fact, current, self.run.runner.clock()
                            )
                            run_record.write(self.run.directory, self.run.record)
                elif current is not None and not self.run.dry:
                    observed = self.run.record["stages"][key(spec.name, instance)]["observed_at"]
                    if canonical_digest(current) == canonical_digest(previous["products"][fact]):
                        observed[fact] = self.run.runner.clock()
                    else:
                        observed.pop(fact, None)
                self.run.values[fact_key] = current
                if current is None:
                    reasons.append(f"{fact_key} is gone")
        current_digests = self.digests(spec, instance, waiting=True)
        recorded = previous["input_digests"] if not self.run.dry else refreshed["input_digests"]
        reasons += [
            f"{name} changed"
            for name in sorted((set(current_digests) | set(recorded)) - set(self.run.unknown))
            if current_digests.get(name) != recorded.get(name)
        ]
        return reasons

    def fresh(self, previous: Mapping[str, Any], fact: str) -> bool:
        """Return True when `fact` was observed within its configured maximum age."""
        limit = self.run.runner.max_age.get(fact)
        observed = previous["observed_at"].get(fact)
        if limit is None or observed is None:
            return False
        return 0 <= self.run.runner.clock() - observed < limit

    def _invalidate_later(self, spec: Stage, instance: str) -> None:
        reason = f"output of {key(spec.name, instance)} changed"
        later = set(self.run.graph.downstream(spec.name))
        for entry in self.run.record["stages"].values():
            if (
                entry["stage"] in later
                and entry["status"] in (PASSED, INTERRUPTED)
                and (
                    self.run.graph.stages[entry["stage"]].scope != spec.scope
                    or entry["instance"] == instance
                )
            ):
                entry.update(status=INVALIDATED, invalidation=reason, failure=None)
        with self.run.writing():
            run_record.write(self.run.directory, self.run.record)

    def invalidate_others(self, spec: Stage, instance: str, previous: Mapping[str, Any]) -> None:
        """Invalidate sibling stage instances when a cross-instance product changes."""
        for fact, _ in self.run.graph.reruns_of(spec.name):
            if fact.kind != PRODUCT or self.run.graph.producer(fact.name) != spec.name:
                continue
            fact_key = key(fact.name, instance)
            if fact.name not in previous["products"] or canonical_digest(
                previous["products"][fact.name]
            ) == canonical_digest(self.run.values[fact_key]):
                continue
            for other in self.run.instances_of(spec):
                name = key(spec.name, other)
                entry = self.run.record["stages"].get(name)
                if (
                    other != instance
                    and name not in self.run.passed
                    and entry is not None
                    and entry["status"] == PASSED
                ):
                    entry.update(status=INVALIDATED, invalidation=f"{fact_key} changed")

    def digests(
        self, spec: Stage, instance: str, *, starting: bool = False, waiting: bool = False
    ) -> dict[str, str]:
        """Compute digests for every fact that triggers a rerun of `(spec, instance)`."""
        digests = {}
        for fact, rerun in self.run.graph.reruns_of(spec.name):
            if starting and fact.kind != INPUT and self.run.graph.producer(fact.name) == spec.name:
                continue
            try:
                sources = self._sources(fact, rerun, spec, instance)
            except (ValueError, KeyError, OSError):
                if not (
                    waiting
                    and self.run.dry
                    and self.run.graph.producer(fact.name) in self.run.pending
                ):
                    raise
                self.run.unknown.append(key(fact.name, "*"))
                continue
            for source in sources:
                fact_key = key(fact.name, source)
                if self.run.dry and fact.kind != INPUT and fact_key not in self.run.values:
                    self.run.unknown.append(fact_key)
                    continue
                digests[fact_key] = (
                    self.run.keyed_digest(
                        self.run.inputs[fact.name].digest_for(spec.scope, instance)
                    )
                    if fact.kind == INPUT
                    else canonical_digest(
                        self._fact_value(fact, self.run.values[fact_key], spec, instance)
                    )
                )
        return digests

    def _fact_value(self, fact: Fact, value: Any, spec: Stage, instance: str) -> Any:
        if not instance or not isinstance(value, Mapping):
            return value
        if fact.name == "topology" and "engines" in value and "derived" in value:
            engines = value["engines"]
            derived = value["derived"]
            if not isinstance(engines, list) or not isinstance(derived, Mapping):
                return value

            def engine_slice(role: str) -> dict[str, Any]:
                prefix = f"NARWHAL_NODE_{role.removeprefix('engine-')}_"
                entry = next(
                    (
                        item
                        for item in engines
                        if isinstance(item, Mapping) and item.get("role") == role
                    ),
                    None,
                )
                scoped = {
                    name: item
                    for name, item in derived.items()
                    if not _NODE_VAR.match(str(name)) or str(name).startswith(prefix)
                }
                return {"engine": entry, "derived": scoped}

            if spec.scope in ("E", "G"):
                return engine_slice(instance)
            if spec.scope == "H":
                if self._is_router_host(instance):
                    return value
                roles = sorted(
                    str(item["role"])
                    for item in engines
                    if isinstance(item, Mapping) and item.get("machine") == instance
                )
                return {role: engine_slice(role) for role in roles}
            if spec.scope == "X" and "-to-" in instance:
                src, _, dst = instance.partition("-to-")
                return {
                    host_id: {
                        role: engine_slice(role)
                        for role in sorted(
                            str(item["role"])
                            for item in engines
                            if isinstance(item, Mapping) and item.get("machine") == host_id
                        )
                    }
                    for host_id in (src, dst)
                }
        if fact.name == "staged_model" and "hosts" in value:
            staged_engines = value.get("engines")
            if (
                spec.scope in ("E", "G")
                and isinstance(staged_engines, Mapping)
                and instance in staged_engines
            ):
                return {
                    "tree_sha256": value.get("tree_sha256"),
                    "engine": staged_engines[instance],
                }
            staged_hosts = value.get("hosts")
            if (
                spec.scope == "H"
                and not self._is_router_host(instance)
                and isinstance(staged_hosts, Mapping)
                and instance in staged_hosts
            ):
                return {
                    "tree_sha256": value.get("tree_sha256"),
                    "host": staged_hosts[instance],
                }
        return value

    def _is_router_host(self, instance: str) -> bool:
        try:
            return instance in self.run.instances("R")
        except (ValueError, KeyError):
            return True

    def _sources(self, fact: Fact, rerun: Rerun, spec: Stage, instance: str) -> tuple[str, ...]:
        if fact.kind == INPUT:
            return ("",)
        if fact.kind == PRODUCT and self.run.graph.producer(fact.name) == spec.name:
            return ()
        sources = self.run.fact_instances(fact)
        if rerun.via is not None:
            target = self.run.graph.relations[rerun.via].target
            matched = []
            for source in sources:
                related = tuple(self.run.runner.topology.related(rerun.via, source))
                if unknown := set(related) - set(self.run.instances(target)):
                    raise ValueError(f"relation {rerun.via} names unknown {target} {unknown}")
                if instance in related:
                    matched.append(source)
            return tuple(matched)
        if rerun.every or fact.scope != spec.scope:
            return sources
        return (instance,) if instance in sources else ()

    def _matches(self, output: Mapping[str, Any]) -> bool:
        path = self.run.directory / output["path"]
        try:
            info = path.lstat()
        except FileNotFoundError:
            return False
        return (
            stat.S_ISREG(info.st_mode)
            and info.st_size == output["size"]
            and f"{stat.S_IMODE(info.st_mode):04o}" == output["mode"]
            and self.run.keyed_digest("sha256:" + regular_file_digest(path))
            == output["hmac_sha256"]
        )
