"""Tests for multi-fleet `dev ask`, `fleet ask`, and `dev demo` over the HAProxy endpoint."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from narwhal import command
from narwhal.fleet import endpoint, names

TOKEN = "cd" * 32


def _docker_available() -> bool:
    docker = shutil.which("docker")
    if not docker:
        return False
    probe = subprocess.run(
        [docker, "version", "--format", "{{.Server.Version}}"],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    return probe.returncode == 0 and bool(probe.stdout.strip())


pytestmark = [
    pytest.mark.slow,
    pytest.mark.timeout(30),
    pytest.mark.skipif(not _docker_available(), reason="requires Docker daemon"),
]


@dataclass
class SimulatedStreamingFleet:
    """Simulated SSE chat-completion router recording exact request counts."""

    name: str
    model: str
    slots: int
    hold_s: float = 0.02
    served: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _server: ThreadingHTTPServer | None = None
    first_request: threading.Event = field(default_factory=threading.Event)

    def start(self, root: Path) -> Path:
        """Start the HTTP server and write local fleet instance files in `root`."""
        sim = self
        state_doc = {
            "pools": {"prefill": ["e1"], "decode": ["e2"]},
            "resident": {"e1": {"prefill": 0, "decode": 0}, "e2": {"prefill": 0, "decode": 0}},
            "seats": {
                "engines": {
                    "e1": {"sequence_limit": sim.slots // 2},
                    "e2": {"sequence_limit": sim.slots - (sim.slots // 2)},
                }
            },
            "flips": [],
            "control": {"flips": {"e1": 1}},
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
                if self.path == "/ready":
                    self._json(200, {"ready": True, "controls_fleet": True})
                elif self.path == "/v1/models":
                    self._json(200, {"object": "list", "data": [{"id": sim.model}]})
                elif self.path == "/narwhal/state":
                    self._json(200, state_doc)
                elif self.path == "/metrics":
                    with sim._lock:
                        count = sim.served
                    body = (
                        f"narwhal_served_total {count}\nnarwhal_output_tokens_total {count * 4}\n"
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self._json(404, {"error": "not_found"})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                _ = self.rfile.read(length)
                sim.first_request.set()
                if sim.hold_s > 0:
                    threading.Event().wait(sim.hold_s)
                with sim._lock:
                    sim.served += 1
                c1 = json.dumps({"choices": [{"delta": {"content": "ok "}}]})
                c2 = json.dumps(
                    {
                        "choices": [{"delta": {"content": sim.name}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 6, "completion_tokens": 4},
                    }
                )
                sse = f"data: {c1}\n\ndata: {c2}\n\ndata: [DONE]\n\n".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(sse)))
                self.end_headers()
                self.wfile.write(sse)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        srv.daemon_threads = True
        self._server = srv
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]

        root.mkdir(parents=True, exist_ok=True)
        run_sub = root / "run-1"
        run_sub.mkdir(exist_ok=True)
        (root / "instance.json").write_text(
            json.dumps(
                {
                    "schema": "narwhal.dev-instance",
                    "schema_version": 1,
                    "start": "direct",
                    "router_url": f"http://127.0.0.1:{port}",
                    "engine_count": 2,
                    "python_executable": sys.executable,
                }
            ),
            encoding="utf-8",
        )
        (root / "lifecycle.json").write_text(
            json.dumps({"run": str(run_sub), "phase": "ready", "processes": []}),
            encoding="utf-8",
        )
        (root / "template.json").write_text(
            json.dumps({"model": {"served_name": sim.model}, "runtime": {"slots": sim.slots // 2}}),
            encoding="utf-8",
        )
        (root / "router-token").write_text(TOKEN + "\n", encoding="utf-8")
        (run_sub / "fleet.json").write_text(
            json.dumps({"model": sim.model, "engines": [{"iid": "e1"}, {"iid": "e2"}]}),
            encoding="utf-8",
        )
        return root

    def stop(self) -> None:
        """Stop the simulated streaming HTTP server."""
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


@pytest.fixture
def unequal_fleets(tmp_path, monkeypatch):
    """Two saved simulated fleets `big` (16 slots) and `small` (4 slots) serving one model."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    big = SimulatedStreamingFleet("big", "shared-chat", slots=16, hold_s=0.02)
    small = SimulatedStreamingFleet("small", "shared-chat", slots=4, hold_s=0.02)
    big_dir = big.start(tmp_path / "big")
    small_dir = small.start(tmp_path / "small")
    names.save(
        {
            "big": names.SavedFleet("local", run=str(big_dir)),
            "small": names.SavedFleet("local", run=str(small_dir)),
        }
    )
    try:
        yield big, small
    finally:
        endpoint.down()
        big.stop()
        small.stop()


