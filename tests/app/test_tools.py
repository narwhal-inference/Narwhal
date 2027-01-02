"""Tests for Tools screen CLI parity, loopback SSH tunnels, and interactive host shells."""

from __future__ import annotations

import getpass
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from narwhal.app import node
from narwhal.app.tools import Toolbox
from narwhal.observability.stack import cli as observe_cli

from .test_host import ENTER_SCREEN, LEAVE_SCREEN, Session

SSHD = shutil.which("sshd") or "/usr/sbin/sshd"
HAS_SSHD = Path(SSHD).is_file() and shutil.which("ssh-keygen") is not None
needs_node = pytest.mark.skipif(node.find() is None, reason="needs Node 22 or later")
needs_sshd = pytest.mark.skipif(not HAS_SSHD, reason="needs an SSH server")


def free_port() -> int:
    """Unused loopback TCP port."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def run_cli_json(*argv: str, env: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
    """Invoke `narwhal <argv> --format json` and return `(returncode, parsed_envelope)`."""
    merged = dict(os.environ)
    if env:
        merged.update(env)
    proc = subprocess.run(
        [sys.executable, "-P", "-m", "narwhal.command", *argv, "--format", "json"],
        capture_output=True,
        text=True,
        env=merged,
        timeout=20,
        check=False,
    )
    return proc.returncode, json.loads(proc.stdout)


@pytest.fixture(scope="module")
def loopback_sshd(tmp_path_factory: pytest.TempPathFactory) -> Any:
    """Real loopback `sshd` instance accepting a temporary Ed25519 key for host alias `lab`."""
    if not HAS_SSHD:
        pytest.skip("needs an SSH server")
    home = tmp_path_factory.mktemp("sshd")
    for key_name in ("host", "client"):
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(home / key_name)],
            check=True,
        )
    shutil.copy(home / "client.pub", home / "authorized")
    port = free_port()
    (home / "sshd_config").write_text(
        f"ListenAddress 127.0.0.1:{port}\n"
        f"HostKey {home}/host\n"
        "PidFile none\n"
        f"AuthorizedKeysFile {home}/authorized\n"
        "StrictModes no\n"
        "UsePAM no\n"
        "PasswordAuthentication no\n"
        "AllowTcpForwarding yes\n"
        "PermitTTY yes\n"
        "LogLevel ERROR\n",
        encoding="utf-8",
    )
    (home / "ssh_config").write_text(
        "Host lab\n"
        "  HostName 127.0.0.1\n"
        f"  Port {port}\n"
        f"  User {getpass.getuser()}\n"
        f"  IdentityFile {home}/client\n"
        "  IdentitiesOnly yes\n"
        "  StrictHostKeyChecking no\n"
        f"  UserKnownHostsFile {home}/known\n"
        "  LogLevel ERROR\n",
        encoding="utf-8",
    )
    process = subprocess.Popen([SSHD, "-D", "-e", "-f", str(home / "sshd_config")])
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                break
    yield ("ssh", "-F", str(home / "ssh_config"))
    process.terminate()
    process.wait()


@pytest.fixture
def fake_router_http() -> Any:
    """In-process HTTP server answering router diagnostic snapshot endpoints."""
    secret_token = "ef" * 32

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            """Silence request logs."""

        def do_GET(self) -> None:
            """Serve router health, readiness, state, lifecycle, and Prometheus metrics."""
            payloads: dict[str, tuple[int, str, str]] = {
                "/health": (200, "application/json", json.dumps({"status": "ok"})),
                "/ready": (200, "application/json", json.dumps({"ready": True})),
                "/narwhal/state": (
                    200,
                    "application/json",
                    json.dumps(
                        {
                            "pools": {"prefill": ["n1"], "decode": ["n2"]},
                            "auth_header": self.headers.get("authorization", ""),
                        }
                    ),
                ),
                "/narwhal/lifecycle": (200, "application/json", json.dumps({"phase": "ready"})),
                "/metrics": (200, "text/plain", "narwhal_served_total 42\n"),
            }
            code, ctype, text = payloads.get(self.path, (404, "text/plain", "not found"))
            raw = text.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", secret_token
    srv.shutdown()


@pytest.mark.slow
@pytest.mark.timeout(20)
def test_tools_fleet_file_validate_inspect_and_diff_match_cli_and_report_line_numbers(
    tmp_path: Path,
) -> None:
    toolbox = Toolbox()
    left = tmp_path / "left.yaml"
    right = tmp_path / "right.yaml"
    broken = tmp_path / "broken.yaml"

    left.write_text(
        "apiVersion: narwhal-inference.com/v1alpha1\n"
        "kind: NarwhalFleet\n"
        "metadata:\n"
        "  name: fleet\n"
        "spec:\n"
        "  local:\n"
        "    template: direct-ernie45-03b-v1.json\n"
        "    engineCount: 2\n",
        encoding="utf-8",
    )
    right.write_text(
        "apiVersion: narwhal-inference.com/v1alpha1\n"
        "kind: NarwhalFleet\n"
        "metadata:\n"
        "  name: fleet\n"
        "spec:\n"
        "  local:\n"
        "    template: direct-ernie45-03b-v1.json\n"
        "    engineCount: 4\n",
        encoding="utf-8",
    )
    broken.write_text(
        "apiVersion: narwhal-inference.com/v1alpha1\n"
        "kind: NarwhalFleet\n"
        "metadata:\n"
        "  name: fleet\n"
        "spec:\n"
        "  local:\n"
        "    template: direct-ernie45-03b-v1.json\n"
        "    engineCount: 2\n"
        "    bogusKey: true\n",
        encoding="utf-8",
    )

    cli_rc, cli_val = run_cli_json("config", "validate", "--fleet", str(left))
    tool_val = toolbox.execute("config_validate", {"path": str(left)})
    assert cli_rc == 0
    assert tool_val["ok"]
    assert tool_val["data"] == cli_val["data"]

    bad_rc, bad_cli = run_cli_json("config", "validate", "--fleet", str(broken))
    bad_tool = toolbox.execute("config_validate", {"path": str(broken)})
    assert bad_rc != 0
    assert not bad_tool["data"]["valid"]
    problems = bad_tool["data"]["problems"]
    assert any(p["line"] == 9 and "bogusKey" in p["message"] for p in problems)
    assert "bogusKey" in bad_cli["errors"][0]["message"]

    ins_rc, cli_ins = run_cli_json("config", "inspect", "--fleet", str(left))
    tool_ins = toolbox.execute("config_inspect", {"path": str(left)})
    assert ins_rc == 0
    assert tool_ins["ok"]
    assert tool_ins["data"] == cli_ins["data"]

    diff_rc, cli_diff = run_cli_json("config", "diff", "--left", str(left), "--right", str(right))
    tool_diff = toolbox.execute("config_diff", {"left": str(left), "right": str(right)})
    assert diff_rc == 0
    assert tool_diff["ok"]
    assert tool_diff["data"] == cli_diff["data"]


def test_tools_monitoring_status_up_and_down_match_observe_cli_and_show_grafana_url(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from narwhal import command

    state: dict[str, Any] = {"running": False, "down_calls": 0}

    class FakeStack:
        project = "narwhal-observability-demo"

        def __init__(self, *, env: Any, fleet: str, create_secrets: bool = True) -> None:
            self.fleet = fleet
            _ = (env, create_secrets)

        def status(self) -> dict[str, Any]:
            st = "running" if state["running"] else "stopped"
            return {
                "fleet": self.fleet,
                "project": self.project,
                "status": st,
                "services": [
                    {"service": "prometheus", "state": st, "url": "http://127.0.0.1:9090"},
                    {"service": "grafana", "state": st, "url": "http://127.0.0.1:3000"},
                ],
            }

        def down(self, *, volumes: bool = False) -> None:
            _ = volumes
            state["running"] = False
            state["down_calls"] += 1

    def fake_start(_env: Any, _stack: Any, _contract: Any, **_kwargs: Any) -> dict[str, Any]:
        from types import SimpleNamespace

        state["running"] = True
        return {
            "prometheus": SimpleNamespace(cid="aaaa111122223333", image="prom:v1"),
            "grafana": SimpleNamespace(cid="bbbb444455556666", image="grafana:v1"),
            "renderer": SimpleNamespace(cid="cccc777788889999", image="renderer:v1"),
        }

    monkeypatch.setattr(observe_cli, "compose_problem", lambda: None)
    monkeypatch.setattr(observe_cli, "ComposeStack", FakeStack)
    monkeypatch.setattr(observe_cli.start_cli, "start", fake_start)

    toolbox = Toolbox()

    up_res = toolbox.execute(
        "observe_up",
        {"fleet_name": "demo", "router_urls": "http://127.0.0.1:8000"},
        secrets=("ab" * 32,),
    )
    assert up_res["ok"], up_res
    assert up_res["data"]["status"] == "running"
    assert up_res["data"]["grafana_url"] == "http://127.0.0.1:3000"
    assert any("http://127.0.0.1:3000" in "".join(seg[0] for seg in row) for row in up_res["rows"])

    st_res = toolbox.execute("observe_status", {"fleet_name": "demo"})
    cli_st_rc = command.main(["observe", "status", "--fleet-name", "demo", "--format", "json"])
    cli_st_doc = json.loads(capsys.readouterr().out)
    assert st_res["ok"]
    assert cli_st_rc == 0
    assert st_res["data"]["status"] == cli_st_doc["data"]["status"] == "running"
    assert st_res["data"]["services"] == cli_st_doc["data"]["services"]
    assert st_res["data"]["grafana_url"] == "http://127.0.0.1:3000"

    down_res = toolbox.execute("observe_down", {"fleet_name": "demo"})
    cli_down_rc = command.main(["observe", "down", "--fleet-name", "demo", "--format", "json"])
    cli_down_doc = json.loads(capsys.readouterr().out)
    assert down_res["ok"]
    assert cli_down_rc == 0
    assert down_res["data"]["status"] == cli_down_doc["data"]["status"] == "stopped"
    assert down_res["data"]["project"] == cli_down_doc["data"]["project"]
    assert state["down_calls"] == 2


@pytest.mark.timeout(25)
def test_tools_bundle_preview_and_confirmed_collect_match_diagnostics_cli(
    tmp_path: Path,
    fake_router_http: tuple[str, str],
) -> None:
    router_url, secret_token = fake_router_http
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "fleet.json").write_text(
        json.dumps({"engines": [{"iid": "n1"}], "api_key": secret_token}),
        encoding="utf-8",
    )
    (run_dir / "engine.log").write_text(
        f"starting engine\nauthorization=Bearer {secret_token}\nprompt: top-secret-user-prompt\n",
        encoding="utf-8",
    )
    (run_dir / "journal.jsonl").write_text(
        '{"prompt":"top-secret-user-prompt"}\n', encoding="utf-8"
    )
    (run_dir / "node-secrets.json").write_text('{"key":"value"}\n', encoding="utf-8")

    toolbox = Toolbox()
    tool_out = tmp_path / "tool-bundle"
    cli_out = tmp_path / "cli-bundle"

    preview = toolbox.execute(
        "bundle_preview",
        {"router": router_url, "out": str(tool_out), "run": str(run_dir)},
        secrets=(secret_token,),
    )
    assert preview["ok"]
    assert not tool_out.exists()
    assert preview["data"]["excluded_sources"] >= 1
    assert preview["data"]["redaction_count"] >= 1
    assert secret_token not in json.dumps(preview)

    written = toolbox.execute(
        "bundle_collect",
        {"router": router_url, "out": str(tool_out), "run": str(run_dir)},
        secrets=(secret_token,),
    )
    cli_rc, cli_doc = run_cli_json(
        "diagnostics",
        "collect",
        "--router",
        router_url,
        "--out",
        str(cli_out),
        "--run",
        str(run_dir),
        env={"NARWHAL_ROUTER_TOKEN": secret_token},
    )
    assert cli_rc == 0
    assert written["ok"]
    assert written["data"]["collection_status"] == cli_doc["data"]["collection_status"] == "success"
    assert written["data"]["sources"] == cli_doc["data"]["sources"]
    assert (tool_out / "manifest.json").is_file()
    for artifact in tool_out.iterdir():
        body = artifact.read_text(encoding="utf-8")
        assert secret_token not in body
        assert "top-secret-user-prompt" not in body


@pytest.mark.slow
@pytest.mark.timeout(30)
@needs_sshd
def test_tools_opens_persistent_ssh_tunnel_and_closes_cleanly_on_command_and_exit(
    loopback_sshd: tuple[str, ...],
    fake_router_http: tuple[str, str],
) -> None:
    router_url, _ = fake_router_http
    remote_port = int(router_url.rsplit(":", 1)[1])
    toolbox = Toolbox(ssh_command=loopback_sshd)
    try:
        local_port = free_port()
        opened = toolbox.execute(
            "tunnel_open",
            {"host": "lab", "forward": f"{local_port}:{remote_port}"},
        )
        assert opened["ok"], opened
        assert len(opened["tunnels"]) == 1
        tun_info = opened["tunnels"][0]
        assert tun_info["local_url"] == f"http://127.0.0.1:{local_port}"

        resp = httpx.get(f"http://127.0.0.1:{local_port}/health", timeout=5.0)
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}

        listed = toolbox.execute("tunnel_list", {})
        assert len(listed["tunnels"]) == 1

        closed = toolbox.execute("tunnel_close", {"id": tun_info["id"]})
        assert closed["ok"]
        assert closed["tunnels"] == []
        with socket.socket() as probe:
            assert probe.connect_ex(("127.0.0.1", local_port)) != 0

        second_port = free_port()
        reopened = toolbox.execute(
            "tunnel_open",
            {"host": "lab", "forward": f"{second_port}:{remote_port}"},
        )
        assert reopened["ok"]
        assert len(reopened["tunnels"]) == 1
        assert httpx.get(f"http://127.0.0.1:{second_port}/ready", timeout=5.0).status_code == 200
        toolbox.close_all()
        assert toolbox.list_tunnels() == []
        with socket.socket() as probe:
            assert probe.connect_ex(("127.0.0.1", second_port)) != 0
    finally:
        toolbox.close_all()


PTY_SSH_SHELL_AND_TUNNEL = """
import os
from narwhal.app import host, node
from narwhal.app.fleets import Board
from narwhal.app.tools import Toolbox

