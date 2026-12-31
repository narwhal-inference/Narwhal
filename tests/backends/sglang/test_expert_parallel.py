"""Tests for SGLang data-parallel, expert-parallel launch, attestation, role switch, and handoff."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from narwhal.backends import load
from narwhal.backends.sglang.attestation import request_cap, server_fields
from narwhal.backends.sglang.connector import MooncakeConnector
from narwhal.backends.sglang.role_switch import SglangRoleSwitch, current_role
from narwhal.deployment.attestation_contract.document import AttestationContext
from narwhal.engines.connector import EngineShape
from narwhal.types import Role

PLAN_HASH = "11" * 32
IMAGE_ID = "sha256:" + "22" * 32
CONTAINER = "33" * 32
SERVE = {"model": "/model", "served_name": "m", "host": "0.0.0.0", "port": 8000}


def sglang_launcher() -> Any:
    """Return the SGLang engine launcher."""
    return load("sglang").engine_launcher()


def serve_record(
    runtime_record: dict[str, Any],
    *,
    tp: int = 2,
    dp: int = 1,
    ep: bool = False,
    dwdp: bool = False,
    dcp: int = 1,
) -> tuple[list[str], dict[str, Any]]:
    """Build SGLang serving arguments for a parallel launch record."""
    launcher = sglang_launcher()
    launcher.validate_runtime(runtime_record)
    record: dict[str, Any] = {"runtime": runtime_record, "tensor_parallel_size": tp}
    if dp != 1:
        record["data_parallel_size"] = dp
    if ep:
        record["expert_parallel"] = True
    if dwdp:
        record["dwdp"] = True
    if dcp != 1:
        record["dcp_size"] = dcp
    return launcher.serve(record, **SERVE, kv_events=None, evict_peers=False)


def sglang_dp_context(
    tmp_path: Path,
    args: list[str],
    transfer: dict[str, Any],
    server: dict[str, Any],
    startup_log: str,
) -> AttestationContext:
    """Write SGLang attestation capture files and return the context."""
    run = tmp_path / "run"
    attempt = tmp_path / "attempt"
    run.mkdir(parents=True, exist_ok=True)
    attempt.mkdir(parents=True, exist_ok=True)
    (attempt / "server-info.json").write_text(
        json.dumps(
            {
                "plan_sha256": PLAN_HASH,
                "image_id": IMAGE_ID,
                "container_id": CONTAINER,
                "server": server,
            }
        )
    )
    (attempt / "startup.log").write_text(startup_log)
    (run / "container.env").write_text(
        "NARWHAL_SGLANG_BOOTSTRAP_HOST=192.0.2.20\nNARWHAL_SGLANG_BOOTSTRAP_PORT=8998\n"
    )
    plan = {"connector": transfer, "args": args}
    checked = {"image_id": IMAGE_ID}
    return AttestationContext(run, attempt, plan, checked, PLAN_HASH, CONTAINER, {})


def test_sglang_tp_only_launch_flags_stay_unchanged(runtime):
    rt = runtime("sglang")
    args_plain, _ = sglang_launcher().serve(
        {"runtime": rt, "tensor_parallel_size": 2}, **SERVE, kv_events=None, evict_peers=False
    )
    args_defaults, _ = serve_record(rt, tp=2, dp=1, ep=False)

    assert args_defaults == args_plain
    for flag in ("--dp-size", "--ep-size", "--enable-dp-attention"):
        assert flag not in args_defaults


def test_sglang_serve_emits_dp_ep_and_dp_attention_flags(runtime):
    rt = runtime("sglang")

    args_dep, _ = serve_record(rt, tp=2, dp=2, ep=True)
    assert args_dep[args_dep.index("--tp-size") + 1] == "4"
    assert args_dep[args_dep.index("--dp-size") + 1] == "2"
    assert args_dep[args_dep.index("--ep-size") + 1] == "4"
    assert "--enable-dp-attention" in args_dep

    args_ep_only, _ = serve_record(rt, tp=4, dp=1, ep=True)
    assert args_ep_only[args_ep_only.index("--tp-size") + 1] == "4"
    assert args_ep_only[args_ep_only.index("--ep-size") + 1] == "4"
    assert "--dp-size" not in args_ep_only
    assert "--enable-dp-attention" not in args_ep_only

    args_dp_only, _ = serve_record(rt, tp=2, dp=2, ep=False)
    assert args_dp_only[args_dp_only.index("--tp-size") + 1] == "2"
    assert args_dp_only[args_dp_only.index("--dp-size") + 1] == "2"
    assert "--ep-size" not in args_dp_only
    assert "--enable-dp-attention" not in args_dp_only


@pytest.mark.parametrize(
    ("kwargs", "problem"),
    [
        ({"tp": 2, "dp": 2, "ep": True, "dwdp": True}, "dwdp"),
        ({"tp": 2, "dp": 1, "dcp": 2}, "dcp_size"),
    ],
)
def test_sglang_serve_rejects_unsupported_vllm_parallel_flags(runtime, kwargs, problem):
    with pytest.raises(ValueError, match=problem):
        serve_record(runtime("sglang"), **kwargs)


def test_sglang_attestation_verifies_dp_ep_server_info_and_records_contract(tmp_path, runtime):
    rt = runtime("sglang", max_sequences=128)
    args, transfer = serve_record(rt, tp=2, dp=2, ep=True)
    server = {
        "version": "1.0.0",
        "dtype": "bfloat16",
        "kv_cache_dtype": "auto",
        "attention_backend": "triton",
        "decode_attention_backend": None,
        "prefill_attention_backend": None,
        "page_size": 1,
        "disaggregation_transfer_backend": "mooncake",
        "speculative_algorithm": None,
        "max_running_requests": 128,
        "tp_size": 4,
        "dp_size": 2,
        "ep_size": 4,
        "enable_dp_attention": True,
        "dp_rank_count": 2,
    }
    log = "max_running_requests=64\nmax_running_requests=64\n"
    context = sglang_dp_context(tmp_path, args, transfer, server, log)

    evidence = sglang_launcher().attestation_evidence(context)

    assert evidence.contract["dp_size"] == 2
    assert evidence.contract["ep_size"] == 4
    assert evidence.sources["dp_size"].name == "server-info.json"
    assert evidence.sources["ep_size"].name == "server-info.json"
    assert evidence.launch["max_running_requests"] == 128
    assert evidence.launch["dp_size"] == 2


def test_sglang_server_fields_captures_parallel_fields_and_dp_rank_count():
    payload = {
        "version": "1.0.0",
        "dtype": "bfloat16",
        "kv_cache_dtype": "auto",
        "attention_backend": "triton",
        "decode_attention_backend": "flashinfer",
        "prefill_attention_backend": "trtllm_mha",
        "page_size": 64,
        "disaggregation_transfer_backend": "mooncake",
        "speculative_algorithm": None,
        "max_running_requests": 128,
        "tp_size": 4,
        "dp_size": 2,
        "ep_size": 4,
        "enable_dp_attention": True,
        "internal_states": [
            {"disaggregation_mode": "prefill"},
            {"disaggregation_mode": "prefill"},
        ],
    }
    transport = httpx.MockTransport(lambda _req: httpx.Response(200, json=payload))
    with httpx.Client(transport=transport) as client:
        fields = server_fields(client, "http://e0:8000", {"engine_version": "1.0.0"})

    assert fields["tp_size"] == 4
    assert fields["dp_size"] == 2
    assert fields["ep_size"] == 4
    assert fields["enable_dp_attention"] is True
    assert fields["dp_rank_count"] == 2


def test_sglang_attestation_rejects_dp_rank_or_ep_size_mismatch(tmp_path, runtime):
    rt = runtime("sglang", max_sequences=128)
    args, transfer = serve_record(rt, tp=2, dp=2, ep=True)
    base_server = {
        "version": "1.0.0",
        "dtype": "bfloat16",
        "kv_cache_dtype": "auto",
        "attention_backend": "triton",
        "decode_attention_backend": None,
        "prefill_attention_backend": None,
        "page_size": 1,
        "disaggregation_transfer_backend": "mooncake",
        "speculative_algorithm": None,
        "max_running_requests": 128,
        "tp_size": 4,
        "dp_size": 2,
        "ep_size": 4,
        "enable_dp_attention": True,
        "dp_rank_count": 2,
    }
    log = "max_running_requests=64\nmax_running_requests=64\n"

    bad_ep = sglang_dp_context(tmp_path / "ep", args, transfer, {**base_server, "ep_size": 2}, log)
    bad_ranks = sglang_dp_context(
        tmp_path / "ranks", args, transfer, {**base_server, "dp_rank_count": 1}, log
    )
    bad_dpa = sglang_dp_context(
        tmp_path / "dpa", args, transfer, {**base_server, "enable_dp_attention": False}, log
    )

    with pytest.raises(ValueError, match="expert-parallel"):
        sglang_launcher().attestation_evidence(bad_ep)
    with pytest.raises(ValueError, match="DP rank"):
        sglang_launcher().attestation_evidence(bad_ranks)
    with pytest.raises(ValueError, match="DP attention"):
        sglang_launcher().attestation_evidence(bad_dpa)


def test_sglang_request_cap_aggregates_per_dp_rank_startup_logs():
    args = ["--dp-size", "2", "--max-running-requests", "128"]
    full = "max_running_requests=64\nmax_running_requests=64\n"
    lower = "max_running_requests=48\nmax_running_requests=48\n"
    assert request_cap(args, full, chosen=True) == 128
    assert request_cap(args, lower, chosen=False) == 96
    with pytest.raises(ValueError, match="serves at most 96"):
        request_cap(args, lower, chosen=True)


def test_sglang_metrics_aggregates_kv_capacity_across_dp_ranks():
    metrics = load("sglang").metrics
    prom = (
        'sglang:max_total_num_tokens{dp_rank="0",tp_rank="0"} 32768\n'
        'sglang:max_total_num_tokens{dp_rank="1",tp_rank="0"} 32768\n'
    )

    assert metrics.kv_capacity(prom) == 65536


@pytest.mark.anyio
async def test_sglang_role_switch_requires_all_dp_ranks_to_agree():
    uniform_prefill = {
        "internal_states": [
            {"disaggregation_mode": "prefill", "decode_cuda_graph_memory_gb": 2.0},
            {"disaggregation_mode": "prefill", "decode_cuda_graph_memory_gb": 2.0},
        ]
    }
    split_roles = {
        "internal_states": [
            {"disaggregation_mode": "prefill"},
            {"disaggregation_mode": "decode"},
        ]
    }

    assert current_role(uniform_prefill) == "prefill"
    assert current_role(split_roles) is None

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/server_info":
            return httpx.Response(200, json=uniform_prefill)
        return httpx.Response(200, json={"success": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        switcher = SglangRoleSwitch()
        assert await switcher.role(client, "http://e0:8000") is Role.PREFILL
        changed = await switcher.change_role(
            client, "http://e0:8000", Role.DECODE, {"decode_cuda_graph_memory_gb": 2.0}
        )

    assert changed is True
    assert json.loads(seen[-1].content) == {
        "new_role": "decode",
        "decode_cuda_graph_memory_gb": 2.0,
    }


def test_mooncake_rendezvous_balances_bootstrap_rooms_across_dp_ranks():
    kv = MooncakeConnector()
    producer = {
        "bootstrap": {"bootstrap_host": "192.0.2.20", "bootstrap_port": 8998},
        "dp_size": 4,
    }

    rooms = [kv.rendezvous(producer)["bootstrap_room"] for _ in range(8)]

    assert [room % 4 for room in rooms] == [0, 1, 2, 3, 0, 1, 2, 3]
    assert len(set(rooms)) == 8
    assert all(0 <= room < (1 << 63) for room in rooms)
    for dp_size in (3, 256):
        scoped = MooncakeConnector()
        scoped_producer = {**producer, "dp_size": dp_size}
        drawn = [scoped.rendezvous(scoped_producer)["bootstrap_room"] for _ in range(dp_size * 2)]
        assert [room % dp_size for room in drawn] == [i % dp_size for i in range(dp_size * 2)]
        assert all(0 <= room < (1 << 63) for room in drawn)
    assert (
        kv.transfer_pair_problem(
            EngineShape(2, 64, data_parallel=2, expert_parallel=True),
            EngineShape(2, 64, data_parallel=2, expert_parallel=True),
        )
        is None
    )
