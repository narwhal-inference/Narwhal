"""Tests for the routes that accept, promote and withdraw the next build and join an engine pair."""

from __future__ import annotations

import dataclasses

import pytest

from narwhal.runtime import state
from narwhal.runtime.lifecycle.builds import accept_build

from ..conftest import CONTRACT

pytestmark = pytest.mark.anyio

UPGRADE = dataclasses.replace(CONTRACT, engine_version="0.2")


@pytest.fixture
async def upgrading(build, make_config, connect, attestation_key):
    """Router with a complete engine contract, and its HTTP client."""
    app = build(make_config(engine_contract=CONTRACT, attestation_key_path=attestation_key))
    return app.state.router, await connect(app)


@pytest.fixture
async def accepted(upgrading):
    """Router that accepted a next build for d9 over HTTP, its client and the response."""
    router, client = upgrading
    response = await client.put(
        "/narwhal/engine-builds", json={"contract": UPGRADE.fields(), "engines": ["d9"]}
    )
    return router, client, response


async def test_build_route_accepts_next_build(accepted):
    router, client, response = accepted

    assert response.status_code == 200
    body = response.json()
    assert (body["schema"], body["current"]["fingerprint"]) == (
        "narwhal.engine-builds",
        CONTRACT.fingerprint(),
    )
    assert (body["next"]["engines"], body["engines"]) == (
        ["d9"],
        {"p0": "current", "d0": "current"},
    )
    assert (await client.get("/narwhal/engine-builds")).json() == body
    saved = state.load(router.cfg.state_path)["builds"]
    assert (saved["next"], saved["bound"]) == (UPGRADE.fields(), ["d9"])


async def test_build_route_withdraws_next_build(accepted):
    router, client, _ = accepted

    withdrawn = await client.delete("/narwhal/engine-builds")

    assert (withdrawn.status_code, withdrawn.json()["next"]) == (200, None)
    assert state.load(router.cfg.state_path)["builds"]["next"] is None


@pytest.mark.parametrize(
    ("contract", "bound", "status", "match"),
    [
        ({**UPGRADE.fields(), "kv_heads": 4}, ["d9"], 409, "contract.kv_heads is 4"),
        ({**UPGRADE.fields(), "mystery": 1}, ["d9"], 422, "unknown contract field(s): mystery"),
        (UPGRADE.fields(), ["d9", "d9"], 422, "twice"),
    ],
    ids=["cache-geometry", "unknown-field", "repeated-engine"],
)
async def test_build_route_names_refusal(upgrading, contract, bound, status, match):
    router, client = upgrading

    response = await client.put(
        "/narwhal/engine-builds", json={"contract": contract, "engines": bound}
    )

    assert response.status_code == status
    assert match in response.json()["error"]
    assert router.builds.next is None


async def test_promote_route_makes_next_build_current(upgrading):
    router, client = upgrading
    await client.put(
        "/narwhal/engine-builds", json={"contract": UPGRADE.fields(), "engines": ["p0", "d0"]}
    )
    for iid in ("p0", "d0"):
        router.builds.record(iid, UPGRADE)

    response = await client.post("/narwhal/engine-builds/promote")

    assert response.status_code == 200
    assert (response.json()["current"]["fingerprint"], response.json()["next"]) == (
        UPGRADE.fingerprint(),
        None,
    )
    assert router.cfg.engine_contract == UPGRADE
    saved = state.load(router.cfg.state_path)["builds"]
    assert (saved["current"], saved["next"]) == (UPGRADE.fields(), None)


async def test_refused_pair_join_saves_builds(upgrading):
    router, client = upgrading
    accept_build(router, UPGRADE, ["p9", "d9"])
    entries = {
        iid: {"iid": iid, "url": f"http://{iid}:8000", "attestation_url": f"http://{iid}:8010"}
        for iid in ("p9", "d8")
    }

    response = await client.post(
        "/narwhal/engine-builds/pair", json={"prefill": entries["p9"], "decode": entries["d8"]}
    )

    assert (response.status_code, response.json()["error"]) == (
        409,
        "engine d8 is not bound to the next build",
    )
    saved = state.load(router.cfg.state_path)["builds"]
    assert (saved["next"], saved["bound"]) == (UPGRADE.fields(), ["p9", "d9"])


