"""Tests for engine and router restarts, step failures, and pre-restart safety refusals."""

from __future__ import annotations

import functools
import json
from types import SimpleNamespace

import httpx
import pytest

from narwhal import command
from narwhal.deployment.pipeline import run_record
from narwhal.fleet import actions, cli
from narwhal.fleet import restart as fleet_restart
from narwhal.fleet.routers import RouterClient

from .conftest import HOLDER, STANDBY, TOKEN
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
        with run_record.locked(directory):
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
    from narwhal.deployment.pipeline.commands import stage_limit
    from narwhal.deployment.spec import fleet_spec
    from narwhal.deployment.ssh.target import deployment as stage_run
    from narwhal.deployment.ssh.target import engines as ssh_engines

    fleet_file, run_dir = _restart_run(tmp_path)
    removed = []
    seen_release_files = []
    fake_host = SimpleNamespace(id="host-b", roles=("engine-2",))
    manifest_file = tmp_path / "custom-manifest.json"
    manifest_file.write_text("{}")
    monkeypatch.setenv("NARWHAL_RELEASE_MANIFEST", str(manifest_file))

    def fake_load(*args, **kwargs):
        seen_release_files.append(kwargs.get("release_file"))
        return SimpleNamespace(env={}, release=None)

    monkeypatch.setattr(
        fleet_spec,
        "read_document",
        lambda p: {"spec": {"release": {"version": "0.66.0", "manifestSha256": "a" * 64}}},
    )
    monkeypatch.setattr(fleet_spec, "load", fake_load)
    monkeypatch.setattr(
        stage_run,
        "Deployment",
        lambda directory, env, release=None: SimpleNamespace(
            host=lambda host_id: fake_host,
            owner=lambda role: fake_host,
            live_ssh=lambda role: "fake-ssh",
        ),
    )

    def fake_remove(ssh, host, stage, identity, name):
        assert stage_limit({}, stage) > 0
        removed.append((host.id, stage, name))
        return "running"

    monkeypatch.setattr(
        ssh_engines.Engines,
        "remove_container",
        staticmethod(fake_remove),
    )

    host_id, reason = fleet_restart.stop_ssh_engine(run_dir, fleet_file, "engine-2")

    assert (host_id, reason) == ("host-b", None)
    assert removed == [("host-b", "down", "engine-2")]
    assert seen_release_files == [manifest_file]

    monkeypatch.setattr(
        ssh_engines.Engines,
        "remove_container",
        staticmethod(lambda ssh, host, stage, identity, name: "stopped"),
    )
    assert fleet_restart.stop_ssh_engine(run_dir, fleet_file, "engine-2") == (
        "host-b",
        "already stopped",
    )

    monkeypatch.setattr(
        ssh_engines.Engines,
        "remove_container",
        staticmethod(lambda ssh, host, stage, identity, name: None),
    )
    assert fleet_restart.stop_ssh_engine(run_dir, fleet_file, "engine-2") == (
        "host-b",
        "already stopped",
    )


