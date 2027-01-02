"""Tests for the `status` report of a fleet against its fleet file and its routers."""

from __future__ import annotations

import pytest

from narwhal.fleet.actions import status

from .conftest import HOLDER, STANDBY


@pytest.mark.anyio
async def test_a_fleet_that_matches_its_file_with_a_standby_is_ok(fleet, client, configured):
    found = await status(client, configured, timeout_s=1.0)

    assert (found["outcome"], found["error"], found["router"]) == ("ok", None, HOLDER)
    assert found["lease"] == {"router": HOLDER, "epoch": 3, "holder": "r0"}
    assert found["differences"] == []
    assert [(r["url"], r["ready"]) for r in found["routers"]] == [(HOLDER, True), (STANDBY, False)]
    assert [
        (row["engine"], row["role"], row["state"]) for row in found["membership"]["engines"]
    ] == [
        ("p0", "prefill", "active"),
        ("d0", "decode", "active"),
    ]


@pytest.mark.anyio
async def test_status_reports_the_holder_when_the_other_router_never_answers(slow_client):
    found = await status(slow_client, None, timeout_s=1.0)

    assert (found["router"], found["outcome"]) == (HOLDER, "degraded")
    assert found["error"] == f"no router stands by to take over: {STANDBY} is no answer"


@pytest.mark.anyio
async def test_without_a_fleet_file_status_reports_no_differences(client):
    found = await status(client, None, timeout_s=1.0)

    assert (found["outcome"], found["differences"]) == ("ok", None)


@pytest.mark.anyio
async def test_the_role_comes_from_the_router_pools_after_a_role_switch(fleet, client):
    fleet.state["pools"] = {"prefill": ["p0", "d0"], "decode": []}

    found = await status(client, None, timeout_s=1.0)

    assert [row["role"] for row in found["membership"]["engines"]] == ["prefill", "prefill"]


@pytest.mark.parametrize(
    ("change", "difference"),
    [
        (lambda f: f.membership["engines"].pop(), {"engine": "d0", "difference": "not_a_member"}),
        (
            lambda f: f.set("d0", state="drained", error="held"),
            {"engine": "d0", "difference": "drained", "error": "held"},
        ),
        (
            lambda f: f.set("d0", state="blocked", error="fabric", relaunch=True),
            {"engine": "d0", "difference": "blocked", "error": "fabric", "relaunch": True},
        ),
        (
            lambda f: f.state["ejected"].append("d0"),
            {"engine": "d0", "difference": "ejected", "error": None},
        ),
        (
            lambda f: f.state["quarantined"].append("d0"),
            {"engine": "d0", "difference": "quarantined", "error": None},
        ),
        (
            lambda f: f.set("x9", state="active"),
            {"engine": "x9", "difference": "not_in_fleet_file"},
        ),
    ],
    ids=["not-a-member", "drained", "blocked-needs-relaunch", "ejected", "quarantined", "extra"],
)
@pytest.mark.anyio
async def test_an_engine_that_differs_from_the_fleet_file_degrades_the_fleet(
    fleet, client, configured, change, difference
):
    change(fleet)

    found = await status(client, configured, timeout_s=1.0)

    assert found["outcome"] == "degraded"
    assert found["differences"] == [difference]


@pytest.mark.anyio
async def test_a_lease_holder_that_is_not_ready_degrades_the_fleet(fleet, client):
    fleet.ready[HOLDER] = (503, {"reason": "whole-wave drain w1"})

    found = await status(client, None, timeout_s=1.0)

    assert found["outcome"] == "degraded"
    assert HOLDER in found["error"]
    assert "whole-wave drain w1" in found["error"]


@pytest.mark.parametrize(
    "standby",
    [
        lambda f: f.ready.__setitem__(STANDBY, (503, {"reason": "no fresh handoff"})),
        lambda f: f.down.add(STANDBY),
    ],
    ids=["blocked-takeover", "no-answer"],
)
@pytest.mark.anyio
async def test_a_pair_whose_other_router_does_not_stand_by_is_degraded(fleet, client, standby):
    standby(fleet)

    found = await status(client, None, timeout_s=1.0)

    assert found["outcome"] == "degraded"
    assert "no router stands by" in found["error"]
    assert STANDBY in found["error"]