async def test_build_change_on_standby_answers_503(upgrading):
    router, client = upgrading
    router.standby = True

    response = await client.delete("/narwhal/engine-builds")

    assert response.status_code == 503
    assert response.json()["error"] == "this router does not control the fleet"


def _calibration_doc(
    contract,
    engines,
    *,
    extra_builds=None,
):
    from narwhal.engines.validation import validation_pairs
    from narwhal.profiling.calibration import SCHEMA, candidate_deadline

    lengths = [64]
    repeats = 10
    attempts = []
    groups = []
    for src, dst in validation_pairs(list(engines), mesh=True):
        timings = [0.2 for _ in range(repeats)]
        p99, maximum, cand = candidate_deadline(timings)
        groups.append(
            {
                "producer": src,
                "consumer": dst,
                "target_input_tokens": lengths[0],
                "completed": repeats,
                "failed": 0,
                "p99_seconds": p99,
                "maximum_seconds": maximum,
                "candidate_deadline_s": cand,
            }
        )
        for idx, elapsed in enumerate(timings, 1):
            attempts.append(
                {
                    "producer": src,
                    "consumer": dst,
                    "target_input_tokens": lengths[0],
                    "attempt": idx,
                    "round": idx,
                    "status": "completed",
                    "first_token_seconds": elapsed,
                }
            )
    doc = {
        "schema": SCHEMA,
        "schema_version": 1,
        "status": "complete",
        "model": "test-model",
        "contract_fingerprint": contract.fingerprint(),
        "engine_urls": {spec.iid: spec.url for spec in engines},
        "generations": {spec.iid: "a" * 64 for spec in engines},
        "process_starts": {spec.iid: 1.0 for spec in engines},
        "captured_at_unix": 1700000000.0,
        "duration_s": 1.0,
        "input_tokens": lengths,
        "samples_per_group": repeats,
        "changed_generations": [],
        "generation_errors": [],
        "groups": groups,
        "attempts": attempts,
        "candidate_deadline_s": max(row["candidate_deadline_s"] for row in groups),
    }
    if extra_builds:
        doc["builds"] = extra_builds
    return doc


def _profiles_payload(tmp_path, iids, *, pad_bytes=0):
    import json

    from narwhal.profiling.store import METHOD_VERSION, ProfileStore

    from .conftest import profile

    path = tmp_path / "evidence-profiles.json"
    store = ProfileStore(path, load=False)
    for iid in iids:
        store.put(profile(iid))
    profiles_doc = json.loads(path.read_text())
    samples_doc = {
        "method_version": METHOD_VERSION,
        "engines": {
            row["iid"]: {
                "profile": row,
                **({"pad": "x" * pad_bytes} if pad_bytes and row["iid"] == iids[0] else {}),
            }
            for row in profiles_doc["profiles"]
        },
    }
    return profiles_doc, samples_doc


async def test_build_route_allows_router_pair(upgrading):
    router, client = upgrading
    router.standby_peer = "http://router-1:8000"

    response = await client.put(
        "/narwhal/engine-builds", json={"contract": UPGRADE.fields(), "engines": ["d9"]}
    )

    assert response.status_code == 200
    assert router.builds.next == UPGRADE


