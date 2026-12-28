"""Tests for `narwhal fleet restart`: step order, step failures and pre-drain safety refusals."""

from __future__ import annotations

import functools
import json
from types import SimpleNamespace

import httpx
import pytest

from narwhal import command
from narwhal.fleet import actions, cli
from narwhal.fleet import restart as fleet_restart
from narwhal.fleet.routers import RouterClient

from .conftest import HOLDER, TOKEN
from .test_cli import _passed_stage, _ssh_run


def _restart_run(
    tmp_path,
    *,
    policy: str = "individual",
    checked: dict | None = None,
    launch_plan: dict | None = None,
):
    """Create an SSH run directory with two engines and optional check or launch records."""
    engines = [
        {"iid": "n1", "url": "http://n1:8000", "role": "prefill"},
        {"iid": "n2", "url": "http://n2:8000", "role": "decode"},
    ]
    identity = {
        "host": "host-b",
        "container_id": "c0ffee123456" + "0" * 52,
        "started_at": "2026-01-01T00:00:00Z",
    }
    extra_stages = {
        "engine-start[engine-2]": {
            **_passed_stage("engine-start"),
            "scope": "engine",
            "instance": "engine-2",
            "directory": "stages/engine-start/engine-2/attempt-1",
            "products": {"engine_identity": identity},
            "processes": [{"name": "engine-2", **identity}],
        }
    }
    if checked is not None:
        extra_stages["engine-check[engine-2]"] = {
            **_passed_stage("engine-check"),
            "scope": "engine",
            "instance": "engine-2",
            "directory": "stages/engine-check/engine-2/attempt-1",
        }
    if launch_plan is not None:
        extra_stages["engine-prepare[engine-2]"] = {
            **_passed_stage("engine-prepare"),
            "scope": "engine",
            "instance": "engine-2",
            "directory": "stages/engine-prepare/engine-2/attempt-1",
        }
    fleet_file, run_dir = _ssh_run(tmp_path, engines, extra_stages=extra_stages)
    fleet_json = run_dir / "stages/fleet-limits/attempt-1/fleet.json"
    fleet_json.write_text(
        json.dumps(
            {
                "engines": engines,
                "recovery": {"engine_restart_policy": policy},
            }
        )
    )
    if checked is not None:
        check_dir = run_dir / "stages/engine-check/engine-2/attempt-1"
        check_dir.mkdir(parents=True, exist_ok=True)
        (check_dir / "checked.json").write_text(json.dumps(checked))
    if launch_plan is not None:
        prep_dir = run_dir / "stages/engine-prepare/engine-2/attempt-1"
        prep_dir.mkdir(parents=True, exist_ok=True)
        (prep_dir / "launch.json").write_text(json.dumps(launch_plan))
    return fleet_file, run_dir


def test_ssh_restart_drains_stops_starts_and_verifies_engine_in_placement(
    narwhal_fleet, fleet, tmp_path, monkeypatch, capsys
):
    fleet.membership["engines"] = [
        {"iid": "n1", "role": "prefill"},
        {"iid": "n2", "role": "decode"},
    ]
    fleet.state["pools"] = {"prefill": ["n1"], "decode": ["n2"]}
    fleet_file, run_dir = _restart_run(tmp_path)
    monkeypatch.setattr(cli, "_loaded", lambda args: {"NARWHAL_ROUTER_TOKEN": TOKEN})
    events: list[str] = []

    def fake_stop(directory, fleet_path, role):
        assert fleet.lifecycle["engines"]["n2"]["state"] == "drained"
        events.append(f"stop:{role}")
        return "host-b", None

    def fake_start(directory, fleet_path, role):
        events.append(f"start:{role}")
        fleet.set("n2", state="active", accepts_new=True)
        return "host-b"

    monkeypatch.setattr(fleet_restart, "stop_ssh_engine", fake_stop)
    monkeypatch.setattr(fleet_restart, "start_ssh_engine", fake_start)

    code = command.main(
        [
            "fleet",
            "restart",
            "n2",
            "--deadline",
            "120",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
        ]
    )

    out, err = capsys.readouterr()
    assert (code, err) == (0, "")
    assert events == ["stop:engine-2", "start:engine-2"]
    assert fleet.sent[0][1] == {"engines": ["n2"], "restart": True, "deadline_s": 120.0}
    lines = [line for line in out.splitlines() if line.startswith("restart ")]
    assert lines == [
        f"restart n2 drain at {HOLDER}: ok",
        "restart n2 stop on host-b: ok",
        "restart n2 start on host-b: ok",
        f"restart n2 readmit at {HOLDER}: ok",
    ]
    [logged] = (run_dir / "fleet/actions.jsonl").read_text().splitlines()
    saved = json.loads(logged)
    assert (saved["action"], saved["outcome"], saved["engines"]) == ("restart", "ok", ["n2"])
    assert [s["step"] for s in saved["steps"]] == ["drain", "stop", "start", "readmit"]


