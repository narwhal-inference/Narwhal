"""Offline validation, inspection, and diffing for NarwhalFleet YAML and fleet JSON."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml

from ..redaction import REDACTED, Redactor
from .inspection import inspect_config
from .model import FleetConfig

ROUTER_KIND = "router_fleet_json"
MANIFEST_KIND = "narwhal_fleet_yaml"


class ManifestValidationError(ValueError):
    """Validation failure for a `NarwhalFleet` YAML manifest carrying source context."""

    def __init__(self, problems: Sequence[str], *, source_path: Path | None = None) -> None:
        """Store individual `problems` and `source_path` alongside the joined message."""
        self.problems = tuple(problems)
        self.source_path = source_path
        super().__init__("; ".join(problems))


_SECRET_REFERENCE_KEYS = frozenset(
    {
        "secretsFile",
        "apiKeySecret",
        "controlTokenSecret",
        "tokenSecret",
        "routerToken",
        "engineKey",
        "attestationKey",
        "modelToken",
    }
)


def _has_path(document: Mapping[str, Any], path: str) -> bool:
    """Return True when dotted key `path` exists in `document`."""
    current: Any = document
    for part in path.split("."):
        if not isinstance(current, Mapping) or part not in current:
            return False
        current = current[part]
    return True


def detect_kind(path: Path) -> str:
    """Detect whether `path` is a `router_fleet_json` file or `narwhal_fleet_yaml` manifest."""
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in (".yaml", ".yml"):
        return MANIFEST_KIND
    stripped = text.lstrip()
    if stripped.startswith("{"):
        return ROUTER_KIND
    try:
        parsed = yaml.safe_load(text)
    except yaml.YAMLError:
        return ROUTER_KIND
    if isinstance(parsed, Mapping) and ("apiVersion" in parsed or "kind" in parsed):
        return MANIFEST_KIND
    return ROUTER_KIND


def _manifest_target(document: Mapping[str, Any]) -> str:
    """Infer the deployment target (`local`, `ssh`, or `kubernetes`) from `document`."""
    spec = document.get("spec")
    if isinstance(spec, Mapping):
        if "local" in spec:
            return "local"
        if "ssh" in spec:
            return "ssh"
    return "kubernetes"


def _scrub(value: Any, redactor: Redactor | None = None) -> Any:
    """Return a copy of `value` with secret values and secret-reference keys redacted."""
    active = redactor or Redactor()
    if redactor is None:
        active.references(value)
    scrubbed = active.value(value)
    return _redact_reference_keys(scrubbed)


def _redact_reference_keys(value: Any) -> Any:
    """Replace values under `_SECRET_REFERENCE_KEYS` with `[REDACTED]`."""
    if isinstance(value, Mapping):
        return {
            str(key): REDACTED if str(key) in _SECRET_REFERENCE_KEYS else _redact_reference_keys(v)
            for key, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_reference_keys(item) for item in value]
    if isinstance(value, tuple):
        return [_redact_reference_keys(item) for item in value]
    return value


def _estimate_ttft(env: Mapping[str, str], model: str, *, field_name: Any) -> dict[str, Any] | None:
    """Compute an offline TTFT-budget estimate from a local model `config.json`."""
    from ..deployment.capacity import estimate as estimate_mod
    from ..deployment.capacity import feasibility

    config = estimate_mod.workstation_config(model)
    width = feasibility.kv_width(env)
    try:
        shape = feasibility.ModelShape.of(dict(config), width)
    except feasibility.MissingField as error:
        return {
            "verdict": "unavailable",
            "message": f"no first-token budget estimate: {error.field} missing from config.json",
        }
    if not env.get("NARWHAL_CALIBRATION_INPUT_TOKENS"):
        return {
            "verdict": "unavailable",
            "message": "no first-token budget estimate: calibration input lengths are unset",
        }
    found = feasibility.estimate(shape, feasibility.settings(env), field_name)
    return {**found.data(), "message": found.message}


def _slo_summary(
    spec: Mapping[str, Any], fallback: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Extract normalized SLO targets (`ttft_s`, `tpot_s`, `router_overhead_s`) from `spec`."""
    slo = spec.get("slo")
    raw = slo if isinstance(slo, Mapping) else {}
    fb = fallback or {}
    return {
        "ttft_s": raw.get("ttftS", fb.get("ttft_s")),
        "tpot_s": raw.get("tpotS", fb.get("tpot_s")),
        "router_overhead_s": raw.get("routerOverheadS", fb.get("router_overhead_s")),
    }


def _mapping(value: Any) -> Mapping[str, Any]:
    """Return `value` if it is a mapping, or an empty dict otherwise."""
    return value if isinstance(value, Mapping) else {}


