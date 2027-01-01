"""Live attestation captures and contract evidence for SGLang engines."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx

from ...deployment.attestation_contract import evidence
from ...deployment.attestation_contract.capture import Capture, CaptureContext
from ...deployment.attestation_contract.document import AttestationContext, AttestationEvidence
from ...deployment.attestation_contract.evidence import (
    engine_environment,
)
from ...deployment.launch_engine.plan import option
from .identity import SERVER_INFO_PATH, server_version

SECRET_FIELDS = ("api_key", "admin_api_key")
SERVER_FIELDS = (
    "version",
    "dtype",
    "kv_cache_dtype",
    "attention_backend",
    "decode_attention_backend",
    "prefill_attention_backend",
    "page_size",
    "disaggregation_transfer_backend",
    "speculative_algorithm",
    "max_running_requests",
)
OPTIONAL_PARALLEL_FIELDS = (
    "tp_size",
    "dp_size",
    "attn_dp_size",
    "ep_size",
    "enable_dp_attention",
)
LAUNCH_VARYING_FLAGS = frozenset(
    (
        "--host",
        "--port",
        "--served-model-name",
        "--kv-events-config",
        "--model-path",
        "--nccl-port",
    )
)


def server_fields(client: httpx.Client, base: str, checked: dict) -> dict[str, Any]:
    """Fetch and validate `/server_info` fields against the checked runtime version."""
    info = client.get(f"{base}{SERVER_INFO_PATH}")
    info.raise_for_status()
    payload = info.json()
    if not isinstance(payload, dict):
        raise ValueError("/server_info returned no object")
    if server_version(payload) != checked["engine_version"]:
        raise ValueError("HTTP version differs from the checked runtime")
    server = {name: payload.get(name) for name in SERVER_FIELDS}
    for name in OPTIONAL_PARALLEL_FIELDS:
        if name in payload:
            server[name] = payload[name]
    if isinstance(payload.get("internal_states"), list):
        server["dp_rank_count"] = len(payload["internal_states"])
    if any(name in json.dumps(server) for name in SECRET_FIELDS):
        raise ValueError("Server evidence must not hold credentials")
    return server


def capture_server(run: Path, out: Path) -> Path:
    """Record `/server_info` fields from the live engine into the capture directory."""
    return evidence.capture_server(run, out, server_fields)


def attestation_captures(context: CaptureContext) -> list[Capture]:
    """Build the attestation capture list for an SGLang engine."""
    run, attempt = context.run, context.attempt
    return [Capture("server-info", "server-info.json", lambda: capture_server(run, attempt))]


_STARTUP_CAP = re.compile(r"\bmax_running_requests=(\d+)")


def request_cap(args: list[str], startup_log: str, *, chosen: bool) -> int | None:
    """Resolve the effective `max_running_requests` limit from startup logs and launch flags."""
    requested = option(args, "--max-running-requests")
    dp_raw = option(args, "--dp-size")
    attn_dp_raw = option(args, "--attn-dp-size")
    dp = int(dp_raw) if dp_raw is not None and dp_raw.isdigit() and int(dp_raw) > 0 else 1
    attn_dp = (
        int(attn_dp_raw)
        if attn_dp_raw is not None and attn_dp_raw.isdigit() and int(attn_dp_raw) > 0
        else 1
    )
    effective_dp = dp * attn_dp
    served = {int(value) for value in _STARTUP_CAP.findall(startup_log)}
    if requested is None:
        return min(served) * effective_dp if served else None
    req_int = int(requested)
    if not served:
        if chosen:
            return req_int
        raise ValueError(
            "SGLang didn't log a max_running_requests line at startup, so capture can't record "
            "the engine's running request limit. Set NARWHAL_MAX_SEQUENCES to choose the limit."
        )
    if effective_dp == 1:
        if chosen and served != {req_int}:
            raise ValueError(
                f"The engine serves at most {min(served)} running requests, below its "
                f"--max-running-requests {requested}. Lower NARWHAL_MAX_SEQUENCES to "
                f"{min(served)}, or give SGLang more GPU memory for its KV cache."
            )
        return min(*served, req_int)
    aggregate = req_int if served == {req_int} else min(min(served) * effective_dp, req_int)
    if chosen and aggregate < req_int:
        raise ValueError(
            f"The engine serves at most {aggregate} running requests across {effective_dp} DP "
            f"ranks, below its --max-running-requests {requested}. Lower NARWHAL_MAX_SEQUENCES to "
            f"{aggregate}, or give SGLang more GPU memory for its KV cache."
        )
    return aggregate


_SGLANG_COMPATIBLE_SPEC_ALGORITHMS = frozenset(
    {"", "disabled", "none", "eagle", "eagle3", "nextn", "frozen_kv_mtp"}
)


def speculative_cache_compatible(algorithm: str) -> bool:
    """Return True when SGLang publishes complete KV events for `algorithm`."""
    return algorithm.strip().lower() in _SGLANG_COMPATIBLE_SPEC_ALGORITHMS


def attestation_evidence(context: AttestationContext) -> AttestationEvidence:
    """Assemble contract fields, provenance paths, and launch metadata for SGLang."""
    run, plan = context.run, context.plan
    transfer = plan["connector"]
    served = request_cap(
        plan["args"],
        context.startup_log.read_text(),
        chosen=transfer.get("max_running_requests_set", True),
    )
    server_path, server = evidence.recorded_server(context)
    if server.get("disaggregation_transfer_backend") != transfer["transfer_backend"]:
        raise ValueError("Live transfer backend differs from the launch plan")
    if str(server.get("page_size")) != option(plan["args"], "--page-size"):
        raise ValueError("Live page size differs from the launch plan")
    if server.get("decode_attention_backend") != option(plan["args"], "--decode-attention-backend"):
        raise ValueError("Live decode attention backend differs from the launch plan")
    if server.get("prefill_attention_backend") != option(
        plan["args"], "--prefill-attention-backend"
    ):
        raise ValueError("Live prefill attention backend differs from the launch plan")
    planned_kv = option(plan["args"], "--kv-cache-dtype")
    if planned_kv is None or server.get("kv_cache_dtype") != planned_kv:
        raise ValueError("Live KV cache dtype differs from the launch plan")
    planned_tp = option(plan["args"], "--tp-size")
    planned_dp = option(plan["args"], "--dp-size")
    planned_attn_dp = option(plan["args"], "--attn-dp-size")
    planned_ep = option(plan["args"], "--ep-size")
    planned_dpa = "--enable-dp-attention" in plan["args"]
    dp = int(planned_dp) if planned_dp is not None else 1
    attn_dp = int(planned_attn_dp) if planned_attn_dp is not None else 1
    ep = int(planned_ep) if planned_ep is not None else 0
    if dp < 1:
        raise ValueError("Serving plan requires a positive --dp-size")
    if attn_dp < 1:
        raise ValueError("Serving plan requires a positive --attn-dp-size")
    effective_dp = dp * attn_dp
    if dp > 1 and server.get("dp_size") != dp:
        raise ValueError("Live data-parallel size differs from the launch plan")
    if attn_dp > 1:
        if server.get("attn_dp_size") != attn_dp:
            raise ValueError("Live attention data-parallel size differs from the launch plan")
        if "enable_dp_attention" in server and server.get("enable_dp_attention") is not True:
            raise ValueError("Live DP attention setting differs from the launch plan")
        if planned_tp is not None and int(planned_tp) % attn_dp != 0:
            raise ValueError("Serving plan --tp-size must be divisible by --attn-dp-size")
    if effective_dp > 1:
        if server.get("dp_rank_count") != effective_dp:
            raise ValueError(
                f"Live DP rank count ({server.get('dp_rank_count')}) differs from planned "
                f"dp_size {effective_dp}"
            )
        if planned_tp is not None and server.get("tp_size") != int(planned_tp):
            raise ValueError("Live tensor-parallel size differs from the launch plan")
    if planned_dpa:
        if server.get("enable_dp_attention") is not True:
            raise ValueError("Live DP attention setting differs from the launch plan")
        if planned_tp is not None and int(planned_tp) % effective_dp != 0:
            raise ValueError("Serving plan --tp-size must be divisible by --dp-size")
    if ep > 0:
        if server.get("ep_size") != ep:
            raise ValueError("Live expert-parallel size differs from the launch plan")
        if planned_tp is not None and server.get("tp_size") != int(planned_tp):
            raise ValueError("Live tensor-parallel size differs from the launch plan")
    env = engine_environment(run, plan, context.identity)
    spec_algo = server.get("speculative_algorithm") or "disabled"
    contract = {
        "connector_version": 0,
        "model_dtype": server["dtype"],
        "attention_backend": server["attention_backend"],
        "kv_cache_dtype": server["kv_cache_dtype"],
        "cross_layers_blocks": None,
        "hybrid_kv_cache_manager": None,
        "connector": transfer["transfer_backend"],
        "kv_role": "",
        "transfer_mode": "",
        "speculative_config": spec_algo,
        "speculative_cache_compatible": speculative_cache_compatible(str(spec_algo)),
        "enforce_handshake_compat": None,
        **({"dp_size": effective_dp} if effective_dp > 1 else {}),
        **({"ep_size": ep} if ep > 0 else {}),
    }
    sources = {
        "engine_version": server_path,
        "model_dtype": server_path,
        "attention_backend": server_path,
        "kv_cache_dtype": server_path,
        "connector": run / "launch.json",
        "speculative_config": server_path,
        "speculative_cache_compatible": server_path,
        **({"dp_size": server_path} if effective_dp > 1 else {}),
        **({"ep_size": server_path} if ep > 0 else {}),
    }
    launch = {
        "bootstrap": {
            "bootstrap_host": env["NARWHAL_SGLANG_BOOTSTRAP_HOST"],
            "bootstrap_port": int(env["NARWHAL_SGLANG_BOOTSTRAP_PORT"]),
        },
        "role_switch": transfer["role_switch"],
        **(
            {"launch_role": transfer["launch_role"]}
            if not transfer["role_switch"] and "launch_role" in transfer
            else {}
        ),
        **(
            {"decode_cuda_graph_memory_gb": transfer["decode_cuda_graph_memory_gb"]}
            if "decode_cuda_graph_memory_gb" in transfer
            else {}
        ),
        **({"max_running_requests": served} if served is not None else {}),
        **({"dp_size": effective_dp} if effective_dp > 1 else {}),
    }
    return AttestationEvidence(server.get("version"), contract, sources, launch)
