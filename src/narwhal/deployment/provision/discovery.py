"""SSH engine-host discovery and derived deployment configuration files."""

from __future__ import annotations

import inspect
import ipaddress
import json
import posixpath
import re
import shlex
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import asdict
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from narwhal.files import digest as file_digest
from narwhal.files import write_private

from ...engines.connector import EngineShape, transfer_pair_problems
from ...types import RoleModel
from ..launch_engine import checkpoint as checkpoint_manifest
from ..launch_engine.accelerators import HCA_COUNTERS_MISSING, hca_counter_errors
from ..launch_engine.backend import EngineLauncher, ModelFormats, engine_backend
from ..launch_engine.plan import DEFAULT_KV_CACHE_DTYPE, MODEL_DTYPES, option
from ..pipeline.commands import Shell
from ..spec import router_settings, topology, warm_standby
from ..spec.hosts import SSH, Host, load_hosts, parallel
from ..spec.inputs import node_number
from ..spec.role_env import ATTESTATION_KEY_PATH, select_values, write_environment
from ..spec.topology import PROBE as TOPOLOGY_PROBE
from .engine_launch import load_launches
from .inspection_probe import SHARED

PROBE = (
    SHARED
    + inspect.getsource(hca_counter_errors)
    + r'''
image = json.loads(command(["docker", "image", "inspect", inputs["image"]]))[0]
loader = subprocess.run(
    ["docker", "run", "--rm", "--network", "none", "--entrypoint", "/bin/sh", image["Id"]]
    + ["-c", "command -v cat"],
    capture_output=True,
)
if loader.returncode:
    raise RuntimeError(
        "The engine image has no /bin/sh with cat, which the container needs to load its "
        "credential files before the engine starts"
    )
model = model_facts(inputs["model_dir"])
packages_code = """
import json, re, sys
from importlib.metadata import distributions
wanted = re.compile(sys.argv[1])
print(json.dumps({d.metadata['Name'].lower(): d.version for d in distributions()
                  if wanted.fullmatch(d.metadata['Name'].lower())}))
"""
packages = json.loads(
    command(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--entrypoint",
            "python3",
            image["Id"],
            "-c",
            packages_code,
            inputs["packages"],
        ]
    )
)
runtime, gpus, common_devices = gpu_inventory(command)
interfaces = json.loads(command(["ip", "-json", "address", "show", "dev", inputs["interface"]]))
if not interfaces:
    raise RuntimeError("Selected fabric interface is unavailable")
if not Path(inputs["run_dir"]).is_dir():
    raise RuntimeError("Selected run directory is unavailable")
environment = image_environment(
    [entry.partition("=")[::2] for entry in image.get("Config", {}).get("Env", []) or []],
    tuple(inputs["environment_prefixes"]),
    set(inputs["managed_environment"]),
)
print(
    json.dumps(
        {
            "hostname": command(["hostname"]).strip(),
            "image_id": image["Id"],
            **model,
            "packages": packages,
            "runtime": runtime,
            "gpus": gpus,
            "common_devices": common_devices,
            "drivers": driver_identity(command),
            "interfaces": interfaces,
            "image_environment": environment,
            "hca_counters": hca_counter_errors(inputs.get("hca_ports", [])),
            "host_memory": host_memory_facts(inputs.get("warm_standby_tmpfs_path", "")),
        }
    )
)
'''
)


def value(env: Mapping[str, str], node: int, field: str, default: str = "") -> str:
    """Return a per-engine setting, falling back to the fleet-wide variable."""
    return env.get(f"NARWHAL_NODE_{node}_{field}", env.get(f"NARWHAL_{field}", default))


def nccl_port(env: Mapping[str, str], node: int, default: str = "") -> str | None:
    """Return the engine's NCCL port, or None for backends without an NCCL port flag."""
    try:
        flag = engine_backend(env.get("NARWHAL_ENGINE_BACKEND")).engine_launcher().nccl_port_flag
    except ValueError:
        return None
    if flag is None:
        return None
    try:
        args = json.loads(value(env, node, "ENGINE_ARGS", "[]"))
    except json.JSONDecodeError:
        args = []
    chosen = option(args, flag) if isinstance(args, list) else None
    return chosen or value(env, node, "NCCL_PORT", default)


def dp_rpc_port(env: Mapping[str, str], node: int) -> str | None:
    """Return a multi-DP engine's RPC port, or None when `dp=1` or unsupported."""
    if topology.engine_dp_size(env, node) <= 1:
        return None
    try:
        flag = engine_backend(env.get("NARWHAL_ENGINE_BACKEND")).engine_launcher().dp_rpc_port_flag
    except ValueError:
        return None
    if flag is None:
        return None
    try:
        args = json.loads(value(env, node, "ENGINE_ARGS", "[]"))
    except json.JSONDecodeError:
        args = []
    chosen = option(args, flag) if isinstance(args, list) else None
    return chosen or str(topology.DP_RPC_BASE + node)


def _joined(items: Sequence[str], conjunction: str = " and ") -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + conjunction + items[-1]


_ROUTED_EXPERT_KEYS = (
    "num_routed_experts",
    "n_routed_experts",
    "num_local_experts",
    "num_experts",
)


def _positive_model_dim(mapping: Mapping[str, Any], *names: str) -> int | None:
    for name in names:
        raw = mapping.get(name)
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            return raw
    return None


def _parse_int_input(
    env: Mapping[str, str], node: int, field: str, default: int | None = None
) -> tuple[int | None, str | None]:
    own = f"NARWHAL_NODE_{node}_{field}"
    fleet_name = f"NARWHAL_{field}"
    present = own in env or fleet_name in env
    name = own if own in env else fleet_name
    if not present:
        return default, None
    raw = value(env, node, field)
    stripped = raw.strip()
    if not (stripped.isascii() and stripped.isdecimal()) or int(stripped) < 1:
        return None, f"engine-{node}: {name} {raw!r} must be a whole number of at least 1"
    return int(stripped), None


def _parse_bool_input(env: Mapping[str, str], node: int, field: str) -> tuple[bool, str | None]:
    own = f"NARWHAL_NODE_{node}_{field}"
    fleet_name = f"NARWHAL_{field}"
    present = own in env or fleet_name in env
    name = own if own in env else fleet_name
    if not present:
        return False, None
    raw = value(env, node, field).strip()
    if raw not in ("true", "false"):
        return False, f"engine-{node}: {name} {raw!r} must be true or false"
    return raw == "true", None


def parallel_layout(
    env: Mapping[str, str], node: int, count: int | None
) -> tuple[tuple[int | None, int, bool, bool, int], list[str]]:
    """Parse and validate an engine's `(tp, dp, ep, dwdp, dcp)` layout against GPU `count`."""
    tp, tp_err = _parse_int_input(env, node, "TENSOR_PARALLEL_SIZE")
    dp_val, dp_err = _parse_int_input(env, node, "DATA_PARALLEL_SIZE", default=1)
    ep, ep_err = _parse_bool_input(env, node, "EXPERT_PARALLEL")
    dwdp, dwdp_err = _parse_bool_input(env, node, "DWDP")
    dcp_val, dcp_err = _parse_int_input(env, node, "DCP_SIZE", default=1)
    problems = [err for err in (tp_err, dp_err, ep_err, dwdp_err, dcp_err) if err is not None]
    dp = dp_val if dp_val is not None else 1
    dcp = dcp_val if dcp_val is not None else 1
    if dwdp and not ep:
        problems.append(f"engine-{node}: DWDP requires EXPERT_PARALLEL to be true")
    if problems:
        return (tp, dp, ep, dwdp, dcp), problems
    wide = dp > 1 or ep or dwdp or dcp > 1
    if tp is None and count is not None:
        if count % dp != 0:
            dp_name = (
                f"NARWHAL_NODE_{node}_DATA_PARALLEL_SIZE"
                if f"NARWHAL_NODE_{node}_DATA_PARALLEL_SIZE" in env
                else "NARWHAL_DATA_PARALLEL_SIZE"
            )
            problems.append(
                f"engine-{node}: {dp_name} {dp} does not divide the engine's {count} "
                f"{'GPU' if count == 1 else 'GPUs'}"
            )
        else:
            tp = count // dp
    elif tp is not None and count is not None:
        if wide:
            if dp * tp != count:
                problems.append(
                    f"engine-{node}: DATA_PARALLEL_SIZE ({dp}) * TENSOR_PARALLEL_SIZE ({tp}) "
                    f"must equal the engine's {count} {'GPU' if count == 1 else 'GPUs'}"
                )
        elif tp > count:
            tp_name = (
                f"NARWHAL_NODE_{node}_TENSOR_PARALLEL_SIZE"
                if f"NARWHAL_NODE_{node}_TENSOR_PARALLEL_SIZE" in env
                else "NARWHAL_TENSOR_PARALLEL_SIZE"
            )
            problems.append(
                f"engine-{node}: {tp_name} {tp} exceeds the engine's {count} "
                f"{'GPU' if count == 1 else 'GPUs'}"
            )
    if tp is not None and (dcp > tp or tp % dcp != 0):
        dcp_name = (
            f"NARWHAL_NODE_{node}_DCP_SIZE"
            if f"NARWHAL_NODE_{node}_DCP_SIZE" in env
            else "NARWHAL_DCP_SIZE"
        )
        problems.append(f"engine-{node}: {dcp_name} {dcp} must divide tensor-parallel size {tp}")
    return (tp, dp, ep, dwdp, dcp), problems