def _engine_count(target: str, document: Mapping[str, Any], env: Mapping[str, str]) -> int:
    """Derive the engine count from a validated NarwhalFleet document and environment."""
    from ..deployment.capacity import feasibility

    if target == "ssh":
        counted = len(feasibility.engines(env))
        if counted:
            return counted
    spec = _mapping(document.get("spec"))
    engines = _mapping(spec.get("engines"))
    nodes = engines.get("nodes")
    if isinstance(nodes, list) and nodes:
        return len(nodes)
    node_count = engines.get("nodeCount")
    if isinstance(node_count, int) and not isinstance(node_count, bool):
        return node_count
    return 0


def _router_count(target: str, document: Mapping[str, Any]) -> int:
    """Derive the router count (`1` or `2`) from a NarwhalFleet document."""
    spec = _mapping(document.get("spec"))
    if target == "local":
        return 1
    if target == "ssh":
        ssh = _mapping(spec.get("ssh"))
        return 2 if "standby" in ssh else 1
    return 2


def inspect_manifest(path: Path, *, model: str | None = None) -> dict[str, Any]:
    """Validate and inspect a NarwhalFleet YAML manifest offline."""
    from ..deployment.capacity import estimate as estimate_mod
    from ..deployment.kubernetes import cli as kubernetes_cli
    from ..deployment.spec import fleet_spec
    from ..deployment.spec.fleet_resource import schema as fleet_resource_schema
    from ..deployment.spec.inputs import InputError
    from ..dev import target as local_target

    try:
        document = fleet_spec.read_document(path)
    except InputError as error:
        raise ManifestValidationError(error.problems, source_path=path) from None

    target = _manifest_target(document)
    spec = _mapping(document.get("spec"))
    estimate_data: dict[str, Any] | None = None

    if target == "local":
        try:
            loaded = local_target.load(path)
        except InputError as error:
            raise ManifestValidationError(error.problems, source_path=path) from None
        local = loaded.local
        template_model = (loaded.template.get("model") or {}).get("served_name") or "-"
        allocation = loaded.template.get("allocation") or {}
        engine_count = int(local.get("engineCount") or allocation.get("engine_count") or 0)
        runtime = loaded.template.get("runtime") or {}
        model_name = str(local.get("model") or template_model)
        backend = str(runtime.get("backend") or "default")
        transport: str | None = None
        slo = _slo_summary(loaded.spec, loaded.template.get("slo"))
        if model is not None:
            raise ValueError("--model applies to SSH and Kubernetes NarwhalFleet manifests only")
        env: Mapping[str, str] = {}
        document = loaded.document
    elif target == "ssh":
        problems = fleet_spec.check_document(document, target="ssh")
        if _has_path(document, "spec.local"):
            problems.append("remove spec.local, which applies only to the local target")
        if problems:
            raise ManifestValidationError([fleet_spec.terms(p) for p in problems], source_path=path)
        try:
            env = fleet_spec.ssh_env(document, {})
        except InputError as error:
            raise ManifestValidationError(
                [fleet_spec.terms(p) for p in error.problems], source_path=path
            ) from None
        engine_count = _engine_count(target, document, env)
        engines = _mapping(spec.get("engines"))
        model_block = _mapping(engines.get("model"))
        model_name = str(
            model_block.get("name")
            or env.get("NARWHAL_ENGINE_MODEL_NAME")
            or env.get("NARWHAL_MODEL_DIR")
            or "-"
        )
        backend = str(env.get("NARWHAL_ENGINE_BACKEND") or "default")
        transport = env.get("NARWHAL_TRANSFER_TRANSPORT") or None
        slo = _slo_summary(spec)
        if model is not None:
            estimate_data = _estimate_ttft(env, model, field_name=estimate_mod.estimate_field)
    else:
        problems = fleet_spec.check_document(document, target="kubernetes")
        if _has_path(document, "spec.local"):
            problems.append("remove spec.local, which applies only to the local target")
        problems.extend(
            f"remove {field}, which applies only to SSH hosts"
            for field, only in fleet_resource_schema.TARGET_ONLY.items()
            if only == "SSH" and _has_path(document, field)
        )
        if problems:
            raise ManifestValidationError([fleet_spec.terms(p) for p in problems], source_path=path)
        try:
            env = kubernetes_cli.fleet_env(document, {}, kubernetes_cli.permissive([document]))
        except (InputError, ValueError) as error:
            if isinstance(error, InputError):
                raise ManifestValidationError(
                    [fleet_spec.terms(p) for p in error.problems], source_path=path
                ) from None
            raise ManifestValidationError(
                [fleet_spec.terms(str(error))], source_path=path
            ) from None
        engine_count = _engine_count(target, document, env)
        engines = _mapping(spec.get("engines"))
        model_block = _mapping(engines.get("model"))
        model_name = str(model_block.get("name") or env.get("NARWHAL_ENGINE_MODEL_NAME") or "-")
        backend = str(env.get("NARWHAL_ENGINE_BACKEND") or "default")
        transport = env.get("NARWHAL_TRANSFER_TRANSPORT") or None
        slo = _slo_summary(spec)
        if model is not None:
            estimate_data = _estimate_ttft(env, model, field_name=estimate_mod.estimate_field)

    return {
        "kind": "NarwhalFleet",
        "target": target,
        "source": str(path.resolve()),
        "engine_count": engine_count,
        "routers": _router_count(target, document),
        "model": model_name,
        "backend": backend,
        "transport": transport,
        "slo": slo,
        "settings": _scrub(document),
        "estimate": estimate_data,
    }


