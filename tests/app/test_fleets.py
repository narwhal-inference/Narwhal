"""Tests for the fleet data that the app receives."""

from __future__ import annotations

import asyncio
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
    """Poll a `Tracker` over scripted `answers` spaced 10 seconds apart."""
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
    """Create a local run directory containing `instance.json` and `router-token`."""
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


def _dense_76_engine_tick(tick: int) -> tuple[dict[str, object], str]:
    prefill = [f"n{i}" for i in range(1, 25)]
    decode = [f"n{i}" for i in range(25, 77)]
    if tick % 15 == 0 and tick > 0:
        moved = decode.pop(0)
        prefill.append(moved)
    resident = {
        f"n{i}": {"prefill": (tick + i) % 3, "decode": (tick + i) % 7} for i in range(1, 77)
    }
    load = {f"n{i}": round(((tick + i) % 10) / 10.0, 2) for i in range(1, 77)}
    residency = {f"n{i}": [f"prefix-{j}" for j in range(16)] for i in range(1, 77)}
    flips = [
        {"iid": f"n{(k % 76) + 1}", "from": "decode", "to": "prefill", "at": float(k)}
        for k in range(max(0, tick - 20), tick)
    ]
    state: dict[str, object] = {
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
                "projected_ttft_s": 0.18,
                "candidate_projected_ttft_s": 0.18,
                "evidence_arrivals": 120,
                "evidence_required_arrivals": 50,
                "decode_capacity_safe": True,
                "role_floors_safe": True,
                "source_pressure_safe": True,
            },
        },
    }
    served = (tick + 1) * 12
    metrics = "\n".join(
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


@pytest.mark.timeout(25)
def test_ten_minutes_of_76_engine_samples_slims_older_states_and_bounds_memory(source):
    tick_iter = iter(range(600))

    class GeneratorLine:
        paced = False

        def __init__(self) -> None:
            self.about: dict[str, object] = {}

        def fetch(self):
            return _dense_76_engine_tick(next(tick_iter))

        def close(self):
            pass

    made = Tracker(
        source("big"),
        connect=lambda _: GeneratorLine(),
        clock=itertools.count().__next__,
    )
    for _ in range(100):
        assert made.poll()
    mid_window_bytes = sum(len(json.dumps(one.state)) for one in made._window)
    for _ in range(500):
        assert made.poll()
    end_window_bytes = sum(len(json.dumps(one.state)) for one in made._window)

    samples = list(made._window)
    latest_bytes = len(json.dumps(samples[-1].state))
    older_bytes = sum(len(json.dumps(one.state)) for one in samples[:-1])
    assert len(samples) == 31
    assert all(set(one.state) <= {"journal_run", "started_at"} for one in samples[:-1])
    assert "pools" in samples[-1].state
    assert older_bytes < 2048
    assert latest_bytes > 8000
    assert abs(end_window_bytes - mid_window_bytes) < 1024
    explain_rows = ["".join(part for part, _ in row) for row in made.view("explain", "")]
    assert any("prefill" in line and "decode" in line for line in explain_rows)


def test_event_timeline_records_switches_drains_ejections_takeovers_and_prunes_window(source):
    clock = [0.0]
    line = Scripted(
        answer(
            10,
            ("n1", "n2"),
            ha={"role": "primary", "epoch": 1, "holder": "r1"},
            flips=[],
        ),
        answer(
            20,
            ("n1", "n2"),
            draining=["n2"],
            ha={"role": "primary", "epoch": 1, "holder": "r1"},
            flips=[{"iid": "n2", "from": "prefill", "to": "decode", "at": 10.0}],
            control={"flips": {"to_prefill": 0, "to_decode": 1}},
        ),
        answer(
            30,
            ("n1",),
            ejected=["n9"],
            ha={"role": "primary", "epoch": 2, "holder": "r2"},
            flips=[{"iid": "n2", "from": "prefill", "to": "decode", "at": 10.0}],
            control={"flips": {"to_prefill": 0, "to_decode": 1}},
        ),
        answer(
            40,
            ("n1",),
            ha={"role": "primary", "epoch": 2, "holder": "r2"},
            flips=[],
            control={"flips": {"to_prefill": 0, "to_decode": 1}},
        ),
    )
    made = Tracker(source("prod"), connect=lambda _: line, clock=lambda: clock[0])

    clock[0] = 0.0
    assert made.poll()
    clock[0] = 10.0
    assert made.poll()
    clock[0] = 25.0
    assert made.poll()

    events = made.snapshot()["events"]
    kinds = {item["kind"] for item in events}
    assert kinds == {"role_switch", "drain", "ejection", "takeover"}
    assert all(item["fleet"] == "prod" and isinstance(item["age_s"], int) for item in events)

    clock[0] = 400.0
    assert made.poll()
    assert made.snapshot()["events"] == []


def test_configured_engines_missing_from_membership_appear_as_removed(tmp_path):
    root = run_directory(tmp_path / "dev", router_url="http://127.0.0.1:18000")
    (root / "fleet.json").write_text(
        json.dumps({"engines": [{"iid": "n1"}, {"iid": "n9"}, {"iid": "n3"}]})
    )
    [src] = fleets.local_sources([root])
    made = tracker(src, answer(10))

    snap = made.snapshot()
    by_id = {item["id"]: item["state"] for item in snap["engines"]}
    assert by_id == {"n1": "live", "n9": "live", "n3": "removed"}
    assert made.has("n3")


def test_concurrent_tracker_poll_serializes_event_loop_line_and_respects_close(source):
    entered = threading.Event()
    release = threading.Event()
    connects = 0
    fetches = 0

    class EventLoopLine:
        paced = False

        def __init__(self) -> None:
            nonlocal connects
            connects += 1
            self.about: dict[str, object] = {}
            self._loop = asyncio.new_event_loop()
            self.closed = False

        def fetch(self):
            nonlocal fetches
            fetches += 1
            if fetches == 1:
                entered.set()
            else:
                release.set()
            return self._loop.run_until_complete(self._read(fetches))

        async def _read(self, call_no: int):
            if call_no == 1:
                await asyncio.get_running_loop().run_in_executor(None, release.wait, 0.02)
            return answer(10)

        def close(self) -> None:
            self.closed = True
            self._loop.close()

    made = Tracker(source("ssh"), connect=lambda _: EventLoopLine())
    outcomes: list[bool] = []
    t1 = threading.Thread(target=lambda: outcomes.append(made.poll()))
    t2 = threading.Thread(target=lambda: (entered.wait(1.0), outcomes.append(made.poll()))[-1])
    t1.start()
    t2.start()
    t1.join(5.0)
    t2.join(5.0)

    assert outcomes == [True, True]
    assert made.snapshot()["error"] == ""
    assert connects == 1

    made.close()
    assert not made.poll()
    assert connects == 1


def test_event_timeline_records_cordoned_engine_after_transient_membership_gap(source):
    clock = [0.0]
    line = Scripted(
        answer(10, ("n1", "n3")),
        answer(20, ("n1",)),
        answer(30, ("n1",), cordoned=[{"iid": "n3"}]),
    )
    made = Tracker(source("ssh"), connect=lambda _: line, clock=lambda: clock[0])

    for tick in (0.0, 5.0, 10.0):
        clock[0] = tick
        assert made.poll()

    events = made.snapshot()["events"]
    assert events == [
        {
            "fleet": "ssh",
            "kind": "drain",
            "engine": "n3",
            "detail": "cordoned to standby",
            "age_s": 0,
        }
    ]
