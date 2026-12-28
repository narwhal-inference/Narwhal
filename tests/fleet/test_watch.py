"""Tests for the state and metrics reader of `narwhal fleet watch`."""

from __future__ import annotations

import pytest

from narwhal.fleet.routers import NoController
from narwhal.fleet.watch import Reader

from .conftest import STANDBY


def test_fetch_reads_state_and_metrics_from_the_router_that_took_over(fleet):
    fleet.holder = STANDBY

    with Reader(fleet.client()) as reader:
        state, metrics = reader.fetch("ignored")

    assert state == fleet.state
    assert metrics == ""
    assert reader.url == STANDBY


@pytest.mark.parametrize(
    ("outage", "error"),
    [
        (lambda f: setattr(f, "holder", None), NoController),
        (lambda f: setattr(f, "state", []), ValueError),
    ],
    ids=["no-holder", "state-not-an-object"],
)
def test_fetch_raises_when_no_router_gives_the_fleet_state(fleet, outage, error):
    outage(fleet)

    with Reader(fleet.client(), read_s=0.02) as reader, pytest.raises(error):
        reader.fetch("ignored")


def test_a_failed_fetch_runs_the_check_of_the_way_to_the_routers(fleet):
    fleet.down.update(fleet.urls)

    def check():
        raise ConnectionAbortedError

    with Reader(fleet.client(), check=check) as reader, pytest.raises(ConnectionAbortedError):
        reader.fetch("ignored")


def test_kubernetes_watch_reader_yields_buffered_samples_tracks_failover_and_stops(
    tmp_path, monkeypatch
):
    import json

    from narwhal.deployment.kubernetes import cli as kubernetes_cli
    from narwhal.deployment.kubernetes import fleet as kubernetes_fleet

    annotations_sent: list[dict] = []
    samples_box: list[dict] = [
        {
            "seq": 1,
            "at": 10.0,
            "router": "http://router-0:8000",
            "state": {"pools": {"prefill": ["n1"]}},
            "metrics": "narwhal_served_total 1\n",
        },
        {
            "seq": 2,
            "at": 11.0,
            "router": "http://router-1:8000",
            "state": {"pools": {"decode": ["n1"]}},
            "metrics": "narwhal_served_total 2\n",
        },
    ]
    current_nonce = ""

    class FakeWorkstation:
        def annotate(self, _kind, _name, annotations):
            nonlocal current_nonce
            req = json.loads(annotations[kubernetes_fleet.WATCH_REQUEST])
            annotations_sent.append(req)
            current_nonce = req["nonce"]
            return {}

        def get(self, _kind, _name):
            return {
                "metadata": {"name": "fleet", "uid": "11111111-1111-1111-1111-111111111111"},
                "status": {
                    "watch": [
                        {
                            "nonce": current_nonce,
                            "job": "router-check-watch",
                            "result": json.dumps(samples_box),
                        }
                    ]
                },
            }

    monkeypatch.setattr(kubernetes_cli, "connect", lambda _env, _logs: FakeWorkstation())
    session = kubernetes_cli.Session(tmp_path, {"NARWHAL_KUBERNETES_NAMESPACE": "ns"})
    now = 0.0
    session.clock = lambda: now

    def advance(seconds: float) -> None:
        nonlocal now
        now += seconds

    session.sleep = advance

    with kubernetes_cli.KubernetesWatchReader(
        session, interval_s=1.0, once=False, timeout_s=5.0, ttl_s=4.0
    ) as reader:
        assert reader.url == "http://router-0:8000"
        state1, metrics1 = reader.fetch("ignored")
        assert state1["pools"] == {"prefill": ["n1"]}
        assert "narwhal_served_total 1" in metrics1
        advance(2.5)
        state2, _ = reader.fetch("ignored")
        assert state2["pools"] == {"decode": ["n1"]}
        assert reader.url == "http://router-1:8000"
        samples_box[:] = [{"seq": 3, "at": 12.0, "error": "no router controls the fleet: 503"}]
        with pytest.raises(NoController, match="no router controls the fleet"):
            reader.fetch("ignored")

    assert len(annotations_sent) >= 3
    assert annotations_sent[0]["ttlS"] == 4.0
    assert annotations_sent[1]["ttlS"] == 4.0
    assert annotations_sent[-1]["ttlS"] == 0.0


