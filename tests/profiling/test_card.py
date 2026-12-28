"""Tests for profile card export, sample-refit verification, redaction, and CLI modes."""

from __future__ import annotations

import copy
import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from narwhal import backends
from narwhal.contracts import PROFILE_CARD, SIMULATION_REPORT, ContractVersionError, manifest
from narwhal.engines.metrics import EngineMetrics
from narwhal.profiling.card import (
    CardEnvironment,
    CardHandoff,
    ProfileCard,
    export_profile_card,
    load_profile_card,
    verify_profile_card,
)
from narwhal.profiling.fitting import (
    decode_cross_validation_mape,
    decode_mape,
    fit_decode_plane,
    fit_prefill_queue,
    fit_prefill_samples,
)
from narwhal.profiling.model import Profile, nominal_profile
from narwhal.profiling.probe.cli import main
from narwhal.profiling.probe.instance import covered_decode_requests, prefill_fields
from narwhal.profiling.probe.warm import apply_cached_fit
from narwhal.profiling.store import METHOD_VERSION, ProfileStore

from .conftest import COMPLETE_CONTRACT, NOMINAL, colocated

SWEEP_ARGS = [
    "--prefill-lens",
    "100,400,1600",
    "--decode-input-lens",
    "50,200",
    "--decode-concurrency",
    "1,2",
    "--decode-tokens",
    "8",
    "--decode-repeats",
    "1",
    "--cached-prefix-lens",
    "200,400,800",
    "--cached-suffix-lens",
    "50,150",
]


@pytest.fixture(autouse=True)
def no_tool_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    """Environment without a tool metrics URL."""
    monkeypatch.delenv("NARWHAL_TOOL_METRICS_URL", raising=False)


class NoCacheCounterMetrics(EngineMetrics):
    """Metrics reader without a prefix-cache hit counter."""

    kv_capacity_series = None
    block_tokens_series = None
    prefix_hits_series = None


@pytest.fixture
def profiled_fleet(
    tmp_path: Path, fleet_file: Any, timed_engines: Any, routed: Any
) -> tuple[Path, Path]:
    """Fleet config and measured profile store with cold, queue, warm, decode, and share samples."""
    routed(timed_engines.transport)
    for iid in ("e0", "e1"):
        engine = timed_engines[iid]
        engine.version = "1.0.0"
        engine.kv_capacity = 100_000
        engine.block_size = 64
        engine.prefix_cache = True
        timed_engines.attest(
            iid,
            {
                "args": [
                    "--model",
                    "/srv/private-weights/qwen-model",
                    "--tensor-parallel-size",
                    "1",
                    "--dtype",
                    "bfloat16",
                    "--kv-cache-dtype",
                    "auto",
                    "--block-size",
                    "64",
                    "--max-num-seqs",
                    "32",
                ]
            },
        )
    fleet = fleet_file(
        model="Qwen/Qwen4-35B-A3B-FP8",
        hardware={
            "accelerator": "NVIDIA B200",
            "accelerators_per_engine": 1,
            "tensor_parallel": 1,
        },
        engine_contract=COMPLETE_CONTRACT.fields(),
        serving={"prefill_on_decode": True},
    )
    document = json.loads(fleet.read_text())
    for engine_row in document["engines"]:
        iid = engine_row["iid"]
        engine_row["attestation_url"] = f"http://{iid}:8000/v1/attestation"
    fleet.write_text(json.dumps(document))
    assert main(["--fleet", str(fleet), "--only", "e0", *SWEEP_ARGS]) == 0

    samples_path = tmp_path / "profiles.samples.json"
    sidecar = json.loads(samples_path.read_text())
    sidecar["prefill_refit_source"] = "/srv/private-runs/earlier.samples.json"
    row = sidecar["engines"]["e0"]
    row["limits_path"] = "/srv/private-runs/profiling-limits.json"
    row["peer"] = "e1"
    row["rejected_measurements"] = ["e0 decode_fit_mape 0.0600 on http://192.0.2.10:8000"]
    row["copied_from"] = {
        "iid": "e9",
        "profiles": "../private/profiles.json",
        "profiles_sha256": "0" * 64,
        "kv_capacity_tokens": 100_000,
    }
    samples_path.write_text(json.dumps(sidecar))
    return fleet, tmp_path / "profiles.json"


