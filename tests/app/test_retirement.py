"""Tests for legacy Python TUI retirement, PTY screen launches, and Node-free script mode."""

from __future__ import annotations

import http.server
import importlib
import io
import json
import os
import socketserver
import sys
import termios
import threading
import tomllib
from pathlib import Path
from typing import Any

import pytest

from narwhal import command
from narwhal.app import host, node
from narwhal.dev import target as local_target
from narwhal.dev import watch as dev_watch
from narwhal.terminal import ask_stream

from .test_host import ENTER_SCREEN, LEAVE_SCREEN, Session, needs_node

REPO_ROOT = Path(__file__).resolve().parents[2]


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _start_stub_router(root: Path) -> tuple[_ThreadedHTTPServer, str]:
    """Start a local HTTP router stub and write a launched local run directory under `root`."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path.startswith("/narwhal/state"):
                payload = {
                    "schema": "narwhal.state",
                    "pools": {"prefill": ["n1"], "decode": ["n2"]},
                    "resident": {
                        "n1": {"prefill": 1, "decode": 0},
                        "n2": {"prefill": 0, "decode": 1},
                    },
                    "ejected": [],
                    "draining": [],
                    "quarantined": [],
                    "flips": [],
                    "control": {"flips": {}, "decisions": 1},
                }
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.startswith("/metrics"):
                body = (
                    b"narwhal_served_total 12\n"
                    b"narwhal_output_tokens_total 96\n"
                    b'narwhal_ttft_seconds_bucket{le="0.1"} 12\n'
                    b'narwhal_ttft_seconds_bucket{le="+Inf"} 12\n'
                    b'narwhal_tpot_seconds_bucket{le="0.02"} 12\n'
                    b'narwhal_tpot_seconds_bucket{le="+Inf"} 12\n'
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.startswith("/v1/models"):
                body = json.dumps({"data": [{"id": "stub-model"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(200)
            self.end_headers()

        def do_POST(self) -> None:
            _ = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("x-narwhal-prefill-engine", "n1")
            self.send_header("x-narwhal-decode-engine", "n2")
            self.end_headers()
            chunk = {
                "choices": [{"delta": {"content": "stub reply"}}],
                "usage": {"prompt_tokens": 8, "completion_tokens": 2},
            }
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    server = _ThreadedHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}"
    threading.Thread(target=server.serve_forever, daemon=True).start()

    root.mkdir(parents=True, exist_ok=True)
    (root / "router-token").write_text("ab" * 32 + "\n", encoding="utf-8")
    (root / "router-token").chmod(0o600)
    (root / "template.json").write_text(
        json.dumps(
            {
                "model": {"served_name": "stub-model"},
                "runtime": {"slots": 4},
                "request": {},
            }
        ),
        encoding="utf-8",
    )
    (root / "fleet.json").write_text(
        json.dumps({"model": "stub-model", "engines": []}),
        encoding="utf-8",
    )
    (root / "fleet.yaml").write_text(
        "apiVersion: narwhal-inference.com/v1alpha1\n"
        "kind: NarwhalFleet\n"
        "metadata:\n"
        "  name: local\n"
        "spec:\n"
        "  local:\n"
        "    template: reference-v1.json\n",
        encoding="utf-8",
    )
    (root / "instance.json").write_text(
        json.dumps(
            {
                "schema": "narwhal.dev-instance",
                "schema_version": 1,
                "start": "direct",
                "router_url": url,
                "ports": {
                    "router": port,
                    "engine_first": port + 1,
                    "attestation_first": port + 101,
                    "side_channel_first": port + 201,
                },
                "engine_count": 2,
                "python_executable": sys.executable,
            }
        ),
        encoding="utf-8",
    )
    (root / "lifecycle.json").write_text(
        json.dumps({"phase": "ready", "run": str(root), "processes": []}),
        encoding="utf-8",
    )
    return server, url


def test_retired_python_interactive_modules_and_symbols_are_deleted():
    for mod_name in (
        "narwhal.terminal.welcome",
        "narwhal.terminal.stepper",
        "narwhal.deployment.spec.init_wizard",
        "narwhal.fleet.console",
        "narwhal.simulation.tui",
    ):
        with pytest.raises(ModuleNotFoundError):
            importlib.import_module(mod_name)

    assert not hasattr(ask_stream, "ChatRepl")
    assert not hasattr(ask_stream, "run_chat_repl")
    assert not hasattr(dev_watch, "_live")


@pytest.mark.slow
@pytest.mark.timeout(30)
@needs_node
@pytest.mark.parametrize(
    ("case_kind", "landmark", "quit_keys"),
    [
        ("bare", b"Start a fleet here", (b"q",)),
        ("deploy_init", b"deploy", (b"q",)),
        ("what_if", b"what-if", (b"q",)),
        ("dev_watch", b"n1", (b"q",)),
        ("fleet_watch", b"n1", (b"q",)),
        ("fleet_console", b"n1", (b"q",)),
        ("dev_ask", b"Ask", (b"\x1b", b"q")),
        ("fleet_ask", b"Ask", (b"\x1b", b"q")),
    ],
)
def test_each_retired_interactive_command_opens_matching_ink_screen_in_pty(
    tmp_path: Path,
    case_kind: str,
    landmark: bytes,
    quit_keys: tuple[bytes, ...],
):
    run_dir = tmp_path / "runs" / "pty-fleet"
    server, router_url = _start_stub_router(run_dir)
    xdg_dir = tmp_path / "xdg"
    argv_by_kind: dict[str, list[str]] = {
        "bare": [],
        "deploy_init": ["deploy", "init"],
        "what_if": ["what-if"],
        "dev_watch": ["dev", "watch", "--run", str(run_dir)],
        "fleet_watch": ["fleet", "watch", "--router", router_url],
        "fleet_console": ["fleet", "console", "--router", router_url],
        "dev_ask": ["dev", "ask", "--run", str(run_dir)],
        "fleet_ask": ["fleet", "ask", "--router", router_url],
    }
    argv = argv_by_kind[case_kind]
    try:
        code = f"from narwhal import command\nraise SystemExit(command.main({argv!r}))\n"
        session = Session(
            code,
            XDG_CONFIG_HOME=str(xdg_dir),
            NARWHAL_ROUTER_TOKEN="ab" * 32,
        )
        try:
            session.until(landmark)
            session.type(*quit_keys)
            assert session.finish() == 0, f"failed on {argv!r}"
            assert ENTER_SCREEN in session.output
            assert LEAVE_SCREEN in session.output
            assert termios.tcgetattr(session.fd)[3] & termios.ICANON
        finally:
            os.close(session.fd)
    finally:
        server.shutdown()
        server.server_close()


def test_missing_node_on_interactive_tty_prints_actionable_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    class _Tty(io.StringIO):
        def isatty(self) -> bool:
            return True

    run_dir = tmp_path / "runs" / "no-node"
    server, router_url = _start_stub_router(run_dir)
    try:
        monkeypatch.setattr(sys, "stdin", _Tty())
        monkeypatch.setattr(sys, "stdout", _Tty())
        monkeypatch.setattr(node, "find", lambda: None)
        monkeypatch.setattr(host, "offer", lambda: False)

        for argv, expected_flag in (
            ([], "narwhal --help"),
            (["deploy", "init"], "--target local"),
            (["what-if"], "--no-interactive"),
            (["dev", "watch", "--run", str(run_dir)], "--once"),
            (["fleet", "watch", "--router", router_url], "--once"),
            (["fleet", "console", "--router", router_url], "--once"),
            (["dev", "ask", "--run", str(run_dir)], "--format json"),
            (["fleet", "ask", "--router", router_url], "--format json"),
            (["dev", "demo", "--run", str(run_dir)], "--format json"),
        ):
            code = command.main(argv)
            err = capsys.readouterr().err
            assert code == 2, argv
            assert "narwhal-inference[app]" in err
            assert expected_flag in err
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.slow
@pytest.mark.timeout(25)
def test_pipes_and_json_work_with_zero_node_dependency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    def forbid_node() -> None:
        raise AssertionError("headless/script commands must never look up or invoke Node")

    monkeypatch.setattr(node, "find", forbid_node)
    monkeypatch.setattr(local_target, "fetch", lambda *a, **kw: {"downloaded": []})
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", "ab" * 32)
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))

    run_dir = tmp_path / "runs" / "headless"
    server, router_url = _start_stub_router(run_dir)
    try:
        local_init = tmp_path / "init-local"
        assert (
            command.main(
                [
                    "--format",
                    "json",
                    "deploy",
                    "init",
                    "--target",
                    "local",
                    "--run",
                    str(local_init),
                    "--template",
                    "reference-v1.json",
                ]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["status"] == "success"

        assert (
            command.main(
                [
                    "--format",
                    "json",
                    "config",
                    "validate",
                    "--fleet",
                    str(local_init / "fleet.yaml"),
                ]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["status"] == "success"

        assert (
            command.main(
                [
                    "--format",
                    "json",
                    "what-if",
                    "--engines",
                    "4",
                    "--shape",
                    "name=s,duration=5s,rps=2,in=256,out=32,arrival=uniform",
                ]
            )
            == 0
        )
        assert "winner" in json.loads(capsys.readouterr().out)["data"]

        assert (
            command.main(
                [
                    "--format",
                    "json",
                    "dev",
                    "watch",
                    "--once",
                    "--interval",
                    "0.01",
                    "--run",
                    str(run_dir),
                ]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["data"]["status"] == "observed"

        assert (
            command.main(
                [
                    "--format",
                    "json",
                    "fleet",
                    "watch",
                    "--once",
                    "--interval",
                    "0.01",
                    "--router",
                    router_url,
                ]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["data"]["status"] == "observed"

        assert command.main(["--format", "json", "dev", "ask", "Hello", "--run", str(run_dir)]) == 0
        assert json.loads(capsys.readouterr().out)["data"]["reply"] == "stub reply"

        assert (
            command.main(["--format", "json", "fleet", "ask", "Hello", "--router", router_url]) == 0
        )
        assert json.loads(capsys.readouterr().out)["data"]["reply"] == "stub reply"
    finally:
        server.shutdown()
        server.server_close()


def test_container_images_and_core_dependencies_exclude_node_and_app_extra():
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    core_deps = " ".join(pyproject["project"]["dependencies"]).lower()
    assert "nodejs" not in core_deps
    assert "app" in pyproject["project"]["optional-dependencies"]
    app_deps = " ".join(pyproject["project"]["optional-dependencies"]["app"]).lower()
    assert "nodejs-wheel" in app_deps

    dockerfiles = sorted(REPO_ROOT.rglob("Dockerfile*"))
    assert dockerfiles, "expected Dockerfiles in repository"
    for df in dockerfiles:
        text = df.read_text(encoding="utf-8").lower()
        assert "[app]" not in text, f"{df} must not install [app]"
        assert "nodejs" not in text, f"{df} must not install Node.js"