app = host.Host(node.find(), Board(lambda: []), tools=Toolbox())
raise SystemExit(app.run())
"""


@pytest.mark.slow
@pytest.mark.timeout(30)
@needs_node
@needs_sshd
def test_pty_host_shell_takes_over_cooked_terminal_against_sshd_and_returns_to_tools(
    loopback_sshd: tuple[str, ...],
    fake_router_http: tuple[str, str],
) -> None:
    router_url, _ = fake_router_http
    remote_port = int(router_url.rsplit(":", 1)[1])
    local_port = free_port()
    ssh_env_cmd = " ".join(loopback_sshd)

    session = Session(PTY_SSH_SHELL_AND_TUNNEL, NARWHAL_SSH=ssh_env_cmd)
    session.until(b"No fleet is running")

    session.type(b"8")
    session.until(b"tools")
    session.type(b"3")
    session.until(b"SSH host")
    session.type(b"\r", b"lab", b"\r")
    forward_bytes = f"{local_port}:{remote_port}".encode()
    session.type(b"\x1b[B", b"\x1b[B", b"\r", b"\x15", forward_bytes, b"\r")
    session.type(b"\x1b[B", b"\r")
    session.until(f"127.0.0.1:{local_port}".encode())

    session.type(b"\x1b")
    session.until(b"No fleet is running")
    health = httpx.get(f"http://127.0.0.1:{local_port}/health", timeout=5.0).json()
    assert health == {"status": "ok"}

    session.type(b"8")
    session.until(b"active tunnel")
    session.type(b"4")
    session.until(b"Open interactive host shell")
    session.type(b"\r", b"lab", b"\r")
    cmd = 'sh -c \'stty -a; printf "%s_%s\\n" SHELL READY; read line; echo "SHELL_ECHO:$line"\''
    session.type(b"\x1b[B", b"\x1b[B", b"\x1b[B", b"\r", cmd.encode(), b"\r")
    session.type(b"\x1b[B", b"\r")

    deadline = time.monotonic() + 10
    while session.output.count(LEAVE_SCREEN) < 1:
        assert time.monotonic() < deadline, session.output[-2000:]
        session.read()
    session.until(b"SHELL_READY")
    after_leave = session.output.split(LEAVE_SCREEN, 1)[1]
    assert b"icanon" in after_leave
    assert b"-icanon" not in after_leave
    session.settle()

    os.write(session.fd, b"hello_narwhal\n")
    session.until(b"SHELL_ECHO:hello_narwhal")
    deadline = time.monotonic() + 10
    while session.output.count(ENTER_SCREEN) < 2:
        assert time.monotonic() < deadline, session.output[-2000:]
        session.read()
    session.until(b"Open interactive host shell")

    assert httpx.get(f"http://127.0.0.1:{local_port}/ready", timeout=5.0).status_code == 200
    session.type(b"q")
    assert session.finish() == 0
    with socket.socket() as probe:
        assert probe.connect_ex(("127.0.0.1", local_port)) != 0


@pytest.mark.timeout(25)
@needs_sshd
def test_tools_ssh_manifest_opens_tunnel_and_prepares_shell_and_rejects_non_ssh_shell(
    tmp_path: Path,
    loopback_sshd: tuple[str, ...],
    fake_router_http: tuple[str, str],
) -> None:
    import yaml

    router_url, secret_token = fake_router_http
    ssh_config_path = Path(loopback_sshd[2])
    host_pub = (ssh_config_path.parent / "host.pub").read_text(encoding="utf-8").strip()
    sshd_port = next(
        line.strip().split()[1]
        for line in ssh_config_path.read_text(encoding="utf-8").splitlines()
        if line.strip().startswith("Port ")
    )
    known = tmp_path / "ssh.known_hosts"
    known.write_text(
        f"lab {host_pub}\n127.0.0.1 {host_pub}\n[127.0.0.1]:{sshd_port} {host_pub}\n",
        encoding="utf-8",
    )
    creds = tmp_path / "creds.yaml"
    creds.write_text(
        yaml.safe_dump({"routerToken": secret_token, "attestationKey": "ab" * 32}),
        encoding="utf-8",
    )
    creds.chmod(0o600)

    ssh_manifest = tmp_path / "narwhal-fleet.yaml"
    ssh_manifest.write_text(
        yaml.safe_dump(
            {
                "apiVersion": "narwhal-inference.com/v1alpha1",
                "kind": "NarwhalFleet",
                "metadata": {"name": "fleet"},
                "spec": {
                    "release": {"version": "0.65.0", "manifestSha256": "a" * 64},
                    "engines": {
                        "image": "registry.example.com/engine@sha256:" + "b" * 64,
                        "model": {"name": "served-model", "treeSha256": "c" * 64},
                        "nodes": [{"node": "lab"}, {"node": "lab"}],
                    },
                    "slo": {"ttftS": "2.0", "tpotS": "0.05"},
                    "ssh": {
                        "knownHosts": "ssh.known_hosts",
                        "secretsFile": "creds.yaml",
                        "modelDir": "/srv/models/served-model",
                        "runDir": "/srv/narwhal-run",
                        "hosts": [{"name": "lab", "destination": "lab"}],
                        "router": {"host": "lab", "url": router_url},
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    local_manifest = tmp_path / "local-fleet.yaml"
    local_manifest.write_text(
        "apiVersion: narwhal-inference.com/v1alpha1\n"
        "kind: NarwhalFleet\n"
        "metadata:\n"
        "  name: fleet\n"
        "spec:\n"
        "  local:\n"
        "    template: direct-ernie45-03b-v1.json\n",
        encoding="utf-8",
    )

    toolbox = Toolbox(ssh_command=loopback_sshd)
    try:
        opened = toolbox.execute(
            "tunnel_open",
            {"fleet_path": str(ssh_manifest), "service": "router"},
        )
        assert opened["ok"], opened
        tun_url = opened["tunnels"][0]["local_url"]
        assert httpx.get(f"{tun_url}/health", timeout=5.0).json() == {"status": "ok"}

        argv, client_env, cleanup, label = toolbox.prepare_shell(
            {"fleet_path": str(ssh_manifest), "role": "router", "command": "echo SHELL_MANIFEST_OK"}
        )
        try:
            assert label == "deploy shell --role router"
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                env=client_env,
                timeout=10,
                check=False,
            )
            assert proc.returncode == 0, proc.stderr
            assert "SHELL_MANIFEST_OK" in proc.stdout
        finally:
            if cleanup is not None:
                cleanup()

        with pytest.raises(ValueError, match="SSH"):
            toolbox.prepare_shell({"fleet_path": str(local_manifest), "role": "router"})
    finally:
        toolbox.close_all()


def test_tools_tunnel_cleans_up_partial_startup_resolves_zero_local_port_and_accepts_k8s_namespace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io

    from narwhal.deployment import tunnel_services as ts

    spawned: list[Any] = []

    class FakeProc:
        def __init__(self, argv: list[str], *, fail: bool) -> None:
            self.argv = argv
            self._rc: int | None = 1 if fail else None
            self.returncode = 1 if fail else 0
            self.stderr = io.StringIO("port-forward failed\n" if fail else "")
            self.terminated = False

        def poll(self) -> int | None:
            return self._rc

        def terminate(self) -> None:
            self.terminated = True
            self._rc = 0

        def wait(self, timeout: float | None = None) -> int:
            _ = timeout
            self._rc = 0 if self._rc is None else self._rc
            return self._rc

        def kill(self) -> None:
            self.terminated = True
            self._rc = -9

    fail_second = {"active": False}

    def fake_popen(argv: list[str], **_kwargs: Any) -> Any:
        should_fail = fail_second["active"] and len(spawned) == 1
        proc = FakeProc(list(argv), fail=should_fail)
        spawned.append(proc)
        return proc

    def fake_wait_local_port(proc: Any, local_port: int, **_kwargs: Any) -> None:
        assert local_port > 0
        if proc.poll() is not None:
            if proc.stderr is not None:
                proc.stderr.close()
            raise RuntimeError(f"tunnel exited on {local_port}")

    monkeypatch.setenv("NARWHAL_KUBECTL", "/usr/bin/kubectl")
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(ts, "wait_local_port", fake_wait_local_port)

    toolbox = Toolbox()
    ns_opened = toolbox.execute(
        "tunnel_open",
        {"fleet_path": "narwhal-prod", "forward": ":8000"},
    )
    assert ns_opened["ok"], ns_opened
    assert ns_opened["tunnels"][0]["local_port"] > 0
    assert spawned[0].argv[:4] == ["/usr/bin/kubectl", "-n", "narwhal-prod", "port-forward"]
    assert not spawned[0].argv[5].startswith("0:")
    toolbox.close_all()
    assert spawned[0].stderr.closed

    spawned.clear()
    fail_second["active"] = True
    k8s_manifest = tmp_path / "k8s-fleet.yaml"
    k8s_manifest.write_text(
        "apiVersion: narwhal-inference.com/v1alpha1\n"
        "kind: NarwhalFleet\n"
        "metadata:\n"
        "  name: fleet\n"
        "  namespace: narwhal-stage\n"
        "spec:\n"
        "  engines:\n"
        "    image: registry.example.com/engine@sha256:" + ("b" * 64) + "\n"
        "    model:\n"
        "      name: served\n"
        "    nodeCount: 2\n",
        encoding="utf-8",
    )
    partial = toolbox.execute(
        "tunnel_open",
        {"fleet_path": str(k8s_manifest), "service": "all"},
    )
    assert not partial["ok"]
    assert len(spawned) == 2
    assert spawned[0].terminated
    assert spawned[0].stderr.closed
    assert toolbox.list_tunnels() == []


def test_observe_start_writes_to_explicit_output_without_mutating_sys_stdout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    from types import SimpleNamespace

    from narwhal.observability.stack.make_targets import load_contract
    from narwhal.observability.stack.start import cli as start_cli

    original_stdout = sys.stdout
    seen_stdout: list[Any] = []

    class DummyStack:
        project = "narwhal-observability-demo"

        def retire_others(self) -> None:
            seen_stdout.append(sys.stdout)

        def up(self) -> None:
            seen_stdout.append(sys.stdout)

    monkeypatch.setattr(start_cli, "check_listeners", lambda *_a, **_k: None)
    monkeypatch.setattr(
        start_cli,
        "wait_ready",
        lambda services, *_a, **_k: {
            svc.name: SimpleNamespace(cid="1111222233334444", image=f"{svc.name}:v1")
            for svc in services
        },
    )
    monkeypatch.setattr(start_cli, "wait_collection", lambda *_a, **_k: ["scrape delayed"])

    env = {"NARWHAL_ROUTER_TOKEN": "ab" * 32, "NARWHAL_ROUTER_URL": "http://127.0.0.1:8000"}
    contract = load_contract(["http://127.0.0.1:8000"], None, fleet="demo")
    buf = io.StringIO()
    start_cli.start(
        env,
        DummyStack(),  # type: ignore[arg-type]
        contract,
        target_writer=lambda *_a: None,
        output=buf,
    )
    assert "warning: scrape delayed" in buf.getvalue()
    assert "ready at" in buf.getvalue()
    assert all(stream is original_stdout for stream in seen_stdout)

    monkeypatch.setattr(observe_cli, "compose_problem", lambda: None)
    monkeypatch.setattr(observe_cli, "ComposeStack", lambda **_k: DummyStack())
    monkeypatch.setattr(start_cli, "stage_artifacts", lambda *_a: None)
    seen_stdout.clear()
    doc = observe_cli.stack_up("demo", router_urls=["http://127.0.0.1:8000"], env=env)
    assert doc["status"] == "running"
    assert all(stream is original_stdout for stream in seen_stdout)


def test_tools_bundle_preview_surfaces_unreadable_artifact_error_in_rows(
    tmp_path: Path,
    fake_router_http: tuple[str, str],
) -> None:
    router_url, secret_token = fake_router_http
    toolbox = Toolbox()
    preview = toolbox.execute(
        "bundle_preview",
        {
            "router": router_url,
            "out": str(tmp_path / "bundle-out"),
            "fleet_path": str(tmp_path / "missing-fleet.yaml"),
        },
        secrets=(secret_token,),
    )
    assert preview["ok"]
    err_msg = preview["data"]["sources"][0]["error"]
    assert err_msg
    rendered = "\n".join("".join(seg[0] for seg in row) for row in preview["rows"])
    assert err_msg in rendered