def model_is_mla(config: Mapping[str, Any] | None) -> bool:
    """Return True when a model config or inspection payload declares MLA latent KV cache."""
    if not isinstance(config, Mapping):
        return False
    if config.get("mla") is True:
        return True
    text = config.get("text_config", config)
    if not isinstance(text, Mapping):
        text = config
    return _positive_model_dim(text, "kv_lora_rank") is not None


def node_role_pin(env: Mapping[str, str], node: int) -> tuple[str | None, bool, list[str]]:
    """Parse optional per-engine `ROLE` and `PIN` overrides from `env`."""
    problems: list[str] = []
    role_key = f"NARWHAL_NODE_{node}_ROLE"
    pin_key = f"NARWHAL_NODE_{node}_PIN"
    role: str | None = None
    if role_key in env:
        raw_role = env[role_key].strip()
        if raw_role not in SPREAD_ROLES:
            problems.append(
                f"engine-{node}: {role_key} {env[role_key]!r} must be prefill or decode"
            )
        else:
            role = raw_role
    pin = False
    if pin_key in env:
        raw_pin = env[pin_key].strip()
        if raw_pin not in ("true", "false"):
            problems.append(f"engine-{node}: {pin_key} {env[pin_key]!r} must be true or false")
        else:
            pin = raw_pin == "true"
    return role, pin, problems


def _configured_floors(env: Mapping[str, str]) -> tuple[int, int]:
    try:
        settings = router_settings.read(env)
    except ValueError:
        return 1, 1
    controller = settings.get("controller") if isinstance(settings, Mapping) else None
    if not isinstance(controller, Mapping):
        return 1, 1
    min_p = controller.get("min_prefill", 1)
    min_d = controller.get("min_decode", 1)
    return (
        min_p if isinstance(min_p, int) and not isinstance(min_p, bool) and min_p >= 1 else 1,
        min_d if isinstance(min_d, int) and not isinstance(min_d, bool) and min_d >= 1 else 1,
    )


def _role_floor_problems(
    env: Mapping[str, str],
    role_pins: Mapping[str, tuple[str | None, bool]],
    *,
    fixed_roles: bool = False,
) -> list[str]:
    if len(role_pins) < 2:
        return []
    min_prefill, min_decode = _configured_floors(env)
    problems: list[str] = []
    producers = [name for name, (role, pin) in role_pins.items() if not (pin and role == "decode")]
    consumers = [name for name, (role, pin) in role_pins.items() if not (pin and role == "prefill")]
    if len(producers) < min_prefill:
        problems.append(
            f"only {len(producers)} engine(s) can serve prefill, fewer than min_prefill "
            f"({min_prefill})"
        )
    if len(consumers) < min_decode:
        problems.append(
            f"only {len(consumers)} engine(s) can serve decode, fewer than min_decode "
            f"({min_decode})"
        )
    if fixed_roles:
        return problems
    pinned_decode = [name for name, (role, pin) in role_pins.items() if pin and role == "decode"]
    swing = [name for name, (_, pin) in role_pins.items() if not pin]
    if pinned_decode and swing:
        floor = min_prefill + min_decode
        for name in pinned_decode:
            surviving = {k: v for k, v in role_pins.items() if k != name}
            surviving_prefill = sum(
                not (pin and role == "decode") for role, pin in surviving.values()
            )
            surviving_decode = sum(
                not (pin and role == "prefill") for role, pin in surviving.values()
            )
            if (
                len(surviving) < floor
                or surviving_prefill < min_prefill
                or surviving_decode < min_decode
            ):
                problems.append(
                    f"losing pinned decode engine {name} leaves {len(surviving)} surviving "
                    f"engine(s) ({surviving_prefill} prefill-capable, {surviving_decode} "
                    f"decode-capable), below min_prefill ({min_prefill}) + min_decode "
                    f"({min_decode}); add an elastic swing engine or another decode engine"
                )
    return problems


def _active_pairs(
    role_pins: Mapping[str, tuple[str | None, bool]],
    *,
    fixed_roles: bool = False,
) -> list[tuple[str, str]] | None:
    if fixed_roles:
        if all(role is not None for role, _ in role_pins.values()):
            producers = [name for name, (role, _) in role_pins.items() if role == "prefill"]
            consumers = [name for name, (role, _) in role_pins.items() if role == "decode"]
            return [(a, b) for a in producers for b in consumers if a != b]
        return None
    if not any(pin for _, pin in role_pins.values()):
        return None
    producers = [name for name, (role, pin) in role_pins.items() if not (pin and role == "decode")]
    consumers = [name for name, (role, pin) in role_pins.items() if not (pin and role == "prefill")]
    return [(a, b) for a in producers for b in consumers if a != b]


def _engine_block_size(
    env: Mapping[str, str], node: int, default_block: int | None
) -> tuple[int | None, str | None]:
    own_block = f"NARWHAL_NODE_{node}_BLOCK_SIZE"
    block_present = own_block in env or "NARWHAL_BLOCK_SIZE" in env
    block_name = own_block if own_block in env else "NARWHAL_BLOCK_SIZE"
    raw_block = value(env, node, "BLOCK_SIZE")
    block_text = raw_block.strip()
    if not block_present:
        return default_block, None
    if not (block_text.isascii() and block_text.isdecimal()) or int(block_text) < 1:
        return (
            None,
            f"engine-{node}: {block_name} {raw_block!r} must be a whole number of at least 1",
        )
    return int(block_text), None


def model_parallel_problems(
    config: Mapping[str, Any],
    *,
    tp: int,
    dp: int = 1,
    expert_parallel: bool = False,
    dcp_size: int = 1,
    label: str = "",
) -> list[str]:
    """Validate parallel degrees against model KV head and routed expert counts."""
    prefix = f"{label}: " if label else ""
    text = config.get("text_config", config)
    if not isinstance(text, Mapping):
        text = config
    problems: list[str] = []
    mla = model_is_mla(config)
    kv_heads = _positive_model_dim(
        text, "num_key_value_heads", "kv_heads", "num_attention_heads", "n_head"
    )
    if not mla and kv_heads is not None and tp > 1 and dcp_size >= 1 and tp % dcp_size == 0:
        kv_shards = tp // dcp_size
        if kv_shards > 1 and kv_heads % kv_shards != 0 and kv_shards % kv_heads != 0:
            if dcp_size > 1:
                problems.append(
                    f"{prefix}model num_key_value_heads ({kv_heads}) is not divisible by "
                    f"tensor-parallel size {tp} / DCP size {dcp_size} ({kv_shards})"
                )
            else:
                problems.append(
                    f"{prefix}model num_key_value_heads ({kv_heads}) is not divisible by "
                    f"tensor-parallel size {tp}"
                )
    if expert_parallel:
        ep_size = dp * tp
        routed = _positive_model_dim(text, *_ROUTED_EXPERT_KEYS)
        has_model_dims = (
            routed is not None
            or kv_heads is not None
            or "num_hidden_layers" in text
            or "num_routed_experts" in text
            or "n_routed_experts" in text
        )
        if routed is None:
            if has_model_dims:
                problems.append(
                    f"{prefix}EXPERT_PARALLEL requires a MoE model config with "
                    "num_routed_experts or n_routed_experts"
                )
        elif routed % ep_size != 0:
            problems.append(
                f"{prefix}model routed experts ({routed}) is not divisible by expert-parallel "
                f"size {ep_size} (data_parallel_size={dp} * tensor_parallel_size={tp})"
            )
    return problems


