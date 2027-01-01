"""Tests for the fleet data that the app receives."""

from __future__ import annotations

import itertools
import json
import threading
import time

import httpx
import pytest

from narwhal.app import fleets
from narwhal.app.fleets import Board, Tracker

from .conftest import TOKEN, answer


def tracker(source, *answers):
    queue = iter(answers)

    def fetch(_source):
        found = next(queue)
        if isinstance(found, Exception):
            raise found
        return found

    made = Tracker(source, fetch=fetch, clock=itertools.count(0, 10).__next__)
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

    assert (shown["reachable"], shown["error"]) == (False, "connection refused")
    assert shown["silent_s"] == 20
    assert [e["roles"] for e in shown["engines"]] == ["P ", "D "]


def test_a_fleet_is_waiting_until_its_first_answer(source):
    shown = tracker(source()).snapshot()

    assert (shown["waiting"], shown["reachable"], shown["engines"]) == (True, False, [])


def test_a_router_restart_clears_rates_and_recovers(source):
    made = tracker(source(), answer(50), answer(60), answer(1), answer(21))

    assert made.snapshot()["figures"]["requests_per_second"]["series"] == [None, 1.0, None, 2.0]


def test_a_malformed_state_marks_only_that_fleet(source):
    shown = tracker(source(), ([], "")).snapshot()

    assert not shown["reachable"]
    assert shown["error"]


def test_snapshots_hold_no_token(source):
    made = tracker(source(), answer(), httpx.ConnectError(f"token={TOKEN}"))

    assert TOKEN not in json.dumps(made.snapshot())


@pytest.mark.parametrize("status", [401, 500])
def test_the_next_token_is_tried_only_after_a_401(source, monkeypatch, status):
    tried = []

    def http_fetch(url, token):
        tried.append(token)
        if token == "old":
            request = httpx.Request("GET", url)
            raise httpx.HTTPStatusError("no", request=request, response=httpx.Response(status))
        return answer()

    monkeypatch.setattr(fleets.watch, "http_fetch", http_fetch)
    made = Tracker(source(tokens=("old", "new")))
    made.poll()

    assert tried == (["old", "new"] if status == 401 else ["old"])
    assert made.snapshot()["reachable"] == (status == 401)


def test_a_fleet_that_hangs_does_not_delay_the_others(source):
    release = threading.Event()

    def fetch(one):
        if one.name == "slow":
            release.wait(4)
        return answer()

    board = Board(lambda: [source("slow"), source("quick")], fetch=fetch, interval_s=0.01)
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
    board = Board(lambda: list(listed), fetch=lambda _: answer(), interval_s=10)
    names = lambda: [f["name"] for f in board.snapshot()["fleets"]]

    assert not board.snapshot()["searched"]
    board.refresh()
    assert (names(), board.snapshot()["searched"]) == (["a", "b"], True)
    listed[:] = [source("b", port=2)]
    board.refresh()
    assert [(f["name"], f["address"]) for f in board.snapshot()["fleets"]] == [
        ("b", "http://127.0.0.1:2")
    ]
    board.stop()


def test_local_sources_read_the_run_directories(tmp_path, monkeypatch):
    monkeypatch.delenv("NARWHAL_ROUTER_TOKEN", raising=False)
    for parent in ("one", "two"):
        root = tmp_path / parent / "runs" / "dev"
        root.mkdir(parents=True)
        (root / "instance.json").write_text("{}")
        (root / "router-token").write_text(TOKEN + "\n")
    config = {"router_url": "http://127.0.0.1:18000"}
    monkeypatch.setattr(fleets.lifecycle, "instance", lambda root: config)
    roots = [tmp_path / "one/runs/dev", tmp_path / "two/runs/dev"]

    found = fleets.local_sources(roots)

    assert [(one.name, one.tokens) for one in found] == [
        ("one/dev", (TOKEN,)),
        ("two/dev", (TOKEN,)),
    ]


def test_a_broken_run_directory_hides_no_other_fleet(tmp_path, monkeypatch):
    def instance(root):
        if root.name == "broken":
            raise ValueError("no instance")
        return {"router_url": "http://127.0.0.1:18000"}

    monkeypatch.setattr(fleets.lifecycle, "instance", instance)

    found = fleets.local_sources([tmp_path / "broken", tmp_path / "good"])

    assert [one.name for one in found] == ["good"]
