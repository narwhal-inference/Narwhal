"""Warm-standby cordon and restore workflows, cordoned state store, and autoscaler helpers."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import re
import shlex
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..deployment import model_fetch, model_host
from ..deployment.launch_engine import checkpoint as checkpoint_module
from ..deployment.pipeline import run_record, supervision
from ..deployment.spec import warm_standby as spec_warm_standby
from ..deployment.spec.inputs import node_number
from ..files import replace_private
from . import actions, record, restart
from .routers import RouterClient

CORDON_SCHEMA = "narwhal.warm-standby-cordon"
CORDON_SCHEMA_VERSION = 1
CORDON_FILE = "cordoned.json"
_MODEL_HOST_CMD = "python3 -c " + shlex.quote(model_fetch.HOST_SCRIPT)


@dataclass(frozen=True)
class CordonedEngine:
    """Recorded metadata for one cordoned engine whose host-RAM cache stays warm."""

    iid: str
    role: str
    node: str
    cordoned_at: str
    model_tree_sha256: str
    warm_standby_path: str = ""
    warm_standby_status_sha256: str = ""
    hardware_fingerprint: str = ""
    profile_path: str = ""
    calibration_path: str = ""
    engine_entry: dict[str, Any] = field(default_factory=dict)
    pod_name: str = ""
    statefulset: str = ""
    gpu_footprint_mib: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Serialize this cordoned engine record to a JSON-compatible dictionary."""
        return {
            "iid": self.iid,
            "role": self.role,
            "node": self.node,
            "cordoned_at": self.cordoned_at,
            "model_tree_sha256": self.model_tree_sha256,
            "warm_standby_path": self.warm_standby_path,
            "warm_standby_status_sha256": self.warm_standby_status_sha256,
            "hardware_fingerprint": self.hardware_fingerprint,
            "profile_path": self.profile_path,
            "calibration_path": self.calibration_path,
            "engine_entry": dict(self.engine_entry),
            "pod_name": self.pod_name,
            "statefulset": self.statefulset,
            "gpu_footprint_mib": self.gpu_footprint_mib,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> CordonedEngine:
        """Deserialize a `CordonedEngine` record from a JSON mapping."""
        entry = raw.get("engine_entry")
        return cls(
            iid=str(raw.get("iid") or ""),
            role=str(raw.get("role") or ""),
            node=str(raw.get("node") or ""),
            cordoned_at=str(raw.get("cordoned_at") or ""),
            model_tree_sha256=str(raw.get("model_tree_sha256") or ""),
            warm_standby_path=str(raw.get("warm_standby_path") or ""),
            warm_standby_status_sha256=str(raw.get("warm_standby_status_sha256") or ""),
            hardware_fingerprint=str(raw.get("hardware_fingerprint") or ""),
            profile_path=str(raw.get("profile_path") or ""),
            calibration_path=str(raw.get("calibration_path") or ""),
            engine_entry=dict(entry) if isinstance(entry, Mapping) else {},
            pod_name=str(raw.get("pod_name") or ""),
            statefulset=str(raw.get("statefulset") or ""),
            gpu_footprint_mib=int(raw.get("gpu_footprint_mib") or 0),
        )


class CordonStore:
    """Private JSON state store tracking cordoned engines in a run directory."""

    def __init__(self, run_directory: Path) -> None:
        self.run_directory = run_directory
        self.path = run_directory / record.DIRECTORY / CORDON_FILE

    def load(self) -> dict[str, CordonedEngine]:
        """Load all cordoned engine records keyed by engine ID."""
        if not self.path.is_file():
            return {}
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        engines = raw.get("engines") if isinstance(raw, Mapping) else None
        if not isinstance(engines, Mapping):
            return {}
        return {
            str(iid): CordonedEngine.from_dict(item)
            for iid, item in engines.items()
            if isinstance(item, Mapping)
        }

    def list(self) -> list[CordonedEngine]:
        """Return all cordoned engines sorted by engine ID."""
        loaded = self.load()
        return [loaded[iid] for iid in sorted(loaded)]

    def get(self, iid: str) -> CordonedEngine | None:
        """Return the cordoned engine record for `iid`, or None."""
        return self.load().get(iid)

    def save(self, entries: Mapping[str, CordonedEngine]) -> Path:
        """Persist `entries` atomically to the owner-only cordoned state file."""
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        document = {
            "schema": CORDON_SCHEMA,
            "schema_version": CORDON_SCHEMA_VERSION,
            "engines": {iid: entries[iid].to_dict() for iid in sorted(entries)},
        }
        replace_private(self.path, json.dumps(document, indent=2, sort_keys=True) + "\n")
        return self.path

    def record(self, entry: CordonedEngine) -> Path:
        """Add or update one cordoned engine record in the store."""
        current = self.load()
        current[entry.iid] = entry
        return self.save(current)

    def remove(self, iid: str) -> bool:
        """Delete `iid` from the cordoned store and return True when it existed."""
        current = self.load()
        if iid not in current:
            return False
        del current[iid]
        self.save(current)
        return True


def _matches_group(entry: Mapping[str, Any], group: str) -> bool:
    """Return True when `entry` belongs to rack or engine group `group`."""
    if str(entry.get("group") or "") == group:
        return True
    node = str(entry.get("node") or "")
    if not node:
        return False
    return node == group or node.startswith(f"{group}-") or node.startswith(f"{group}/")


def select_engines(
    fleet_engines: Sequence[Mapping[str, Any]],
    *,
    engines: Sequence[str] = (),
    node: str | None = None,
    group: str | None = None,
) -> list[dict[str, Any]]:
    """Select target engine entries by explicit IDs, host/node name, or group/rack prefix."""
    selectors = sum(bool(x) for x in (engines, node, group))
    if selectors != 1:
        raise ValueError("select engines with exactly one of engine IDs, --node, or --group")
    by_id = {str(item.get("iid")): dict(item) for item in fleet_engines if item.get("iid")}
    if engines:
        selected: list[dict[str, Any]] = []
        seen: set[str] = set()
        for iid in engines:
            if iid not in by_id:
                known = ", ".join(by_id) or "none"
                raise ValueError(f"the fleet file has no engine {iid}; its engines are {known}")
            if iid not in seen:
                seen.add(iid)
                selected.append(by_id[iid])
        return selected
    if node is not None:
        matched = [dict(item) for item in fleet_engines if str(item.get("node") or "") == node]
        if not matched:
            known_nodes = sorted(
                {str(item.get("node")) for item in fleet_engines if item.get("node")}
            )
            listed = ", ".join(known_nodes) or "none"
            raise ValueError(f"no engine runs on node {node}; known nodes are {listed}")
        return matched
    if group is None:
        raise ValueError("select engines with exactly one of engine IDs, --node, or --group")
    matched = [dict(item) for item in fleet_engines if _matches_group(item, group)]
    if not matched:
        known_nodes = sorted({str(item.get("node")) for item in fleet_engines if item.get("node")})
        listed = ", ".join(known_nodes) or "none"
        raise ValueError(f"no engine matches group {group}; known nodes are {listed}")
    return matched


def select_cordoned(
    store: CordonStore,
    *,
    engines: Sequence[str] = (),
    node: str | None = None,
    group: str | None = None,
    all_engines: bool = False,
) -> list[CordonedEngine]:
    """Select cordoned engines for restore by engine IDs, node, group, or `--all`."""
    selectors = sum(bool(x) for x in (engines, node, group, all_engines))
    if selectors != 1:
        raise ValueError(
            "select cordoned engines with exactly one of engine IDs, --node, --group, or --all"
        )
    loaded = store.load()
    if not loaded:
        raise ValueError("no engines are currently cordoned")
    if all_engines:
        return [loaded[iid] for iid in sorted(loaded)]
    if engines:
        selected: list[CordonedEngine] = []
        seen: set[str] = set()
        for iid in engines:
            if iid not in loaded:
                known = ", ".join(sorted(loaded))
                raise ValueError(f"engine {iid} is not cordoned; cordoned engines are {known}")
            if iid not in seen:
                seen.add(iid)
                selected.append(loaded[iid])
        return selected
    if node is not None:
        matched = [loaded[iid] for iid in sorted(loaded) if loaded[iid].node == node]
        if not matched:
            known = (
                ", ".join(sorted({item.node for item in loaded.values() if item.node})) or "none"
            )
            raise ValueError(f"no cordoned engine runs on node {node}; cordoned nodes are {known}")
        return matched
    if group is None:
        raise ValueError(
            "select cordoned engines with exactly one of engine IDs, --node, --group, or --all"
        )
    matched = [
        loaded[iid]
        for iid in sorted(loaded)
        if _matches_group({"node": loaded[iid].node, "group": loaded[iid].statefulset}, group)
    ]
    if not matched:
        known = ", ".join(sorted({item.node for item in loaded.values() if item.node})) or "none"
        raise ValueError(f"no cordoned engine matches group {group}; cordoned nodes are {known}")
    return matched


def verify_tmpfs_manifest(
    path: Path,
    expected_tree_sha256: str,
    *,
    expected_file_count: int | None = None,
) -> dict[str, Any]:
    """Re-hash every file in a local `tmpfs` checkpoint cache and verify `model_tree_sha256`."""
    if not expected_tree_sha256 or not re.fullmatch(r"[0-9a-f]{64}", expected_tree_sha256):
        raise ValueError(
            "expected model_tree_sha256 must be 64 lowercase hex digits before restore readmission"
        )
    model_subdir = path / spec_warm_standby.WARM_STANDBY_MODEL_SUBDIR
    manifest_file: Path | None = None
    if model_subdir.is_dir():
        target = model_subdir
        candidate = path / spec_warm_standby.WARM_STANDBY_MANIFEST
        if candidate.exists() or candidate.is_symlink():
            manifest_file = candidate
    else:
        target = path
        if path.name == spec_warm_standby.WARM_STANDBY_MODEL_SUBDIR:
            candidate = path.parent / spec_warm_standby.WARM_STANDBY_MANIFEST
            if candidate.exists() or candidate.is_symlink():
                manifest_file = candidate
    result = model_host.verify(
        checkpoint_module, target, expected_tree_sha256, manifest_path=manifest_file
    )
    if expected_file_count is not None and result["file_count"] != expected_file_count:
        raise ValueError(
            f"warm-standby cache at {target} has {result['file_count']} files, expected "
            f"{expected_file_count}"
        )
    return result


def _resolve_local_artifact(raw_path: str, run_directory: Path) -> Path | None:
    """Resolve a recorded profile or calibration path locally against `run_directory`."""
    if not raw_path:
        return None
    direct = Path(raw_path)
    if direct.is_file():
        return direct
    marker = "stages/"
    if marker in raw_path:
        candidate = run_directory / raw_path[raw_path.index(marker) :]
        if candidate.is_file():
            return candidate
    return direct


def profiles_reusable(
    cordoned: CordonedEngine,
    *,
    current_tree_sha256: str,
    current_hardware_fingerprint: str = "",
    profile_path: Path | None = None,
    calibration_path: Path | None = None,
) -> bool:
    """Return True when hardware and digest pins match and cached profile artifacts stay intact."""
    if not current_tree_sha256 or cordoned.model_tree_sha256 != current_tree_sha256:
        return False
    if (
        cordoned.hardware_fingerprint
        and current_hardware_fingerprint
        and cordoned.hardware_fingerprint != current_hardware_fingerprint
    ):
        return False
    if profile_path is not None and not profile_path.is_file():
        return False
    return calibration_path is None or calibration_path.is_file()


def _engine_role_for(
    iid: str, fleet_engines: Sequence[Mapping[str, Any]], fallback_index: int = 1
) -> str:
    """Resolve `engine-<n>` role name for `iid`."""
    mapped = restart.engine_role(iid, fleet_engines)
    if mapped is not None:
        return mapped[0]
    match = re.fullmatch(r"n([1-9][0-9]*)", iid)
    return f"engine-{int(match[1])}" if match else f"engine-{fallback_index}"


def format_step(step: Mapping[str, Any]) -> list[str]:
    """Format terminal output lines for one step of `narwhal fleet cordon` or `restore`."""
    action = str(step.get("action") or "warm-standby")
    where = ""
    if step.get("router"):
        where = f" at {step['router']}"
    elif step.get("host"):
        where = f" on {step['host']}"
    elif step.get("pod"):
        where = f" ({step['pod']})"
    target = str(step.get("engine") or "target")
    line = f"{action} {target} {step['step']}{where}: {step['outcome']}"
    if step.get("reason"):
        line += f" ({step['reason']})"
    if step.get("error"):
        line += f": {step['error']}"
    lines = [line]
    if step.get("continue_with"):
        lines.append(f"  Continue with: {step['continue_with']}")
    return lines


def build_document(
    action: str,
    engines: Sequence[str],
    steps: Sequence[Mapping[str, Any]],
    *,
    outcome: str,
    router: str | None = None,
    error: str | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a structured result document for `cordon` or `restore`."""
    copied = [dict(step) for step in steps]
    cleaned = [{k: v for k, v in step.items() if k != "printed"} for step in copied]
    found_router = router or next(
        (str(step["router"]) for step in reversed(cleaned) if step.get("router")), None
    )
    document: dict[str, Any] = {
        "action": action,
        "engines": list(engines),
        "router": found_router,
        "outcome": outcome,
        "steps": copied,
        "changes": [{"action": action, **step} for step in cleaned],
        "error": error,
    }
    if extra:
        document.update(extra)
    return document


async def cordon_engines(
    client: RouterClient,
    targets: Sequence[Mapping[str, Any]],
    *,
    fleet_engines: Sequence[Mapping[str, Any]],
    store: CordonStore,
    stop_engine: Callable[[str, str], tuple[str, str | None]],
    metadata_for: Callable[[Mapping[str, Any], str], Mapping[str, Any]] | None = None,
    deadline_s: float | None = None,
    timeout_s: float = 600.0,
    poll_s: float | None = None,
    on_progress: actions.ProgressCallback | None = None,
    on_drain_tick: actions.DrainTickCallback | None = None,
) -> dict[str, Any]:
    """Drain selected engines to `Leaving -> Draining -> stopped` while preserving warm host RAM."""
    if not targets:
        raise ValueError("cordon needs at least one target engine")
    engine_ids = [str(item["iid"]) for item in targets]
    steps: list[dict[str, Any]] = []
    cordoned_records: list[dict[str, Any]] = []
    last_router: str | None = None
    total_steps = len(targets) * 2

    for idx, entry in enumerate(targets):
        iid = str(entry["iid"])
        role = _engine_role_for(iid, fleet_engines, idx + 1)
        if on_progress is not None:
            on_progress(
                actions.StepProgress(
                    "drain",
                    iid,
                    "running",
                    f"draining {iid} from live membership",
                    idx * 2,
                    total_steps,
                )
            )
        removed = await actions.remove(
            client,
            [iid],
            fleet_engines=fleet_engines,
            deadline_s=deadline_s,
            wait=True,
            timeout_s=timeout_s,
            poll_s=poll_s,
            on_drain_tick=on_drain_tick,
        )
        last_router = removed.get("router") or last_router
        change = (removed.get("changes") or [{}])[0]
        if removed.get("outcome") != actions.OK or not change.get("left"):
            outcome = str(removed.get("outcome") or actions.FAILED)
            if outcome == actions.OK:
                outcome = actions.FAILED
            cause = str(
                change.get("error") or removed.get("error") or f"{iid} did not finish draining"
            )
            steps.append(
                {
                    "action": "cordon",
                    "step": "drain",
                    "engine": iid,
                    **({"router": last_router} if last_router else {}),
                    "outcome": outcome,
                    "error": cause,
                }
            )
            return build_document(
                "cordon",
                engine_ids,
                steps,
                outcome=outcome,
                router=last_router,
                error=f"cordon {iid} drain: {cause}",
                extra={"cordoned": cordoned_records},
            )
        steps.append(
            {
                "action": "cordon",
                "step": "drain",
                "engine": iid,
                **({"router": last_router} if last_router else {}),
                "outcome": actions.OK,
                "reason": "drained and left membership with zero dropped streams",
            }
        )

        if on_progress is not None:
            on_progress(
                actions.StepProgress(
                    "stop",
                    iid,
                    "running",
                    f"stopping {role} process to release GPU HBM",
                    idx * 2 + 1,
                    total_steps,
                )
            )
        try:
            location, stop_reason = stop_engine(iid, role)
        except Exception as error:
            steps.append(
                {
                    "action": "cordon",
                    "step": "stop",
                    "engine": iid,
                    "outcome": actions.FAILED,
                    "error": str(error),
                }
            )
            return build_document(
                "cordon",
                engine_ids,
                steps,
                outcome=actions.FAILED,
                router=last_router,
                error=f"cordon {iid} stop: {error}",
                extra={"cordoned": cordoned_records},
            )
        steps.append(
            {
                "action": "cordon",
                "step": "stop",
                "engine": iid,
                "host": location,
                "outcome": actions.OK,
                "gpu_footprint_mib": 0,
                **({"reason": stop_reason} if stop_reason else {"reason": "0 MiB GPU HBM"}),
            }
        )
        meta = dict(metadata_for(entry, role)) if metadata_for is not None else {}
        cordoned = CordonedEngine(
            iid=iid,
            role=role,
            node=str(meta.get("node") or entry.get("node") or location),
            cordoned_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            model_tree_sha256=str(meta.get("model_tree_sha256") or ""),
            warm_standby_path=str(meta.get("warm_standby_path") or ""),
            warm_standby_status_sha256=str(meta.get("warm_standby_status_sha256") or ""),
            hardware_fingerprint=str(meta.get("hardware_fingerprint") or ""),
            profile_path=str(meta.get("profile_path") or ""),
            calibration_path=str(meta.get("calibration_path") or ""),
            engine_entry=dict(meta.get("engine_entry") or entry),
            pod_name=str(meta.get("pod_name") or ""),
            statefulset=str(meta.get("statefulset") or ""),
            gpu_footprint_mib=0,
        )
        store.record(cordoned)
        cordoned_records.append(cordoned.to_dict())

    if on_progress is not None:
        on_progress(
            actions.StepProgress(
                "cordon", ", ".join(engine_ids), actions.OK, "", total_steps, total_steps
            )
        )
    return build_document(
        "cordon",
        engine_ids,
        steps,
        outcome=actions.OK,
        router=last_router,
        extra={"cordoned": cordoned_records},
    )


async def restore_engines(
    client: RouterClient,
    cordoned_list: Sequence[CordonedEngine],
    *,
    store: CordonStore,
    verify_cache: Callable[[CordonedEngine], Mapping[str, Any]],
    start_engine: Callable[[CordonedEngine, bool], str],
    verify_attestation: Callable[[CordonedEngine], None] | None = None,
    current_tree_sha256: str | None = None,
    current_hardware_fingerprint: str | Callable[[CordonedEngine], str] = "",
    timeout_s: float = 600.0,
    poll_s: float | None = None,
    on_progress: actions.ProgressCallback | None = None,
) -> dict[str, Any]:
    """Re-verify warm host-RAM cache, restart cordoned engines, attest, and readmit to placement."""
    if not cordoned_list:
        raise ValueError("restore needs at least one cordoned engine")
    engine_ids = [item.iid for item in cordoned_list]
    steps: list[dict[str, Any]] = []
    reused_by_engine: dict[str, bool] = {}
    last_router: str | None = None
    total_steps = len(cordoned_list) * 4

    for idx, cordoned in enumerate(cordoned_list):
        iid = cordoned.iid
        expected_tree = current_tree_sha256 or cordoned.model_tree_sha256
        if on_progress is not None:
            on_progress(
                actions.StepProgress(
                    "verify-cache",
                    iid,
                    "running",
                    f"re-verifying tmpfs model_tree_sha256 for {iid}",
                    idx * 4,
                    total_steps,
                )
            )
        try:
            verified = verify_cache(cordoned)
            observed_tree = str(verified.get("model_tree_sha256") or "")
            if expected_tree and observed_tree != expected_tree:
                raise ValueError(
                    f"warm-standby cache digest {observed_tree or 'missing'} differs from "
                    f"expected model_tree_sha256 {expected_tree}"
                )
        except Exception as error:
            steps.append(
                {
                    "action": "restore",
                    "step": "verify-cache",
                    "engine": iid,
                    "host": cordoned.node,
                    "outcome": actions.REFUSED,
                    "error": str(error),
                }
            )
            return build_document(
                "restore",
                engine_ids,
                steps,
                outcome=actions.REFUSED,
                router=last_router,
                error=f"restore {iid} verify-cache: {error}",
                extra={"reused_profiles": reused_by_engine},
            )
        steps.append(
            {
                "action": "restore",
                "step": "verify-cache",
                "engine": iid,
                "host": cordoned.node,
                "outcome": actions.OK,
                "reason": "model_tree_sha256 verified",
            }
        )

        profile_file = _resolve_local_artifact(cordoned.profile_path, store.run_directory)
        calibration_file = _resolve_local_artifact(cordoned.calibration_path, store.run_directory)
        observed_fp = (
            current_hardware_fingerprint(cordoned)
            if callable(current_hardware_fingerprint)
            else current_hardware_fingerprint
        )
        reuse_ok = profiles_reusable(
            cordoned,
            current_tree_sha256=expected_tree,
            current_hardware_fingerprint=observed_fp,
            profile_path=profile_file,
            calibration_path=calibration_file,
        )
        reused_by_engine[iid] = reuse_ok

        if on_progress is not None:
            on_progress(
                actions.StepProgress(
                    "start",
                    iid,
                    "running",
                    f"restarting {iid} from local host RAM",
                    idx * 4 + 1,
                    total_steps,
                )
            )
        try:
            location = start_engine(cordoned, reuse_ok)
        except Exception as error:
            steps.append(
                {
                    "action": "restore",
                    "step": "start",
                    "engine": iid,
                    "host": cordoned.node,
                    "outcome": actions.FAILED,
                    "error": str(error),
                }
            )
            return build_document(
                "restore",
                engine_ids,
                steps,
                outcome=actions.FAILED,
                router=last_router,
                error=f"restore {iid} start: {error}",
                extra={"reused_profiles": reused_by_engine},
            )
        steps.append(
            {
                "action": "restore",
                "step": "start",
                "engine": iid,
                "host": location or cordoned.node,
                "outcome": actions.OK,
                "reason": (
                    "reused cached profile and calibration"
                    if reuse_ok
                    else "started without cached profile reuse"
                ),
            }
        )

        if verify_attestation is not None:
            if on_progress is not None:
                on_progress(
                    actions.StepProgress(
                        "attest",
                        iid,
                        "running",
                        f"verifying live attestation and preflight for {iid}",
                        idx * 4 + 2,
                        total_steps,
                    )
                )
            try:
                verify_attestation(cordoned)
            except Exception as error:
                steps.append(
                    {
                        "action": "restore",
                        "step": "attest",
                        "engine": iid,
                        "host": location or cordoned.node,
                        "outcome": actions.REFUSED,
                        "error": str(error),
                    }
                )
                return build_document(
                    "restore",
                    engine_ids,
                    steps,
                    outcome=actions.REFUSED,
                    router=last_router,
                    error=f"restore {iid} attest: {error}",
                    extra={"reused_profiles": reused_by_engine},
                )
            steps.append(
                {
                    "action": "restore",
                    "step": "attest",
                    "engine": iid,
                    "host": location or cordoned.node,
                    "outcome": actions.OK,
                    "reason": "attestation and preflight passed",
                }
            )

        if on_progress is not None:
            on_progress(
                actions.StepProgress(
                    "readmit",
                    iid,
                    "running",
                    f"readmitting {iid} into router placement",
                    idx * 4 + 3,
                    total_steps,
                )
            )
        before = await actions._try_view(
            client, time.monotonic() + min(timeout_s, actions.READ_SECONDS)
        )
        existing_row = actions._engine_state(before, iid)
        if existing_row is None:
            admitted = await actions.join_engine(client, cordoned.engine_entry, timeout_s=timeout_s)
            last_router = admitted.get("router") or last_router
            if admitted.get("outcome") != actions.OK:
                outcome = str(admitted.get("outcome") or actions.FAILED)
                cause = str(admitted.get("error") or f"router refused readmission for {iid}")
                steps.append(
                    {
                        "action": "restore",
                        "step": "readmit",
                        "engine": iid,
                        **({"router": last_router} if last_router else {}),
                        "outcome": outcome,
                        "error": cause,
                    }
                )
                return build_document(
                    "restore",
                    engine_ids,
                    steps,
                    outcome=outcome,
                    router=last_router,
                    error=f"restore {iid} readmit: {cause}",
                    extra={"reused_profiles": reused_by_engine},
                )
        elif existing_row.get("state") in actions.READMITTABLE:
            admitted = await actions.readmit(client, [iid], timeout_s=timeout_s)
            last_router = admitted.get("router") or last_router
            if admitted.get("outcome") != actions.OK:
                outcome = str(admitted.get("outcome") or actions.FAILED)
                cause = str(admitted.get("error") or f"router refused readmission for {iid}")
                steps.append(
                    {
                        "action": "restore",
                        "step": "readmit",
                        "engine": iid,
                        **({"router": last_router} if last_router else {}),
                        "outcome": outcome,
                        "error": cause,
                    }
                )
                return build_document(
                    "restore",
                    engine_ids,
                    steps,
                    outcome=outcome,
                    router=last_router,
                    error=f"restore {iid} readmit: {cause}",
                    extra={"reused_profiles": reused_by_engine},
                )

        verify_outcome, verified_router, verify_error = await restart.verify_in_placement(
            client, iid, timeout_s=timeout_s, poll_s=poll_s
        )
        last_router = verified_router or last_router
        if verify_outcome != actions.OK:
            steps.append(
                {
                    "action": "restore",
                    "step": "readmit",
                    "engine": iid,
                    **({"router": last_router} if last_router else {}),
                    "outcome": actions.FAILED,
                    "error": verify_error,
                }
            )
            return build_document(
                "restore",
                engine_ids,
                steps,
                outcome=actions.FAILED,
                router=last_router,
                error=f"restore {iid} readmit: {verify_error}",
                extra={"reused_profiles": reused_by_engine},
            )
        store.remove(iid)
        steps.append(
            {
                "action": "restore",
                "step": "readmit",
                "engine": iid,
                **({"router": last_router} if last_router else {}),
                "outcome": actions.OK,
                "reason": "active in placement",
            }
        )

    if on_progress is not None:
        on_progress(
            actions.StepProgress(
                "restore", ", ".join(engine_ids), actions.OK, "", total_steps, total_steps
            )
        )
    return build_document(
        "restore",
        engine_ids,
        steps,
        outcome=actions.OK,
        router=last_router,
        extra={"reused_profiles": reused_by_engine},
    )


def _read_json(path: Path) -> Any:
    """Parse `path` as UTF-8 JSON, or return None on read or parse error."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _run_fleet_doc(directory: Path) -> dict[str, Any]:
    """Load the deployed `fleet.json` document from `directory`."""
    found = run_record.read(directory)
    entry = (found.get("stages") or {}).get("fleet-limits")
    if not isinstance(entry, Mapping) or entry.get("status") != run_record.PASSED:
        raise ValueError(
            f"{directory} records no fleet file the routers loaded; run narwhal deploy run "
            f"--run {directory}"
        )
    doc = _read_json(directory / str(entry["directory"]) / "fleet.json")
    if not isinstance(doc, Mapping) or not isinstance(doc.get("engines"), list):
        raise ValueError(f"{directory} has an unreadable fleet.json")
    return dict(doc)


def _recorded_discovery_tree(directory: Path) -> str:
    """Read the pinned `model_tree_sha256` from a completed `discover` stage, or return `""`."""
    found = run_record.read(directory)
    entry = (found.get("stages") or {}).get("discover")
    if not isinstance(entry, Mapping) or not entry.get("directory"):
        return ""
    manifest = _read_json(directory / str(entry["directory"]) / "discovery" / "manifest.json")
    if isinstance(manifest, Mapping) and manifest.get("model_tree_sha256"):
        return str(manifest["model_tree_sha256"])
    return ""


def _recorded_hardware_fingerprint(directory: Path, role: str) -> str:
    """Compute the hardware fingerprint recorded for `role` during `discover`, or return `""`."""
    from ..deployment.provision.reuse import host_fingerprint

    found = run_record.read(directory)
    entry = (found.get("stages") or {}).get("discover")
    if not isinstance(entry, Mapping) or not entry.get("directory"):
        return ""
    observed = _read_json(directory / str(entry["directory"]) / "discovery" / f"{role}.json")
    if isinstance(observed, Mapping):
        with contextlib.suppress(KeyError, TypeError, ValueError):
            return str(host_fingerprint(dict(observed)))
    return ""


def stop_ssh_engine_and_sidecar(
    directory: Path,
    fleet_file: Path,
    role: str,
    *,
    release_file: Path | None = None,
    signed: bool = False,
) -> tuple[str, str | None]:
    """Stop an SSH engine container and its attestation sidecar while keeping host-RAM cache."""
    host_id, reason = restart.stop_ssh_engine(
        directory, fleet_file, role, release_file=release_file, signed=signed
    )
    found = run_record.read(directory)
    sidecar_entry = (found.get("stages") or {}).get(run_record.key("sidecar-start", role))
    if isinstance(sidecar_entry, Mapping):
        deployment = restart._load_ssh_deployment(
            directory, fleet_file, release_file=release_file, signed=signed
        )
        host = deployment.host(host_id) if host_id else deployment.owner(role)
        units = deployment.supervised.supervisor(
            deployment.live_ssh(role), host, "down", str(found["run_id"])
        )
        for process in sidecar_entry.get("processes") or []:
            if isinstance(process, Mapping):
                with contextlib.suppress(supervision.IdentityMismatch, ValueError, KeyError):
                    units.stop(supervision.identity_from_record(process))
        units.discard(f"sidecar-{node_number(role)}")
    return host_id, reason


def verify_ssh_warm_standby_cache(
    directory: Path,
    fleet_file: Path,
    cordoned: CordonedEngine,
    *,
    release_file: Path | None = None,
    signed: bool = False,
) -> dict[str, Any]:
    """Re-verify the `model_tree_sha256` manifest on the SSH engine host before restore."""
    from ..deployment.provision import discovery

    deployment = restart._load_ssh_deployment(
        directory, fleet_file, release_file=release_file, signed=signed
    )
    host = deployment.host(cordoned.node) if cordoned.node else deployment.owner(cordoned.role)
    if cordoned.warm_standby_path:
        cache_dir = spec_warm_standby.cache_model_dir(cordoned.warm_standby_path)
        manifest_path = spec_warm_standby.cache_manifest_path(cordoned.warm_standby_path)
    else:
        cache_dir = discovery.value(deployment.env, node_number(cordoned.role), "MODEL_DIR")
        manifest_path = ""
    expected = cordoned.model_tree_sha256 or discovery.expected_tree(
        deployment.env, node_number(cordoned.role)
    )
    if not cache_dir:
        raise ValueError(f"{cordoned.iid}: no warm-standby or model directory is recorded")
    ssh = deployment.live_image_ssh()
    extra = {"manifest_path": manifest_path} if manifest_path else {}
    payload = model_fetch.request("verify", cache_dir, expected, **extra)

    def feed(output: Any) -> None:
        output.write(payload)

    output = ssh.run(
        host,
        "model",
        "re-verify warm-standby checkpoint model_tree_sha256",
        _MODEL_HOST_CMD,
        feed=feed,
    )
    verified = json.loads(output)
    if not isinstance(verified, Mapping) or verified.get("model_tree_sha256") != expected:
        raise ValueError(
            f"{cordoned.iid}: warm-standby cache at {cache_dir} failed model_tree_sha256 check"
        )
    return dict(verified)


def start_ssh_cordoned_engine(
    directory: Path,
    fleet_file: Path,
    cordoned: CordonedEngine,
    *,
    reuse_profiles: bool,
    release_file: Path | None = None,
    signed: bool = False,
) -> str:
    """Restart a single cordoned SSH engine from host RAM without starting other cordoned ones."""
    from ..deployment.pipeline import progress
    from ..deployment.pipeline.runner.contract import StageFailed
    from ..deployment.ssh.target import deployment as stage_run

    deployment = restart._load_ssh_deployment(
        directory, fleet_file, release_file=release_file, signed=signed
    )
    deployment.restoring_roles = {cordoned.role}
    deployment.announce = lambda _line: None
    deployment.reporter = progress.Reporter(lambda _line: None)
    until = "sidecar-verify" if reuse_profiles else stage_run.LAST_STAGE
    inputs = stage_run.inputs(deployment.env)
    reuse_from = stage_run.newest_earlier_run(directory, deployment.env)
    try:
        deployment.runner().run(inputs, until=until, reuse_from=reuse_from)
    except StageFailed as error:
        message = (error.record.get("failure") or {}).get("message") or str(error)
        raise RuntimeError(f"{error.key} {error.record.get('status')}: {message}") from None
    stages = run_record.read(directory).get("stages") or {}
    return restart._recorded_host(stages, cordoned.role) or cordoned.node


def ssh_cordon(
    args: argparse.Namespace,
    *,
    loaded: Mapping[str, str],
    directory: Path,
    timeout_s: float,
    open_client: Callable[[], Any],
    on_progress: actions.ProgressCallback | None = None,
    on_drain_tick: actions.DrainTickCallback | None = None,
) -> dict[str, Any]:
    """Drain and stop selected SSH engines while preserving warm host-RAM caches and profiles."""
    fleet_file = Path(args.fleet)
    fleet_doc = _run_fleet_doc(directory)
    fleet_engines = fleet_doc["engines"]
    targets = select_engines(
        fleet_engines,
        engines=tuple(getattr(args, "engines", None) or ()),
        node=getattr(args, "node", None),
        group=getattr(args, "group", None),
    )
    store = CordonStore(directory)
    env = {**loaded}
    ws = spec_warm_standby.from_env(env)
    tree_sha = env.get("NARWHAL_MODEL_TREE_SHA256") or _recorded_discovery_tree(directory)
    profile_path = str((fleet_doc.get("profiles") or {}).get("path") or "")
    calibration_path = str(
        (fleet_doc.get("engine") or {}).get("first_token_calibration_path") or ""
    )

    def metadata_for(entry: Mapping[str, Any], role: str) -> dict[str, Any]:
        return {
            "node": str(
                entry.get("node")
                or restart._recorded_host(run_record.read(directory).get("stages") or {}, role)
            ),
            "model_tree_sha256": tree_sha,
            "warm_standby_path": ws.tmpfs_path if ws is not None else "",
            "hardware_fingerprint": _recorded_hardware_fingerprint(directory, role),
            "profile_path": profile_path,
            "calibration_path": calibration_path,
            "engine_entry": actions.resolve(entry, env),
        }

    release_file = getattr(args, "release_manifest", None)
    skip_sig = bool(getattr(args, "skip_signature_check", False))
    if skip_sig:
        print(
            f"narwhal: fleet cordon: warning: skipping cosign signature check on {release_file}",
            file=sys.stderr,
        )
    signed = not skip_sig

    def stop_one(_iid: str, role: str) -> tuple[str, str | None]:
        return stop_ssh_engine_and_sidecar(
            directory, fleet_file, role, release_file=release_file, signed=signed
        )

    async def execute() -> dict[str, Any]:
        with open_client() as client_cm:
            async with client_cm as client:
                return await cordon_engines(
                    client,
                    targets,
                    fleet_engines=fleet_engines,
                    store=store,
                    stop_engine=stop_one,
                    metadata_for=metadata_for,
                    deadline_s=getattr(args, "deadline", None),
                    timeout_s=timeout_s,
                    on_progress=on_progress,
                    on_drain_tick=on_drain_tick,
                )

    with run_record.locked(directory):
        return asyncio.run(execute())


def ssh_restore(
    args: argparse.Namespace,
    *,
    loaded: Mapping[str, str],
    directory: Path,
    timeout_s: float,
    open_client: Callable[[], Any],
    on_progress: actions.ProgressCallback | None = None,
) -> dict[str, Any]:
    """Re-verify warm host-RAM cache, restart cordoned SSH engines, and readmit to placement."""
    fleet_file = Path(args.fleet)
    store = CordonStore(directory)
    selected = select_cordoned(
        store,
        engines=tuple(getattr(args, "engines", None) or ()),
        node=getattr(args, "node", None),
        group=getattr(args, "group", None),
        all_engines=bool(getattr(args, "all", False)),
    )
    current_tree = loaded.get("NARWHAL_MODEL_TREE_SHA256") or _recorded_discovery_tree(directory)

    def fp_for(cordoned: CordonedEngine) -> str:
        return _recorded_hardware_fingerprint(directory, cordoned.role)

    release_file = getattr(args, "release_manifest", None)
    skip_sig = bool(getattr(args, "skip_signature_check", False))
    if skip_sig:
        print(
            f"narwhal: fleet restore: warning: skipping cosign signature check on {release_file}",
            file=sys.stderr,
        )
    signed = not skip_sig

    def verify_one(cordoned: CordonedEngine) -> dict[str, Any]:
        return verify_ssh_warm_standby_cache(
            directory, fleet_file, cordoned, release_file=release_file, signed=signed
        )

    def start_one(cordoned: CordonedEngine, reuse_ok: bool) -> str:
        return start_ssh_cordoned_engine(
            directory,
            fleet_file,
            cordoned,
            reuse_profiles=reuse_ok,
            release_file=release_file,
            signed=signed,
        )

    async def execute() -> dict[str, Any]:
        with open_client() as client_cm:
            async with client_cm as client:
                return await restore_engines(
                    client,
                    selected,
                    store=store,
                    verify_cache=verify_one,
                    start_engine=start_one,
                    current_tree_sha256=current_tree or None,
                    current_hardware_fingerprint=fp_for,
                    timeout_s=timeout_s,
                    on_progress=on_progress,
                )

    return asyncio.run(execute())