@pytest.mark.anyio
async def test_a_single_router_needs_no_standby(fleet):
    found = await status(fleet.client(HOLDER), None, timeout_s=1.0)

    assert found["outcome"] == "ok"


@pytest.mark.parametrize(
    ("outage", "cause"),
    [
        (lambda f: setattr(f, "holder", None), "shadowing"),
        (lambda f: f.down.update(f.urls), "no router answered"),
        (lambda f: setattr(f, "state", []), "no JSON object"),
    ],
    ids=["no-holder", "no-answer", "not-an-object"],
)
@pytest.mark.anyio
async def test_status_fails_when_no_router_controls_the_fleet(fleet, client, outage, cause):
    outage(fleet)

    found = await status(client, None, timeout_s=0.02)

    assert (found["outcome"], found["router"]) == ("failed", None)
    assert cause in found["error"]
    assert len(found["routers"]) == 2


@pytest.mark.anyio
async def test_status_reports_wave_state_members_and_stop_readiness(fleet, client):
    idle = await status(client, None, timeout_s=1.0)
    assert idle["wave"] == {"id": "", "active": False, "members": [], "ready_to_stop": False}

    fleet.wave("p0", "d0", state="draining")
    fleet.ready[HOLDER] = (503, {"reason": "whole-wave drain w1"})
    draining = await status(client, None, timeout_s=1.0)

    fleet.wave("p0", "d0", state="drained")
    ready = await status(client, None, timeout_s=1.0)

    fleet.ready[HOLDER] = (200, {"ready": True, "controls_fleet": True})
    wave_while_ready = await status(client, None, timeout_s=1.0)

    assert draining["outcome"] == "degraded"
    assert draining["wave"] == {
        "id": "w1",
        "active": True,
        "members": ["d0", "p0"],
        "ready_to_stop": False,
    }
    assert ready["wave"] == {
        "id": "w1",
        "active": True,
        "members": ["d0", "p0"],
        "ready_to_stop": True,
    }
    assert wave_while_ready["outcome"] == "degraded"
    assert "whole-wave restart w1 is active" in (wave_while_ready["error"] or "")


@pytest.mark.anyio
async def test_status_surfaces_autoscaling_and_cordoned_engines_in_text_and_rich(
    fleet, client, capsys
):
    import io
    import re

    from rich.console import Console

    from narwhal.fleet import cli as fleet_cli

    fleet.state["autoscaling"] = {
        "enabled": True,
        "advisory": False,
        "min_engines": 2,
        "max_engines": 4,
        "active_total": 2,
        "desired_total": 3,
        "stabilization_remaining_s": 25.0,
    }
    found = await status(client, None, timeout_s=1.0)
    assert found["autoscaling"]["enabled"] is True
    assert found["autoscaling"]["lease_holder"] == "r0"

    found["cordoned"] = [{"iid": "d1", "node": "host-b", "warm_standby_path": "/mnt/ws"}]
    fleet_cli._print(found, console=None)
    plain = capsys.readouterr().out
    assert "d1: standby, cordoned, warm-standby, node host-b" in plain
    assert "Autoscaling: enabled  active 2/3 desired (2..4)" in plain
    assert "stabilizing 25s" in plain
    assert "lease r0" in plain

    buf_nc = io.StringIO()
    con_nc = Console(file=buf_nc, width=100, force_terminal=False, no_color=True, color_system=None)
    fleet_cli._print_status_rich(con_nc, found)
    rich_nc = buf_nc.getvalue()
    assert not re.search(r"\x1b\[[0-9;]*m", rich_nc)
    assert "[~standby]" in rich_nc
    assert "[~cordoned]" in rich_nc
    assert "[AUTOSCALE ON]" in rich_nc


