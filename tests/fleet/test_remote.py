"""Tests for a local fleet that runs on another machine."""

from __future__ import annotations

import getpass
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from narwhal.fleet import remote
from narwhal.fleet.remote import RemoteFleetError, RemoteRun

TOKEN = "cd" * 32
SSHD = shutil.which("sshd") or "/usr/sbin/sshd"
pytestmark = [
    pytest.mark.slow,
    pytest.mark.timeout(30),
    pytest.mark.skipif(
        not (Path(SSHD).is_file() and shutil.which("ssh-keygen")), reason="needs an SSH server"
    ),
]


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    """SSH server on loopback that accepts one key, and the client command that reaches it."""
    home = tmp_path_factory.mktemp("ssh")
    for name in ("host", "client"):
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(home / name)], check=True
        )
    shutil.copy(home / "client.pub", home / "authorized")
    port = free_port()
    (home / "sshd_config").write_text(
        f"ListenAddress 127.0.0.1:{port}\nHostKey {home}/host\nPidFile none\n"
        f"AuthorizedKeysFile {home}/authorized\nStrictModes no\nUsePAM no\n"
        "PasswordAuthentication no\nAllowStreamLocalForwarding yes\nLogLevel ERROR\n"
    )
    (home / "ssh_config").write_text(
        f"Host lab\n  HostName 127.0.0.1\n  Port {port}\n  User {getpass.getuser()}\n"
        f"  IdentityFile {home}/client\n  IdentitiesOnly yes\n  StrictHostKeyChecking no\n"
        f"  UserKnownHostsFile {home}/known\n  LogLevel ERROR\n"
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
def router():
    """Router that answers with the token that it receives."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            """Stay silent."""

        def do_GET(self) -> None:
            """Answer with the authorization header."""
            body = str(self.headers.get("authorization")).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()


@pytest.fixture
def run(tmp_path, router):
    """Run directory of a local fleet, with a space and a quote in its path."""
    root = tmp_path / "it's a run"
    root.mkdir()
    (root / "instance.json").write_text(
        json.dumps({"router_url": f"http://127.0.0.1:{router}"}, indent=2)
    )
    (root / "router-token").write_text(TOKEN + "\n")
    return root


@pytest.fixture
def connect(server):
    """Open remote runs and close them after the test."""
    opened = []

    def build(run, host="lab"):
        opened.append(RemoteRun(host, str(run), ssh=server))
        return opened[-1]

    yield build
    for one in opened:
        one.close()


def ask(one: RemoteRun) -> str:
    with httpx.Client(transport=httpx.HTTPTransport(uds=str(one.socket()))) as client:
        headers = {"Authorization": f"Bearer {one.token}"}
        return client.get("http://router/", headers=headers, timeout=5).text


def test_the_router_answers_through_ssh_with_the_token_of_the_fleet(connect, run):
    one = connect(run)

    assert ask(one) == f"Bearer {TOKEN}"
    assert stat.S_IMODE(one.socket().parent.stat().st_mode) == 0o700


def test_the_token_is_on_no_command_line(connect, run):
    one = connect(run)
    one.socket()

    shown = subprocess.run(
        ["ps", "-ww", "-eo", "args"], capture_output=True, text=True, check=True
    ).stdout

    assert TOKEN not in shown
    assert str(one.socket()) in shown


def test_a_dropped_connection_opens_again(connect, run):
    one = connect(run)
    first = one.socket()
    assert one.socket() == first

    os.kill(one._process.pid, signal.SIGKILL)
    one._process.wait()

    assert ask(one) == f"Bearer {TOKEN}"
    assert not first.parent.exists()


def test_refresh_follows_a_fleet_that_moved_to_another_port(connect, run):
    one = connect(run)
    (run / "instance.json").write_text(json.dumps({"router_url": "http://127.0.0.1:9"}))
    one.socket()
    (run / "instance.json").write_text(json.dumps({"router_url": "http://127.0.0.1:10"}))

    one.refresh()
    one.socket()

    assert one.address == "http://127.0.0.1:10"


def test_close_ends_the_connection_and_removes_the_socket(connect, run):
    one = connect(run)
    path, process = one.socket(), one._process

    one.close()

    assert process.poll() is not None
    assert not path.parent.exists()


@pytest.mark.parametrize(
    ("prepare", "message"),
    [
        (lambda run: shutil.rmtree(run), "has no directory"),
        (lambda run: (run / "instance.json").unlink(), "holds no local fleet"),
        (lambda run: (run / "instance.json").write_text("{"), "are damaged"),
        (lambda run: (run / "instance.json").write_text("{}"), "are damaged"),
    ],
    ids=["no-directory", "no-fleet", "not-json", "no-address"],
)
def test_a_missing_fleet_is_explained(connect, run, prepare, message):
    prepare(run)

    with pytest.raises(RemoteFleetError, match=message):
        connect(run).socket()


def test_a_host_out_of_reach_is_not_asked_again_at_once(connect, run, monkeypatch):
    one = connect(run, host="nowhere.invalid")
    with pytest.raises(RemoteFleetError, match=r"cannot reach nowhere.invalid over SSH: \S+"):
        one.socket()
    monkeypatch.setattr(remote.subprocess, "run", lambda *_, **__: pytest.fail("asked again"))

    with pytest.raises(RemoteFleetError, match=r"cannot reach nowhere.invalid"):
        one.socket()


@pytest.mark.parametrize("host", ["-oProxyCommand=touch /tmp/x", "a b", "", "a;b", "$(id)"])
def test_a_host_cannot_carry_an_option_or_a_command(host):
    with pytest.raises(ValueError, match="not an SSH destination"):
        RemoteRun(host, "runs/dev")


def test_a_run_directory_cannot_carry_a_command(connect, tmp_path):
    marker = tmp_path / "ran"

    with pytest.raises(RemoteFleetError, match="has no directory"):
        connect(f"x; touch {marker}; $(touch {marker})").socket()

    assert not marker.exists()


def test_a_path_under_home_expands_on_the_other_machine():
    assert remote._quoted("~/runs/dev") == '"$HOME"/runs/dev'
    assert remote._quoted("~/it's") == "\"$HOME\"'/it'\"'\"'s'"


OPENS = """
import sys
from narwhal.fleet.remote import RemoteRun
one = RemoteRun("lab", sys.argv[1], ssh=("ssh", "-F", sys.argv[2]))
one.socket()
print(one._process.pid, flush=True)
sys.stdin.readline()
"""


def test_the_tunnel_ends_when_its_program_is_killed(server, run):
    process = subprocess.Popen(
        [sys.executable, "-c", OPENS, str(run), server[2]],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    tunnel = int(process.stdout.readline())

    process.kill()
    process.wait()

    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        state = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(tunnel)], capture_output=True, text=True
        ).stdout.strip()
        if not state or state.startswith("Z"):
            return
    os.kill(tunnel, signal.SIGKILL)
    raise AssertionError("the tunnel outlived its program")
