"""Tests for all `narwhal fleet` actions and PTY navigation in the terminal app."""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from narwhal import command
from narwhal.app import node
from narwhal.app.actions import ACTIONS, FLEET_TARGET, Runner, build_argv, failure, outcome

from .conftest import TOKEN
from .test_host import Session

REACH = ("--target", "local", "--run", "/runs/a")
needs_node = pytest.mark.skipif(node.find() is None, reason="needs Node 22 or later")


@pytest.mark.parametrize(
    ("action", "target", "entry", "allow_outage"),
    [
        ("drain", "n1", "", False),
        ("drain", FLEET_TARGET, "", False),
        ("readmit", "n1", "", False),
        ("restart", "n1", "", False),
        ("restart", "router", "", True),
        ("restart", "standby-router", "", False),
        ("join", "n3", "", False),
        ("join", "", "/tmp/entry.json", False),
        ("remove", "n1", "", False),
        ("reset", FLEET_TARGET, "", False),
        ("cordon", "n1", "", False),
        ("restore", "n1", "", False),
        ("restore", FLEET_TARGET, "", False),
        ("autoscale", FLEET_TARGET, "", False),
    ],
)
def test_every_fleet_action_builds_a_valid_non_interactive_cli_command(
    action: str,
    target: str,
    entry: str,
    allow_outage: bool,
) -> None:
    argv = list(build_argv(action, target, REACH, entry=entry, allow_outage=allow_outage))

    args = command.build_parser().parse_args(argv)

    assert set(ACTIONS) == {
        "drain",
        "readmit",
        "restart",
        "join",
        "remove",
        "reset",
        "cordon",
        "restore",
        "autoscale",
    }
    assert args.action == action
    assert getattr(args, "yes", True)
    assert isinstance(args, argparse.Namespace)


@pytest.mark.parametrize(
    ("status", "output", "shown"),
    [
        (0, "{}", ""),
        (2, json.dumps({"errors": [{"message": "no such engine"}]}), "no such engine"),
        (1, json.dumps({"data": {"changes": [{"error": None}, {"error": "busy"}]}}), "busy"),
        (1, json.dumps({"data": {"error": "degraded"}}), "degraded"),
        (1, "not json", "exit status 1"),
        (-9, "", "exit status -9"),
        (3, "[]", "exit status 3"),
    ],
)
def test_a_failure_names_its_cause(status: int, output: str, shown: str) -> None:
    assert failure(status, output) == shown


def test_outcome_formats_changes_steps_and_autoscale_matching_fleet_cli() -> None:
    change_doc = json.dumps(
        {
            "status": "success",
            "data": {
                "changes": [
                    {
                        "action": "drain",
                        "engine": "n1",
                        "router": "http://127.0.0.1:8000",
                        "outcome": "ok",
                        "reason": "draining",
                    }
                ]
            },
        }
    )
    summary, err = outcome(0, change_doc, action="drain")
    assert err == ""
    assert "drain n1 at http://127.0.0.1:8000: ok (draining)" in summary

    refused_doc = json.dumps(
        {
            "status": "failed_gate",
            "data": {
                "changes": [
                    {
                        "action": "remove",
                        "engine": "n1",
                        "outcome": "refused",
                        "error": "router refused removal: minimum prefill floor is 1",
                    }
                ]
            },
            "errors": [{"message": "router refused removal: minimum prefill floor is 1"}],
        }
    )
    _, refused_err = outcome(1, refused_doc, action="remove")
    assert "router refused removal: minimum prefill floor is 1" in refused_err


def run_scripted_action(code: str) -> tuple[Runner, list[tuple[str, str]], threading.Event]:
    """Start one action backed by inline Python `code` and return `(runner, results, done)`."""
    results: list[tuple[str, str]] = []
    done = threading.Event()
    runner = Runner(lambda argv: [sys.executable, "-c", code, *argv])
    runner.start(
        "drain",
        "n1",
        REACH,
        lambda summary, err: (results.append((summary, err)), done.set()),
    )
    return runner, results, done