def make_synthetic_card(
    *,
    gpu_model: str = "NVIDIA B200",
    tp_size: int = 1,
    ttft_a_true: float = 1e-8,
    ttft_b_true: float = 3e-5,
    ttft_c_true: float = 0.015,
    tpot_slope_true: float = 1e-8,
    tpot_req_true: float = 1e-4,
    tpot_int_true: float = 0.008,
    split_step_s: float = 0.0,
    block_tokens: int | None = 64,
    include_cached: bool = True,
) -> dict[str, Any]:
    """Self-consistent profile card document built from exact synthetic samples."""
    lengths = [256, 300, 512, 700, 1024, 1300, 2048]
    prefill_raw = []
    for length in lengths:
        extra = (
            split_step_s
            if block_tokens and length > block_tokens and length % block_tokens
            else 0.0
        )
        elapsed = ttft_a_true * length * length + ttft_b_true * length + ttft_c_true + extra
        prefill_raw.extend([[float(length), elapsed] for _ in range(3)])
    prefill_fit, _, _ = fit_prefill_samples([(x, y) for x, y in prefill_raw], block_tokens)

    decode_raw = []
    for reqs in (1.0, 4.0, 16.0):
        for kv in (512.0, 4096.0):
            batch_kv = reqs * kv
            gap = tpot_slope_true * batch_kv + tpot_req_true * reqs + tpot_int_true
            decode_raw.append([reqs, batch_kv, gap])
    decode_tuples = [(r, k, g) for r, k, g in decode_raw]
    slope, req_slope, intercept = fit_decode_plane(decode_tuples)
    fit_err = decode_mape(decode_tuples, (slope, req_slope, intercept))
    cv_err = decode_cross_validation_mape(decode_tuples)
    assert cv_err is not None

    profile = Profile(
        iid="card",
        **prefill_fields(prefill_fit, block_tokens),
        tpot_slope=slope,
        tpot_request_slope=req_slope,
        tpot_intercept=intercept,
        kv_capacity_tokens=131_072,
        decode_min_requests=1,
        decode_max_requests=int(covered_decode_requests(decode_tuples)),
        decode_min_kv_tokens=512,
        decode_max_kv_tokens=65_536,
        decode_fit_mape=fit_err,
        decode_cv_mape=cv_err,
        prefill_min_tokens=min(lengths),
        prefill_max_tokens=max(lengths),
        decode_min_output_tokens=1,
        decode_max_output_tokens=64,
    )

    queue_raw = []
    for length in (256.0, 1024.0):
        alone = profile.prefill_time(int(length))
        total = alone + 15.0 * (max(0.0, alone - profile.ttft_c) + 0.002 + 1e-6 * length)
        queue_raw.append([16.0, length, total])
    qb, qc = fit_prefill_queue(
        [(c, n, s) for c, n, s in queue_raw], profile.prefill_time, profile.ttft_c
    )
    profile = dataclasses.replace(profile, ttft_queue_b=qb, ttft_queue_c=qc)

    cached_raw: list[dict[str, Any]] = []
    if include_cached:
        for prefix in (512, 1024, 2048):
            for suffix in (128, 384):
                extra = (
                    split_step_s
                    if block_tokens and suffix > block_tokens and suffix % block_tokens
                    else 0.0
                )
                warm_s = (
                    1e-9 * (2 * prefix * suffix + suffix * suffix)
                    + ttft_b_true * suffix
                    + 1e-7 * prefix
                    + 0.005
                    + extra
                )
                cold_s = profile.prefill_time(prefix + suffix)
                cached_raw.append(
                    {
                        "target_prefix": prefix,
                        "target_suffix": suffix,
                        "state": "warm",
                        "prefix_tokens": prefix,
                        "suffix_tokens": suffix,
                        "seconds": warm_s,
                    }
                )
                cached_raw.append(
                    {
                        "target_prefix": prefix,
                        "target_suffix": suffix,
                        "state": "cold",
                        "prefix_tokens": 0,
                        "suffix_tokens": prefix + suffix,
                        "seconds": cold_s,
                    }
                )
        profile, _ = apply_cached_fit(profile, cached_raw)

    env = CardEnvironment(
        gpu_model=gpu_model,
        gpu_memory_gib=180.0,
        tp_size=tp_size,
        backend="vllm",
        backend_version="0.34.0",
        connector="nixl",
        model="Qwen/Qwen4-35B-A3B-FP8",
        dtype="bfloat16",
        kv_cache_dtype="auto",
        max_num_seqs=64,
        block_size=block_tokens or 64,
        attention_backend="FLASHINFER",
        graph_mode="cuda_graph",
        driver_version="580.159.03",
        kv_bytes_per_token=65_536,
    )
    samples: dict[str, Any] = {
        "max_model_len": 32768,
        "prefill_block_tokens": block_tokens,
        "prefill": prefill_raw,
        "prefill_queue": queue_raw,
        "decode": decode_raw,
    }
    if cached_raw:
        samples["cached_prefill"] = cached_raw
    card = ProfileCard(
        environment=env,
        profile=profile,
        samples=samples,
        handoff=CardHandoff(
            transport="nvlink", fixed_s=0.012, per_token_s=1.5e-6, bytes_per_s=4.3e10
        ),
    )
    return card.to_document()


