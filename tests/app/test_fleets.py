"""Tests for the fleet data that the app receives."""

from __future__ import annotations

import itertools
import json
import os
import threading
import time

import httpx
import pytest

from narwhal.app import fleets
from narwhal.app.fleets import Board, Tracker

from .conftest import TOKEN, Scripted, answer


def tracker(source, *answers):
    line = Scripted(*answers)
    made = Tracker(source, connect=lambda _: line, clock=itertools.count(0, 10).__next__)
    for _ in answers:
        made.poll()
    return made


def test_snapshot_reports_engines_rates_and_role_history(source):
    shown = tracker(
        source(), answer(10), answer(30, ("n1", "n10", "n2"), ejected=["n2"])
    ).snapshot()

    assert [e["id"] for e in shown["engines"]] == ["n1", "n2", "n9", "n10"]
    assert [(e["roles"], e["states"]) for e in shown["engines"]][:2] == [("PP", "LL"), (" P", " E")]
    assert shown["figures"]["requests_per_second"] == {"value": 2.0, "series": [None, 2.0]}
    assert (shown["reachable"], shown["served"]) == (True, 30)


def test_a_fleet_that_stops_answering_keeps_its_last_engines_and_names_the_cause(source):
    shown = tracker(source(), answer(), httpx.ConnectError("connection refused")).snapshot()

    assert not shown["reachable"]
    assert (shown["trouble"], shown["error"]) == ("unreachable", "connection refused")
    assert shown["silent_s"] == 20
    assert [e["roles"] for e in shown["engines"]] == ["P ", "D "]


def test_a_fleet_is_waiting_until_its_first_answer(source):
    shown = tracker(source()).snapshot()

    assert (shown["waiting"], shown["reachable"], shown["engines"]) == (True, False, [])


def test_a_router_restart_clears_rates_and_recovers(source):
    made = tracker(source(), answer(50), answer(60), answer(1), answer(21))

    assert made.snapshot()["figures"]["requests_per_second"]["series"] == [None, 1.0, None, 2.0]


NESTED = {}
for _ in range(2000):
    NESTED = {"x": NESTED}


@pytest.mark.parametrize(
    "bad",
    [
        ([], ""),
        ("text", ""),
        ({"pools": 3}, ""),
        answer(float("inf")),
        answer(float("nan")),
        ({"pools": NESTED, "flips": [1]}, ""),
        RecursionError("too deep"),
        OverflowError("cannot convert float infinity to integer"),
    ],
    ids=["list", "text", "pools", "inf", "nan", "nested", "recursion", "overflow"],
)
def test_an_unusable_answer_marks_the_fleet_and_changes_no_later_rate(source, bad):
    made = tracker(source(), answer(10), bad, answer(30))

    shown = made.snapshot()
    json.dumps(shown, allow_nan=False)
    assert shown["reachable"]
    assert shown["figures"]["requests_per_second"]["value"] == 1.0


def test_numbers_that_are_not_finite_become_unknown(source):
    shown = tracker(source(), answer(10, resident={"n1": {"handoff": float("nan")}})).snapshot()

    json.dumps(shown, allow_nan=False)
    assert shown["reachable"]
    assert shown["engines"][0]["requests"] == 0


def test_the_window_holds_no_sample_older_than_it_shows(source):
    made = tracker(source(), *[answer(n) for n in range(50)])

    assert len(made._window) == 4
    assert made.snapshot()["window_s"] == 30


def test_snapshots_hold_no_token(source):
    made = tracker(source(), answer(), httpx.ConnectError(f"token={TOKEN}"))
    echoed = tracker(source(), fleets.Trouble("router error", f"no {TOKEN} here"))

    assert TOKEN not in json.dumps([made.snapshot(), echoed.snapshot()])
    assert TOKEN not in repr(source())


@pytest.fixture
def router(monkeypatch):
    """Router behind the client of a connection, which answers with one status for each token."""

    def serve(statuses):
        asked = []

        def respond(request):
            token = request.headers["authorization"].removeprefix("Bearer ")
            asked.append((token, request.url.path))
            status = statuses[token]
            state, metrics = answer()
            body = state if request.url.path == "/narwhal/state" else None
            return (
                httpx.Response(status, json=body) if body else httpx.Response(status, text=metrics)
            )

        client = httpx.Client
        monkeypatch.setattr(
            fleets.httpx, "Client", lambda **_: client(transport=httpx.MockTransport(respond))
        )
        return asked

    return serve


@pytest.mark.parametrize(
    ("status", "trouble", "tried"),
    [
        (401, "", ["old", "new", "new", "new", "new"]),
        (403, "token refused", ["old", "old"]),
        (500, "router error", ["old", "old"]),
    ],
)
def test_the_next_token_is_tried_only_after_a_401(source, router, status, trouble, tried):
    asked = router({"old": status, "new": 200})
    made = Tracker(source(tokens=("old", "new")))
    made.poll()
    made.poll()

    assert [token for token, _ in asked] == tried
    assert made.snapshot()["trouble"] == trouble


