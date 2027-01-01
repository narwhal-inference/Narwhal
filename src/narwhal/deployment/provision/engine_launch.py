"""Per-engine launch record validation and GPU environment setup."""

from __future__ import annotations

import copy
import json
import math
import re
from pathlib import Path

from narwhal.deployment.launch_engine.backend import engine_backend, launcher
from narwhal.deployment.launch_engine.plan import check_shared_memory, gpu_transport

SHARED_RUNTIME = ("backend", "model_dtype", "kv_cache_dtype")


def selected_launch(document: dict, role: str, env: dict[str, str]) -> dict:
    """Validate and return the launch record for `role` from the launch config."""
    if document.get("schema") != "narwhal.engine-launch" or document.get("schema_version") != 1:
        raise ValueError("Launch config requires narwhal.engine-launch schema version 1")
    if role not in document.get("engines", {}):
        raise ValueError(f"Launch config requires an allocation for {role}")
    entry = copy.deepcopy(document["engines"][role])
    name = entry.get("accelerator")
    if not isinstance(name, str) or not name.strip() or "<" in name:
        raise ValueError(f"{role}: set the declared accelerator product in the launch config")
    devices = entry.get("gpu_ids")
    if (
        not isinstance(devices, list)
        or not devices
        or any(not isinstance(d, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", d) for d in devices)
        or len(set(devices)) != len(devices)
    ):
        raise ValueError(f"{role}: gpu_ids must select distinct GPU indices or UUIDs")
    tp = entry.get("tensor_parallel_size")
    if type(tp) is not int or not 1 <= tp <= len(devices):
        raise ValueError(f"{role}: tensor_parallel_size must fit the declared GPU allocation")
    dp = entry.get("data_parallel_size", 1)
    if type(dp) is not int or dp < 1:
        raise ValueError(f"{role}: data_parallel_size must be a positive integer")
    ep = entry.get("expert_parallel", False)
    if type(ep) is not bool:
        raise ValueError(f"{role}: expert_parallel must be a boolean")
    dwdp = entry.get("dwdp", False)
    if type(dwdp) is not bool:
        raise ValueError(f"{role}: dwdp must be a boolean")
    if dwdp and not ep:
        raise ValueError(f"{role}: dwdp requires expert_parallel to be true")
    dcp = entry.get("dcp_size", 1)
    if type(dcp) is not int or dcp < 1 or dcp > tp or tp % dcp != 0:
        raise ValueError(
            f"{role}: dcp_size must be a positive integer that divides tensor_parallel_size"
        )
    if (dp > 1 or ep or dwdp or dcp > 1) and dp * tp != len(devices):
        raise ValueError(
            f"{role}: data_parallel_size ({dp}) * tensor_parallel_size ({tp}) must equal "
            f"the declared {len(devices)} GPU allocation"
        )
    serving_role = entry.get("serving_role")
    if serving_role is not None and serving_role not in {"prefill", "decode"}:
        raise ValueError(f"{role}: serving_role must be prefill or decode")
    pin = entry.get("pin", False)
    if type(pin) is not bool:
        raise ValueError(f"{role}: pin must be a boolean")
    visibility = entry.get("gpu_visibility_env")
    if visibility not in {"ROCR_VISIBLE_DEVICES", "CUDA_VISIBLE_DEVICES"}:
        raise ValueError(f"{role}: select the ROCm or CUDA GPU visibility variable")
    transfer = dict(entry.get("transfer", {}))
    if transfer.get("transport") not in {"ucx_tcp", "ucx_rdma"}:
        raise ValueError(f"{role}: declare ucx_tcp or ucx_rdma transfer")
    transfer["gpu_tls"] = gpu_transport(role, transfer, visibility)
    net = transfer.get("net_devices", "")
    if not isinstance(net, str):
        raise ValueError(f"{role}: transfer.net_devices must name the UCX devices")
    ref = re.fullmatch(r"\$\{([A-Z][A-Z0-9_]*)\}", net)
    if ref:
        if ref[1] != "NARWHAL_FABRIC_INTERFACE":
            raise ValueError(f"{role}: use NARWHAL_FABRIC_INTERFACE or literal UCX device names")
        net = env.get(ref[1], "")
    if not net or not re.fullmatch(r"[A-Za-z0-9_.:,-]+", net):
        raise ValueError(f"{role}: supply transfer.net_devices before preparation")
    if transfer["transport"] == "ucx_tcp" and ":" in net:
        raise ValueError(f"{role}: ucx_tcp selects Ethernet interface names")
    if transfer["transport"] == "ucx_rdma" and ":" not in net:
        raise ValueError(f"{role}: ucx_rdma selects an HCA and port")
    transfer["net_devices"] = net
    for paths in (entry.get("accelerator_devices"), transfer.get("devices")):
        if not isinstance(paths, list) or any(
            not isinstance(p, str) or not p.startswith("/dev/") or ".." in Path(p).parts
            for p in paths
        ):
            raise ValueError(f"{role}: declare accelerator and transfer device paths under /dev")
    if visibility == "ROCR_VISIBLE_DEVICES" and (
        "/dev/kfd" not in entry["accelerator_devices"]
        or not any(p.startswith("/dev/dri") for p in entry["accelerator_devices"])
    ):
        raise ValueError(f"{role}: ROCm allocation requires /dev/kfd and its DRI device mappings")
    if transfer["transport"] == "ucx_rdma" and not transfer["devices"]:
        raise ValueError(f"{role}: declare the RDMA device mappings")
    if entry.get("network_mode") != "host":
        raise ValueError(f"{role}: this launch record requires host networking")
    sources = entry.get("sources", {})
    if not isinstance(sources, dict) or any(
        not isinstance(sources.get(field), str) or not sources[field].strip()
        for field in ("allocation", "devices", "transfer")
    ):
        raise ValueError(f"{role}: name the allocation, device and transfer sources")
    runtime = entry.get("runtime")
    if not isinstance(runtime, dict):
        raise ValueError(f"{role}: the launch config requires a runtime record")
    engine = launcher(runtime.get("backend"))
    engine.validate_runtime(runtime)
    shared = entry.get("shared_device")
    if shared is not None:
        if not isinstance(shared, dict) or set(shared) != {
            "group",
            "gpu_uuid",
            "device_allowance",
            "gpu_memory_utilization",
        }:
            raise ValueError(f"{role}: shared_device requires group, GPU UUID and memory limits")
        if (
            visibility != "CUDA_VISIBLE_DEVICES"
            or len(devices) != 1
            or tp != 1
            or dp != 1
            or ep
            or dwdp
            or dcp != 1
        ):
            raise ValueError(
                f"{role}: shared_device requires one CUDA GPU, TP=1, and default parallel settings"
            )
        if not all(
            isinstance(shared[name], str) and shared[name] for name in ("group", "gpu_uuid")
        ):
            raise ValueError(f"{role}: shared_device group and GPU UUID must be nonempty")
        for name in ("device_allowance", "gpu_memory_utilization"):
            fraction = shared[name]
            if (
                type(fraction) not in (int, float)
                or not math.isfinite(fraction)
                or not 0 < fraction <= 1
            ):
                raise ValueError(f"{role}: shared_device.{name} must be above 0 and at most 1")
        if shared["gpu_memory_utilization"] > shared["device_allowance"]:
            raise ValueError(f"{role}: GPU memory budget exceeds device allowance")
        check_shared_memory(engine, role, runtime["extra_args"], shared["gpu_memory_utilization"])
    entry["transfer"] = transfer
    entry["environment"] = {visibility: ",".join(devices), "UCX_NET_DEVICES": net}
    return {"schema": "narwhal.engine-launch", "schema_version": 1, **entry, "role": role}


def expose_colocated_gpus(launches: dict[str, dict], hosts: list[list[str]]) -> None:
    """Expose peer host GPUs in `CUDA_VISIBLE_DEVICES` for colocated CUDA engines."""
    for roles in hosts:
        cuda = [
            role
            for role in roles
            if role in launches
            and launches[role]["transfer"]["gpu_tls"] == "cuda"
            and "shared_device" not in launches[role]
        ]
        shared = {
            gpu
            for role in roles
            if role in launches and "shared_device" in launches[role]
            for gpu in launches[role]["gpu_ids"]
        }
        for role in cuda:
            own = launches[role]["gpu_ids"]
            host_pool = launches[role].get("host_gpu_ids")
            pool = (
                host_pool
                if len(cuda) >= 2 and isinstance(host_pool, list)
                else [d for other in cuda for d in launches[other]["gpu_ids"]]
            )
            peers = [d for d in pool if d not in own and d not in shared]
            launches[role]["environment"]["CUDA_VISIBLE_DEVICES"] = ",".join(
                [*own, *dict.fromkeys(peers)]
            )


def select_intra_host_transport(launches: dict[str, dict], hosts: list[list[str]]) -> None:
    """Add the backend's intra-host environment when all engines share one host and NVLink."""
    groups = [found for roles in hosts if (found := [role for role in roles if role in launches])]
    if len(groups) != 1:
        return
    records = [launches[role] for role in groups[0]]
    for record in records:
        others = {gpu for other in records if other is not record for gpu in other["gpu_ids"]}
        if (
            record["transfer"]["gpu_tls"] != "cuda"
            or "shared_device" in record
            or not others <= set(record.get("nvlink_peers", ()))
        ):
            return
    extras = [launcher(r.get("runtime", {}).get("backend")).intra_host_environment for r in records]
    if any(
        set(extra) & set(record.get("runtime", {}).get("environment", {}))
        for extra, record in zip(extras, records, strict=True)
    ):
        return
    for extra, record in zip(extras, records, strict=True):
        record["environment"].update(extra)


def load_launches(path: Path, roles: list[str], envs: dict[str, dict[str, str]]) -> dict[str, dict]:
    """Load and validate launch records for `roles` from `path`."""
    if not path.is_file():
        raise ValueError("NARWHAL_LAUNCH_CONFIG must select the supplied per-engine launch file")
    document = json.loads(path.read_text())
    launches = {role: selected_launch(document, role, envs[role]) for role in roles}
    check_shared_runtime(launches)
    return launches


def check_shared_runtime(launches: dict[str, dict]) -> None:
    """Reject launch records that differ in backend, model dtype, or KV cache dtype."""
    for field in SHARED_RUNTIME:
        roles: dict[str, list[str]] = {}
        for role, record in launches.items():
            value = record["runtime"].get(field)
            if field == "backend":
                value = engine_backend(value).name
            roles.setdefault(str(value), []).append(role)
        if len(roles) > 1:
            listed = ", ".join(f"{value} ({', '.join(names)})" for value, names in roles.items())
            raise ValueError(
                f"runtime.{field} differs between engines: {listed}. Give every engine the "
                f"same {field}"
            )


def profiling_limits(launches: dict[str, dict], fleet: dict) -> dict:
    """Build the profiling-limits document with each engine's sequence limit."""
    limits = {}
    for role, record in launches.items():
        runtime = record.get("runtime", {})
        try:
            limit = launcher(runtime.get("backend")).engine_sequence_limit(record)
        except ValueError as error:
            raise ValueError(f"{role}: {error}") from None
        limits[f"n{role.removeprefix('engine-')}"] = limit
    if set(limits) != {engine["iid"] for engine in fleet["engines"]}:
        raise ValueError("Engine launch roles must match the fleet IDs for profiling")
    return {"schema": "narwhal.profiling-limits", "schema_version": 1, "engines": limits}


def check_hardware(fleet: dict, launches: dict[str, dict]) -> None:
    """Verify that fleet or per-engine hardware metadata matches every launch record."""
    shared = fleet.get("hardware") or {}
    by_iid = {
        entry["iid"]: entry
        for entry in fleet.get("engines") or ()
        if isinstance(entry, dict) and isinstance(entry.get("iid"), str)
    }
    for role, record in launches.items():
        iid = f"n{role.removeprefix('engine-')}"
        own = (by_iid.get(iid) or {}).get("hardware")
        hardware = own if isinstance(own, dict) else shared
        prefix = f"{iid}.hardware" if isinstance(own, dict) else "hardware"
        declared: dict[str, object] = {
            "accelerator": record["accelerator"],
            "accelerators_per_engine": len(record["gpu_ids"]),
            "tensor_parallel": record["tensor_parallel_size"],
        }
        for field, value in declared.items():
            actual_val = hardware.get(field)
            if type(actual_val) is not type(value) or actual_val != value:
                raise ValueError(
                    f"{role}: the fleet's {prefix}.{field} is {actual_val!r}, but the "
                    f"launch record gives {value!r}; correct the fleet or rerun discovery"
                )
        for hw_field, launch_field, default in (
            ("data_parallel", "data_parallel_size", 1),
            ("expert_parallel", "expert_parallel", False),
            ("dwdp", "dwdp", False),
            ("dcp_size", "dcp_size", 1),
        ):
            expected = record.get(launch_field, default)
            actual = hardware.get(hw_field, default)
            if type(actual) is not type(expected) or actual != expected:
                raise ValueError(
                    f"{role}: the fleet's {prefix}.{hw_field} is {actual!r}, but the "
                    f"launch record gives {expected!r}; correct the fleet or rerun discovery"
                )
