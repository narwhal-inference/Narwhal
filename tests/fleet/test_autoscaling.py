"""Unit tests for shared fleet autoscaling planning, victim selection, and failover-safe removal."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx

from narwhal.deployment.spec.autoscaling import AutoscalingSettings
from narwhal.fleet import actions as fleet_actions
from narwhal.fleet import autoscaling as fleet_autoscaling
from narwhal.fleet.routers import RouterClient


def _rows(*entries: tuple[str, str]) -> list[dict[str, Any]]:
    return [
        {"engine": iid, "role": role, "state": "active", "leaving": False, "draining": False}
        for iid, role in entries
    ]


def test_select_scale_in_victim_restricts_to_allowed_tail_iids_and_flags_replacement_flip():
    fleet_engines = [
        {"iid": "n1", "role": "decode", "pin": True},
        {"iid": "n2", "role": "decode", "pin": False},
        {"iid": "n3", "role": "prefill", "pin": False},
    ]
    rows = _rows(("n1", "decode"), ("n2", "decode"), ("n3", "prefill"))
    shapes = {
        "n1": ("gpu4", "engine-gpu4", "engine-gpu4-1"),
        "n2": ("gpu2", "engine-gpu2", "engine-gpu2-2"),
        "n3": ("gpu2", "engine-gpu2", "engine-gpu2-3"),
    }

    victim = fleet_autoscaling.select_scale_in_victim(
        rows,
        fleet_engines,
        swing_shapes=("gpu2",),
        shape_map=shapes,
        min_prefill=1,
        min_decode=1,
        prefer_highest_ordinal=True,
        allowed_iids={"n3"},
    )
    assert victim is not None
    assert victim["iid"] == "n3"
    assert victim["needs_replacement_flip"] is True

    # When no unpinned decode donor can take over prefill, hold instead of killing the sole prefill.
    all_decode_pinned = [
        {"iid": "n1", "role": "decode", "pin": True},
        {"iid": "n2", "role": "decode", "pin": True},
        {"iid": "n3", "role": "prefill", "pin": False},
    ]
    assert (
        fleet_autoscaling.select_scale_in_victim(
            rows,
            all_decode_pinned,
            swing_shapes=("gpu2",),
            shape_map=shapes,
            min_prefill=1,
            min_decode=1,
            prefer_highest_ordinal=True,
            allowed_iids={"n3"},
        )
        is None
    )


def test_failover_safe_remove_uses_targeted_scale_in_for_replacement_flip():
    calls: list[tuple[str, str, dict[str, Any] | None]] = []
    rows = _rows(("n1", "decode"), ("n2", "decode"), ("n3", "prefill"))
    generation = [7]

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        calls.append((request.method, request.url.path, body))
        if request.method == "GET" and request.url.path == "/narwhal/engines":
            return httpx.Response(
                200,
                json={
                    "generation": generation[0],
                    "engines": [{"iid": r["engine"], "role": r["role"]} for r in rows],
                    "leaving": [],
                },
            )
        if request.method == "GET" and request.url.path == "/narwhal/lifecycle":
            return httpx.Response(
                200,
                json={"engines": {r["engine"]: {"state": r["state"]} for r in rows}},
            )
        if request.method == "POST" and request.url.path == "/narwhal/engines/scale-in":
            assert body is not None
            assert body["engine"] == "n3"
            for r in rows:
                if r["engine"] == "n2":
                    r["role"] = "prefill"
            rows[:] = [r for r in rows if r["engine"] != "n3"]
            generation[0] += 1
            return httpx.Response(
                200,
                json={
                    "generation": generation[0],
                    "engines": [{"iid": r["engine"], "role": r["role"]} for r in rows],
                    "leaving": [],
                    "scale_in": {
                        "victim_iid": "n3",
                        "victim_role": "prefill",
                        "replacement_flip_iid": "n2",
                        "drain_horizon_s": 0.0,
                        "eviction_cost_blocks": 0,
                        "reason": "prefill_with_decode_replacement",
                    },
                },
            )
        raise AssertionError(f"unexpected {request.method} {request.url.path}")

    async def open_primary() -> tuple[str, RouterClient]:
        return (
            "router-0",
            RouterClient(
                ["http://192.0.2.10:8000"],
                timeout_s=2.0,
                retry_s=0.01,
                transport=httpx.MockTransport(handler),
            ),
        )

    removed = asyncio.run(
        fleet_autoscaling.failover_safe_remove(
            open_primary,
            "n3",
            started_generation=7,
            started_holder="router-0",
            timeout_s=2.0,
            poll_s=0.01,
            replacement_flip=True,
        )
    )
    assert removed["outcome"] == fleet_actions.OK
    assert removed["left"] is True
    assert removed["replacement_flip_iid"] == "n2"
    assert any(
        method == "POST" and path == "/narwhal/engines/scale-in" for method, path, _ in calls
    )
    assert not any(method == "DELETE" for method, _, _ in calls)
    assert {r["engine"]: r["role"] for r in rows} == {"n1": "decode", "n2": "prefill"}


def test_plan_scale_step_enforces_pinned_role_floors():
    settings = AutoscalingSettings(
        enabled=True,
        min_engines=2,
        max_engines=6,
        scale_down_stabilization_s=0.0,
    )
    state = {"autoscaling": {"enabled": True, "desired_total": 2}}

    # 2 pinned decode + 1 active swing (3 total) with min_prefill=1 must hold at floor 3.
    plan, _ = fleet_autoscaling.plan_scale_step(
        state,
        settings,
        active_total=3,
        pinned_total=2,
        pinned_prefill=0,
        pinned_decode=2,
        min_prefill=1,
        min_decode=1,
        now=100.0,
        tracker=fleet_autoscaling.AutoscalingState(),
    )
    assert plan.floor == 3
    assert plan.desired_total == 3
    assert plan.action == "hold"

    # 2 pinned prefill + 2 active swing (4 total) with min_decode=1 scales down to floor 3, not 2.
    plan_prefill, _ = fleet_autoscaling.plan_scale_step(
        state,
        settings,
        active_total=4,
        pinned_total=2,
        pinned_prefill=2,
        pinned_decode=0,
        min_prefill=1,
        min_decode=1,
        now=100.0,
        tracker=fleet_autoscaling.AutoscalingState(),
    )
    assert plan_prefill.floor == 3
    assert plan_prefill.desired_total == 3
    assert plan_prefill.action == "scale_in"
