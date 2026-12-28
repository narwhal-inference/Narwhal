"""Deployment-target resolution from CLI flags, manifests, run directories, and workspace files."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path

from .spec import deploy_init, fleet_spec
from .spec.inputs import InputError

LOCAL_RUN_DIR = Path("runs/dev")
LOCAL_FLEET_FILE = "fleet.yaml"
INSTANCE_FILE = "instance.json"
RUN_RECORD_FILE = "run.json"
VALID_TARGETS = ("ssh", "kubernetes", "local")


def target_of_manifest(path: Path) -> str:
    """Deployment target (`local`, `ssh`, or `kubernetes`) declared in a `NarwhalFleet` manifest."""
    try:
        document = fleet_spec.read_document(path)
    except InputError as error:
        raise ValueError("; ".join(error.problems)) from None
    spec = document.get("spec")
    if isinstance(spec, Mapping):
        if "local" in spec:
            return "local"
        if "ssh" in spec:
            return "ssh"
    return "kubernetes"


def target_of_run(directory: Path) -> str | None:
    """Deployment target recorded in `directory`, or `None` when no marker exists."""
    if (directory / INSTANCE_FILE).is_file() or (directory / LOCAL_FLEET_FILE).is_file():
        return "local"
    record_path = directory / RUN_RECORD_FILE
    if record_path.is_file():
        try:
            payload = json.loads(record_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        target = payload.get("target") if isinstance(payload, Mapping) else None
        if target in VALID_TARGETS:
            return str(target)
    return None


def _has_local_workspace(base: Path) -> bool:
    """Whether `base/runs/dev` contains a local `fleet.yaml` or `instance.json` file."""
    local_dir = base / LOCAL_RUN_DIR
    return (local_dir / LOCAL_FLEET_FILE).is_file() or (local_dir / INSTANCE_FILE).is_file()


def resolve_target(
    explicit: str | None,
    *,
    fleet: Path | None = None,
    run: Path | None = None,
    router: Sequence[str] = (),
    cwd: Path | None = None,
) -> str:
    """Deployment target selected from explicit flags, named files, or workspace defaults."""
    if explicit is not None:
        return explicit
    if router:
        return "ssh"
    if fleet is not None and fleet.is_file():
        return target_of_manifest(fleet)
    if run is not None:
        inferred = target_of_run(run)
        if inferred is not None:
            return inferred
    base = cwd or Path.cwd()
    root_fleet = base / deploy_init.FLEET_FILE
    has_root = root_fleet.is_file()
    has_local = _has_local_workspace(base)
    if has_root and has_local:
        raise ValueError(
            "both narwhal-fleet.yaml and runs/dev exist in this workspace; pass --target explicitly"
        )
    if has_root:
        return target_of_manifest(root_fleet)
    if has_local:
        return "local"
    return "ssh"
