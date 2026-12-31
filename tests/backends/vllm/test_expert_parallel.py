"""Tests for vLLM data-parallel, expert-parallel, DWDP, and DCP launch, attestation, and handoff."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from narwhal.backends import load
from narwhal.backends.vllm import captures
from narwhal.backends.vllm.cache_capture_hook import merge_dp_cache_layout
from narwhal.backends.vllm.connector import NixlConnector
from narwhal.deployment.attestation_contract.document import AttestationContext, attested
from narwhal.deployment.provision.engine_launch import profiling_limits
from narwhal.engines.connector import EngineShape
from narwhal.engines.handoff import HandoffLegs

STARTUP_LOG = Path(__file__).parents[2] / "data" / "vllm-0.30.0-nixl-startup.log"
PLAN_HASH = "11" * 32
PROCESS = {"pid": 4242, "start_ticks": 7}
SERVE = {"model": "/model", "served_name": "m", "host": "0.0.0.0", "port": 8000}


def vllm_launcher() -> Any:
    """Return the vLLM engine launcher."""
    return load("vllm").engine_launcher()


def serve_record(
    runtime_record: dict[str, Any],
    *,
    tp: int = 2,
    dp: int = 1,
    ep: bool = False,
    dwdp: bool = False,
    dcp: int = 1,
    evict_peers: bool = False,
) -> tuple[list[str], dict[str, Any]]:
    """Build vLLM serving arguments for a parallel launch record."""
    launcher = vllm_launcher()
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
    return launcher.serve(record, **SERVE, kv_events=None, evict_peers=evict_peers)


def dp_ranks(tp: int, dp: int, *, kind: str = "FullAttentionSpec") -> list[dict[str, Any]]:
    """Build cache layout rank entries for `dp * tp` ranks."""
    entries: list[dict[str, Any]] = []
    for dp_rank in range(dp):
        for tp_rank in range(tp):
            entry: dict[str, Any] = {
                "rank": dp_rank * tp + tp_rank,
                "kv_cache_layout": "LBHNC",
                "layers": [{"kind": kind}],
            }
            if dp > 1:
                entry["dp_rank"] = dp_rank
            entries.append(entry)
    return entries


def vllm_dp_attempt(
    tmp_path: Path,
    args: list[str],
    connector: dict[str, Any],
    ranks: list[dict[str, Any]],
) -> AttestationContext:
    """Write vLLM attestation capture files for a multi-DP plan."""
    run = tmp_path / "run"
    attempt = tmp_path / "attempt"
    run.mkdir(parents=True, exist_ok=True)
    attempt.mkdir(parents=True, exist_ok=True)
    bound = {"plan_sha256": PLAN_HASH, "image": "engine:1"}
    process = {"plan_sha256": PLAN_HASH, "process": PROCESS}
    (run / "cache-layout.json").write_text(
        json.dumps(
            {
                **bound,
                "model_config_sha256": "m",
                "launch_config_sha256": "l",
                "ranks": ranks,
            }
        )
    )
    (run / "native-start.json").write_text(json.dumps({"process_start_time_seconds": 1700000000.0}))
    (attempt / "cache-registration.json").write_text(
        json.dumps({**bound, "kv_cache_layout": "LBHNC", "cross_layers_blocks": False})
    )
    (attempt / "nixl-connector-version.json").write_text(
        json.dumps({**process, "nixl_connector_version": 2})
    )
    (attempt / "transfer-mode.json").write_text(
        json.dumps(
            {
                **process,
                "transfer_mode": "pull",
                "configured_connector": connector["kv_connector"],
                "kv_role": connector["kv_role"],
                "resolved_connector": "v.NixlPullConnector",
            }
        )
    )
    (attempt / "handshake-policy.json").write_text(
        json.dumps({**bound, "enforce_handshake_compat": True, "connector_config": connector})
    )
    (attempt / "version.json").write_text(json.dumps({"version": "0.30.0"}))
    (attempt / "metrics.txt").write_text("process_start_time_seconds 1700000000.0\n")
    shutil.copy(STARTUP_LOG, attempt / "startup.log")
    plan = {
        "backend": "native",
        "image": "engine:1",
        "model_config_sha256": "m",
        "launch_sha256": "l",
        "connector": connector,
        "args": args,
    }
    checked = {"ucx_version": "1.22.0", "peer_release": True}
    return AttestationContext(run, attempt, plan, checked, PLAN_HASH, PROCESS, {})


def test_vllm_tp_only_launch_flags_stay_unchanged(runtime):
    rt = runtime("vllm")
    args_plain, _ = vllm_launcher().serve(
        {"runtime": rt, "tensor_parallel_size": 2}, **SERVE, kv_events=None, evict_peers=False
    )
    args_defaults, _ = serve_record(rt, tp=2, dp=1, ep=False, dwdp=False, dcp=1)

    assert args_defaults == args_plain
    for flag in (
        "--data-parallel-size",
        "--data-parallel-rpc-port",
        "--enable-expert-parallel",
        "--enable-dwdp",
        "--decode-context-parallel-size",
    ):
        assert flag not in args_defaults


def test_vllm_serve_emits_dp_ep_dwdp_and_dcp_flags_and_preserves_peer_release(runtime):
    args, connector = serve_record(
        runtime("vllm"), tp=2, dp=4, ep=True, dwdp=True, dcp=2, evict_peers=True
    )

    assert args[args.index("--tensor-parallel-size") + 1] == "2"
    assert args[args.index("--data-parallel-size") + 1] == "4"
    assert args[args.index("--data-parallel-rpc-port") + 1] == "29551"
    assert "--enable-expert-parallel" in args
    assert "--enable-dwdp" in args
    assert args[args.index("--decode-context-parallel-size") + 1] == "2"
    assert connector["kv_connector_extra_config"]["engine_ttl"] == 60


def test_vllm_colocated_multi_dp_engines_emit_distinct_rpc_ports_and_respect_override(runtime):
    launcher = vllm_launcher()
    rt = runtime("vllm")
    args_1, _ = launcher.serve(
        {
            "role": "engine-1",
            "runtime": rt,
            "tensor_parallel_size": 1,
            "data_parallel_size": 4,
            "expert_parallel": True,
        },
        model="/model",
        served_name="m",
        host="0.0.0.0",
        port=8001,
        kv_events=None,
        evict_peers=False,
    )
    args_2, _ = launcher.serve(
        {
            "role": "engine-2",
            "runtime": rt,
            "tensor_parallel_size": 1,
            "data_parallel_size": 4,
            "expert_parallel": True,
        },
        model="/model",
        served_name="m",
        host="0.0.0.0",
        port=8002,
        kv_events=None,
        evict_peers=False,
    )
    rpc_1 = args_1[args_1.index("--data-parallel-rpc-port") + 1]
    rpc_2 = args_2[args_2.index("--data-parallel-rpc-port") + 1]
    assert rpc_1 == "29551"
    assert rpc_2 == "29552"
    assert "--data-parallel-rpc-port" in launcher.launch_varying_flags

    pinned = runtime("vllm", extra_args=["--data-parallel-rpc-port", "30123"])
    launcher.validate_runtime(pinned)
    args_pinned, _ = launcher.serve(
        {"role": "engine-1", "runtime": pinned, "tensor_parallel_size": 1, "data_parallel_size": 4},
        model="/model",
        served_name="m",
        host="0.0.0.0",
        port=8001,
        kv_events=None,
        evict_peers=False,
    )
    assert args_pinned.count("--data-parallel-rpc-port") == 1
    assert args_pinned[args_pinned.index("--data-parallel-rpc-port") + 1] == "30123"

    with pytest.raises(ValueError, match="--data-parallel-rpc-port"):
        launcher.validate_runtime(runtime("vllm", extra_args=["--data-parallel-rpc-port", "70000"]))


@pytest.mark.parametrize(
    ("kwargs", "problem"),
    [
        ({"tp": 2, "dp": 2, "ep": False, "dwdp": True}, "dwdp requires expert_parallel"),
        ({"tp": 2, "dp": 2, "dcp": 3}, "dcp_size"),
    ],
)
def test_vllm_serve_rejects_invalid_parallel_combinations(runtime, kwargs, problem):
    with pytest.raises(ValueError, match=problem):
        serve_record(runtime("vllm"), **kwargs)


def test_vllm_attestation_verifies_all_dp_by_tp_ranks_and_records_contract_fields(
    tmp_path, runtime
):
    args, connector = serve_record(runtime("vllm"), tp=2, dp=2, ep=True, dwdp=True)
    context = vllm_dp_attempt(tmp_path, args, connector, dp_ranks(tp=2, dp=2))

    evidence = vllm_launcher().attestation_evidence(context)

    assert evidence.contract["dp_size"] == 2
    assert evidence.contract["ep_size"] == 4
    assert evidence.contract["dwdp"] is True
    assert evidence.sources["dp_size"].name == "launch.json"
    assert evidence.sources["ep_size"].name == "launch.json"
    assert evidence.sources["dwdp"].name == "launch.json"


def test_vllm_attestation_rejects_missing_or_mismatched_dp_ranks(tmp_path, runtime):
    args, connector = serve_record(runtime("vllm"), tp=2, dp=2, ep=True)
    only_tp = vllm_dp_attempt(tmp_path / "a", args, connector, dp_ranks(tp=2, dp=1))
    bad_dp_rank = dp_ranks(tp=2, dp=2)
    bad_dp_rank[2]["dp_rank"] = 0
    skewed = vllm_dp_attempt(tmp_path / "b", args, connector, bad_dp_rank)

    with pytest.raises(ValueError, match=r"4 parallel ranks"):
        vllm_launcher().attestation_evidence(only_tp)
    with pytest.raises(ValueError, match=r"dp_rank"):
        vllm_launcher().attestation_evidence(skewed)


def test_vllm_live_layout_check_verifies_all_dp_by_tp_ranks(runtime, launch_dir):
    args, connector = serve_record(runtime("vllm"), tp=2, dp=2, ep=True)
    plan_input = {
        "image": "engine:1",
        "expected_packages": {"vllm": "0.30.0"},
        "revision": "r1",
        "model_config_sha256": "m",
        "launcher_sha256": "la",
        "cache_capture_sha256": "c",
        "name": "engine-1",
        "launch_sha256": "l",
        "connector": connector,
        "args": args,
    }
    run, plan = launch_dir(plan_input)
    plan_sha = json.loads((run / "checked.json").read_text())["plan_sha256"]
    base = {
        "image": "engine:1",
        "expected_packages": {"vllm": "0.30.0"},
        "revision": "r1",
        "model_config_sha256": "m",
        "launch_config_sha256": "l",
        "plan_sha256": plan_sha,
        "launcher_sha256": "la",
        "cache_capture_sha256": "c",
    }

    captures.require_live_layout({**base, "ranks": dp_ranks(tp=2, dp=2)}, run, plan)
    with pytest.raises(ValueError, match=r"4 parallel ranks"):
        captures.require_live_layout({**base, "ranks": dp_ranks(tp=2, dp=1)}, run, plan)


def test_cache_capture_hook_merges_dp_rank_shards_atomically(tmp_path):
    output = tmp_path / "cache-layout.json"
    header = {
        "schema_version": 1,
        "sizing": "runtime_padded_page_upper_bound",
        "image": "engine:1",
        "expected_packages": {"vllm": "0.30.0"},
        "revision": "r1",
        "model_config_sha256": "m",
        "launch_config_sha256": "l",
        "plan_sha256": PLAN_HASH,
        "launcher_sha256": "la",
        "cache_capture_sha256": "c",
    }
    shard0 = dp_ranks(tp=2, dp=2)[:2]
    shard1 = dp_ranks(tp=2, dp=2)[2:]

    assert merge_dp_cache_layout(output, header, dp_size=2, dp_rank=0, local_ranks=shard0) is False
    assert not output.exists()
    assert merge_dp_cache_layout(output, header, dp_size=2, dp_rank=1, local_ranks=shard1) is True
    assert output.exists()
    merged = json.loads(output.read_text())
    assert [r["rank"] for r in merged["ranks"]] == [0, 1, 2, 3]
    assert [r["dp_rank"] for r in merged["ranks"]] == [0, 0, 1, 1]


def test_vllm_metrics_aggregates_kv_capacity_across_dp_engines():
    metrics = load("vllm").metrics
    prom = (
        'vllm:cache_config_info{block_size="128",engine="0",kv_cache_size_tokens="65536"} 1\n'
        'vllm:cache_config_info{block_size="128",engine="0",kv_cache_size_tokens="32768"} 1\n'
        'vllm:cache_config_info{block_size="128",engine="1",kv_cache_size_tokens="65536"} 1\n'
        'vllm:cache_config_info{block_size="128",engine="1",kv_cache_size_tokens="32768"} 1\n'
    )

    assert metrics.kv_capacity(prom) == 65536


def test_vllm_identity_and_profiling_limits_scale_sequences_by_dp_size(runtime):
    rt = runtime("vllm", max_sequences=64)
    args, _ = serve_record(rt, tp=2, dp=4, ep=True)
    identity = load("vllm").identity

    assert identity.data_parallel_size({"launch": {"args": args}}) == 4
    assert identity.sequence_limit({"launch": {"args": args}}) == 256

    launches = {
        "engine-1": {"runtime": rt, "tensor_parallel_size": 2, "data_parallel_size": 4},
        "engine-2": {"runtime": rt, "tensor_parallel_size": 2, "data_parallel_size": 1},
    }
    fleet = {"engines": [{"iid": "n1"}, {"iid": "n2"}]}
    assert profiling_limits(launches, fleet)["engines"] == {"n1": 256, "n2": 64}


def test_nixl_handoff_preserves_dp_rank_routing_across_role_switches():
    kv = NixlConnector()
    prefill_reply = {
        "choices": [
            {
                "kv_transfer_params": {
                    "remote_engine_id": "engine-a-dp1",
                    "remote_host": "192.0.2.10",
                    "remote_port": 5601,
                    "remote_dp_rank": 1,
                    "remote_block_ids": [10, 11, 12],
                }
            }
        ]
    }
    prefilled = kv.prefill_result(
        prefill_reply, url="http://192.0.2.10:8000", endpoint="/v1/completions", request_id="req-1"
    )
    decode_body = kv.decode_body(
        {"prompt": "hi", "max_tokens": 16},
        result=prefilled,
        url="http://192.0.2.11:8000",
        endpoint="/v1/completions",
    )

    assert decode_body["kv_transfer_params"]["remote_port"] == 5601
    assert decode_body["kv_transfer_params"]["remote_dp_rank"] == 1
    assert decode_body["kv_transfer_params"]["remote_engine_id"] == "engine-a-dp1"

    flipped_reply = {
        "kv_transfer_params": {
            "remote_engine_id": "engine-b-dp0",
            "remote_host": "192.0.2.11",
            "remote_port": 5600,
            "remote_dp_rank": 0,
            "remote_block_ids": [[1, 2], [3, 4]],
        }
    }
    flipped = kv.prefill_result(
        flipped_reply, url="http://192.0.2.11:8000", endpoint="/v1/completions", request_id="req-2"
    )
    flipped_decode = kv.decode_body(
        {"prompt": "hi", "max_tokens": 16},
        result=flipped,
        url="http://192.0.2.10:8000",
        endpoint="/v1/completions",
    )
    assert flipped_decode["kv_transfer_params"]["remote_engine_id"] == "engine-b-dp0"
    assert flipped_decode["kv_transfer_params"]["remote_dp_rank"] == 0
    assert (
        kv.transfer_pair_problem(
            EngineShape(2, 128, data_parallel=2, expert_parallel=True),
            EngineShape(2, 128, data_parallel=2, expert_parallel=True),
        )
        is None
    )
    assert HandoffLegs(kv).kv is kv
    assert callable(attested)
