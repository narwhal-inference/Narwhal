"""Tests for elastic homogeneous joins, scale-in drains, peer release, and standby adoption."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from typing import Any

import httpx
import pytest

from narwhal.config import EngineSpec
from narwhal.engines.attestation import AttestationDocument, EngineIdentity, make_attestation
from narwhal.engines.fabric import FabricLifecycle
from narwhal.engines.stream import parse_event
from narwhal.runtime import state as handoff_state
from narwhal.runtime.lifecycle.identity import check_process_identities
from narwhal.runtime.lifecycle.join import join_engine
from narwhal.runtime.lifecycle.leave import LifecycleError, scale_in_engine
from narwhal.runtime.release import release_peers
from narwhal.runtime.residency import ResidencySubscriptions
from narwhal.runtime.standby import _takeover_problem
from narwhal.serving.app import create_app
from narwhal.serving.startup import check_startup
from narwhal.types import Phase, Request, Role

from .conftest import (
    ENGINES,
    STARTED,
    TOKEN,
    measured,
    sidecar_url,
    signed,
    spec,
    write_calibration,
)

pytestmark = pytest.mark.anyio
AUTH = {"Authorization": f"Bearer {TOKEN}"}
A, B, C, D, E = (bytes([i]) * 4 for i in range(1, 6))


class _FastFabric(FabricLifecycle):
    """Fabric lifecycle whose first peer release round fires at 0 seconds."""

    release_after_s = (0.0, 10.0)
    release_retry_s = 5.0


def _engine_transport(serve, contract, *, wrong_contract=None, wrong_hosts: set[str] = frozenset()):
    """Build a mock transport for health, models, completions, role switch, and attestation."""
    base = serve(signed, contract)
    mismatch = serve(signed, wrong_contract) if wrong_contract is not None else None

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "m"}]})
        if path == "/v1/completions":
            return httpx.Response(200, json={"choices": [{"text": "x"}]})
        if path == "/pd_role_switch":
            return httpx.Response(200, json={"success": True})
        if mismatch is not None and request.url.host in wrong_hosts:
            return mismatch.handle_request(request)
        return base.handle_request(request)

    return httpx.MockTransport(handle)


def _patch_fabric(
    monkeypatch,
    router,
    *,
    clock=None,
    probe_delay_s: float = 0.05,
) -> list[tuple[str, str]]:
    """Patch health and KV handoff calls while keeping real attestation and profile checks."""
    handoffs: list[tuple[str, str]] = []

    async def healthy(url: str) -> bool:
        return True

    async def start_handoff(url: str, *args: Any, **kwargs: Any) -> str:
        return url

    async def decode_handoff(producer: str, url: str, *args: Any, **kwargs: Any):
        if clock is not None:
            clock.advance(probe_delay_s)
        handoffs.append((httpx.URL(producer).host, httpx.URL(url).host))
        yield [parse_event('data: {"choices": [{"text": "x"}]}')]

    monkeypatch.setattr(router.engines, "healthy", healthy)
    monkeypatch.setattr(router.engines, "start_handoff", start_handoff)
    monkeypatch.setattr(router.engines, "decode_handoff", decode_handoff)
    return handoffs


async def test_elastic_join_reuses_homogeneous_profile_and_checks_single_peer_fabric_budget(
    attested_router, serve, contract, clock, tmp_path, monkeypatch
):
    measured(tmp_path, dict.fromkeys(("p0", "d0", "d1"), contract))
    disk_before = (tmp_path / "profiles.json").read_text()
    transport = _engine_transport(serve, contract)
    router = attested_router(transport, ENGINES, clock=clock)
    write_calibration(router, tmp_path / "calibration.json")
    router.lifecycle.process_starts.update(dict.fromkeys(("p0", "d0", "d1"), STARTED))
    handoffs = _patch_fabric(monkeypatch, router, clock=clock, probe_delay_s=0.1)

    candidate = spec("e3", Role.DECODE)
    outcome = await join_engine(router, candidate, transport=transport)

    assert outcome.joined is True
    assert outcome.failures == []
    assert "e3" in router.membership
    assert "e3" in router.profiles.cloned_ids
    assert router.profiles.get("e3") is not None
    assert (tmp_path / "profiles.json").read_text() == disk_before
    assert len(handoffs) == 2
    assert any(pair[0] == "e3" for pair in handoffs)
    assert any(pair[1] == "e3" for pair in handoffs)
    assert any("fabric_budget_bound" in check for check in outcome.checks)
    assert router.first_token_calibration.status == "reused"
    assert router.first_token_calibration.engines["e3"] == "reused"
    assert router.control_wakeup.is_set()


async def test_elastic_join_rejects_mismatched_contract_and_slow_fabric_probe(
    attested_router, serve, contract, upgrade, clock, tmp_path, monkeypatch
):
    measured(tmp_path, dict.fromkeys(("p0", "d0", "d1"), contract))
    mismatch_transport = _engine_transport(
        serve, contract, wrong_contract=upgrade, wrong_hosts={"e3"}
    )
    router = attested_router(mismatch_transport, ENGINES, clock=clock)
    write_calibration(router, tmp_path / "calibration.json")
    router.lifecycle.process_starts.update(dict.fromkeys(("p0", "d0", "d1"), STARTED))
    _patch_fabric(monkeypatch, router, clock=clock, probe_delay_s=0.05)

    bad_contract = await join_engine(router, spec("e3", Role.DECODE), transport=mismatch_transport)

    assert bad_contract.joined is False
    assert any("engine contract" in failure for failure in bad_contract.failures)
    assert "e3" not in router.membership

    good_transport = _engine_transport(serve, contract)
    slow_router = attested_router(good_transport, ENGINES, clock=clock, first_token_timeout_s=2.0)
    write_calibration(slow_router, tmp_path / "calibration.json")
    slow_router.lifecycle.process_starts.update(dict.fromkeys(("p0", "d0", "d1"), STARTED))
    _patch_fabric(monkeypatch, slow_router, clock=clock, probe_delay_s=3.0)

    slow_probe = await join_engine(slow_router, spec("e4", Role.DECODE), transport=good_transport)

    assert slow_probe.joined is False
    assert any("first_token_timeout_s" in failure for failure in slow_probe.failures)
    assert "e4" not in slow_router.membership


async def test_elastic_join_places_late_arriving_engine_in_bottlenecked_decode_role_despite_dwell(
    attested_router, serve, contract, clock, tmp_path, monkeypatch
):
    fleet = (("p0", Role.PREFILL), ("d0", Role.DECODE))
    measured(tmp_path, dict.fromkeys(("p0", "d0"), contract))
    transport = _engine_transport(serve, contract)
    router = attested_router(transport, fleet, clock=clock)
    router.scheduler.th = dataclasses.replace(router.scheduler.th, dwell_s=120.0)
    router.lifecycle.process_starts.update(dict.fromkeys(("p0", "d0"), STARTED))
    _patch_fabric(monkeypatch, router, clock=clock, probe_delay_s=0.05)

    for _ in range(10):
        router.controller.saw_arrival(4096, wanted_len=16, at=clock.now)
    clock.advance(40.0)
    for _ in range(25):
        router.controller.saw_arrival(256, wanted_len=1024, at=clock.now)
    for idx in range(8):
        router.monitor.dispatched(
            "d0", Request(f"dec-{idx}", input_len=2048, phase=Phase.DECODE, wanted_len=512)
        )
    router.controller.sample()

    candidate = spec("e2", Role.PREFILL)
    outcome = await join_engine(router, candidate, transport=transport)

    assert outcome.joined is True
    assert router.monitor.instances["e2"].role is Role.DECODE
    assert any("join_role decode: decode_bottleneck" in check for check in outcome.checks)
    assert router.lifecycle.events[-1]["action"] == "joined"
    assert router.lifecycle.events[-1]["role"] == "decode"


async def test_elastic_join_switches_idle_engine_side_role_before_admission(
    attested_router, serve, contract, clock, tmp_path, monkeypatch
):
    fleet = (("p0", Role.PREFILL), ("d0", Role.DECODE))
    measured(tmp_path, dict.fromkeys(("p0", "d0"), contract))
    transport = _engine_transport(serve, contract)
    router = attested_router(transport, fleet, clock=clock, backend="sglang", connector="mooncake")
    router.lifecycle.process_starts.update(dict.fromkeys(("p0", "d0"), STARTED))
    _patch_fabric(monkeypatch, router, clock=clock, probe_delay_s=0.05)

    switched_calls: list[tuple[str, Role]] = []

    async def fake_switch_spec_role(target_spec: EngineSpec, role: Role) -> None:
        switched_calls.append((target_spec.iid, role))

    monkeypatch.setattr(router, "switch_spec_role", fake_switch_spec_role)

    for _ in range(20):
        router.controller.saw_arrival(256, wanted_len=1024, at=clock.now)
    for idx in range(8):
        router.monitor.dispatched(
            "d0", Request(f"dec-{idx}", input_len=2048, phase=Phase.DECODE, wanted_len=512)
        )
    router.controller.sample()

    outcome = await join_engine(router, spec("e2", Role.PREFILL), transport=transport)

    assert outcome.joined is True
    assert router.monitor.instances["e2"].role is Role.DECODE
    assert switched_calls == [("e2", Role.PREFILL), ("e2", Role.DECODE)]


def test_unbacked_eviction_blocks_counts_gpu_and_local_host_excluding_shared_pool_and_peers():
    specs = [
        EngineSpec("p0", "http://p0:8000", attestation_url=sidecar_url("p0")),
        EngineSpec("p1", "http://p1:8000", attestation_url=sidecar_url("p1")),
        EngineSpec("p2", "http://p2:8000", attestation_url=sidecar_url("p2")),
    ]
    views = ResidencySubscriptions(specs)
    v0, v1, v2 = views.view("p0"), views.view("p1"), views.view("p2")
    for view in (v0, v1, v2):
        view.known = True
        view.host_known = True
        view.block_size = 16
        view.host_block_size = 16

    # p0 holds:
    # - A on GPU (unique -> lost)
    # - B on GPU (replicated on p1 GPU -> survives)
    # - C on GPU and in shared host pool "rack-1" (p1 also attached -> survives)
    # - D in local-only host RAM (no pool, not on p1/p2 -> lost)
    # - E in isolated host pool "rack-only" (no surviving peer attached -> lost)
    v0.groups = {"0": ("full_attention", None, {A, B, C})}
    v0.host_groups = {
        "shared": ("full_attention", None, {C}),
        "local": ("full_attention", None, {D}),
        "isolated": ("full_attention", None, {E}),
    }
    v0.host_group_pools = {"shared": "rack-1", "isolated": "rack-only"}

    v1.groups = {"0": ("full_attention", None, {B})}
    v1.host_pool = "rack-1"
    v2.groups = {"0": ("full_attention", None, set())}

    assert views.unbacked_eviction_blocks("p0", surviving_peers={"p1", "p2"}) == 3
    # Without p1 surviving, B and C lose their surviving peer / shared pool backing too.
    assert views.unbacked_eviction_blocks("p0", surviving_peers={"p2"}) == 5


async def test_scale_in_engine_direct_prefill_drain_replacement_flip_and_peer_release(
    attested_router, serve, contract, clock, tmp_path, monkeypatch
):
    fleet = (("p0", Role.PREFILL), ("p1", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE))
    measured(tmp_path, dict.fromkeys(("p0", "p1", "d0", "d1"), contract))
    transport = _engine_transport(serve, contract)
    router = attested_router(transport, fleet, clock=clock)
    router.peer_release.fabric = _FastFabric()
    router.lifecycle.process_starts.update(dict.fromkeys(("p0", "p1", "d0", "d1"), STARTED))

    for iid in ("p0", "p1", "d0", "d1"):
        router.residency.view(iid).known = True
        router.residency.view(iid).host_known = True
    router.residency.view("p0").groups = {"0": ("full_attention", None, {A, B, C})}
    router.residency.view("p1").groups = {"0": ("full_attention", None, {D})}

    probed: list[tuple[str, str | None]] = []

    async def fake_probe(url: str, *, prefill_url: str | None = None, **kwargs: Any):
        probed.append((url, prefill_url))
        return None

    monkeypatch.setattr(router.engines, "probe_inference", fake_probe)

    plan, error = await scale_in_engine(router, deadline_s=30.0, transport=transport)

    assert error == ""
    assert plan is not None
    assert plan.victim_iid == "p1"
    assert plan.victim_role is Role.PREFILL
    assert plan.replacement_flip_iid is None
    assert plan.eviction_cost_blocks == 1
    assert "p1" not in router.membership
    assert "p1" in router.peer_release.departed()

    release_peers(router)
    await asyncio.gather(*list(router.peer_release.tasks))
    assert probed

    # Fleet is now 1P (p0), 2D (d0, d1) at min_prefill=1: flips lightest decode donor first.
    router.monitor.dispatched(
        "d0", Request("heavy", input_len=2048, phase=Phase.DECODE, wanted_len=400)
    )
    plan2, error2 = await scale_in_engine(router, deadline_s=30.0, transport=transport)

    assert error2 == ""
    assert plan2 is not None
    assert plan2.victim_iid == "p0"
    assert plan2.victim_role is Role.PREFILL
    assert plan2.replacement_flip_iid == "d1"
    assert plan2.reason == "prefill_with_decode_replacement"
    assert "p0" not in router.membership
    assert router.monitor.instances["d1"].role is Role.PREFILL
    assert router.scheduler.prefill_live() >= router.scheduler.min_prefill


async def test_scale_in_http_route_returns_200_202_and_409(
    make_config, serve, contract, attestation_key, tmp_path, monkeypatch
):
    monkeypatch.setenv("NARWHAL_TEST_ENGINE_KEY", "c3" * 32)
    fleet = (("p0", Role.PREFILL), ("p1", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE))
    measured(tmp_path, dict.fromkeys(("p0", "p1", "d0", "d1"), contract))
    engines = [
        EngineSpec(iid, f"http://{iid}:8000", role=role, attestation_url=sidecar_url(iid))
        for iid, role in fleet
    ]
    transport = _engine_transport(serve, contract)
    cfg = make_config(
        engines=engines,
        engine_contract=contract,
        attestation_key_path=attestation_key,
        engine_api_key_env="NARWHAL_TEST_ENGINE_KEY",
    )
    app = create_app(
        cfg,
        journal_path=tmp_path / "journal.jsonl",
        lifecycle_transport=transport,
        control_token=TOKEN,
    )
    router = app.state.router
    router.lifecycle.process_starts.update(dict.fromkeys(("p0", "p1", "d0", "d1"), STARTED))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://router"
    ) as client:
        # 200: idle prefill victim p0 leaves immediately (tie-break by iid when costs are equal).
        resp_200 = await client.post(
            "/narwhal/engines/scale-in", headers=AUTH, json={"deadline_s": 30}
        )
        assert resp_200.status_code == 200
        body_200 = resp_200.json()
        assert body_200["scale_in"]["victim_iid"] == "p0"
        assert body_200["scale_in"]["victim_role"] == "prefill"
        assert "p0" not in [e["iid"] for e in body_200["engines"]]

        # 202: remaining prefill p1 is busy; flips idle d0 to prefill and starts draining p1.
        router.monitor.dispatched("p1", Request("in-flight", input_len=512, phase=Phase.PREFILL))
        resp_202 = await client.post("/narwhal/engines/scale-in", headers=AUTH, json={})
        assert resp_202.status_code == 202
        body_202 = resp_202.json()
        assert body_202["scale_in"]["victim_iid"] == "p1"
        assert body_202["scale_in"]["replacement_flip_iid"] == "d0"
        assert body_202["leaving"] == ["p1"]

        # Finish draining p1 so fleet drops to 2 engines (at min_prefill + min_decode = 2).
        router.monitor.finished("p1", "in-flight")
        from narwhal.runtime.lifecycle.leave import complete_leaves

        assert complete_leaves(router) == ["p1"]

        # 409: no eligible engine can leave at floor.
        resp_409 = await client.post("/narwhal/engines/scale-in", headers=AUTH, json={})
        assert resp_409.status_code == 409
        body_409 = resp_409.json()
        assert body_409["scale_in"] is None
        assert "min_prefill + min_decode" in body_409["error"]


async def test_standby_takeover_and_resume_adopt_elastic_joined_members_from_readonly_profiles(
    attested_router, serve, contract, clock, tmp_path, monkeypatch
):
    measured(tmp_path, dict.fromkeys(("p0", "d0", "d1"), contract))
    transport = _engine_transport(serve, contract)
    primary = attested_router(transport, ENGINES, clock=clock)
    cal_path = tmp_path / "calibration.json"
    write_calibration(primary, cal_path)
    primary.lifecycle.process_starts.update(dict.fromkeys(("p0", "d0", "d1"), STARTED))
    _patch_fabric(monkeypatch, primary, clock=clock, probe_delay_s=0.05)

    joined = await join_engine(primary, spec("e3", Role.DECODE), transport=transport)
    assert joined.joined is True
    handoff = handoff_state.snapshot(primary)
    handoff_state.save(primary, handoff)

    # Disk profiles.json and calibration.json still omit e3 (simulating a read-only mount).
    saved_profiles = json.loads((tmp_path / "profiles.json").read_text())
    assert {row["iid"] for row in saved_profiles["profiles"]} == {"p0", "d0", "d1"}

    standby = attested_router(
        transport, ENGINES, clock=clock, first_token_calibration_path=cal_path
    )
    report = handoff_state.apply(standby, handoff)
    assert report.applied is True
    assert report.membership_adopted is True
    assert "e3" in standby.membership
    assert standby.profiles.get("e3") is not None
    assert "e3" in standby.profiles.cloned_ids
    assert await _takeover_problem(standby, report) == ""
    assert standby.first_token_calibration.engines["e3"] == "reused"

    resumed = attested_router(
        transport, ENGINES, clock=clock, first_token_calibration_path=cal_path, resume=True
    )
    await check_startup(resumed, standby=False)
    assert "e3" in resumed.membership
    assert resumed.profiles.get("e3") is not None
    assert resumed.first_token_calibration.engines["e3"] == "reused"


async def test_consecutive_elastic_joins_preserve_cloned_members_on_readonly_disk(
    attested_router, serve, contract, clock, tmp_path, monkeypatch
):
    measured(tmp_path, dict.fromkeys(("p0", "d0", "d1"), contract))
    transport = _engine_transport(serve, contract)
    router = attested_router(transport, ENGINES, clock=clock)
    write_calibration(router, tmp_path / "calibration.json")
    router.lifecycle.process_starts.update(dict.fromkeys(("p0", "d0", "d1"), STARTED))
    _patch_fabric(monkeypatch, router, clock=clock, probe_delay_s=0.05)

    first = await join_engine(router, spec("e3", Role.DECODE), transport=transport)
    second = await join_engine(router, spec("e4", Role.DECODE), transport=transport)

    assert first.joined is True
    assert second.joined is True
    assert {"e3", "e4"} <= set(router.membership.ids)
    assert router.profiles.cloned_ids == frozenset({"e3", "e4"})
    assert router.first_token_calibration.engines["e3"] == "reused"
    assert router.first_token_calibration.engines["e4"] == "reused"


async def test_scale_in_engine_awaits_engine_side_replacement_switch_before_draining(
    attested_router, serve, contract, clock, tmp_path, monkeypatch
):
    fleet = (("p0", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE))
    measured(tmp_path, dict.fromkeys(("p0", "d0", "d1"), contract))
    transport = _engine_transport(serve, contract)
    router = attested_router(transport, fleet, clock=clock, backend="sglang", connector="mooncake")
    router.lifecycle.process_starts.update(dict.fromkeys(("p0", "d0", "d1"), STARTED))
    router.monitor.dispatched(
        "d0", Request("busy", input_len=512, phase=Phase.DECODE, wanted_len=200)
    )

    events: list[str] = []

    async def failing_switch(iid: str, role: Role) -> str:
        events.append(f"fail:{iid}:{role.value}")
        return "engine busy"

    monkeypatch.setattr(router, "switch_role", failing_switch)
    failed_plan, failed_error = await scale_in_engine(router, deadline_s=30.0, transport=transport)
    assert failed_plan is None
    assert "replacement role switch of d1 failed" in failed_error
    assert "p0" in router.membership
    assert router.monitor.instances["d1"].role is Role.DECODE

    async def ok_switch(iid: str, role: Role) -> None:
        assert "p0" in router.membership
        events.append(f"ok:{iid}:{role.value}")

    monkeypatch.setattr(router, "switch_role", ok_switch)
    plan, error = await scale_in_engine(router, deadline_s=30.0, transport=transport)
    assert error == ""
    assert plan is not None
    assert plan.victim_iid == "p0"
    assert plan.replacement_flip_iid == "d1"
    assert "p0" not in router.membership
    assert router.monitor.instances["d1"].role is Role.PREFILL
    assert events == ["fail:d1:prefill", "ok:d1:prefill"]


async def test_standby_takeover_resume_and_ejected_clone_preserve_distinct_digests(
    attested_router, serve, contract, clock, tmp_path, monkeypatch
):
    measured(tmp_path, dict.fromkeys(("p0", "d0", "d1"), contract))
    base_attest = serve(signed, contract)

    def host_payload(port: str) -> dict[str, Any]:
        doc = AttestationDocument(
            contract, dict.fromkeys(contract.fields(), "launch"), {"args": ["--port", port]}
        )
        return make_attestation(doc, EngineIdentity(contract.engine_version, STARTED))

    e3_payload = host_payload("9003")
    e4_payload = host_payload("9004")

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "m"}]})
        if path == "/v1/completions":
            return httpx.Response(200, json={"choices": [{"text": "x"}]})
        if path == "/pd_role_switch":
            return httpx.Response(200, json={"ok": True})
        if path == "/v1/attestation" and request.url.host in ("e3", "e4"):
            url = str(request.url.copy_with(query=None))
            payload = e3_payload if request.url.host == "e3" else e4_payload
            return httpx.Response(200, json=signed(payload, request.url.params.get("nonce"), url))
        return base_attest.handle_request(request)

    transport = httpx.MockTransport(handle)
    primary = attested_router(transport, ENGINES, clock=clock)
    cal_path = tmp_path / "calibration.json"
    write_calibration(primary, cal_path)
    primary.lifecycle.process_starts.update(dict.fromkeys(("p0", "d0", "d1"), STARTED))
    _patch_fabric(monkeypatch, primary, clock=clock, probe_delay_s=0.05)

    joined_e3 = await join_engine(primary, spec("e3", Role.DECODE), transport=transport)
    assert joined_e3.joined is True
    e3_digest = primary.profiles.get("e3").generation_digest
    p0_digest = primary.profiles.get("p0").generation_digest
    assert e3_digest != p0_digest

    # Standby takeover and recovery.resume must rebind e3 to its distinct live digest without
    # ejecting e3 or aborting startup.
    handoff = handoff_state.snapshot(primary)
    handoff_state.save(primary, handoff)

    standby = attested_router(
        transport, ENGINES, clock=clock, first_token_calibration_path=cal_path
    )
    report = handoff_state.apply(standby, handoff)
    assert report.applied is True
    assert "e3" in standby.profiles.unbound_cloned_ids
    assert await _takeover_problem(standby, report) == ""
    assert await check_process_identities(standby) == []
    assert "e3" not in standby.scheduler.ejected
    assert "e3" not in standby.profiles.unbound_cloned_ids
    assert standby.profiles.get("e3").generation_digest == e3_digest

    resumed = attested_router(
        transport, ENGINES, clock=clock, first_token_calibration_path=cal_path, resume=True
    )
    await check_startup(resumed, standby=False)
    assert resumed.profiles.get("e3").generation_digest == e3_digest

    # Joining e4 while cloned e3 is ejected must preserve e3's bound digest.
    primary.scheduler.availability.eject("e3", "probe")
    joined_e4 = await join_engine(primary, spec("e4", Role.DECODE), transport=transport)
    assert joined_e4.joined is True
    assert primary.profiles.get("e3").generation_digest == e3_digest
    assert primary.profiles.get("e4").generation_digest != p0_digest


async def test_scale_in_rolls_back_replacement_flip_and_checks_fencing(
    attested_router, serve, contract, clock, tmp_path, monkeypatch
):
    from narwhal.runtime.lifecycle import join as join_mod
    from narwhal.runtime.lifecycle import leave as leave_mod

    fleet = (("p0", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE))
    measured(tmp_path, dict.fromkeys(("p0", "d0", "d1"), contract))
    transport = _engine_transport(serve, contract)
    router = attested_router(transport, fleet, clock=clock, backend="sglang", connector="mooncake")
    router.lifecycle.process_starts.update(dict.fromkeys(("p0", "d0", "d1"), STARTED))
    router.monitor.dispatched(
        "d0", Request("busy", input_len=512, phase=Phase.DECODE, wanted_len=200)
    )

    switch_calls: list[tuple[str, Role]] = []

    async def ok_switch(iid: str, role: Role) -> None:
        switch_calls.append((iid, role))

    async def failing_leave(*args, **kwargs):
        raise LifecycleError("injected leave failure")

    monkeypatch.setattr(router, "switch_role", ok_switch)
    monkeypatch.setattr(leave_mod, "begin_leave", failing_leave)
    plan, error = await scale_in_engine(router, deadline_s=30.0, transport=transport)
    assert plan is None
    assert "injected leave failure" in error
    assert router.monitor.instances["d1"].role is Role.DECODE
    assert switch_calls == [("d1", Role.PREFILL), ("d1", Role.DECODE)]

    # Fencing during switch_role must abort before mutating roles or calling begin_leave.
    fenced = False

    async def fencing_switch(iid: str, role: Role) -> None:
        nonlocal fenced
        fenced = True

    monkeypatch.setattr(router, "switch_role", fencing_switch)
    monkeypatch.setattr(leave_mod, "controls_fleet", lambda _r: not fenced)
    plan2, error2 = await scale_in_engine(router, deadline_s=30.0, transport=transport)
    assert plan2 is None
    assert "fenced" in error2
    assert router.monitor.instances["d1"].role is Role.DECODE

    # Fencing during post-join switch_spec_role must abort join without adopting membership.
    router2 = attested_router(transport, fleet, clock=clock, backend="sglang", connector="mooncake")
    write_calibration(router2, tmp_path / "cal2.json")
    router2.lifecycle.process_starts.update(dict.fromkeys(("p0", "d0", "d1"), STARTED))
    _patch_fabric(monkeypatch, router2, clock=clock, probe_delay_s=0.05)
    monkeypatch.setattr(
        router2.controller,
        "choose_join_role",
        lambda _spec, _prof: (Role.DECODE, "decode_pressure"),
    )
    join_fenced = False

    async def fencing_spec_switch(_spec, _role) -> None:
        nonlocal join_fenced
        join_fenced = True

    monkeypatch.setattr(router2, "switch_spec_role", fencing_spec_switch)
    monkeypatch.setattr(join_mod, "controls_fleet", lambda _r: not join_fenced)
    out = await join_engine(router2, spec("e3", Role.PREFILL), transport=transport)
    assert out.joined is False
    assert "e3" not in router2.membership
    assert any("fenced" in msg for msg in out.failures)


async def test_targeted_scale_in_flips_donor_for_sole_prefill_and_sole_decode_tail(
    make_config, serve, contract, attestation_key, tmp_path, monkeypatch
):
    monkeypatch.setenv("NARWHAL_TEST_ENGINE_KEY", "c3" * 32)
    # Mixed-GPU scenario: n1=pinned decode, n2=swing decode, n3=swing prefill (tail).
    measured(tmp_path, dict.fromkeys(("n1", "n2", "n3"), contract))
    engines = [
        EngineSpec(
            "n1", "http://n1:8001", role=Role.DECODE, pin=True, attestation_url=sidecar_url("n1")
        ),
        EngineSpec("n2", "http://n2:8002", role=Role.DECODE, attestation_url=sidecar_url("n2")),
        EngineSpec("n3", "http://n3:8003", role=Role.PREFILL, attestation_url=sidecar_url("n3")),
    ]
    transport = _engine_transport(serve, contract)
    cfg = make_config(
        engines=engines,
        engine_contract=contract,
        attestation_key_path=attestation_key,
        engine_api_key_env="NARWHAL_TEST_ENGINE_KEY",
    )
    app = create_app(
        cfg,
        journal_path=tmp_path / "journal-prefill.jsonl",
        lifecycle_transport=transport,
        control_token=TOKEN,
    )
    router = app.state.router
    router.lifecycle.process_starts.update(dict.fromkeys(("n1", "n2", "n3"), STARTED))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://router"
    ) as client:
        resp = await client.post(
            "/narwhal/engines/scale-in", headers=AUTH, json={"engine": "n3", "deadline_s": 30}
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["scale_in"]["victim_iid"] == "n3"
        assert body["scale_in"]["victim_role"] == "prefill"
        assert body["scale_in"]["replacement_flip_iid"] == "n2"
        assert "n3" not in router.membership
        assert router.monitor.instances["n2"].role is Role.PREFILL
        assert router.monitor.instances["n1"].role is Role.DECODE

    # Symmetric case: n1=pinned prefill, n2=swing prefill, n3=swing decode (tail).
    engines_rev = [
        EngineSpec(
            "n1", "http://n1:8001", role=Role.PREFILL, pin=True, attestation_url=sidecar_url("n1")
        ),
        EngineSpec("n2", "http://n2:8002", role=Role.PREFILL, attestation_url=sidecar_url("n2")),
        EngineSpec("n3", "http://n3:8003", role=Role.DECODE, attestation_url=sidecar_url("n3")),
    ]
    cfg_rev = make_config(
        engines=engines_rev,
        engine_contract=contract,
        attestation_key_path=attestation_key,
        engine_api_key_env="NARWHAL_TEST_ENGINE_KEY",
    )
    app_rev = create_app(
        cfg_rev,
        journal_path=tmp_path / "journal-decode.jsonl",
        lifecycle_transport=transport,
        control_token=TOKEN,
    )
    router_rev = app_rev.state.router
    router_rev.lifecycle.process_starts.update(dict.fromkeys(("n1", "n2", "n3"), STARTED))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_rev), base_url="http://router"
    ) as client:
        resp_rev = await client.post(
            "/narwhal/engines/scale-in", headers=AUTH, json={"engine": "n3", "deadline_s": 30}
        )
        assert resp_rev.status_code == 200
        body_rev = resp_rev.json()
        assert body_rev["scale_in"]["victim_iid"] == "n3"
        assert body_rev["scale_in"]["victim_role"] == "decode"
        assert body_rev["scale_in"]["replacement_flip_iid"] == "n2"
        assert "n3" not in router_rev.membership
        assert router_rev.monitor.instances["n2"].role is Role.DECODE
        assert router_rev.monitor.instances["n1"].role is Role.PREFILL


async def test_async_leave_completion_persists_membership_and_resumed_startup_skips_stopped_engine(
    attested_router, serve, contract, clock, tmp_path
):
    from narwhal.runtime.lifecycle.leave import complete_leaves

    fleet = (("p0", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE))
    measured(tmp_path, dict.fromkeys(("p0", "d0", "d1"), contract))
    base_transport = _engine_transport(serve, contract)
    cal_path = tmp_path / "calibration.json"
    router = attested_router(base_transport, fleet, clock=clock)
    write_calibration(router, cal_path)
    router.lifecycle.process_starts.update(dict.fromkeys(("p0", "d0", "d1"), STARTED))

    busy = Request("busy-d1", input_len=256, phase=Phase.DECODE, wanted_len=64)
    router.monitor.dispatched("d1", busy)

    plan, error = await scale_in_engine(
        router, deadline_s=30.0, transport=base_transport, target_iid="d1"
    )
    assert error == ""
    assert plan is not None
    assert plan.victim_iid == "d1"
    assert "d1" in router.membership

    router.monitor.finished("d1", busy.rid)
    completed = complete_leaves(router)
    assert completed == ["d1"]
    assert "d1" not in router.membership

    saved = handoff_state.load(router.cfg.state_path)
    assert saved is not None
    assert saved["engines"] == ["d0", "p0"]
    assert saved["membership"]["generation"] == router.membership.generation

    def stopped_d1(request: httpx.Request) -> httpx.Response:
        if request.url.host == "d1":
            raise httpx.ConnectError("All connection attempts failed", request=request)
        return base_transport.handle_request(request)

    post_kill_transport = httpx.MockTransport(stopped_d1)

    resumed = attested_router(
        post_kill_transport,
        fleet,
        clock=clock,
        first_token_calibration_path=cal_path,
        resume=True,
    )
    await check_startup(resumed, standby=False)
    assert resumed.membership.ids == ["p0", "d0"]

    standby = attested_router(
        post_kill_transport,
        fleet,
        clock=clock,
        first_token_calibration_path=cal_path,
        resume=False,
    )
    await check_startup(standby, standby=True)
    assert standby.membership.ids == ["p0", "d0"]
    assert standby.roles_restored is False


async def test_readmission_prefers_least_loaded_live_peer(
    attested_router, serve, contract, clock, tmp_path, monkeypatch
):
    measured(tmp_path, dict.fromkeys(("p0", "d0", "d1"), contract))
    transport = _engine_transport(serve, contract)
    router = attested_router(transport, ENGINES, clock=clock)
    write_calibration(router, tmp_path / "calibration.json")
    router.lifecycle.process_starts.update(dict.fromkeys(("p0", "d0", "d1"), STARTED))

    for idx in range(6):
        router.monitor.dispatched(
            "p0", Request(f"p0-{idx}", input_len=2048, phase=Phase.PREFILL, wanted_len=128)
        )
        router.monitor.dispatched(
            "d0", Request(f"d0-{idx}", input_len=2048, phase=Phase.DECODE, wanted_len=512)
        )

    handoffs = _patch_fabric(monkeypatch, router, clock=clock, probe_delay_s=0.05)
    outcome = await join_engine(router, spec("e3", Role.DECODE), transport=transport)

    assert outcome.joined is True
    assert handoffs == [("e3", "d1"), ("d1", "e3")]


async def test_readmission_against_busy_live_peer_uses_loaded_budget_and_retries_504(
    attested_router, serve, contract, clock, tmp_path, monkeypatch
):
    from narwhal.engines.client import EngineError

    measured(tmp_path, dict.fromkeys(("p0", "d0", "d1"), contract))
    transport = _engine_transport(serve, contract)
    router = attested_router(transport, ENGINES, clock=clock, first_token_timeout_s=1.4)
    write_calibration(router, tmp_path / "calibration.json")
    router.lifecycle.process_starts.update(dict.fromkeys(("p0", "d0", "d1"), STARTED))

    for iid in ("p0", "d0", "d1"):
        router.monitor.dispatched(
            iid, Request(f"busy-{iid}", input_len=2048, phase=Phase.DECODE, wanted_len=512)
        )

    seen_timeouts: list[float] = []
    decode_calls = 0

    async def healthy(url: str) -> bool:
        return True

    async def start_handoff(url: str, *args: Any, **kwargs: Any) -> str:
        return url

    async def decode_handoff(producer: str, url: str, *args: Any, **kwargs: Any):
        nonlocal decode_calls
        decode_calls += 1
        seen_timeouts.append(float(kwargs["first_token_timeout_s"]))
        if decode_calls == 1:
            raise EngineError("decode", url, 504, "no first token within timeout")
        clock.advance(2.2)
        yield [parse_event('data: {"choices": [{"text": "x"}]}')]

    monkeypatch.setattr(router.engines, "healthy", healthy)
    monkeypatch.setattr(router.engines, "start_handoff", start_handoff)
    monkeypatch.setattr(router.engines, "decode_handoff", decode_handoff)

    outcome = await join_engine(router, spec("e3", Role.DECODE), transport=transport)

    assert outcome.joined is True
    assert decode_calls == 3
    assert all(timeout >= 5.0 for timeout in seen_timeouts)

    # Unloaded live peers still enforce strict calibrated first_token_timeout_s.
    idle_router = attested_router(transport, ENGINES, clock=clock, first_token_timeout_s=1.4)
    write_calibration(idle_router, tmp_path / "calibration.json")
    idle_router.lifecycle.process_starts.update(dict.fromkeys(("p0", "d0", "d1"), STARTED))
    _patch_fabric(monkeypatch, idle_router, clock=clock, probe_delay_s=2.2)

    idle_slow = await join_engine(idle_router, spec("e4", Role.DECODE), transport=transport)
    assert idle_slow.joined is False
    assert any("first_token_timeout_s" in failure for failure in idle_slow.failures)


async def test_standby_speculative_membership_survives_corrupt_state_and_lower_gen_takeover(
    attested_router, serve, contract, clock, tmp_path
):
    from narwhal.runtime.control import Standby, take_control
    from narwhal.runtime.lease import FileLease
    from narwhal.runtime.lifecycle.leave import complete_leaves

    fleet = (("p0", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE))
    measured(tmp_path, dict.fromkeys(("p0", "d0", "d1"), contract))
    base_transport = _engine_transport(serve, contract)
    cal_path = tmp_path / "calibration.json"

    # 1. Corrupt / incompatible state file must not crash standby startup.
    live_peer = attested_router(base_transport, fleet, clock=clock)
    write_calibration(live_peer, cal_path)
    live_peer.lifecycle.process_starts.update(dict.fromkeys(("p0", "d0", "d1"), STARTED))
    gen0_handoff = handoff_state.snapshot(live_peer)

    bad_router = attested_router(
        base_transport, fleet, clock=clock, first_token_calibration_path=cal_path
    )
    bad_router.cfg.state_path.parent.mkdir(parents=True, exist_ok=True)
    bad_router.cfg.state_path.write_text('{"schema": "wrong", "schema_version": 999}\n')
    await check_startup(bad_router, standby=True)
    assert bad_router.membership.ids == ["p0", "d0", "d1"]
    assert bad_router.speculative_membership_base is None

    # 2. Primary leaves d1 (gen 1) and writes state; authoritative live peer stays at gen 0.
    shrunk = attested_router(base_transport, fleet, clock=clock)
    shrunk.lifecycle.process_starts.update(dict.fromkeys(("p0", "d0", "d1"), STARTED))
    plan, error = await scale_in_engine(
        shrunk, deadline_s=30.0, transport=base_transport, target_iid="d1"
    )
    assert error == ""
    assert plan is not None
    complete_leaves(shrunk)
    assert shrunk.membership.ids == ["p0", "d0"]

    # Model / restart-policy mismatch in saved state is rejected on standby startup.
    mismatch_doc = handoff_state.load(shrunk.cfg.state_path)
    assert mismatch_doc is not None
    wrong_model = attested_router(
        base_transport, fleet, clock=clock, first_token_calibration_path=cal_path
    )
    wrong_model.cfg = dataclasses.replace(wrong_model.cfg, model="other-model")
    assert handoff_state.adopt_saved_membership(wrong_model, shrunk.cfg.state_path) is False
    wrong_policy = attested_router(
        base_transport, fleet, clock=clock, first_token_calibration_path=cal_path
    )
    wrong_policy.cfg = dataclasses.replace(wrong_policy.cfg, engine_restart_policy="whole_wave")
    assert handoff_state.adopt_saved_membership(wrong_policy, shrunk.cfg.state_path) is False

    # 3. Restarted standby adopts speculative gen 1, refuses claim_first shortcut,
    #    and later takes over cleanly from the authoritative gen 0 peer handoff.
    restarted = attested_router(
        base_transport, fleet, clock=clock, first_token_calibration_path=cal_path
    )
    await check_startup(restarted, standby=True)
    assert restarted.membership.ids == ["p0", "d0"]
    assert restarted.speculative_membership_base is not None

    restarted.lease = FileLease(tmp_path / "lease.json", "router-0", 10.0)
    tasks = await take_control(
        restarted,
        Standby(peer="http://peer:8000", claim_first=True),
        renew_interval_s=1.0,
        token=TOKEN,
        on_lost=lambda: None,
    )
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    assert restarted.standby is True

    report = handoff_state.apply(restarted, gen0_handoff)
    assert report.applied is True
    assert restarted.membership.ids == ["p0", "d0", "d1"]
    assert restarted.speculative_membership_base is None
    assert await _takeover_problem(restarted, report) == ""