def test_contracts_register_profile_card_and_simulation_report():
    contracts = manifest()["contracts"]
    assert contracts[PROFILE_CARD] == {
        "schema": "narwhal.profile-card",
        "write": 1,
        "read": [1],
    }
    assert contracts[SIMULATION_REPORT] == {
        "schema": "narwhal.simulation-report",
        "write": 1,
        "read": [1],
    }


def test_export_and_verify_round_trip_strips_private_sidecar_fields(
    profiled_fleet: tuple[Path, Path], tmp_path: Path
):
    fleet_path, profiles_path = profiled_fleet
    card_path = tmp_path / "exported.card.json"

    exported = export_profile_card(
        profiles_path,
        card_path,
        fleet=fleet_path,
        driver_version="580.159.03",
    )
    raw_text = card_path.read_text()
    document = json.loads(raw_text)

    assert document["schema"] == "narwhal.profile-card"
    assert document["schema_version"] == 1
    assert document["method_version"] == METHOD_VERSION
    assert exported.profile.iid == "card"
    assert exported.profile.generation_digest is None
    assert exported.profile.nominal is False
    assert exported.profile.colocated_group is None
    assert exported.profile.ttft_queue_b is not None
    assert exported.profile.ttft_queue_c is not None
    assert exported.profile.cached_ttft_a is not None
    assert exported.profile.decode_prefill_slowdown is not None
    assert exported.environment.gpu_model == "NVIDIA B200"
    assert exported.environment.gpu_memory_gib == 180.0
    assert exported.environment.tp_size == 1
    assert exported.environment.backend == "vllm"
    assert exported.environment.connector == "nixl"
    assert exported.environment.model == "Qwen/Qwen4-35B-A3B-FP8"
    assert exported.environment.max_num_seqs == 32
    assert exported.environment.block_size == 64
    assert exported.environment.driver_version == "580.159.03"
    assert exported.environment.kv_bytes_per_token == 131_072

    for forbidden in (
        "generation_evidence",
        "limits_path",
        "copied_from",
        "prefill_refit_source",
        "rejected_measurements",
        "decode_intervals",
        "private-weights",
        "private-runs",
        "192.0.2.10",
        "http://",
    ):
        assert forbidden not in raw_text
    assert "peer" not in document["samples"]

    verified = verify_profile_card(card_path)
    loaded = load_profile_card(card_path)
    assert verified == exported
    assert loaded == exported


