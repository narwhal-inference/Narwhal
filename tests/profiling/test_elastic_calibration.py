"""Tests for homogeneous profile cloning and incremental join calibration bounds."""

from __future__ import annotations

import dataclasses
import json

import pytest

from narwhal.profiling.calibration import (
    evidence_problems,
    incremental_probe_check,
    incremental_probe_problem,
    verify_calibration,
)
from narwhal.profiling.membership import check_engine_set, engine_set_problem
from narwhal.profiling.model import Profile, nominal_profile
from narwhal.profiling.store import ProfileStore

from .conftest import COMPLETE_CONTRACT, NOMINAL, calibration_document, fleet_config, measured


def _measured_store(tmp_path, engines, *iids: str, overrides: dict[str, dict] | None = None):
    """Build a profile store with measured profiles for `iids`."""
    path = tmp_path / "profiles.json"
    store = ProfileStore(path, load=False)
    for iid in iids:
        extra = (overrides or {}).get(iid, {})
        store.put(Profile(**measured(iid, generation_digest=engines.digest(iid), **extra)))
    return store


def test_clone_homogeneous_clones_measured_fleet_profile_in_memory(tmp_path, engines):
    store = _measured_store(tmp_path, engines, "e0", "e1")
    before_disk = store.path.read_text()
    new_digest = "sha256:" + "ab" * 32

    cloned = store.clone_homogeneous("e2", generation=new_digest)

    assert cloned is not None
    assert cloned.iid == "e2"
    assert cloned.generation_digest == new_digest
    assert cloned.ttft_b == store.get("e0").ttft_b
    assert store.get("e2") == cloned
    assert "e2" in store.cloned_ids
    assert store.path.read_text() == before_disk

    inherited = store.clone_homogeneous("e3")
    assert inherited is not None
    assert inherited.generation_digest == store.get("e0").generation_digest


def test_clone_homogeneous_rejects_heterogeneous_nominal_or_colocated_stores(tmp_path, engines):
    empty = ProfileStore(tmp_path / "empty.json", load=False)
    assert empty.clone_homogeneous("e2") is None

    heterogeneous = _measured_store(
        tmp_path, engines, "e0", "e1", overrides={"e1": {"ttft_b": 2e-3}}
    )
    assert not heterogeneous.is_homogeneous()
    assert heterogeneous.clone_homogeneous("e2") is None

    nominal_store = ProfileStore(tmp_path / "nominal.json", load=False)
    nominal_store.put(nominal_profile("e0", **NOMINAL))
    assert not nominal_store.is_homogeneous()
    assert nominal_store.clone_homogeneous("e1") is None

    colocated = ProfileStore(tmp_path / "colocated.json", load=False)
    colocated.put(
        Profile(
            **measured(
                "e0",
                colocated_group="gpu0",
                colocated_target_role="prefill",
                colocated_prefill_engines=1,
                colocated_decode_engines=1,
                colocated_prefill_rps=1.0,
                colocated_decode_rps=1.0,
            )
        )
    )
    assert not colocated.is_homogeneous()
    assert colocated.clone_homogeneous("e1") is None

    diff_kv = _measured_store(
        tmp_path / "kv", engines, "e0", "e1", overrides={"e1": {"kv_capacity_tokens": 250000}}
    )
    assert not diff_kv.is_homogeneous()
    assert diff_kv.clone_homogeneous("e2") is None

    diff_unbounded_kv = _measured_store(
        tmp_path / "no-kv-cap",
        engines,
        "e0",
        "e1",
        overrides={
            "e0": {"kv_capacity_tokens": None, "decode_max_kv_tokens": 64000},
            "e1": {"kv_capacity_tokens": None, "decode_max_kv_tokens": 320000},
        },
    )
    assert not diff_unbounded_kv.is_homogeneous()
    assert diff_unbounded_kv.clone_homogeneous("e2") is None


