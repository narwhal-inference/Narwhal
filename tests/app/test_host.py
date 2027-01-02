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
import threading
import time

import pytest

from narwhal import command
from narwhal.app import host, node
from narwhal.app.fleets import Board
from narwhal.terminal import console

from .conftest import ASK, TOKEN, Scripted, answer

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

    def read(self) -> bool:
        """Read what the process wrote within a tenth of a second."""
        if select.select([self.fd], [], [], 0.1)[0]:
            try:
                chunk = os.read(self.fd, 65536)
            except OSError:
                return False
            if not chunk:
                return False
            self.output += chunk
            return True
        return False

    def type(self, *keys: bytes) -> None:
        """Send each key once the screen is still."""
        for key in keys:
            self.settle()
            os.write(self.fd, key)
        self.settle()

    def settle(self) -> None:
        """Read until the process writes nothing for a fifth of a second."""
        while select.select([self.fd], [], [], 0.2)[0]:
            if not self.read():
                return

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
    shell_hook = (
        "import os, sys\n"
        "from narwhal.app import host, node\n"
        "from narwhal.app.fleets import Board\n"
        "app = host.Host(node.find(), Board(lambda: []))\n"
        "app._tools.prepare_shell = lambda _p: (\n"
        "    [\n"
        "        sys.executable,\n"
        "        '-c',\n"
        "        \"import sys, time; print('HOST_SHELL_OK', flush=True); \"\n"
        '        "time.sleep(0.08); "\n'
        "        \"print('CHILD_READ:' + sys.stdin.readline().strip(), flush=True)\",\n"
        "    ],\n"
        "    dict(os.environ), None, 'ssh lab'\n"
        ")\n"
        "raise SystemExit(app.run())\n"
    )
    session = Session(shell_hook)
    session.until(b"No fleet is running")
    opened = session.output.count(ENTER_SCREEN)

    session.type(b"t", b"4", b"\x1b[B", b"\x1b[B", b"\x1b[B", b"\x1b[B", b"\r")
    session.until(b"HOST_SHELL_OK")
    os.write(session.fd, b"typed_ahead\n")
    session.until(b"CHILD_READ:typed_ahead", seconds=5)
    session.until(b"Closed host shell (ssh lab)")
    session.type(b"q")

    assert session.finish() == 0
    assert b"HOST_SHELL_OK" in session.output
    assert session.output.count(ENTER_SCREEN) > opened
    assert session.output.count(ENTER_SCREEN) == session.output.count(LEAVE_SCREEN)


def test_the_app_receives_no_credential(source, stand_in, tmp_path, monkeypatch):
    seen = tmp_path / "seen.json"
    binary = stand_in(
        'writes.write(\'{"type":"ready"}\\n\')\n'
        "got = []\n"
        "kinds = lambda: [json.loads(line)['type'] for line in got]\n"
        "while kinds().count('state') < 3 or 'areas' not in kinds():\n"
        "    got.append(reads.readline())\n"
        f"json.dump([got, dict(os.environ), sys.argv], open({str(seen)!r}, 'w'))\n"
    )
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    monkeypatch.setenv("NARWHAL_ENGINE_API_KEY", "engine-secret")
    monkeypatch.setattr(host.termios, "tcgetattr", lambda _: [])
    monkeypatch.setattr(host, "PUSH_S", 0.05)
    line = Scripted(answer(), repeat=True)
    board = Board(lambda: [source()], connect=lambda _: line, interval_s=0.01)

    assert host.Host(binary, board).run() == 0

    messages, environment, _ = json.loads(seen.read_text())
    assert [json.loads(line)["type"] for line in messages][:2] == ["hello", "state"]
    assert "127.0.0.1:1" in "".join(messages)
    assert TOKEN not in seen.read_text()
    assert "engine-secret" not in seen.read_text()
    assert not [name for name in environment if "TOKEN" in name or "KEY" in name]


def test_hello_precedes_state_when_startup_exceeds_push_interval(
    source, stand_in, tmp_path, monkeypatch
):
    seen = tmp_path / "seen.json"
    binary = stand_in(
        "import time\n"
        "time.sleep(0.06)\n"
        'writes.write(\'{"type":"ready"}\\n\')\n'
        "got = [reads.readline(), reads.readline()]\n"
        f"json.dump(got, open({str(seen)!r}, 'w'))\n"
    )
    monkeypatch.setattr(host.termios, "tcgetattr", lambda _: [])
    monkeypatch.setattr(host, "PUSH_S", 0.01)
    board = Board(lambda: [source()], connect=lambda _: Scripted(answer(), repeat=True))

    assert host.Host(binary, board).run() == 0

    messages = json.loads(seen.read_text())
    assert [json.loads(line)["type"] for line in messages] == ["hello", "state"]


