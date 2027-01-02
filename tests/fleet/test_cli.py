"""Tests for the output, exit statuses and options of `narwhal fleet`."""

from __future__ import annotations

import argparse
import functools
import json

import httpx
import pytest

from narwhal import command
from narwhal.deployment.pipeline import run_record
from narwhal.fleet import cli
from narwhal.fleet.cli import relaunch_hint
from narwhal.fleet.routers import RouterClient

from .conftest import HOLDER, STANDBY, TOKEN

DRAIN = "/narwhal/lifecycle/drain"
JOIN = "/narwhal/engines"


def test_status_prints_the_routers_the_members_and_the_lease(
    narwhal_fleet, fleet, monkeypatch, capsys
):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    fleet.state["ejected"].append("d0")

    status = narwhal_fleet("status")

    out = capsys.readouterr().out
    assert status == 0
    assert f"Router {HOLDER}: holds the lease, ready" in out
    assert f"Router {STANDBY}: not ready (shadowing)" in out
    assert "Lease epoch 3; membership generation 1" in out
    assert "d0: decode, active, out of placement, ejected" in out


def test_status_names_a_drain_once_in_the_state(narwhal_fleet, fleet, monkeypatch, capsys):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    fleet.state["draining"].append("d0")
    fleet.set("d0", state="drained", accepts_new=False)

    narwhal_fleet("status")

    assert "d0: decode, drained, out of placement\n" in capsys.readouterr().out


def test_status_prints_next_build_for_engines_on_an_accepted_next_build(
    narwhal_fleet, fleet, monkeypatch, capsys
):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    fleet.state["membership"] = {"builds": {"p0": "current", "d0": "next"}}

    status = narwhal_fleet("status")

    out = capsys.readouterr().out
    assert status == 0
    assert "d0: decode, active, in placement, next build" in out
    assert "p0: prefill, active, in placement\n" in out


@pytest.mark.parametrize(
    ("doc", "named"),
    [
        (
            {"target": "ssh", "fleet": "narwhal-fleet.yaml", "run": "/runs/r1"},
            "narwhal fleet restart d0 --fleet narwhal-fleet.yaml --run /runs/r1",
        ),
        (
            {"target": "ssh", "run": "/runs/r1"},
            "narwhal fleet restart d0.",
        ),
        (
            {"target": "kubernetes", "run": "/runs/r1"},
            "narwhal fleet restart d0 --target kubernetes",
        ),
        (
            {"target": "local", "run": "/runs/dev"},
            "narwhal deploy down --target local --run /runs/dev",
        ),
    ],
)
def test_relaunch_hint_names_what_restarts_the_engine_on_each_target(doc, named):
    assert named in relaunch_hint(doc, "d0")


@pytest.mark.parametrize(
    ("scenario", "argv", "outcome"),
    [
        (lambda f: None, ["status"], ("success", 0, None)),
        (
            lambda f: f.ready.__setitem__(HOLDER, (503, {"reason": "whole-wave drain w1"})),
            ["status"],
            ("degraded", 3, "fleet_differs"),
        ),
        (
            lambda f: f.answers.__setitem__((DRAIN, "d0"), (409, {"error": "busy"})),
            ["drain", "d0"],
            ("failed_gate", 1, "router_refused"),
        ),
        (lambda f: f.down.update(f.urls), ["status"], ("error", 4, "no_controller")),
        (
            lambda f: f.answers.__setitem__((DRAIN, "d0"), httpx.ReadError("connection reset")),
            ["drain", "d0"],
            ("error", 4, "operation_failed"),
        ),
    ],
    ids=["ok", "degraded", "refused", "no-router", "no-answer"],
)
def test_each_outcome_has_its_documented_status_exit_code_and_error_code(
    narwhal_fleet, fleet, monkeypatch, capsys, scenario, argv, outcome
):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    scenario(fleet)

    status = narwhal_fleet(*argv, "--format", "json")

    result = json.loads(capsys.readouterr().out)
    codes = [error["code"] for error in result["errors"]]
    assert (result["status"], status, codes[0] if codes else None) == outcome
    assert result["operation"] == f"fleet {argv[0]}"


def test_a_drain_carries_the_control_token_and_reports_a_refusal_on_stderr(
    narwhal_fleet, fleet, monkeypatch, capsys
):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    fleet.answers[DRAIN, "d0"] = (409, {"error": "engine_contract incomplete"})

    status = narwhal_fleet("drain", "d0")

    out, err = capsys.readouterr()
    assert status == 1
    assert fleet.sent[0][2] == f"Bearer {TOKEN}"
    assert f"drain d0 at {HOLDER}: refused" in out
    assert "narwhal: fleet drain:" in err
    assert "engine_contract incomplete" in err


def test_drain_wave_prints_503_warning_on_stderr_and_drains_all_members(
    narwhal_fleet, fleet, monkeypatch, capsys
):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)

    code = narwhal_fleet("drain", "--wave", "--deadline", "86400")

    out, err = capsys.readouterr()
    assert code == 0
    assert "HTTP 503" in err
    assert "until every engine rejoins placement" in err
    assert f"drain p0 at {HOLDER}: ok" in out
    assert f"drain d0 at {HOLDER}: ok" in out
    assert fleet.sent[0][1] == {"wave": True, "deadline_s": 86400.0}


def test_drain_wave_wait_exits_0_when_ready_to_stop_and_3_when_past_deadline(
    narwhal_fleet, fleet, monkeypatch, capsys
):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    monkeypatch.setattr(cli.actions, "POLL_SECONDS", 0.005)
    fleet.wave_polls = 2

    ok_code = narwhal_fleet("drain", "--wave", "--wait")
    ok_out, ok_err = capsys.readouterr()

    fleet.drains_to = "deadline_exceeded"
    fleet.wave_polls = 1
    degraded_code = narwhal_fleet("drain", "--wave", "--wait", "--format", "json")
    degraded_out, degraded_err = capsys.readouterr()
    degraded_result = json.loads(degraded_out)

    assert ok_code == 0
    assert "HTTP 503" in ok_err
    assert f"drain p0 at {HOLDER}: ok" in ok_out
    assert (
        degraded_code,
        degraded_result["status"],
        degraded_result["exit_code"],
        degraded_result["errors"][0]["code"],
    ) == (3, "degraded", 3, "fleet_differs")
    assert "HTTP 503" in degraded_err


def test_status_prints_active_wave_members_and_stop_readiness_in_text_and_json(
    narwhal_fleet, fleet, monkeypatch, capsys
):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    fleet.wave("p0", "d0", state="drained")
    fleet.ready[HOLDER] = (503, {"reason": "whole-wave drain w1"})

    text_code = narwhal_fleet("status")
    text_out = capsys.readouterr().out
    json_code = narwhal_fleet("status", "--format", "json")
    json_result = json.loads(capsys.readouterr().out)

    assert text_code == 3
    assert "Wave w1: active, ready to stop; members: d0, p0" in text_out
    assert json_code == 3
    assert json_result["data"]["wave"] == {
        "id": "w1",
        "active": True,
        "members": ["d0", "p0"],
        "ready_to_stop": True,
    }


def test_drain_empty_positional_with_wave_exits_2_via_argparse(
    narwhal_fleet, fleet, monkeypatch, capsys
):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)

    import argparse

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    cli.add_commands(sub)
    with pytest.raises(SystemExit) as caught:
        parser.parse_args(["fleet", "drain", "", "--wave"])

    assert caught.value.code == 2
    assert "not allowed with argument ENGINE" in capsys.readouterr().err


