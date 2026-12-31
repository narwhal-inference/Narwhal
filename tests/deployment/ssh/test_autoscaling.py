"""Tests for the async SSH autoscaling reconciler across warm standby and failover."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx

from narwhal.deployment.spec import autoscaling as spec_autoscaling
from narwhal.deployment.spec import warm_standby as spec_warm_standby
from narwhal.deployment.ssh.autoscaling import SshAutoscaler, reconcile_ssh_autoscaling_step
from narwhal.fleet import actions as fleet_actions
from narwhal.fleet import autoscaling as fleet_autoscaling
from narwhal.fleet import warm_standby as fleet_warm_standby
from narwhal.fleet.routers import RouterClient

TREE_SHA = "a" * 64
ROUTER_URLS = ["http://192.0.2.10:8000", "http://192.0.2.11:8000"]


def _make_ssh_router_client(shared: dict[str, Any]) -> RouterClient:
    """Build a real `RouterClient` backed by an `httpx.MockTransport` over shared router state."""

    def handler(request: httpx.Request) -> httpx.Response:
        router_name = "router-0" if request.url.host == "192.0.2.10" else "router-1"
        if router_name in shared.get("down", set()):
            raise httpx.ConnectError(f"{router_name} unreachable", request=request)
        if shared["holder"] != router_name:
            return httpx.Response(503, json={"reason": "shadowing"})
        path = request.url.path
        if request.method == "GET" and path == "/narwhal/state":
            pools: dict[str, list[str]] = {"prefill": [], "decode": []}
            for row in shared["rows"]:
                pools.setdefault(str(row["role"]), []).append(str(row["engine"]))
            return httpx.Response(
                200,
                json={
                    **shared["state"],
                    "pools": pools,
                    "draining": [row["engine"] for row in shared["rows"] if row.get("draining")],
                    "ha": {"holder": shared["holder"]},
                },
            )
        if request.method == "GET" and path == "/narwhal/lifecycle":
            return httpx.Response(
                200,
                json={
                    "engines": {
                        row["engine"]: {
                            "state": row["state"],
                            "accepts_new": row["state"] == "active",
                        }
                        for row in shared["rows"]
                    }
                },
            )
        if request.method == "GET" and path == "/narwhal/engines":
            if router_name == "router-1" and shared.get("complete_drain_on_standby"):
                shared["complete_drain_on_standby"] = False
                shared["rows"] = [row for row in shared["rows"] if not row.get("draining")]
                shared["generation"] += 1
            return httpx.Response(
                200,
                json={
                    "generation": shared["generation"],
                    "engines": [
                        {"iid": row["engine"], "role": row["role"]} for row in shared["rows"]
                    ],
                    "leaving": [row["engine"] for row in shared["rows"] if row.get("leaving")],
                },
            )
        if request.method == "DELETE" and path.startswith("/narwhal/engines/"):
            iid = path.rsplit("/", 1)[-1]
            shared.setdefault("deletes", []).append((router_name, iid))
            if shared.get("fail_primary_after_delete") and router_name == "router-0":
                shared["fail_primary_after_delete"] = False
                shared["holder"] = "router-1"
                shared.setdefault("down", set()).add("router-0")
                shared["complete_drain_on_standby"] = True
                for row in shared["rows"]:
                    if row["engine"] == iid:
                        row["leaving"] = True
                        row["draining"] = True
                        row["state"] = "draining"
                shared["generation"] += 1
                return httpx.Response(202, json={"status": "draining", "engine": iid})
            shared["rows"] = [row for row in shared["rows"] if row["engine"] != iid]
            shared["generation"] += 1
            return httpx.Response(
                200,
                json={
                    "status": "removed",
                    "engine": iid,
                    "generation": shared["generation"],
                    "engines": [
                        {"iid": row["engine"], "role": row["role"]} for row in shared["rows"]
                    ],
                    "leaving": [row["engine"] for row in shared["rows"] if row.get("leaving")],
                },
            )
        if request.method == "POST" and path == "/narwhal/engines":
            body = json.loads(request.content.decode("utf-8"))
            iid = str(body["iid"])
            shared.setdefault("joins", []).append((router_name, iid))
            shared.setdefault("join_bodies", []).append(body)
            if shared.get("fail_primary_on_join") and router_name == "router-0":
                shared["fail_primary_on_join"] = False
                shared["holder"] = "router-1"
                shared.setdefault("down", set()).add("router-0")
                raise httpx.ReadError("router-0 killed during join", request=request)
            if not any(row["engine"] == iid for row in shared["rows"]):
                shared["rows"].append(
                    {
                        "engine": iid,
                        "role": body.get("role", "decode"),
                        "state": "active",
                        "leaving": False,
                        "draining": False,
                    }
                )
            shared["generation"] += 1
            return httpx.Response(200, json={"status": "joined", "engine": iid})
        raise AssertionError(f"unexpected {request.method} {path}")

    return RouterClient(
        ROUTER_URLS,
        timeout_s=5.0,
        retry_s=0.01,
        transport=httpx.MockTransport(handler),
    )


def _fleet_doc() -> dict[str, Any]:
    return {
        "model": "served-model",
        "controller": {"min_prefill": 1, "min_decode": 1},
        "profiles": {"path": "/narwhal-state/profiles.json"},
        "engine": {"first_token_calibration_path": "/narwhal-state/calibration.json"},
        "engines": [
            {
                "iid": "n1",
                "url": "http://192.0.2.10:8001",
                "role": "prefill",
                "pin": True,
                "node": "host-a",
                "hardware": {
                    "accelerator": "B200",
                    "accelerators_per_engine": 4,
                    "tensor_parallel": 4,
                },
            },
            {
                "iid": "n2",
                "url": "http://192.0.2.11:8002",
                "role": "decode",
                "node": "host-b",
                "hardware": {
                    "accelerator": "B200",
                    "accelerators_per_engine": 2,
                    "tensor_parallel": 2,
                },
            },
            {
                "iid": "n3",
                "url": "http://192.0.2.11:8003",
                "role": "decode",
                "node": "host-b",
                "hardware": {
                    "accelerator": "B200",
                    "accelerators_per_engine": 2,
                    "tensor_parallel": 2,
                },
            },
        ],
    }


def _rows(*entries: tuple[str, str]) -> list[dict[str, Any]]:
    return [
        {"engine": iid, "role": role, "state": "active", "leaving": False, "draining": False}
        for iid, role in entries
    ]


def _warm_settings() -> spec_warm_standby.WarmStandbySettings:
    return spec_warm_standby.WarmStandbySettings(
        enabled=True,
        size_limit="96Gi",
        size_limit_bytes=96 * 1024**3,
        min_host_ram_reserve_gib=32,
        tmpfs_path="/mnt/narwhal-tmpfs",
    )


def test_ssh_autoscaler_stabilizes_cordons_to_zero_mib_and_warm_restores(tmp_path: Path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    now = [1000.0]
    stopped: list[str] = []
    verified: list[str] = []
    started: list[tuple[str, bool]] = []
    shared: dict[str, Any] = {
        "holder": "router-0",
        "generation": 4,
        "state": {
            "min_prefill": 1,
            "min_decode": 1,
            "autoscaling": {"enabled": True, "desired_total": 2},
        },
        "rows": _rows(("n1", "prefill"), ("n2", "decode"), ("n3", "decode")),
    }
    settings = spec_autoscaling.AutoscalingSettings(
        enabled=True,
        min_engines=2,
        max_engines=3,
        target_utilization=0.75,
        scale_down_stabilization_s=120.0,
        poll_interval_s=5.0,
        swing_shapes=("gpu2",),
    )

    def stop_engine(iid: str, role: str) -> tuple[str, str | None]:
        stopped.append(f"{iid}:{role}")
        return "host-b", "/mnt/narwhal-tmpfs"

    def verify_cache(rec: fleet_warm_standby.CordonedEngine) -> dict[str, Any]:
        verified.append(rec.iid)
        return {"verified": True, "model_tree_sha256": TREE_SHA}

    def start_engine(rec: fleet_warm_standby.CordonedEngine, reuse_ok: bool) -> str:
        started.append((rec.iid, reuse_ok))
        return "host-b"

    first = asyncio.run(
        reconcile_ssh_autoscaling_step(
            run_directory=run_dir,
            fleet_doc=_fleet_doc(),
            settings=settings,
            open_client=lambda: _make_ssh_router_client(shared),
            warm_standby_settings=_warm_settings(),
            stop_engine=stop_engine,
            verify_cache=verify_cache,
            start_engine=start_engine,
            tree_sha256=TREE_SHA,
            clock=lambda: now[0],
            poll_s=0.01,
        )
    )
    assert first["action"] == "stabilizing"
    assert stopped == []

    now[0] += 125.0
    cordoned = asyncio.run(
        reconcile_ssh_autoscaling_step(
            run_directory=run_dir,
            fleet_doc=_fleet_doc(),
            settings=settings,
            open_client=lambda: _make_ssh_router_client(shared),
            warm_standby_settings=_warm_settings(),
            stop_engine=stop_engine,
            verify_cache=verify_cache,
            start_engine=start_engine,
            tree_sha256=TREE_SHA,
            clock=lambda: now[0],
            poll_s=0.01,
        )
    )
    assert cordoned["outcome"] == fleet_actions.OK
    assert cordoned["action"] == "cordon"
    assert cordoned["engine"] in ("n2", "n3")
    assert stopped == [f"{cordoned['engine']}:engine-{cordoned['engine'][1:]}"]
    cordon_map = fleet_warm_standby.CordonStore(run_dir).load()
    assert cordoned["engine"] in cordon_map
    assert cordon_map[cordoned["engine"]].gpu_footprint_mib == 0
    assert cordon_map[cordoned["engine"]].model_tree_sha256 == TREE_SHA

    shared["state"]["autoscaling"] = {"enabled": True, "desired_total": 3}
    restored = asyncio.run(
        reconcile_ssh_autoscaling_step(
            run_directory=run_dir,
            fleet_doc=_fleet_doc(),
            settings=settings,
            open_client=lambda: _make_ssh_router_client(shared),
            warm_standby_settings=_warm_settings(),
            stop_engine=stop_engine,
            verify_cache=verify_cache,
            start_engine=start_engine,
            tree_sha256=TREE_SHA,
            clock=lambda: now[0],
            poll_s=0.01,
        )
    )
    assert restored["outcome"] == fleet_actions.OK
    assert restored["action"] == "restore"
    assert restored["engine"] == cordoned["engine"]
    assert verified == [cordoned["engine"]]
    assert started == [(cordoned["engine"], True)]
    assert fleet_warm_standby.CordonStore(run_dir).load() == {}


def test_ssh_autoscaler_refuses_restore_on_corrupt_cache_and_enforces_floor(tmp_path: Path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    shared: dict[str, Any] = {
        "holder": "router-0",
        "generation": 2,
        "state": {
            "min_prefill": 1,
            "min_decode": 1,
            "autoscaling": {"enabled": True, "desired_total": 1},
        },
        "rows": _rows(("n1", "prefill"), ("n2", "decode")),
    }
    settings = spec_autoscaling.AutoscalingSettings(
        enabled=True,
        min_engines=2,
        max_engines=3,
        scale_down_stabilization_s=0.0,
    )
    clamped = asyncio.run(
        reconcile_ssh_autoscaling_step(
            run_directory=run_dir,
            fleet_doc=_fleet_doc(),
            settings=settings,
            open_client=lambda: _make_ssh_router_client(shared),
            warm_standby_settings=_warm_settings(),
            tree_sha256=TREE_SHA,
            poll_s=0.01,
        )
    )
    assert clamped["action"] == "hold"
    assert clamped["desired_engines"] == 2

    fleet_warm_standby.CordonStore(run_dir).record(
        fleet_warm_standby.CordonedEngine(
            iid="n3",
            role="engine-3",
            node="host-b",
            cordoned_at="2026-01-01T00:00:00Z",
            model_tree_sha256=TREE_SHA,
            profile_path="/narwhal-state/profiles.json",
            calibration_path="/narwhal-state/calibration.json",
            engine_entry=_fleet_doc()["engines"][2],
            gpu_footprint_mib=0,
        )
    )
    shared["state"]["autoscaling"] = {"enabled": True, "desired_total": 3}

    def bad_cache(_: fleet_warm_standby.CordonedEngine) -> dict[str, Any]:
        raise ValueError("checkpoint digest mismatch")

    refused = asyncio.run(
        reconcile_ssh_autoscaling_step(
            run_directory=run_dir,
            fleet_doc=_fleet_doc(),
            settings=settings,
            open_client=lambda: _make_ssh_router_client(shared),
            warm_standby_settings=_warm_settings(),
            verify_cache=bad_cache,
            tree_sha256=TREE_SHA,
            poll_s=0.01,
        )
    )
    assert refused["outcome"] == fleet_actions.REFUSED
    assert "mismatch" in str(refused["error"])


def test_ssh_autoscaler_resumes_mid_scale_cordon_and_restore_across_router_failover(
    tmp_path: Path,
):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    stopped: list[str] = []
    started: list[str] = []
    shared: dict[str, Any] = {
        "holder": "router-0",
        "generation": 10,
        "fail_primary_after_delete": True,
        "state": {
            "min_prefill": 1,
            "min_decode": 1,
            "autoscaling": {"enabled": True, "desired_total": 2},
        },
        "rows": _rows(("n1", "prefill"), ("n2", "decode"), ("n3", "decode")),
    }
    settings = spec_autoscaling.AutoscalingSettings(
        enabled=True,
        min_engines=2,
        max_engines=3,
        scale_down_stabilization_s=0.0,
        swing_shapes=("gpu2",),
    )

    def stop_engine(iid: str, role: str) -> tuple[str, str | None]:
        stopped.append(iid)
        return "host-b", "/mnt/narwhal-tmpfs"

    def start_engine(rec: fleet_warm_standby.CordonedEngine, reuse_ok: bool) -> str:
        _ = reuse_ok
        started.append(rec.iid)
        return "host-b"

    autoscaler = SshAutoscaler(
        run_directory=run_dir,
        fleet_doc=_fleet_doc(),
        settings=settings,
        open_client=lambda: _make_ssh_router_client(shared),
        warm_standby_settings=_warm_settings(),
        stop_engine=stop_engine,
        verify_cache=lambda rec: {"verified": True, "model_tree_sha256": TREE_SHA},
        start_engine=start_engine,
        tree_sha256=TREE_SHA,
        poll_s=0.01,
        scale_timeout_s=5.0,
    )
    cordoned = asyncio.run(autoscaler.reconcile_once())
    assert cordoned["outcome"] == fleet_actions.OK
    assert cordoned["action"] == "cordon"
    assert cordoned["failover_detected"] is True
    assert cordoned["lease_holder"] == "router-1"
    assert cordoned["membership_generation"] >= 11
    assert stopped == [cordoned["engine"]]
    assert fleet_autoscaling.AutoscalingStore(run_dir).load().in_flight is None

    shared["holder"] = "router-0"
    shared["down"] = set()
    shared["fail_primary_on_join"] = True
    shared["state"]["autoscaling"] = {"enabled": True, "desired_total": 3}
    restored = asyncio.run(autoscaler.reconcile_once())
    assert restored["outcome"] == fleet_actions.OK
    assert restored["action"] == "restore"
    assert restored["failover_detected"] is True
    assert restored["lease_holder"] == "router-1"
    assert started == [cordoned["engine"]]
    assert fleet_autoscaling.AutoscalingStore(run_dir).load().in_flight is None
    assert not any(row.get("draining") or row.get("leaving") for row in shared["rows"])


def test_ssh_autoscaler_rejects_empty_observed_digest_and_resolves_url_placeholders(tmp_path: Path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    fleet_doc = _fleet_doc()
    fleet_doc["engines"][2]["url"] = "${NARWHAL_NODE_3_URL}"
    fleet_doc["engines"][2]["attestation_url"] = "${NARWHAL_NODE_3_ATTESTATION_URL}"
    env = {
        "NARWHAL_NODE_3_URL": "http://192.0.2.11:8003",
        "NARWHAL_NODE_3_ATTESTATION_URL": "http://192.0.2.11:9003/v1/attestation",
    }
    shared: dict[str, Any] = {
        "holder": "router-0",
        "generation": 6,
        "state": {
            "min_prefill": 1,
            "min_decode": 1,
            "autoscaling": {"enabled": True, "desired_total": 2},
        },
        "rows": _rows(("n1", "prefill"), ("n2", "decode"), ("n3", "decode")),
    }
    capturing_client = lambda: _make_ssh_router_client(shared)

    settings = spec_autoscaling.AutoscalingSettings(
        enabled=True,
        min_engines=2,
        max_engines=3,
        scale_down_stabilization_s=0.0,
        swing_shapes=("gpu2",),
    )
    cordoned = asyncio.run(
        reconcile_ssh_autoscaling_step(
            run_directory=run_dir,
            fleet_doc=fleet_doc,
            settings=settings,
            open_client=capturing_client,
            warm_standby_settings=_warm_settings(),
            stop_engine=lambda _iid, _role: ("host-b", "/mnt/narwhal-tmpfs"),
            tree_sha256=TREE_SHA,
            env=env,
            poll_s=0.01,
        )
    )
    assert cordoned["outcome"] == fleet_actions.OK
    rec = fleet_warm_standby.CordonStore(run_dir).get("n3")
    assert rec is not None
    assert rec.engine_entry["url"] == "http://192.0.2.11:8003"
    assert rec.engine_entry["attestation_url"] == "http://192.0.2.11:9003/v1/attestation"

    shared["state"]["autoscaling"] = {"enabled": True, "desired_total": 3}
    empty_refused = asyncio.run(
        reconcile_ssh_autoscaling_step(
            run_directory=run_dir,
            fleet_doc=fleet_doc,
            settings=settings,
            open_client=capturing_client,
            warm_standby_settings=_warm_settings(),
            verify_cache=lambda _rec: {"verified": True, "model_tree_sha256": ""},
            start_engine=lambda _rec, _reuse: "host-b",
            tree_sha256=TREE_SHA,
            env=env,
            poll_s=0.01,
        )
    )
    assert empty_refused["outcome"] == fleet_actions.REFUSED
    assert "missing" in str(empty_refused["error"])

    # Now restore with valid digest and confirm resolved URL reaches POST /narwhal/engines.
    restored = asyncio.run(
        reconcile_ssh_autoscaling_step(
            run_directory=run_dir,
            fleet_doc=fleet_doc,
            settings=settings,
            open_client=capturing_client,
            warm_standby_settings=_warm_settings(),
            verify_cache=lambda _rec: {"verified": True, "model_tree_sha256": TREE_SHA},
            start_engine=lambda _rec, _reuse: "host-b",
            tree_sha256=TREE_SHA,
            env=env,
            poll_s=0.01,
        )
    )
    assert restored["outcome"] == fleet_actions.OK
    assert shared["join_bodies"][-1]["url"] == "http://192.0.2.11:8003"
    assert shared["join_bodies"][-1]["attestation_url"] == "http://192.0.2.11:9003/v1/attestation"


def test_desired_engine_count_weights_load_fallback_by_pool_sizes():
    settings = spec_autoscaling.AutoscalingSettings(
        enabled=True, min_engines=2, max_engines=10, target_utilization=0.75
    )
    # 1 prefill at 0.6 + 4 decode at 0.8 = 0.6 + 3.2 = 3.8; ceil(3.8 / 0.75) = 6
    state = {
        "pools": {"prefill": ["n1"], "decode": ["n2", "n3", "n4", "n5"]},
        "load": {"prefill": 0.6, "decode": 0.8},
    }
    assert (
        fleet_autoscaling.desired_engine_count(state, settings, active_total=5, pinned_total=1) == 6
    )


def test_select_scale_in_victim_protects_role_floors_and_prioritizes_surplus():
    fleet_engines_a = [
        {"iid": "n1", "role": "prefill", "pin": True},
        {"iid": "n2", "role": "prefill", "pin": False},
        {"iid": "n3", "role": "decode", "pin": False},
    ]
    rows_a = _rows(("n1", "prefill"), ("n2", "prefill"), ("n3", "decode"))
    shapes = {
        "n1": ("gpu2", "engine", "engine-1"),
        "n2": ("gpu2", "engine", "engine-2"),
        "n3": ("gpu2", "engine", "engine-3"),
    }
    chosen_a = fleet_autoscaling.select_scale_in_victim(
        rows_a,
        fleet_engines_a,
        swing_shapes=("gpu2",),
        shape_map=shapes,
        min_prefill=1,
        min_decode=1,
        prefer_highest_ordinal=True,
    )
    assert chosen_a is not None
    assert chosen_a["iid"] == "n2"

    fleet_engines_b = [
        {"iid": "n1", "role": "prefill", "pin": True},
        {"iid": "n2", "role": "prefill", "pin": True},
        {"iid": "n3", "role": "decode", "pin": False},
    ]
    chosen_b = fleet_autoscaling.select_scale_in_victim(
        rows_a,
        fleet_engines_b,
        swing_shapes=("gpu2",),
        shape_map=shapes,
        min_prefill=1,
        min_decode=1,
        prefer_highest_ordinal=False,
    )
    assert chosen_b is None


def test_ssh_autoscaler_clears_in_flight_on_callback_runtime_error_and_encodes_iid(tmp_path: Path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    shared: dict[str, Any] = {
        "holder": "router-0",
        "generation": 4,
        "state": {
            "min_prefill": 1,
            "min_decode": 1,
            "autoscaling": {"enabled": True, "desired_total": 2},
        },
        "rows": _rows(("n1", "prefill"), ("n2", "decode"), ("n3", "decode")),
    }
    settings = spec_autoscaling.AutoscalingSettings(
        enabled=True, min_engines=2, max_engines=3, scale_down_stabilization_s=0.0
    )

    def broken_stop(_iid: str, _role: str) -> tuple[str, str | None]:
        raise RuntimeError("ssh stop failed")

    failed = asyncio.run(
        reconcile_ssh_autoscaling_step(
            run_directory=run_dir,
            fleet_doc=_fleet_doc(),
            settings=settings,
            open_client=lambda: _make_ssh_router_client(shared),
            warm_standby_settings=_warm_settings(),
            stop_engine=broken_stop,
            tree_sha256=TREE_SHA,
            poll_s=0.01,
        )
    )
    assert failed["outcome"] == fleet_actions.FAILED
    assert "ssh stop failed" in str(failed["error"])
    assert fleet_autoscaling.AutoscalingStore(run_dir).load().in_flight is None

    seen_paths: list[str] = []

    def raw_handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.raw_path.decode("ascii"))
        if request.method == "GET" and request.url.path == "/narwhal/engines":
            return httpx.Response(
                200, json={"generation": 1, "engines": [{"iid": "n/3"}], "leaving": []}
            )
        if request.method == "GET" and request.url.path == "/narwhal/lifecycle":
            return httpx.Response(200, json={"engines": {"n/3": {"state": "active"}}})
        if request.method == "DELETE":
            return httpx.Response(200, json={"generation": 2, "engines": [], "leaving": []})
        raise AssertionError(request.url)

    async def open_primary() -> tuple[str, RouterClient]:
        return (
            "router-0",
            RouterClient(
                ["http://192.0.2.10:8000"],
                timeout_s=2.0,
                retry_s=0.01,
                transport=httpx.MockTransport(raw_handler),
            ),
        )

    removed = asyncio.run(
        fleet_autoscaling.failover_safe_remove(
            open_primary,
            "n/3",
            started_generation=1,
            started_holder="router-0",
            timeout_s=2.0,
            poll_s=0.01,
        )
    )
    assert removed["outcome"] == fleet_actions.OK
    assert any("/narwhal/engines/n%2F3" in p for p in seen_paths)