def test_an_action_runs_in_its_own_session_and_reports_its_result() -> None:
    code = (
        "import json, os, sys\n"
        "print(json.dumps({'errors': [{'message': f'{os.getsid(0) == os.getpid()} '"
        "+ ' '.join(sys.argv[1:])}]}))\nsys.exit(1)"
    )
    _, results, done = run_scripted_action(code)

    assert done.wait(10)
    assert results == [("", f"True fleet drain n1 {' '.join(REACH)} --yes --format json")]


def test_closing_waits_for_a_running_action(capsys: pytest.CaptureFixture[str]) -> None:
    runner, results, _ = run_scripted_action(
        "import sys; sys.stdin.read(); import time; time.sleep(0.4)"
    )

    assert runner.busy
    runner.finish()

    assert results == [("", "")]
    assert "Waiting for narwhal fleet drain n1 to finish" in capsys.readouterr().out


class Started:
    """Stub runner recording started actions and returning a token-bearing refusal."""

    title = "narwhal fleet drain n1"

    def __init__(self, busy: bool = False) -> None:
        self.busy = busy
        self.started: list[tuple[str, str, tuple[str, ...]]] = []

    def start(
        self,
        action: str,
        engine: str,
        reach: tuple[str, ...],
        done: Any,
        **_kwargs: Any,
    ) -> None:
        """Record the action call and trigger `done` with a token-tainted error."""
        self.started.append((action, engine, tuple(reach)))
        done("", f"refused {TOKEN}")


@pytest.mark.parametrize(
    ("action", "fleet", "engine", "busy", "error"),
    [
        ("drain", "/runs/a", "n1", False, "refused"),
        ("unknown", "/runs/a", "n1", False, "cannot be changed"),
        ("drain", "/etc", "n1", False, "cannot be changed"),
        ("drain", "/runs/a", "--wave", False, "no longer in this fleet"),
        ("drain", "/runs/a", "n99", False, "no longer in this fleet"),
        ("drain", "/runs/a", "n1", True, "is still running"),
    ],
)
def test_the_app_validates_targets_and_runs_one_action_at_a_time(
    with_fleet: Any,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    fleet: str,
    engine: str,
    busy: bool,
    error: str,
) -> None:
    app, sent = with_fleet[0], []
    runner = Started(busy)
    monkeypatch.setattr(app, "_runner", runner)
    monkeypatch.setattr(app, "_send", sent.append)

    app._handle({"type": "act", "action": action, "fleet": fleet, "engine": engine})

    assert error in sent[-1]["error"]
    assert TOKEN not in sent[-1]["error"]
    expected = [("drain", "n1", REACH)] if error == "refused" else []
    assert runner.started == expected