def test_clone_homogeneous_single_engine_store(tmp_path, engines):
    store = _measured_store(tmp_path / "single", engines, "e0")
    assert store.is_homogeneous()
    first_clone = store.clone_homogeneous("e1", generation="sha256:" + "11" * 32)
    second_clone = store.clone_homogeneous("e2", generation="sha256:" + "22" * 32)
    assert first_clone is not None
    assert first_clone.iid == "e1"
    assert second_clone is not None
    assert second_clone.iid == "e2"


def test_clone_homogeneous_accepts_measured_multi_gpu_fit_jitter_and_picks_conservative(
    tmp_path, engines
):
    store = _measured_store(
        tmp_path,
        engines,
        "e0",
        "e1",
        "e2",
        overrides={
            "e0": {
                "kv_capacity_tokens": 5764992,
                "ttft_b": 7.34e-6,
                "ttft_block_tokens": 128,
                "ttft_split": 1e-4,
                "tpot_intercept": 0.00446,
                "decode_max_kv_tokens": 2110336,
            },
            "e1": {
                "kv_capacity_tokens": 5764992,
                "ttft_b": 7.60e-6,
                "ttft_block_tokens": None,
                "tpot_intercept": 0.00458,
                "decode_max_kv_tokens": 2109769,
            },
            "e2": {
                "kv_capacity_tokens": 5764992,
                "ttft_b": 7.47e-6,
                "ttft_block_tokens": None,
                "tpot_intercept": 0.00450,
                "decode_max_kv_tokens": 2110272,
            },
        },
    )
    assert store.is_homogeneous()
    cloned = store.clone_homogeneous("e3", generation="sha256:" + "cd" * 32)
    assert cloned is not None
    assert cloned.iid == "e3"
    assert cloned.ttft_b == pytest.approx(7.60e-6)
    assert cloned.tpot_intercept == pytest.approx(0.00458)


def test_evidence_problems_exempts_incremental_join_under_contract_and_keeps_base_bounds(
    tmp_path, engines
):
    base_cfg = fleet_config(tmp_path, "e0", "e1", engine_contract=COMPLETE_CONTRACT)
    expanded_cfg = fleet_config(tmp_path, "e0", "e1", "e2", engine_contract=COMPLETE_CONTRACT)
    for iid in ("e0", "e1", "e2"):
        engines.attest(iid)
    document = calibration_document(base_cfg, engines)
    document["contract_fingerprint"] = COMPLETE_CONTRACT.fingerprint()

    assert evidence_problems(expanded_cfg, document, incremental_join_iids=("e2",)) == []

    tight = dataclasses.replace(
        expanded_cfg, first_token_timeout_s=document["candidate_deadline_s"]
    )
    tight_problems = evidence_problems(tight, document, incremental_join_iids=("e2",))
    assert any("first_token_timeout_s" in problem for problem in tight_problems)

    no_contract = dataclasses.replace(expanded_cfg, engine_contract=None)
    document_no_contract = calibration_document(fleet_config(tmp_path, "e0", "e1"), engines)
    missing_problems = evidence_problems(
        no_contract, document_no_contract, incremental_join_iids=("e2",)
    )
    assert any("no samples for e2" in problem for problem in missing_problems)


@pytest.mark.anyio
async def test_verify_calibration_reuses_fleet_calibration_for_incremental_join(tmp_path, engines):
    path = tmp_path / "calibration.json"
    base_cfg = fleet_config(
        tmp_path, "e0", "e1", engine_contract=COMPLETE_CONTRACT, first_token_calibration_path=path
    )
    expanded_cfg = fleet_config(
        tmp_path,
        "e0",
        "e1",
        "e2",
        engine_contract=COMPLETE_CONTRACT,
        first_token_calibration_path=path,
    )
    for iid in ("e0", "e1", "e2"):
        engines.attest(iid)
    document = calibration_document(base_cfg, engines)
    document["contract_fingerprint"] = COMPLETE_CONTRACT.fingerprint()
    document["generations"] = {
        iid: engines[iid].attestation["attestation_digest"] for iid in ("e0", "e1")
    }
    path.write_text(json.dumps(document))

    check = await verify_calibration(
        expanded_cfg,
        engines=expanded_cfg.engines,
        transport=engines.transport,
        incremental_join_iids=("e2",),
    )

    assert check.status == "reused"
    assert check.engines == {"e0": "measured", "e1": "measured", "e2": "reused"}

    engines.attest("e2", engine_version="wrong-version")
    rejected = await verify_calibration(
        expanded_cfg,
        engines=expanded_cfg.engines,
        transport=engines.transport,
        incremental_join_iids=("e2",),
    )
    assert rejected.status == "rejected"
    assert any("e2" in problem for problem in rejected.problems)


