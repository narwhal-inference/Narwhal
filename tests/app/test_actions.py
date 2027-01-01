"""Tests for the engine actions that the app runs."""

from __future__ import annotations

import argparse
import json
import sys
import threading

import pytest

from narwhal import command
from narwhal.app.actions import ACTIONS, Runner, failure

from .conftest import TOKEN

REACH = ("--target", "local", "--run", "/runs/a")


@pytest.mark.parametrize("action", ACTIONS)
def test_every_action_is_a_command_that_asks_nothing(action, capsys):
    argv = ["fleet", action, "n1", *REACH, *ACTIONS[action], "--format", "json"]

    args = command.build_parser().parse_args(argv)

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
def test_a_failure_names_its_cause(status, output, shown):
    assert failure(status, output) == shown


def run(code):
    """Start one action that the code replaces, and return its runner and its results."""
    results, done = [], threading.Event()
    runner = Runner(lambda argv: [sys.executable, "-c", code, *argv])
    runner.start("drain", "n1", REACH, lambda error: (results.append(error), done.set()))
    return runner, results, done


def test_an_action_runs_in_its_own_session_and_reports_its_result():
    code = (
        "import json, os, sys\n"
        "print(json.dumps({'errors': [{'message': f'{os.getsid(0) == os.getpid()} '"
        "+ ' '.join(sys.argv[1:])}]}))\nsys.exit(1)"
    )
    _, results, done = run(code)

    assert done.wait(10)
    assert results == [f"True fleet drain n1 {' '.join(REACH)} --yes --format json"]


def test_closing_waits_for_a_running_action(capsys):
    runner, results, _ = run("import sys; sys.stdin.read(); import time; time.sleep(0.5)")

    assert runner.busy
    runner.finish()

    assert results == [""]
    assert "Waiting for narwhal fleet drain n1 to finish" in capsys.readouterr().out


class Started:
    """Runner that records what it would start."""

    title = "narwhal fleet drain n1"

    def __init__(self, busy=False):
        self.busy, self.started = busy, []

    def start(self, action, engine, reach, done):
        """Record the action and fail it with the token."""
        self.started.append((action, engine, reach))
        done(f"refused {TOKEN}")


@pytest.mark.parametrize(
    ("action", "fleet", "engine", "busy", "error"),
    [
        ("drain", "/runs/a", "n1", False, "refused"),
        ("remove", "/runs/a", "n1", False, "cannot be changed"),
        ("drain", "/etc", "n1", False, "cannot be changed"),
        ("drain", "/runs/a", "--wave", False, "no longer in this fleet"),
        ("drain", "/runs/a", "n1", True, "is still running"),
    ],
)
def test_the_app_changes_only_known_engines_one_at_a_time(
    with_fleet, monkeypatch, action, fleet, engine, busy, error
):
    app, sent = with_fleet[0], []
    runner = Started(busy)
    monkeypatch.setattr(app, "_runner", runner)
    monkeypatch.setattr(app, "_send", sent.append)

    app._handle({"type": "act", "action": action, "fleet": fleet, "engine": engine})

    assert error in sent[-1]["error"]
    assert TOKEN not in sent[-1]["error"]
    expected = [("drain", "n1", REACH)] if error == "refused" else []
    assert runner.started == expected