def test_dev_ask_and_fleet_ask_balance_through_haproxy_and_match_router_counts(
    unequal_fleets, capsys
):
    big, small = unequal_fleets

    code = command.main(
        [
            "--format",
            "json",
            "dev",
            "ask",
            "--repeat",
            "48",
            "--concurrency",
            "6",
            "--fleet",
            "big,small",
        ]
    )
    doc = json.loads(capsys.readouterr().out)["data"]
    assert code == 0
    assert doc["reused_endpoint"] is False
    assert doc["requests"] == 48
    assert doc["served"] == 48
    assert doc["failed"] == 0
    assert doc["output_tokens_per_second"] is not None
    assert doc["ttft_s"]["p50"] is not None
    assert doc["tpot_s"]["p50"] is not None

    by_fleet = {row["fleet"]: row for row in doc["fleets"]}
    assert by_fleet["big"]["weight"] == 256
    assert by_fleet["small"]["weight"] == 64
    assert by_fleet["big"]["served"] == big.served
    assert by_fleet["small"]["served"] == small.served
    assert big.served + small.served == 48
    assert big.served > small.served

    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        ep_port = int(probe.getsockname()[1])
    assert command.main(["fleets", "endpoint", "up", "big", "small", "--port", str(ep_port)]) == 0
    capsys.readouterr()

    code_fleet = command.main(
        [
            "--format",
            "json",
            "fleet",
            "ask",
            "--repeat",
            "12",
            "--concurrency",
            "4",
            "--fleet",
            "big",
            "--fleet",
            "small",
        ]
    )
    fleet_doc = json.loads(capsys.readouterr().out)["data"]
    assert code_fleet == 0
    assert fleet_doc["reused_endpoint"] is True
    assert fleet_doc["endpoint"] == f"http://127.0.0.1:{ep_port}"
    assert endpoint.status()["status"] == "running"

    assert command.main(["fleet", "ask", "Hello", "--raw", "--fleet", "big,small"]) == 0
    text_out = capsys.readouterr().out
    assert "fleet " in text_out
    assert ("big" in text_out) or ("small" in text_out)


def test_dev_demo_runs_both_phases_across_multiple_fleets_and_reports_per_fleet_metrics(
    unequal_fleets, capsys
):
    big, small = unequal_fleets

    code = command.main(
        [
            "--format",
            "json",
            "dev",
            "demo",
            "--phase-seconds",
            "0.4",
            "--concurrency",
            "4",
            "--fleet",
            "big,small",
        ]
    )
    doc = json.loads(capsys.readouterr().out)["data"]
    assert code == 0
    assert doc["status"] == "completed"
    assert [p["name"] for p in doc["phases"]] == ["long replies", "long prompts"]
    assert doc["requests"] == big.served + small.served
    assert doc["requests"] >= 8
    assert doc["failed"] == 0
    by_fleet = {row["fleet"]: row for row in doc["fleets"]}
    assert by_fleet["big"]["served"] == big.served
    assert by_fleet["small"]["served"] == small.served
    assert by_fleet["big"]["split"] == {"prefill": 1, "decode": 1}


def test_interrupting_multi_fleet_ask_with_sigint_leaves_zero_ephemeral_haproxy(
    unequal_fleets, tmp_path
):
    big, _small = unequal_fleets
    big.hold_s = 0.15
    env = dict(os.environ)
    env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg")

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "narwhal.command",
            "dev",
            "ask",
            "--repeat",
            "200",
            "--concurrency",
            "4",
            "--fleet",
            "big,small",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert big.first_request.wait(timeout=15.0), (
            "ephemeral HAProxy never forwarded first request"
        )
        proc.send_signal(signal.SIGINT)
        proc.wait(timeout=10.0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()

    assert proc.returncode == 130
    ps_out = subprocess.run(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            f"name=narwhal-ephemeral-{proc.pid}-",
            "--format",
            "{{.Names}}",
        ],
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    ).stdout.strip()
    assert ps_out == ""
