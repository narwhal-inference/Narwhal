"""Tests for `narwhal fleet explain` across snapshots and targets."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from narwhal import command
from narwhal.fleet import explain


def _state(decision: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "pools": {"prefill": ["p1", "p2"], "decode": ["d1", "d2"]},
        "ha": {"role": "primary", "epoch": 12, "holder": "router-0", "blocked": False},
        "min_prefill": 1,
        "min_decode": 1,
        "below_floor": False,
        "decode_floor": 1,
        "demand_evidence": {"arrivals": 25},
        "flips": [{"iid": "p2", "to": "prefill"}],
        "control": {
            "advisory": False,
            "decisions": 9,
            "flips": {"p2": 1},
            "flip_reversals": 0,
            "flips_refused": 2,
            "flip_inflight": False,
            "last_decision": decision,
        },
    }


DECISIONS = {
    "applied": {
        "result": "applied",
        "applied": True,
        "by": "controller",
        "prefill": 3,
        "decode": 1,
        "current_prefill": 2,
        "current_decode": 2,
        "reason": "ttft_pressure",
        "projected_ttft_s": 0.9,
        "candidate_projected_ttft_s": 0.35,
        "projected_ttft_improvement_s": 0.55,
        "current_decode_ratio": 0.4,
        "candidate_decode_ratio": 0.72,
        "evidence_arrivals": 30,
        "evidence_required_arrivals": 10,
        "evidence_span_s": 15.0,
        "evidence_required_span_s": 5.0,
        "decode_capacity_safe": True,
        "role_floors_safe": True,
        "source_pressure_safe": True,
        "evidence_blocked_gate": None,
    },
    "held": {
        "result": "held",
        "applied": False,
        "by": "controller",
        "prefill": 2,
        "decode": 2,
        "current_prefill": 2,
        "current_decode": 2,
        "reason": "cooldown",
        "projected_ttft_s": 0.4,
        "candidate_projected_ttft_s": 0.4,
        "projected_ttft_improvement_s": 0.0,
        "current_decode_ratio": 0.5,
        "candidate_decode_ratio": 0.5,
        "evidence_arrivals": 20,
        "evidence_required_arrivals": 10,
        "evidence_span_s": 12.0,
        "evidence_required_span_s": 5.0,
        "decode_capacity_safe": True,
        "role_floors_safe": True,
        "source_pressure_safe": True,
        "evidence_blocked_gate": None,
    },
    "blocked": {
        "result": "refused",
        "applied": False,
        "by": "controller",
        "prefill": 3,
        "decode": 1,
        "current_prefill": 2,
        "current_decode": 2,
        "reason": "role_floor",
        "projected_ttft_s": 0.8,
        "candidate_projected_ttft_s": 0.4,
        "projected_ttft_improvement_s": 0.4,
        "current_decode_ratio": 0.8,
        "candidate_decode_ratio": 1.1,
        "evidence_arrivals": 5,
        "evidence_required_arrivals": 10,
        "evidence_span_s": 2.0,
        "evidence_required_span_s": 5.0,
        "decode_capacity_safe": False,
        "role_floors_safe": False,
        "source_pressure_safe": True,
        "evidence_blocked_gate": "arrivals",
    },
    "none": None,
}


@pytest.mark.parametrize("kind", ["applied", "held", "blocked", "none"])
def test_build_and_render_explanation_for_all_states(kind, capsys):
    doc = explain.build_explanation(
        _state(DECISIONS[kind]), router="http://127.0.0.1:8000", target="ssh"
    )
    explain.render_explanation(doc)
    out = capsys.readouterr().out

    assert "2P:2D" in out
    if kind == "none":
        assert doc["scoring"] is None
        assert "No controller decision recorded yet." in out
    else:
        assert doc["scoring"]["result"] == DECISIONS[kind]["result"]
        assert DECISIONS[kind]["reason"] in out


def test_fleet_explain_ssh_router_json_and_text(monkeypatch, capsys):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", "cd" * 32)
    state = _state(DECISIONS["applied"])

    async def fake_fetch(urls, token, timeout_s, sockets=None, one_fleet=False):
        return urls[0], state

    monkeypatch.setattr(explain, "fetch_state", fake_fetch)
    code_text = command.main(
        ["fleet", "explain", "--target", "ssh", "--router", "http://127.0.0.1:18000"]
    )
    out_text = capsys.readouterr().out
    assert code_text == 0
    assert "ttft_pressure" in out_text
    assert "p2 -> prefill" in out_text

    code_json = command.main(
        [
            "fleet",
            "explain",
            "--target",
            "ssh",
            "--router",
            "http://127.0.0.1:18000",
            "--format",
            "json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code_json == 0
    assert payload["status"] == "success"
    assert payload["data"]["scoring"]["candidate_split"] == "3P:1D"
    assert payload["data"]["ha"]["epoch"] == 12


def test_fleet_explain_local_reads_local_run(tmp_path: Path, monkeypatch, capsys):
    import sys

    run_dir = tmp_path / "run-abc"
    run_dir.mkdir()
    (tmp_path / "instance.json").write_text(
        json.dumps(
            {
                "schema": "narwhal.dev-instance",
                "schema_version": 1,
                "python_executable": sys.executable,
                "router_url": "http://127.0.0.1:18000",
                "engine_count": 2,
                "start": "direct",
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "lifecycle.json").write_text(
        json.dumps({"schema_version": 1, "phase": "ready", "run": str(run_dir), "processes": []}),
        encoding="utf-8",
    )
    token_path = tmp_path / "router-token"
    token_path.write_text("ab" * 32 + "\n", encoding="utf-8")
    token_path.chmod(0o600)

    async def fake_fetch(urls, token, timeout_s, sockets=None):
        assert urls == ["http://127.0.0.1:18000"]
        assert token == "ab" * 32
        return urls[0], _state(DECISIONS["held"])

    monkeypatch.setattr(explain, "fetch_state", fake_fetch)
    code = command.main(["fleet", "explain", "--target", "local", "--run", str(tmp_path)])
    out = capsys.readouterr().out

    assert code == 0
    assert "cooldown" in out


def test_fetch_kubernetes_state_falls_over_from_standby_pod():
    from contextlib import contextmanager

    seen: list[str] = []

    @contextmanager
    def fake_forward(namespace: str, pod: str, port: int):
        assert namespace == "demo"
        assert port == 8000
        seen.append(pod)
        yield f"http://127.0.0.1:1900{len(seen)}"

    def fake_fetch(urls, token, timeout_s):
        if urls[0].endswith("19001"):
            raise explain.NoController("standby")
        return urls[0], _state(DECISIONS["applied"])

    pod, state = explain.fetch_kubernetes_state(
        "demo",
        5.0,
        kubectl="kubectl",
        forward=fake_forward,
        token_reader=lambda ns: "tok",
        fetcher=fake_fetch,
    )

    assert seen == ["router-0", "router-1"]
    assert pod == "pod/router-1"
    assert state["ha"]["epoch"] == 12


def test_fetch_state_uses_httpx_mock_transport():
    import asyncio

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/narwhal/state":
            return httpx.Response(200, json=_state(DECISIONS["blocked"]))
        return httpx.Response(404)

    router, state = asyncio.run(
        explain.fetch_state(
            ["http://127.0.0.1:18000"],
            "tok",
            2.0,
            transport=httpx.MockTransport(handler),
        )
    )
    assert router == "http://127.0.0.1:18000"
    assert state["control"]["last_decision"]["result"] == "refused"


def test_read_k8s_router_token_prefers_narwhal_router_token_secret_key():
    import base64
    import subprocess

    encoded = base64.b64encode(b"secret-k8s-token").decode("ascii")
    payload = {
        "items": [
            {"metadata": {"name": "other"}, "data": {"token": "wrong"}},
            {"metadata": {"name": "narwhal-router-token"}, "data": {"token": encoded}},
        ]
    }
    found = explain.read_k8s_router_token(
        "demo",
        kubectl="kubectl",
        run_cmd=lambda argv, **kw: subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps(payload), stderr=""
        ),
        environ={},
    )
    assert found == "secret-k8s-token"


def test_explain_formats_empty_demand_and_dict_flip_inflight_cleanly(monkeypatch, capsys):
    from narwhal.terminal.console import reset_color_mode, set_color_mode

    monkeypatch.setenv("TERM", "xterm-256color")
    state = _state(
        {
            "result": "held",
            "applied": False,
            "by": "reactive",
            "prefill": 1,
            "decode": 1,
            "current_prefill": None,
            "current_decode": None,
            "reason": "insufficient demand history",
            "evidence_arrivals": None,
            "evidence_required_arrivals": None,
            "evidence_span_s": None,
            "evidence_required_span_s": None,
            "decode_capacity_safe": None,
            "role_floors_safe": None,
            "source_pressure_safe": None,
            "evidence_blocked_gate": None,
        }
    )
    state["demand_evidence"] = None
    state["control"]["flip_inflight"] = {"prefill": 0, "decode": 0}
    doc = explain.build_explanation(state, router="http://127.0.0.1:28500", target="local")

    # Plain mode
    tok = set_color_mode("never")
    try:
        explain.render_explanation(doc)
    finally:
        reset_color_mode(tok)
    plain = capsys.readouterr().out
    assert "None" not in plain
    assert "{'" not in plain
    assert "arrivals=- span_s=-" in plain
    assert "flip_inflight=none" in plain

    # Rich mode with zero inflight and with active prefill inflight
    tok = set_color_mode("always")
    try:
        explain.render_explanation(doc)
        rich_idle = capsys.readouterr().out
        state["control"]["flip_inflight"] = {"prefill": 1, "decode": 0}
        state["demand_evidence"] = {"arrivals": 25}
        doc_active = explain.build_explanation(
            state, router="http://127.0.0.1:28500", target="local"
        )
        explain.render_explanation(doc_active)
        rich_active = capsys.readouterr().out
    finally:
        reset_color_mode(tok)

    assert "None" not in rich_idle
    assert "{'" not in rich_idle
    assert "no samples yet" in rich_idle
    assert "none" in rich_idle
    assert "arrivals 25  span -" in rich_active
    assert "prefill=1" in rich_active


def test_fetch_kubernetes_state_uses_exec_and_fails_over_from_standby():
    import subprocess

    seen: list[list[str]] = []

    def fake_exec(argv, **kw):
        seen.append(list(argv))
        if "pod/router-0" in argv:
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps({"status": 503, "body": "standby"}), stderr=""
            )
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout=json.dumps({"status": 200, "body": {"pools": {"prefill": ["n1"]}}}),
            stderr="",
        )

    pod, state = explain.fetch_kubernetes_state(
        "narwhal-e2e", 10.0, kubectl="kubectl", exec_cmd=fake_exec
    )
    assert pod == "pod/router-1"
    assert state == {"pools": {"prefill": ["n1"]}}
    assert len(seen) == 2
    assert seen[0][1:6] == ["-n", "narwhal-e2e", "exec", "pod/router-0", "-c"]

    def fake_timeout(argv, **kw):
        if "pod/router-0" in argv:
            raise subprocess.TimeoutExpired(argv, 10.0)
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout=json.dumps({"status": 200, "body": {"pools": {"decode": ["n2"]}}}),
            stderr="",
        )

    pod2, state2 = explain.fetch_kubernetes_state(
        "narwhal-e2e", 10.0, kubectl="kubectl", exec_cmd=fake_timeout
    )
    assert pod2 == "pod/router-1"
    assert state2 == {"pools": {"decode": ["n2"]}}