STANDS_IN = """
import os, sys
from narwhal.app import host, node
from narwhal.app.fleets import Board
app = host.Host(node.find(), Board(lambda: []))
app._tools.prepare_shell = lambda _p: (
    [sys.executable, "-c", {code!r}, "one"],
    dict(os.environ),
    None,
    "ssh lab",
)
raise SystemExit(app.run())
"""
SLOW_TO_STOP = """
import signal, sys, threading
print("running", sys.argv[1], flush=True)
stopped = threading.Event()
def stop(number, _):
    threading.Event().wait(0.2)
    print("cleaned up after", signal.Signals(number).name, flush=True)
    stopped.set()
signal.signal(signal.SIGINT, stop)
signal.signal(signal.SIGTERM, stop)
while not stopped.wait(0.05):
    pass
"""


def start_command(code):
    """Open the app and run the host shell entry, which the code replaces."""
    session = Session(STANDS_IN.format(code=code))
    session.until(b"No fleet is running")
    session.type(b"t", b"4", b"\x1b[B", b"\x1b[B", b"\x1b[B", b"\x1b[B", b"\r")
    return session


@pytest.mark.slow
@pytest.mark.timeout(30)
@needs_node
def test_ctrl_c_lets_a_command_clean_up_and_returns_to_the_app():
    session = start_command(SLOW_TO_STOP)
    session.until(b"running one")

    session.type(b"\x03")
    session.until(b"You stopped narwhal ssh lab")
    os.write(session.fd, b"q")

    assert session.finish() == 0
    assert b"cleaned up after SIGINT" in session.output


@pytest.mark.slow
@pytest.mark.timeout(30)
@needs_node
def test_a_failed_command_reports_its_exit_status():
    session = start_command("import sys; print('running', sys.argv[1]); sys.exit(3)")
    session.until(b"ssh lab exited with status 3")
    os.write(session.fd, b"q")

    assert session.finish() == 0


@pytest.mark.slow
@pytest.mark.timeout(30)
@needs_node
@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGHUP])
def test_a_signal_stops_the_command_and_the_app(number):
    session = start_command(SLOW_TO_STOP)
    session.until(b"running one")

    os.kill(session.pid, number)

    assert session.finish() == 128 + number
    assert b"cleaned up after SIGTERM" in session.output
    assert b"Error" not in session.output


@pytest.mark.slow
@pytest.mark.timeout(30)
@needs_node
@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGHUP])
def test_a_signal_restores_the_terminal(number):
    session = Session(OPEN)
    session.until(b"No fleet is running")

    os.kill(session.pid, number)

    assert session.finish() == 128 + number
    assert session.output.count(ENTER_SCREEN) == session.output.count(LEAVE_SCREEN) == 1
    assert termios.tcgetattr(session.fd)[3] & termios.ICANON


@pytest.mark.parametrize("code", ["sys.exit(1)", "sys.exit(0)", None])
def test_a_node_that_cannot_start_the_app_gives_no_status(stand_in, tmp_path, monkeypatch, code):
    monkeypatch.setattr(host.termios, "tcgetattr", lambda _: [])
    monkeypatch.setattr(host.termios, "tcsetattr", lambda *_: None)
    binary = stand_in(code) if code else tmp_path / "missing"

    assert host.Host(binary, Board(lambda: [])).run() is None


def test_an_interrupt_between_commands_does_not_end_the_app(stand_in, monkeypatch):
    monkeypatch.setattr(host.termios, "tcgetattr", lambda _: [])
    binary = stand_in('writes.write(\'{"type":"ready"}\\n\')\nreads.readline()\n')
    app = host.Host(binary, Board(lambda: []))
    handled = []

    def handle(message):
        handled.append(message)
        app._ready = True
        app._send({"type": "hello"})
        raise KeyboardInterrupt

    monkeypatch.setattr(app, "_handle", handle)

    assert app.run() == 0
    assert handled == [{"type": "ready"}]


@pytest.mark.timeout(25)
def test_a_command_keeps_the_look_and_ignores_modules_in_this_directory(tmp_path, monkeypatch):
    (tmp_path / "yaml.py").write_text("raise SystemExit('the wrong yaml')")
    monkeypatch.chdir(tmp_path)
    token = console.set_theme_mode("light")
    try:
        argv = host._command(("card", "list", "--format", "json"))
    finally:
        console.reset_theme_mode(token)

    assert argv[4:6] == ["--theme", "light"]
    assert subprocess.run(argv, capture_output=True, timeout=20).returncode == 0


@pytest.mark.parametrize(
    ("name", "fleet"),
    [("deploy down --delete", None), ("ask", "/etc"), ("ask", None), ("ask --run x", "/runs/a")],
)
def test_the_app_cannot_name_a_command_or_a_directory_of_its_own(with_fleet, name, fleet):
    app, ran = with_fleet
    app._run(name, fleet)

    assert ran == []