def test_export_extracts_discover_driver_and_calibration_handoff_from_stage_layout(
    profiled_fleet: tuple[Path, Path], tmp_path: Path
):
    fleet_path, profiles_path = profiled_fleet
    stages = tmp_path / "run" / "stages"
    profile_host = stages / "profile" / "attempt-1" / "host"
    discover_dir = stages / "discover" / "attempt-1" / "discovery"
    calibrate_host = stages / "calibrate" / "attempt-1" / "host"
    for directory in (profile_host, discover_dir, calibrate_host):
        directory.mkdir(parents=True)

    (profile_host / "fleet.json").write_text(fleet_path.read_text())
    (profile_host / "profiles.json").write_text(profiles_path.read_text())
    (profile_host / "profiles.samples.json").write_text(
        profiles_path.with_suffix(".samples.json").read_text()
    )
    (discover_dir / "engine-1-checkpoint.json").write_text(json.dumps({"stage": "complete"}))
    (discover_dir / "engine-1-inputs.json").write_text(json.dumps({"engine": "engine-1"}))
    (discover_dir / "engine-1.json").write_text(
        json.dumps(
            {
                "drivers": {"gpu_driver": "570.124.06", "compute_driver": "cuda 12.8"},
                "gpus": [{"id": "0", "name": "NVIDIA B200"}],
            }
        )
    )
    (calibrate_host / "first-token-calibration.json").write_text(
        json.dumps(
            {
                "schema": "narwhal.first-token-calibration",
                "schema_version": 1,
                "status": "complete",
                "input_tokens": [256, 4096],
                "attempts": [
                    {
                        "producer": "e0",
                        "consumer": "e1",
                        "target_input_tokens": 256,
                        "actual_input_tokens": 256,
                        "first_token_seconds": 0.020,
                        "prefill_seconds": 0.025,
                        "status": "completed",
                    },
                    {
                        "producer": "e0",
                        "consumer": "e1",
                        "target_input_tokens": 4096,
                        "actual_input_tokens": 4096,
                        "first_token_seconds": 0.028,
                        "prefill_seconds": 0.190,
                        "status": "completed",
                    },
                ],
            }
        )
    )

    card = export_profile_card(
        profile_host / "profiles.json",
        tmp_path / "stage.card.json",
        fleet=profile_host / "fleet.json",
    )
    assert card.environment.driver_version == "570.124.06"
    assert card.handoff is not None
    assert card.handoff.fixed_s == pytest.approx(0.0194666667, rel=1e-4)
    assert card.handoff.per_token_s == pytest.approx(0.008 / 3840.0, rel=1e-4)
    assert card.handoff.calibrated_max_tokens == 4096


def test_verify_supports_split_step_prefill_and_rejects_split_tampering():
    document = make_synthetic_card(split_step_s=0.012, block_tokens=64)
    card = verify_profile_card(document)
    assert card.profile.ttft_split == pytest.approx(0.012, rel=1e-6)
    assert card.profile.ttft_block_tokens == 64

    tampered = copy.deepcopy(document)
    tampered["profile"]["ttft_split"] += 1e-5
    with pytest.raises(ValueError, match="ttft_split"):
        verify_profile_card(tampered)


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("model", "https://example.com/Qwen/Qwen4-35B", "URL"),
        ("driver_version", "http://example.com:8000", "URL"),
        ("driver_version", "192.0.2.10", "IP"),
        ("model", "127.0.0.1", "IP"),
        ("driver_version", "2001:db8::1", "IP"),
        ("driver_version", "[::1]", "IP"),
        ("model", "/opt/models/Qwen4-35B", "path"),
        ("model", "../models/Qwen4-35B", "path"),
        ("model", "~/models/Qwen4-35B", "path"),
        ("model", r"C:\models\Qwen4-35B", "path"),
        ("model", "org/team/Qwen4-35B", "path"),
        ("model", "runs/profiles.json", "path"),
        ("driver_version", "cuda/13.0", "path"),
        ("gpu_model", "GPU-00000000-0000-0000-0000-000000000000", "UUID"),
        ("driver_version", "Bearer secret-token-value", "credential"),
        ("driver_version", "api_key=supersecretvalue", "credential"),
    ],
)
def test_verify_and_export_reject_leaked_identifiers(field: str, value: str, reason: str):
    document = make_synthetic_card()
    document["environment"][field] = value
    with pytest.raises(ValueError, match=reason):
        verify_profile_card(document)


