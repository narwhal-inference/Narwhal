"""Launch settings, runtime validation, and serving argument builders for vLLM."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from typing import Any

from ...deployment.launch_engine.plan import (
    SECRET_WORDS,
    check_environment,
    check_extra_args,
    check_media_support,
    check_versions_and_dtype,
    option,
)
from ...deployment.launch_engine.settings import LaunchSettings, Setting, check_settings, switch
from ...deployment.launch_engine.settings import serve_args as render

KV_OFFLOADING_SIZE_FLAG = "--kv-offloading-size"
KV_OFFLOADING_BACKEND_FLAG = "--kv-offloading-backend"
KV_OFFLOADING_FLAGS = frozenset({KV_OFFLOADING_SIZE_FLAG, KV_OFFLOADING_BACKEND_FLAG})
DP_RPC_PORT_FLAG = "--data-parallel-rpc-port"
DP_RPC_PORT_BASE = 29550
_ROLE_NUMBER = re.compile(r"engine-([1-9][0-9]*)")
VALUE_OPTIONS = {
    "--gpu-memory-utilization",
    "--max-num-batched-tokens",
    "--reasoning-parser",
    "--tool-call-parser",
    "--attention-backend",
    "--hf-config-path",
    "--load-format",
    "--speculative-config",
    DP_RPC_PORT_FLAG,
    KV_OFFLOADING_SIZE_FLAG,
    KV_OFFLOADING_BACKEND_FLAG,
}
FLAG_OPTIONS = {
    "--trust-remote-code",
    "--enable-auto-tool-choice",
    "--language-model-only",
    "--enforce-eager",
    "--async-scheduling",
    "--no-disable-hybrid-kv-cache-manager",
    "--disable-hybrid-kv-cache-manager",
    "--no-enable-extensible-kv-cache",
}
ENGINE_TTL_S = 60
KV_LEASE_S = 30
MIN_KV_LEASE_S = 6
MANAGED_ENV = {
    "ROCR_VISIBLE_DEVICES",
    "CUDA_VISIBLE_DEVICES",
    "UCX_NET_DEVICES",
    "UCX_TLS",
    "UCX_SHM_DEVICES",
    "UCX_TCP_PORT_RANGE",
    "NIXL_HOST_IP",
    "VLLM_NIXL_SIDE_CHANNEL_HOST",
    "VLLM_NIXL_SIDE_CHANNEL_PORT",
    "VLLM_API_KEY",
    "VLLM_MEDIA_CONNECTOR",
    "VLLM_MEDIA_URL_ALLOW_REDIRECTS",
}
ENV_PREFIXES = (
    "VLLM_",
    "UCX_",
    "NIXL_",
    "NCCL_",
    "ROCM_",
    "HIP_",
    "HSA_",
    "AITER_",
    "PYTORCH_",
    "TORCH_SYMM_MEM_",
    "SAFETENSORS_",
)
GGUF_PLUGIN_PINS = ("gguf_plugin_python_sha256", "gguf_plugin_extension_sha256")
KV_CACHE_DTYPES = ("auto", "fp8", "fp8_e4m3")
KV_EVENTS_OFF = ("--kv-events-config", json.dumps({"enable_kv_cache_events": False}))
SETTINGS = LaunchSettings(
    entrypoint=("-m", "vllm.entrypoints.openai.api_server"),
    model_flag="--model",
    tensor_parallel_flag="--tensor-parallel-size",
    kv_events_flag="--kv-events-config",
    remote_code_flag="--trust-remote-code",
    kv_events_fields={"enable_kv_cache_events": True, "buffer_steps": 1000},
    settings={
        "block_size": Setting(flag="--block-size", required=True),
        "context_length": Setting(flag="--max-model-len"),
        "max_sequences": Setting(flag="--max-num-seqs"),
        "tokenizer": Setting(flag="--tokenizer"),
        "prefix_caching": Setting(
            on=("--enable-prefix-caching",), off=("--no-enable-prefix-caching",), default=True
        ),
        "kv_events": Setting(off=KV_EVENTS_OFF, default=True),
    },
)


def validate_runtime(runtime: dict) -> None:
    """Validate runtime settings, package pins, flags, and environment for vLLM."""
    packages = runtime.get("expected_packages", {})
    if not packages.get("vllm") or not any(name in packages for name in ("nixl", "nixl-rocm")):
        raise ValueError("runtime.expected_packages requires pinned vLLM and NIXL versions")
    check_versions_and_dtype(runtime, KV_CACHE_DTYPES)
    check_media_support(runtime)
    if type(runtime.get("block_size")) is not int or runtime["block_size"] < 1:
        raise ValueError("runtime.block_size must be positive")
    lease = runtime.get("kv_lease_s", KV_LEASE_S)
    if type(lease) is not int or lease < MIN_KV_LEASE_S:
        raise ValueError(f"runtime.kv_lease_s must be an integer of at least {MIN_KV_LEASE_S}")
    pins = [name for name in GGUF_PLUGIN_PINS if name in runtime]
    if pins and (
        len(pins) != len(GGUF_PLUGIN_PINS)
        or any(not re.fullmatch(r"[0-9a-f]{64}", str(runtime[name])) for name in pins)
    ):
        raise ValueError(
            "runtime.gguf_plugin_python_sha256 and runtime.gguf_plugin_extension_sha256 "
            "must both be SHA-256 digests"
        )
    check_settings(runtime, SETTINGS)
    extra_args = runtime.get("extra_args", [])
    check_extra_args(extra_args, VALUE_OPTIONS, FLAG_OPTIONS)
    if extra_args.count(DP_RPC_PORT_FLAG) > 1:
        raise ValueError(f"runtime.extra_args repeats {DP_RPC_PORT_FLAG}")
    dp_rpc = option(extra_args, DP_RPC_PORT_FLAG)
    if dp_rpc is not None and not (
        dp_rpc.isascii() and dp_rpc.isdecimal() and 1 <= int(dp_rpc) <= 65535
    ):
        raise ValueError(f"runtime.extra_args sets {DP_RPC_PORT_FLAG} to {dp_rpc}, not a TCP port")
    _, offload_gib = _kv_offloading_args(extra_args)
    if offload_gib is not None and not switch(runtime, SETTINGS, "prefix_caching"):
        raise ValueError(f"{KV_OFFLOADING_SIZE_FLAG} requires prefix caching")
    if "--enable-auto-tool-choice" in extra_args and "--tool-call-parser" not in extra_args:
        raise ValueError("--enable-auto-tool-choice requires --tool-call-parser")
    check_environment(
        runtime.get("environment", {}),
        MANAGED_ENV,
        ENV_PREFIXES,
        forbidden=(*SECRET_WORDS, "SKIP_COMPAT"),
    )


def nixl_config(connector: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return the direct or `MultiConnector`-nested `NixlConnector` configuration, or None."""
    if not isinstance(connector, Mapping):
        return None
    kind = connector.get("kv_connector")
    if kind == "NixlConnector":
        return dict(connector)
    if kind != "MultiConnector":
        return None
    extra = connector.get("kv_connector_extra_config")
    if not isinstance(extra, Mapping):
        return None
    children = extra.get("connectors")
    if not isinstance(children, list):
        return None
    matches = [
        dict(child)
        for child in children
        if isinstance(child, Mapping) and child.get("kv_connector") == "NixlConnector"
    ]
    return matches[0] if len(matches) == 1 else None