def parallel_config_problems(env: Mapping[str, str], config: Mapping[str, Any] | None) -> list[str]:
    """Validate fleet parallel launch inputs against model `config.json` dimensions."""
    if config is None:
        return []
    engine_re = re.compile(
        r"NARWHAL_NODE_([1-9][0-9]*)_(?:SSH|KUBERNETES_NODE|GPU_IDS|GPUS_PER_ENGINE"
        r"|TENSOR_PARALLEL_SIZE|DATA_PARALLEL_SIZE|EXPERT_PARALLEL|DWDP|DCP_SIZE|ROLE|PIN)"
    )
    found = {int(m[1]) for name in env if (m := engine_re.fullmatch(name))}
    raw_count = env.get("NARWHAL_KUBERNETES_NODE_COUNT", "").strip()
    if raw_count.isascii() and raw_count.isdecimal() and int(raw_count) >= 1:
        found.update(range(1, int(raw_count) + 1))
    numbers = sorted(found) or [1]
    try:
        shared = topology.gpus_per_engine(env)
    except ValueError:
        shared = None
    problems: list[str] = []
    shapes: dict[str, EngineShape] = {}
    role_pins: dict[str, tuple[str | None, bool]] = {}
    try:
        backend = engine_backend(env.get("NARWHAL_ENGINE_BACKEND"))
        connector_name = env.get("NARWHAL_ENGINE_CONNECTOR") or backend.default_connector
        kv = backend.connector(connector_name)
        fixed_roles = backend.role_switcher(connector_name).model is RoleModel.FIXED
    except ValueError:
        backend = None
        kv = None
        fixed_roles = False
    try:
        engine_launcher = backend.engine_launcher() if backend is not None else None
        default_block = engine_launcher.default_block_size if engine_launcher is not None else None
    except ValueError:
        engine_launcher = None
        default_block = None
    for n in numbers:
        ids = [part for part in value(env, n, "GPU_IDS").split(",") if part.strip()]
        own_gpu_name = f"NARWHAL_NODE_{n}_GPUS_PER_ENGINE"
        raw_own = env.get(own_gpu_name, "").strip()
        own_gpus = (
            int(raw_own)
            if raw_own.isascii() and raw_own.isdecimal() and int(raw_own) >= 1
            else None
        )
        count = len(ids) or own_gpus or shared
        (tp, dp, ep, _dwdp, dcp), layout_errors = parallel_layout(env, n, count)
        role_val, pin_val, role_errors = node_role_pin(env, n)
        problems.extend(role_errors)
        role_pins[f"engine-{n}"] = (role_val, pin_val)
        if layout_errors:
            problems.extend(layout_errors)
            continue
        if engine_launcher is not None and (
            ep_pin_err := engine_launcher.parallel_role_problem(
                expert_parallel=ep,
                pinned=fixed_roles or pin_val,
                label=f"engine-{n}",
            )
        ):
            problems.append(ep_pin_err)
        effective_tp = tp if tp is not None else 1
        problems.extend(
            model_parallel_problems(
                config,
                tp=effective_tp,
                dp=dp,
                expert_parallel=ep,
                dcp_size=dcp,
                label=f"engine-{n}",
            )
        )
        block_size, block_err = _engine_block_size(env, n, default_block)
        if block_err is not None:
            problems.append(block_err)
            continue
        shapes[f"engine-{n}"] = EngineShape(
            effective_tp,
            block_size,
            data_parallel=dp,
            expert_parallel=ep,
            dcp_size=dcp,
        )
    problems.extend(_role_floor_problems(env, role_pins, fixed_roles=fixed_roles))
    if kv is not None and len(shapes) >= 2:
        text = config.get("text_config", config)
        if not isinstance(text, Mapping):
            text = config
        kv_heads = _positive_model_dim(
            text, "num_key_value_heads", "kv_heads", "num_attention_heads", "n_head"
        )
        mla = model_is_mla(config)
        pairs = _active_pairs(role_pins, fixed_roles=fixed_roles)
        problems.extend(transfer_pair_problems(kv, shapes, pairs=pairs, kv_heads=kv_heads, mla=mla))
    return list(dict.fromkeys(problems))


def size_problems(
    env: Mapping[str, str], numbers: Sequence[int], *, allow_mixed: bool = True
) -> list[str]:
    """Return validation errors for invalid or unsupported engine GPU counts and parallel sizes."""
    try:
        shared = topology.gpus_per_engine(env)
    except ValueError as error:
        return [str(error)]
    problems: list[str] = []
    groups: dict[str, list[str]] = {}
    counts: set[int] = set()
    layouts: set[tuple[int | None, int, bool, bool, int]] = set()
    engine_layouts: dict[int, tuple[int, int, bool, int]] = {}
    ep_nodes: dict[int, bool] = {}
    role_pins: dict[str, tuple[str | None, bool]] = {}
    for n in numbers:
        role_val, pin_val, role_errors = node_role_pin(env, n)
        problems.extend(role_errors)
        role_pins[f"engine-{n}"] = (role_val, pin_val)
        ids = [part for part in value(env, n, "GPU_IDS").split(",") if part.strip()]
        own_gpu_name = f"NARWHAL_NODE_{n}_GPUS_PER_ENGINE"
        raw_own_gpus = env.get(own_gpu_name, "").strip()
        own_gpus: int | None = None
        if own_gpu_name in env:
            if not (raw_own_gpus.isascii() and raw_own_gpus.isdecimal()) or int(raw_own_gpus) < 1:
                problems.append(
                    f"engine-{n}: {own_gpu_name} {env[own_gpu_name]!r} "
                    "must be a whole number of at least 1"
                )
                continue
            own_gpus = int(raw_own_gpus)
            if ids and len(ids) != own_gpus:
                problems.append(
                    f"engine-{n}: NARWHAL_NODE_{n}_GPU_IDS lists {len(ids)} "
                    f"{'GPU' if len(ids) == 1 else 'GPUs'}, not {own_gpu_name} ({own_gpus})"
                )
                continue
        count = len(ids) or own_gpus or shared
        (tp, dp, ep, dwdp, dcp), layout_errors = parallel_layout(env, n, count)
        if layout_errors:
            problems.extend(layout_errors)
            continue
        ep_nodes[n] = ep
        wide = dp > 1 or ep or dwdp or dcp > 1
        if tp is None and not wide:
            continue
        if count is not None:
            counts.add(count)
        layouts.add((tp, dp, ep, dwdp, dcp))
        if tp is not None:
            engine_layouts[n] = (tp, dp, ep, dcp)
        parts: list[str] = []
        if tp is not None:
            parts.append(f"tensor-parallel size {tp}")
        if dp > 1:
            parts.append(f"data-parallel size {dp}")
        if ep:
            parts.append("expert-parallel")
        if dwdp:
            parts.append("DWDP")
        if dcp > 1:
            parts.append(f"DCP size {dcp}")
        shape = ", ".join(parts)
        if count is not None:
            shape = f"{count} {'GPU' if count == 1 else 'GPUs'} at {shape}"
        groups.setdefault(shape, []).append(f"engine-{n}")
    try:
        backend = engine_backend(env.get("NARWHAL_ENGINE_BACKEND"))
        connector_name = env.get("NARWHAL_ENGINE_CONNECTOR") or backend.default_connector
        kv = backend.connector(connector_name)
        fixed_roles = backend.role_switcher(connector_name).model is RoleModel.FIXED
    except ValueError:
        backend = None
        kv = None
        fixed_roles = False
    problems.extend(_role_floor_problems(env, role_pins, fixed_roles=fixed_roles))
    try:
        engine_launcher = backend.engine_launcher() if backend is not None else None
    except ValueError:
        engine_launcher = None
    if engine_launcher is not None:
        for n, ep in ep_nodes.items():
            _, pin_val = role_pins[f"engine-{n}"]
            if ep_pin_err := engine_launcher.parallel_role_problem(
                expert_parallel=ep, pinned=fixed_roles or pin_val, label=f"engine-{n}"
            ):
                problems.append(ep_pin_err)
    has_mixed = len(counts) >= 2 or len(layouts) >= 2
    if has_mixed and not allow_mixed:
        found = [
            f"{_joined(names)} {'have' if len(names) > 1 else 'has'} {shape}"
            for shape, names in groups.items()
        ]
        return [
            *problems,
            f"{_joined(found, ', and ')}: Narwhal deploys engines of one size, so give every "
            "engine the same number of GPU IDs and the same tensor-parallel size",
        ]
    if kv is None or len(engine_layouts) < 2:
        return problems
    try:
        default_block = (
            backend.engine_launcher().default_block_size if backend is not None else None
        )
    except ValueError:
        default_block = None
    shapes: dict[str, EngineShape] = {}
    for n, (size, dp, ep, dcp) in engine_layouts.items():
        block_size, block_err = _engine_block_size(env, n, default_block)
        if block_err is not None:
            problems.append(block_err)
            continue
        shapes[f"engine-{n}"] = EngineShape(
            size,
            block_size,
            data_parallel=dp,
            expert_parallel=ep,
            dcp_size=dcp,
        )
    pairs = _active_pairs(role_pins, fixed_roles=fixed_roles)
    problems.extend(transfer_pair_problems(kv, shapes, pairs=pairs))
    return problems