@pytest.mark.parametrize(
    "coefficient",
    [
        "ttft_a",
        "ttft_b",
        "ttft_c",
        "ttft_queue_b",
        "ttft_queue_c",
        "cached_ttft_a",
        "cached_ttft_b",
        "cached_ttft_c",
        "cached_ttft_d",
        "cached_cv_mape",
        "tpot_slope",
        "tpot_request_slope",
        "tpot_intercept",
        "decode_fit_mape",
        "decode_cv_mape",
    ],
)
def test_verify_rejects_tampered_coefficients_beyond_1e9(coefficient: str):
    document = make_synthetic_card()
    document["profile"][coefficient] += 1e-6
    with pytest.raises(ValueError, match=coefficient):
        verify_profile_card(document)


def test_verify_rejects_tampered_prefill_share_slowdown(profiled_fleet: tuple[Path, Path]):
    fleet_path, profiles_path = profiled_fleet
    card = export_profile_card(profiles_path, fleet=fleet_path)
    document = card.to_document()
    document["profile"]["decode_prefill_slowdown"] += 1e-6
    with pytest.raises(ValueError, match="decode_prefill_slowdown"):
        verify_profile_card(document)


def test_verify_requires_burst_queue_terms_on_every_card():
    document = make_synthetic_card()
    document["profile"].pop("ttft_queue_b", None)
    document["profile"].pop("ttft_queue_c", None)
    with pytest.raises(ValueError, match="ttft_queue"):
        verify_profile_card(document)


def test_verify_requires_cached_prefill_on_cache_counter_backends_and_allows_without_counter(
    monkeypatch: pytest.MonkeyPatch,
):
    document = make_synthetic_card(include_cached=False)
    with pytest.raises(ValueError, match="cached_ttft"):
        verify_profile_card(document)

    original_load = backends.load
    no_counter_vllm = dataclasses.replace(original_load("vllm"), metrics=NoCacheCounterMetrics())
    monkeypatch.setattr(
        "narwhal.profiling.card.load_backend",
        lambda name: no_counter_vllm if name == "vllm" else original_load(name),
    )
    verified = verify_profile_card(document)
    assert verified.profile.cached_ttft_a is None


def test_export_and_verify_reject_nominal_colocated_and_bound_digest_profiles(tmp_path: Path):
    nom_store = ProfileStore(tmp_path / "nom.json", load=False)
    nom = nominal_profile("e0", **NOMINAL)
    nom_store.put(nom)
    (tmp_path / "nom.samples.json").write_text(
        json.dumps({"method_version": 3, "engines": {"e0": {"profile": dataclasses.asdict(nom)}}})
    )
    with pytest.raises(ValueError, match="nominal"):
        export_profile_card(tmp_path / "nom.json", gpu_model="NVIDIA B200", kv_bytes_per_token=4096)

    col_store = ProfileStore(tmp_path / "col.json", load=False)
    col_row = Profile(**colocated("e0", "g0", 1, 1, "decode"))
    col_store.put(col_row)
    (tmp_path / "col.samples.json").write_text(
        json.dumps(
            {"method_version": 3, "engines": {"e0": {"profile": dataclasses.asdict(col_row)}}}
        )
    )
    with pytest.raises(ValueError, match="colocated"):
        export_profile_card(tmp_path / "col.json", gpu_model="NVIDIA B200", kv_bytes_per_token=4096)

    bad_iid = make_synthetic_card()
    bad_iid["profile"]["iid"] = "e0"
    with pytest.raises(ValueError, match="iid"):
        verify_profile_card(bad_iid)

    bad_digest = make_synthetic_card()
    bad_digest["profile"]["generation_digest"] = "sha256:" + "a" * 64
    with pytest.raises(ValueError, match="generation_digest"):
        verify_profile_card(bad_digest)


