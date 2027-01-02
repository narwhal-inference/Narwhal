"""Tests for multi-fleet read-only inspection commands across healthy and failing fleets."""

from __future__ import annotations

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from narwhal import command, processes
from narwhal.fleet import names, remote
from narwhal.observability.stack import cli as observe_cli

TOKEN = "ab" * 32


class _FakeComposeStack:
    def __init__(self, fleet: str) -> None:
        self.fleet = fleet
        self.project = f"narwhal-observe-{fleet}"

    def status(self) -> dict[str, Any]:
        if self.fleet == "bad":
            return {
                "fleet": self.fleet,
                "project": self.project,
                "status": "degraded",
                "services": [
                    {
                        "service": "prometheus",
                        "state": "stopped",
                        "url": "http://127.0.0.1:9090",
                        "container_id": None,
                    }
                ],
            }
        return {
            "fleet": self.fleet,
            "project": self.project,
            "status": "running",
            "services": [
                {
                    "service": "prometheus",
                    "state": "running",
                    "url": "http://127.0.0.1:9090",
                    "container_id": "abc123def456",
                }
            ],
        }


@pytest.fixture
def two_saved_fleets(tmp_path, monkeypatch):
    """Create one healthy local saved fleet `good` and one failing saved fleet `bad`."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("NARWHAL_ROUTER_TOKEN", raising=False)
    monkeypatch.setattr(
        observe_cli,
        "_open_stack",
        lambda fleet, **_kw: _FakeComposeStack(fleet),
    )

    state_doc = {
        "schema": "narwhal.state",
        "journal_run": "run-good-1",
        "pools": {"prefill": ["e1"], "decode": ["e2"]},
        "resident": {"e1": {"prefill": 0, "decode": 0}, "e2": {"prefill": 0, "decode": 0}},
        "ejected": [],
        "draining": [],
        "quarantined": [],
        "ha": {"role": "primary", "epoch": 1, "holder": "r0"},
        "control": {
            "advisory": False,
            "decisions": 1,
            "flips": {"to_prefill": 0, "to_decode": 0},
            "last_decision": {
                "result": "held",
                "reason": "balanced",
                "prefill": 1,
                "decode": 1,
                "current_prefill": 1,
                "current_decode": 1,
            },
        },
    }
    lifecycle_http = {
        "wave": {"id": "", "active": False, "ready_to_stop": False},
        "engines": {
            "e1": {"state": "active", "accepts_new": True},
            "e2": {"state": "active", "accepts_new": True},
        },
    }
    engines_http = {
        "generation": 1,
        "engines": [{"iid": "e1", "role": "prefill"}, {"iid": "e2", "role": "decode"}],
        "leaving": [],
    }

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args: object) -> None:
            return

        def _json(self, code: int, doc: Any) -> None:
            raw = json.dumps(doc).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path in ("/ready", "/health"):
                self._json(200, {"ready": True, "status": "ok"})
                return
            if self.headers.get("authorization") != f"Bearer {TOKEN}":
                self._json(401, {"error": "unauthorized"})
                return
            if self.path == "/narwhal/state":
                self._json(200, state_doc)
            elif self.path == "/narwhal/lifecycle":
                self._json(200, lifecycle_http)
            elif self.path == "/narwhal/engines":
                self._json(200, engines_http)
            elif self.path == "/metrics":
                body = b"narwhal_served_total 5\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self._json(404, {"error": "not_found"})

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    good_port = httpd.server_address[1]

    pgid = os.getpgrp()
    live_identity = {
        "pid": pgid,
        "boot_id": processes.boot_id(),
        "start_ticks": processes.stat(pgid).start_ticks,
    }
    good_dir = tmp_path / "good"
    good_run = good_dir / "run-1"
    good_run.mkdir(parents=True)
    (good_dir / "fleet.yaml").write_text(
        "apiVersion: narwhal-inference.com/v1alpha1\n"
        "kind: NarwhalFleet\n"
        "metadata:\n"
        "  name: fleet\n"
        "spec:\n"
        "  local:\n"
        "    template: direct-ernie45-03b-v1.json\n",
        encoding="utf-8",
    )
    (good_dir / "instance.json").write_text(
        json.dumps(
            {
                "schema": "narwhal.dev-instance",
                "schema_version": 1,
                "start": "direct",
                "router_url": f"http://127.0.0.1:{good_port}",
                "engine_count": 2,
                "python_executable": sys.executable,
            }
        ),
        encoding="utf-8",
    )
    (good_dir / "lifecycle.json").write_text(
        json.dumps(
            {
                "run": str(good_run),
                "phase": "ready",
                "processes": [
                    {"name": "engine-1", "identity": live_identity},
                    {"name": "engine-2", "identity": live_identity},
                    {"name": "router", "identity": live_identity},
                ],
            }
        ),
        encoding="utf-8",
    )
    (good_dir / "router-token").write_text(TOKEN + "\n", encoding="utf-8")
    (good_dir / "router-token").chmod(0o600)
    fleet_json_text = json.dumps(
        {
            "model": "tiny-good",
            "engines": [
                {"iid": "e1", "url": f"http://127.0.0.1:{good_port}"},
                {"iid": "e2", "url": f"http://127.0.0.1:{good_port}"},
            ],
        }
    )
    template_json_text = json.dumps(
        {"model": {"served_name": "tiny-good"}, "runtime": {"slots": 4}}
    )
    (good_dir / "template.json").write_text(template_json_text, encoding="utf-8")
    (good_dir / "fleet.json").write_text(fleet_json_text, encoding="utf-8")
    (good_run / "fleet.json").write_text(fleet_json_text, encoding="utf-8")
    (good_run / "router.log").write_text(
        "2027-01-01T00:00:00Z router ready and serving\n",
        encoding="utf-8",
    )
    (good_run / "journal.jsonl").write_text(
        json.dumps(
            {
                "rid": "req-good-1",
                "terminal": "completed",
                "input_len": 16,
                "output_len": 8,
                "ttft_s": 0.05,
                "tpot_s": 0.01,
                "duration_s": 0.12,
                "prefill_iid": "e1",
                "decode_iid": "e2",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    bad_dir = tmp_path / "bad"
    bad_run = bad_dir / "run-1"
    bad_run.mkdir(parents=True)
    (bad_dir / "fleet.yaml").write_text("kind: InvalidManifest\n", encoding="utf-8")
    (bad_dir / "instance.json").write_text(
        json.dumps(
            {
                "schema": "narwhal.dev-instance",
                "schema_version": 1,
                "start": "direct",
                "router_url": "http://127.0.0.1:9",
                "engine_count": 2,
                "python_executable": sys.executable,
            }
        ),
        encoding="utf-8",
    )
    (bad_dir / "lifecycle.json").write_text(
        json.dumps(
            {
                "run": str(bad_run),
                "phase": "ready",
                "processes": [
                    {
                        "name": "router",
                        "identity": {"pid": 1, "boot_id": "expired-boot", "start_ticks": 0},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (bad_dir / "router-token").write_text(TOKEN + "\n", encoding="utf-8")
    (bad_dir / "router-token").chmod(0o600)
    (bad_dir / "template.json").write_text(template_json_text, encoding="utf-8")

    monkeypatch.setattr(remote, "SSH", ("ssh", "-p", "9"))
    names.save(
        {
            "good": names.SavedFleet("local", run=str(good_dir)),
            "bad": names.SavedFleet("local", run=str(bad_dir)),
            "downhost": names.SavedFleet("local", run="runs/dev", host="127.0.0.1"),
        }
    )
    try:
        yield good_dir, bad_dir
    finally:
        httpd.shutdown()


def test_single_fleet_invocation_preserves_existing_json_schema_and_exit_status(
    two_saved_fleets, capsys
):
    _ = two_saved_fleets
    code = command.main(["--format", "json", "fleet", "status", "--fleet", "good"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["status"] == "success"
    assert payload["data"]["outcome"] == "ok"
    assert "fleets" not in payload["data"]


@pytest.mark.parametrize(
    ("cmd_prefix", "failing_fleet", "expected_op", "expected_bad_code"),
    [
        (["fleet", "status"], "bad", "fleet status", 4),
        (["fleet", "explain"], "bad", "fleet explain", 4),
        (["fleet", "logs", "routers"], "downhost", "fleet logs", 4),
        (["deploy", "status"], "bad", "deploy status", 3),
        (["journal", "summary"], "bad", "journal summary", 2),
        (["journal", "tail"], "bad", "journal tail", 2),
        (["diagnostics", "collect"], "bad", "diagnostics collect", 3),
        (["doctor"], "bad", "doctor", 1),
        (["observe", "status"], "bad", "observe status", 3),
    ],
    ids=[
        "fleet-status",
        "fleet-explain",
        "fleet-logs",
        "deploy-status",
        "journal-summary",
        "journal-tail",
        "diagnostics-collect",
        "doctor",
        "observe-status",
    ],
)
def test_all_nine_read_commands_report_healthy_and_failing_fleets_in_text_and_json(
    two_saved_fleets,
    tmp_path,
    capsys,
    cmd_prefix: list[str],
    failing_fleet: str,
    expected_op: str,
    expected_bad_code: int,
):
    _ = two_saved_fleets
    extra_text = (
        ["--out", str(tmp_path / "bundles-text")]
        if cmd_prefix == ["diagnostics", "collect"]
        else []
    )
    code_text = command.main(
        [*cmd_prefix, *extra_text, "--fleet", "good", "--fleet", failing_fleet]
    )
    captured_text = capsys.readouterr()
    assert code_text == expected_bad_code, f"OUT={captured_text.out!r}\nERR={captured_text.err!r}"
    assert "good" in captured_text.out
    assert failing_fleet in captured_text.out

    extra_json = (
        ["--out", str(tmp_path / "bundles-json")]
        if cmd_prefix == ["diagnostics", "collect"]
        else []
    )
    code_json = command.main(
        ["--format", "json", *cmd_prefix, *extra_json, "--fleet", f"good,{failing_fleet}"]
    )
    captured_json = capsys.readouterr()
    doc = json.loads(captured_json.out)
    assert code_json == expected_bad_code
    assert doc["schema"] == "narwhal.command-result"
    assert doc["operation"] == expected_op
    assert doc["exit_code"] == expected_bad_code

    fleets_list = doc["data"]["fleets"]
    assert [entry["fleet"] for entry in fleets_list] == ["good", failing_fleet]
    good_entry, bad_entry = fleets_list[0], fleets_list[1]
    if cmd_prefix == ["doctor"]:
        assert good_entry["exit_code"] in (0, 3)
    else:
        assert good_entry["exit_code"] == 0
        assert good_entry["status"] == "success"
    assert bad_entry["exit_code"] == expected_bad_code
    assert bad_entry["errors"]

    if cmd_prefix == ["diagnostics", "collect"]:
        for root in (tmp_path / "bundles-text", tmp_path / "bundles-json"):
            assert (root / "good" / "manifest.json").is_file()
            assert (root / failing_fleet / "manifest.json").is_file()
            good_manifest = json.loads((root / "good" / "manifest.json").read_text())
            bad_manifest = json.loads((root / failing_fleet / "manifest.json").read_text())
            assert good_manifest["status"] == "success"
            assert bad_manifest["status"] == "partial"


@pytest.mark.parametrize(
    ("argv", "remote_status", "remote_code", "expected_code"),
    [
        (["doctor", "--fleet", "downhost"], "error", 4, 4),
        (["doctor", "--fleet", "downhost"], "invalid_input", 2, 2),
        (["fleet", "logs", "routers", "--fleet", "downhost"], "error", 4, 4),
        (["journal", "summary", "--fleet", "downhost"], "error", 4, 4),
        (["journal", "tail", "--fleet", "downhost"], "error", 4, 4),
        (["dev", "demo", "--fleet", "downhost"], "invalid_input", 2, 2),
        (["dev", "demo", "--fleet", "downhost"], "failed_gate", 1, 1),
    ],
)
def test_remote_local_wrappers_propagate_nonzero_remote_command_results(
    two_saved_fleets,
    monkeypatch,
    capsys,
    argv: list[str],
    remote_status: str,
    remote_code: int,
    expected_code: int,
):
    _ = two_saved_fleets

    def fake_remote_narwhal(_host, _run, _tail, **_kw):
        return (
            remote_code,
            {
                "schema": "narwhal.command-result",
                "status": remote_status,
                "exit_code": remote_code,
                "data": {},
                "errors": [{"code": remote_status, "message": f"remote {remote_status}"}],
            },
            f"remote {remote_status}",
        )

    monkeypatch.setattr(remote, "run_remote_narwhal", fake_remote_narwhal)
    code = command.main(["--format", "json", *argv])
    doc = json.loads(capsys.readouterr().out)
    assert code == expected_code
    assert doc["exit_code"] == expected_code
    assert doc["status"] != "success"


def test_multi_fleet_logs_follow_streams_live_lines_across_fleets(two_saved_fleets, tmp_path):
    import signal
    import subprocess
    import time

    good_dir, _bad_dir = two_saved_fleets
    second_dir = tmp_path / "second"
    second_run = second_dir / "run-1"
    second_run.mkdir(parents=True)
    (second_dir / "instance.json").write_text(
        json.dumps({"router_url": "http://127.0.0.1:18000"}), encoding="utf-8"
    )
    (second_dir / "lifecycle.json").write_text(
        json.dumps({"run": str(second_run), "phase": "ready", "processes": []}),
        encoding="utf-8",
    )
    (second_run / "router.log").write_text("initial second line\n", encoding="utf-8")
    names.add("second", str(second_dir))

    env = dict(os.environ)
    env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg")
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "narwhal.command",
            "--color",
            "never",
            "fleet",
            "logs",
            "routers",
            "--tail",
            "1",
            "--follow",
            "--fleet",
            "good,second",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    seen_lines: list[str] = []
    line_arrived = threading.Event()

    def reader() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            seen_lines.append(line)
            line_arrived.set()

    reader_thread = threading.Thread(target=reader, daemon=True)
    reader_thread.start()
    try:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and len(seen_lines) < 2:
            line_arrived.wait(0.05)
            line_arrived.clear()
        assert proc.poll() is None, "fleet logs --follow exited prematurely instead of following"
        with (good_dir / "run-1" / "router.log").open("a", encoding="utf-8") as fh:
            fh.write("live-appended-good\n")
        with (second_run / "router.log").open("a", encoding="utf-8") as fh:
            fh.write("live-appended-second\n")
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            joined = "".join(seen_lines)
            if "live-appended-good" in joined and "live-appended-second" in joined:
                break
            line_arrived.wait(0.05)
            line_arrived.clear()
        joined = "".join(seen_lines)
        assert "[good]" in joined
        assert "[second]" in joined
        assert "live-appended-good" in joined
        assert "live-appended-second" in joined
        proc.send_signal(signal.SIGINT)
        proc.wait(timeout=3.0)
        assert proc.returncode == 130
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_multi_fleet_logs_follow_keeps_streaming_healthy_fleet_after_peer_eof(
    two_saved_fleets, tmp_path
):
    import signal
    import subprocess
    import time

    good_dir, _bad_dir = two_saved_fleets
    pods_json = json.dumps(
        {
            "items": [
                {
                    "metadata": {
                        "name": "router-0",
                        "labels": {"app.kubernetes.io/component": "router"},
                    },
                    "spec": {"containers": [{"name": "router"}]},
                }
            ]
        }
    )
    fake_kubectl = tmp_path / "fake-kubectl"
    fake_kubectl.write_text(
        "#!/bin/sh\n"
        'if [ "$3" = "get" ]; then\n'
        f"  printf '%s\\n' '{pods_json}'\n"
        "  exit 0\n"
        "fi\n"
        'printf "2027-01-01T00:00:01Z k8s-one-shot-eof\\n"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    fake_kubectl.chmod(0o755)
    names.add("k8s-eof", None, "narwhal-eof")

    env = dict(os.environ)
    env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg")
    env["NARWHAL_KUBECTL"] = str(fake_kubectl)
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "narwhal.command",
            "--color",
            "never",
            "fleet",
            "logs",
            "routers",
            "--tail",
            "1",
            "--follow",
            "--fleet",
            "good,k8s-eof",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    seen_lines: list[str] = []
    line_arrived = threading.Event()

    def reader() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            seen_lines.append(line)
            line_arrived.set()

    threading.Thread(target=reader, daemon=True).start()
    try:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and "k8s-one-shot-eof" not in "".join(seen_lines):
            line_arrived.wait(0.05)
            line_arrived.clear()
        threading.Event().wait(0.3)
        assert proc.poll() is None, "peer stream EOF stopped healthy fleet logs --follow"
        with (good_dir / "run-1" / "router.log").open("a", encoding="utf-8") as fh:
            fh.write("live-after-peer-eof\n")
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline and "live-after-peer-eof" not in "".join(seen_lines):
            line_arrived.wait(0.05)
            line_arrived.clear()
        joined = "".join(seen_lines)
        assert "k8s-one-shot-eof" in joined
        assert "live-after-peer-eof" in joined
        proc.send_signal(signal.SIGINT)
        proc.wait(timeout=3.0)
        assert proc.returncode == 130
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