def model_dtype_problems(env: Mapping[str, str], numbers: Sequence[int]) -> list[str]:
    """Return validation errors for invalid or mismatched engine model dtypes."""
    any_set = "NARWHAL_MODEL_DTYPE" in env or any(
        f"NARWHAL_NODE_{n}_MODEL_DTYPE" in env for n in numbers
    )
    if not any_set:
        return []
    problems: list[str] = []
    dtypes: dict[str, list[str]] = {}
    for n in numbers:
        own = f"NARWHAL_NODE_{n}_MODEL_DTYPE"
        name = own if own in env else "NARWHAL_MODEL_DTYPE"
        raw = value(env, n, "MODEL_DTYPE")
        if name in env and raw not in MODEL_DTYPES:
            problems.append(f"engine-{n}: {name} {raw!r} must be bfloat16 or float16")
            continue
        label = f"model dtype {raw}" if raw else "NARWHAL_MODEL_DTYPE unset"
        dtypes.setdefault(label, []).append(f"engine-{n}")
    if len(dtypes) < 2:
        return problems
    found = [
        f"{_joined(names)} {'have' if len(names) > 1 else 'has'} {shape}"
        for shape, names in dtypes.items()
    ]
    return [
        *problems,
        f"{_joined(found, ', and ')}: Narwhal deploys engines of one model dtype, so give every "
        "engine the same NARWHAL_MODEL_DTYPE",
    ]


def dtype_problems(env: Mapping[str, str], numbers: Sequence[int]) -> list[str]:
    """Return validation errors for launch settings, KV cache dtypes, and model dtypes."""
    try:
        backend = engine_backend(env.get("NARWHAL_ENGINE_BACKEND"))
        engine = backend.engine_launcher()
    except ValueError as error:
        return [f"NARWHAL_ENGINE_BACKEND: {error}"]
    problems: list[str] = []
    try:
        check_fleet_settings(env, engine)
    except ValueError as error:
        problems.append(str(error))
    kv_dtype = env.get("NARWHAL_KV_CACHE_DTYPE", DEFAULT_KV_CACHE_DTYPE)
    if kv_dtype not in engine.kv_cache_dtypes:
        problems.append(
            f"NARWHAL_KV_CACHE_DTYPE {kv_dtype!r} is not supported by {backend.label}: set "
            f"NARWHAL_KV_CACHE_DTYPE to one of {', '.join(engine.kv_cache_dtypes)}"
        )
    problems.extend(model_dtype_problems(env, numbers))
    return problems


def rdma_ports(env: Mapping[str, str], node: int) -> list[str]:
    """Return the HCA ports configured for an engine using `ucx_rdma`."""
    if value(env, node, "TRANSFER_TRANSPORT", "ucx_tcp") != "ucx_rdma":
        return []
    net = value(env, node, "TRANSFER_NET_DEVICES", value(env, node, "FABRIC_INTERFACE"))
    return [entry.strip() for entry in net.split(",") if entry.strip()]


def check_hca_counters(
    hosts: Sequence[Host], env: Mapping[str, str], observations: dict
) -> list[str]:
    """Verify HCA counters for colocated RDMA engines and return skipped-check notices."""
    skipped = []
    for host in hosts:
        roles = [r for r in host.roles if r.startswith("engine-")]
        shared = [r for r in roles if rdma_ports(env, int(r.split("-")[1]))]
        if len(shared) < 2:
            continue
        for role in shared:
            readings = observations[role].get("hca_counters") or {}
            for port in rdma_ports(env, node_number(role)):
                error = readings.get(port)
                if error is None:
                    continue
                peers = ", ".join(other for other in shared if other != role)
                if error == HCA_COUNTERS_MISSING:
                    skipped.append(
                        f"{role} on {host.id}: same-host HCA check skipped, because HCA {port} "
                        f"has no counter files. Preflight leaves its ucx_rdma KV with {peers} "
                        "unchecked and records it in the directed KV evidence"
                    )
                    continue
                raise ValueError(
                    f"{role}: HCA {port} counters on {host.id} are unreadable ({error}), and "
                    f"its ucx_rdma KV with {peers} on the same host needs them: preflight "
                    "reads them to check that the KV crossed the HCA"
                )
    return skipped


def fabric_address(env: Mapping[str, str], node: int, interfaces: list[dict]) -> str:
    """Select an engine's fabric IP address from its fabric interface."""
    name = f"NARWHAL_NODE_{node}_IP"
    candidates = set()
    for interface in interfaces:
        for entry in interface.get("addr_info", []):
            raw = entry.get("local", "")
            try:
                address = ipaddress.ip_address(raw)
            except ValueError:
                continue
            if entry.get("scope") == "global" and not (
                address.is_loopback or address.is_link_local or address.is_multicast
            ):
                candidates.add(str(address))
    override = env.get(name, "")
    if override:
        try:
            selected = str(ipaddress.ip_address(override))
        except ValueError as error:
            raise ValueError(f"{name} must contain an IP address") from error
        if selected not in candidates:
            raise ValueError(f"{name} must match an address on the selected fabric interface")
        return selected
    if len(candidates) != 1:
        raise ValueError(f"{name} needs an explicit selection from the fabric interface addresses")
    return candidates.pop()


def service_url(env: Mapping[str, str], node: int, field: str) -> str:
    """Resolve a node's engine or attestation URL from its override or IP and port."""
    name = f"NARWHAL_NODE_{node}_{field}"
    supplied = env.get(name, "")
    suffix = "/v1/attestation" if field == "ATTESTATION_URL" else ""
    if supplied:
        parsed = urlsplit(supplied)
        try:
            valid_port = parsed.port is not None
        except ValueError:
            valid_port = False
        if (
            parsed.scheme != "http"
            or not parsed.hostname
            or not valid_port
            or parsed.path != suffix
            or parsed.query
            or parsed.fragment
            or parsed.username
            or parsed.password
        ):
            raise ValueError(f"{name} must be an HTTP service URL with its declared port")
        return supplied
    address_name = f"NARWHAL_NODE_{node}_IP"
    address = env.get(address_name, "")
    try:
        version = ipaddress.ip_address(address).version
    except ValueError as error:
        raise ValueError(
            f"{address_name} must contain the service and fabric IP address"
        ) from error
    port_field = "ATTEST_PORT" if field == "ATTESTATION_URL" else "ENGINE_PORT"
    port_name = f"NARWHAL_NODE_{node}_{port_field}"
    port_value = value(env, node, port_field)
    if not port_value.isdecimal() or not 1 <= int(port_value) <= 65535:
        raise ValueError(f"{port_name} or NARWHAL_{port_field} must contain a TCP port")
    host = f"[{address}]" if version == 6 else address
    return f"http://{host}:{port_value}{suffix}"


