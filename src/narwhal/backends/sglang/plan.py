"""Launch settings, runtime validation, and serving argument builders for SGLang."""

from __future__ import annotations

import math
import re

from ...deployment.launch_engine.plan import (
    check_environment,
    check_extra_args,
    check_media_support,
    check_versions_and_dtype,
    option,
)
from ...deployment.launch_engine.settings import (
    LaunchSettings,
    Setting,
    check_settings,
    count,
    switch,
)
from ...deployment.launch_engine.settings import serve_args as render

CONNECTORS = ("mooncake",)
ROLE_SWITCH_CONNECTORS = CONNECTORS
TRANSFER_PACKAGES = {"mooncake": "mooncake-transfer-engine"}
CUDA_BUILD_SUFFIX = r"-cu(?:da)?[0-9]+"
_CUDA_BUILD = re.compile(CUDA_BUILD_SUFFIX)
PAGE_SIZE = 1
PAGE_SIZES = (1, 16, 32, 64, 128)
# SGLang 1.0.0 silently overrides unsupported page sizes to 64 on these attention backends.
BACKEND_PAGE_SIZES = {
    "trtllm_mha": (16, 32, 64, 128),
    "trtllm_mla": (32, 64),
    "cutedsl_mla": (32, 64),
    "flashmla": (64,),
    "hpc_ops": (64,),
}
ATTENTION_BACKEND = "triton"
MAX_RUNNING_REQUESTS = 256
KV_CACHE_DTYPES = ("auto", "fp8_e4m3")
BOOTSTRAP_TIMEOUT_S = 30
NCCL_PORT_FLAG = "--nccl-port"
ALLREDUCE_FUSION_BACKEND = "--flashinfer-allreduce-fusion-backend"
DISABLE_ALLREDUCE_FUSION = "--enforce-disable-flashinfer-allreduce-fusion"
ENABLE_HICACHE_FLAG = "--enable-hierarchical-cache"
HICACHE_VALUE_OPTIONS = (
    "--hicache-ratio",
    "--hicache-size",
    "--hicache-io-backend",
    "--hicache-mem-layout",
    "--hicache-write-policy",
)
VALUE_OPTIONS = {
    "--mem-fraction-static",
    "--chunked-prefill-size",
    "--max-total-tokens",
    "--max-prefill-tokens",
    "--reasoning-parser",
    "--tool-call-parser",
    "--load-format",
    "--disaggregation-ib-device",
    "--mamba-ssm-dtype",
    "--max-mamba-cache-size",
    "--mamba-radix-cache-strategy",
    "--decode-attention-backend",
    "--prefill-attention-backend",
    "--speculative-algorithm",
    "--speculative-num-steps",
    "--speculative-eagle-topk",
    "--speculative-num-draft-tokens",
    *HICACHE_VALUE_OPTIONS,
    ALLREDUCE_FUSION_BACKEND,
    NCCL_PORT_FLAG,
}
FLAG_OPTIONS = {
    "--trust-remote-code",
    "--disable-decode-cuda-graph",
    "--disable-prefill-cuda-graph",
    "--enable-mixed-chunk",
    "--disable-overlap-schedule",
    ENABLE_HICACHE_FLAG,
    DISABLE_ALLREDUCE_FUSION,
}
INTRA_HOST_ENV = {
    "MOONCAKE_PROTOCOL": "nvlink_intra",
    "SGLANG_MOONCAKE_CUSTOM_MEM_POOL": "INTRA_NODE_NVLINK",
    "MC_INTRANODE_NVLINK": "1",
}
MANAGED_ENV = {
    "CUDA_VISIBLE_DEVICES",
    "UCX_NET_DEVICES",
    "UCX_TLS",
    "UCX_SHM_DEVICES",
    "UCX_TCP_PORT_RANGE",
    "SGLANG_HOST_IP",
    "SGLANG_DISAGGREGATION_BOOTSTRAP_TIMEOUT",
    "NARWHAL_SGLANG_BOOTSTRAP_HOST",
    "NARWHAL_SGLANG_BOOTSTRAP_PORT",
    "NARWHAL_SGLANG_API_KEY",
}
ENV_PREFIXES = (
    "SGLANG_",
    "MOONCAKE_",
    "MC_",
    "UCX_",
    "NIXL_",
    "NCCL_",
    "PYTORCH_",
    "TORCH_SYMM_MEM_",
    "SAFETENSORS_",
)
SETTINGS = LaunchSettings(
    entrypoint=("-m", "launch_engine", "serve"),
    model_flag="--model-path",
    tensor_parallel_flag="--tp-size",
    kv_events_flag="--kv-events-config",
    remote_code_flag="--trust-remote-code",
    kv_events_fields={"buffer_steps": 1000},
    settings={
        "block_size": Setting(flag="--page-size", default=PAGE_SIZE),
        "max_sequences": Setting(
            flag="--max-running-requests",
            default=MAX_RUNNING_REQUESTS,
            maximum=MAX_RUNNING_REQUESTS,
        ),
        "context_length": Setting(flag="--context-length"),
        "tokenizer": Setting(flag="--tokenizer-path"),
        "prefix_caching": Setting(off=("--disable-radix-cache",), default=True),
        "kv_events": Setting(default=True),
    },
)