def test_stop_ssh_engine_ignores_sibling_manifest_when_fleet_is_unpinned_or_mismatched(
    tmp_path, monkeypatch
):
    from narwhal.deployment.spec import fleet_spec
    from narwhal.deployment.ssh.target import deployment as stage_run
    from narwhal.deployment.ssh.target import engines as ssh_engines

    fleet_file, run_dir = _restart_run(tmp_path)
    (fleet_file.parent / "narwhal-release-manifest.json").write_text("{}")
    fake_host = SimpleNamespace(id="host-b", roles=("engine-2",))
    calls: list[tuple[bool, object]] = []

    monkeypatch.delenv("NARWHAL_RELEASE_MANIFEST", raising=False)
    monkeypatch.setattr(fleet_spec, "read_document", lambda p: {"spec": {}})

    def fake_load_unpinned(*args, **kwargs):
        calls.append((bool(kwargs.get("manifest")), kwargs.get("release_file")))
        if kwargs.get("release_file") is not None:
            raise ValueError("spec.release is unset")
        return SimpleNamespace(env={}, release=None)

    monkeypatch.setattr(fleet_spec, "load", fake_load_unpinned)
    monkeypatch.setattr(
        stage_run,
        "Deployment",
        lambda directory, env, release=None: SimpleNamespace(
            host=lambda host_id: fake_host,
            owner=lambda role: fake_host,
            live_ssh=lambda role: "fake-ssh",
        ),
    )
    monkeypatch.setattr(
        ssh_engines.Engines,
        "remove_container",
        staticmethod(lambda ssh, host, stage, identity, name: "running"),
    )

    host_id, reason = fleet_restart.stop_ssh_engine(run_dir, fleet_file, "engine-2")
    assert (host_id, reason) == ("host-b", None)
    assert calls == [(False, None)]

    calls.clear()
    monkeypatch.setattr(
        fleet_spec,
        "read_document",
        lambda p: {"spec": {"release": {"version": "0.66.0", "manifestSha256": "a" * 64}}},
    )

    def fake_load_mismatched(*args, **kwargs):
        calls.append((bool(kwargs.get("manifest")), kwargs.get("release_file")))
        if kwargs.get("release_file") is not None:
            raise ValueError("SHA-256 mismatch")
        return SimpleNamespace(env={}, release=None)

    monkeypatch.setattr(fleet_spec, "load", fake_load_mismatched)
    host_id, reason = fleet_restart.stop_ssh_engine(run_dir, fleet_file, "engine-2")
    assert (host_id, reason) == ("host-b", None)
    assert calls == [
        (True, fleet_file.parent / "narwhal-release-manifest.json"),
        (True, None),
    ]

    calls.clear()

    def fake_load_offline(*args, **kwargs):
        calls.append((bool(kwargs.get("manifest")), kwargs.get("release_file")))
        if kwargs.get("manifest"):
            raise ValueError("offline")
        return SimpleNamespace(env={}, release=None)

    monkeypatch.setattr(fleet_spec, "load", fake_load_offline)
    host_id, reason = fleet_restart.stop_ssh_engine(run_dir, fleet_file, "engine-2")
    assert (host_id, reason) == ("host-b", None)
    assert calls == [
        (True, fleet_file.parent / "narwhal-release-manifest.json"),
        (True, None),
        (False, None),
    ]

    explicit = tmp_path / "explicit.json"
    explicit.write_text("{}")
    monkeypatch.setenv("NARWHAL_RELEASE_MANIFEST", str(explicit))
    with pytest.raises(ValueError, match="offline"):
        fleet_restart.stop_ssh_engine(run_dir, fleet_file, "engine-2")


def test_default_fleet_file_continue_with_command_runs_without_usage_error(
    narwhal_fleet, fleet, tmp_path, monkeypatch, capsys
):
    import shlex

    fleet.membership["engines"] = [
        {"iid": "n1", "role": "prefill"},
        {"iid": "n2", "role": "decode"},
    ]
    _, run_dir = _restart_run(tmp_path, policy="whole_wave")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_loaded", lambda args: {"NARWHAL_ROUTER_TOKEN": TOKEN})

    code = command.main(
        [
            "fleet",
            "restart",
            "n2",
            "--fleet",
            "narwhal-fleet.yaml",
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
            "--format",
            "json",
        ]
    )
    doc = json.loads(capsys.readouterr().out)
    cont = doc["data"]["continue_with"]
    assert code == 1
    assert "--fleet" in cont

    fleet.wave("n1", "n2", state="drained")
    cont_argv = [*shlex.split(cont)[1:], "--router", HOLDER]
    cont_code = command.main(cont_argv)
    capsys.readouterr()
    assert cont_code == 0


@pytest.mark.parametrize(
    ("backend", "env_vars", "expect_refused"),
    [
        ("sglang", {"MOONCAKE_PROTOCOL": "tcp"}, False),
        ("sglang", {"MOONCAKE_PROTOCOL": "nvlink_intra"}, True),
        ("trtllm", {"UCX_CUDA_IPC_CACHE": "n"}, False),
        ("trtllm", {"UCX_CUDA_IPC_CACHE": "y"}, True),
    ],
)
def test_colocated_sglang_and_trtllm_launch_records_check_backend_roll_policy(
    tmp_path, backend, env_vars, expect_refused
):
    _, run_dir = _restart_run(
        tmp_path,
        launch_plan={"engine": backend, "cuda_ipc_peers": True},
    )
    record = run_record.read(run_dir)
    record["stages"]["roles[node-1]"] = {
        **_passed_stage("roles"),
        "scope": "host",
        "instance": "node-1",
        "directory": "stages/roles/node-1/attempt-1",
    }
    run_record.write(run_dir, record)
    host_dir = run_dir / "stages/roles/node-1/attempt-1/roles/node-1"
    host_dir.mkdir(parents=True, exist_ok=True)
    for idx in (1, 2):
        (host_dir / f"engine-launch.engine-{idx}.json").write_text(
            json.dumps(
                {
                    "gpu_ids": [f"GPU-{idx}"],
                    "environment": {"CUDA_VISIBLE_DEVICES": "GPU-1,GPU-2"},
                    "runtime": {"backend": backend, "environment": env_vars},
                    "transfer": {"gpu_tls": "cuda"},
                }
            )
        )

    _, refusal, needs_wave = fleet_restart.precheck_run(run_dir, "n2")

    if expect_refused:
        assert refusal != ""
        assert "narwhal fleet drain --wave" in refusal
        assert needs_wave is True
    else:
        assert (refusal, needs_wave) == ("", False)