def test_ask_runs_the_chat_of_the_chosen_fleet(with_fleet, capsys):
    app, ran = with_fleet
    app._run("ask", "/runs/a")

    assert ran == [ASK]
    assert "$ narwhal fleet ask --target local --run /runs/a" in capsys.readouterr().out


def test_a_fleet_is_saved_from_the_app_and_a_mistake_is_answered(with_fleet, monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    app, sent = with_fleet[0], []
    monkeypatch.setattr(app, "_send", sent.append)

    app._handle({"type": "save", "name": "lab", "location": "me@lab:runs/dev"})
    app._handle({"type": "save", "name": "lab", "location": "me@lab:runs/other"})
    app._handle({"type": "save", "name": "new", "location": "missing.yaml"})

    answers = [one for one in sent if one["type"] == "saved"]
    assert [(one["location"], one["error"][:22]) for one in answers] == [
        ("me@lab:runs/dev", ""),
        ("", "lab already names me@l"),
        ("", "no fleet file or run d"),
    ]
    assert host.names.load()["lab"].host == "me@lab"


def views(app, monkeypatch, *asked):
    """Give the app view requests, let it read them, and return what it sent."""
    sent, done = [], threading.Event()
    monkeypatch.setattr(app, "_send", lambda message: (sent.append(message), done.set()))
    for fleet, name in asked:
        app._handle({"type": "view", "fleet": fleet, "engine": "", "name": name})
    reader = threading.Thread(target=app._read_views, daemon=True)
    reader.start()
    assert done.wait(5)
    app._views.put(None)
    reader.join(5)
    assert not reader.is_alive()
    return [(one["fleet"], one["name"], one["rows"]) for one in sent]


def test_the_newest_view_request_wins(with_fleet, monkeypatch):
    [(fleet, name, rows)] = views(
        with_fleet[0], monkeypatch, ("/runs/a", "logs"), ("/runs/a", "explain")
    )

    assert (fleet, name) == ("/runs/a", "explain")
    assert rows[0] == [("split", "strong")]


def test_a_view_of_an_unknown_directory_is_empty(with_fleet, monkeypatch):
    assert views(with_fleet[0], monkeypatch, ("/etc", "logs")) == [("/etc", "logs", [])]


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
def test_without_node_zero_arg_offers_install_or_reports_actionable_error(
    monkeypatch, capsys, reply, installed
):
    asked = []
    monkeypatch.setattr(host, "usable", lambda: True)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(host, "offer", lambda: host_offer(ask=lambda _: reply, install=install))
    monkeypatch.setattr(node, "find", lambda: None)
    calls = 0

    def fake_open_app():
        nonlocal calls
        calls += 1
        return 0 if (installed and calls > 1) else None

    monkeypatch.setattr(host, "open_app", fake_open_app)
    host_offer = ORIGINAL_OFFER

    def install():
        asked.append(True)
        return True

    code = command.main([])

    captured = capsys.readouterr()
    assert bool(asked) == installed
    if installed:
        assert code == 0
    else:
        assert code == 2
        assert "narwhal-inference[app]" in captured.err
        assert "narwhal --help" in captured.err


ORIGINAL_OFFER = host.offer

TEN_MINUTES_76_ENGINES = """
import contextlib, itertools, json, os, pathlib, subprocess, sys, termios, threading, time
from narwhal.app import host, node
from narwhal.app.fleets import Board, Source

with contextlib.suppress(OSError):
    termios.tcsetwinsize(sys.stdout.fileno(), (60, 200))

def dense_tick(tick: int):
    prefill = [f"n{i}" for i in range(1, 25)]
    decode = [f"n{i}" for i in range(25, 77)]
    if tick % 15 == 0 and tick > 0:
        prefill.append(decode.pop(0))
    resident = {
        f"n{i}": {"prefill": (tick + i) % 3, "decode": (tick + i) % 7} for i in range(1, 77)
    }
    load = {f"n{i}": round(((tick + i) % 10) / 10.0, 2) for i in range(1, 77)}
    residency = {f"n{i}": [f"prefix-{j}" for j in range(16)] for i in range(1, 77)}
    flips = [
        {"iid": f"n{(k % 76) + 1}", "from": "decode", "to": "prefill", "at": float(k)}
        for k in range(max(0, tick - 20), tick)
    ]
    state = {
        "schema": "narwhal.state",
        "journal_run": "run-76",
        "started_at": 1000.0,
        "pools": {"prefill": prefill, "decode": decode},
        "resident": resident,
        "load": load,
        "residency": residency,
        "ejected": [],
        "draining": [],
        "quarantined": [],
        "flips": flips,
        "ha": {"role": "primary", "epoch": 2, "holder": "r0"},
        "slo": {"ttft_s": 0.5, "tpot_s": 0.05},
        "control": {
            "advisory": False,
            "decisions": tick + 1,
            "flips": {"to_prefill": tick // 15, "to_decode": 0},
            "last_decision": {
                "result": "held",
                "reason": "balanced",
                "prefill": len(prefill),
                "decode": len(decode),
                "current_prefill": len(prefill),
                "current_decode": len(decode),
            },
        },
    }
    served = (tick + 1) * 12
    metrics = "\\n".join(
        [
            f'narwhal_ttft_seconds_bucket{{le="0.1"}} {served * 0.4:.0f}',
            f'narwhal_ttft_seconds_bucket{{le="0.25"}} {served * 0.9:.0f}',
            f'narwhal_ttft_seconds_bucket{{le="0.5"}} {served}',
            f'narwhal_ttft_seconds_bucket{{le="+Inf"}} {served}',
            f'narwhal_tpot_seconds_bucket{{le="0.02"}} {served * 0.6:.0f}',
            f'narwhal_tpot_seconds_bucket{{le="0.05"}} {served}',
            f'narwhal_tpot_seconds_bucket{{le="+Inf"}} {served}',
            f"narwhal_served_total {served}",
            f"narwhal_slo_met_total {served}",
            f"narwhal_output_tokens_total {served * 64}",
        ]
    )
    return state, metrics

ticks = iter(range(600))

class Feed:
    about = {}
    paced = True
    def fetch(self):
        time.sleep(0.008)
        return dense_tick(next(ticks))
    def close(self):
        pass

clock = itertools.count().__next__
src = Source("scale", "/runs/scale", "http://127.0.0.1:18000", ("ab" * 32,), "qwen-72b", 76)
board = Board(
    lambda: [src], connect=lambda _: Feed(), interval_s=0.005, discover_s=60.0, clock=clock
)
host.PUSH_S = 0.02
app = host.Host(node.find(), board)

def proc_rss_mb(pid: int) -> dict[str, float]:
    out = {}
    for line in pathlib.Path(f"/proc/{pid}/status").read_text().splitlines():
        if line.startswith(("VmRSS:", "VmHWM:")):
            key, val = line.split(":", 1)
            out[key] = round(int(val.strip().split()[0]) / 1024.0, 2)
    return out

def monitor():
    app._started.wait(10)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        snap = board.snapshot()
        if snap["fleets"] and (snap["fleets"][0].get("served") or 0) >= 600 * 12:
            break
        time.sleep(0.02)
    app._send(board.snapshot())
    time.sleep(0.25)
    children = subprocess.run(
        ["pgrep", "-f", "-P", str(os.getpid()), "app.mjs"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    node_pid = int(children[0])
    report = {
        "served": board.snapshot()["fleets"][0].get("served"),
        "python": proc_rss_mb(os.getpid()),
        "node": proc_rss_mb(node_pid),
    }
    target = pathlib.Path(os.environ["RSS_REPORT"])
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(report))
    tmp.replace(target)

threading.Thread(target=monitor, daemon=True).start()
raise SystemExit(app.run())
"""


@pytest.mark.slow
@pytest.mark.timeout(30)
@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc/<pid>/status")
@needs_node
def test_76_engines_over_600_ticks_stays_under_200_mb_combined_rss(tmp_path):
    report_path = tmp_path / "rss.json"
    session = Session(TEN_MINUTES_76_ENGINES, RSS_REPORT=str(report_path))

    deadline = time.monotonic() + 25
    while not report_path.is_file():
        assert time.monotonic() < deadline, session.output[-2000:]
        session.read()
    os.write(session.fd, b"q")

    assert session.finish() == 0
    report = json.loads(report_path.read_text())
    assert report["served"] == 7200
    combined_rss = report["python"]["VmRSS"] + report["node"]["VmRSS"]
    combined_hwm = report["python"]["VmHWM"] + report["node"]["VmHWM"]
    assert combined_rss < 200.0, report
    assert combined_hwm < 200.0, report


def test_host_secrets_for_saved_fleet_includes_link_about_tokens(tmp_path):
    from narwhal.app.fleets import Source

    link = Scripted(answer(10), repeat=True)
    remote_token = "cd" * 32
    link.about = {"secrets": (remote_token,)}
    saved_src = Source(
        "ssh-prod",
        "prod-host:/runs/dev",
        "",
        (),
        target="prod-host",
        reach=("--fleet", "ssh-prod"),
    )
    board = Board(lambda: [saved_src], connect=lambda _: link)
    try:
        board.refresh()
        tracker = board.tracker(saved_src.location)
        assert tracker is not None
        assert tracker.poll()

        app_host = host.Host(tmp_path / "node", board)
        assert app_host._secrets_for(saved_src.location) == (remote_token,)
    finally:
        board.stop()