def model_file(env: Mapping[str, str], node: int, model_dir: str) -> str | None:
    """Return an engine's model file path relative to `model_dir`, or None when unset."""
    path = value(env, node, "MODEL_PATH")
    if not path:
        return None
    relative = posixpath.relpath(posixpath.normpath(path), posixpath.normpath(model_dir))
    if not posixpath.isabs(path) or relative == "." or relative.split("/")[0] == "..":
        raise ValueError(
            f"engine-{node}: set NARWHAL_MODEL_PATH to an absolute file path in NARWHAL_MODEL_DIR"
        )
    return relative


def derive_hosts(env: Mapping[str, str]) -> list[Host]:
    """Group fleet roles by SSH destination and return the `Host` list."""
    nodes = sorted(
        int(match[1])
        for name in env
        if (match := re.fullmatch(r"NARWHAL_NODE_([1-9][0-9]*)_SSH", name))
    )
    if not nodes:
        raise ValueError("Set NARWHAL_NODE_<n>_SSH for each engine")
    names = json.loads(env.get("NARWHAL_SSH_HOST_NAMES") or "{}")
    groups: dict[str, Host] = {}
    router_name = (
        "NARWHAL_ROUTER_SSH" if env.get("NARWHAL_ROUTER_SSH") else f"NARWHAL_NODE_{nodes[0]}_SSH"
    )
    roles = [*((f"engine-{n}", f"NARWHAL_NODE_{n}_SSH") for n in nodes), ("router", router_name)]
    if env.get("NARWHAL_STANDBY_ROUTER_SSH"):
        if env["NARWHAL_STANDBY_ROUTER_SSH"] == env.get(router_name):
            raise ValueError(
                f"Set NARWHAL_STANDBY_ROUTER_SSH to another host than {router_name}'s, so one "
                "host's loss leaves a router"
            )
        balancer = (
            "NARWHAL_LOAD_BALANCER_SSH" if env.get("NARWHAL_LOAD_BALANCER_SSH") else router_name
        )
        roles += [
            ("standby-router", "NARWHAL_STANDBY_ROUTER_SSH"),
            ("load-balancer", balancer),
        ]
        witness = "NARWHAL_WITNESS_SSH"
        roles.append(("witness", witness if env.get(witness) else balancer))
    for role, name in roles:
        destination = env.get(name, "")
        if not destination or destination.startswith("-") or any(c.isspace() for c in destination):
            raise ValueError(f"Set {name} to an SSH alias or user@host")
        if destination in groups:
            old = groups[destination]
            password = old.password_env
            if password is None and env.get(name + "_PASSWORD"):
                password = name + "_PASSWORD"
            groups[destination] = Host(old.id, old.ssh_env, password, (*old.roles, role))
        else:
            password = name + "_PASSWORD" if env.get(name + "_PASSWORD") else None
            identifier = names.get(destination) or role.replace("engine-", "node-")
            groups[destination] = Host(identifier, name, password, (role,))
    return list(groups.values())


SPREAD_ROLES = ("prefill", "decode")


def start_roles(placement: Sequence[Sequence[str]]) -> dict[str, str]:
    """Assign initial engine roles, spreading prefill across two hosts when possible."""
    nodes = [list(engines) for engines in placement if engines]
    ordered = [engine for engines in nodes for engine in engines]
    roles = dict.fromkeys(ordered, "decode")
    if len(nodes) < 2 or len(ordered) < 2 * len(SPREAD_ROLES):
        if ordered:
            roles[ordered[0]] = "prefill"
        return roles
    largest = sorted(range(len(nodes)), key=lambda index: (-len(nodes[index]), index))[:2]
    for index in largest:
        roles[nodes[index][0]] = "prefill"
    return roles


def _assign_unassigned_roles(
    placement: Sequence[Sequence[str]],
    *,
    explicit_prefill: int = 0,
    explicit_decode: int = 0,
    min_prefill: int = 1,
    min_decode: int = 1,
    pinned_unassigned: Collection[str] = (),
    total_engines: int | None = None,
) -> dict[str, str]:
    """Assign initial roles to unassigned engines while respecting explicit counts and floors."""
    nodes = [list(engines) for engines in placement if engines]
    ordered = [engine for engines in nodes for engine in engines]
    roles = dict.fromkeys(ordered, "decode")
    if not ordered:
        return roles
    need_prefill = max(0, min_prefill - explicit_prefill)
    need_decode = max(0, min_decode - explicit_decode)
    max_prefill = max(0, len(ordered) - need_decode)
    spread = start_roles(placement)
    spread_prefill = [engine for engine in ordered if spread[engine] == "prefill"]
    desired = need_prefill if explicit_prefill > 0 else max(len(spread_prefill), need_prefill)
    target = min(desired, max_prefill)
    total_count = (
        total_engines
        if total_engines is not None
        else len(ordered) + explicit_prefill + explicit_decode
    )
    pinned_set = set(pinned_unassigned)
    chosen: list[str] = []
    if pinned_set and total_count <= min_prefill + min_decode:
        for engine in ordered:
            if len(chosen) >= target:
                break
            if engine in pinned_set:
                chosen.append(engine)
    for engine in spread_prefill:
        if len(chosen) >= target:
            break
        if engine not in chosen:
            chosen.append(engine)
    for engine in ordered:
        if len(chosen) >= target:
            break
        if engine not in chosen:
            chosen.append(engine)
    for engine in chosen:
        roles[engine] = "prefill"
    return roles


def nvlink_peers(gpus: list[dict], selected: list[dict]) -> dict[str, list[str]]:
    """Return the `nvlink_peers` launch entry for GPUs reachable by all `selected` GPUs."""
    if any("nvlink" not in gpu for gpu in selected):
        return {}
    reached = set.intersection(*(set(gpu["nvlink"]) for gpu in selected))
    return {
        "nvlink_peers": [
            name
            for gpu in gpus
            if gpu["id"] in reached
            for name in (gpu["id"], gpu.get("uuid"))
            if name
        ]
    }


def check_fleet_settings(env: Mapping[str, str], engine: EngineLauncher) -> None:
    """Reject per-engine overrides for fleet-wide launch settings."""
    for key in env:
        match = re.fullmatch(r"NARWHAL_NODE_[0-9]+_(.+)", key)
        if match and match[1] in engine.fleet_settings:
            raise ValueError(f"set NARWHAL_{match[1]} once for the fleet, not {key}")