def test_host_act_reports_runner_startup_oserror_instead_of_crashing(
    with_fleet: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, sent = with_fleet[0], []

    class BrokenRunner:
        busy = False
        title = "narwhal fleet drain n1"

        def start(self, *_args: Any, **_kwargs: Any) -> None:
            raise OSError(f"spawn failed {TOKEN}")

    monkeypatch.setattr(app, "_runner", BrokenRunner())
    monkeypatch.setattr(app, "_send", sent.append)

    app._handle({"type": "act", "action": "drain", "fleet": "/runs/a", "engine": "n1"})

    assert sent[-1]["type"] == "acted"
    assert "spawn failed" in sent[-1]["error"]
    assert TOKEN not in sent[-1]["error"]


PTY_ACTIONS_76 = """
import json, os, pathlib, time
from narwhal.app import host, node
from narwhal.app.actions import Runner
from narwhal.app.fleets import Board, Source

RECORD = pathlib.Path(os.environ["ACTION_LOG"])

def fake_command(argv):
    import sys
    code = '''
import json, os, pathlib, sys
argv = sys.argv[1:]
log_path = pathlib.Path(os.environ["ACTION_LOG"])
items = json.loads(log_path.read_text()) if log_path.exists() else []
items.append(argv)
log_path.write_text(json.dumps(items))
if argv[1] == "remove":
    err = "router refused removal: floor requires 2 prefill engines"
    print(json.dumps({"status": "failed_gate", "errors": [{"message": err}]}))
    sys.exit(1)
change = {"action": argv[1], "engine": argv[2], "outcome": "ok"}
print(json.dumps({"status": "success", "data": {"changes": [change]}}))
'''
    return [sys.executable, "-c", code, *argv]

class Feed:
    about = {}
    paced = False
    def fetch(self):
        prefill = [f"n{i}" for i in range(1, 25)]
        decode = [f"n{i}" for i in range(25, 76)]
        state = {
            "pools": {"prefill": prefill, "decode": decode},
            "resident": {f"n{i}": {"prefill": 1, "decode": 0} for i in range(1, 76)},
            "draining": ["n20"],
            "ejected": ["n50"],
            "cordoned": [{"iid": "n76", "node": "gpu-9", "warm_standby": True}],
            "ha": {"role": "primary", "epoch": 3, "holder": "r0"},
            "slo": {"ttft_s": 0.5, "tpot_s": 0.05},
        }
        return state, "narwhal_served_total 100\\nnarwhal_output_tokens_total 1000\\n"
    def close(self):
        pass

run_dir = RECORD.parent / "run-a"
run_dir.mkdir(parents=True, exist_ok=True)
configured = {"engines": [{"iid": f"n{i}"} for i in range(1, 78)]}
(run_dir / "fleet.json").write_text(json.dumps(configured))

src = Source(
    "alpha",
    str(run_dir),
    "http://127.0.0.1:18000",
    ("ab" * 32,),
    "qwen-72b",
    8,
    reach=("--target", "local", "--run", str(run_dir)),
)
board = Board(lambda: [src], connect=lambda _: Feed(), interval_s=0.2, discover_s=30.0)
app = host.Host(node.find(), board)
app._runner = Runner(fake_command)
raise SystemExit(app.run())
"""


@pytest.mark.slow
@pytest.mark.timeout(30)
@needs_node
def test_pty_drives_all_nine_actions_cancelled_confirm_refusal_and_76_engine_navigation(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "actions.json"
    session = Session(PTY_ACTIONS_76, ACTION_LOG=str(log_path))

    def wait_count(expected: int) -> list[list[str]]:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            session.read()
            if log_path.is_file():
                recorded = json.loads(log_path.read_text())
                if len(recorded) >= expected:
                    return recorded
        found = log_path.read_text() if log_path.is_file() else "none"
        raise AssertionError(f"expected {expected} actions, got {found}")

    session.until(b"alpha")
    session.type(b"\r")
    session.until(b"next non-live")

    session.type(b"d")
    session.until(b"Cancel")
    session.type(b"\r")
    assert not log_path.exists()

    session.type(b"d", b"\t", b"\r")
    wait_count(1)
    session.until(b"drain n1: ok")
    session.type(b"c", b"\t", b"\r")
    wait_count(2)
    session.until(b"cordon n1: ok")
    session.type(b"r", b"\t", b"\r")
    wait_count(3)
    session.until(b"restart n1: ok")
    session.type(b"x", b"\t", b"\r")
    wait_count(4)
    session.until(b"floor requires 2 prefill engines")

    session.type(b"n")
    session.until(b"7-20 of")
    session.type(b"e", b"\t", b"\r")
    wait_count(5)
    session.until(b"readmit n20: ok")

    session.type(b"n")
    session.until(b"37-50 of")
    session.type(b"n")
    session.until(b"cordoned")
    session.type(b"o", b"\t", b"\r")
    wait_count(6)
    session.until(b"restore n76: ok")

    session.type(b"n")
    session.until(b"removed")
    session.type(b"g", b"\t", b"\r")
    wait_count(7)
    session.until(b"join n77: ok")

    session.type(b"i")
    session.until(b"removed from router membership")
    session.type(b"\x1b")
    session.until(b"64-77 of")
    session.type(b"s")
    session.until(b"(state)")

    session.type(b"R", b"\t", b"\r")
    wait_count(8)
    session.until(b"reset --target: ok")
    session.type(b"A", b"\t", b"\r")
    recorded = wait_count(9)
    session.until(b"autoscale --once: ok")

    session.type(b"q")
    assert session.finish() == 0

    invoked_actions = [cmd[1] for cmd in recorded]
    assert set(invoked_actions) == {
        "drain",
        "cordon",
        "restart",
        "remove",
        "readmit",
        "restore",
        "join",
        "reset",
        "autoscale",
    }
