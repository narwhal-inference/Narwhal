"""Tests for `narwhal fleets endpoint` lifecycle, slot weights, and SSH socket forwarding."""

from __future__ import annotations

import contextlib
import getpass
import json
import os
import shutil
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from narwhal import command
from narwhal.fleet import endpoint, names, remote
from narwhal.fleet.names import SavedFleet

TOKEN = "ef" * 32
SSHD = shutil.which("sshd") or "/usr/sbin/sshd"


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


NEEDS_DOCKER = pytest.mark.skipif(not _docker_available(), reason="requires Docker daemon")
NEEDS_SSHD = pytest.mark.skipif(
    not (Path(SSHD).is_file() and shutil.which("ssh-keygen")),
    reason="requires sshd and ssh-keygen",
)


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    """Isolate `fleets.json` and `endpoint.json` per test and clean up any running endpoint."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    yield
    with pytest.MonkeyPatch.context(), contextlib.suppress(Exception):
        endpoint.down()


@pytest.fixture(scope="module")
def loopback_sshd(tmp_path_factory):
    """Run a real loopback `sshd` server accepting an ephemeral ed25519 key."""
    if not (Path(SSHD).is_file() and shutil.which("ssh-keygen")):
        pytest.skip("requires sshd and ssh-keygen")
    home = tmp_path_factory.mktemp("ep-ssh")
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
        f"Host lab\n"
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


def _start_router(
    model: str, sequence_limit: int, engines: tuple[str, ...]
) -> tuple[ThreadingHTTPServer, int]:
    """Start a simulated router publishing `/ready`, `/v1/models`, `/narwhal/state`, and chat."""
    state = {
        "pools": {"prefill": [engines[0]], "decode": list(engines[1:])},
        "seats": {
            "engines": {
                iid: {"sequence_limit": sequence_limit, "decode": sequence_limit} for iid in engines
            }
        },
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
                self._json(200, {"object": "list", "data": [{"id": model}]})
            elif self.path == "/narwhal/state":
                if self.headers.get("authorization") != f"Bearer {TOKEN}":
                    self._json(401, {"error": "unauthorized"})
                else:
                    self._json(200, state)
            else:
                self._json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            _ = self.rfile.read(length)
            self._json(
                200,
                {
                    "id": "cmpl-1",
                    "object": "chat.completion",
                    "model": model,
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": f"served-{model}"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 2},
                },
            )

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, int(srv.server_address[1])


def test_compute_fleet_slots_follows_attested_then_template_then_profile_priority():
    state_attested = {
        "pools": {"prefill": ["e1"], "decode": ["e2"]},
        "seats": {
            "engines": {
                "e1": {"sequence_limit": 16, "decode": 8},
                "e2": {"sequence_limit": 16, "decode": 8},
            }
        },
    }
    template = {"runtime": {"slots": 6}}
    profiles = {"e1": 4, "e2": 4}

    assert (
        endpoint.compute_fleet_slots(
            state_doc=state_attested,
            template_doc=template,
            profile_limits=profiles,
        )
        == 32
    )

    state_unattested = {"pools": {"prefill": ["e1"], "decode": ["e2"]}, "seats": {"engines": {}}}
    assert (
        endpoint.compute_fleet_slots(
            state_doc=state_unattested,
            template_doc=template,
            profile_limits=profiles,
        )
        == 12
    )

    assert (
        endpoint.compute_fleet_slots(
            state_doc=state_unattested,
            template_doc=None,
            profile_limits=profiles,
        )
        == 8
    )

    assert (
        endpoint.compute_fleet_slots(
            state_doc=None,
            template_doc=None,
            profile_limits=None,
        )
        is None
    )


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _process_alive(pid: int) -> bool:
    with contextlib.suppress(ChildProcessError, OSError):
        waited, _ = os.waitpid(pid, os.WNOHANG)
        if waited == pid:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat_file = Path(f"/proc/{pid}/stat")
    if stat_file.is_file():
        after = stat_file.read_text(encoding="utf-8").rsplit(")", 1)[1].split()
        if after and after[0] == "Z":
            return False
    return True


def test_endpoint_up_names_every_ssh_and_kubernetes_fleet_missing_a_client_url(
    tmp_path, monkeypatch, capsys
):
    ssh_home = tmp_path / "ssh-home"
    ssh_home.mkdir()
    ssh_fleet = ssh_home / "narwhal-fleet.yaml"
    ssh_fleet.write_text(
        json.dumps(
            {
                "kind": "NarwhalFleet",
                "spec": {
                    "ssh": {
                        "knownHosts": "ssh.known_hosts",
                        "secretsFile": "secrets.yaml",
                        "hosts": [],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (ssh_home / "ssh.known_hosts").write_text("h\n", encoding="utf-8")
    (ssh_home / "secrets.yaml").write_text("{}", encoding="utf-8")
    names.save(
        {
            "prod": SavedFleet("ssh", fleet=str(ssh_fleet), directory=str(ssh_home)),
            "east": SavedFleet("kubernetes", namespace="narwhal-east"),
        }
    )

    def fail_runtime():
        raise RuntimeError("neither Docker nor haproxy >= 3.4 installed")

    monkeypatch.setattr(endpoint, "detect_runtime", fail_runtime)

    code = command.main(["fleets", "endpoint", "up", "prod", "east", "--bind", "0.0.0.0:18080"])
    err = capsys.readouterr().err
    assert code == 2
    assert "prod" in err
    assert "east" in err
    assert "--url" in err
    assert "without client authentication" not in err


def test_endpoint_down_hard_stops_host_haproxy_master_and_worker_process_group(tmp_path):
    worker_pid_file = tmp_path / "worker.pid"
    master_ready_file = tmp_path / "master.ready"
    script = (
        "import os, pathlib, signal, time\n"
        "signal.signal(signal.SIGUSR1, signal.SIG_IGN)\n"
        "child = os.fork()\n"
        "if child == 0:\n"
        "    while True:\n"
        "        time.sleep(0.5)\n"
        f"pathlib.Path({str(worker_pid_file)!r}).write_text(str(child))\n"
        f"pathlib.Path({str(master_ready_file)!r}).write_text('ok')\n"
        "while True:\n"
        "    time.sleep(0.5)\n"
    )
    import sys

    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    worker_pid: int | None = None
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not master_ready_file.is_file():
            threading.Event().wait(0.02)
        assert master_ready_file.is_file()
        worker_pid = int(worker_pid_file.read_text(encoding="utf-8").strip())
        runtime_dir = tmp_path / "ep-rt"
        runtime_dir.mkdir(mode=0o700)
        endpoint.state_path().parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        endpoint.state_path().write_text(
            json.dumps(
                {
                    "schema": endpoint.SCHEMA,
                    "schema_version": 1,
                    "bind": "127.0.0.1:18099",
                    "url": "http://127.0.0.1:18099",
                    "runtime": "haproxy",
                    "binary": "/usr/sbin/haproxy",
                    "container": "",
                    "pid": proc.pid,
                    "tunnel_pid": None,
                    "runtime_dir": str(runtime_dir),
                    "fleets": [],
                }
            ),
            encoding="utf-8",
        )
        t0 = time.monotonic()
        res = endpoint.down()
        elapsed = time.monotonic() - t0
        assert res["stopped"] is True
        assert elapsed < 1.5
        proc.wait(timeout=1.0)
        assert not _process_alive(proc.pid)
        assert not _process_alive(worker_pid)
    finally:
        for target_pid in (worker_pid, proc.pid):
            if target_pid:
                with contextlib.suppress(ProcessLookupError, OSError):
                    os.kill(target_pid, 9)
        with contextlib.suppress(OSError):
            proc.wait(timeout=1.0)


def test_detect_runtime_supports_host_haproxy_34_when_docker_absent(monkeypatch):
    monkeypatch.setenv("NARWHAL_ENDPOINT_RUNTIME", "haproxy")
    monkeypatch.setattr(
        endpoint.shutil,
        "which",
        lambda binary: "/usr/sbin/haproxy" if binary == "haproxy" else None,
    )

    def fake_run(cmd, **_kwargs):
        assert cmd == ["/usr/sbin/haproxy", "-v"]
        return subprocess.CompletedProcess(
            cmd, 0, stdout="HAProxy version 3.4.10-123456 2026/10/01\n", stderr=""
        )

    monkeypatch.setattr(endpoint.subprocess, "run", fake_run)
    assert endpoint.detect_runtime() == ("haproxy", "/usr/sbin/haproxy")


def test_detect_runtime_rejects_host_haproxy_older_than_34(monkeypatch):
    monkeypatch.setenv("NARWHAL_ENDPOINT_RUNTIME", "haproxy")
    monkeypatch.setattr(
        endpoint.shutil,
        "which",
        lambda binary: "/usr/sbin/haproxy" if binary == "haproxy" else None,
    )
    monkeypatch.setattr(
        endpoint.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(
            cmd, 0, stdout="HAProxy version 2.8.9 2024/05/01\n", stderr=""
        ),
    )
    with pytest.raises(RuntimeError, match=r"requires haproxy 3\.4 or newer"):
        endpoint.detect_runtime()


@NEEDS_DOCKER
@NEEDS_SSHD
@pytest.mark.slow
@pytest.mark.timeout(30)
def test_endpoint_cli_serves_local_and_remote_local_ssh_fleet_and_warns_on_non_loopback(
    tmp_path, loopback_sshd, monkeypatch, capsys
):
    monkeypatch.setattr(remote, "SSH", loopback_sshd)
    srv_local, port_local = _start_router("model-local", sequence_limit=12, engines=("e1", "e2"))
    srv_remote, port_remote = _start_router("model-remote", sequence_limit=4, engines=("r1", "r2"))
    try:
        local_dir = tmp_path / "studio"
        local_dir.mkdir()
        (local_dir / "instance.json").write_text(
            json.dumps({"router_url": f"http://127.0.0.1:{port_local}"}),
            encoding="utf-8",
        )
        (local_dir / "router-token").write_text(TOKEN + "\n", encoding="utf-8")

        remote_dir = tmp_path / "remote-lab"
        remote_dir.mkdir()
        (remote_dir / "instance.json").write_text(
            json.dumps({"router_url": f"http://127.0.0.1:{port_remote}"}),
            encoding="utf-8",
        )
        (remote_dir / "router-token").write_text(TOKEN + "\n", encoding="utf-8")

        assert command.main(["fleets", "add", "studio", str(local_dir)]) == 0
        assert command.main(["fleets", "add", "lab", f"lab:{remote_dir}"]) == 0
        capsys.readouterr()

        listen_port = _free_port()
        code = command.main(
            [
                "--format",
                "json",
                "fleets",
                "endpoint",
                "up",
                "studio",
                "lab",
                "--bind",
                f"0.0.0.0:{listen_port}",
            ]
        )
        captured = capsys.readouterr()
        assert code == 0
        assert "without client authentication" in captured.err
        up_doc = json.loads(captured.out)["data"]
        assert up_doc["status"] == "running"
        assert up_doc["ready"] is True
        by_name = {row["fleet"]: row for row in up_doc["fleets"]}
        assert by_name["studio"]["slots"] == 24
        assert by_name["studio"]["weight"] == 256
        assert by_name["lab"]["slots"] == 8
        assert by_name["lab"]["weight"] == 85
        assert by_name["lab"]["address"].startswith("unix@")

        base_url = up_doc["url"]
        r1 = httpx.post(
            f"{base_url}/v1/chat/completions",
            json={"model": "model-local", "messages": [{"role": "user", "content": "hi"}]},
            timeout=5.0,
            trust_env=False,
        )
        assert r1.status_code == 200
        assert r1.headers["x-narwhal-fleet"] == "studio"

        r2 = httpx.post(
            f"{base_url}/v1/chat/completions",
            json={"model": "model-remote", "messages": [{"role": "user", "content": "hi"}]},
            timeout=5.0,
            trust_env=False,
        )
        assert r2.status_code == 200
        assert r2.headers["x-narwhal-fleet"] == "lab"

        assert command.main(["fleets", "endpoint", "status"]) == 0
        status_text = capsys.readouterr().out
        assert "studio" in status_text
        assert "lab" in status_text
        assert "256" in status_text

        saved_state = json.loads(endpoint.state_path().read_text(encoding="utf-8"))
        tunnel_pid = saved_state["tunnel_pid"]
        assert _process_alive(tunnel_pid)

        assert command.main(["--format", "json", "fleets", "endpoint", "down"]) == 0
        down_doc = json.loads(capsys.readouterr().out)["data"]
        assert down_doc["stopped"] is True
        assert not _process_alive(tunnel_pid)
        assert not endpoint.state_path().exists()
    finally:
        srv_local.shutdown()
        srv_remote.shutdown()