async def test_evidence_route_requires_auth_and_accepts_large_payload_on_primary_and_standby(
    build, make_config, connect, attestation_key, tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from narwhal.config import EngineSpec
    from narwhal.profiling import calibration as calibration_module
    from narwhal.types import Role

    cal_path = tmp_path / "first-token-calibration.json"
    cfg = make_config(
        engine_contract=CONTRACT,
        attestation_key_path=attestation_key,
        first_token_calibration_path=cal_path,
        first_token_timeout_s=2.0,
    )
    app = build(cfg)
    router = app.state.router
    client = await connect(app)
    anon = await connect(app, token=False)

    profiles_doc, samples_doc = _profiles_payload(
        tmp_path, ["p0", "d0", "p1", "d1"], pad_bytes=120_000
    )
    next_specs = [
        EngineSpec("p1", "http://p1:8000", Role.PREFILL),
        EngineSpec("d1", "http://d1:8000", Role.DECODE),
    ]
    next_cal = _calibration_doc(UPGRADE, next_specs)
    cal_doc = _calibration_doc(
        CONTRACT, cfg.engines, extra_builds={UPGRADE.fingerprint(): next_cal}
    )
    payload = {
        "profiles": profiles_doc,
        "profiles_samples": samples_doc,
        "calibration": cal_doc,
    }

    assert (await anon.put("/narwhal/engine-builds/evidence", json=payload)).status_code == 401

    router.standby = True
    router.checked_engines = ("p0", "d0")
    router.checked_exact = True
    resp = await client.put("/narwhal/engine-builds/evidence", json=payload)

    assert resp.status_code == 200
    assert router.profiles.get("p1") is not None
    assert router.scheduler.profiles is router.profiles
    assert router.monitor.profiles is router.profiles
    assert router.scheduler.profiles.get("p1") is not None
    assert router.monitor.profiles.get("p1") is not None
    assert router.checked_engines == ()
    assert router.checked_exact is False
    assert cal_path.is_file()

    router.builds.accept(UPGRADE, ["p1", "d1"])
    router.builds.record("p1", UPGRADE)
    router.builds.record("d1", UPGRADE)
    router.apply_membership(router.membership.joined(next_specs[0]).joined(next_specs[1]))

    async def fake_read_generation(_cfg, spec, **_kwargs):
        return SimpleNamespace(
            digest="a" * 64,
            process_start_time_seconds=1.0,
        )

    monkeypatch.setattr(calibration_module, "read_generation", fake_read_generation)
    assert (
        await calibration_module.verify_calibration(
            router.cfg,
            engines=router.membership.specs,
            builds=router.builds,
        )
    ).status == "measured"


async def test_evidence_route_rejects_invalid_payload_without_mutating_files(upgrading, tmp_path):
    router, client = upgrading
    before = router.cfg.profiles_path.read_bytes()

    resp = await client.put(
        "/narwhal/engine-builds/evidence",
        json={"profiles": {"schema": "wrong"}, "profiles_samples": {}},
    )

    assert resp.status_code == 422
    assert router.cfg.profiles_path.read_bytes() == before


async def test_evidence_route_falls_back_to_writable_state_dir_on_readonly_fleet_mount(
    build, make_config, connect, attestation_key, tmp_path
):
    ro_dir = tmp_path / "readonly-fleet"
    ro_dir.mkdir(mode=0o700)
    ro_profiles = ro_dir / "profiles.json"
    ro_cal = ro_dir / "first-token-calibration.json"
    state_dir = tmp_path / "router-state"
    state_dir.mkdir(mode=0o700)
    cfg = make_config(
        engine_contract=CONTRACT,
        attestation_key_path=attestation_key,
        state_path=state_dir / "router-state.json",
        first_token_timeout_s=2.0,
    )
    ro_profiles.write_bytes(cfg.profiles_path.read_bytes())
    cfg.profiles_path = ro_profiles
    cfg.first_token_calibration_path = ro_cal
    app = build(cfg)
    router = app.state.router
    client = await connect(app)
    profiles_doc, samples_doc = _profiles_payload(tmp_path, ["p0", "d0", "p1"])
    cal_doc = _calibration_doc(CONTRACT, cfg.engines)

    ro_dir.chmod(0o500)
    try:
        resp = await client.put(
            "/narwhal/engine-builds/evidence",
            json={
                "profiles": profiles_doc,
                "profiles_samples": samples_doc,
                "calibration": cal_doc,
            },
        )
        assert resp.status_code == 200
        assert router.cfg.profiles_path.parent == state_dir / "engine-build-evidence"
        assert router.cfg.first_token_calibration_path == (
            state_dir / "engine-build-evidence" / "first-token-calibration.json"
        )
        assert router.profiles.get("p1") is not None
        assert router.scheduler.profiles is router.profiles
        assert router.monitor.profiles is router.profiles
        assert router.scheduler.profiles.get("p1") is not None
        assert router.monitor.profiles.get("p1") is not None
    finally:
        ro_dir.chmod(0o700)


async def test_evidence_route_returns_503_on_disk_write_failure(upgrading, tmp_path, monkeypatch):
    from narwhal.serving import builds_api

    _, client = upgrading
    profiles_doc, samples_doc = _profiles_payload(tmp_path, ["p0", "d0"])

    def fail_write(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(builds_api, "_write_evidence_files", fail_write)
    resp = await client.put(
        "/narwhal/engine-builds/evidence",
        json={"profiles": profiles_doc, "profiles_samples": samples_doc},
    )

    assert resp.status_code == 503
    assert "No space left on device" in (resp.json().get("error") or "")
