"""Tests for the output, exit statuses and options of `narwhal fleet`."""

from __future__ import annotations

import json

import httpx
import pytest

from narwhal import command
from narwhal.deployment.pipeline import run_record
from narwhal.fleet import cli
from narwhal.fleet.cli import relaunch_hint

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
    ("target", "named"),
    [("ssh", "narwhal deploy run --run /runs/r1"), ("kubernetes", "Delete its engine pod")],
)
def test_relaunch_hint_names_what_restarts_the_engine_on_each_target(target, named):
    assert named in relaunch_hint({"target": target, "run": "/runs/r1"}, "d0")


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


def _ssh_run(tmp_path, engines, deployment_env=""):
    """Create a minimal SSH run directory with `fleet-limits` and `discover` evidence."""
    run_dir = tmp_path / "run"
    run_dir.mkdir(mode=0o700)
    limits = run_dir / "stages/fleet-limits/attempt-1"
    limits.mkdir(parents=True)
    (limits / "fleet.json").write_text(json.dumps({"engines": engines}))
    discover = run_dir / "stages/discover/attempt-1/config"
    discover.mkdir(parents=True)
    (discover / "deployment.env").write_text(deployment_env)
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
            "stages": {
                "discover": _passed_stage("discover"),
                "fleet-limits": _passed_stage("fleet-limits"),
            },
        },
    )
    fleet_file = tmp_path / "narwhal-fleet.yaml"
    fleet_file.write_text("apiVersion: narwhal-inference.com/v1alpha1\nkind: NarwhalFleet\n")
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


@pytest.mark.parametrize(
    ("argv", "named"),
    [
        (["status", "--target", "kubernetes", "--router", HOLDER], "--router"),
        (["drain", "d0", "--target", "kubernetes", "--namespace", "n", "--wait"], "--wait"),
        (["status", "--target", "kubernetes"], "--namespace"),
        (["watch", "--target", "kubernetes"], "Grafana"),
        (["status", "--namespace", "n"], "--target kubernetes"),
        (["status"], "--router"),
        (["status", "--router", HOLDER, "--run", "r1"], "--fleet"),
        (["reset", "--router", HOLDER], "--run"),
        (["join", "d1", "--router", HOLDER], "--run"),
    ],
    ids=[
        "kubernetes-router",
        "kubernetes-wait",
        "kubernetes-unnamed",
        "kubernetes-watch",
        "ssh-namespace",
        "ssh-unnamed",
        "run-without-fleet",
        "reset-without-run",
        "join-engine-without-run",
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
        ["join", "--router", HOLDER],
        ["join", "d0", "--entry", "e.json", "--router", HOLDER],
    ],
    ids=[
        "router-without-scheme",
        "router-with-userinfo",
        "deadline-over-a-day",
        "no-engine",
        "two-engines",
        "join-neither",
        "join-both",
    ],
)
def test_an_argument_error_exits_2_with_a_usage_message(capsys, argv):
    with pytest.raises(SystemExit) as exited:
        command.main(["fleet", *argv])

    assert exited.value.code == 2
    assert "usage:" in capsys.readouterr().err
