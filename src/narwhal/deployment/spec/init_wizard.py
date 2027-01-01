"""Interactive zero-flag frameless terminal stepper for `narwhal deploy init`."""

from __future__ import annotations

import math
import os
import re
import secrets
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, TextIO

import yaml
from rich.console import Console
from rich.text import Text

import narwhal

from ...backends import DEFAULT_BACKEND
from ...backends import names as backend_names
from ...files import write_private
from ...terminal.console import ForcedColorSystem, NarwhalTheme, active_theme
from ...terminal.keys import KeyReader, PosixKeyReader, RawTerminal
from ...terminal.stepper import (
    FramelessStepper,
    Step,
    format_positive_decimal,
    validate_dns_label,
    validate_dns_subdomain,
    validate_host_specs,
    validate_int_range,
    validate_port,
    validate_positive_float,
)
from ..launch_engine.backend import engine_backend
from . import autoscaling as spec_autoscaling
from . import deploy_init, fleet_spec
from . import warm_standby as spec_warm_standby

FLEET_FILE = "narwhal-fleet.yaml"
SECRETS_FILE = "narwhal-fleet-secrets.yaml"
LOCAL_RUN_DIR = Path("runs/dev")
LOCAL_FLEET_FILE = "fleet.yaml"
TARGETS = ("local", "ssh", "kubernetes")
TRANSPORTS = ("auto", "ucx_tcp", "ucx_rdma")
ROUTER_MODES = ("single", "router-pair")
CONFIGURE_ADVANCED = "configure warm standby, autoscaling, or node pins"
FINAL_WRITE_MODES = ("offline draft manifest", "inspect hosts over SSH now", "cancel")
WRITE_MODES = (*FINAL_WRITE_MODES, CONFIGURE_ADVANCED)
CONFIRM_CHOICES = ("write", "cancel")
K8S_CONFIRM_CHOICES = (*CONFIRM_CHOICES, CONFIGURE_ADVANCED)
TOGGLE_CHOICES = ("disabled", "enabled")
NODE_CONFIG_CHOICES = ("skip (auto)", "configure per-node role and pin")
NODE_ROLE_CHOICES = ("auto", "prefill", "decode")
PIN_CHOICES = ("false", "true")
PAIR_MIN_HOSTS = 3
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def wizard_eligible(raw_argv: Sequence[str] | None) -> bool:
    """Return True when `raw_argv` is `['deploy', 'init']` with no extra flags."""
    return raw_argv is not None and list(raw_argv) == ["deploy", "init"]


