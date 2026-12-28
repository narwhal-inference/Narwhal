"""Tests for `narwhal fleet restart`: step order, step failures and pre-drain safety refusals."""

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