@pytest.mark.parametrize("prior_kind", ["relaunch-blocked", "retry-blocked", "deadline-exceeded"])
def test_ssh_restart_recovers_blocked_and_deadline_exceeded_engines_without_409(
    narwhal_fleet, fleet, tmp_path, monkeypatch, capsys, prior_kind
):
    fleet.membership["engines"] = [
        {"iid": "n1", "role": "prefill"},
        {"iid": "n2", "role": "decode"},
    ]
    fleet.state["pools"] = {"prefill": ["n1"], "decode": []}
    fleet_file, run_dir = _restart_run(tmp_path)
    monkeypatch.setattr(cli, "_loaded", lambda args: {"NARWHAL_ROUTER_TOKEN": TOKEN})
    monkeypatch.setattr(actions, "POLL_SECONDS", 0.01)
    fleet.answers[("/narwhal/lifecycle/drain", "n2")] = (
        409,
        {"error": {"message": "lifecycle action already active for n2"}},
    )
    if prior_kind == "relaunch-blocked":
        fleet.set(
            "n2",
            state="blocked",
            accepts_new=False,
            restart_required=False,
            old_process_start=None,
            relaunch=True,
            resident={"prefill": 0, "decode": 1},
            pending_handoffs=0,
        )
    elif prior_kind == "retry-blocked":
        fleet.set(
            "n2",
            state="blocked",
            accepts_new=False,
            restart_required=True,
            old_process_start=100.0,
            resident={"prefill": 0, "decode": 0},
            pending_handoffs=0,
        )
    else:
        fleet.set(
            "n2",
            state="deadline_exceeded",
            accepts_new=False,
            restart_required=True,
            old_process_start=100.0,
            ready_to_stop=False,
            resident={"prefill": 0, "decode": 1},
            pending_handoffs=0,
        )

    polls = 0
    original_handle = fleet.handle

    def handle_progress(request):
        nonlocal polls
        if request.method == "GET" and request.url.path == "/narwhal/lifecycle":
            polls += 1
            if polls == 3:
                if prior_kind == "deadline-exceeded":
                    fleet.set(
                        "n2",
                        state="drained",
                        accepts_new=False,
                        restart_required=True,
                        old_process_start=100.0,
                        ready_to_stop=True,
                        resident={"prefill": 0, "decode": 0},
                        pending_handoffs=0,
                    )
                else:
                    fleet.lifecycle["engines"]["n2"]["resident"] = {"prefill": 0, "decode": 0}
        return original_handle(request)

    transport = httpx.MockTransport(handle_progress)
    monkeypatch.setattr(
        cli, "RouterClient", functools.partial(RouterClient, transport=transport, retry_s=0)
    )
    monkeypatch.setattr(fleet_restart, "stop_ssh_engine", lambda d, f, r: ("host-b", None))
    monkeypatch.setattr(
        fleet_restart,
        "start_ssh_engine",
        lambda d, f, r: (fleet.set("n2", state="active", accepts_new=True), "host-b")[1],
    )

    code = command.main(
        [
            "fleet",
            "restart",
            "n2",
            "--deadline",
            "30",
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
    assert fleet.sent == []
    assert f"restart n2 readmit at {HOLDER}: ok" in out


def test_ssh_restart_logs_failed_readmit_when_post_start_tunnel_raises_oserror(
    narwhal_fleet, fleet, tmp_path, monkeypatch, capsys
):
    import contextlib

    fleet.membership["engines"] = [
        {"iid": "n1", "role": "prefill"},
        {"iid": "n2", "role": "decode"},
    ]
    fleet_file, run_dir = _restart_run(tmp_path)
    monkeypatch.setattr(
        cli, "_loaded", lambda args: {"NARWHAL_ROUTER_TOKEN": TOKEN, "NARWHAL_ROUTER_URL": HOLDER}
    )
    monkeypatch.setattr(fleet_restart, "stop_ssh_engine", lambda d, f, r: ("host-b", None))
    monkeypatch.setattr(fleet_restart, "start_ssh_engine", lambda d, f, r: "host-b")

    calls = 0

    @contextlib.contextmanager
    def flaky_forwarded(env, logs):
        nonlocal calls
        calls += 1
        if calls >= 2:
            raise OSError("ssh control socket closed")
        yield SimpleNamespace(sockets=None, check=lambda: None)

    monkeypatch.setattr(cli, "forwarded", flaky_forwarded)

    code = command.main(
        [
            "fleet",
            "restart",
            "n2",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--format",
            "json",
        ]
    )

    doc = json.loads(capsys.readouterr().out)
    assert code == 4
    assert doc["data"]["outcome"] == "failed"
    assert doc["data"]["steps"][-1]["step"] == "readmit"
    assert "narwhal fleet readmit n2" in doc["data"]["continue_with"]
    [logged] = (run_dir / "fleet/actions.jsonl").read_text().splitlines()
    assert json.loads(logged)["action"] == "restart"


@pytest.mark.parametrize(
    ("role", "stopped_host", "after_holder", "after_epoch", "after_shadow"),
    [
        ("router", "host-a", STANDBY, 4, HOLDER),
        ("standby-router", "host-b", HOLDER, 3, STANDBY),
    ],
)
def test_ssh_restart_router_role_stops_starts_and_verifies_lease_and_shadowing(
    narwhal_fleet,
    fleet,
    tmp_path,
    monkeypatch,
    capsys,
    role,
    stopped_host,
    after_holder,
    after_epoch,
    after_shadow,
):
    fleet_file, run_dir = _restart_run(tmp_path)
    monkeypatch.setattr(cli, "_loaded", lambda args: {"NARWHAL_ROUTER_TOKEN": TOKEN})
    events: list[str] = []

    def fake_stop_router(directory, fleet_path, target_role):
        events.append(f"stop:{target_role}")
        if target_role == "router":
            fleet.holder = STANDBY
            fleet.state["ha"] = {"epoch": 4, "holder": "r1"}
            fleet.down.add(HOLDER)
        else:
            fleet.down.add(STANDBY)
        return stopped_host, None

    def fake_start_router(directory, fleet_path, target_role):
        events.append(f"start:{target_role}")
        fleet.down.clear()
        return stopped_host

    monkeypatch.setattr(fleet_restart, "stop_ssh_router", fake_stop_router)
    monkeypatch.setattr(fleet_restart, "start_ssh_router", fake_start_router)

    code = command.main(
        [
            "fleet",
            "restart",
            "--role",
            role,
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
            "--router",
            STANDBY,
        ]
    )

    out, err = capsys.readouterr()
    assert (code, err) == (0, "")
    assert events == [f"stop:{role}", f"start:{role}"]
    lines = [line for line in out.splitlines() if line.startswith("restart ")]
    assert lines[0] == f"restart {role} stop on {stopped_host}: ok"
    assert lines[1] == f"restart {role} start on {stopped_host}: ok"
    assert lines[2].startswith(f"restart {role} verify at {after_holder}: ok")
    assert f"epoch {after_epoch}" in lines[2]
    assert f"{after_shadow} shadowing" in lines[2]
    [logged] = (run_dir / "fleet/actions.jsonl").read_text().splitlines()
    saved = json.loads(logged)
    assert (saved["action"], saved["outcome"], saved["role"]) == ("restart", "ok", role)
    assert (saved["router"], saved["shadowing"]) == (after_holder, after_shadow)
    assert saved["lease"]["epoch"] == after_epoch


@pytest.mark.parametrize(
    ("role", "setup_unready"),
    [
        ("router", lambda flt: flt.down.add(STANDBY)),
        (
            "router",
            lambda flt: flt.ready.__setitem__(STANDBY, (503, {"reason": "no fresh handoff"})),
        ),
        (
            "standby-router",
            lambda flt: flt.ready.__setitem__(HOLDER, (503, {"reason": "draining"})),
        ),
    ],
    ids=["standby-down", "standby-not-shadowing", "holder-not-ready"],
)
def test_ssh_restart_router_pair_refuses_when_other_router_is_not_ready(
    narwhal_fleet, fleet, tmp_path, monkeypatch, capsys, role, setup_unready
):
    fleet_file, run_dir = _restart_run(tmp_path)
    monkeypatch.setattr(cli, "_loaded", lambda args: {"NARWHAL_ROUTER_TOKEN": TOKEN})
    setup_unready(fleet)
    stopped: list[str] = []
    monkeypatch.setattr(
        fleet_restart,
        "stop_ssh_router",
        lambda directory, fleet_path, target_role: stopped.append(target_role) or ("host-a", None),
    )

    code = command.main(
        [
            "fleet",
            "restart",
            "--role",
            role,
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
            "--router",
            STANDBY,
        ]
    )

    out, _ = capsys.readouterr()
    assert code == 1
    assert stopped == []
    assert f"restart {role} precheck" in out
    assert "refused" in out


def test_ssh_restart_single_router_requires_allow_outage_and_warns_before_stop(
    narwhal_fleet, fleet, tmp_path, monkeypatch, capsys
):
    fleet_file, run_dir = _restart_run(tmp_path)
    monkeypatch.setattr(cli, "_loaded", lambda args: {"NARWHAL_ROUTER_TOKEN": TOKEN})
    events: list[str] = []

    def fake_stop_router(directory, fleet_path, target_role):
        err_so_far = capsys.readouterr().err
        assert "warning:" in err_so_far
        events.append(f"stop:{target_role}:{err_so_far.strip()}")
        fleet.down.add(HOLDER)
        return "host-a", None

    def fake_start_router(directory, fleet_path, target_role):
        events.append(f"start:{target_role}")
        fleet.down.clear()
        return "host-a"

    monkeypatch.setattr(fleet_restart, "stop_ssh_router", fake_stop_router)
    monkeypatch.setattr(fleet_restart, "start_ssh_router", fake_start_router)

    refused_code = command.main(
        [
            "fleet",
            "restart",
            "--role",
            "router",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
        ]
    )
    refused_out, _ = capsys.readouterr()
    assert refused_code == 1
    assert "--allow-outage" in refused_out
    assert events == []

    no_standby_code = command.main(
        [
            "fleet",
            "restart",
            "--role",
            "standby-router",
            "--allow-outage",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
        ]
    )
    capsys.readouterr()
    assert no_standby_code == 1
    assert events == []

    ok_code = command.main(
        [
            "fleet",
            "restart",
            "--role",
            "router",
            "--allow-outage",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
        ]
    )
    ok_out, ok_err = capsys.readouterr()
    assert (ok_code, ok_err) == (0, "")
    assert len(events) == 2
    assert events[0].startswith("stop:router:narwhal: fleet restart: warning:")
    assert f"restart router verify at {HOLDER}: ok" in ok_out


@pytest.mark.parametrize(
    ("failing_step", "expected_continue"),
    [
        ("stop", "narwhal fleet restart --role router"),
        ("start", "narwhal deploy run"),
        ("verify", "narwhal fleet status"),
    ],
)
def test_ssh_restart_router_stops_at_failed_step_with_exit_4_and_continuation_command(
    narwhal_fleet, fleet, tmp_path, monkeypatch, capsys, failing_step, expected_continue
):
    fleet_file, run_dir = _restart_run(tmp_path)
    monkeypatch.setattr(cli, "_loaded", lambda args: {"NARWHAL_ROUTER_TOKEN": TOKEN})
    monkeypatch.setattr(fleet_restart, "VERIFY_SECONDS", 0.05)
    monkeypatch.setattr(actions, "POLL_SECONDS", 0.01)
    ran: list[str] = []

    def fake_stop_router(directory, fleet_path, target_role):
        ran.append("stop")
        if failing_step == "stop":
            raise RuntimeError("ssh connection lost")
        return "host-a", None

    def fake_start_router(directory, fleet_path, target_role):
        ran.append("start")
        if failing_step == "start":
            raise RuntimeError("router-start[host-a] failed: port in use")
        if failing_step == "verify":
            fleet.ready[STANDBY] = (503, {"reason": "no fresh handoff"})
        return "host-a"

    monkeypatch.setattr(fleet_restart, "stop_ssh_router", fake_stop_router)
    monkeypatch.setattr(fleet_restart, "start_ssh_router", fake_start_router)

    code = command.main(
        [
            "fleet",
            "restart",
            "--role",
            "router",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
            "--router",
            STANDBY,
        ]
    )

    out, err = capsys.readouterr()
    assert code == 4
    assert f"restart router {failing_step}" in out
    assert f"Continue with: {expected_continue}" in out
    assert failing_step in err or "failed" in err
    if failing_step == "stop":
        assert ran == ["stop"]
    else:
        assert ran == ["stop", "start"]


@pytest.mark.parametrize(
    "extra_argv",
    [
        ["--router", HOLDER],
        ["n2", "--role", "router", "--router", HOLDER],
        ["--role", "router", "--deadline", "60", "--router", HOLDER],
        ["n2", "--allow-outage", "--router", HOLDER],
        ["--role", "router", "--target", "local"],
    ],
    ids=[
        "neither",
        "both",
        "deadline-with-role",
        "allow-outage-with-engine",
        "local-target-with-role",
    ],
)
def test_restart_cli_rejects_invalid_role_and_engine_combinations(
    tmp_path, monkeypatch, capsys, extra_argv
):
    fleet_file, run_dir = _restart_run(tmp_path)
    monkeypatch.setattr(cli, "_loaded", lambda args: {"NARWHAL_ROUTER_TOKEN": TOKEN})

    try:
        code = command.main(
            [
                "fleet",
                "restart",
                *extra_argv,
                "--fleet",
                str(fleet_file),
                "--run",
                str(run_dir),
            ]
        )
    except SystemExit as exc:
        code = int(exc.code) if isinstance(exc.code, int) else 1

    capsys.readouterr()
    assert code == 2


def test_kubernetes_cli_restart_role_passes_role_and_names_0_66_0_on_stale_controller(
    monkeypatch, capsys
):
    from narwhal.deployment.kubernetes import cli as kubernetes_cli
    from narwhal.deployment.kubernetes import fleet as kubernetes_fleet

    captured: list[dict] = []

    def fake_request(self, verb, engines, deadline_s, timeout_s, entry=None, **kwargs):
        captured.append({"verb": verb, "engines": list(engines), "kwargs": kwargs})
        req = kubernetes_fleet.Request("a" * 32, verb, tuple(engines), deadline_s, **kwargs)
        doc = {
            "action": "restart",
            "role": kwargs.get("role"),
            "engines": [],
            "router": STANDBY,
            "shadowing": HOLDER,
            "lease": {"router": STANDBY, "epoch": 4, "holder": "router-1"},
            "outcome": "ok",
            "steps": [
                {"step": "stop", "role": "router", "pod": "router-0", "outcome": "ok"},
                {"step": "start", "role": "router", "pod": "router-0", "outcome": "ok"},
                {
                    "step": "verify",
                    "role": "router",
                    "router": STANDBY,
                    "outcome": "ok",
                    "reason": f"lease epoch 4, {HOLDER} shadowing",
                },
            ],
            "error": None,
        }
        return req, doc

    monkeypatch.setattr(kubernetes_cli.Session, "fleet_request", fake_request)
    ok_code = command.main(
        ["fleet", "restart", "--role", "router", "--target", "kubernetes", "--namespace", "ns"]
    )
    ok_out = capsys.readouterr().out
    assert ok_code == 0
    assert captured == [{"verb": "restart", "engines": [], "kwargs": {"role": "router"}}]
    assert "restart router stop (router-0): ok" in ok_out
    assert "restart router start (router-0): ok" in ok_out
    assert f"restart router verify at {STANDBY}: ok (lease epoch 4, {HOLDER} shadowing)" in ok_out


def test_stop_ssh_router_delegates_to_supervised_containers(tmp_path, monkeypatch):
    from narwhal.deployment.pipeline import supervision
    from narwhal.deployment.pipeline.commands import stage_limit

    fleet_file, run_dir = _restart_run(tmp_path)
    record = json.loads((run_dir / "run.json").read_text())
    router_ident = {
        "host": "host-a",
        "kind": supervision.DockerContainer.kind,
        "container": f"narwhal-{record['run_id']}-router",
        "container_id": "a1b2c3d4e5f6" + "0" * 52,
        "image_id": "sha256:" + "4" * 64,
        "started_at": "2026-01-01T00:00:00Z",
        "restarts": 0,
    }
    record["stages"]["router-start[host-a]"] = {
        **_passed_stage("router-start"),
        "scope": "R",
        "instance": "host-a",
        "directory": "stages/router-start/host-a/attempt-1",
        "products": {"router_identity": router_ident},
        "processes": [{"name": "router", **router_ident}],
    }
    (run_dir / "run.json").write_text(json.dumps(record))

    actions_called: list[str] = []
    seen_stages: list[str] = []
    fake_host = SimpleNamespace(id="host-a", roles=("router",))

    class FakeUnits:
        def stop(self, identity):
            actions_called.append(f"stop:{identity.container}")
            return True

        def discard(self, name):
            actions_called.append(f"discard:{name}")
            return False

    def make_supervisor(_ssh, _host, stage, _run_id):
        assert stage_limit({}, stage) > 0
        seen_stages.append(stage)
        return FakeUnits()

    monkeypatch.setattr(
        fleet_restart,
        "_load_ssh_deployment",
        lambda directory, path: SimpleNamespace(
            owner=lambda role: fake_host,
            live_ssh=lambda role: "fake-ssh",
            supervised=SimpleNamespace(supervisor=make_supervisor),
        ),
    )

    host_id, reason = fleet_restart.stop_ssh_router(run_dir, fleet_file, "router")

    assert (host_id, reason) == ("host-a", None)
    assert seen_stages == ["down"]
    assert actions_called == [f"stop:narwhal-{record['run_id']}-router", "discard:router"]


def test_kubernetes_session_fleet_request_names_0_66_0_when_controller_rejects_role(
    tmp_path, monkeypatch
):
    from narwhal.deployment.kubernetes import cli as kubernetes_cli

    stale_error = (
        "narwhal.ai/fleet-request holds only nonce, verb, engines, deadlineS, entry and wave"
    )
    last_nonce = ""

    class FakeWorkstation:
        def annotate(self, _kind, _name, annotations):
            nonlocal last_nonce
            req = json.loads(next(iter(annotations.values())))
            last_nonce = req["nonce"]
            return {}

        def get(self, _kind, _name):
            return {
                "metadata": {"name": "fleet", "uid": "11111111-1111-1111-1111-111111111111"},
                "status": {
                    "fleetRequests": [
                        {"nonce": last_nonce, "verb": "restart", "error": stale_error}
                    ]
                },
            }

    monkeypatch.setattr(kubernetes_cli, "connect", lambda _env, _logs: FakeWorkstation())
    session = kubernetes_cli.Session(
        tmp_path,
        {"NARWHAL_KUBERNETES_NAMESPACE": "ns"},
    )
    with pytest.raises(kubernetes_cli.FleetRequestError, match=r"restart --role.*0\.66\.0"):
        session.fleet_request("restart", (), None, 30.0, role="router")


def test_run_ssh_deploy_clamps_recorded_until_at_least_to_router_start(tmp_path, monkeypatch):
    from narwhal.deployment.ssh.target import deployment as stage_run

    fleet_file, run_dir = _restart_run(tmp_path)
    record = json.loads((run_dir / "run.json").read_text())
    record["until"] = "preflight"
    (run_dir / "run.json").write_text(json.dumps(record))

    seen_until: list[str] = []
    fake_deployment = SimpleNamespace(
        env={},
        announce=None,
        reporter=None,
        runner=lambda: SimpleNamespace(
            run=lambda _inputs, *, until, reuse_from: seen_until.append(until)
        ),
    )
    monkeypatch.setattr(fleet_restart, "_load_ssh_deployment", lambda _d, _f: fake_deployment)
    monkeypatch.setattr(stage_run, "inputs", lambda _env: {})
    monkeypatch.setattr(stage_run, "newest_earlier_run", lambda _d, _env: None)

    fleet_restart._run_ssh_deploy(run_dir, fleet_file)

    assert seen_until == ["router-start"]


def test_ssh_restart_tty_renders_live_step_strip_drain_bar_rich_table_and_notify(
    narwhal_fleet, fleet, tmp_path, monkeypatch, capsys
):
    import io

    from rich.console import Console

    class _TTYBuffer(io.StringIO):
        def isatty(self) -> bool:
            return True

    fleet.membership["engines"] = [
        {"iid": "n1", "role": "prefill"},
        {"iid": "n2", "role": "decode"},
    ]
    fleet.state["pools"] = {"prefill": ["n1"], "decode": ["n2"]}
    from pathlib import Path as _Path

    from narwhal.files import write_private

    fleet_file, run_dir = _restart_run(tmp_path)
    layout_yaml = _Path(__file__).resolve().parents[2] / "deploy/layouts/ssh/fleet.yaml"
    fleet_file.write_text(layout_yaml.read_text(encoding="utf-8"))
    (tmp_path / "ssh.known_hosts").write_text("host-a ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIA==\n")
    write_private(
        tmp_path / "narwhal-fleet-secrets.yaml",
        f"routerToken: {TOKEN}\nattestationKey: {'b' * 64}\nengineKey: {'c' * 64}\n".encode(),
    )
    monkeypatch.setattr(actions, "POLL_SECONDS", 0.005)
    monkeypatch.setenv("NARWHAL_NOTIFY", "bell")
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("NO_COLOR", raising=False)

    polls = 0
    original_handle = fleet.handle

    def handle_with_inflight(request: httpx.Request) -> httpx.Response:
        nonlocal polls
        if request.method == "GET" and request.url.path == "/narwhal/lifecycle":
            rec = fleet.lifecycle["engines"].get("n2") or {}
            if rec.get("ready_to_stop") is False:
                polls += 1
                if polls >= 2:
                    fleet.set("n2", state="drained", ready_to_stop=True, pending_handoffs=0)
        response = original_handle(request)
        if request.method == "POST" and request.url.path == "/narwhal/lifecycle/drain":
            fleet.set("n2", state="drained", ready_to_stop=False, pending_handoffs=2)
        return response

    transport = httpx.MockTransport(handle_with_inflight)
    monkeypatch.setattr(
        cli, "RouterClient", functools.partial(RouterClient, transport=transport, retry_s=0)
    )
    monkeypatch.setattr(fleet_restart, "stop_ssh_engine", lambda d, f, r: ("host-b", None))

    def fake_start(directory, fleet_path, role):
        fleet.set("n2", state="active", accepts_new=True)
        return "host-b"

    monkeypatch.setattr(fleet_restart, "start_ssh_engine", fake_start)

    tty_out = _TTYBuffer()
    tty_console = Console(file=tty_out, force_terminal=True, color_system="truecolor", width=110)
    monkeypatch.setattr(
        cli,
        "interactive_console",
        lambda *, json=False: None if json else tty_console,
    )

    seen_steps: list[tuple[str, str]] = []
    seen_ticks: list[int] = []
    orig_progress = cli.FleetLiveView.on_progress
    orig_tick = cli.FleetLiveView.on_drain_tick

    def record_progress(self, step: actions.StepProgress) -> None:
        seen_steps.append((step.step, step.state))
        orig_progress(self, step)

    def record_tick(self, tick: actions.DrainTick) -> None:
        seen_ticks.append(tick.in_flight)
        orig_tick(self, tick)

    monkeypatch.setattr(cli.FleetLiveView, "on_progress", record_progress)
    monkeypatch.setattr(cli.FleetLiveView, "on_drain_tick", record_tick)

    code = command.main(
        [
            "fleet",
            "restart",
            "n2",
            "--deadline",
            "90",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
        ]
    )

    raw_out, raw_err = capsys.readouterr()
    rendered = tty_out.getvalue()
    assert (code, raw_out, raw_err) == (0, "", "")
    assert ("drain", "running") in seen_steps
    assert ("drain", "ok") in seen_steps
    assert ("stop", "ok") in seen_steps
    assert ("start", "ok") in seen_steps
    assert ("readmit", "ok") in seen_steps
    assert 2 in seen_ticks
    assert "Target" in rendered
    assert "Step" in rendered
    assert "Location" in rendered
    for step_name in ("drain", "stop", "start", "readmit"):
        assert step_name in rendered
    assert "╭" not in rendered
    assert "╰" not in rendered
    assert "\a" in rendered


def test_kubernetes_router_restart_with_color_always_renders_rich_table(monkeypatch, capsys):
    from narwhal.deployment.kubernetes import cli as kubernetes_cli
    from narwhal.deployment.kubernetes import fleet as kubernetes_fleet

    def fake_request(self, verb, engines, deadline_s, timeout_s, **kwargs):
        req = kubernetes_fleet.Request(
            "0" * 32, verb, tuple(engines), deadline_s, role=kwargs.get("role")
        )
        doc = {
            "action": "restart",
            "role": "standby-router",
            "engines": [],
            "router": HOLDER,
            "outcome": "ok",
            "steps": [
                {"step": "stop", "role": "standby-router", "pod": "router-1", "outcome": "ok"},
                {"step": "start", "role": "standby-router", "pod": "router-1", "outcome": "ok"},
                {
                    "step": "verify",
                    "role": "standby-router",
                    "router": HOLDER,
                    "outcome": "ok",
                    "reason": f"lease epoch 3, {STANDBY} shadowing",
                },
            ],
            "error": None,
        }
        return req, doc

    monkeypatch.setattr(kubernetes_cli.Session, "fleet_request", fake_request)
    code = command.main(
        [
            "--color",
            "always",
            "fleet",
            "restart",
            "--role",
            "standby-router",
            "--target",
            "kubernetes",
            "--namespace",
            "ns",
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "Target" in out
    assert "standby-router" in out
    assert "stop" in out
    assert "start" in out
    assert "verify" in out
    assert "╭" not in out
    assert "╰" not in out