def test_kubernetes_drain_wave_warns_on_stderr_and_sends_wave_request(monkeypatch, capsys):
    from narwhal.deployment.kubernetes import cli as kubernetes_cli
    from narwhal.deployment.kubernetes import fleet as kubernetes_fleet

    captured = []

    def fake_request(self, verb, engines, deadline_s, timeout_s, entry=None, wave=False):
        captured.append((verb, engines, deadline_s, wave))
        req = kubernetes_fleet.Request("0" * 32, verb, tuple(engines), deadline_s, entry, wave=wave)
        doc = {
            "action": "drain",
            "wave": True,
            "engines": ["n1", "n2"],
            "router": HOLDER,
            "outcome": "ok",
            "changes": [
                {"action": "drain", "engine": "n1", "router": HOLDER, "outcome": "ok"},
                {"action": "drain", "engine": "n2", "router": HOLDER, "outcome": "ok"},
            ],
            "error": None,
        }
        return req, doc

    monkeypatch.setattr(kubernetes_cli.Session, "fleet_request", fake_request)

    code = command.main(
        [
            "fleet",
            "drain",
            "--wave",
            "--deadline",
            "600",
            "--target",
            "kubernetes",
            "--namespace",
            "ns",
        ]
    )
    out, err = capsys.readouterr()

    assert code == 0
    assert "HTTP 503" in err
    assert f"drain n1 at {HOLDER}: ok" in out
    assert captured == [("drain", [], 600.0, True)]


@pytest.mark.parametrize(
    ("filename", "content"),
    [
        (
            "entry.json",
            json.dumps(
                {
                    "iid": "d1",
                    "url": "http://n2:8000",
                    "attestation_url": "http://n2:8010/v1/attestation",
                    "role": "decode",
                }
            ),
        ),
        (
            "entry.yaml",
            "iid: d1\nurl: http://n2:8000\nattestation_url: http://n2:8010/v1/attestation\n"
            "role: decode\n",
        ),
    ],
    ids=["json", "yaml"],
)
def test_join_entry_prints_ok_line_in_text_mode(
    narwhal_fleet, fleet, tmp_path, monkeypatch, capsys, filename, content
):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    entry_file = tmp_path / filename
    entry_file.write_text(content)

    status = narwhal_fleet("join", "--entry", str(entry_file))

    out, err = capsys.readouterr()
    assert (status, err) == (0, "")
    assert out == f"join d1 at {HOLDER}: ok\n"
    assert fleet.sent[0][0] == JOIN
    assert fleet.sent[0][1]["iid"] == "d1"