def build_records(
    hosts: list[Host],
    env: Mapping[str, str],
    observations: dict,
    out: Path,
    *,
    allow_mixed: bool = True,
) -> tuple[dict, dict, dict, dict[str, str]]:
    """Build the fleet config, launch config, source map, and derived environment."""
    launches: dict[str, dict] = {}
    engines: list[dict] = []
    sources: dict[str, dict] = {}
    derived: dict[str, str] = {}
    shapes: set[tuple[str, int, int, int, bool, bool, int]] = set()
    products_all: set[str] = set()
    engine_hardware: dict[str, dict[str, str | int | bool]] = {}
    engine_shapes: dict[str, EngineShape] = {}
    role_iids: dict[str, str] = {}
    role_overrides: dict[str, tuple[str | None, bool]] = {}
    kv_heads_seen: set[int] = set()
    mla_seen = False
    model_files: set[str | None] = set()
    backend = engine_backend(env.get("NARWHAL_ENGINE_BACKEND"))
    connector = env.get("NARWHAL_ENGINE_CONNECTOR") or backend.default_connector
    kv = backend.connector(connector)
    engine = backend.engine_launcher()
    pin = backend.role_switcher(connector).model is RoleModel.FIXED
    check_fleet_settings(env, engine)
    for host in hosts:
        roles = [r for r in host.roles if r.startswith("engine-")]
        allocated: set[str] = set()
        for role in roles:
            node = node_number(role)
            observed = observations[role]
            derived[f"NARWHAL_NODE_{node}_IP"] = fabric_address(env, node, observed["interfaces"])
            digest = value(env, node, "MODEL_CONFIG_SHA256")
            if digest and digest != observed["model_sha256"]:
                raise ValueError(f"{role}: model-config hash differs from the environment pin")
            file_digest = observed.get("model_file_sha256")
            pinned = value(env, node, "MODEL_SHA256")
            if pinned and pinned != file_digest:
                raise ValueError(f"{role}: model-file hash differs from the environment pin")
            model_files.add(file_digest)
            gpu_ids = value(env, node, "GPU_IDS")
            if len(roles) > 1 and not gpu_ids:
                raise ValueError(f"Set NARWHAL_NODE_{node}_GPU_IDS for colocated engine roles")
            ids = gpu_ids.split(",") if gpu_ids else [g["id"] for g in observed["gpus"]]
            selected = [g for g in observed["gpus"] if g["id"] in ids or g.get("uuid") in ids]
            if len(selected) != len(ids) or len(set(ids)) != len(ids):
                raise ValueError(f"{role}: GPU_IDS must select distinct detected GPUs")
            physical = {g["id"] for g in selected}
            if allocated & physical:
                raise ValueError(f"{role}: colocated GPU allocations overlap")
            allocated |= physical
            (tp_val, dp, ep, dwdp, dcp), layout_errors = parallel_layout(env, node, len(selected))
            if layout_errors:
                raise ValueError("; ".join(layout_errors))
            assert tp_val is not None
            tp = tp_val
            if model_errors := model_parallel_problems(
                observed, tp=tp, dp=dp, expert_parallel=ep, dcp_size=dcp, label=role
            ):
                raise ValueError("; ".join(model_errors))
            products = {g["name"] for g in selected}
            if len(products) != 1:
                raise ValueError(f"{role}: allocated GPUs must share one product")
            product = products.pop()
            products_all.add(product)
            shapes.add((product, len(selected), tp, dp, ep, dwdp, dcp))
            try:
                # Scope observed GPUs to this engine's allocation. All engines share one GPU model.
                allocation = {**observed, "gpus": selected}
                runtime = engine.discovered_runtime(
                    allocation, partial(value, env, node), connector
                )
            except ValueError as error:
                raise ValueError(f"{role}: {error}") from None
            if domains := env.get(router_settings.MEDIA_ENV):
                runtime["media_domains"] = json.loads(domains)
            engine.validate_runtime(runtime)
            block_size = runtime.get("block_size")
            engine_shapes[role] = EngineShape(
                tp,
                block_size if type(block_size) is int else None,
                data_parallel=dp,
                expert_parallel=ep,
                dcp_size=dcp,
            )
            observed_heads = _positive_model_dim(
                observed, "kv_heads", "num_key_value_heads", "num_attention_heads", "n_head"
            )
            if observed_heads is not None:
                kv_heads_seen.add(observed_heads)
            if model_is_mla(observed):
                mla_seen = True
            explicit_role, explicit_pin, role_errors = node_role_pin(env, node)
            if role_errors:
                raise ValueError("; ".join(role_errors))
            if ep_pin_err := engine.parallel_role_problem(
                expert_parallel=ep, pinned=pin or explicit_pin, label=role
            ):
                raise ValueError(ep_pin_err)
            role_overrides[role] = (explicit_role, explicit_pin)
            transport = value(env, node, "TRANSFER_TRANSPORT", "ucx_tcp")
            net = value(env, node, "TRANSFER_NET_DEVICES", value(env, node, "FABRIC_INTERFACE"))
            devices = json.loads(value(env, node, "TRANSFER_DEVICES", "[]"))
            if transport == "ucx_rdma" and not devices:
                raise ValueError(
                    f"{role}: set NARWHAL_TRANSFER_DEVICES or NARWHAL_NODE_{node}_TRANSFER_DEVICES "
                    "to the RDMA device paths a ucx_rdma engine opens, such as "
                    '["/dev/infiniband/uverbs0"]'
                )
            sources[role] = {
                "inspection": str(out / f"{role}.json"),
                "policy": "workstation .env and documented discovery defaults",
            }
            inspected = f"{out.name}/{role}.json"
            parallel_launch: dict[str, int | bool] = {}
            if dp != 1:
                parallel_launch["data_parallel_size"] = dp
            if ep:
                parallel_launch["expert_parallel"] = True
            if dwdp:
                parallel_launch["dwdp"] = True
            if dcp != 1:
                parallel_launch["dcp_size"] = dcp
            launches[role] = {
                "accelerator": product,
                "gpu_ids": ids,
                "host_gpu_ids": [str(g["id"]) for g in observed["gpus"] if g["name"] == product],
                "tensor_parallel_size": tp,
                **parallel_launch,
                "gpu_visibility_env": "ROCR_VISIBLE_DEVICES"
                if observed["runtime"] == "rocm"
                else "CUDA_VISIBLE_DEVICES",
                "accelerator_devices": observed["common_devices"] + [g["device"] for g in selected],
                "network_mode": "host",
                "transfer": {"transport": transport, "net_devices": net, "devices": devices},
                **nvlink_peers(observed["gpus"], selected),
                "sources": {
                    "allocation": inspected,
                    "devices": inspected,
                    "transfer": sources[role]["policy"],
                    "runtime": inspected,
                },
                "runtime": runtime,
            }
            for field, content in (
                ("ENGINE_IMAGE", observed["image_id"]),
                ("MODEL_CONFIG_SHA256", observed["model_sha256"]),
                ("MODEL_SHA256", file_digest),
            ):
                if content:
                    derived[f"NARWHAL_NODE_{node}_{field}"] = content
            for field in ("URL", "ATTESTATION_URL"):
                derived[f"NARWHAL_NODE_{node}_{field}"] = service_url(
                    {**env, **derived}, node, field
                )
            iid = f"n{node}"
            role_iids[role] = iid
            own_hw: dict[str, str | int | bool] = {
                "accelerator": product,
                "accelerators_per_engine": len(selected),
                "tensor_parallel": tp,
            }
            if dp != 1:
                own_hw["data_parallel"] = dp
            if ep:
                own_hw["expert_parallel"] = True
            if dwdp:
                own_hw["dwdp"] = True
            if dcp != 1:
                own_hw["dcp_size"] = dcp
            engine_hardware[iid] = own_hw
            engines.append(
                {
                    "iid": iid,
                    "url": "${NARWHAL_NODE_" + str(node) + "_URL}",
                    "attestation_url": "${NARWHAL_NODE_" + str(node) + "_ATTESTATION_URL}",
                    "role": explicit_role or "decode",
                    **({"pin": True} if (pin or explicit_pin) else {}),
                    **({"node": host.id} if host.id else {}),
                }
            )
    if len(model_files) > 1:
        raise ValueError("Every engine must serve the same model file")
    if len(engines) < 2:
        raise ValueError("This fleet requires at least two engines")
    if len(products_all) != 1:
        raise ValueError("Every engine in a fleet must run on the same GPU product")
    if not allow_mixed and len(shapes) != 1:
        raise ValueError(
            "Every engine in a fleet must share one GPU count and tensor-parallel size"
        )
    iid_to_role_name = {iid: role_name for role_name, iid in role_iids.items()}
    unassigned_placement = [
        [
            f"n{role.split('-')[1]}"
            for role in host.roles
            if role.startswith("engine-") and role_overrides[role][0] is None
        ]
        for host in hosts
    ]
    explicit_prefill = sum(1 for role_val, _ in role_overrides.values() if role_val == "prefill")
    explicit_decode = sum(1 for role_val, _ in role_overrides.values() if role_val == "decode")
    min_prefill, min_decode = _configured_floors(env)
    pinned_unassigned = {
        role_iids[role_name]
        for role_name, (explicit_role, explicit_pin) in role_overrides.items()
        if explicit_role is None and (pin or explicit_pin)
    }
    started = _assign_unassigned_roles(
        unassigned_placement,
        explicit_prefill=explicit_prefill,
        explicit_decode=explicit_decode,
        min_prefill=min_prefill,
        min_decode=min_decode,
        pinned_unassigned=pinned_unassigned,
        total_engines=len(engines),
    )
    for entry in engines:
        role_name = iid_to_role_name[entry["iid"]]
        explicit_role, _ = role_overrides[role_name]
        entry["role"] = explicit_role if explicit_role is not None else started[entry["iid"]]
        if entry.get("pin") or explicit_role is not None:
            launches[role_name]["serving_role"] = entry["role"]
        if entry.get("pin"):
            launches[role_name]["pin"] = True
    effective_role_pins = {
        iid_to_role_name[entry["iid"]]: (entry["role"], bool(entry.get("pin"))) for entry in engines
    }
    if floor_problems := _role_floor_problems(env, effective_role_pins, fixed_roles=pin):
        raise ValueError("; ".join(floor_problems))
    if len(engine_shapes) > 1:
        pairs = _active_pairs(effective_role_pins, fixed_roles=pin)
        kv_heads = min(kv_heads_seen) if kv_heads_seen else None
        if pair_problems := transfer_pair_problems(
            kv, engine_shapes, pairs=pairs, kv_heads=kv_heads, mla=mla_seen
        ):
            raise ValueError("; ".join(pair_problems))
    model = env.get("NARWHAL_ENGINE_MODEL_NAME")
    if not model:
        raise ValueError("set spec.engines.model.name")
    fleet: dict[str, Any] = {
        "schema": "narwhal.fleet",
        "schema_version": 2,
        "model": model,
        "engines": engines,
        "slo": {
            "ttft_s": float(env.get("NARWHAL_TTFT_S", "10")),
            "tpot_s": float(env.get("NARWHAL_TPOT_S", "0.125")),
        },
        "controller": {
            "min_prefill": 1,
            "min_decode": 1,
            "thresholds": {"expand": 1.0, "shrink": 0.5},
        },
        "profiles": {"path": "runs/profiles.json"},
    }
    if len(shapes) == 1:
        product, count, tp, dp, ep, dwdp, dcp = shapes.pop()
        hardware: dict[str, str | int | bool] = {
            "accelerator": product,
            "accelerators_per_engine": count,
            "tensor_parallel": tp,
        }
        if dp != 1:
            hardware["data_parallel"] = dp
        if ep:
            hardware["expert_parallel"] = True
        if dwdp:
            hardware["dwdp"] = True
        if dcp != 1:
            hardware["dcp_size"] = dcp
        fleet["hardware"] = hardware
    else:
        for entry in engines:
            entry["hardware"] = engine_hardware[entry["iid"]]
    section = {
        field: env[name]
        for field, name in (
            ("backend", "NARWHAL_ENGINE_BACKEND"),
            ("connector", "NARWHAL_ENGINE_CONNECTOR"),
        )
        if env.get(name)
    }
    if env.get("NARWHAL_ENGINE_KEY"):
        section["engine_api_key_env"] = "NARWHAL_ENGINE_KEY"
    if section:
        fleet["engine"] = section
    ws = warm_standby.from_env(env)
    if ws is not None:
        ws_doc: dict[str, str | int | bool] = {
            "enabled": True,
            "size_limit": ws.size_limit,
            "min_host_ram_reserve_gib": ws.min_host_ram_reserve_gib,
        }
        if ws.tmpfs_path:
            ws_doc["tmpfs_path"] = ws.tmpfs_path
        fleet["warm_standby"] = ws_doc
    return (
        fleet,
        {"schema": "narwhal.engine-launch", "schema_version": 1, "engines": launches},
        sources,
        derived,
    )