def connector(runtime: dict) -> str:
    """Return the transfer connector configured in `runtime`, defaulting to `mooncake`."""
    return runtime.get("connector", CONNECTORS[0])


def validate_runtime(runtime: dict) -> None:
    """Validate runtime settings, package pins, flags, and environment for SGLang."""
    name = connector(runtime)
    if name not in CONNECTORS:
        raise ValueError(f"runtime.connector must be one of {', '.join(CONNECTORS)}")
    packages = runtime.get("expected_packages", {})
    if not packages.get("sglang") or transfer_package(name, packages) is None:
        raise ValueError(
            f"runtime.expected_packages requires pinned sglang and {TRANSFER_PACKAGES[name]} "
            "versions"
        )
    check_versions_and_dtype(runtime, KV_CACHE_DTYPES)
    check_media_support(runtime)
    if "role" in runtime:
        raise ValueError(f"runtime.role is set by the router for {name} engines")
    memory = runtime.get("decode_cuda_graph_memory_gb")
    if (
        not isinstance(memory, int | float)
        or isinstance(memory, bool)
        or not math.isfinite(memory)
        or memory <= 0
    ):
        raise ValueError(
            "runtime.decode_cuda_graph_memory_gb must be positive; a prefill-launched "
            "engine reserves it when it switches to decode"
        )
    check_settings(runtime, SETTINGS)
    args = runtime.get("extra_args", [])
    check_extra_args(args, VALUE_OPTIONS, FLAG_OPTIONS)
    repeated = sorted(
        {arg for arg in args if arg in VALUE_OPTIONS | FLAG_OPTIONS and args.count(arg) > 1}
    )
    if repeated:
        raise ValueError(f"runtime.extra_args repeats {', '.join(repeated)}")
    if ALLREDUCE_FUSION_BACKEND in args and DISABLE_ALLREDUCE_FUSION in args:
        raise ValueError(
            f"runtime.extra_args sets both {ALLREDUCE_FUSION_BACKEND} and "
            f"{DISABLE_ALLREDUCE_FUSION}"
        )
    check_page_size(args, count(runtime, SETTINGS, "block_size") or PAGE_SIZE)
    nccl = option(args, NCCL_PORT_FLAG)
    if nccl is not None and not (nccl.isdecimal() and 1 <= int(nccl) <= 65535):
        raise ValueError(f"runtime.extra_args sets {NCCL_PORT_FLAG} to {nccl}, not a TCP port")
    for flag in args:
        if flag in HICACHE_VALUE_OPTIONS and ENABLE_HICACHE_FLAG not in args:
            raise ValueError(f"{flag} requires {ENABLE_HICACHE_FLAG}")
    if ENABLE_HICACHE_FLAG in args and not switch(runtime, SETTINGS, "prefix_caching"):
        raise ValueError(f"{ENABLE_HICACHE_FLAG} requires prefix caching")
    ratio = option(args, "--hicache-ratio")
    if ratio is not None:
        try:
            ratio_value = float(ratio)
        except ValueError as exc:
            raise ValueError("--hicache-ratio must be positive") from exc
        if not math.isfinite(ratio_value) or ratio_value <= 0:
            raise ValueError("--hicache-ratio must be positive")
    hicache_size = option(args, "--hicache-size")
    if hicache_size is not None and not (hicache_size.isascii() and hicache_size.isdecimal()):
        raise ValueError("--hicache-size must be a nonnegative integer")
    check_environment(runtime.get("environment", {}), MANAGED_ENV, ENV_PREFIXES)


def check_page_size(args: list[str], page: int) -> None:
    """Reject page sizes and flags that SGLang refuses or silently overrides."""
    if page not in PAGE_SIZES:
        raise ValueError(f"runtime.block_size must be {sizes(PAGE_SIZES)}")
    for flag in ("--prefill-attention-backend", "--decode-attention-backend"):
        backend = option(args, flag)
        allowed = BACKEND_PAGE_SIZES.get(backend or "")
        if allowed is not None and page not in allowed:
            raise ValueError(
                f"{flag} {backend} needs runtime.block_size {sizes(allowed)}. SGLang would launch "
                f"it at page size 64 instead of {page}, and the engine would fail attestation"
            )
    chunk = option(args, "--chunked-prefill-size")
    if chunk is not None:
        if not re.fullmatch(r"-?[0-9]+", chunk):
            raise ValueError("--chunked-prefill-size must be an integer")
        if int(chunk) > 0 and int(chunk) % page:
            raise ValueError(
                f"--chunked-prefill-size {chunk} must be a multiple of runtime.block_size {page}, "
                "because SGLang refuses to start a prefill engine otherwise"
            )
    if option(args, "--mamba-radix-cache-strategy") == "no_buffer" and page != 1:
        raise ValueError(
            f"--mamba-radix-cache-strategy no_buffer needs runtime.block_size 1, because SGLang "
            f"refuses that strategy at page size {page}"
        )