def test_ssh_restart_waits_for_ready_to_stop_before_stopping_container(
    narwhal_fleet, fleet, tmp_path, monkeypatch, capsys
):
    fleet.membership["engines"] = [
        {"iid": "n1", "role": "prefill"},
        {"iid": "n2", "role": "decode"},
    ]
    fleet.state["pools"] = {"prefill": ["n1"], "decode": ["n2"]}
    fleet_file, run_dir = _restart_run(tmp_path)
    monkeypatch.setattr(cli, "_loaded", lambda args: {"NARWHAL_ROUTER_TOKEN": TOKEN})
    monkeypatch.setattr(actions, "POLL_SECONDS", 0.01)
    polls = 0
    original_handle = fleet.handle

    def handle_with_pending_handoffs(request):
        nonlocal polls
        if request.method == "GET" and request.url.path == "/narwhal/lifecycle":
            rec = fleet.lifecycle["engines"].get("n1") or {}
            if rec.get("state") == "drained" and rec.get("ready_to_stop") is False:
                polls += 1
                if polls >= 3:
                    fleet.set("n1", state="drained", ready_to_stop=True, pending_handoffs=0)
        response = original_handle(request)
        if request.method == "POST" and request.url.path == "/narwhal/lifecycle/drain":
            fleet.set("n1", state="drained", ready_to_stop=False, pending_handoffs=1)
        return response

    transport = httpx.MockTransport(handle_with_pending_handoffs)
    monkeypatch.setattr(
        cli, "RouterClient", functools.partial(RouterClient, transport=transport, retry_s=0)
    )

    def fake_stop(directory, fleet_path, role):
        assert fleet.lifecycle["engines"]["n1"]["ready_to_stop"] is True
        return "host-a", None

    def fake_start(directory, fleet_path, role):
        fleet.set("n1", state="active", accepts_new=True)
        return "host-a"

    monkeypatch.setattr(fleet_restart, "stop_ssh_engine", fake_stop)
    monkeypatch.setattr(fleet_restart, "start_ssh_engine", fake_start)

    code = command.main(
        [
            "fleet",
            "restart",
            "n1",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
        ]
    )

    out, err = capsys.readouterr()
    assert (code, err) == (0, "")
    assert polls >= 2
    assert f"restart n1 readmit at {HOLDER}: ok" in out


@pytest.mark.parametrize(
    ("failing_step", "expected_continue"),
    [
        ("drain", "narwhal fleet restart n2"),
        ("stop", "narwhal fleet restart n2"),
        ("start", "narwhal deploy run"),
        ("readmit", "narwhal fleet readmit n2"),
    ],
)
def test_ssh_restart_stops_at_failed_step_with_exit_4_and_continuation_command(
    narwhal_fleet, fleet, tmp_path, monkeypatch, capsys, failing_step, expected_continue
):
    fleet.membership["engines"] = [
        {"iid": "n1", "role": "prefill"},
        {"iid": "n2", "role": "decode"},
    ]
    fleet.state["pools"] = {"prefill": ["n1"], "decode": ["n2"]}
    fleet_file, run_dir = _restart_run(tmp_path)
    monkeypatch.setattr(cli, "_loaded", lambda args: {"NARWHAL_ROUTER_TOKEN": TOKEN})
    ran: list[str] = []

    if failing_step == "drain":
        fleet.drains_to = "deadline_exceeded"

    def fake_stop(directory, fleet_path, role):
        ran.append("stop")
        if failing_step == "stop":
            raise RuntimeError("ssh connection lost")
        return "host-b", None

    def fake_start(directory, fleet_path, role):
        ran.append("start")
        if failing_step == "start":
            raise RuntimeError("engine-start[engine-2] failed: health check timed out")
        if failing_step == "readmit":
            fleet.set("n2", state="blocked", error="attestation mismatch", accepts_new=False)
        else:
            fleet.set("n2", state="active", accepts_new=True)
        return "host-b"

    monkeypatch.setattr(fleet_restart, "stop_ssh_engine", fake_stop)
    monkeypatch.setattr(fleet_restart, "start_ssh_engine", fake_start)

    code = command.main(
        [
            "fleet",
            "restart",
            "n2",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
        ]
    )

    out, err = capsys.readouterr()
    assert code == 4
    assert f"restart n2 {failing_step}" in out
    assert f"Continue with: {expected_continue}" in out
    assert failing_step in err or "failed" in err
    if failing_step == "drain":
        assert ran == []
    elif failing_step == "stop":
        assert ran == ["stop"]
    else:
        assert ran == ["stop", "start"]