def test_kubernetes_watch_reader_names_0_66_0_when_controller_never_answers(tmp_path, monkeypatch):
    from narwhal.deployment.kubernetes import cli as kubernetes_cli

    class UnansweredWorkstation:
        def annotate(self, _kind, _name, _annotations):
            return {}

        def get(self, _kind, _name):
            return {
                "metadata": {"name": "fleet", "uid": "11111111-1111-1111-1111-111111111111"},
                "status": {},
            }

    monkeypatch.setattr(kubernetes_cli, "connect", lambda _env, _logs: UnansweredWorkstation())
    session = kubernetes_cli.Session(tmp_path, {"NARWHAL_KUBERNETES_NAMESPACE": "ns"})
    now = 0.0
    session.clock = lambda: now

    def advance(seconds: float) -> None:
        nonlocal now
        now += seconds

    session.sleep = advance

    with (
        pytest.raises(kubernetes_cli.FleetRequestError, match=r"0\.66\.0"),
        kubernetes_cli.KubernetesWatchReader(session, interval_s=1.0, once=True, timeout_s=2.0),
    ):
        pass


def test_kubernetes_watch_reader_integrates_with_interactive_watch_controls(tmp_path, monkeypatch):
    import io
    import json

    from narwhal.deployment import host_http
    from narwhal.deployment.kubernetes import cli as kubernetes_cli
    from narwhal.deployment.kubernetes import fleet as kubernetes_fleet
    from narwhal.dev import watch as dev_watch
    from narwhal.terminal.keys import KeyStream

    compact = host_http._compact_watch_state(
        {
            "pools": {"prefill": ["n1"], "decode": ["n2"]},
            "resident": {"n1": {"prefill": 2, "decode": 0}, "n2": {"prefill": 0, "decode": 3}},
            "load": {"n1": 0.5, "n2": 0.8},
            "residency": {"n1": {"resident_blocks": {"g1": 6}}, "n2": 4},
            "served": 10,
            "slo_met": 9,
            "ha": {"role": "active", "epoch": 5, "holder": "router-0", "blocked": ""},
            "flips": [{"iid": "n1", "to": "prefill"}],
            "control": {
                "advisory": False,
                "flips": {"n1": 1},
                "last_decision": {
                    "result": "held",
                    "by": "reactive",
                    "prefill": 1,
                    "decode": 1,
                    "current_prefill": 1,
                    "current_decode": 1,
                    "reason": "decode_capacity_guard",
                    "projected_ttft_s": 0.15,
                    "candidate_projected_ttft_s": 0.10,
                    "decode_capacity_safe": False,
                    "role_floors_safe": True,
                    "source_pressure_safe": True,
                },
            },
        }
    )
    current_nonce = ""
    seq = 0

    class FakeWorkstation:
        def annotate(self, _kind, _name, annotations):
            nonlocal current_nonce
            req = json.loads(annotations[kubernetes_fleet.WATCH_REQUEST])
            current_nonce = req["nonce"]
            return {}

        def get(self, _kind, _name):
            nonlocal seq
            seq += 1
            sample = {
                "seq": seq,
                "at": 10.0 + seq,
                "router": "http://router-0:8000",
                "state": compact,
                "metrics": f"narwhal_served_total {seq * 5}\nnarwhal_slo_met_total {seq * 4}\n",
            }
            return {
                "metadata": {"name": "fleet", "uid": "11111111-1111-1111-1111-111111111111"},
                "status": {
                    "watch": [
                        {
                            "nonce": current_nonce,
                            "job": "router-check-watch",
                            "result": json.dumps([sample]),
                        }
                    ]
                },
            }

    class TTYBuffer(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(kubernetes_cli, "connect", lambda _env, _logs: FakeWorkstation())
    session = kubernetes_cli.Session(tmp_path, {"NARWHAL_KUBERNETES_NAMESPACE": "ns"})
    now = 0.0
    session.clock = lambda: now
    session.sleep = lambda s: None

    def tick() -> float:
        nonlocal now
        now += 1.0
        return now

    out = TTYBuffer()
    with kubernetes_cli.KubernetesWatchReader(
        session, interval_s=1.0, once=False, timeout_s=5.0
    ) as reader:
        shown = dev_watch.follow(
            reader.url,
            dev_watch.Context(None, reader.url, "test-model", None, interval=1.0),
            fetch=reader.fetch,
            out=out,
            clock=tick,
            sleep=lambda s: None,
            title="narwhal fleet watch",
            source=lambda: reader.url,
            keys=KeyStream(["c", "e", "w", "q"]),
        )

    rendered = out.getvalue()
    assert shown["ha"]["epoch"] == 5
    assert shown["engine_detail"]["n1"]["cached_entries"] == 6
    assert shown["controller_detail"]["last_decision"]["decode_capacity_safe"] is False
    assert "Controller & Split Scoring" in rendered
    assert "P/D" in rendered