def expected_tree(env: Mapping[str, str], node: int) -> str:
    """Return and validate the pinned checkpoint tree SHA-256 for an engine."""
    expected = value(env, node, "MODEL_TREE_SHA256")
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError(
            f"engine-{node}: set NARWHAL_MODEL_TREE_SHA256 to the checkpoint's "
            "model_tree_sha256, 64 lowercase hex digits"
        )
    return expected


def derive_topology(env: Mapping[str, str], hosts: Sequence[Host], ssh: Shell) -> topology.Derived:
    """Probe every engine host over SSH and derive the fleet topology."""
    engine_hosts = [host for host in hosts if any(r.startswith("engine-") for r in host.roles)]
    script = "python3 -c " + shlex.quote(TOPOLOGY_PROBE) + " " + shlex.quote('{"model_dir": ""}')

    def probe(host: Host) -> dict:
        found: dict = json.loads(
            ssh.run(host, "discover", "inspect GPUs, interfaces and HCAs", script)
        )
        return found

    observed = {host.id: found for host, found in parallel(ssh, probe, engine_hosts, 6)}
    machines = [topology.host_machine(h.id, observed[h.id], True) for h in engine_hosts]
    places = {
        node_number(role): index
        for index, host in enumerate(engine_hosts)
        for role in host.roles
        if role.startswith("engine-")
    }
    if sorted(places) != list(range(1, len(places) + 1)):
        raise ValueError("number the engines' NARWHAL_NODE_<n>_SSH from 1, with no gap")
    per_engine = topology.gpus_per_engine(env)
    per_node = topology.engine_gpu_counts(env, len(places))
    engines = topology.assign(
        machines, [places[n] for n in sorted(places)], per_engine, per_node=per_node
    )
    topology.check_distinct_gpus(
        machines,
        engines,
        "leave one of the hosts out of spec.ssh.hosts, or give the engines distinct GPUs "
        "with the spec.engines.launch entries NARWHAL_NODE_<n>_GPU_IDS",
        env,
    )
    if topology.transport(env, machines, engines)[0] != topology.RDMA:
        for machine, host in zip(machines, engine_hosts, strict=True):
            topology.network(machine, observed[host.id], False)
    found = topology.derive(env, machines, engines)
    one_product(found, observed)
    found.nvlink = topology.nvlink_mesh(machines, engines, env)
    return found


def one_product(found: topology.Derived, observed: Mapping[str, Mapping[str, Any]]) -> None:
    """Verify that every engine uses the same GPU product and record it on `found`."""
    products: dict[str, tuple[str, str]] = {}
    for engine in found.engines:
        role, host = engine["role"], engine["machine"]
        ids = [gpu for gpu in str(engine["gpu_ids"]).split(",") if gpu]
        names = sorted(
            {
                str(gpu["name"])
                for gpu in observed[host].get("gpus") or []
                if gpu["id"] in ids or gpu.get("uuid") in ids
            }
        )
        number = role.split("-")[1]
        fix = (
            f"give each engine GPUs of one product with the spec.engines.launch entry "
            f"NARWHAL_NODE_{number}_GPU_IDS, its GPU indices such as 0 or 0,1"
        )
        if len(names) > 1:
            raise ValueError(
                f"{role}: its GPUs {','.join(ids)} on {host} are of {len(names)} products, "
                f"{' and '.join(names)}; {fix}"
            )
        if names:
            products[role] = (names[0], host)
    if len({name for name, _ in products.values()}) > 1:
        listed = "; ".join(f"{role}: {name} on {host}" for role, (name, host) in products.items())
        raise ValueError(
            f"the engines need one GPU product, and they have {listed}; give each engine GPUs "
            "of one product with its spec.engines.launch entry NARWHAL_NODE_<n>_GPU_IDS, or "
            "leave the hosts of the other product out of the fleet"
        )
    found.gpu_product = next((name for name, _ in products.values()), "")


