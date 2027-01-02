"""Tests for multi-fleet `deploy run` and `deploy down`, confirmation, and single-fleet refusals."""

from __future__ import annotations

import contextlib
import copy
import getpass
import hashlib
import io
import json
import random
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest
import yaml

from narwhal import command
from narwhal.dev import lifecycle, target
from narwhal.fleet import names, remote
from narwhal.fleet.names import SavedFleet

SSHD = shutil.which("sshd") or "/usr/sbin/sshd"
NEEDS_SSHD = pytest.mark.skipif(
    not (Path(SSHD).is_file() and shutil.which("ssh-keygen")),
    reason="requires sshd and ssh-keygen",
)

FAKE_ENGINE_SCRIPT = """#!/usr/bin/env python3
from __future__ import annotations
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

BUILD = __BUILD__
if "--version" in sys.argv:
    print(f"version: {BUILD} ({BUILD}, commit 0123abc)")
    print(f"built with cc (build {BUILD}, commit 0123abc)")
    raise SystemExit(0)

def _arg(flag: str, default: str) -> str:
    if flag in sys.argv:
        idx = sys.argv.index(flag)
        if idx + 1 < len(sys.argv):
            return sys.argv[idx + 1]
    return default

host = _arg("--host", "127.0.0.1")
port = int(_arg("--port", "18101"))
alias = _arg("--alias", "test-model")
slots = int(_arg("--parallel", "2"))
ctx_total = int(_arg("--ctx-size", "4096"))
slot_dir = Path(_arg("--slot-save-path", "/tmp"))

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *_a):
        return
    def _json(self, code: int, body: object) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/health":
            self._json(200, {"status": "ok"})
        elif path == "/props":
            self._json(200, {
                "build_info": f"b{BUILD}-0123abc",
                "total_slots": slots,
                "default_generation_settings": {"n_ctx": max(512, ctx_total // max(1, slots))},
            })
        elif path == "/slots":
            self._json(200, [{"id": i, "is_processing": False} for i in range(slots)])
        elif path == "/v1/models":
            self._json(200, {"object": "list", "data": [{"id": alias, "object": "model"}]})
        elif path == "/metrics":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self._json(404, {"error": "not_found"})
    def do_POST(self) -> None:
        parsed_url = urlsplit(self.path)
        path = parsed_url.path
        query = parse_qs(parsed_url.query)
        length = int(self.headers.get("Content-Length") or "0")
        body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        if path == "/apply-template":
            self._json(200, {"prompt": "rendered prompt"})
            return
        if path == "/tokenize":
            self._json(200, {"tokens": [1, 2, 3, 4]})
            return
        if path.startswith("/slots/"):
            action = (query.get("action") or [""])[0]
            fname = str(body.get("filename") or "slot.bin")
            if action == "save":
                slot_dir.mkdir(parents=True, exist_ok=True)
                (slot_dir / fname).write_bytes(b"kv")
                self._json(200, {"n_saved": 4, "filename": fname})
            else:
                self._json(200, {"n_restored": 4, "filename": fname})
            return
        timings = {"prompt_per_token_ms": 1.0, "predicted_per_token_ms": 4.0, "predicted_n": 2}
        if body.get("stream"):
            if "chat" in path:
                chunk = {
                    "id": "cmpl-1",
                    "object": "chat.completion.chunk",
                    "model": alias,
                    "choices": [
                        {"index": 0, "delta": {"content": "Paris"}, "finish_reason": "stop"}
                    ],
                    "timings": timings,
                    "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
                }
            else:
                chunk = {
                    "id": "cmpl-1",
                    "object": "text_completion",
                    "model": alias,
                    "choices": [{"index": 0, "text": "Paris", "finish_reason": "stop"}],
                    "timings": timings,
                    "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
                }
            sse = f"data: {json.dumps(chunk)}\\n\\ndata: [DONE]\\n\\n".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse)))
            self.end_headers()
            self.wfile.write(sse)
            return
        if "chat" in path:
            self._json(200, {
                "id": "cmpl-1",
                "object": "chat.completion",
                "model": alias,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "Paris"},
                        "finish_reason": "stop",
                    }
                ],
                "timings": timings,
                "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
            })
        else:
            self._json(200, {
                "id": "cmpl-1",
                "object": "text_completion",
                "model": alias,
                "choices": [{"index": 0, "text": "Paris", "finish_reason": "stop"}],
                "timings": timings,
                "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
            })

srv = ThreadingHTTPServer((host, port), Handler)
srv.daemon_threads = True
srv.serve_forever()
"""


def _free_port_block(span: int = 8) -> int:
    for _ in range(80):
        base = random.randrange(21000, 31500)
        try:
            for p in range(base, base + span):
                with socket.socket() as probe:
                    probe.bind(("127.0.0.1", p))
            return base
        except OSError:
            continue
    raise RuntimeError("no free loopback port range")