def test_incremental_probe_problem_bounds_probe_duration():
    assert incremental_probe_problem("e2", "e0", 0.4, 2.5) is None
    assert incremental_probe_problem("e2", "e0", 2.5, 2.5) is None
    assert incremental_probe_check("e2", "e0", 0.4, 2.5) == (
        "fabric_budget_bound e2->e0: 0.400s <= 2.5s"
    )
    slow = incremental_probe_problem("e2", "e0", 3.1, 2.5)
    assert slow is not None
    assert "3.100s" in slow
    assert "first_token_timeout_s" in slow
    assert incremental_probe_problem("e2", "e0", -0.1, 2.5) is not None
    assert incremental_probe_problem("e2", "e0", 0.1, 0.0) is not None


@pytest.mark.anyio
async def test_check_engine_set_reuses_homogeneous_profile_and_incremental_calibration(
    tmp_path, engines
):
    path = tmp_path / "calibration.json"
    base_cfg = fleet_config(
        tmp_path, "e0", "e1", engine_contract=COMPLETE_CONTRACT, first_token_calibration_path=path
    )
    expanded_cfg = fleet_config(
        tmp_path,
        "e0",
        "e1",
        "e2",
        engine_contract=COMPLETE_CONTRACT,
        first_token_calibration_path=path,
    )
    for iid in ("e0", "e1", "e2"):
        engines.attest(iid)
    store = ProfileStore(expanded_cfg.profiles_path, load=False)
    for iid in ("e0", "e1"):
        digest = engines[iid].attestation["attestation_digest"]
        store.put(Profile(**measured(iid, generation_digest=digest)))
    document = calibration_document(base_cfg, engines)
    document["contract_fingerprint"] = COMPLETE_CONTRACT.fingerprint()
    document["generations"] = {
        iid: engines[iid].attestation["attestation_digest"] for iid in ("e0", "e1")
    }
    path.write_text(json.dumps(document))

    assert (
        engine_set_problem(
            store,
            ["e0", "e1", "e2"],
            "proposed",
            exact=False,
            allow_homogeneous_reuse=True,
            joining_iids=("e2",),
        )
        is None
    )

    e2_digest = engines["e2"].attestation["attestation_digest"]
    evidence = await check_engine_set(
        expanded_cfg,
        expanded_cfg.engines,
        transport=engines.transport,
        allow_homogeneous_reuse=True,
        joining_iids=("e2",),
        attested_digests={"e2": e2_digest},
    )

    assert evidence.problems == ()
    assert evidence.profiles is not None
    assert evidence.profiles.get("e2") is not None
    assert evidence.profiles.get("e2").generation_digest == e2_digest
    assert evidence.calibration.status == "reused"
    assert evidence.calibration.engines["e2"] == "reused"

    store.put(
        Profile(
            **measured(
                "e1", generation_digest=engines["e1"].attestation["attestation_digest"], ttft_b=2e-3
            )
        )
    )
    hetero = await check_engine_set(
        expanded_cfg,
        expanded_cfg.engines,
        transport=engines.transport,
        allow_homogeneous_reuse=True,
        joining_iids=("e2",),
        attested_digests={"e2": e2_digest},
    )
    assert any("no profile for e2" in problem for problem in hetero.problems)