@pytest.mark.parametrize(
    "gpu_model",
    [
        "NVIDIA B200",
        "NVIDIA H200",
        "NVIDIA H100 80GB HBM3",
        "NVIDIA A100-SXM4-80GB",
        "NVIDIA L40S",
        "AMD Instinct MI300X",
    ],
)
def test_verify_rejects_impossibly_fast_fabricated_samples_below_gpu_roofline(gpu_model: str):
    valid = make_synthetic_card(gpu_model=gpu_model)
    assert verify_profile_card(valid).environment.gpu_model == gpu_model

    fast_decode = make_synthetic_card(
        gpu_model=gpu_model, tpot_int_true=1e-6, tpot_slope_true=1e-12
    )
    with pytest.raises(ValueError, match="roofline"):
        verify_profile_card(fast_decode)

    fast_prefill = make_synthetic_card(gpu_model=gpu_model, ttft_a_true=0.0, ttft_b_true=1e-9)
    with pytest.raises(ValueError, match="roofline"):
        verify_profile_card(fast_prefill)


def test_profile_store_rejects_profile_card_files(
    profiled_fleet: tuple[Path, Path], tmp_path: Path
):
    fleet_path, profiles_path = profiled_fleet
    card_path = tmp_path / "b200.card.json"
    export_profile_card(profiles_path, card_path, fleet=fleet_path)

    with pytest.raises(ContractVersionError, match=r"narwhal\.profile-card"):
        ProfileStore(card_path)