def _kv_offloading_args(extra_args: list[str]) -> tuple[list[str], float | None]:
    for flag in (KV_OFFLOADING_SIZE_FLAG, KV_OFFLOADING_BACKEND_FLAG):
        if extra_args.count(flag) > 1:
            raise ValueError(f"runtime.extra_args repeats {flag}")
    raw_size = option(extra_args, KV_OFFLOADING_SIZE_FLAG)
    raw_backend = option(extra_args, KV_OFFLOADING_BACKEND_FLAG)
    if raw_backend is not None and raw_size is None:
        raise ValueError(f"{KV_OFFLOADING_BACKEND_FLAG} requires {KV_OFFLOADING_SIZE_FLAG}")
    if raw_backend is not None and raw_backend != "native":
        raise ValueError(f"{KV_OFFLOADING_BACKEND_FLAG} must be native")
    if raw_size is None:
        return list(extra_args), None
    try:
        offload_gib = float(raw_size)
    except ValueError as exc:
        raise ValueError(f"{KV_OFFLOADING_SIZE_FLAG} must be positive") from exc
    if not math.isfinite(offload_gib) or offload_gib <= 0:
        raise ValueError(f"{KV_OFFLOADING_SIZE_FLAG} must be positive")
    stripped: list[str] = []
    index = 0
    while index < len(extra_args):
        if extra_args[index] in KV_OFFLOADING_FLAGS and index + 1 < len(extra_args):
            index += 2
        else:
            stripped.append(extra_args[index])
            index += 1
    return stripped, offload_gib