@pytest.mark.anyio
async def test_status_forwards_router_cordoned_and_filters_live_engines(fleet, client):
    fleet.state["cordoned"] = [
        {"iid": "p0", "node": "host-a", "warm_standby_path": "/mnt/ws"},
        {"iid": "d9", "node": "host-z", "warm_standby_path": "/mnt/ws"},
    ]
    found = await status(client, None, timeout_s=1.0)
    assert [row["iid"] for row in found["cordoned"]] == ["d9"]
    assert found["cordoned"][0]["node"] == "host-z"


def test_ssh_status_decouples_corrupt_cordon_and_autoscaling_stores(
    narwhal_fleet, fleet, tmp_path, capsys
):
    import json
    import time

    from narwhal import command
    from narwhal.fleet import autoscaling as fleet_autoscaling
    from narwhal.fleet import warm_standby as fleet_warm_standby
    from tests.fleet.test_cli import HOLDER, _ssh_autoscale_fixture

    _ = (narwhal_fleet, fleet)
    fleet_file, run_dir = _ssh_autoscale_fixture(tmp_path)

    cordon_path = fleet_warm_standby.CordonStore(run_dir).path
    auto_path = fleet_autoscaling.AutoscalingStore(run_dir).path
    cordon_path.parent.mkdir(parents=True, exist_ok=True)
    cordon_path.write_text("{corrupt", encoding="utf-8")
    fleet_autoscaling.AutoscalingStore(run_dir).save(
        fleet_autoscaling.AutoscalingState(
            scale_down_since=time.time() - 20.0,
            in_flight=None,
            last_holder="r0",
        )
    )
    code = command.main(
        [
            "--format",
            "json",
            "fleet",
            "status",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert "cordoned" not in payload["data"]
    assert payload["data"]["autoscaling"]["enabled"] is True
    assert payload["data"]["autoscaling"]["stabilization_remaining_s"] > 0

    cordon_path.unlink()
    fleet_warm_standby.CordonStore(run_dir).record(
        fleet_warm_standby.CordonedEngine(
            iid="d9",
            role="engine-9",
            node="host-z",
            cordoned_at="2026-04-01T12:00:00Z",
            model_tree_sha256="a" * 64,
            warm_standby_path="/mnt/ws",
        )
    )
    auto_path.parent.mkdir(parents=True, exist_ok=True)
    auto_path.write_text("{corrupt", encoding="utf-8")
    code2 = command.main(
        [
            "--format",
            "json",
            "fleet",
            "status",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
        ]
    )
    assert code2 == 0
    payload2 = json.loads(capsys.readouterr().out)
    assert "autoscaling" not in payload2["data"]
    assert [row["iid"] for row in payload2["data"]["cordoned"]] == ["d9"]
    assert payload2["data"]["cordoned"][0]["warm_standby"] is True


@pytest.mark.anyio
async def test_status_sorts_multi_digit_active_and_cordoned_engines_naturally(
    fleet, client, capsys
):
    import io

    from rich.console import Console

    from narwhal.fleet import cli as fleet_cli

    fleet.state["pools"] = {"prefill": ["n1", "n10"], "decode": ["n2"]}
    fleet.membership["engines"] = [
        {"iid": "n1", "role": "prefill"},
        {"iid": "n10", "role": "prefill"},
        {"iid": "n2", "role": "decode"},
    ]
    fleet.state["cordoned"] = {"n12": {"node": "host-c"}, "n3": {"node": "host-b"}}

    found = await status(client, None, timeout_s=1.0)
    assert [row["iid"] for row in found["cordoned"]] == ["n3", "n12"]

    fleet_cli._print(found, console=None)
    plain_lines = [
        line.strip().split(":", 1)[0]
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("  n")
    ]
    assert plain_lines == ["n1", "n2", "n10", "n3", "n12"]

    buf = io.StringIO()
    rich_console = Console(
        file=buf, width=100, force_terminal=False, no_color=True, color_system=None
    )
    fleet_cli._print_status_rich(rich_console, found)
    rendered = buf.getvalue()
    positions = [rendered.index(name) for name in ("n1 ", "n2 ", "n10 ", "n3 ", "n12 ")]
    assert positions == sorted(positions)