def test_cli_export_and_standalone_verify_support_text_and_json(
    profiled_fleet: tuple[Path, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    fleet_path, _ = profiled_fleet
    text_card = tmp_path / "cli-text.card.json"

    assert main(["--fleet", str(fleet_path), "--export-card", str(text_card)]) == 0
    assert f"exported profile card to {text_card}" in capsys.readouterr().out

    assert main(["--verify-card", str(text_card)]) == 0
    assert f"verified profile card {text_card}" in capsys.readouterr().out

    json_card = tmp_path / "cli-json.card.json"
    assert (
        main(
            [
                "--fleet",
                str(fleet_path),
                "--export-card",
                str(json_card),
                "--driver-version",
                "580.159.03",
                "--format",
                "json",
            ]
        )
        == 0
    )
    exported_result = json.loads(capsys.readouterr().out)
    assert (exported_result["operation"], exported_result["status"]) == ("export-card", "success")
    assert exported_result["data"]["gpu_model"] == "NVIDIA B200"
    assert exported_result["artifacts"] == [
        {"kind": "profile_card", "path": str(json_card), "state": "created"}
    ]

    assert main(["--verify-card", str(json_card), "--format", "json"]) == 0
    verified_result = json.loads(capsys.readouterr().out)
    assert (verified_result["operation"], verified_result["status"]) == ("verify-card", "success")
    assert verified_result["data"]["backend"] == "vllm"

    tampered = json.loads(json_card.read_text())
    tampered["profile"]["tpot_intercept"] += 0.001
    tampered_path = tmp_path / "tampered.card.json"
    tampered_path.write_text(json.dumps(tampered))

    assert main(["--verify-card", str(tampered_path)]) == 2
    assert "tpot_intercept" in capsys.readouterr().err

    assert main(["--verify-card", str(tampered_path), "--format", "json"]) == 2
    failed_result = json.loads(capsys.readouterr().out)
    assert failed_result["status"] == "invalid_input"
    assert "tpot_intercept" in failed_result["errors"][0]["message"]


def test_cli_export_succeeds_offline_with_unset_endpoint_env_vars(
    profiled_fleet: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fleet_path, _ = profiled_fleet
    raw_fleet = json.loads(fleet_path.read_text())
    for index, engine_row in enumerate(raw_fleet["engines"], start=1):
        url_var = f"NARWHAL_OFFLINE_NODE_{index}_URL"
        att_var = f"NARWHAL_OFFLINE_NODE_{index}_ATTESTATION_URL"
        monkeypatch.delenv(url_var, raising=False)
        monkeypatch.delenv(att_var, raising=False)
        engine_row["url"] = f"${{{url_var}}}"
        engine_row["attestation_url"] = f"${{{att_var}}}"
    offline_fleet = tmp_path / "offline-fleet.json"
    offline_fleet.write_text(json.dumps(raw_fleet))

    offline_card = tmp_path / "offline.card.json"
    assert main(["--fleet", str(offline_fleet), "--export-card", str(offline_card)]) == 0
    verified = verify_profile_card(offline_card)
    assert verified.profile.iid == "card"
    assert "offline-card-export" not in offline_card.read_text()


def test_verify_card_rejects_kv_capacity_exceeding_gpu_memory_budget(
    profiled_fleet: tuple[Path, Path], tmp_path: Path
) -> None:
    fleet_path, profiles_path = profiled_fleet
    card_path = tmp_path / "l40s.card.json"
    export_profile_card(
        profiles_path,
        card_path,
        fleet=fleet_path,
        gpu_model="NVIDIA L40S",
        gpu_memory_gib=48.0,
        kv_bytes_per_token=131_072,
    )
    doc = json.loads(card_path.read_text(encoding="utf-8"))
    doc["profile"]["kv_capacity_tokens"] = 10_000_000
    with pytest.raises(ValueError, match="exceeds total GPU memory"):
        verify_profile_card(doc)


def test_export_card_normalizes_local_checkpoint_paths_and_accepts_model_override(
    profiled_fleet: tuple[Path, Path], tmp_path: Path
) -> None:
    fleet_path, _ = profiled_fleet
    for idx, (local_model, expected_model) in enumerate(
        (
            ("/srv/weights/Qwen/Qwen3-32B-FP8", "Qwen/Qwen3-32B-FP8"),
            ("/root/models/Qwen3.8-27B", "Qwen3.8-27B"),
            ("/home/operator/Qwen3-14B", "Qwen3-14B"),
        )
    ):
        raw_fleet = json.loads(fleet_path.read_text(encoding="utf-8"))
        raw_fleet["model"] = local_model
        local_fleet_path = tmp_path / f"local-fleet-{idx}.json"
        local_fleet_path.write_text(json.dumps(raw_fleet), encoding="utf-8")
        out_card = tmp_path / f"norm-{idx}.card.json"
        assert main(["--fleet", str(local_fleet_path), "--export-card", str(out_card)]) == 0
        verified = verify_profile_card(out_card)
        assert verified.environment.model == expected_model

    override_card = tmp_path / "override.card.json"
    assert (
        main(
            [
                "--fleet",
                str(local_fleet_path),
                "--model",
                "CustomOrg/Qwen3-Custom",
                "--export-card",
                str(override_card),
            ]
        )
        == 0
    )
    assert verify_profile_card(override_card).environment.model == "CustomOrg/Qwen3-Custom"


def test_export_card_computes_mla_kv_bytes_and_resolves_router_host_stages(
    profiled_fleet: tuple[Path, Path], tmp_path: Path
) -> None:
    fleet_path, profiles_path = profiled_fleet
    deploy_root = tmp_path / "router-host" / "runs"
    deployment_dir = deploy_root / "deployment"
    limits_attempt = deploy_root / "deploy" / "run-1" / "stages" / "fleet-limits" / "attempt-2"
    deployment_dir.mkdir(parents=True)
    limits_attempt.mkdir(parents=True)

    profiles_doc = json.loads(profiles_path.read_text(encoding="utf-8"))
    samples_doc = json.loads(profiles_path.with_suffix(".samples.json").read_text(encoding="utf-8"))
    for row in profiles_doc["profiles"]:
        if row["iid"] == "e0":
            row["kv_capacity_tokens"] = 1_830_784
    e0_ev = samples_doc["engines"]["e0"]
    e0_ev["profile"]["kv_capacity_tokens"] = 1_830_784
    mla_contract = dict(e0_ev["generation_evidence"]["contract"])
    mla_contract.update(
        {
            "model_architecture": "DeepseekV3ForCausalLM",
            "attention_backend": "FLASHINFER_MLA,FLASH_ATTN",
            "kv_heads": 128,
            "head_size": 576,
            "hidden_layers": 61,
            "model_dtype": "bfloat16",
            "kv_cache_dtype": "fp8",
        }
    )
    e0_ev["generation_evidence"]["contract"] = mla_contract
    (limits_attempt / "profiles.json").write_text(json.dumps(profiles_doc), encoding="utf-8")
    (limits_attempt / "profiles.samples.json").write_text(json.dumps(samples_doc), encoding="utf-8")

    raw_fleet = json.loads(fleet_path.read_text(encoding="utf-8"))
    raw_fleet["model"] = "nvidia/DeepSeek-R1-0528-FP4-v2"
    raw_fleet["hardware"] = {
        "accelerator": "NVIDIA B200",
        "accelerators_per_engine": 4,
        "tensor_parallel": 4,
    }
    raw_fleet["profiles"] = {"path": "runs/profiles.json"}
    raw_fleet.pop("engine_contract", None)
    deployed_fleet = deployment_dir / "fleet.json"
    deployed_fleet.write_text(json.dumps(raw_fleet), encoding="utf-8")

    out_card = tmp_path / "deepseek-mla.card.json"
    assert main(["--fleet", str(deployed_fleet), "--export-card", str(out_card)]) == 0
    verified = verify_profile_card(out_card)
    assert verified.environment.kv_bytes_per_token == 35_136
    assert verified.environment.tp_size == 4
    assert verified.profile.kv_capacity_tokens == 1_830_784


def test_export_card_reads_local_model_config_and_rejects_uncalibrated_non_vllm_mla_contract(
    profiled_fleet: tuple[Path, Path], tmp_path: Path
) -> None:
    fleet_path, profiles_path = profiled_fleet
    local_weights = tmp_path / "srv" / "weights" / "deepseek-ai" / "DeepSeek-R1"
    local_weights.mkdir(parents=True)
    (local_weights / "config.json").write_text(
        json.dumps(
            {
                "architectures": ["DeepseekV3ForCausalLM"],
                "num_hidden_layers": 61,
                "hidden_size": 7168,
                "num_attention_heads": 128,
                "num_key_value_heads": 128,
                "kv_lora_rank": 512,
                "qk_rope_head_dim": 64,
                "max_position_embeddings": 163840,
            }
        ),
        encoding="utf-8",
    )

    sglang_dir = tmp_path / "sglang-mla"
    sglang_dir.mkdir()
    profiles_copy = sglang_dir / "profiles.json"
    samples_copy = sglang_dir / "profiles.samples.json"
    profiles_copy.write_text(profiles_path.read_text(encoding="utf-8"), encoding="utf-8")
    samples_doc = json.loads(profiles_path.with_suffix(".samples.json").read_text(encoding="utf-8"))
    contract = dict(samples_doc["engines"]["e0"]["generation_evidence"]["contract"])
    contract.update(
        {
            "model_architecture": "DeepseekV3ForCausalLM",
            "attention_backend": "flashinfer",
            "kv_heads": 128,
            "head_size": 56,
            "hidden_layers": 61,
            "model_dtype": "bfloat16",
            "kv_cache_dtype": "fp8",
            "connector": "mooncake",
        }
    )
    samples_doc["engines"]["e0"]["generation_evidence"]["contract"] = contract
    samples_copy.write_text(json.dumps(samples_doc), encoding="utf-8")

    raw_fleet = json.loads(fleet_path.read_text(encoding="utf-8"))
    raw_fleet["model"] = str(local_weights)
    raw_fleet["profiles"] = {"path": str(profiles_copy)}
    raw_fleet.setdefault("engine", {})["backend"] = "sglang"
    raw_fleet.pop("serving", None)
    raw_fleet.pop("engine_contract", None)
    local_fleet = sglang_dir / "fleet-local.json"
    local_fleet.write_text(json.dumps(raw_fleet), encoding="utf-8")

    local_card = tmp_path / "sglang-local-mla.card.json"
    exported = export_profile_card(profiles_copy, local_card, fleet=local_fleet)
    assert exported.environment.kv_bytes_per_token == 35_136
    assert exported.environment.model == "deepseek-ai/DeepSeek-R1"

    raw_fleet["model"] = "deepseek-ai/DeepSeek-R1"
    remote_fleet = sglang_dir / "fleet-remote.json"
    remote_fleet.write_text(json.dumps(raw_fleet), encoding="utf-8")
    with pytest.raises(ValueError, match="kv_bytes_per_token is required"):
        export_profile_card(profiles_copy, tmp_path / "missing-kv.card.json", fleet=remote_fleet)