def runtime_pins(runtime: dict) -> dict:
    """Return pinned GGUF plugin SHA-256 digests from `runtime`."""
    return {name: runtime[name] for name in GGUF_PLUGIN_PINS if name in runtime}


def dp_rpc_port(record: Mapping[str, Any], port: int) -> int:
    """Derive a per-engine default `--data-parallel-rpc-port` for multi-DP vLLM engines."""
    role = record.get("role")
    if isinstance(role, str) and (match := _ROLE_NUMBER.fullmatch(role)):
        offset = int(match[1])
    elif 8000 < port <= 8999:
        offset = port - 8000
    else:
        offset = (port % 1000) or 1
    return DP_RPC_PORT_BASE + offset


def serve_args(
    record: dict,
    *,
    model: str,
    served_name: str,
    host: str,
    port: int,
    kv_events: dict | None,
    evict_peers: bool,
) -> tuple[list[str], dict]:
    """Build vLLM serving arguments and NIXL or `MultiConnector` transfer settings."""
    runtime = record["runtime"]
    tp = record["tensor_parallel_size"]
    dp = record.get("data_parallel_size", 1)
    ep = record.get("expert_parallel", False)
    dwdp = record.get("dwdp", False)
    dcp = record.get("dcp_size", 1)
    if type(dp) is not int or dp < 1:
        raise ValueError("data_parallel_size must be a positive integer")
    if type(ep) is not bool:
        raise ValueError("expert_parallel must be true or false")
    if type(dwdp) is not bool:
        raise ValueError("dwdp must be true or false")
    if dwdp and not ep:
        raise ValueError("dwdp requires expert_parallel to be true")
    if type(dcp) is not int or dcp < 1 or dcp > tp or tp % dcp != 0:
        raise ValueError("dcp_size must be a positive integer that divides tensor_parallel_size")
    extra_args, offload_gib = _kv_offloading_args(list(runtime.get("extra_args", [])))
    parallel_args: list[str] = []
    if dp > 1:
        parallel_args.extend(("--data-parallel-size", str(dp)))
        if DP_RPC_PORT_FLAG not in extra_args:
            parallel_args.extend((DP_RPC_PORT_FLAG, str(dp_rpc_port(record, port))))
    if ep:
        parallel_args.append("--enable-expert-parallel")
    if dwdp:
        parallel_args.append("--enable-dwdp")
    if dcp > 1:
        parallel_args.extend(("--decode-context-parallel-size", str(dcp)))
    nixl_connector: dict[str, Any] = {
        "kv_connector": "NixlConnector",
        "kv_role": "kv_both",
        "kv_load_failure_policy": "fail",
        "kv_connector_extra_config": {
            "backends": ["UCX"],
            "enforce_handshake_compat": True,
            "kv_lease_duration": runtime.get("kv_lease_s", KV_LEASE_S),
            **({"engine_ttl": ENGINE_TTL_S} if evict_peers else {}),
        },
    }
    connector: dict[str, Any]
    if offload_gib is None:
        connector = nixl_connector
    else:
        # vLLM overwrites kv_connector if --kv-offloading-size remains on argv.
        connector = {
            "kv_connector": "MultiConnector",
            "kv_role": "kv_both",
            "kv_load_failure_policy": "fail",
            "kv_connector_extra_config": {
                "connectors": [
                    nixl_connector,
                    {
                        "kv_connector": "OffloadingConnector",
                        "kv_role": "kv_both",
                        "kv_connector_extra_config": {
                            "cpu_bytes_to_use": max(1, round(offload_gib * (1 << 30))),
                            "self_describing_kv_events": True,
                        },
                    },
                ],
            },
        }
    domains = runtime.get("media_domains")
    args = render(
        record,
        SETTINGS,
        (
            "common",
            tuple(parallel_args),
            "block_size",
            "context_length",
            "max_sequences",
            "tokenizer",
            "prefix_caching",
            "kv_events",
            ("--allowed-media-domains", *domains) if domains else (),
            ("--kv-transfer-config", json.dumps(connector)),
            tuple(extra_args),
        ),
        model=model,
        served_name=served_name,
        host=host,
        port=port,
        kv_events=kv_events,
    )
    return args, connector


def memory_fraction(args: list[str]) -> str | None:
    """Extract `--gpu-memory-utilization` from `args`, if present."""
    return option(args, "--gpu-memory-utilization")