@pytest.mark.parametrize("where", ["fleet-file", "live-router"])
def test_ssh_restart_refuses_whole_wave_policy_before_drain(
    narwhal_fleet, fleet, tmp_path, monkeypatch, capsys, where
):
    fleet.membership["engines"] = [
        {"iid": "n1", "role": "prefill"},
        {"iid": "n2", "role": "decode"},
    ]
    fleet_file, run_dir = _restart_run(
        tmp_path, policy="whole_wave" if where == "fleet-file" else "individual"
    )
    if where == "live-router":
        fleet.lifecycle["engine_restart_policy"] = "whole_wave"
    monkeypatch.setattr(cli, "_loaded", lambda args: {"NARWHAL_ROUTER_TOKEN": TOKEN})

    text_code = command.main(
        [
            "fleet",
            "restart",
            "n2",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
        ]
    )
    text_out, _ = capsys.readouterr()
    json_code = command.main(
        [
            "fleet",
            "restart",
            "n2",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
            "--format",
            "json",
        ]
    )
    json_result = json.loads(capsys.readouterr().out)

    assert text_code == 1
    assert "narwhal fleet drain --wave" in text_out
    assert fleet.sent == []
    assert (json_code, json_result["status"], json_result["exit_code"]) == (1, "failed_gate", 1)


@pytest.mark.parametrize(
    ("checked", "launch_plan"),
    [
        ({"peer_release": False}, None),
        (None, {"cuda_ipc_peers": True}),
    ],
    ids=["checked-peer-release-false", "launch-cuda-ipc-peers"],
)
def test_ssh_restart_refuses_cuda_ipc_shared_kv_host_before_drain(
    narwhal_fleet, fleet, tmp_path, monkeypatch, capsys, checked, launch_plan
):
    fleet.membership["engines"] = [
        {"iid": "n1", "role": "prefill"},
        {"iid": "n2", "role": "decode"},
    ]
    fleet_file, run_dir = _restart_run(tmp_path, checked=checked, launch_plan=launch_plan)
    monkeypatch.setattr(cli, "_loaded", lambda args: {"NARWHAL_ROUTER_TOKEN": TOKEN})

    code = command.main(
        [
            "fleet",
            "restart",
            "n2",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
        ]
    )

    out = capsys.readouterr().out
    assert code == 1
    assert "CUDA IPC" in out
    assert "narwhal fleet drain --wave" in out
    assert fleet.sent == []


def test_stop_ssh_engine_delegates_to_engines_remove_container(tmp_path, monkeypatch):
    from narwhal.deployment.ssh.target import deployment as stage_run
    from narwhal.deployment.ssh.target import engines as ssh_engines

    fleet_file, run_dir = _restart_run(tmp_path)
    removed = []
    fake_host = SimpleNamespace(id="host-b", roles=("engine-2",))

    monkeypatch.setattr(
        fleet_restart,
        "_load_ssh_deployment",
        lambda directory, path: SimpleNamespace(
            host=lambda host_id: fake_host,
            owner=lambda role: fake_host,
            live_ssh=lambda role: "fake-ssh",
        ),
    )
    monkeypatch.setattr(
        ssh_engines.Engines,
        "remove_container",
        staticmethod(
            lambda ssh, host, stage, identity, name: removed.append((host.id, name)) or "running"
        ),
    )

    host_id, reason = fleet_restart.stop_ssh_engine(run_dir, fleet_file, "engine-2")

    assert (host_id, reason) == ("host-b", None)
    assert removed == [("host-b", "engine-2")]
    _ = stage_run
