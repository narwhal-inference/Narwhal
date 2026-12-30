"""First-token calibration evidence and fleet verification checks."""

from __future__ import annotations

import json
import math
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal, TypeGuard

import httpx

from narwhal.files import replace_private

from ..config import EngineContract, EngineSpec, FleetConfig
from ..engines.builds import NEXT, EngineBuilds
from ..engines.engine_key import EngineKey
from ..engines.validation import validation_pairs
from .generation import read_generation

MIN_OUTPUT_TOKENS = 2
MIN_SAMPLES_PER_GROUP = 10
# Increment when first-token calibration measurements change so deployments recalibrate.
METHOD_VERSION = 1

SCHEMA = "narwhal.first-token-calibration"
RECALIBRATE = "recalibrate with narwhal-check --calibrate-first-token"
BUILDS = "builds"
EngineLabel = Literal["measured", "reused", "uncalibrated"]


def group_key(row: Any) -> tuple[str, str, int] | None:
    """Extract `(producer, consumer, target_input_tokens)` from `row`, or return None."""
    if not isinstance(row, dict):
        return None
    source = row.get("producer")
    destination = row.get("consumer")
    target = row.get("target_input_tokens")
    if not isinstance(source, str) or not isinstance(destination, str) or type(target) is not int:
        return None
    return source, destination, target