def sizes(values: tuple[int, ...]) -> str:
    """Format allowed page sizes for an error message."""
    if len(values) == 1:
        return str(values[0])
    return ", ".join(str(value) for value in values[:-1]) + f" or {values[-1]}"


def transfer_package(connector_name: str, packages: dict) -> str | None:
    """Find the pinned transfer package for `connector_name` in `packages`, or return None."""
    base = TRANSFER_PACKAGES[connector_name]
    pinned = [
        name
        for name in packages
        if name == base or (name.startswith(base) and _CUDA_BUILD.fullmatch(name[len(base) :]))
    ]
    return pinned[0] if len(pinned) == 1 and packages[pinned[0]] else None


EP_PIN_ERROR = (
    "SGLang 1.0 cannot run --enable-pd-role-switch with expert parallelism (--ep-size > 1); "
    "set role and pin: true on expert-parallel SGLang engines"
)


def expert_parallel_pin_problem(
    *, expert_parallel: bool, pinned: bool, label: str = ""
) -> str | None:
    """Return an error when expert-parallel SGLang is not pinned to a fixed role."""
    if expert_parallel and not pinned:
        return f"{label}: {EP_PIN_ERROR}" if label else EP_PIN_ERROR
    return None


def serve_args(
    record: dict,
    *,
    model: str,
    served_name: str,
    host: str,
    port: int,
    kv_events: dict | None,
) -> tuple[list[str], dict]:
    """Build SGLang serving arguments and disaggregated transfer metadata."""
    runtime = record["runtime"]
    tp = record["tensor_parallel_size"]
    dp = record.get("data_parallel_size", 1)
    ep = record.get("expert_parallel", False)
    dwdp = record.get("dwdp", False)
    dcp = record.get("dcp_size", 1)
    raw_pin = record.get("pin", False)
    if type(dp) is not int or dp < 1:
        raise ValueError("data_parallel_size must be a positive integer")
    if type(ep) is not bool:
        raise ValueError("expert_parallel must be true or false")
    if type(dwdp) is not bool:
        raise ValueError("dwdp must be true or false")
    if dwdp:
        raise ValueError("SGLang does not support distributed weight data parallelism (dwdp)")
    if type(dcp) is not int or dcp < 1:
        raise ValueError("dcp_size must be a positive integer")
    if dcp > 1:
        raise ValueError("SGLang does not support decode context parallelism (dcp_size)")
    if type(raw_pin) is not bool:
        raise ValueError("pin must be true or false")
    pinned = raw_pin
    if problem := expert_parallel_pin_problem(expert_parallel=ep, pinned=pinned):
        raise ValueError(problem)
    declared_role = record.get("serving_role")
    if declared_role is None and record.get("role") in ("prefill", "decode"):
        declared_role = record["role"]
    if declared_role is not None and declared_role not in ("prefill", "decode"):
        raise ValueError("serving_role must be prefill or decode")
    render_record = record
    parallel_args: tuple[str, ...] = ()
    if dp > 1 and ep:
        # In SGLang 1.0, attention DP inside an EP world uses --attn-dp-size with --tp-size
        # and --ep-size set to the full world (dp * tp); --enable-dp-attention was removed.
        world = dp * tp
        render_record = {**record, "tensor_parallel_size": world}
        parallel_args = ("--attn-dp-size", str(dp), "--ep-size", str(world))
    elif dp > 1:
        parallel_args = ("--dp-size", str(dp))
    elif ep:
        parallel_args = ("--ep-size", str(tp))
    name = connector(runtime)
    role_switch = not (pinned and ep)
    role = (
        declared_role if not role_switch and declared_role in ("prefill", "decode") else "prefill"
    )
    transfer = {
        "transfer_backend": name,
        "launch_role": role,
        "role_switch": role_switch,
        "decode_cuda_graph_memory_gb": float(runtime["decode_cuda_graph_memory_gb"]),
        "max_running_requests_set": "max_sequences" in runtime,
    }
    args = render(
        render_record,
        SETTINGS,
        (
            "common",
            parallel_args,
            "block_size",
            ("--attention-backend", ATTENTION_BACKEND),
            "max_sequences",
            (
                "--stream-interval",
                "1",
                "--enable-metrics",
                "--enable-cache-report",
                "--disaggregation-mode",
                role,
                "--disaggregation-transfer-backend",
                name,
                *(("--enable-pd-role-switch",) if role_switch else ()),
            ),
            ("--disaggregation-decode-enable-radix-cache",)
            if switch(runtime, SETTINGS, "prefix_caching")
            else (),
            "context_length",
            "tokenizer",
            "prefix_caching",
            "kv_events",
            "extra",
        ),
        model=model,
        served_name=served_name,
        host=host,
        port=port,
        kv_events=kv_events,
    )
    return args, transfer


def memory_fraction(args: list[str]) -> str | None:
    """Extract `--mem-fraction-static` from `args`, if present."""
    return option(args, "--mem-fraction-static")