def _flatten(value: Any, prefix: str = "") -> dict[str, Any]:
    """Flatten `value` into dotted leaf paths mapped to scalar or empty-container values."""
    leaves: dict[str, Any] = {}
    if isinstance(value, Mapping):
        if not value and prefix:
            leaves[prefix] = {}
            return leaves
        for key in sorted(value, key=str):
            child_path = f"{prefix}.{key}" if prefix else str(key)
            leaves.update(_flatten(value[key], child_path))
        return leaves
    if isinstance(value, list):
        if not value:
            leaves[prefix] = []
            return leaves
        key_field = _list_key(value)
        for index, item in enumerate(value):
            if key_field is not None:
                label = str(item[key_field])
                child_path = f"{prefix}[{key_field}={label}]"
            else:
                child_path = f"{prefix}[{index}]"
            leaves.update(_flatten(item, child_path))
        return leaves
    leaves[prefix] = value
    return leaves


def _list_key(items: list[Any]) -> str | None:
    """Return a unique identity key (`name`, `iid`, or `engine`) shared across `items`, or None."""
    for candidate in ("name", "iid", "engine"):
        if all(isinstance(item, Mapping) and candidate in item for item in items):
            values = [str(item[candidate]) for item in items]
            if len(set(values)) == len(values):
                return candidate
    return None


def _load_for_diff(path: Path, kind: str) -> dict[str, Any]:
    """Load, validate, and redact one configuration file for comparison."""
    if kind == ROUTER_KIND:
        cfg = FleetConfig.load(path)
        return dict(_scrub(inspect_config(cfg, path)["settings"]))
    inspected = inspect_manifest(path)
    return dict(inspected["settings"])


def format_value(value: Any) -> str:
    """Format a diff value as a compact single-line string for terminal output."""
    if value is None:
        return "<unset>"
    if isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True)


def diff_configs(left: Path, right: Path) -> dict[str, Any]:
    """Compare two JSON router-fleet files or two YAML NarwhalFleet manifests offline."""
    left_kind = detect_kind(left)
    right_kind = detect_kind(right)
    if left_kind != right_kind:
        raise ValueError(
            "cannot diff a router fleet JSON file against a NarwhalFleet YAML manifest"
        )
    left_doc = _load_for_diff(left, left_kind)
    right_doc = _load_for_diff(right, right_kind)
    left_flat = _flatten(left_doc)
    right_flat = _flatten(right_doc)
    sentinel = object()
    differences: list[dict[str, Any]] = []
    for field in sorted(set(left_flat) | set(right_flat)):
        left_val = left_flat.get(field, sentinel)
        right_val = right_flat.get(field, sentinel)
        if left_val is sentinel or right_val is sentinel or left_val != right_val:
            differences.append(
                {
                    "field": field,
                    "left": None if left_val is sentinel else left_val,
                    "right": None if right_val is sentinel else right_val,
                }
            )
    return {
        "kind": "NarwhalFleet" if left_kind == MANIFEST_KIND else "narwhal.fleet",
        "left": str(left.resolve()),
        "right": str(right.resolve()),
        "equal": not differences,
        "differences": differences,
    }


def check_file(
    path: Path,
    *,
    inspect: bool = False,
    model: str | None = None,
) -> dict[str, Any]:
    """Validate or inspect a fleet JSON or NarwhalFleet YAML file with line diagnostics."""
    from ..terminal.diagnostics import diagnose_problems

    try:
        kind = detect_kind(path)
        if kind == ROUTER_KIND:
            if model is not None:
                raise ValueError("--model applies to NarwhalFleet YAML manifests only")
            cfg = FleetConfig.load(path)
            data = dict(_scrub(inspect_config(cfg, path)))
        else:
            data = inspect_manifest(path, model=model)
        _ = inspect
        return {"valid": True, "data": data, "problems": []}
    except (ManifestValidationError, ValueError, OSError, yaml.YAMLError) as exc:
        explicit = exc.problems if isinstance(exc, ManifestValidationError) else None
        return {
            "valid": False,
            "source": str(path),
            "data": None,
            "problems": diagnose_problems(path, explicit, detail=str(exc), error=exc),
        }