def test_join_refused_prints_reason_failed_checks_and_command_result(
    narwhal_fleet, fleet, tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    entry_file = tmp_path / "entry.json"
    entry_file.write_text(json.dumps({"iid": "d1", "url": "http://n2:8000", "role": "decode"}))
    fleet.answers[JOIN, "d1"] = (
        409,
        {
            "error": "join validation failed",
            "join": {"iid": "d1", "joined": False, "checks": [], "failures": ["model", "consume"]},
        },
    )

    text_status = narwhal_fleet("join", "--entry", str(entry_file))
    text_out, text_err = capsys.readouterr()
    json_status = narwhal_fleet("join", "--entry", str(entry_file), "--format", "json")
    json_out, _ = capsys.readouterr()

    assert text_status == 1
    assert (
        f"join d1 at {HOLDER}: refused: join validation failed; failed checks: model, consume\n"
        == text_out
    )
    assert "failed checks: model, consume" in text_err
    result = json.loads(json_out)
    assert (json_status, result["status"], result["exit_code"], result["operation"]) == (
        1,
        "failed_gate",
        1,
        "fleet join",
    )
    assert result["errors"][0]["code"] == "router_refused"


def test_join_without_controlling_router_exits_4(narwhal_fleet, fleet, tmp_path, monkeypatch):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    fleet.holder = None
    entry_file = tmp_path / "entry.json"
    entry_file.write_text(json.dumps({"iid": "d1", "url": "http://n2:8000"}))

    assert narwhal_fleet("join", "--entry", str(entry_file), "--timeout", "0.02") == 4


def _passed_stage(stage: str) -> dict:
    """Valid passed run-record entry for one fleet-scoped stage."""
    return {
        "stage": stage,
        "scope": "fleet",
        "instance": "",
        "status": "passed",
        "attempt": 1,
        "directory": f"stages/{stage}/attempt-1",
        "definition": "sha256:" + "0" * 64,
        "input_digests": {},
        "outputs": [],
        "live_outputs": [],
        "products": {},
        "processes": [],
        "command": None,
        "started_at": 0,
        "ended_at": 1,
        "failure": None,
        "invalidation": None,
        "jobs": [],
        "job_uids": {},
        "stale_jobs": [],
        "reasons": ["initial"],
        "observed_at": {},
        "reused": None,
    }


def _ssh_run(tmp_path, engines, deployment_env="", extra_stages=None):
    """Create a minimal SSH run directory with `fleet-limits` and `discover` evidence."""
    run_dir = tmp_path / "run"
    run_dir.mkdir(mode=0o700, exist_ok=True)
    limits = run_dir / "stages/fleet-limits/attempt-1"
    limits.mkdir(parents=True, exist_ok=True)
    (limits / "fleet.json").write_text(json.dumps({"engines": engines}))
    discover = run_dir / "stages/discover/attempt-1/config"
    discover.mkdir(parents=True, exist_ok=True)
    (discover / "deployment.env").write_text(deployment_env)
    stages = {
        "discover": _passed_stage("discover"),
        "fleet-limits": _passed_stage("fleet-limits"),
        **(extra_stages or {}),
    }
    run_record.write(
        run_dir,
        {
            "run_id": "a" * 32,
            "target": "ssh",
            "narwhal_version": "0.64.1",
            "revision": "r",
            "graph_sha256": "sha256:" + "0" * 64,
            "created_at": 0,
            "updated_at": 0,
            "lock": None,
            "stale_locks": [],
            "inputs": {},
            "until": None,
            "stages": stages,
        },
    )
    fleet_file = tmp_path / "narwhal-fleet.yaml"
    fleet_file.write_text(
        "apiVersion: narwhal-inference.com/v1alpha1\nkind: NarwhalFleet\nspec:\n  ssh: {}\n"
    )
    return fleet_file, run_dir


def test_ssh_join_engine_resolves_run_variables_and_appends_action_log(
    narwhal_fleet, fleet, tmp_path, monkeypatch, capsys
):
    fleet_file, run_dir = _ssh_run(
        tmp_path,
        [
            {"iid": "p0", "url": "http://p0:8000", "role": "prefill"},
            {"iid": "d0", "url": "http://d0:8000", "role": "decode"},
            {"iid": "d1", "url": "${NARWHAL_NODE_3_URL}", "role": "decode"},
        ],
        deployment_env="export NARWHAL_NODE_3_URL=http://192.0.2.13:8000\n",
    )
    monkeypatch.setattr(cli, "_loaded", lambda args: {"NARWHAL_ROUTER_TOKEN": TOKEN})

    status = command.main(
        [
            "fleet",
            "join",
            "d1",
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

    result = json.loads(capsys.readouterr().out)
    assert (status, result["status"], result["exit_code"]) == (0, "success", 0)
    assert fleet.sent[0][:2] == (
        JOIN,
        {"iid": "d1", "url": "http://192.0.2.13:8000", "role": "decode"},
    )
    [logged] = (run_dir / "fleet/actions.jsonl").read_text().splitlines()
    record = json.loads(logged)
    assert (record["action"], record["outcome"], record["engines"]) == ("join", "ok", ["d1"])
    assert result["artifacts"][0]["kind"] == "action_log"


@pytest.mark.parametrize(
    ("content", "cause"),
    [
        ("{bad", "not valid JSON or YAML"),
        ("- iid: d1\n", "one engine entry object"),
        (json.dumps({"iid": "d1", "url": "${UNSET_URL}"}), "does not resolve"),
        (json.dumps({"iid": "d1", "url": "ftp://n2:8000"}), "http://"),
        (json.dumps({"iid": "d1"}), "missing 'url'"),
    ],
    ids=["syntax", "list", "unresolved", "scheme", "missing-field"],
)
def test_join_entry_rejects_malformed_or_unresolved_file_with_exit_2(
    narwhal_fleet, fleet, tmp_path, monkeypatch, capsys, content, cause
):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    entry_file = tmp_path / "bad.yaml"
    entry_file.write_text(content)

    status = narwhal_fleet("join", "--entry", str(entry_file))

    assert status == 2
    assert cause in capsys.readouterr().err
    assert fleet.sent == []


def test_ssh_join_missing_engine_id_exits_2_without_logging(
    narwhal_fleet, fleet, tmp_path, monkeypatch, capsys
):
    fleet_file, run_dir = _ssh_run(
        tmp_path, [{"iid": "p0", "url": "http://p0:8000", "role": "prefill"}]
    )
    monkeypatch.setattr(cli, "_loaded", lambda args: {"NARWHAL_ROUTER_TOKEN": TOKEN})

    status = command.main(
        [
            "fleet",
            "join",
            "n9",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
        ]
    )

    assert status == 2
    assert "no engine n9" in capsys.readouterr().err
    assert not (run_dir / "fleet/actions.jsonl").exists()
    assert fleet.sent == []


def test_ssh_reset_still_joins_configured_missing_engines(
    narwhal_fleet, fleet, tmp_path, monkeypatch, capsys
):
    fleet_file, run_dir = _ssh_run(
        tmp_path,
        [
            {"iid": "p0", "url": "http://p0:8000", "role": "prefill"},
            {"iid": "d0", "url": "http://d0:8000", "role": "decode"},
            {"iid": "d1", "url": "${NARWHAL_NODE_3_URL}", "role": "decode"},
        ],
        deployment_env="export NARWHAL_NODE_3_URL=http://192.0.2.13:8000\n",
    )
    monkeypatch.setattr(cli, "_loaded", lambda args: {"NARWHAL_ROUTER_TOKEN": TOKEN})

    status = command.main(
        [
            "fleet",
            "reset",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
        ]
    )

    out = capsys.readouterr().out
    assert status == 0
    assert f"join d1 at {HOLDER}: ok" in out
    assert fleet.sent[0][:2] == (
        JOIN,
        {"iid": "d1", "url": "http://192.0.2.13:8000", "role": "decode"},
    )


def test_kubernetes_join_sends_entry_and_surfaces_stale_controller_release(
    tmp_path, monkeypatch, capsys
):
    from narwhal.deployment.kubernetes import cli as kubernetes_cli
    from narwhal.deployment.kubernetes import fleet as kubernetes_fleet

    entry_file = tmp_path / "n3.yaml"
    entry_file.write_text("iid: n3\nurl: ${NARWHAL_NODE_3_URL}\nrole: decode\n")
    monkeypatch.setenv("NARWHAL_NODE_3_URL", "http://192.0.2.13:8000")
    captured = []

    def fake_request(self, verb, engines, deadline_s, timeout_s, entry=None):
        captured.append((verb, engines, entry))
        req = kubernetes_fleet.Request("0" * 32, verb, tuple(engines), deadline_s, entry)
        doc = {
            "action": "join",
            "engines": ["n3"],
            "router": HOLDER,
            "outcome": "ok",
            "changes": [{"action": "join", "engine": "n3", "router": HOLDER, "outcome": "ok"}],
            "error": None,
        }
        return req, doc

    monkeypatch.setattr(kubernetes_cli.Session, "fleet_request", fake_request)

    ok_status = command.main(
        ["fleet", "join", "--entry", str(entry_file), "--target", "kubernetes", "--namespace", "ns"]
    )
    ok_out = capsys.readouterr().out

    def stale_request(self, verb, engines, deadline_s, timeout_s, entry=None):
        raise kubernetes_cli.FleetRequestError(
            "the fleet controller does not support join; upgrade the narwhal chart and its CRD "
            f"to release {kubernetes_fleet.JOIN_RELEASE} or newer"
        )

    monkeypatch.setattr(kubernetes_cli.Session, "fleet_request", stale_request)
    stale_status = command.main(
        ["fleet", "join", "--entry", str(entry_file), "--target", "kubernetes", "--namespace", "ns"]
    )
    stale_err = capsys.readouterr().err

    def missing_engine(self, verb, engines, deadline_s, timeout_s, entry=None):
        raise ValueError("the fleet file has no engine n9; its engines are n1, n2")

    monkeypatch.setattr(kubernetes_cli.Session, "fleet_request", missing_engine)
    missing_status = command.main(
        ["fleet", "join", "n9", "--target", "kubernetes", "--namespace", "ns"]
    )
    missing_err = capsys.readouterr().err

    assert ok_status == 0
    assert f"join n3 at {HOLDER}: ok\n" == ok_out
    assert captured == [
        ("join", [], {"iid": "n3", "url": "http://192.0.2.13:8000", "role": "decode"})
    ]
    assert stale_status == 4
    assert "release 0.66.0 or newer" in stale_err
    assert missing_status == 2
    assert "no engine n9" in missing_err


@pytest.mark.parametrize(
    ("setup", "argv", "expected_code", "in_out", "not_in_out"),
    [
        (
            lambda f: None,
            ["remove", "d0"],
            0,
            f"remove d0 at {HOLDER}: ok",
            "Warning:",
        ),
        (
            lambda f: setattr(f, "leave_polls", 2),
            ["remove", "d0"],
            0,
            f"remove d0 at {HOLDER}: ok (leaving)",
            "docker stop",
        ),
        (
            lambda f: f.answers.__setitem__(
                ("/narwhal/engines/n9", "n9"), (404, {"error": "unknown engine: n9"})
            ),
            ["remove", "n9"],
            1,
            f"remove n9 at {HOLDER}: refused",
            "docker stop",
        ),
        (
            lambda f: f.answers.__setitem__(
                ("/narwhal/engines/p0", "p0"), (409, {"error": "last prefill"})
            ),
            ["remove", "p0"],
            1,
            f"remove p0 at {HOLDER}: refused: last prefill",
            "docker stop",
        ),
        (
            lambda f: f.answers.__setitem__(
                ("/narwhal/engines/d0", "d0"), (503, {"error": "service unavailable"})
            ),
            ["remove", "d0"],
            4,
            f"remove d0 at {HOLDER}: failed",
            "docker stop",
        ),
        (
            lambda f: setattr(f, "holder", None),
            ["remove", "d0", "--timeout", "0.02"],
            4,
            "remove d0: failed",
            "docker stop",
        ),
    ],
    ids=["200", "202-leaving", "404", "409", "503", "no-holder"],
)
def test_remove_maps_each_router_status_to_exit_code_and_output(
    narwhal_fleet, fleet, monkeypatch, capsys, setup, argv, expected_code, in_out, not_in_out
):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    setup(fleet)

    code = narwhal_fleet(*argv)

    out = capsys.readouterr().out
    assert code == expected_code
    assert in_out in out
    assert not_in_out not in out


def test_remove_wait_exits_0_when_left_and_3_when_past_deadline(
    narwhal_fleet, fleet, monkeypatch, capsys
):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    monkeypatch.setattr(cli.actions, "POLL_SECONDS", 0.005)
    fleet.leave_polls = 2

    ok_code = narwhal_fleet("remove", "d0", "--wait", "--deadline", "60")
    ok_out = capsys.readouterr().out

    fleet.set("p0", state="deadline_exceeded", error="requests still in flight", leaving=True)
    fleet.membership["leaving"] = ["p0"]
    fleet.answers["/narwhal/engines/p0", "p0"] = (202, fleet.membership)

    degraded_code = narwhal_fleet("remove", "p0", "--wait", "--format", "json")
    degraded_result = json.loads(capsys.readouterr().out)

    assert ok_code == 0
    assert "docker stop <engine-container> <sidecar-container>" in ok_out
    assert (
        degraded_code,
        degraded_result["status"],
        degraded_result["exit_code"],
        degraded_result["errors"][0]["code"],
    ) == (3, "degraded", 3, "fleet_differs")


def test_ssh_remove_prints_recorded_containers_warns_when_configured_and_logs_action(
    narwhal_fleet, fleet, tmp_path, monkeypatch, capsys
):
    fleet.membership["engines"] = [
        {"iid": "n1", "role": "prefill"},
        {"iid": "n2", "role": "decode"},
        {"iid": "x9", "role": "decode"},
    ]
    engine_stage = {
        **_passed_stage("engine-start"),
        "scope": "engine",
        "instance": "engine-2",
        "directory": "stages/engine-start/engine-2/attempt-1",
        "processes": [
            {
                "name": "engine-2",
                "host": "host-b",
                "container_id": "c0ffee123456" + "0" * 52,
                "started_at": "2026-01-01T00:00:00Z",
            }
        ],
    }
    sidecar_name = "narwhal-" + "a" * 32 + "-sidecar-2"
    sidecar_stage = {
        **_passed_stage("sidecar-start"),
        "scope": "engine",
        "instance": "engine-2",
        "directory": "stages/sidecar-start/engine-2/attempt-1",
        "processes": [
            {
                "name": "sidecar-2",
                "host": "host-b",
                "kind": "container",
                "container": sidecar_name,
            }
        ],
    }
    fleet_file, run_dir = _ssh_run(
        tmp_path,
        [
            {"iid": "n1", "url": "http://n1:8000", "role": "prefill"},
            {"iid": "n2", "url": "http://n2:8000", "role": "decode"},
        ],
        extra_stages={
            "engine-start[engine-2]": engine_stage,
            "sidecar-start[engine-2]": sidecar_stage,
        },
    )
    monkeypatch.setattr(cli, "_loaded", lambda args: {"NARWHAL_ROUTER_TOKEN": TOKEN})

    configured_code = command.main(
        [
            "fleet",
            "remove",
            "n2",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
        ]
    )
    configured_out = capsys.readouterr().out

    extra_code = command.main(
        [
            "fleet",
            "remove",
            "x9",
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
    extra_result = json.loads(capsys.readouterr().out)

    assert configured_code == 0
    assert (
        f"docker stop c0ffee123456 {sidecar_name} && docker rm c0ffee123456 {sidecar_name}"
        in configured_out
    )
    assert "on host-b" in configured_out
    assert "narwhal fleet reset and the next deployment add n2 back." in configured_out
    assert (extra_code, extra_result["status"], extra_result["exit_code"]) == (0, "success", 0)
    extra_change = extra_result["data"]["changes"][0]
    assert extra_change["in_fleet_file"] is False
    assert "warning" not in extra_change
    assert "<engine-container> <sidecar-container>" in extra_change["stop_hint"]
    logged = [
        json.loads(line) for line in (run_dir / "fleet/actions.jsonl").read_text().splitlines()
    ]
    assert [(row["action"], row["engines"]) for row in logged] == [
        ("remove", ["n2"]),
        ("remove", ["x9"]),
    ]


def test_kubernetes_remove_prints_pod_guidance_and_surfaces_stale_controller_release(
    monkeypatch, capsys
):
    from narwhal.deployment.kubernetes import cli as kubernetes_cli
    from narwhal.deployment.kubernetes import fleet as kubernetes_fleet

    answers = iter(
        [
            (True, True),
            (True, False),
        ]
    )

    def fake_request(self, verb, engines, deadline_s, timeout_s, entry=None):
        left, in_fleet_file = next(answers)
        req = kubernetes_fleet.Request("0" * 32, verb, tuple(engines), deadline_s, entry)
        doc = {
            "action": "remove",
            "engines": list(engines),
            "router": HOLDER,
            "outcome": "ok",
            "changes": [
                {
                    "action": "remove",
                    "engine": engines[0],
                    "router": HOLDER,
                    "outcome": "ok",
                    "left": left,
                    "in_fleet_file": in_fleet_file,
                }
            ],
            "error": None,
        }
        return req, doc

    monkeypatch.setattr(kubernetes_cli.Session, "fleet_request", fake_request)

    owned_code = command.main(
        ["fleet", "remove", "n2", "--target", "kubernetes", "--namespace", "ns"]
    )
    owned_out = capsys.readouterr().out

    standalone_code = command.main(
        ["fleet", "remove", "n5", "--target", "kubernetes", "--namespace", "ns"]
    )
    standalone_out = capsys.readouterr().out

    def stale_request(self, verb, engines, deadline_s, timeout_s, entry=None):
        raise kubernetes_cli.FleetRequestError(
            "the fleet controller does not support remove; upgrade the narwhal chart and its CRD "
            f"to release {kubernetes_fleet.JOIN_RELEASE} or newer"
        )

    monkeypatch.setattr(kubernetes_cli.Session, "fleet_request", stale_request)
    stale_code = command.main(
        ["fleet", "remove", "n2", "--target", "kubernetes", "--namespace", "ns"]
    )
    stale_err = capsys.readouterr().err

    assert owned_code == 0
    assert "NarwhalFleet owns n2's pod and sidecar." in owned_out
    assert "Do not delete the pod directly." in owned_out
    assert "narwhal fleet reset and the next deployment add n2 back." in owned_out
    assert standalone_code == 0
    assert "kubectl delete pod <engine-pod> --namespace ns" in standalone_out
    assert "Warning:" not in standalone_out
    assert stale_code == 4
    assert "release 0.66.0 or newer" in stale_err


def test_kubernetes_restart_prints_steps_and_surfaces_stale_controller_release(monkeypatch, capsys):
    from narwhal.deployment.kubernetes import cli as kubernetes_cli
    from narwhal.deployment.kubernetes import fleet as kubernetes_fleet

    def fake_request(self, verb, engines, deadline_s, timeout_s, entry=None):
        req = kubernetes_fleet.Request("0" * 32, verb, tuple(engines), deadline_s, entry)
        doc = {
            "action": "restart",
            "engines": list(engines),
            "router": HOLDER,
            "outcome": "ok",
            "steps": [
                {"step": "drain", "engine": "n2", "router": HOLDER, "outcome": "ok"},
                {"step": "stop", "engine": "n2", "pod": "engine-2", "outcome": "ok"},
                {"step": "start", "engine": "n2", "pod": "engine-2", "outcome": "ok"},
                {"step": "readmit", "engine": "n2", "router": HOLDER, "outcome": "ok"},
            ],
            "error": None,
        }
        return req, doc

    monkeypatch.setattr(kubernetes_cli.Session, "fleet_request", fake_request)
    ok_code = command.main(
        ["fleet", "restart", "n2", "--target", "kubernetes", "--namespace", "ns"]
    )
    ok_out = capsys.readouterr().out

    def stale_request(self, verb, engines, deadline_s, timeout_s, entry=None):
        raise kubernetes_cli.FleetRequestError(
            "the fleet controller does not support restart; upgrade the narwhal chart and its CRD "
            f"to release {kubernetes_fleet.JOIN_RELEASE} or newer"
        )

    monkeypatch.setattr(kubernetes_cli.Session, "fleet_request", stale_request)
    stale_code = command.main(
        ["fleet", "restart", "n2", "--target", "kubernetes", "--namespace", "ns"]
    )
    stale_err = capsys.readouterr().err

    assert ok_code == 0
    assert f"restart n2 drain at {HOLDER}: ok" in ok_out
    assert "restart n2 stop (engine-2): ok" in ok_out
    assert "restart n2 start (engine-2): ok" in ok_out
    assert f"restart n2 readmit at {HOLDER}: ok" in ok_out
    assert stale_code == 4
    assert "release 0.66.0 or newer" in stale_err


@pytest.mark.parametrize("argv", [["drain", "d0"], ["status"], ["watch", "--once"]])
def test_an_action_without_a_control_token_is_invalid_input(narwhal_fleet, fleet, capsys, argv):
    status = narwhal_fleet(*argv)

    assert status == 2
    assert "NARWHAL_ROUTER_TOKEN" in capsys.readouterr().err
    assert fleet.sent == []


def test_watch_once_prints_a_frame_from_the_lease_holder(narwhal_fleet, monkeypatch, capsys):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    status = narwhal_fleet("watch", "--once", "--interval", "0.001")

    assert status == 0
    assert HOLDER in capsys.readouterr().out


def test_watch_without_a_router_that_answers_exits_4(narwhal_fleet, fleet, monkeypatch, capsys):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    fleet.down.update(fleet.urls)

    status = narwhal_fleet("watch", "--once", "--format", "json")

    result = json.loads(capsys.readouterr().out)
    assert (status, result["errors"][0]["code"]) == (4, "operation_failed")


def test_kubernetes_watch_and_wait_commands_report_frames_and_outcomes(monkeypatch, capsys):
    from narwhal.deployment.kubernetes import cli as kubernetes_cli
    from narwhal.deployment.kubernetes import fleet as kubernetes_fleet

    captured_requests: list[tuple[str, list[str], float | None, dict]] = []

    def fake_request(self, verb, engines, deadline_s, timeout_s, entry=None, **kwargs):
        captured_requests.append((verb, list(engines), deadline_s, dict(kwargs)))
        req = kubernetes_fleet.Request(
            "0" * 32,
            verb,
            tuple(engines),
            deadline_s,
            entry,
            wave=kwargs.get("wave", False),
            wait=kwargs.get("wait", False),
        )
        if verb == "drain" and kwargs.get("wave"):
            doc = {
                "action": "drain",
                "wave": True,
                "engines": ["n1", "n2"],
                "router": HOLDER,
                "outcome": "ok",
                "changes": [
                    {"action": "drain", "engine": "n1", "router": HOLDER, "outcome": "ok"},
                    {"action": "drain", "engine": "n2", "router": HOLDER, "outcome": "ok"},
                ],
                "error": None,
            }
        elif verb == "remove":
            doc = {
                "action": "remove",
                "engines": list(engines),
                "router": HOLDER,
                "outcome": "ok",
                "changes": [
                    {
                        "action": "remove",
                        "engine": engines[0],
                        "router": HOLDER,
                        "outcome": "ok",
                        "left": True,
                        "in_fleet_file": True,
                    }
                ],
                "error": None,
            }
        else:
            doc = {
                "action": "drain",
                "engines": list(engines),
                "router": HOLDER,
                "outcome": "degraded",
                "changes": [
                    {
                        "action": "drain",
                        "engine": engines[0],
                        "router": HOLDER,
                        "outcome": "degraded",
                        "error": f"{engines[0]} passed its drain deadline",
                    }
                ],
                "error": f"drain {engines[0]}: {engines[0]} passed its drain deadline",
            }
        return req, doc

    monkeypatch.setattr(kubernetes_cli.Session, "fleet_request", fake_request)

    drain_code = command.main(
        ["fleet", "drain", "n1", "--wait", "--target", "kubernetes", "--namespace", "ns"]
    )
    drain_io = capsys.readouterr()
    wave_code = command.main(
        ["fleet", "drain", "--wave", "--wait", "--target", "kubernetes", "--namespace", "ns"]
    )
    wave_io = capsys.readouterr()
    remove_code = command.main(
        ["fleet", "remove", "n2", "--wait", "--target", "kubernetes", "--namespace", "ns"]
    )
    remove_io = capsys.readouterr()

    assert drain_code == 3
    assert "passed its drain deadline" in drain_io.out
    assert wave_code == 0
    assert "HTTP 503" in wave_io.err
    assert f"drain n1 at {HOLDER}: ok" in wave_io.out
    assert remove_code == 0
    assert "NarwhalFleet owns n2's pod and sidecar." in remove_io.out
    assert captured_requests == [
        ("drain", ["n1"], None, {"wait": True}),
        ("drain", [], None, {"wave": True, "wait": True}),
        ("remove", ["n2"], None, {"wait": True}),
    ]

    class FakeWatchReader:
        def __init__(self, session, *, interval_s, once, timeout_s):
            self.url = HOLDER
            self._calls = 0

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

        def fetch(self, _url):
            self._calls += 1
            return (
                {"pools": {"prefill": ["n1"], "decode": ["n2"]}, "resident": {"n1": {"p": 1}}},
                f"narwhal_served_total {self._calls * 5}\n",
            )

    monkeypatch.setattr(kubernetes_cli, "KubernetesWatchReader", FakeWatchReader)
    watch_code = command.main(
        [
            "fleet",
            "watch",
            "--once",
            "--interval",
            "0.001",
            "--target",
            "kubernetes",
            "--namespace",
            "ns",
        ]
    )
    watch_out = capsys.readouterr().out
    assert watch_code == 0
    assert HOLDER in watch_out
    assert "n1" in watch_out
    assert "prefill" in watch_out


@pytest.mark.parametrize(
    ("argv", "named"),
    [
        (["status", "--target", "kubernetes", "--router", HOLDER], "--router"),
        (["watch", "--target", "kubernetes", "--router", HOLDER], "--router"),
        (["status", "--target", "kubernetes"], "--namespace"),
        (["watch", "--target", "kubernetes"], "--namespace"),
        (["status", "--namespace", "n"], "--target kubernetes"),
        (["watch", "--namespace", "n", "--router", HOLDER], "--target kubernetes"),
        (["status"], "--router"),
        (["status", "--router", HOLDER, "--run", "r1"], "--fleet"),
        (["reset", "--router", HOLDER], "--run"),
        (["join", "d1", "--router", HOLDER], "--run"),
        (["restart", "d0", "--router", HOLDER], "--fleet"),
    ],
    ids=[
        "kubernetes-router",
        "kubernetes-watch-router",
        "kubernetes-unnamed",
        "kubernetes-watch-unnamed",
        "ssh-namespace",
        "ssh-watch-namespace",
        "ssh-unnamed",
        "run-without-fleet",
        "reset-without-run",
        "join-engine-without-run",
        "restart-without-fleet",
    ],
)
def test_options_that_do_not_go_together_are_invalid_input(
    tmp_path, monkeypatch, capsys, argv, named
):
    monkeypatch.chdir(tmp_path)

    status = command.main(["fleet", *argv])

    assert status == 2
    assert named in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [
        ["status", "--router", "host:8000"],
        ["status", "--router", "http://user@host:8000"],
        ["drain", "d0", "--deadline", "86401"],
        ["drain", "--router", HOLDER],
        ["drain", "d0", "d1"],
        ["drain", "d0", "--wave", "--router", HOLDER],
        ["join", "--router", HOLDER],
        ["join", "d0", "--entry", "e.json", "--router", HOLDER],
        ["remove", "--router", HOLDER],
        ["remove", "d0", "d1"],
        ["remove", "d0", "--deadline", "86401"],
        ["restart", "--router", HOLDER],
        ["restart", "d0", "d1"],
        ["restart", "d0", "--deadline", "86401"],
    ],
    ids=[
        "router-without-scheme",
        "router-with-userinfo",
        "deadline-over-a-day",
        "no-engine",
        "two-engines",
        "drain-engine-and-wave",
        "join-neither",
        "join-both",
        "remove-no-engine",
        "remove-two-engines",
        "remove-deadline-over-a-day",
        "restart-no-engine",
        "restart-two-engines",
        "restart-deadline-over-a-day",
    ],
)
def test_an_argument_error_exits_2_with_a_usage_message(capsys, argv):
    with pytest.raises(SystemExit) as exited:
        command.main(["fleet", *argv])

    assert exited.value.code == 2
    assert "usage:" in capsys.readouterr().err


def test_status_with_color_always_renders_rich_tables(narwhal_fleet, fleet, monkeypatch, capsys):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    fleet.state["ejected"].append("d0")

    status = narwhal_fleet("--color", "always", "status")

    out = capsys.readouterr().out
    assert status == 0
    assert "PRIMARY" in out
    assert "STANDBY" in out
    assert "prefill" in out
    assert "decode" in out
    assert "\x1b[" in out


def test_status_with_color_never_keeps_plain_lines(narwhal_fleet, fleet, monkeypatch, capsys):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)

    status = narwhal_fleet("--color", "never", "status")

    out = capsys.readouterr().out
    assert status == 0
    assert "\x1b[" not in out
    assert f"Router {HOLDER}: holds the lease, ready" in out


def test_drain_wait_reports_live_drain_ticks_and_renders_rich_table_on_tty(
    fleet, monkeypatch, capsys
):
    import functools
    import io
    import time

    from rich.console import Console

    from narwhal.fleet.routers import RouterClient

    class _TTYBuffer(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    monkeypatch.setenv("NARWHAL_NOTIFY", "osc9")
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(cli.actions, "POLL_SECONDS", 0.005)

    polls = 0
    original_handle = fleet.handle

    def handle_draining(request: httpx.Request) -> httpx.Response:
        nonlocal polls
        if request.method == "GET" and request.url.path == "/narwhal/lifecycle":
            rec = fleet.lifecycle["engines"].get("d0") or {}
            if rec.get("state") == "draining":
                polls += 1
                if polls >= 3:
                    fleet.set(
                        "d0",
                        state="drained",
                        accepts_new=False,
                        resident={"prefill": 0, "decode": 0},
                        pending_handoffs=0,
                    )
        response = original_handle(request)
        if request.method == "POST" and request.url.path == DRAIN:
            fleet.set(
                "d0",
                state="draining",
                accepts_new=False,
                resident={"prefill": 1, "decode": 2},
                pending_handoffs=1,
                deadline_at=time.time() + 95.0,
            )
        return response

    transport = httpx.MockTransport(handle_draining)
    monkeypatch.setattr(
        cli, "RouterClient", functools.partial(RouterClient, transport=transport, retry_s=0)
    )

    seen_ticks: list[cli.actions.DrainTick] = []
    tty_out = _TTYBuffer()
    tty_console = Console(file=tty_out, force_terminal=True, color_system="truecolor", width=110)
    monkeypatch.setattr(
        cli,
        "interactive_console",
        lambda *, json=False: None if json else tty_console,
    )

    original_on_tick = cli.FleetLiveView.on_drain_tick

    def capture_tick(self, tick: cli.actions.DrainTick) -> None:
        seen_ticks.append(tick)
        original_on_tick(self, tick)

    monkeypatch.setattr(cli.FleetLiveView, "on_drain_tick", capture_tick)

    code = command.main(["fleet", "drain", "d0", "--wait", "--deadline", "120", "--router", HOLDER])

    raw_out, raw_err = capsys.readouterr()
    rendered = tty_out.getvalue()
    assert (code, raw_out, raw_err) == (0, "", "")
    assert any(tick.in_flight == 4 and (tick.remaining_s or 0.0) > 0.0 for tick in seen_ticks)
    assert "Action" in rendered
    assert "Engine" in rendered
    assert "d0" in rendered
    assert "drained (out of placement)" in rendered
    assert "╭" not in rendered
    assert "╰" not in rendered
    assert "\x1b]9;narwhal fleet drain: ok\x07" in rendered

    frame_buf = io.StringIO()
    frame_console = Console(file=frame_buf, force_terminal=True, width=110)
    view = cli.FleetLiveView(
        frame_console,
        action="drain",
        target_label="d0",
        step_order=("drain", "wait"),
    )
    view.on_progress(cli.actions.StepProgress(step="drain", state="ok", target="d0"))
    view.on_progress(cli.actions.StepProgress(step="wait", state="running", target="d0"))
    view.on_drain_tick(seen_ticks[0])
    frame_console.print(view.frame())
    frame_text = frame_buf.getvalue()
    assert "in-flight 4" in frame_text
    assert "deadline" in frame_text
    assert "╭" not in frame_text
    assert "╰" not in frame_text


def test_color_always_renders_rich_tables_for_remove_readmit_join_and_reset(
    narwhal_fleet, fleet, tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    monkeypatch.setattr(cli.actions, "POLL_SECONDS", 0.005)

    fleet.set("d0", state="drained", accepts_new=False)
    assert narwhal_fleet("--color", "always", "readmit", "d0") == 0
    readmit_out = capsys.readouterr().out
    assert "Action" in readmit_out
    assert "readmit" in readmit_out
    assert "d0" in readmit_out
    assert "╭" not in readmit_out
    assert "╰" not in readmit_out

    entry_file = tmp_path / "d1.json"
    entry_file.write_text(json.dumps({"iid": "d1", "url": "http://n2:8000", "role": "decode"}))
    assert narwhal_fleet("--color", "always", "join", "--entry", str(entry_file)) == 0
    join_out = capsys.readouterr().out
    assert "Action" in join_out
    assert "join" in join_out
    assert "d1" in join_out
    assert "╭" not in join_out
    assert "╰" not in join_out

    fleet.leave_polls = 1
    assert narwhal_fleet("--color", "always", "remove", "d1", "--wait") == 0
    remove_out = capsys.readouterr().out
    assert "Action" in remove_out
    assert "remove" in remove_out
    assert "removed" in remove_out
    assert "╭" not in remove_out
    assert "╰" not in remove_out

    fleet_file, run_dir = _ssh_run(
        tmp_path,
        [
            {"iid": "p0", "url": "http://p0:8000", "role": "prefill"},
            {"iid": "d0", "url": "http://d0:8000", "role": "decode"},
            {"iid": "d2", "url": "http://d2:8000", "role": "decode"},
        ],
    )
    from pathlib import Path as _Path

    from narwhal.files import write_private

    layout_yaml = _Path(__file__).resolve().parents[2] / "deploy/layouts/ssh/fleet.yaml"
    fleet_file.write_text(layout_yaml.read_text(encoding="utf-8"))
    (tmp_path / "ssh.known_hosts").write_text("host-a ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIA==\n")
    write_private(
        tmp_path / "narwhal-fleet-secrets.yaml",
        f"routerToken: {TOKEN}\nattestationKey: {'b' * 64}\nengineKey: {'c' * 64}\n".encode(),
    )
    reset_code = command.main(
        [
            "--color",
            "always",
            "fleet",
            "reset",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
        ]
    )
    reset_out = capsys.readouterr().out
    assert reset_code == 0
    assert "Action" in reset_out
    assert "d2" in reset_out
    assert "╭" not in reset_out
    assert "╰" not in reset_out


def _ssh_autoscale_fixture(tmp_path, *, enabled: bool = True):
    from narwhal.files import write_private

    known_hosts = tmp_path / "ssh.known_hosts"
    known_hosts.write_text("host-a ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIA==\n", encoding="utf-8")
    secrets_file = tmp_path / "narwhal-fleet-secrets.yaml"
    write_private(
        secrets_file,
        f"routerToken: {TOKEN}\nattestationKey: {'b' * 64}\n".encode(),
    )
    fleet_file, run_dir = _ssh_run(
        tmp_path,
        [
            {"iid": "p0", "url": "http://p0:8000", "role": "prefill", "node": "host-1"},
            {"iid": "d0", "url": "http://d0:8000", "role": "decode", "node": "host-2"},
        ],
    )
    import narwhal

    auto_yaml = (
        "  autoscaling:\n"
        "    enabled: true\n"
        "    minEngines: 2\n"
        "    maxEngines: 4\n"
        '    pollIntervalS: "15"\n'
        if enabled
        else ""
    )
    fleet_file.write_text(
        "apiVersion: narwhal-inference.com/v1alpha1\n"
        "kind: NarwhalFleet\n"
        "metadata:\n"
        "  name: fleet\n"
        "spec:\n"
        "  release:\n"
        f'    version: "{narwhal.__version__}"\n'
        f'    manifestSha256: "{"0" * 64}"\n'
        "  engines:\n"
        f'    image: "registry.example.com/narwhal-engine@sha256:{"0" * 64}"\n'
        "    model:\n"
        '      name: "demo-model"\n'
        f'      treeSha256: "{"0" * 64}"\n'
        "    warmStandby:\n"
        "      enabled: true\n"
        '      sizeLimit: "64Gi"\n'
        '      tmpfsPath: "/mnt/narwhal-warm-standby"\n'
        "    nodes:\n"
        "      - node: host-1\n"
        "      - node: host-2\n"
        f"{auto_yaml}"
        "  ssh:\n"
        f'    knownHosts: "{known_hosts}"\n'
        f'    secretsFile: "{secrets_file}"\n'
        '    modelDir: "/srv/models/demo-model"\n'
        '    runDir: "/srv/narwhal/runs"\n'
        "    hosts:\n"
        "      - name: host-1\n"
        '        destination: "deploy@host-a"\n'
        "      - name: host-2\n"
        '        destination: "deploy@host-b"\n'
        "    router:\n"
        "      host: host-1\n"
        f'      url: "{HOLDER}"\n'
        "    monitoring:\n"
        '      fleetName: "first-fleet"\n',
        encoding="utf-8",
    )
    return fleet_file, run_dir


def test_fleet_autoscale_once_text_json_and_poll_interval_override(
    narwhal_fleet, fleet, tmp_path, monkeypatch, capsys
):
    from narwhal.deployment.ssh import autoscaling as ssh_auto

    _ = (narwhal_fleet, fleet)
    fleet_file, run_dir = _ssh_autoscale_fixture(tmp_path)
    seen_poll: list[float] = []
    real_init = ssh_auto.SshAutoscaler.__init__

    def spy_init(self, *args, **kwargs):
        seen_poll.append(kwargs["settings"].poll_interval_s)
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(ssh_auto.SshAutoscaler, "__init__", spy_init)

    code_text = command.main(
        [
            "fleet",
            "autoscale",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
            "--once",
            "--poll-interval",
            "5",
        ]
    )
    out_text = capsys.readouterr().out
    assert code_text == 0
    assert seen_poll == [5.0]
    assert "mode=warmStandby" in out_text
    assert "action=hold" in out_text
    assert "outcome=ok" in out_text

    code_json = command.main(
        [
            "--format",
            "json",
            "fleet",
            "autoscale",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
            "--once",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code_json == 0
    assert payload["status"] == "success"
    assert payload["data"]["once"] is True
    assert payload["data"]["mode"] == "warmStandby"
    assert payload["data"]["action"] == "hold"
    assert payload["data"]["active_engines"] == 2
    assert payload["data"]["desired_engines"] == 2


def test_fleet_autoscale_loop_stops_gracefully_on_signal_in_text_and_json(
    narwhal_fleet, fleet, tmp_path, monkeypatch, capsys
):
    import os as _os
    import signal as _signal

    from narwhal.deployment.ssh import autoscaling as ssh_auto

    _ = (narwhal_fleet, fleet)
    fleet_file, run_dir = _ssh_autoscale_fixture(tmp_path)
    real_reconcile = ssh_auto.SshAutoscaler.reconcile_once
    ticks_seen = 0

    async def two_tick_reconcile(self):
        nonlocal ticks_seen
        result = await real_reconcile(self)
        ticks_seen += 1
        if ticks_seen >= 2:
            _os.kill(_os.getpid(), _signal.SIGTERM)
        return result

    monkeypatch.setattr(ssh_auto.SshAutoscaler, "reconcile_once", two_tick_reconcile)

    code_text = command.main(
        [
            "fleet",
            "autoscale",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
            "--poll-interval",
            "0.01",
        ]
    )
    out_text = capsys.readouterr().out
    assert code_text == 0
    lines = [line for line in out_text.splitlines() if "action=hold" in line]
    assert len(lines) == 2

    ticks_seen = 0
    code_json = command.main(
        [
            "--format",
            "json",
            "fleet",
            "autoscale",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
            "--poll-interval",
            "0.01",
        ]
    )
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert code_json == 0
    assert payload["status"] == "success"
    assert payload["data"]["once"] is False
    assert payload["data"]["iterations"] == 2
    ndjson_lines = [json.loads(line) for line in captured.err.splitlines() if line.startswith("{")]
    assert len(ndjson_lines) == 2
    assert all(row["action"] == "hold" for row in ndjson_lines)


def test_fleet_autoscale_error_cases_and_signature_check(tmp_path, capsys):
    disabled_fleet, run_dir = _ssh_autoscale_fixture(tmp_path, enabled=False)

    assert (
        command.main(
            [
                "fleet",
                "autoscale",
                "--fleet",
                str(disabled_fleet),
                "--run",
                str(run_dir),
                "--router",
                HOLDER,
                "--once",
            ]
        )
        == 2
    )
    assert "spec.autoscaling.enabled" in capsys.readouterr().err

    assert command.main(["fleet", "autoscale", "--target", "kubernetes", "--namespace", "ns"]) == 2
    assert "fleet controller reconciles spec.autoscaling automatically" in capsys.readouterr().err

    assert command.main(["fleet", "autoscale", "--target", "local"]) == 2
    assert "requires --target ssh" in capsys.readouterr().err

    assert (
        command.main(
            [
                "fleet",
                "autoscale",
                "--fleet",
                str(disabled_fleet),
                "--run",
                str(run_dir),
                "--skip-signature-check",
                "--once",
            ]
        )
        == 2
    )
    assert "--skip-signature-check needs --release-manifest" in capsys.readouterr().err


def test_fleet_autoscale_loop_bounds_retained_ticks_and_collect_false(
    narwhal_fleet, fleet, tmp_path, monkeypatch, capsys
):
    import asyncio as _asyncio
    import os as _os
    import signal as _signal

    from narwhal.deployment.ssh import autoscaling as ssh_auto
    from narwhal.fleet import cli as fleet_cli

    _ = (narwhal_fleet, fleet)
    fleet_file, run_dir = _ssh_autoscale_fixture(tmp_path)
    real_reconcile = ssh_auto.SshAutoscaler.reconcile_once
    total_ticks = fleet_cli.AUTOSCALE_RECENT_TICKS + 5
    ticks_seen = 0

    async def bounded_reconcile(self):
        nonlocal ticks_seen
        result = await real_reconcile(self)
        ticks_seen += 1
        if ticks_seen >= total_ticks:
            _os.kill(_os.getpid(), _signal.SIGTERM)
        return result

    monkeypatch.setattr(ssh_auto.SshAutoscaler, "reconcile_once", bounded_reconcile)

    code = command.main(
        [
            "--format",
            "json",
            "fleet",
            "autoscale",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
            "--poll-interval",
            "0.001",
        ]
    )
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert code == 0
    assert payload["data"]["iterations"] == total_ticks
    assert len(payload["data"]["recent_ticks"]) == fleet_cli.AUTOSCALE_RECENT_TICKS
    assert payload["data"]["last"] == payload["data"]["recent_ticks"][-1]
    assert "ticks" not in payload["data"]

    emitted: list[dict[str, object]] = []

    class StubAutoscaler(ssh_auto.SshAutoscaler):
        def __init__(self):
            self.settings = type("S", (), {"poll_interval_s": 0.0})()

        async def reconcile_once(self):
            return {"action": "hold", "outcome": "ok"}

    collected = _asyncio.run(
        StubAutoscaler().run(max_iterations=3, on_tick=emitted.append, collect=False)
    )
    assert collected == []
    assert len(emitted) == 3


def test_fleet_autoscale_keyboard_interrupt_returns_130_and_interrupted_status(
    narwhal_fleet, fleet, tmp_path, monkeypatch, capsys
):
    from narwhal.deployment.ssh import autoscaling as ssh_auto

    _ = (narwhal_fleet, fleet)
    fleet_file, run_dir = _ssh_autoscale_fixture(tmp_path)

    async def raise_interrupt(self):
        raise KeyboardInterrupt

    monkeypatch.setattr(ssh_auto.SshAutoscaler, "reconcile_once", raise_interrupt)

    code_text = command.main(
        [
            "fleet",
            "autoscale",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
            "--once",
        ]
    )
    capsys.readouterr()
    assert code_text == 130

    code_json = command.main(
        [
            "--format",
            "json",
            "fleet",
            "autoscale",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
            "--once",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code_json == 130
    assert payload["status"] == "interrupted"


def test_fleet_autoscale_checks_ssh_tunnel_on_failed_or_no_lease_holder(
    narwhal_fleet, fleet, tmp_path, monkeypatch, capsys
):
    import contextlib as _contextlib

    from narwhal.deployment.ssh import autoscaling as ssh_auto
    from narwhal.fleet import cli as fleet_cli

    _ = (narwhal_fleet, fleet)
    fleet_file, run_dir = _ssh_autoscale_fixture(tmp_path)
    checked = 0

    class BrokenReach:
        sockets = None

        def check(self):
            nonlocal checked
            checked += 1
            raise fleet_cli.Unreachable("ssh tunnel dropped")

    @_contextlib.contextmanager
    def fake_forwarded(_env, _logs):
        yield BrokenReach()

    async def failed_reconcile(self):
        return {
            "mode": "warmStandby",
            "action": "no_lease_holder",
            "outcome": "failed",
            "error": "no primary",
        }

    monkeypatch.setattr(fleet_cli, "forwarded", fake_forwarded)
    monkeypatch.setattr(ssh_auto.SshAutoscaler, "reconcile_once", failed_reconcile)

    code = command.main(
        [
            "fleet",
            "autoscale",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--once",
        ]
    )
    err = capsys.readouterr().err
    assert code == 4
    assert checked == 1
    assert "ssh tunnel dropped" in err


def test_fleet_cordon_and_restore_release_manifest_validation_and_skip_sig_warning(
    narwhal_fleet, fleet, tmp_path, monkeypatch, capsys
):
    from narwhal.fleet import warm_standby as fleet_warm_standby

    _ = (narwhal_fleet, fleet)
    fleet_file, run_dir = _ssh_autoscale_fixture(tmp_path)
    manifest = tmp_path / "release-manifest.json"
    manifest.write_text("{}", encoding="utf-8")

    for subcmd, extra in (("cordon", ["p0"]), ("restore", ["--all"])):
        assert (
            command.main(
                [
                    "fleet",
                    subcmd,
                    *extra,
                    "--target",
                    "kubernetes",
                    "--namespace",
                    "ns",
                    "--skip-signature-check",
                ]
            )
            == 2
        )
        assert "--skip-signature-check needs --release-manifest" in capsys.readouterr().err

        assert (
            command.main(
                [
                    "fleet",
                    subcmd,
                    *extra,
                    "--target",
                    "kubernetes",
                    "--namespace",
                    "ns",
                    "--release-manifest",
                    str(manifest),
                ]
            )
            == 2
        )
        assert "--release-manifest applies to --target ssh" in capsys.readouterr().err

    monkeypatch.setattr(
        fleet_warm_standby,
        "stop_ssh_engine_and_sidecar",
        lambda *_a, **_kw: ("stopped", None),
    )
    monkeypatch.setattr(
        fleet_warm_standby,
        "verify_ssh_warm_standby_cache",
        lambda *_a, **_kw: {"ok": True, "model_tree_sha256": "0" * 64},
    )
    monkeypatch.setattr(
        fleet_warm_standby,
        "start_ssh_cordoned_engine",
        lambda *_a, **_kw: "started",
    )

    code_cordon = command.main(
        [
            "fleet",
            "cordon",
            "p0",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
            "--release-manifest",
            str(manifest),
            "--skip-signature-check",
            "--yes",
        ]
    )
    err_cordon = capsys.readouterr().err
    assert code_cordon == 0
    assert "warning: skipping cosign signature check" in err_cordon

    code_restore = command.main(
        [
            "fleet",
            "restore",
            "--all",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--router",
            HOLDER,
            "--release-manifest",
            str(manifest),
            "--skip-signature-check",
        ]
    )
    err_restore = capsys.readouterr().err
    assert code_restore == 0
    assert "warning: skipping cosign signature check" in err_restore


@pytest.mark.parametrize(
    "argv",
    [
        ["status"],
        ["drain", "d0"],
        ["watch", "--once"],
        ["explain"],
        ["ask", "hello"],
    ],
    ids=lambda argv: argv[0],
)
def test_commands_stop_when_the_routers_belong_to_two_fleets(argv, monkeypatch, tmp_path, capsys):
    sent = []

    def handle(request):
        sent.append((request.method, request.url.path))
        return httpx.Response(200, json={"journal_run": request.url.host})

    transport = httpx.MockTransport(handle)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    monkeypatch.setattr(cli, "RouterClient", functools.partial(RouterClient, transport=transport))

    status = command.main(["fleet", *argv, "--router", HOLDER, "--router", STANDBY])

    assert status == 2
    assert "different fleets" in capsys.readouterr().err
    assert set(sent) == {("GET", "/narwhal/state")}


def test_the_console_stops_when_the_routers_belong_to_two_fleets(monkeypatch, capsys):
    import sys

    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"journal_run": request.url.host})
    )
    monkeypatch.setattr(cli, "RouterClient", functools.partial(RouterClient, transport=transport))
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    status = command.main(
        ["fleet", "console", "--target", "ssh", "--router", HOLDER, "--router", STANDBY]
    )

    assert status == 2
    assert "different fleets" in capsys.readouterr().err


def test_one_router_or_a_fleet_file_sends_no_check(monkeypatch):
    monkeypatch.setattr(cli, "_require_one_fleet", lambda *_, **__: pytest.fail("checked"))
    args = argparse.Namespace(router=[HOLDER, HOLDER])

    assert cli._routers(args, {}, TOKEN) == [HOLDER, HOLDER]
    args.router = []
    loaded = {name: url for (name, _), url in zip(cli.ROUTERS, [HOLDER, STANDBY], strict=True)}
    assert cli._routers(args, loaded, TOKEN) == [HOLDER, STANDBY]


def test_ask_without_a_token_says_that_it_cannot_check(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_require_one_fleet", lambda *_, **__: pytest.fail("checked"))

    assert cli._routers(argparse.Namespace(router=[HOLDER, STANDBY]), {}, "") == [HOLDER, STANDBY]
    assert f"{STANDBY} belongs to the same fleet: NARWHAL_ROUTER_TOKEN" in capsys.readouterr().err


def test_the_chat_stops_when_the_routers_belong_to_two_fleets(monkeypatch, capsys):
    import sys

    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"journal_run": request.url.host})
    )
    monkeypatch.setattr(cli, "RouterClient", functools.partial(RouterClient, transport=transport))
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    status = command.main(
        ["fleet", "ask", "--target", "ssh", "--router", HOLDER, "--router", STANDBY]
    )

    assert status == 2
    assert "different fleets" in capsys.readouterr().err


def test_autoscale_stops_when_the_routers_belong_to_two_fleets(monkeypatch, tmp_path, capsys):
    fleet_file, run_dir = _ssh_autoscale_fixture(tmp_path)
    sent = []

    def handle(request):
        sent.append((request.method, request.url.path))
        return httpx.Response(200, json={"journal_run": request.url.host})

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(cli, "RouterClient", functools.partial(RouterClient, transport=transport))
    where = ["--fleet", str(fleet_file), "--run", str(run_dir)]

    status = command.main(
        ["fleet", "autoscale", "--once", *where, "--router", HOLDER, "--router", STANDBY]
    )

    assert status == 2
    assert "different fleets" in capsys.readouterr().err
    assert set(sent) == {("GET", "/narwhal/state")}