def discover(env: Mapping[str, str], out: Path, shell: Callable[[SSH], Any] | None = None) -> Path:
    """Inspect every SSH host and write the hosts, fleet, launch, and environment files."""
    hosts = derive_hosts(env)
    engine = engine_backend(env.get("NARWHAL_ENGINE_BACKEND")).engine_launcher()
    paths = {
        name: Path(env.get(name, default))
        for name, default in (
            ("NARWHAL_HOSTS", "config/hosts.local.json"),
            ("NARWHAL_FLEET", "config/fleet.json"),
            ("NARWHAL_LAUNCH_CONFIG", "config/engine-launch.local.json"),
        )
    }
    trust = Path(env.get("NARWHAL_SSH_KNOWN_HOSTS", ""))
    if not env.get("NARWHAL_SSH_KNOWN_HOSTS") or not trust.is_file():
        raise ValueError(
            "Set NARWHAL_SSH_KNOWN_HOSTS to the known-hosts file with every host's verified key"
        )
    source_path = paths["NARWHAL_LAUNCH_CONFIG"].with_name("engine-launch.sources.json")
    derived_path = paths["NARWHAL_FLEET"].with_name("deployment.env")
    outputs = [*paths.values(), source_path, derived_path]
    if len({p.resolve() for p in [*outputs, trust]}) != 6:
        raise ValueError("Select distinct private configuration output paths")
    if out.exists() or any(p.exists() for p in outputs):
        raise ValueError(
            "Archive previous generated configuration and choose a fresh discovery directory"
        )
    trees = {
        role: expected_tree(env, node_number(role))
        for host in hosts
        for role in host.roles
        if role.startswith("engine-")
    }
    env = {**env, **{name: str(path) for name, path in paths.items()}}
    out.mkdir(mode=0o700, parents=True)
    login = SSH(env, out / "logs")
    for host in hosts:
        login.run(host, "access", "management access", "hostname")
        print(f"{host.id}: host key matched the known-hosts file; SSH login verified", flush=True)
    ssh = shell(login) if shell is not None else login
    found = derive_topology(env, hosts, ssh)
    write_private(out / "topology.json", (json.dumps(found.record(), indent=2) + "\n").encode())
    env = {**env, **found.values}
    observations = {}
    checkpoint_jobs: dict[tuple[str, str], tuple[Host, Path, list[str]]] = {}
    model_files = {}
    for host in hosts:
        for role in host.roles:
            if not role.startswith("engine-"):
                continue
            node = node_number(role)
            fields = {
                "image": "ENGINE_IMAGE",
                "model_dir": "MODEL_DIR",
                "run_dir": "RUN_DIR",
                "interface": "FABRIC_INTERFACE",
            }
            selected = {name: value(env, node, field) for name, field in fields.items()}
            if not selected["interface"]:
                raise ValueError(
                    f"{role}: discovery found no single global address on the HCA's or the "
                    f"default route's interface of {host.id}; set the interface that carries "
                    "its KV in spec.engines.fabricInterface or its entry of spec.engines.nodes"
                )
            if not all(selected.values()):
                raise ValueError(
                    f"{role}: set the engine image, model directory and run directory: "
                    "spec.engines.image, spec.ssh.modelDir and spec.ssh.runDir"
                )
            if not re.fullmatch(r"(?:sha256:|[^\s]+@sha256:)[0-9a-f]{64}", selected["image"]):
                raise ValueError(f"{role}: pin ENGINE_IMAGE to an image ID or registry digest")
            packages = engine.image_packages
            model_files[role] = model_file(env, node, selected["model_dir"])
            if model_files[role] is not None:
                if not isinstance(engine, ModelFormats):
                    label = engine_backend(env.get("NARWHAL_ENGINE_BACKEND")).label
                    raise ValueError(
                        f"{role}: {label} serves a model directory; unset NARWHAL_MODEL_PATH"
                    )
                if engine.model_file_packages:
                    packages += "|" + engine.model_file_packages
            inputs = {
                **selected,
                "environment_prefixes": engine.environment_prefixes,
                "managed_environment": sorted(engine.managed_environment),
                "packages": packages,
                "hca_ports": rdma_ports(env, node),
                "warm_standby_tmpfs_path": env.get(warm_standby.TMPFS_PATH_ENV, ""),
            }
            payload = out / f"{role}-inputs.json"
            write_private(payload, json.dumps(inputs).encode())
            observed = json.loads(
                ssh.run(
                    host,
                    "discover",
                    "inspect GPU and image",
                    "python3 -c " + shlex.quote(PROBE),
                    payload=payload,
                )
            )
            observations[role] = observed
            key = (host.id, selected["model_dir"])
            if key not in checkpoint_jobs:
                checkpoint_jobs[key] = (host, payload, [])
            checkpoint_jobs[key][2].append(role)
            print(f"{role}: GPU devices, image packages and model inspected", flush=True)
    checkpoint_script = Path(checkpoint_manifest.__file__).read_text()

    def inspect_checkpoint(job: tuple[Host, Path, list[str]]) -> dict:
        host, payload, _ = job
        manifest: dict = json.loads(
            ssh.run(
                host,
                "discover",
                "hash checkpoint files",
                "python3 -c " + shlex.quote(checkpoint_script),
                payload=payload,
                reason=checkpoint_manifest.FAILURE,
            )
        )
        return manifest

    checkpoints = {}
    jobs = list(checkpoint_jobs.values())
    for job, checkpoint in parallel(ssh, inspect_checkpoint, jobs, 6):
        for role in job[2]:
            checkpoints[role] = checkpoint
            observed = observations[role]
            observed["model_tree_sha256"] = checkpoint["model_tree_sha256"]
            observed["model_file_count"] = checkpoint["file_count"]
            relative = model_files[role]
            if relative is not None:
                files = {row["path"]: row["sha256"] for row in checkpoint["files"]}
                if relative not in files:
                    raise ValueError(
                        f"{role}: NARWHAL_MODEL_PATH names no file in NARWHAL_MODEL_DIR"
                    )
                observed.update(model_file=relative, model_file_sha256=files[relative])
            write_private(out / f"{role}.json", json.dumps(observed, indent=2).encode())
            write_private(
                out / f"{role}-checkpoint.json", json.dumps(checkpoint, indent=2).encode()
            )
            print(f"{role}: checkpoint files hashed", flush=True)
    baseline_role = next(iter(checkpoints))
    baseline = checkpoints[baseline_role]
    baseline_files = {row["path"]: row for row in baseline["files"]}
    for role, checkpoint in checkpoints.items():
        if checkpoint["model_tree_sha256"] == baseline["model_tree_sha256"]:
            continue
        files = {row["path"]: row for row in checkpoint["files"]}
        differing = next(
            (
                path
                for path in sorted(baseline_files.keys() | files.keys())
                if baseline_files.get(path) != files.get(path)
            ),
            "<manifest digest>",
        )
        raise ValueError(
            f"{role}: checkpoint file {differing} differs from {baseline_role}; "
            "inspect the private per-engine checkpoint manifests"
        )
    for role, checkpoint in checkpoints.items():
        if checkpoint["model_tree_sha256"] != trees[role]:
            raise ValueError(
                f"{role}: checkpoint tree digest {checkpoint['model_tree_sha256']} differs from "
                f"NARWHAL_MODEL_TREE_SHA256; inspect {out / f'{role}-checkpoint.json'}"
            )
    ws = warm_standby.from_env(env)
    if ws is not None:
        checked_hosts: set[str] = set()
        for host in hosts:
            host_roles = [r for r in host.roles if r.startswith("engine-")]
            if not host_roles or host.id in checked_hosts:
                continue
            checked_hosts.add(host.id)
            role = host_roles[0]
            obs = warm_standby.observation_from_probe(
                host.id,
                observations[role].get("host_memory") or {},
                checkpoint_bytes=int(checkpoints[role].get("bytes_verified") or 0),
            )
            warm_standby.validate_host_ram_headroom(
                ws, obs, require_tmpfs=bool(ws.tmpfs_path), pods_on_node=len(host_roles)
            )
    for line in check_hca_counters(hosts, env, observations):
        print(line, flush=True)
    fleet, launches, sources, derived = build_records(
        hosts, env, observations, out, allow_mixed=True
    )
    fleet.setdefault("engine", {})["attestation_key_path"] = ATTESTATION_KEY_PATH
    derived.update(found.values)
    derived.update({name: str(path) for name, path in paths.items()})
    role_env = {
        r: select_values("engine", int(r.split("-")[1]), fleet, {**env, **derived})
        for r in launches["engines"]
    }
    select_values("router", None, fleet, {**env, **derived})
    candidate = out / "engine-launch.json"
    write_private(candidate, json.dumps(launches, indent=2).encode())
    load_launches(candidate, list(launches["engines"]), role_env)
    inventory = {"hosts": [asdict(h) for h in hosts]}
    candidate_hosts = out / "hosts.json"
    write_private(candidate_hosts, json.dumps(inventory, indent=2).encode())
    load_hosts(candidate_hosts, env)
    for path, document in (
        (paths["NARWHAL_HOSTS"], inventory),
        (paths["NARWHAL_FLEET"], fleet),
        (paths["NARWHAL_LAUNCH_CONFIG"], launches),
        (source_path, sources),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        write_private(path, (json.dumps(document, indent=2) + "\n").encode())
    host_destinations = {h.ssh_env: env[h.ssh_env] for h in hosts if env.get(h.ssh_env)}
    write_environment(derived_path, {**host_destinations, **found.written(), **derived})
    manifest = {
        "files": {str(p): file_digest(p) for p in [*outputs, trust]},
        "roles": list(launches["engines"]),
        "model_tree_sha256": baseline["model_tree_sha256"],
        "model_file_count": baseline["file_count"],
    }
    write_private(out / "manifest.json", json.dumps(manifest, indent=2).encode())
    return derived_path
