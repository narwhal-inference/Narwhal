"""Tests for saved fleets and the connections that reach them."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys

import httpx
import pytest

from narwhal.app import fleets, links
from narwhal.app.fleets import Board, Tracker
from narwhal.app.links import Connection, Held, Trouble
from narwhal.fleet.names import SavedFleet

from .conftest import TOKEN, Scripted, answer

LAB = SavedFleet("local", run="runs/dev", host="user@lab")
PROD = SavedFleet("ssh", fleet="/fleets/prod.yaml", directory="/fleets")
EAST = SavedFleet("kubernetes", namespace="east")


class Clock:
    """Clock that the test moves."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        """Give the time."""
        return self.now


@pytest.fixture
def held():
    """Build a held connection, the log of its use, and its clock."""

    def build(*steps):
        log, queue, clock = [], list(steps), Clock()

        @contextlib.contextmanager
        def connect():
            log.append("open")
            step = queue.pop(0)
            if isinstance(step, Exception):
                raise step

            def read():
                found = step.pop(0)
                if isinstance(found, Exception):
                    raise found
                return found

            try:
                yield Connection(read, {"address": "http://router"})
            finally:
                log.append("close")

        return Held(connect, clock=clock), log, clock

    return build


def test_a_lost_connection_opens_again_after_a_pause(held):
    line, log, clock = held([answer(), httpx.ReadError("gone")], [answer()])

    line.fetch()
    for _ in range(3):
        with pytest.raises(Trouble, match="SSH works, but no router answers at http://router"):
            line.fetch()
    assert log == ["open", "close"]
    clock.now = links.RETRY_S
    line.fetch()
    assert log == ["open", "close", "open"]


def test_a_slow_answer_keeps_the_connection(held):
    line, log, _ = held([httpx.ReadTimeout("slow"), answer()])

    with pytest.raises(httpx.ReadTimeout):
        line.fetch()
    line.fetch()

    assert log == ["open"]


@pytest.mark.parametrize(
    ("error", "label", "shown"),
    [
        (RuntimeError("no route; inspect /tmp/x/node-1.log"), "unreachable", "no route"),
        (ValueError("bad fleet file"), "unusable", "bad fleet file"),
        (Trouble("stopped", "the fleet on lab is stopped"), "stopped", "the fleet on lab is st"),
    ],
)
def test_a_failed_connection_names_its_cause(held, error, label, shown):
    line, _, _ = held(error)

    with pytest.raises(Trouble, match=shown) as caught:
        line.fetch()

    assert caught.value.label == label
    assert "inspect" not in str(caught.value)


def test_saved_fleets_join_the_running_ones_under_their_names(source):
    local = source("dev")
    known = {"studio": SavedFleet("local", run=local.location), "lab": LAB, "prod": PROD}

    found = {one.name: one for one in fleets.every_source(lambda: [local], lambda: known)}

    assert set(found) == {"studio", "lab", "prod"}
    assert found["studio"].address == local.address
    assert (found["lab"].target, found["lab"].reach) == ("user@lab", ())
    assert found["prod"].reach == ("--fleet", "prod")
    assert found["prod"].command == "narwhal fleet watch --fleet prod"


def test_a_saved_local_fleet_that_does_not_run_is_stopped_and_not_polled(tmp_path):
    root = tmp_path / "dev"
    root.mkdir()
    (root / "instance.json").write_text(json.dumps({"router_url": "http://127.0.0.1:1"}))
    known = {"studio": SavedFleet("local", run=str(root))}
    board = Board(
        lambda: fleets.every_source(list, lambda: known),
        connect=lambda _: pytest.fail("a stopped fleet was polled"),
    )
    board.refresh()

    [shown] = board.snapshot()["fleets"]
    board.stop()

    assert (shown["name"], shown["trouble"], shown["waiting"]) == ("studio", "stopped", False)


def test_a_damaged_list_hides_no_running_fleet(source):
    def load():
        raise ValueError("cannot read the saved fleets in fleets.json")

    board = Board(
        lambda: fleets.every_source(lambda: [source("dev")], load),
        connect=lambda _: Scripted(answer(), repeat=True),
    )
    board.refresh()
    shown = board.snapshot()
    board.stop()

    assert [one["name"] for one in shown["fleets"]] == ["dev"]
    assert shown["searched"]
    assert "cannot read the saved fleets" in shown["error"]


def saved_tracker(saved, line, clock):
    """Build a `Tracker` for one saved fleet entry `far` backed by `line`."""
    [found] = fleets.every_source(list, lambda: {"far": saved})
    return Tracker(found, connect=lambda _: line, clock=clock)


def test_facts_of_the_connection_and_the_real_pace_reach_the_screen():
    clock, line = Clock(), Scripted(answer(1), answer(5), answer(9), answer(13))
    line.about = {"address": "http://router", "model": "big", "slots": 4, "secrets": (TOKEN,)}
    made = saved_tracker(PROD, line, clock)
    for clock.now in (0.0, 2.0, 4.0, 6.0):
        assert made.poll()

    shown = made.snapshot()

    assert (shown["address"], shown["model"], shown["slots"]) == ("http://router", "big", 4)
    assert (shown["target"], shown["reach"], shown["step_s"]) == ("ssh", True, 2.0)
    assert shown["figures"]["requests_per_second"]["value"] == 2.0
    line.answers.append(Trouble("router error", f"no {TOKEN}"))
    assert not made.poll()
    assert TOKEN not in json.dumps(made.snapshot())


@pytest.mark.parametrize(
    ("saved", "view", "text"),
    [
        (LAB, "logs", "on user@lab; open narwhal there"),
        (PROD, "logs", "run narwhal deploy logs --fleet far"),
        (EAST, "journal", "on the router's host"),
    ],
)
def test_logs_of_another_machine_say_where_they_are(saved, view, text):
    made = saved_tracker(saved, Scripted(answer()), Clock())

    [[(shown, _)]] = made.view(view, "")

    assert text in shown


def test_a_cluster_sets_its_own_pace(source):
    line = Scripted(answer(), answer(), answer(), OSError("gone"))
    line.paced = True
    board = Board(lambda: [source()], connect=lambda _: line, interval_s=60)
    board.refresh()
    while line.answers:
        pass
    board.stop()

    assert line.closed.wait(5)


LEAVES_A_TUNNEL = """
import sys, threading
from narwhal.app import fleets
class Slow:
    about, paced = {}, False
    def fetch(self):
        import subprocess
        child = subprocess.Popen([sys.argv[1], "60"])
        print(child.pid, flush=True)
        child.wait()
    def close(self): pass
fleets.CLOSE_S = 0.2
board = fleets.Board(lambda: [fleets.Source("a", "a", "", ())], connect=lambda _: Slow())
board.refresh()
sys.stdin.readline()
board.stop()
"""


@pytest.mark.timeout(25)
@pytest.mark.skipif(sys.platform != "linux", reason="names a process through a link")
def test_closing_ends_a_tunnel_that_is_still_opening(tmp_path):
    fake = tmp_path / "ssh"
    shutil.copy("/bin/sleep", fake)
    process = subprocess.Popen(
        [sys.executable, "-c", LEAVES_A_TUNNEL, str(fake)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    tunnel = int(process.stdout.readline())
    try:
        process.communicate("\n", timeout=15)
        with pytest.raises(ProcessLookupError):
            os.kill(tunnel, 0)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(tunnel, signal.SIGKILL)


@pytest.mark.parametrize(
    ("times", "step"),
    [([], 1.0), ([0.0, 0.01], 1.0), ([0.0, 0.1, 2.1, 4.1, 6.1], 2.0)],
    ids=["none", "first", "slow-start"],
)
def test_the_pace_ignores_a_slow_first_connection(times, step):
    assert fleets._step(times) == step