@pytest.fixture(autouse=True)
def isolated_xdg(tmp_path, monkeypatch):
    """Isolate `fleets.json` in a temporary directory for every test."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("NARWHAL_ROUTER_TOKEN", raising=False)


@pytest.fixture(scope="module")
def loopback_sshd(tmp_path_factory):
    """Run a real loopback `sshd` server accepting an ephemeral ed25519 key."""
    if not (Path(SSHD).is_file() and shutil.which("ssh-keygen")):
        pytest.skip("requires sshd and ssh-keygen")
    home = tmp_path_factory.mktemp("lc-ssh")
    for key_name in ("host", "client"):
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(home / key_name)],
            check=True,
        )
    shutil.copy(home / "client.pub", home / "authorized")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        ssh_port = int(probe.getsockname()[1])
    (home / "sshd_config").write_text(
        f"ListenAddress 127.0.0.1:{ssh_port}\n"
        f"HostKey {home}/host\n"
        "PidFile none\n"
        f"AuthorizedKeysFile {home}/authorized\n"
        "StrictModes no\n"
        "UsePAM no\n"
        "PasswordAuthentication no\n"
        "AllowStreamLocalForwarding yes\n"
        "LogLevel ERROR\n",
        encoding="utf-8",
    )
    (home / "ssh_config").write_text(
        "Host lab\n"
        "  HostName 127.0.0.1\n"
        f"  Port {ssh_port}\n"
        f"  User {getpass.getuser()}\n"
        f"  IdentityFile {home}/client\n"
        "  IdentitiesOnly yes\n"
        "  StrictHostKeyChecking no\n"
        f"  UserKnownHostsFile {home}/known\n"
        "  LogLevel ERROR\n",
        encoding="utf-8",
    )
    proc = subprocess.Popen([SSHD, "-D", "-e", "-f", str(home / "sshd_config")])
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", ssh_port)) == 0:
                break
        threading.Event().wait(0.05)
    yield ("ssh", "-F", str(home / "ssh_config"))
    proc.terminate()
    proc.wait(timeout=5)


SINGLE_FLEET_PLACEMENT_COMMANDS = [
    ["fleet", "drain", "n1"],
    ["fleet", "readmit", "n1"],
    ["fleet", "restart", "n1"],
    ["fleet", "join", "n1"],
    ["fleet", "remove", "n1"],
    ["fleet", "reset"],
    ["fleet", "cordon", "n1"],
    ["fleet", "restore", "n1"],
    ["fleet", "autoscale", "--once"],
    ["deploy", "roll"],
]


@pytest.mark.parametrize(
    "cmd_argv",
    SINGLE_FLEET_PLACEMENT_COMMANDS,
    ids=["-".join(c[:2]) for c in SINGLE_FLEET_PLACEMENT_COMMANDS],
)
@pytest.mark.parametrize(
    "fleet_flags",
    [["--fleet", "alpha", "--fleet", "beta"], ["--fleet", "alpha,beta"]],
    ids=["repeated", "comma"],
)
def test_placement_and_roll_commands_refuse_multiple_fleets_with_exit_2(
    tmp_path, capsys, cmd_argv: list[str], fleet_flags: list[str]
):
    names.save(
        {
            "alpha": SavedFleet("local", run=str(tmp_path / "a")),
            "beta": SavedFleet("local", run=str(tmp_path / "b")),
        }
    )

    code_text = command.main([*cmd_argv, *fleet_flags])
    err_text = capsys.readouterr().err
    assert code_text == 2
    assert "takes one fleet" in err_text

    code_json = command.main(["--format", "json", *cmd_argv, *fleet_flags])
    doc = json.loads(capsys.readouterr().out)
    assert code_json == 2
    assert doc["status"] == "invalid_input"
    assert "takes one fleet" in doc["errors"][0]["message"]


def _write_runnable_local_fleet(
    base_dir: Path,
    fleet_dir: Path,
    port_base: int,
) -> None:
    """Write a complete local `fleet.yaml`, pinned model, and fake Python direct engine binary."""
    base_tpl = copy.deepcopy(target.installed()["direct-ernie45-03b-v1.json"])
    build_num = int(base_tpl["runtime"]["build"])
    engine_bin = base_dir / "fake-engine.py"
    if not engine_bin.exists():
        engine_bin.write_text(
            FAKE_ENGINE_SCRIPT.replace("__BUILD__", str(build_num)),
            encoding="utf-8",
        )
        engine_bin.chmod(0o755)
    model_bytes = b"GGUF synthetic test weights"
    model_file = base_dir / "tiny.gguf"
    model_file.write_bytes(model_bytes)

    base_tpl["model"].update(
        repository="test/model",
        revision="r1",
        filename="tiny.gguf",
        sha256=hashlib.sha256(model_bytes).hexdigest(),
    )
    base_tpl["allocation"]["engine_count"] = 2
    base_tpl["runtime"]["slots"] = 2
    base_tpl["ports"] = {"router": port_base, "engine_first": port_base + 1}

    tpl_path = base_dir / f"tpl-{port_base}.json"
    tpl_path.write_text(json.dumps(base_tpl), encoding="utf-8")

    fleet_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    manifest = {
        "apiVersion": "narwhal-inference.com/v1alpha1",
        "kind": "NarwhalFleet",
        "metadata": {"name": "fleet"},
        "spec": {
            "local": {
                "template": str(tpl_path),
                "model": str(model_file),
                "engineBinary": str(engine_bin),
                "portBase": port_base,
            }
        },
    }
    (fleet_dir / "fleet.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")


@NEEDS_SSHD
@pytest.mark.slow
@pytest.mark.timeout(60)
def test_deploy_run_and_down_start_and_stop_local_and_remote_local_fleets_with_confirmation(
    tmp_path, loopback_sshd, monkeypatch, capsys
):
    monkeypatch.setattr(remote, "SSH", loopback_sshd)
    alpha_dir = tmp_path / "alpha"
    beta_dir = tmp_path / "beta"
    port_a = _free_port_block(8)
    port_b = _free_port_block(8)
    while abs(port_b - port_a) < 10:
        port_b = _free_port_block(8)
    _write_runnable_local_fleet(tmp_path, alpha_dir, port_a)
    _write_runnable_local_fleet(tmp_path, beta_dir, port_b)

    assert command.main(["fleets", "add", "alpha", str(alpha_dir)]) == 0
    assert command.main(["fleets", "add", "lab", f"lab:{beta_dir}"]) == 0
    capsys.readouterr()

    try:
        run_code = command.main(["--format", "json", "deploy", "run", "--fleet", "alpha,lab"])
        run_out = capsys.readouterr()
        assert run_code == 0, run_out.err
        run_doc = json.loads(run_out.out)
        assert [f["fleet"] for f in run_doc["data"]["fleets"]] == ["alpha", "lab"]
        assert all(f["exit_code"] == 0 for f in run_doc["data"]["fleets"])
        assert lifecycle.status(alpha_dir)["status"] == "ready"
        assert lifecycle.status(beta_dir)["status"] == "ready"

        monkeypatch.setattr("sys.stdin", io.StringIO("n\n"))
        decline_code = command.main(["deploy", "down", "--fleet", "alpha", "--fleet", "lab"])
        decline_out = capsys.readouterr().out
        assert decline_code == 130
        assert "alpha" in decline_out
        assert "lab" in decline_out
        assert "Cancelled." in decline_out
        assert lifecycle.status(alpha_dir)["status"] == "ready"
        assert lifecycle.status(beta_dir)["status"] == "ready"

        monkeypatch.setattr("sys.stdin", io.StringIO(""))
        eof_code = command.main(["deploy", "down", "--fleet", "alpha,lab"])
        capsys.readouterr()
        assert eof_code == 130
        assert lifecycle.status(alpha_dir)["status"] == "ready"
        assert lifecycle.status(beta_dir)["status"] == "ready"

        json_no_yes = command.main(["--format", "json", "deploy", "down", "--fleet", "alpha,lab"])
        capsys.readouterr()
        assert json_no_yes == 2
        assert lifecycle.status(alpha_dir)["status"] == "ready"
        assert lifecycle.status(beta_dir)["status"] == "ready"

        monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))
        down_code = command.main(["deploy", "down", "--fleet", "alpha,lab"])
        down_out = capsys.readouterr().out
        assert down_code == 0
        assert "alpha" in down_out
        assert "lab" in down_out
        assert lifecycle.status(alpha_dir)["status"] == "stopped"
        assert lifecycle.status(beta_dir)["status"] == "stopped"
    finally:
        for folder in (alpha_dir, beta_dir):
            with contextlib.suppress(Exception):
                target.down(folder)


def test_keyboard_interrupt_on_first_fleet_stops_multi_fleet_loop_immediately(
    tmp_path, monkeypatch
):
    from narwhal.deployment import cli as deploy_cli

    for name in ("first", "second"):
        run_dir = tmp_path / name
        run_dir.mkdir()
        (run_dir / "instance.json").write_text("{}", encoding="utf-8")
        names.add(name, str(run_dir))

    invoked: list[str] = []

    def fake_deploy_run(args):
        invoked.append(str(args.run))
        raise KeyboardInterrupt

    monkeypatch.setattr(deploy_cli, "run", fake_deploy_run)
    code = command.main(["deploy", "down", "--yes", "--fleet", "first,second"])
    assert code == 130
    assert invoked == [str(tmp_path / "first")]