def is_finite(value: Any) -> TypeGuard[float]:
    """Return True when `value` is a finite `int` or `float` (excluding `bool`)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


P99_FACTOR = 1.2
CANDIDATE_PAD_S = 0.5


def candidate_deadline(samples: list[float]) -> tuple[float, float, float]:
    """Compute the p99, maximum, and padded candidate deadline from completed timings."""
    if not samples or any(not math.isfinite(value) or value < 0 for value in samples):
        raise ValueError("candidate deadline requires finite completed timings")
    ordered = sorted(samples)
    p99 = ordered[math.ceil(0.99 * len(ordered)) - 1]
    maximum = ordered[-1]
    return p99, maximum, max(maximum, P99_FACTOR * p99) + CANDIDATE_PAD_S


def incremental_probe_problem(
    source: str,
    target: str,
    probe_elapsed_s: float,
    first_token_timeout_s: float,
) -> str | None:
    """Return an error when a single-peer probe exceeds `first_token_timeout_s`, else None."""
    if not is_finite(probe_elapsed_s) or probe_elapsed_s < 0:
        return f"fabric {source}->{target}: invalid probe duration {probe_elapsed_s!r}"
    if not is_finite(first_token_timeout_s) or first_token_timeout_s <= 0:
        return f"fabric {source}->{target}: invalid first_token_timeout_s {first_token_timeout_s!r}"
    if probe_elapsed_s > first_token_timeout_s:
        return (
            f"fabric {source}->{target}: probe took {probe_elapsed_s:.3f}s, "
            f"above engine.first_token_timeout_s {first_token_timeout_s:g}s"
        )
    return None


def incremental_probe_check(
    source: str,
    target: str,
    probe_elapsed_s: float,
    first_token_timeout_s: float,
) -> str:
    """Format a passed incremental single-peer probe timing check for `source -> target`."""
    return (
        f"fabric_budget_bound {source}->{target}: "
        f"{probe_elapsed_s:.3f}s <= {first_token_timeout_s:g}s"
    )


def evidence_problems(
    cfg: FleetConfig,
    document: dict[str, Any],
    *,
    engines: Sequence[EngineSpec] | None = None,
    contract: EngineContract | None = None,
    incremental_join_iids: Collection[str] = (),
) -> list[str]:
    """Validate `document` against `cfg`, `engines`, and `contract` and return any problems."""
    engines = cfg.engines if engines is None else engines
    contract = cfg.engine_contract if contract is None else contract
    exempt = set(incremental_join_iids) if contract is not None else set()
    base_engines = [spec for spec in engines if spec.iid not in exempt]
    problems: list[str] = []
    if document.get("schema") != SCHEMA or document.get("schema_version") != 1:
        return ["first-token calibration has an unknown schema or version"]
    if document.get("status") != "complete":
        problems.append("first-token calibration has failed, expired, or insufficient probes")
    problems.extend(
        f"first-token calibration {name} must be an empty list"
        for name in ("changed_generations", "generation_errors")
        if document.get(name) != []
    )
    if document.get("model") != cfg.model:
        problems.append("first-token calibration model differs from the fleet")
    if document.get("contract_fingerprint") != (contract.fingerprint() if contract else None):
        problems.append("first-token calibration engine contract differs from the fleet")
    if exempt and not base_engines:
        problems.append("first-token calibration requires at least one calibrated base engine")
    expected = {spec.iid: spec.url for spec in base_engines}
    all_expected = {spec.iid: spec.url for spec in engines}
    urls = document.get("engine_urls")
    recorded = urls if isinstance(urls, dict) else {}
    if missing := [iid for iid in expected if iid not in recorded]:
        problems.append(f"first-token calibration has no samples for {', '.join(missing)}")
    if moved := [
        iid for iid, url in all_expected.items() if iid in recorded and recorded[iid] != url
    ]:
        problems.append(
            f"first-token calibration engine addresses differ from the fleet for {', '.join(moved)}"
        )
    captured = document.get("captured_at_unix")
    if not is_finite(captured) or captured <= 0:
        problems.append("first-token calibration has no valid capture time")
    starts = document.get("process_starts")
    if (
        not isinstance(starts, dict)
        or starts.keys() != (recorded.keys() if isinstance(urls, dict) else expected.keys())
        or not all(is_finite(start) and start > 0 for start in starts.values())
    ):
        problems.append(
            f"first-token calibration lacks a process start for each engine; {RECALIBRATE}"
        )
    duration = document.get("duration_s")
    if not is_finite(duration) or duration < 0:
        problems.append(f"first-token calibration lacks its run duration; {RECALIBRATE}")
    lengths = document.get("input_tokens")
    repeats = document.get("samples_per_group")
    if (
        not isinstance(lengths, list)
        or not lengths
        or any(type(value) is not int or value < 1 for value in lengths)
        or len(set(lengths)) != len(lengths)
        or type(repeats) is not int
        or repeats < MIN_SAMPLES_PER_GROUP
    ):
        problems.append(
            f"first-token calibration lacks at least {MIN_SAMPLES_PER_GROUP} samples per "
            "input length"
        )
        return problems
    expected_groups = {
        (src, dst, length)
        for src, dst in validation_pairs(list(base_engines), mesh=True)
        for length in lengths
    }
    groups = document.get("groups")
    attempts = document.get("attempts")
    if not isinstance(groups, list) or not isinstance(attempts, list):
        problems.append("first-token calibration has no group and raw-attempt records")
        return problems
    if any(
        isinstance(row, dict)
        and (
            "round" not in row
            or (row["round"] is not None and (type(row["round"]) is not int or row["round"] < 1))
        )
        for row in attempts
    ):
        problems.append(f"first-token calibration attempts lack round records; {RECALIBRATE}")
    completed = Counter(
        group_key(row)
        for row in attempts
        if isinstance(row, dict) and row.get("status") == "completed"
    )
    attempted = Counter(group_key(row) for row in attempts)
    if None in attempted:
        problems.append("first-token calibration has malformed raw attempts")
    timings: dict[tuple[str, str, int], list[float]] = {}
    attempt_indices: dict[tuple[str, str, int], set[int]] = {}
    for attempt in attempts:
        key = group_key(attempt)
        if key is None or attempt.get("status") != "completed":
            continue
        index = attempt.get("attempt")
        if type(index) is not int or not 1 <= index <= repeats:
            problems.append(f"first-token calibration group {key} has an invalid attempt index")
        else:
            attempt_indices.setdefault(key, set()).add(index)
        elapsed = attempt.get("first_token_seconds")
        if not is_finite(elapsed) or elapsed < 0:
            problems.append(f"first-token calibration group {key} has invalid raw timing")
            continue
        timings.setdefault(key, []).append(elapsed)
    actual_groups = set()
    group_candidates: list[float] = []
    for row in groups:
        if not isinstance(row, dict):
            problems.append("first-token calibration has a malformed group")
            continue
        key = group_key(row)
        if key is None:
            problems.append("first-token calibration has a malformed group key")
            continue
        actual_groups.add(key)
        if (
            row.get("failed") != 0
            or row.get("completed") != repeats
            or completed[key] != repeats
            or attempted[key] != repeats
        ):
            problems.append(f"first-token calibration group {key} has incomplete attempts")
        if len(attempt_indices.get(key, set())) != repeats:
            problems.append(
                f"first-token calibration group {key} lacks distinct attempt indices 1..{repeats}"
            )
        if timings.get(key):
            p99, maximum, calculated = candidate_deadline(timings[key])
            for name, expected_value in (
                ("p99_seconds", p99),
                ("maximum_seconds", maximum),
                ("candidate_deadline_s", calculated),
            ):
                observed = row.get(name)
                if not isinstance(observed, (int, float)) or not math.isclose(
                    observed, expected_value, rel_tol=1e-9, abs_tol=1e-9
                ):
                    problems.append(f"first-token calibration group {key} has incorrect {name}")
        value = row.get("candidate_deadline_s")
        if is_finite(value) and value > 0:
            group_candidates.append(value)
        else:
            problems.append(f"first-token calibration group {key} has no candidate deadline")
    if set(attempted) - {None} != actual_groups:
        problems.append("first-token calibration raw attempts do not match its groups")
    if len(groups) != len(actual_groups):
        problems.append("first-token calibration repeats a group")
    if any(src not in recorded or dst not in recorded for src, dst, _ in actual_groups):
        problems.append("first-token calibration has a group for an unrecorded engine")
    if exempt and not actual_groups:
        problems.append("first-token calibration has no measured pair groups")
    if not expected_groups <= actual_groups:
        problems.append(
            "first-token calibration does not cover every directed pair and input length"
        )
    candidate = document.get("candidate_deadline_s")
    if not is_finite(candidate) or candidate <= 0:
        problems.append("first-token calibration has no valid candidate deadline")
    elif cfg.first_token_timeout_s <= candidate:
        problems.append(
            f"engine.first_token_timeout_s {cfg.first_token_timeout_s:g}s is not above "
            f"measured calibration candidate {candidate:g}s; raise engine.first_token_timeout_s"
        )
    if group_candidates and candidate != max(group_candidates):
        problems.append("first-token calibration candidate differs from its measured groups")
    return problems


def build_evidence(
    document: dict[str, Any], contract: EngineContract | None
) -> dict[str, Any] | None:
    """Return the calibration entry matching `contract` at top level or under `builds`."""
    fingerprint = contract.fingerprint() if contract else None
    if document.get("contract_fingerprint") == fingerprint:
        return document
    parts = document.get(BUILDS)
    part = parts.get(fingerprint) if isinstance(parts, dict) and fingerprint else None
    return part if isinstance(part, dict) else None


def _read_document(path: Path) -> dict[str, Any] | str:
    """Read and parse a JSON calibration file, or return an error message."""
    try:
        document = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        return f"first-token calibration {path} is unreadable: {exc}"
    if not isinstance(document, dict):
        return f"first-token calibration {path} must be a JSON object"
    return document


def next_build_problem(
    cfg: FleetConfig, contract: EngineContract, engines: Sequence[EngineSpec]
) -> str:
    """Return any validation failure in the next-build calibration entry, or `""`."""
    path = cfg.first_token_calibration_path
    if path is None:
        return ""
    document = _read_document(path)
    if isinstance(document, str):
        return document
    fingerprint = contract.fingerprint()
    part = build_evidence(document, contract)
    if part is None:
        return (
            f"first-token calibration {path} lacks builds.{fingerprint}, the calibration of the "
            "next engine build"
        )
    if problems := evidence_problems(cfg, part, engines=engines, contract=contract):
        return f"{path} builds.{fingerprint}: {'; '.join(problems)}"
    return ""


def write_build_evidence(path: Path, build_document: Mapping[str, Any]) -> str:
    """Record a completed next-build calibration under `builds.<fingerprint>` and return its key."""
    document = _read_document(path)
    if isinstance(document, str):
        raise ValueError(document)
    if document.get("schema") != SCHEMA or document.get("schema_version") != 1:
        raise ValueError("first-token calibration has an unknown schema or version")
    if build_document.get("schema") != SCHEMA or build_document.get("schema_version") != 1:
        raise ValueError("build calibration has an unknown schema or version")
    if build_document.get("status") != "complete":
        raise ValueError("build calibration is incomplete")
    fingerprint = build_document.get("contract_fingerprint")
    if not isinstance(fingerprint, str) or not fingerprint:
        raise ValueError("build calibration lacks a contract_fingerprint")
    if fingerprint == document.get("contract_fingerprint"):
        raise ValueError("build calibration matches the top-level contract_fingerprint")
    existing = document.get(BUILDS)
    if existing is not None and not isinstance(existing, dict):
        raise ValueError("first-token calibration builds must be a JSON object")
    entry = {key: value for key, value in build_document.items() if key != BUILDS}
    updated = {**document, BUILDS: {**(existing or {}), fingerprint: entry}}
    replace_private(path, json.dumps(updated, indent=2) + "\n")
    return fingerprint


def remove_build_evidence(path: Path, fingerprint: str) -> None:
    """Remove `builds.<fingerprint>` from a calibration file when present."""
    document = _read_document(path)
    if isinstance(document, str):
        raise ValueError(document)
    existing = document.get(BUILDS)
    if not isinstance(existing, dict) or fingerprint not in existing:
        return
    remaining = {key: value for key, value in existing.items() if key != fingerprint}
    updated = {key: value for key, value in document.items() if key != BUILDS}
    if remaining:
        updated[BUILDS] = remaining
    replace_private(path, json.dumps(updated, indent=2) + "\n")


def promote_build_evidence(path: Path, fingerprint: str) -> None:
    """Promote `builds.<fingerprint>` to the top-level document of a calibration file."""
    document = _read_document(path)
    if isinstance(document, str):
        raise ValueError(document)
    if document.get("schema") != SCHEMA or document.get("schema_version") != 1:
        raise ValueError("first-token calibration has an unknown schema or version")
    if document.get("contract_fingerprint") == fingerprint:
        remove_build_evidence(path, fingerprint)
        return
    existing = document.get(BUILDS)
    if not isinstance(existing, dict) or not isinstance(existing.get(fingerprint), dict):
        raise ValueError(f"first-token calibration {path} lacks builds.{fingerprint}")
    promoted = {key: value for key, value in existing[fingerprint].items() if key != BUILDS}
    if promoted.get("status") != "complete":
        raise ValueError(f"builds.{fingerprint} is incomplete")
    remaining = {key: value for key, value in existing.items() if key != fingerprint}
    if remaining:
        promoted[BUILDS] = remaining
    replace_private(path, json.dumps(promoted, indent=2) + "\n")


def _build_groups(
    cfg: FleetConfig, engines: Sequence[EngineSpec], builds: EngineBuilds | None
) -> list[tuple[str, EngineContract | None, list[EngineSpec]]]:
    """Group `engines` by active build and pair each group with its engine contract."""
    if builds is None or builds.next is None:
        return [("current", cfg.engine_contract, list(engines))]
    groups: dict[str, list[EngineSpec]] = {}
    for spec in engines:
        groups.setdefault(builds.build(spec.iid), []).append(spec)
    return [
        (build, builds.contract(build), members) for build, members in sorted(groups.items())
    ] or [("current", cfg.engine_contract, [])]


def _labels(calibrated: Mapping[str, float], live: Mapping[str, float]) -> dict[str, EngineLabel]:
    return {
        iid: "measured" if start == calibrated[iid] else "reused" for iid, start in live.items()
    }


def _status(engines: Mapping[str, EngineLabel]) -> EngineLabel:
    labels = engines.values()
    if "uncalibrated" in labels:
        return "uncalibrated"
    return "reused" if "reused" in labels else "measured"


@dataclass(frozen=True)
class CalibrationCheck:
    """First-token calibration check result against running engines."""

    status: Literal["uncalibrated", "rejected", "measured", "reused"]
    problems: tuple[str, ...] = ()
    path: Path | None = None
    captured_at_unix: float | None = None
    candidate_deadline_s: float | None = None
    engines: dict[str, EngineLabel] = field(default_factory=dict)
    process_starts: dict[str, float] = field(default_factory=dict)
    longest_input_tokens: int | None = None

    def at_starts(self, starts: Mapping[str, float]) -> CalibrationCheck:
        """Return a copy marking engines restarted since capture as `reused`."""
        if not self.engines:
            return self
        covered = {iid: start for iid, start in starts.items() if iid in self.process_starts}
        engines = {**self.engines, **_labels(self.process_starts, covered)}
        return replace(self, status=_status(engines), engines=engines)

    def view(self) -> dict[str, Any]:
        """Format status, capture time, candidate deadline, and engine labels for reports."""
        return {
            "status": self.status,
            "captured_at_unix": self.captured_at_unix,
            "candidate_deadline_s": self.candidate_deadline_s,
            "engines": dict(self.engines),
        }

    def summary(self, deadline_s: float) -> str:
        """Format a one-line summary comparing calibration timings against `deadline_s`."""
        limits = f"candidate {self.candidate_deadline_s:.3f}s, deadline {deadline_s:g}s"
        reused = [iid for iid, label in self.engines.items() if label == "reused"]
        if reused:
            return (
                f"first-token calibration reused for {', '.join(reused)}: "
                f"launch unchanged since capture; {limits}"
            )
        return f"first-token calibration measured on the running engines: {limits}"


async def verify_calibration(
    cfg: FleetConfig,
    *,
    engines: Sequence[EngineSpec] | None = None,
    live: Collection[str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    key: EngineKey | None = None,
    builds: EngineBuilds | None = None,
    incremental_join_iids: Collection[str] = (),
) -> CalibrationCheck:
    """Verify the configured calibration file against the fleet and running engines."""
    engines = cfg.engines if engines is None else engines
    path = cfg.first_token_calibration_path
    if path is None:
        return CalibrationCheck("uncalibrated")
    document = _read_document(path)
    if isinstance(document, str):
        return CalibrationCheck("rejected", (document,), path)
    problems: list[str] = []
    parts: list[tuple[dict[str, Any], list[EngineSpec], set[str]]] = []
    uncovered: dict[str, EngineLabel] = {}
    for build, contract, members in _build_groups(cfg, engines, builds):
        part = build_evidence(document, contract)
        exempt = set(incremental_join_iids) if contract is not None and build != NEXT else set()
        if build == NEXT:
            # The router blocks pair joins, promotions, and next-build admissions until this
            # calibration covers every next-build engine.
            urls = None if part is None else part.get("engine_urls")
            covered = [spec for spec in members if isinstance(urls, dict) and spec.iid in urls]
            for spec in members:
                if spec not in covered and (live is None or spec.iid in live):
                    uncovered[spec.iid] = "uncalibrated"
            members = covered
            if part is None or not members:
                continue
        elif part is None:
            part = document
        problems.extend(
            evidence_problems(
                cfg,
                part,
                engines=members,
                contract=contract,
                incremental_join_iids=exempt,
            )
        )
        if not isinstance(part.get("generations"), dict):
            problems.append("first-token calibration has no process-generation evidence")
            return CalibrationCheck("rejected", tuple(problems), path)
        parts.append((part, members, exempt))
    starts: dict[str, float] = {}
    reused_joins: dict[str, EngineLabel] = {}
    for part, members, exempt in parts:
        for spec in members:
            if live is not None and spec.iid not in live:
                continue
            try:
                current = await read_generation(
                    cfg,
                    spec,
                    transport=transport,
                    key=key,
                    alternate=None if builds is None else builds.alternate(spec.iid),
                )
            except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError) as exc:
                problems.append(
                    f"{spec.iid} process generation unreadable: {exc}; "
                    "restart its attestation sidecar if it answers HTTP 503"
                )
                continue
            if spec.iid in exempt and spec.iid not in part["generations"]:
                reused_joins[spec.iid] = "reused"
                continue
            if part["generations"].get(spec.iid) != current.digest:
                problems.append(f"{spec.iid} process differs from first-token calibration")
            starts[spec.iid] = current.process_start_time_seconds
    if problems:
        return CalibrationCheck("rejected", tuple(problems), path)
    if not parts:
        return CalibrationCheck("uncalibrated", path=path, engines=uncovered)
    calibrated = {
        spec.iid: part["process_starts"][spec.iid]
        for part, members, _ in parts
        for spec in members
        if spec.iid in part["process_starts"]
    }
    labels = {**_labels(calibrated, starts), **reused_joins, **uncovered}
    return CalibrationCheck(
        _status(labels),
        path=path,
        captured_at_unix=min(part["captured_at_unix"] for part, _, _ in parts),
        candidate_deadline_s=max(part["candidate_deadline_s"] for part, _, _ in parts),
        engines=labels,
        process_starts=calibrated,
        longest_input_tokens=max(max(part["input_tokens"]) for part, _, _ in parts),
    )