def _split_preview(engine_count: int) -> str:
    """Format a default `P:D` engine role split preview for `engine_count` engines."""
    prefill = max(1, engine_count // 2)
    decode = max(1, engine_count - prefill)
    return f"{prefill}P:{decode}D"


def _ordered_backends() -> tuple[str, ...]:
    """Return registered backend names with `DEFAULT_BACKEND` listed first."""
    available = sorted(backend_names())
    if DEFAULT_BACKEND in available:
        return (DEFAULT_BACKEND, *(name for name in available if name != DEFAULT_BACKEND))
    return tuple(available)


def _validate_fleet_name(value: str) -> str | None:
    """Validate an SSH fleet label matching `deploy_init.FLEET_LABEL`."""
    stripped = value.strip()
    if not deploy_init.FLEET_LABEL.fullmatch(stripped):
        return (
            "Name must use lowercase letters, digits, '.', '_', or '-', "
            "starting with a letter or digit (at most 63 characters)."
        )
    return None


def _validate_nonempty_path(value: str) -> str | None:
    """Validate a non-empty file path free of control characters."""
    stripped = value.strip()
    if not stripped or len(stripped) > 4096 or _CONTROL_CHARS.search(stripped):
        return "Enter a valid file path."
    return None


def _validate_ssh_model(value: str) -> str | None:
    """Validate an SSH checkpoint directory or remote fetch URL via `deploy_init.Model.read`."""
    try:
        deploy_init.Model.read(value.strip())
    except ValueError as error:
        return str(error).removeprefix(f"--model {value.strip()}: ").removeprefix("--model: ")
    return None


def _validate_kubernetes_model(value: str) -> str | None:
    """Validate a Kubernetes served model name or `hf://` / `s3://` source."""
    if not value.strip():
        return "Enter a served model name or an hf:// or s3:// source."
    try:
        deploy_init.kubernetes_model_source(value)
    except ValueError as error:
        return str(error).removeprefix(f"--model {value.strip()}: ").removeprefix("--model: ")
    return None


def _validate_quantity(value: str) -> str | None:
    """Validate a positive Kubernetes memory quantity such as `96Gi`."""
    try:
        spec_warm_standby.parse_quantity_bytes(value.strip())
    except ValueError as error:
        return str(error)
    return None


def _validate_optional_tmpfs(value: str) -> str | None:
    """Validate an optional absolute non-system host tmpfs mount path."""
    stripped = value.strip()
    if not stripped:
        return None
    try:
        spec_warm_standby.validate_tmpfs_path(stripped)
    except ValueError as error:
        return str(error)
    return None


def _validate_optional_reserve_gib(value: str) -> str | None:
    """Validate an optional integer GiB host RAM reserve."""
    stripped = value.strip()
    if not stripped:
        return None
    return validate_int_range(
        stripped,
        minimum=1,
        maximum=spec_warm_standby.MAX_HOST_RAM_RESERVE_GIB,
        label="Host RAM reserve (GiB)",
    )


def _validate_target_utilization(value: str) -> str | None:
    """Validate an autoscaling target utilization fraction in `(0, 1]`."""
    err = validate_positive_float(value, maximum=1.0, label="Target utilization")
    return err


def _validate_nonnegative_float(
    value: str, *, label: str, maximum: float = 9_999_999.0
) -> str | None:
    """Validate a finite nonnegative decimal number within `[0, maximum]`."""
    stripped = value.strip()
    if not stripped:
        return f"{label} is required."
    try:
        parsed = float(stripped)
    except ValueError:
        return f"{label} must be a number."
    if not math.isfinite(parsed) or parsed < 0.0:
        return f"{label} must be 0 or greater."
    if parsed > maximum:
        return f"{label} must be at most {maximum:g}."
    return None


def _validate_optional_swing_shapes(value: str) -> str | None:
    """Validate an optional comma-separated list of engine shape names such as `gpu2`."""
    stripped = value.strip()
    if not stripped:
        return None
    parts = [part.strip() for part in stripped.split(",") if part.strip()]
    try:
        spec_autoscaling.validate_swing_shapes(parts)
    except ValueError as error:
        return str(error)
    return None


def _validate_k8s_node_names(value: str) -> str | None:
    """Validate 2 to 64 comma-separated Kubernetes node DNS subdomain names."""
    parts = [part.strip() for part in value.split(",") if part.strip()]
    if not 2 <= len(parts) <= 64:
        return "Enter between 2 and 64 comma-separated node names."
    for part in parts:
        err = validate_dns_subdomain(part, label=f"Node '{part}'")
        if err is not None:
            return err
    return None


def _format_nonnegative_decimal(value: str) -> str:
    """Format a validated nonnegative decimal string for CRD fields."""
    stripped = value.strip()
    if float(stripped) == 0.0:
        return "0"
    return format_positive_decimal(stripped)


def _extract_advanced_config(
    values: Mapping[str, str],
    *,
    prefix: str,
    default_nodes: Sequence[str],
    is_kubernetes: bool,
) -> tuple[
    dict[str, Any] | None,
    dict[str, Any] | None,
    dict[int, str],
    list[int],
    list[dict[str, Any]] | None,
]:
    """Extract optional warm-standby, autoscaling, and per-node settings from stepper values."""
    warm_block: dict[str, Any] | None = None
    if values.get(f"{prefix}_ws_enabled") == "enabled":
        size_limit = values.get(f"{prefix}_ws_size_limit", "96Gi").strip()
        if size_limit and _validate_quantity(size_limit) is None:
            warm_block = {"enabled": True, "sizeLimit": size_limit}
            tmpfs_path = values.get(f"{prefix}_ws_tmpfs_path", "").strip()
            if tmpfs_path and _validate_optional_tmpfs(tmpfs_path) is None:
                warm_block["tmpfsPath"] = tmpfs_path
            raw_reserve = values.get(f"{prefix}_ws_reserve_gib", "32").strip()
            if raw_reserve and _validate_optional_reserve_gib(raw_reserve) is None:
                reserve_gib = int(raw_reserve)
                if reserve_gib != spec_warm_standby.DEFAULT_MIN_HOST_RAM_RESERVE_GIB:
                    warm_block["minHostRamReserveGib"] = reserve_gib

    auto_block: dict[str, Any] | None = None
    if values.get(f"{prefix}_auto_enabled") == "enabled":
        raw_min = values.get(f"{prefix}_auto_min", "2").strip()
        raw_max = values.get(f"{prefix}_auto_max", str(max(2, len(default_nodes)))).strip()
        if raw_min.isdigit() and raw_max.isdigit():
            min_e, max_e = int(raw_min), int(raw_max)
            if 2 <= min_e <= max_e <= 64:
                auto_block = {"enabled": True, "minEngines": min_e, "maxEngines": max_e}
                raw_util = values.get(f"{prefix}_auto_util", "0.75").strip()
                if raw_util and _validate_target_utilization(raw_util) is None:
                    auto_block["targetUtilization"] = format_positive_decimal(raw_util)
                raw_stab = values.get(f"{prefix}_auto_stab", "300").strip()
                if (
                    raw_stab
                    and _validate_nonnegative_float(raw_stab, label="Stabilization") is None
                ):
                    auto_block["scaleDownStabilizationS"] = _format_nonnegative_decimal(raw_stab)
                raw_poll = values.get(f"{prefix}_auto_poll", "15").strip()
                if raw_poll and validate_positive_float(raw_poll) is None:
                    auto_block["pollIntervalS"] = format_positive_decimal(raw_poll)
                raw_shapes = values.get(f"{prefix}_auto_shapes", "").strip()
                if raw_shapes and _validate_optional_swing_shapes(raw_shapes) is None:
                    auto_block["swingShapes"] = [
                        part.strip() for part in raw_shapes.split(",") if part.strip()
                    ]

    node_roles: dict[int, str] = {}
    node_pins: list[int] = []
    k8s_nodes: list[dict[str, Any]] | None = None
    if values.get(f"{prefix}_nodes_configure") == NODE_CONFIG_CHOICES[1]:
        if is_kubernetes:
            raw_names = values.get(f"{prefix}_node_names", ",".join(default_nodes))
            active_nodes = [part.strip() for part in raw_names.split(",") if part.strip()]
        else:
            active_nodes = list(default_nodes)
        for idx in range(1, len(active_nodes) + 1):
            chosen_role = values.get(f"{prefix}_node_{idx}_role", "auto")
            if chosen_role in ("prefill", "decode"):
                node_roles[idx] = chosen_role
            if values.get(f"{prefix}_node_{idx}_pin") == "true":
                node_pins.append(idx)
        if is_kubernetes and len(active_nodes) >= 2:
            k8s_nodes = []
            for idx, node_name in enumerate(active_nodes, start=1):
                entry: dict[str, Any] = {"node": node_name}
                if idx in node_roles:
                    entry["role"] = node_roles[idx]
                if idx in node_pins:
                    entry["pin"] = True
                k8s_nodes.append(entry)

    return warm_block, auto_block, node_roles, node_pins, k8s_nodes


def _build_advanced_steps(
    values: Mapping[str, str],
    *,
    prefix: str,
    default_nodes: Sequence[str],
    is_kubernetes: bool,
) -> list[Step]:
    """Build optional interactive steps for warm standby, autoscaling, and per-node pins."""
    steps: list[Step] = [
        Step(
            key=f"{prefix}_ws_enabled",
            title="Warm standby cache",
            kind="choice",
            options=TOGGLE_CHOICES,
            notes=("Keep verified read-only checkpoint shards in host RAM for fast warm restore.",),
        )
    ]
    if values.get(f"{prefix}_ws_enabled") == "enabled":
        steps.extend(
            [
                Step(
                    key=f"{prefix}_ws_size_limit",
                    title="Warm standby size limit",
                    kind="text",
                    label="sizeLimit (e.g. 96Gi)",
                    default="96Gi",
                    validator=_validate_quantity,
                ),
                Step(
                    key=f"{prefix}_ws_tmpfs_path",
                    title="Warm standby tmpfs path",
                    kind="text",
                    label="tmpfsPath (optional, blank to skip)",
                    default="",
                    validator=_validate_optional_tmpfs,
                ),
                Step(
                    key=f"{prefix}_ws_reserve_gib",
                    title="Warm standby RAM reserve",
                    kind="text",
                    label="minHostRamReserveGib (default 32)",
                    default=str(spec_warm_standby.DEFAULT_MIN_HOST_RAM_RESERVE_GIB),
                    validator=_validate_optional_reserve_gib,
                ),
            ]
        )

    steps.append(
        Step(
            key=f"{prefix}_auto_enabled",
            title="Elastic autoscaling",
            kind="choice",
            options=TOGGLE_CHOICES,
            notes=("Scale unpinned swing engines automatically from router demand.",),
        )
    )
    if values.get(f"{prefix}_auto_enabled") == "enabled":
        min_raw = values.get(f"{prefix}_auto_min", "2").strip()
        min_val = int(min_raw) if min_raw.isdigit() else 2
        default_max = str(max(min_val, len(default_nodes), 2))

        def _validate_max_engines(value: str) -> str | None:
            return validate_int_range(value, minimum=min_val, maximum=64, label="maxEngines")

        steps.extend(
            [
                Step(
                    key=f"{prefix}_auto_min",
                    title="Autoscaling minEngines",
                    kind="text",
                    label="minEngines (2-64)",
                    default="2",
                    validator=lambda v: validate_int_range(
                        v, minimum=2, maximum=64, label="minEngines"
                    ),
                ),
                Step(
                    key=f"{prefix}_auto_max",
                    title="Autoscaling maxEngines",
                    kind="text",
                    label=f"maxEngines ({min_val}-64)",
                    default=default_max,
                    validator=_validate_max_engines,
                ),
                Step(
                    key=f"{prefix}_auto_util",
                    title="Autoscaling targetUtilization",
                    kind="text",
                    label="targetUtilization (0-1, default 0.75)",
                    default=str(spec_autoscaling.DEFAULT_TARGET_UTILIZATION),
                    validator=_validate_target_utilization,
                ),
                Step(
                    key=f"{prefix}_auto_stab",
                    title="Scale-down stabilization",
                    kind="text",
                    label="scaleDownStabilizationS (seconds, default 300)",
                    default="300",
                    validator=lambda v: _validate_nonnegative_float(
                        v, label="scaleDownStabilizationS"
                    ),
                ),
                Step(
                    key=f"{prefix}_auto_poll",
                    title="Autoscaling poll interval",
                    kind="text",
                    label="pollIntervalS (seconds, default 15)",
                    default="15",
                    validator=lambda v: validate_positive_float(
                        v, maximum=9_999_999.0, label="pollIntervalS"
                    ),
                ),
                Step(
                    key=f"{prefix}_auto_shapes",
                    title="Autoscaling swingShapes",
                    kind="text",
                    label="swingShapes (comma-separated, blank for all eligible)",
                    default="",
                    validator=_validate_optional_swing_shapes,
                ),
            ]
        )

    steps.append(
        Step(
            key=f"{prefix}_nodes_configure",
            title="Per-node roles and pins",
            kind="choice",
            options=NODE_CONFIG_CHOICES,
            notes=("Set initial prefill/decode role and pin flags on spec.engines.nodes[].",),
        )
    )
    if values.get(f"{prefix}_nodes_configure") == NODE_CONFIG_CHOICES[1]:
        if is_kubernetes:
            steps.append(
                Step(
                    key=f"{prefix}_node_names",
                    title="Explicit node names",
                    kind="text",
                    label="Node names (comma-separated, 2-64)",
                    default=",".join(default_nodes),
                    validator=_validate_k8s_node_names,
                )
            )
            raw_names = values.get(f"{prefix}_node_names", ",".join(default_nodes))
            active_nodes = [part.strip() for part in raw_names.split(",") if part.strip()]
        else:
            active_nodes = list(default_nodes)
        for idx, node_label in enumerate(active_nodes, start=1):
            steps.append(
                Step(
                    key=f"{prefix}_node_{idx}_role",
                    title=f"Engine {idx} ({node_label}) role",
                    kind="choice",
                    options=NODE_ROLE_CHOICES,
                )
            )
            steps.append(
                Step(
                    key=f"{prefix}_node_{idx}_pin",
                    title=f"Engine {idx} ({node_label}) pin",
                    kind="choice",
                    options=PIN_CHOICES,
                )
            )
    return steps


def _build_local_manifest(
    template_name: str,
    engine_count: int,
    port_base: int,
    accelerator: str,
) -> dict[str, Any]:
    """Build the `NarwhalFleet` dictionary for a local workstation deployment."""
    from ...dev import target as local_target

    local_block: dict[str, Any] = {
        "template": template_name,
        "engineCount": engine_count,
        "portBase": port_base,
    }
    tpl = local_target.installed().get(template_name)
    if tpl is None or local_target.starts_directly(tpl):
        local_block["accelerator"] = accelerator
    return {
        "apiVersion": "narwhal-inference.com/v1alpha1",
        "kind": "NarwhalFleet",
        "metadata": {"name": "fleet"},
        "spec": {"local": local_block},
    }


def _write_local_draft(
    base: Path,
    template_name: str,
    engine_count: int,
    port_base: int,
    accelerator: str,
) -> Path:
    """Write the local `runs/dev/fleet.yaml` manifest under `base` and return its path."""
    run_dir = base / LOCAL_RUN_DIR
    run_dir.mkdir(parents=True, exist_ok=True)
    out = run_dir / LOCAL_FLEET_FILE
    deploy_init._check_out(out)
    manifest = _build_local_manifest(template_name, engine_count, port_base, accelerator)
    out.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    return out


def _build_ssh_manifest(
    *,
    name: str,
    hosts: Sequence[str],
    known_hosts: str,
    secrets_filename: str,
    model: str,
    backend: str,
    transport: str,
    router_pair: bool,
    ttft_s: str,
    tpot_s: str,
    warm_standby: Mapping[str, Any] | None = None,
    autoscaling: Mapping[str, Any] | None = None,
    node_roles: Mapping[int, str] | None = None,
    node_pins: Sequence[int] | None = None,
) -> dict[str, Any]:
    """Build the `NarwhalFleet` dictionary for an SSH deployment without embedding secrets."""
    parsed_model = deploy_init.Model.read(model)
    host_entries = [
        {"name": f"host-{idx + 1}", "destination": dest} for idx, dest in enumerate(hosts)
    ]
    node_entries: list[dict[str, Any]] = (
        [{"node": host_entries[0]["name"]}, {"node": host_entries[0]["name"]}]
        if len(host_entries) == 1
        else [{"node": entry["name"]} for entry in host_entries]
    )
    roles_map = dict(node_roles or {})
    pins_set = set(node_pins or ())
    for idx, node_entry in enumerate(node_entries, start=1):
        if idx in roles_map:
            node_entry["role"] = roles_map[idx]
        if idx in pins_set:
            node_entry["pin"] = True
    model_block: dict[str, Any] = {
        "name": parsed_model.name,
        "treeSha256": "0" * 64,
    }
    if parsed_model.fetch is not None:
        fetch_block: dict[str, str] = {"source": parsed_model.fetch}
        if parsed_model.fetch.startswith("hf://"):
            fetch_block["revision"] = "0" * 40
        model_block["fetch"] = fetch_block
    launch_entries: list[dict[str, str]] = [{"name": "NARWHAL_ENGINE_BACKEND", "value": backend}]
    if transport != "auto":
        launch_entries.append({"name": "NARWHAL_TRANSFER_TRANSPORT", "value": transport})
    engines_block: dict[str, Any] = {
        "image": "registry.example.com/narwhal-engine@sha256:" + "0" * 64,
        "model": model_block,
        "nodes": node_entries,
        "launch": launch_entries,
    }
    if warm_standby and warm_standby.get("enabled"):
        engines_block["warmStandby"] = dict(warm_standby)
    ssh_block: dict[str, Any] = {
        "knownHosts": known_hosts,
        "secretsFile": secrets_filename,
        "modelDir": parsed_model.directory or f"/srv/models/{parsed_model.name}",
        "runDir": "/srv/narwhal/runs",
        "hosts": host_entries,
        "router": {"host": host_entries[0]["name"], "url": "http://192.0.2.11:8000"},
        "monitoring": {"fleetName": name},
    }
    if router_pair and len(host_entries) >= PAIR_MIN_HOSTS:
        ssh_block["standby"] = {"host": host_entries[1]["name"], "url": "http://192.0.2.12:8000"}
        ssh_block["loadBalancer"] = {
            "host": host_entries[2]["name"],
            "url": "http://192.0.2.13:8080",
        }
        ssh_block["lease"] = {"witnessHost": host_entries[2]["name"]}
    spec_block: dict[str, Any] = {
        "release": {
            "version": narwhal.__version__,
            "manifestSha256": "0" * 64,
        },
        "engines": engines_block,
        "slo": {
            "ttftS": format_positive_decimal(ttft_s),
            "tpotS": format_positive_decimal(tpot_s),
        },
        "ssh": ssh_block,
    }
    if autoscaling and autoscaling.get("enabled"):
        spec_block["autoscaling"] = dict(autoscaling)
    return {
        "apiVersion": "narwhal-inference.com/v1alpha1",
        "kind": "NarwhalFleet",
        "metadata": {"name": "fleet"},
        "spec": spec_block,
    }


def _write_ssh_draft(
    base: Path,
    *,
    name: str,
    hosts: Sequence[str],
    known_hosts: str,
    model: str,
    backend: str,
    transport: str,
    router_pair: bool,
    ttft_s: str,
    tpot_s: str,
    warm_standby: Mapping[str, Any] | None = None,
    autoscaling: Mapping[str, Any] | None = None,
    node_roles: Mapping[int, str] | None = None,
    node_pins: Sequence[int] | None = None,
) -> tuple[Path, Path]:
    """Write the SSH `narwhal-fleet.yaml` and mode-`0600` companion secrets file under `base`."""
    out = base / FLEET_FILE
    secrets_path = deploy_init.secrets_path(out)
    deploy_init._check_out(out, secrets_path)
    manifest = _build_ssh_manifest(
        name=name,
        hosts=hosts,
        known_hosts=known_hosts,
        secrets_filename=secrets_path.name,
        model=model,
        backend=backend,
        transport=transport,
        router_pair=router_pair,
        ttft_s=ttft_s,
        tpot_s=tpot_s,
        warm_standby=warm_standby,
        autoscaling=autoscaling,
        node_roles=node_roles,
        node_pins=node_pins,
    )
    problems = fleet_spec.check_document(manifest, target="ssh")
    if problems:
        raise ValueError("; ".join(problems))
    generated_secrets = {
        deploy_init.ROUTER_TOKEN_KEY: secrets.token_hex(32),
        deploy_init.ATTESTATION_KEY_KEY: secrets.token_hex(32),
    }
    if backend in backend_names() and engine_backend(backend).api_key_reason:
        generated_secrets[deploy_init.ENGINE_KEY_KEY] = secrets.token_hex(32)
    secrets_text = deploy_init.ssh_secrets_text(generated_secrets)
    write_private(secrets_path, secrets_text.encode("utf-8"))
    out.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    return out, secrets_path


def _write_kubernetes_draft(
    base: Path,
    *,
    namespace: str,
    model: str,
    model_claim: str,
    engines: int | None,
    gpus_per_engine: int,
    backend: str,
    transport: str,
    ttft_s: str,
    tpot_s: str,
    warm_standby: Mapping[str, Any] | None = None,
    autoscaling: Mapping[str, Any] | None = None,
    nodes: Sequence[Mapping[str, Any]] | None = None,
) -> Path:
    """Write a schema-valid Kubernetes `narwhal-fleet.yaml` manifest under `base`."""
    out = base / FLEET_FILE
    written = deploy_init.kubernetes_init(
        out,
        namespace=namespace,
        model=model,
        model_claim=model_claim,
        backend=backend,
        transport=None if transport == "auto" else transport,
        engines=None if nodes else engines,
        gpus_per_engine=gpus_per_engine,
        ttft_s=format_positive_decimal(ttft_s),
        tpot_s=format_positive_decimal(tpot_s),
        warm_standby=warm_standby,
        autoscaling=autoscaling,
        nodes=nodes,
    )
    return written.out


def _local_ttft_hint(model_path: str, ttft_s: str) -> str:
    """Format an offline workstation `config.json` availability note for `model_path`."""
    candidate = Path(model_path)
    config_file = candidate / "config.json" if candidate.is_dir() else candidate
    if not config_file.is_file():
        return "TTFT budget check: skipped (model config.json not on workstation)"
    return f"TTFT budget check: config.json found locally (target {ttft_s}s)"


def _build_local_steps(
    values: Mapping[str, str],
    ordered_templates: tuple[str, ...],
) -> list[Step]:
    """Build the step list for the `local` target flow."""
    tpl = values.get("local_template", ordered_templates[0])
    count_raw = values.get("local_engines", "4")
    port_raw = values.get("local_port", "18000")
    accel = values.get("local_accel", "auto")
    engine_count = int(count_raw) if count_raw.isdigit() else 4
    port_base = int(port_raw) if port_raw.isdigit() else 18000
    preview_yaml = yaml.safe_dump(
        _build_local_manifest(tpl, engine_count, port_base, accel),
        sort_keys=False,
    )
    summary_notes = (
        f"Template: {tpl}",
        f"Topology: {engine_count} engines ({_split_preview(engine_count)})",
        f"Router URL: http://127.0.0.1:{port_base}",
        f"Accelerator: {accel}",
    )
    return [
        Step(
            key="local_template",
            title="Local template",
            kind="choice",
            options=ordered_templates,
        ),
        Step(
            key="local_engines",
            title="Engine count",
            kind="text",
            label="Engines (2-8)",
            default="4",
            validator=lambda v: validate_int_range(v, minimum=2, maximum=8, label="Engine count"),
        ),
        Step(
            key="local_port",
            title="Router port base",
            kind="text",
            label="Port base (1-65535)",
            default="18000",
            validator=validate_port,
        ),
        Step(
            key="local_accel",
            title="Accelerator",
            kind="choice",
            options=("auto", "none"),
        ),
        Step(
            key="local_confirm",
            title="Confirm local fleet.yaml",
            kind="choice",
            options=CONFIRM_CHOICES,
            notes=summary_notes,
            code_title=f"YAML preview ({LOCAL_RUN_DIR / LOCAL_FLEET_FILE}):",
            code_preview=preview_yaml,
        ),
    ]


def _build_ssh_steps(
    values: Mapping[str, str],
    ordered_backends: tuple[str, ...],
) -> list[Step]:
    """Build the step list for the `ssh` target flow."""
    name = values.get("ssh_name", deploy_init.FLEET_NAME)
    hosts_raw = values.get("ssh_hosts", "deploy@host-a.example.com,deploy@host-b.example.com")
    hosts = [item.strip() for item in hosts_raw.split(",") if item.strip()]
    known_hosts = values.get("ssh_known_hosts", "ssh.known_hosts")
    model = values.get("ssh_model", "/srv/models/served-model")
    backend = values.get("ssh_backend", ordered_backends[0])
    transport = values.get("ssh_transport", "auto")
    router_mode = values.get("ssh_router_mode", "single")
    ttft_s = values.get("ssh_ttft_s", "2.0")
    tpot_s = values.get("ssh_tpot_s", "0.05")

    pair_warning = (
        (f"Warning: router-pair requires at least {PAIR_MIN_HOSTS} hosts (have {len(hosts)}).",)
        if len(hosts) < PAIR_MIN_HOSTS
        else ()
    )
    router_pair = router_mode == "router-pair" and len(hosts) >= PAIR_MIN_HOSTS
    preview_notes = [
        f"Fleet: {name}  ({len(hosts)} host(s), {_split_preview(max(2, len(hosts)))})",
        f"Model: {model}  backend={backend}  transport={transport}",
        f"SLO: ttft={ttft_s}s  tpot={tpot_s}s",
        f"Secrets: {SECRETS_FILE} (mode 0600, generated on write)",
        _local_ttft_hint(model, ttft_s),
    ]
    if router_mode == "router-pair" and len(hosts) < PAIR_MIN_HOSTS:
        preview_notes.append(
            f"Warning: router-pair disabled because fewer than {PAIR_MIN_HOSTS} hosts were given."
        )
    preview_yaml = ""
    if (
        hosts
        and _validate_ssh_model(model) is None
        and validate_positive_float(ttft_s) is None
        and validate_positive_float(tpot_s) is None
    ):
        preview_yaml = yaml.safe_dump(
            _build_ssh_manifest(
                name=name,
                hosts=hosts,
                known_hosts=known_hosts,
                secrets_filename=SECRETS_FILE,
                model=model,
                backend=backend,
                transport=transport,
                router_pair=router_pair,
                ttft_s=ttft_s,
                tpot_s=tpot_s,
            ),
            sort_keys=False,
        )
    steps = [
        Step(
            key="ssh_name",
            title="Fleet name",
            kind="text",
            label="Name",
            default=deploy_init.FLEET_NAME,
            validator=_validate_fleet_name,
        ),
        Step(
            key="ssh_hosts",
            title="SSH hosts",
            kind="text",
            label="Hosts (comma-separated)",
            default="deploy@host-a.example.com,deploy@host-b.example.com",
            validator=validate_host_specs,
        ),
        Step(
            key="ssh_known_hosts",
            title="Pinned host keys",
            kind="text",
            label="known_hosts path",
            default="ssh.known_hosts",
            validator=_validate_nonempty_path,
        ),
        Step(
            key="ssh_model",
            title="Model source",
            kind="text",
            label="Model path or hf:// / s3:// source",
            default="/srv/models/served-model",
            validator=_validate_ssh_model,
        ),
        Step(
            key="ssh_backend",
            title="Engine backend",
            kind="choice",
            options=ordered_backends,
        ),
        Step(
            key="ssh_transport",
            title="KV transport",
            kind="choice",
            options=TRANSPORTS,
        ),
        Step(
            key="ssh_router_mode",
            title="Router mode",
            kind="choice",
            options=ROUTER_MODES,
            notes=pair_warning,
        ),
        Step(
            key="ssh_ttft_s",
            title="TTFT SLO",
            kind="text",
            label="TTFT target (seconds)",
            default="2.0",
            validator=lambda v: validate_positive_float(v, label="TTFT target"),
        ),
        Step(
            key="ssh_tpot_s",
            title="TPOT SLO",
            kind="text",
            label="TPOT target (seconds)",
            default="0.05",
            validator=lambda v: validate_positive_float(v, label="TPOT target"),
        ),
        Step(
            key="ssh_confirm",
            title="Write mode",
            kind="choice",
            options=WRITE_MODES,
            notes=tuple(preview_notes),
            code_title=f"YAML preview ({FLEET_FILE}):",
            code_preview=preview_yaml,
        ),
    ]
    if values.get("ssh_confirm") == CONFIGURE_ADVANCED:
        default_ssh_nodes = (
            ["host-1", "host-1"]
            if len(hosts) == 1
            else [f"host-{idx + 1}" for idx in range(len(hosts))]
        )
        steps.extend(
            _build_advanced_steps(
                values,
                prefix="ssh",
                default_nodes=default_ssh_nodes,
                is_kubernetes=False,
            )
        )
        warm_block, auto_block, node_roles, node_pins, _ = _extract_advanced_config(
            values,
            prefix="ssh",
            default_nodes=default_ssh_nodes,
            is_kubernetes=False,
        )
        final_notes = list(preview_notes)
        final_yaml = ""
        if (
            hosts
            and _validate_ssh_model(model) is None
            and validate_positive_float(ttft_s) is None
            and validate_positive_float(tpot_s) is None
        ):
            doc = _build_ssh_manifest(
                name=name,
                hosts=hosts,
                known_hosts=known_hosts,
                secrets_filename=SECRETS_FILE,
                model=model,
                backend=backend,
                transport=transport,
                router_pair=router_pair,
                ttft_s=ttft_s,
                tpot_s=tpot_s,
                warm_standby=warm_block,
                autoscaling=auto_block,
                node_roles=node_roles or None,
                node_pins=node_pins or None,
            )
            final_yaml = yaml.safe_dump(doc, sort_keys=False)
            final_notes.extend(
                f"Warning: {problem}" for problem in fleet_spec.check_document(doc, target="ssh")
            )
        steps.append(
            Step(
                key="ssh_final_confirm",
                title="Write mode",
                kind="choice",
                options=FINAL_WRITE_MODES,
                notes=tuple(final_notes),
                code_title=f"YAML preview ({FLEET_FILE}):",
                code_preview=final_yaml,
            )
        )
    return steps


def _build_kubernetes_steps(
    values: Mapping[str, str],
    ordered_backends: tuple[str, ...],
) -> list[Step]:
    """Build the step list for the `kubernetes` target flow."""
    namespace = values.get("k8s_namespace", deploy_init.KUBERNETES_NAMESPACE)
    model = values.get("k8s_model", deploy_init.KUBERNETES_MODEL)
    claim = values.get("k8s_claim", deploy_init.KUBERNETES_MODEL_CLAIM)
    nodes_raw = values.get("k8s_engines", "2")
    gpus_raw = values.get("k8s_gpus_per_engine", "1")
    backend = values.get("k8s_backend", ordered_backends[0])
    transport = values.get("k8s_transport", "auto")
    ttft_s = values.get("k8s_ttft_s", "2.0")
    tpot_s = values.get("k8s_tpot_s", "0.05")

    engines = int(nodes_raw) if nodes_raw.isdigit() else 2
    gpus_per_engine = int(gpus_raw) if gpus_raw.isdigit() else 1
    preview_yaml = ""
    try:
        if validate_positive_float(ttft_s) is None and validate_positive_float(tpot_s) is None:
            tree, _, _ = deploy_init.build_kubernetes_tree(
                namespace=namespace,
                model=model,
                model_claim=claim,
                backend=backend,
                transport=None if transport == "auto" else transport,
                engines=engines,
                gpus_per_engine=gpus_per_engine,
                ttft_s=format_positive_decimal(ttft_s),
                tpot_s=format_positive_decimal(tpot_s),
            )
            doc = {
                "apiVersion": "narwhal-inference.com/v1alpha1",
                "kind": "NarwhalFleet",
                "metadata": {"name": "fleet", "namespace": namespace},
                "spec": tree.root,
            }
            preview_yaml = yaml.safe_dump(doc, sort_keys=False)
    except ValueError:
        preview_yaml = ""

    summary_notes = (
        f"Namespace: {namespace}  (Nodes: {engines}, {gpus_per_engine} GPU(s)/engine)",
        f"Model: {model}  PVC={claim}  backend={backend}  transport={transport}",
        f"SLO: ttft={ttft_s}s  tpot={tpot_s}s",
        "Secrets: controller-managed Kubernetes Secrets (no raw secrets in manifest)",
    )

    def _validate_k8s_gpus(raw: str) -> str | None:
        """Validate `gpusPerEngine` against `[1, 64]` and the chosen engine backend."""
        range_err = validate_int_range(raw, minimum=1, maximum=64, label="GPUs per engine")
        if range_err is not None:
            return range_err
        try:
            deploy_init.build_kubernetes_tree(
                namespace="narwhal",
                model="served-model",
                backend=backend,
                gpus_per_engine=int(raw.strip()),
            )
        except ValueError as exc:
            return str(exc)
        return None

    steps = [
        Step(
            key="k8s_namespace",
            title="Kubernetes namespace",
            kind="text",
            label="Namespace",
            default=deploy_init.KUBERNETES_NAMESPACE,
            validator=lambda v: validate_dns_label(v, label="Namespace"),
        ),
        Step(
            key="k8s_model",
            title="Model source",
            kind="text",
            label="Served model name or hf:// / s3:// source",
            default=deploy_init.KUBERNETES_MODEL,
            validator=_validate_kubernetes_model,
        ),
        Step(
            key="k8s_claim",
            title="Model volume PVC",
            kind="text",
            label="PersistentVolumeClaim name",
            default=deploy_init.KUBERNETES_MODEL_CLAIM,
            validator=lambda v: validate_dns_subdomain(v, label="Claim name"),
        ),
        Step(
            key="k8s_backend",
            title="Engine backend",
            kind="choice",
            options=ordered_backends,
        ),
        Step(
            key="k8s_engines",
            title="Engine nodes",
            kind="text",
            label="GPU node count (1-64)",
            default="2",
            validator=lambda v: validate_int_range(v, minimum=1, maximum=64, label="Node count"),
        ),
        Step(
            key="k8s_gpus_per_engine",
            title="GPUs per engine",
            kind="text",
            label="GPUs per engine (1-64)",
            default="1",
            validator=_validate_k8s_gpus,
        ),
        Step(
            key="k8s_transport",
            title="KV transport",
            kind="choice",
            options=TRANSPORTS,
        ),
        Step(
            key="k8s_ttft_s",
            title="TTFT SLO",
            kind="text",
            label="TTFT target (seconds)",
            default="2.0",
            validator=lambda v: validate_positive_float(v, label="TTFT target"),
        ),
        Step(
            key="k8s_tpot_s",
            title="TPOT SLO",
            kind="text",
            label="TPOT target (seconds)",
            default="0.05",
            validator=lambda v: validate_positive_float(v, label="TPOT target"),
        ),
        Step(
            key="k8s_confirm",
            title="Confirm Kubernetes NarwhalFleet",
            kind="choice",
            options=K8S_CONFIRM_CHOICES,
            notes=summary_notes,
            code_title=f"YAML preview ({FLEET_FILE}):",
            code_preview=preview_yaml,
        ),
    ]
    if values.get("k8s_confirm") == CONFIGURE_ADVANCED:
        default_k8s_nodes = [f"node-{idx}" for idx in range(1, max(2, engines) + 1)]
        steps.extend(
            _build_advanced_steps(
                values,
                prefix="k8s",
                default_nodes=default_k8s_nodes,
                is_kubernetes=True,
            )
        )
        warm_block, auto_block, _, _, k8s_nodes = _extract_advanced_config(
            values,
            prefix="k8s",
            default_nodes=default_k8s_nodes,
            is_kubernetes=True,
        )
        final_notes = list(summary_notes)
        final_yaml = ""
        try:
            if validate_positive_float(ttft_s) is None and validate_positive_float(tpot_s) is None:
                tree, _, _ = deploy_init.build_kubernetes_tree(
                    namespace=namespace,
                    model=model,
                    model_claim=claim,
                    backend=backend,
                    transport=None if transport == "auto" else transport,
                    engines=None if k8s_nodes else engines,
                    gpus_per_engine=gpus_per_engine,
                    ttft_s=format_positive_decimal(ttft_s),
                    tpot_s=format_positive_decimal(tpot_s),
                    warm_standby=warm_block,
                    autoscaling=auto_block,
                    nodes=k8s_nodes,
                )
                doc = {
                    "apiVersion": "narwhal-inference.com/v1alpha1",
                    "kind": "NarwhalFleet",
                    "metadata": {"name": "fleet", "namespace": namespace},
                    "spec": tree.root,
                }
                final_yaml = yaml.safe_dump(doc, sort_keys=False)
        except ValueError as exc:
            final_notes.append(f"Warning: {exc}")
        steps.append(
            Step(
                key="k8s_final_confirm",
                title="Confirm Kubernetes NarwhalFleet",
                kind="choice",
                options=CONFIRM_CHOICES,
                notes=tuple(final_notes),
                code_title=f"YAML preview ({FLEET_FILE}):",
                code_preview=final_yaml,
            )
        )
    return steps


def _wizard_console(stream: TextIO, theme: NarwhalTheme) -> Console:
    """Create a Rich `Console` for the interactive stepper honoring `theme` and `NO_COLOR`."""
    env = dict(os.environ)
    if env.get("TERM", "").strip().lower() in ("", "dumb", "unknown"):
        env["TERM"] = "xterm-256color"
    color_sys: ForcedColorSystem | None = None
    if not theme.no_color:
        colorterm = env.get("COLORTERM", "").strip().lower()
        color_sys = "truecolor" if colorterm in ("truecolor", "24bit") else "256"
    return Console(
        file=stream,
        highlight=False,
        markup=False,
        force_terminal=True,
        no_color=theme.no_color,
        color_system=color_sys,
        _environ=env,
    )


def _stamp_completion(
    console: Console,
    stepper: FramelessStepper,
    completed: Sequence[tuple[str, str]],
    warnings: Sequence[str],
    wrote_line: str,
    next_commands: Sequence[str],
) -> None:
    """Print frameless completed-step summaries, warnings, output path, and next commands."""
    theme = stepper.theme
    check = "+" if console.options.ascii_only else "✓"
    for line in stepper.completed_lines(completed[:-1]):
        console.print(line)
    for warning in warnings:
        console.print(Text(warning, style=theme.warn), soft_wrap=True)
    console.print(
        Text.assemble((f"{check} ", theme.ok), (wrote_line, theme.strong)),
        soft_wrap=True,
    )
    for cmd in next_commands:
        console.print(
            Text.assemble(("Next: ", theme.muted), (cmd, theme.command)),
            soft_wrap=True,
        )


def run_init_wizard(
    *,
    keys: KeyReader | None = None,
    out_stream: TextIO | None = None,
    cwd: Path | None = None,
    console: Console | None = None,
    theme: NarwhalTheme | None = None,
    local_writer: Callable[[Path, str, int, int, str], Path] | None = None,
    ssh_online_writer: Callable[[dict[str, Any]], int] | None = None,
    kubernetes_writer: Callable[..., Path] | None = None,
) -> int:
    """Run the interactive setup wizard and return 0 on write or 130 on cancel."""
    from ...dev import target as local_target

    base = Path.cwd() if cwd is None else cwd
    stream = sys.stdout if out_stream is None else out_stream
    resolved_theme = active_theme() if theme is None else theme
    active_console = _wizard_console(stream, resolved_theme) if console is None else console

    templates = list(local_target.installed().keys())
    default_tpl = local_target.default_template()
    ordered_templates = (default_tpl, *(t for t in templates if t != default_tpl))
    ordered_backends = _ordered_backends()

    target_step = Step(
        key="target",
        title="Target",
        kind="choice",
        options=TARGETS,
        notes=("Choose where this Narwhal fleet runs.",),
    )

    def build_steps(values: Mapping[str, str]) -> list[Step]:
        """Assemble the full dynamic step sequence for the currently selected target."""
        target = values.get("target")
        if target is None:
            return [target_step]
        if target == "local":
            return [target_step, *_build_local_steps(values, ordered_templates)]
        if target == "kubernetes":
            return [target_step, *_build_kubernetes_steps(values, ordered_backends)]
        return [target_step, *_build_ssh_steps(values, ordered_backends)]

    raw_ctx = RawTerminal(sys.stdin) if keys is None else None
    reader: KeyReader = keys if keys is not None else PosixKeyReader(sys.stdin)
    stepper = FramelessStepper(
        active_console,
        reader,
        build_steps,
        heading="narwhal deploy init",
        theme=resolved_theme,
    )
    try:
        if raw_ctx is not None:
            with raw_ctx:
                outcome = stepper.run()
        else:
            outcome = stepper.run()
    except KeyboardInterrupt:
        active_console.print(Text("Cancelled. No files written.", style=resolved_theme.warn))
        return 130

    if outcome.cancelled:
        active_console.print(Text("Cancelled. No files written.", style=resolved_theme.warn))
        return 130

    chosen = outcome.values
    target = chosen["target"]
    if target == "local":
        if chosen.get("local_confirm") != "write":
            active_console.print(Text("Cancelled. No files written.", style=resolved_theme.warn))
            return 130
        writer = local_writer or _write_local_draft
        out = writer(
            base,
            chosen["local_template"],
            int(chosen["local_engines"]),
            int(chosen["local_port"]),
            chosen["local_accel"],
        )
        _stamp_completion(
            active_console,
            stepper,
            outcome.completed,
            outcome.warnings,
            f"Wrote {out}",
            (
                "narwhal doctor --target local",
                "narwhal deploy run --target local",
            ),
        )
        return 0

    if target == "kubernetes":
        k8s_confirm = chosen.get("k8s_confirm")
        k8s_action = (
            chosen.get("k8s_final_confirm") if k8s_confirm == CONFIGURE_ADVANCED else k8s_confirm
        )
        if k8s_action != "write":
            active_console.print(Text("Cancelled. No files written.", style=resolved_theme.warn))
            return 130
        k8s_engines = int(chosen["k8s_engines"])
        default_k8s_nodes = [f"node-{idx}" for idx in range(1, max(2, k8s_engines) + 1)]
        if k8s_confirm == CONFIGURE_ADVANCED:
            warm_block, auto_block, _, _, k8s_nodes = _extract_advanced_config(
                chosen,
                prefix="k8s",
                default_nodes=default_k8s_nodes,
                is_kubernetes=True,
            )
        else:
            warm_block, auto_block, k8s_nodes = None, None, None
        k8s_writer = kubernetes_writer or _write_kubernetes_draft
        k8s_extra: dict[str, Any] = {}
        if warm_block is not None:
            k8s_extra["warm_standby"] = warm_block
        if auto_block is not None:
            k8s_extra["autoscaling"] = auto_block
        if k8s_nodes is not None:
            k8s_extra["nodes"] = k8s_nodes
        out = k8s_writer(
            base,
            namespace=chosen["k8s_namespace"],
            model=chosen["k8s_model"],
            model_claim=chosen["k8s_claim"],
            engines=None if k8s_nodes else k8s_engines,
            gpus_per_engine=int(chosen["k8s_gpus_per_engine"]),
            backend=chosen["k8s_backend"],
            transport=chosen["k8s_transport"],
            ttft_s=chosen["k8s_ttft_s"],
            tpot_s=chosen["k8s_tpot_s"],
            **k8s_extra,
        )
        _stamp_completion(
            active_console,
            stepper,
            outcome.completed,
            outcome.warnings,
            f"Wrote {out}",
            (
                f"narwhal config validate --fleet {out}",
                deploy_init.next_kubernetes_plan(out),
            ),
        )
        return 0

    ssh_confirm = chosen.get("ssh_confirm", "cancel")
    write_mode = (
        chosen.get("ssh_final_confirm", "cancel")
        if ssh_confirm == CONFIGURE_ADVANCED
        else ssh_confirm
    )
    if write_mode == "cancel":
        active_console.print(Text("Cancelled. No files written.", style=resolved_theme.warn))
        return 130
    hosts = [item.strip() for item in chosen["ssh_hosts"].split(",") if item.strip()]
    router_pair = chosen["ssh_router_mode"] == "router-pair" and len(hosts) >= PAIR_MIN_HOSTS
    ttft_s = format_positive_decimal(chosen["ssh_ttft_s"])
    tpot_s = format_positive_decimal(chosen["ssh_tpot_s"])
    default_ssh_nodes = (
        ["host-1", "host-1"]
        if len(hosts) == 1
        else [f"host-{idx + 1}" for idx in range(len(hosts))]
    )
    if ssh_confirm == CONFIGURE_ADVANCED:
        warm_block, auto_block, node_roles, node_pins, _ = _extract_advanced_config(
            chosen,
            prefix="ssh",
            default_nodes=default_ssh_nodes,
            is_kubernetes=False,
        )
    else:
        warm_block, auto_block, node_roles, node_pins = None, None, {}, []
    ssh_extra: dict[str, Any] = {}
    if warm_block is not None:
        ssh_extra["warm_standby"] = warm_block
    if auto_block is not None:
        ssh_extra["autoscaling"] = auto_block
    if node_roles:
        ssh_extra["node_roles"] = node_roles
    if node_pins:
        ssh_extra["node_pins"] = node_pins
    if write_mode == FINAL_WRITE_MODES[1]:
        online_payload: dict[str, Any] = {
            "name": chosen["ssh_name"],
            "hosts": hosts,
            "known_hosts": chosen["ssh_known_hosts"],
            "model": chosen["ssh_model"],
            "backend": chosen["ssh_backend"],
            "transport": chosen["ssh_transport"],
            "router_pair": router_pair,
            "ttft_s": ttft_s,
            "tpot_s": tpot_s,
            **ssh_extra,
        }
        if ssh_online_writer is not None:
            return ssh_online_writer(online_payload)
        from ... import command_results as results
        from ..pipeline import progress

        out_path = base / FLEET_FILE
        transport_opt = None if chosen["ssh_transport"] == "auto" else str(chosen["ssh_transport"])
        with progress.working(active_console, "Reading the hosts") as step_cb:
            written = deploy_init.ssh_init(
                out_path,
                hosts,
                chosen["ssh_model"],
                known_hosts=chosen["ssh_known_hosts"],
                backend=chosen["ssh_backend"],
                transport=transport_opt,
                name=chosen["ssh_name"],
                router_pair=router_pair,
                ttft_s=ttft_s,
                tpot_s=tpot_s,
                signed=True,
                step=step_cb,
                **ssh_extra,
            )
        results.add_artifact("fleet", written.out)
        results.add_artifact("secrets", written.secrets)
        results.set_data(written.data())
        _stamp_completion(
            active_console,
            stepper,
            outcome.completed,
            (*outcome.warnings, *written.warnings),
            f"Wrote {written.out} and {written.secrets} (mode 0600)",
            tuple(written.next_steps) or ("narwhal doctor --target ssh", "narwhal deploy plan"),
        )
        return 0
    out, sec = _write_ssh_draft(
        base,
        name=chosen["ssh_name"],
        hosts=hosts,
        known_hosts=chosen["ssh_known_hosts"],
        model=chosen["ssh_model"],
        backend=chosen["ssh_backend"],
        transport=chosen["ssh_transport"],
        router_pair=router_pair,
        ttft_s=ttft_s,
        tpot_s=tpot_s,
        **ssh_extra,
    )
    _stamp_completion(
        active_console,
        stepper,
        outcome.completed,
        outcome.warnings,
        f"Wrote {out} and {sec} (mode 0600)",
        (
            "narwhal doctor --target ssh",
            "narwhal deploy plan",
        ),
    )
    return 0