def test_a_refused_token_is_not_called_unreachable(source, router):
    router({TOKEN: 401})
    made = Tracker(source())
    made.poll()

    shown = made.snapshot()
    assert (shown["trouble"], shown["error"]) == (
        "token refused",
        "the router refused the control token",
    )


def test_a_fleet_that_hangs_does_not_delay_the_others(source):
    release = threading.Event()

    class Slow(Scripted):
        def fetch(self):
            release.wait(4)
            return super().fetch()

    connect = lambda one: (Slow if one.name == "slow" else Scripted)(answer(), repeat=True)
    board = Board(lambda: [source("slow"), source("quick")], connect=connect, interval_s=0.01)
    board.refresh()
    try:
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            shown = {f["name"]: f["reachable"] for f in board.snapshot()["fleets"]}
            if shown["quick"]:
                break
        assert shown == {"slow": False, "quick": True}
    finally:
        release.set()
        board.stop()


def test_a_board_follows_fleets_that_start_stop_and_move(source):
    listed = [source("b"), source("a")]
    lines = {key: Scripted(answer(), repeat=True) for key in ("a1", "b1", "b2")}
    connect = lambda one: lines[one.name + one.address[-1]]
    board = Board(lambda: list(listed), connect=connect, interval_s=0.01)
    names = lambda: [f["name"] for f in board.snapshot()["fleets"]]

    assert not board.snapshot()["searched"]
    board.refresh()
    assert (names(), board.snapshot()["searched"]) == (["a", "b"], True)
    assert all(lines[key].asked.wait(5) for key in ("a1", "b1"))
    listed[:] = [source("b", port=2)]
    board.refresh()
    assert [(f["name"], f["address"]) for f in board.snapshot()["fleets"]] == [
        ("b", "http://127.0.0.1:2")
    ]
    assert all(lines[key].closed.wait(5) for key in ("a1", "b1"))
    assert lines["b2"].asked.wait(5)
    assert not lines["b2"].closed.is_set()
    board.stop()
    assert lines["b2"].closed.wait(5)


def test_a_failed_search_keeps_the_fleets_and_names_the_cause(source):
    found = iter([[source("a")], OSError("no registry"), [source("a")]])

    def discover():
        one = next(found)
        if isinstance(one, Exception):
            raise one
        return one

    board = Board(discover, connect=lambda _: Scripted(answer(), repeat=True))
    seen = []
    for _ in range(3):
        board.refresh()
        shown = board.snapshot()
        seen.append((shown["error"], len(shown["fleets"])))
    board.stop()

    assert seen == [("", 1), ("no registry", 1), ("", 1)]


def run_directory(root, **instance):
    root.mkdir(parents=True)
    (root / "instance.json").write_text(json.dumps(instance))
    (root / "router-token").write_text(TOKEN + "\n")
    return root


def test_local_sources_read_the_run_directories(tmp_path, monkeypatch):
    monkeypatch.delenv("NARWHAL_ROUTER_TOKEN", raising=False)
    roots = [
        run_directory(tmp_path / parent / "runs" / "dev", router_url="http://127.0.0.1:18000")
        for parent in ("one", "two")
    ]

    found = fleets.local_sources(roots)

    assert [(one.name, one.tokens, one.problem) for one in found] == [
        ("one/dev", (TOKEN,), ""),
        ("two/dev", (TOKEN,), ""),
    ]
    assert found[0].command == f"narwhal dev watch --run {roots[0]}"


def test_directories_with_one_name_stay_apart(tmp_path):
    roots = [
        run_directory(tmp_path / parent / "project/runs/dev", router_url="http://127.0.0.1:1")
        for parent in ("one", "two")
    ]

    assert [one.name for one in fleets.local_sources(roots)] == [str(root) for root in roots]


def test_a_fleet_of_another_python_environment_is_shown(tmp_path):
    root = run_directory(
        tmp_path / "dev", router_url="http://127.0.0.1:1", python_executable="/other/bin/python"
    )

    assert [(one.address, one.problem) for one in fleets.local_sources([root])] == [
        ("http://127.0.0.1:1", "")
    ]


def test_a_broken_run_directory_is_listed_with_its_cause_and_hides_no_other(tmp_path):
    broken = run_directory(tmp_path / "broken")
    (broken / "template.json").write_text('{"model": "text"}')
    good = run_directory(tmp_path / "good", router_url="http://127.0.0.1:1")

    board = Board(
        lambda: fleets.local_sources([broken, good]),
        connect=lambda _: Scripted(answer(), repeat=True),
    )
    board.refresh()
    shown = {one["name"]: one for one in board.snapshot()["fleets"]}
    board.stop()

    assert shown["broken"]["trouble"] == "unreadable"
    assert shown["broken"]["error"]
    assert not shown["good"]["trouble"]


def test_looking_for_fleets_deletes_no_record(tmp_path, monkeypatch):
    records = tmp_path / "records"
    records.mkdir()
    (records / "fleet-gone").write_text(str(tmp_path / "gone"))
    monkeypatch.setattr(
        fleets.lifecycle.host_process, "_records", lambda: os.open(records, os.O_RDONLY)
    )

    assert fleets.local_sources() == []
    assert (records / "fleet-gone").exists()
