"""Tests for what the Explain, Logs and Journal tabs show."""

from __future__ import annotations

import json

import pytest

from narwhal.app import fleets, views

from .conftest import TOKEN, Scripted, answer


def text(rows):
    """Plain strings joined from styled `(text, token)` row segments."""
    return ["".join(part for part, _ in row) for row in rows]


@pytest.fixture
def run(tmp_path):
    """Local run directory populated with redacted logs and a two-row request journal."""
    root = tmp_path / "dev"
    inner = root / "run-1"
    inner.mkdir(parents=True)
    (root / "router-token").write_text(TOKEN)
    (root / "lifecycle.json").write_text(json.dumps({"run": str(inner)}))
    (inner / "router.log").write_text(f"INFO started with {TOKEN}\n")
    (inner / "n1.log").write_text("INFO ready\nERROR engine loop blocked\n")
    (inner / "n10.log").write_text("INFO other engine\n")
    requests = [
        {"rid": "aaaaaaaa11", "terminal": "completed", "prefill_iid": "n1", "decode_iid": "n9"},
        {"rid": "bbbbbbbb22", "terminal": "failed", "prefill_iid": "n2", "decode_iid": "n9"},
    ]
    (inner / "journal.jsonl").write_text(
        "".join(json.dumps({"kind": "request", "ttft_s": 0.1, **one}) + "\n" for one in requests)
    )
    return root


def test_logs_show_every_file_without_the_token(run):
    shown = text(views.logs(run, ""))

    assert len(shown) == 4
    assert TOKEN not in "".join(shown)


def test_logs_of_one_engine_hold_no_other_engine(run):
    rows = views.logs(run, "n1")

    assert [row[-1] for row in rows] == [("INFO ready", ""), ("ERROR engine loop blocked", "bad")]
    assert text(views.logs(run, "n2")) == ["no log lines for n2"]


def test_the_journal_lists_requests_of_the_chosen_engine(run):
    every, one = views.journal(run, ""), views.journal(run, "n1")

    assert [line.split()[:4] for line in text(every)[1:]] == [
        ["aaaaaaaa", "completed", "n1", "n9"],
        ["bbbbbbbb", "failed", "n2", "n9"],
    ]
    assert len(one) == 2
    assert text(views.journal(run, "n3")) == ["no requests yet"]


def test_a_fleet_without_a_journal_says_so(tmp_path):
    assert text(views.journal(tmp_path, "")) == ["this fleet has no request journal"]


DECISION = {
    "result": "held",
    "reason": "cooldown",
    "prefill": 2,
    "decode": 1,
    "current_prefill": 1,
    "current_decode": 2,
    "projected_ttft_s": 0.4,
    "candidate_projected_ttft_s": 0.2,
    "evidence_arrivals": 12,
    "evidence_required_arrivals": 20,
    "role_floors_safe": True,
    "source_pressure_safe": False,
}


def test_explain_gives_the_decision_its_evidence_and_its_checks():
    state, _ = answer(control={"last_decision": DECISION})
    shown = {
        line[: views.LABEL].strip(): line[views.LABEL :]
        for line in text(views.explain(state, "http://router"))
    }

    assert shown["change considered"] == "1P:2D to 2P:1D"
    assert shown["projected time to first token"] == "400 ms, 200 ms after"
    assert shown["requests seen"] == "12 of 20 needed"
    assert (shown["role floors"], shown["source pressure"]) == ("pass", "blocked")


def test_explain_leaves_out_what_the_router_does_not_report():
    state, _ = answer(control={"last_decision": {"result": "held", "prefill": 1, "decode": 1}})
    shown = text(views.explain(state, "http://router"))

    assert not [line for line in shown if "-" in line.replace("last decision", "")]
    assert "evidence" not in shown
    assert "None" not in "".join(shown)
    none = text(views.explain(answer()[0], "http://router"))
    assert none[-1] == "the controller has made no decision yet"


def test_details_describes_live_cordoned_removed_engines_and_routers():
    state, _ = answer(
        resident={"n1": {"prefill": 3, "decode": 1}},
        load={"n1": 0.75},
        residency={"n1": ["a", "b"]},
        cordoned=[{"iid": "n4", "node": "gpu-2", "warm_standby": True, "gpu_footprint_mib": 128}],
        ha={"role": "primary", "epoch": 7},
        slo={"ttft_s": 0.5, "tpot_s": 0.04},
    )
    eng_lines = "\n".join(text(views.details(state, "ssh", "http://router:8000", "n1")))
    assert "engine n1" in eng_lines
    assert "prefill" in eng_lines
    assert "0.75" in eng_lines
    assert "2" in eng_lines

    cordon_lines = "\n".join(text(views.details(state, "ssh", "http://router:8000", "n4")))
    assert "cordoned" in cordon_lines
    assert "gpu-2" in cordon_lines
    assert "128 MiB" in cordon_lines

    removed_lines = "\n".join(text(views.details(state, "local", "http://router:8000", "n99")))
    assert "removed from router membership" in removed_lines

    router_lines = "\n".join(text(views.details(state, "ssh", "http://router:8000", "router")))
    assert "router (router)" in router_lines
    assert "http://router:8000" in router_lines
    assert "7" in router_lines


def test_a_tab_that_cannot_be_read_names_the_cause_and_no_token(source, monkeypatch):
    def broken(*_):
        raise OSError(f"cannot read {TOKEN}")

    monkeypatch.setitem(views.FILES, "logs", broken)
    made = fleets.Tracker(source(), connect=lambda _: Scripted(answer()))

    assert made.view("explain", "") == [[("the fleet has not answered yet", "muted")]]
    made.poll()
    assert text(made.view("explain", ""))[1].endswith("1 prefill, 1 decode")
    [[(shown, token)]] = made.view("logs", "")
    assert shown.startswith("cannot read")
    assert token == "bad"
    assert TOKEN not in shown
