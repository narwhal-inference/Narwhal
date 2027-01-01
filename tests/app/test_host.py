"""Tests for the process that runs the app."""

from __future__ import annotations

import json
import os
import pty
import select
import signal
import subprocess
import sys
import termios
import time

import pytest

from narwhal import command
from narwhal.app import host, node
from narwhal.app.fleets import Board

from .conftest import TOKEN, answer

ENTER_SCREEN, LEAVE_SCREEN = b"\x1b[?1049h", b"\x1b[?1049l"


class Session:
    """Child Python process on its own terminal."""

    def __init__(self, code: str, **env: str) -> None:
        self.output = b""
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.environ.update({"TERM": "xterm-256color", **env})
            os.environ.pop("CI", None)
            os.execv(sys.executable, [sys.executable, "-c", code])
        termios.tcsetwinsize(self.fd, (36, 120)) if hasattr(termios, "tcsetwinsize") else None

    def until(self, text: bytes, seconds: float = 15) -> None:
        """Read until the text appears."""
        deadline = time.monotonic() + seconds
        while text not in self.output:
            assert time.monotonic() < deadline, self.output[-2000:]
            self.read()

    def read(self) -> None:
        """Read what the process wrote within a tenth of a second."""
        if select.select([self.fd], [], [], 0.1)[0]:
            try:
                self.output += os.read(self.fd, 65536)
            except OSError:
                return

    def type(self, *keys: bytes) -> None:
        """Send each key once the screen is still."""
        for key in keys:
            os.write(self.fd, key)
            while select.select([self.fd], [], [], 0.2)[0]:
                self.read()

    def finish(self, seconds: float = 10) -> int:
        """Read until the process exits and return its exit status."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.read()
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                for _ in range(3):
                    self.read()
                return os.waitstatus_to_exitcode(status)
        os.kill(self.pid, signal.SIGKILL)
        raise AssertionError("the process did not exit")


OPEN = """
from narwhal.app import host, node
from narwhal.app.fleets import Board
raise SystemExit(host.Host(node.find(), Board(lambda: [])).run())
"""
needs_node = pytest.mark.skipif(node.find() is None, reason="needs Node 22 or later")


@pytest.mark.slow
@pytest.mark.timeout(30)
@needs_node
def test_the_app_opens_and_closes_cleanly():
    session = Session(OPEN)

    session.until(b"No fleet is running")
    os.write(session.fd, b"q")

    assert session.finish() == 0
    assert session.output.count(ENTER_SCREEN) == session.output.count(LEAVE_SCREEN) == 1


@pytest.mark.slow
@pytest.mark.timeout(30)
@needs_node
def test_a_killed_app_restores_the_terminal_and_fails():
    session = Session(OPEN)
    session.until(b"No fleet is running")
    before = termios.tcgetattr(session.fd)
    child = subprocess.run(["pgrep", "-P", str(session.pid)], capture_output=True, text=True)

    os.kill(int(child.stdout.split()[0]), signal.SIGKILL)

    assert session.finish() == 1
    assert LEAVE_SCREEN in session.output
    assert b"the app stopped" in session.output
    assert termios.tcgetattr(session.fd)[3] & termios.ICANON != before[3] & termios.ICANON


@pytest.mark.slow
@pytest.mark.timeout(30)
@needs_node
def test_the_app_ends_with_the_python_process():
    session = Session(OPEN)
    session.until(b"No fleet is running")
    child = subprocess.run(["pgrep", "-P", str(session.pid)], capture_output=True, text=True)
    app = int(child.stdout.split()[0])

    os.kill(session.pid, signal.SIGKILL)

    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        session.read()
        try:
            os.kill(app, 0)
        except ProcessLookupError:
            break
    else:
        raise AssertionError("the app is still running")
    assert LEAVE_SCREEN in session.output


@pytest.mark.slow
@pytest.mark.timeout(30)
@needs_node
def test_a_command_takes_the_terminal_and_returns_it():
    session = Session(
        OPEN.replace("raise", "host.areas.RUNS['doctor'] = (('card', 'list'),)\nraise")
    )
    session.until(b"No fleet is running")

    session.type(b"/", b"doctor", b"\r", b"\r")
    session.until(b"Press Enter to return")
    opened = session.output.count(ENTER_SCREEN)
    os.write(session.fd, b"\n")
    deadline = time.monotonic() + 10
    while session.output.count(ENTER_SCREEN) == opened and time.monotonic() < deadline:
        session.read()
    os.write(session.fd, b"q")

    assert session.finish() == 0
    assert b"$ narwhal card list" in session.output
    assert session.output.count(ENTER_SCREEN) == session.output.count(LEAVE_SCREEN) == 2


def test_the_app_receives_no_credential(source, stand_in, tmp_path, monkeypatch):
    seen = tmp_path / "seen.json"
    binary = stand_in(
        'writes.write(\'{"type":"ready"}\\n\')\n'
        "got = [reads.readline(), reads.readline(), reads.readline()]\n"
        f"json.dump([got, dict(os.environ), sys.argv], open({str(seen)!r}, 'w'))\n"
    )
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    monkeypatch.setenv("NARWHAL_ENGINE_API_KEY", "engine-secret")
    monkeypatch.setattr(host.termios, "tcgetattr", lambda _: [])
    monkeypatch.setattr(host, "PUSH_S", 0.05)
    board = Board(lambda: [source()], fetch=lambda _: answer(), interval_s=0.01)

    assert host.Host(binary, board).run() == 0

    messages, environment, _ = json.loads(seen.read_text())
    assert [json.loads(line)["type"] for line in messages] == ["hello", "state", "state"]
    assert "127.0.0.1:1" in messages[-1]
    assert TOKEN not in seen.read_text()
    assert "engine-secret" not in seen.read_text()
    assert not [name for name in environment if "TOKEN" in name or "KEY" in name]


def test_the_app_cannot_name_a_command_of_its_own(monkeypatch, capsys):
    ran = []
    monkeypatch.setattr(host.subprocess, "run", lambda *args, **_: ran.append(args))
    monkeypatch.setattr("builtins.input", lambda *_: "")

    host.Host(None, Board(lambda: []))._run("deploy down --delete")

    assert ran == []


@pytest.mark.parametrize(
    ("stdin", "stdout", "term", "expected"),
    [
        (True, True, "xterm", True),
        (False, True, "xterm", False),
        (True, False, "xterm", False),
        (True, True, "dumb", False),
    ],
)
def test_the_app_needs_a_whole_terminal(monkeypatch, stdin, stdout, term, expected):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: stdin, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: stdout)
    monkeypatch.setenv("TERM", term)

    assert host.usable() == expected


@pytest.mark.parametrize(("reply", "installed"), [("y", True), ("", False), ("n", False)])
def test_without_node_the_welcome_view_offers_to_install_it(monkeypatch, capsys, reply, installed):
    asked = []
    monkeypatch.setattr(host, "usable", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(host, "offer", lambda: host_offer(ask=lambda _: reply, install=install))
    monkeypatch.setattr(node, "find", lambda: None)
    monkeypatch.setattr(host, "open_app", lambda: None)
    host_offer = ORIGINAL_OFFER

    def install():
        asked.append(True)
        return True

    assert command.main([]) == 0

    shown = capsys.readouterr().out
    assert "Command families" in shown
    assert bool(asked) == installed
    assert (node.INSTALL in shown) != installed


ORIGINAL_OFFER = host.offer
