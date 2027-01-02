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
    from types import SimpleNamespace

    from narwhal.app.fleets import Source, Tracker
    from narwhal.deployment import host_http
    from narwhal.deployment.kubernetes import cli as kubernetes_cli
    from narwhal.deployment.kubernetes import fleet as kubernetes_fleet
    from narwhal.dev import watch as dev_watch

    full_state = {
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
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/ready":
                body = b'{"ready": true, "controls_fleet": true}'
            elif self.path == "/narwhal/state":
                body = json.dumps(full_state).encode()
            else:
                body = b"narwhal_served_total 5\nnarwhal_slo_met_total 4\n"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", "a" * 64)
    watch_buf = io.StringIO()
    monkeypatch.setattr("sys.stdout", watch_buf)
    try:
        assert (
            host_http.main(
                [
                    "watch",
                    "--interval",
                    "0.01",
                    "--duration",
                    "1",
                    "--samples",
                    "1",
                    f"http://127.0.0.1:{server.server_port}",
                ]
            )
            == 0
        )
    finally:
        server.shutdown()
        server.server_close()
    [watch_line] = [
        ln for ln in watch_buf.getvalue().splitlines() if ln.startswith(host_http.WATCH)
    ]
    compact = json.loads(watch_line[len(host_http.WATCH) :])["state"]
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
    ctx = dev_watch.Context(None, "http://router-0:8000", "test-model", None, interval=1.0)
    with kubernetes_cli.KubernetesWatchReader(
        session, interval_s=1.0, once=False, timeout_s=5.0
    ) as reader:
        ctx = dev_watch.Context(None, reader.url, "test-model", None, interval=1.0)
        shown = dev_watch.follow(
            reader.url,
            ctx,
            once=True,
            fetch=reader.fetch,
            out=out,
            clock=tick,
            sleep=lambda s: None,
            title="narwhal fleet watch",
            source=lambda: reader.url,
        )
        dev_watch.print_once(shown, ctx, "narwhal fleet watch", file=out)
        source = Source(
            name="k8s-fleet",
            target="kubernetes",
            location="k8s:ns/fleet",
            address=reader.url,
            tokens=(),
            model="test-model",
            slo=(None, None),
        )
        line = SimpleNamespace(
            fetch=lambda: reader.fetch(reader.url),
            close=lambda: None,
            about={},
            paced=True,
        )
        tracker = Tracker(source, connect=lambda _s: line, clock=tick)
        assert tracker.poll() is True
        snap = tracker.snapshot()
        explain_rows = tracker.view("explain", "")
        detail_rows = tracker.view("details", "n1")

    rendered = out.getvalue()
    assert shown["ha"]["epoch"] == 5
    assert shown["engine_detail"]["n1"]["cached_entries"] == 6
    assert shown["controller_detail"]["last_decision"]["decode_capacity_safe"] is False
    assert snap["lease"] == {"role": "active", "epoch": 5}
    explain_text = "\n".join("".join(seg for seg, _ in row) for row in explain_rows)
    detail_text = "\n".join("".join(seg for seg, _ in row) for row in detail_rows)
    assert "decode_capacity_guard" in explain_text
    assert "n1" in detail_text
    assert "test-model" in rendered


def test_kubernetes_watch_reader_resets_seq_on_new_job_and_uses_sample_timestamps(
    tmp_path, monkeypatch
):
    import json

    from narwhal.deployment.kubernetes import cli as kubernetes_cli
    from narwhal.deployment.kubernetes import fleet as kubernetes_fleet
    from narwhal.dev import watch as dev_watch

    compact = {
        "pools": {"prefill": ["n1"], "decode": ["n2"]},
        "resident": {"n1": {"prefill": 1, "decode": 0}, "n2": {"prefill": 0, "decode": 1}},
        "load": {"n1": 0.2, "n2": 0.4},
        "residency": {"n1": 1, "n2": 1},
        "served": 10,
        "slo_met": 10,
    }
    current_nonce = ""
    batch1 = (
        "router-check-watch-1",
        [
            {
                "seq": 3,
                "at": 100.0,
                "router": "http://router-0:8000",
                "state": compact,
                "metrics": "narwhal_served_total 10\nnarwhal_slo_met_total 10\n",
            }
        ],
    )
    batch2 = (
        "router-check-watch-2",
        [
            {
                "seq": 1,
                "at": 140.0,
                "router": "http://router-0:8000",
                "state": compact,
                "metrics": "narwhal_served_total 20\nnarwhal_slo_met_total 20\n",
            },
            {
                "seq": 2,
                "at": 144.0,
                "router": "http://router-0:8000",
                "state": compact,
                "metrics": "narwhal_served_total 40\nnarwhal_slo_met_total 40\n",
            },
        ],
    )
    batches = [batch1, batch1, batch2]
    call_idx = 0

    class FakeWorkstation:
        def annotate(self, _kind, _name, annotations):
            nonlocal current_nonce
            req = json.loads(annotations[kubernetes_fleet.WATCH_REQUEST])
            current_nonce = req["nonce"]
            return {}

        def get(self, _kind, _name):
            nonlocal call_idx
            job_name, samples = batches[min(call_idx, len(batches) - 1)]
            call_idx += 1
            return {
                "metadata": {"name": "fleet", "uid": "11111111-1111-1111-1111-111111111111"},
                "status": {
                    "watch": [
                        {
                            "nonce": current_nonce,
                            "job": job_name,
                            "result": json.dumps(samples),
                        }
                    ]
                },
            }

    monkeypatch.setattr(kubernetes_cli, "connect", lambda _env, _logs: FakeWorkstation())
    session = kubernetes_cli.Session(tmp_path, {"NARWHAL_KUBERNETES_NAMESPACE": "ns"})
    now = 0.0
    session.clock = lambda: now
    session.sleep = lambda _s: None

    with kubernetes_cli.KubernetesWatchReader(
        session, interval_s=1.0, once=False, timeout_s=2.0
    ) as reader:
        _ = reader.fetch(reader.url)
        assert reader.sample_clock() == 100.0
        shown = dev_watch.follow(
            reader.url,
            dev_watch.Context(None, reader.url, "test-model", None, interval=1.0),
            once=True,
            fetch=reader.fetch,
            clock=reader.sample_clock,
            sleep=lambda _s: None,
            title="narwhal fleet watch",
            source=lambda: reader.url,
        )

    assert shown["window_s"] == pytest.approx(4.0)
    assert shown["requests_per_second"] == pytest.approx(5.0)


def test_fleet_watch_reader_supports_slo_sparklines_scrolling_filter_help_and_no_color(
    fleet, monkeypatch
):
    import io
    import re
    from types import SimpleNamespace

    from narwhal.app.fleets import Source, Tracker
    from narwhal.dev import watch as dev_watch

    prefill_ids = [f"fleet-eng-{idx:02d}" for idx in range(1, 17)]
    decode_ids = [f"fleet-eng-{idx:02d}" for idx in range(17, 33)]
    fleet.state = {
        "pools": {"prefill": prefill_ids, "decode": decode_ids},
        "resident": {iid: {"prefill": 1, "decode": 0} for iid in prefill_ids}
        | {iid: {"prefill": 0, "decode": 2} for iid in decode_ids},
        "slo": {"ttft_s": 0.40, "tpot_s": 0.04},
        "flips": [
            {"iid": f"fleet-eng-{idx:02d}", "to": "decode" if idx % 2 else "prefill"}
            for idx in range(1, 8)
        ],
        "served": 40,
        "slo_met": 36,
    }

    class TTYOut(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("COLUMNS", "80")
    monkeypatch.setenv("LINES", "24")
    monkeypatch.setenv("NO_COLOR", "1")

    step = 0

    def tick() -> float:
        nonlocal step
        step += 1
        return float(step)

    out = TTYOut()
    with Reader(fleet.client()) as reader:
        ctx = dev_watch.Context(None, reader.url, "fleet-model", None, interval=1.0)
        shown = dev_watch.follow(
            reader.url,
            ctx,
            once=True,
            fetch=reader.fetch,
            out=out,
            clock=tick,
            sleep=lambda _s: None,
            title="narwhal fleet watch",
            source=lambda: reader.url,
        )
        dev_watch.print_once(shown, ctx, "narwhal fleet watch", file=out)
        source = Source(
            name="prod-fleet",
            target="ssh",
            location="ssh:prod",
            address=reader.url,
            tokens=(),
            model="fleet-model",
            slo=(0.40, 0.04),
        )
        line = SimpleNamespace(
            fetch=lambda: reader.fetch(reader.url),
            close=lambda: None,
            about={},
            paced=False,
        )
        tracker = Tracker(source, connect=lambda _s: line, clock=tick)
        assert tracker.poll() is True
        snap = tracker.snapshot()

    rendered = out.getvalue()
    assert not re.search(r"\x1b\[[0-9;]*m", rendered)
    assert shown["slo"] == {"ttft_s": 0.40, "tpot_s": 0.04}
    assert "[16 prefill][16 decode]" in rendered
    assert len(snap["engines"]) == 32
    assert snap["engines"][-1]["id"] == "fleet-eng-32"
    assert snap["slo"] == {"ttft_s": 0.40, "tpot_s": 0.04}
    assert len(snap["recent"]) >= 1


def test_watch_renders_cordoned_warm_standby_and_autoscaling_themed_and_no_color(tmp_path):
    import io
    import re

    from rich.console import Console

    from narwhal.dev import watch as dev_watch
    from narwhal.fleet import autoscaling as fleet_autoscaling
    from narwhal.fleet import warm_standby as fleet_warm_standby
    from narwhal.fleet.watch import enrich_state_with_run_stores
    from narwhal.terminal.console import DARK_THEME, NO_COLOR_THEME

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    fleet_warm_standby.CordonStore(run_dir).record(
        fleet_warm_standby.CordonedEngine(
            iid="n3",
            role="engine-3",
            node="host-c",
            cordoned_at="2026-04-01T12:00:00Z",
            model_tree_sha256="a" * 64,
            warm_standby_path="/mnt/narwhal-warm-standby",
        )
    )
    auto_store = fleet_autoscaling.AutoscalingStore(run_dir)
    auto_store.save(
        fleet_autoscaling.AutoscalingState(
            scale_down_since=100.0,
            in_flight=fleet_autoscaling.InFlightScale(
                direction="scale_in",
                engine="n2",
                role="engine-2",
                mode="warmStandby",
                started_generation=4,
                started_holder="router-0",
                phase="draining",
            ),
            last_holder="router-0",
        )
    )
    base_state = {
        "pools": {"prefill": ["n1"], "decode": ["n2"]},
        "resident": {"n1": {"prefill": 2, "decode": 0}, "n2": {"prefill": 0, "decode": 1}},
        "ha": {"role": "primary", "epoch": 4, "holder": "router-0", "blocked": False},
        "autoscaling": {
            "enabled": True,
            "advisory": False,
            "min_engines": 2,
            "max_engines": 6,
            "active_total": 2,
            "desired_total": 3,
            "scale_down_stabilization_s": 120.0,
        },
    }
    enriched = enrich_state_with_run_stores(base_state, run_dir, now=150.0)
    shown = dev_watch.view(None, dev_watch.parse(150.0, enriched, "narwhal_served_total 5\n"))

    assert any(e["iid"] == "n3" and e["state"] == "cordoned" for e in shown["engines"])
    assert shown["autoscaling"]["lease_holder"] == "router-0"
    assert shown["autoscaling"]["stabilization_remaining_s"] == 70.0
    assert shown["autoscaling"]["transition"]["engine"] == "n2"

    plain = dev_watch.render(shown, "http://127.0.0.1:8000", "narwhal fleet watch")
    assert "1 cordoned" in plain
    assert "cordoned (warm-standby)" in plain
    assert "autoscaling" in plain
    assert "active 2/3 desired (2..6)" in plain
    assert "scale_in n2 (draining)" in plain
    assert "stabilizing 70s" in plain
    assert "lease router-0" in plain

    cells_ascii = dev_watch.history_cells(["standby"], states=["cordoned"], no_color=True)
    assert cells_ascii == [("~", "")]
    cells_color = dev_watch.history_cells(["standby"], states=["cordoned"], no_color=False)
    assert cells_color[0][0] == "░"

    ctx = dev_watch.Context(run_dir, "http://127.0.0.1:8000", "demo-model", None, interval=1.0)
    buf_dark = io.StringIO()
    con_dark = Console(file=buf_dark, width=100, height=28, force_terminal=True, color_system="256")
    con_dark.print(dev_watch.panel(shown, ctx, [], theme=DARK_THEME, no_color=False, max_height=28))
    dark_out = buf_dark.getvalue()
    assert "1 cordoned" in dark_out
    assert "AUTOSCALE ON" in dark_out
    assert "2..6" in dark_out
    assert "lease router-0" in dark_out

    buf_nc = io.StringIO()
    con_nc = Console(
        file=buf_nc, width=80, height=24, force_terminal=False, no_color=True, color_system=None
    )
    con_nc.print(
        dev_watch.panel(shown, ctx, [], theme=NO_COLOR_THEME, no_color=True, max_height=24)
    )
    nc_out = buf_nc.getvalue()
    assert not re.search(r"\x1b\[[0-9;]*m", nc_out)
    assert "[~1 cordoned]" in nc_out
    assert "[~standby]" in nc_out
    assert "[~cordoned]" in nc_out
    assert "[AUTOSCALE ON]" in nc_out
    assert len(nc_out.rstrip("\n").splitlines()) <= 24


def test_enrich_state_handles_cold_cordon_expired_stabilization_and_live_precedence(tmp_path):
    from narwhal.dev import watch as dev_watch
    from narwhal.fleet import autoscaling as fleet_autoscaling
    from narwhal.fleet import warm_standby as fleet_warm_standby
    from narwhal.fleet.watch import enrich_state_with_run_stores

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    store = fleet_warm_standby.CordonStore(run_dir)
    store.record(
        fleet_warm_standby.CordonedEngine(
            iid="n3",
            role="engine-3",
            node="host-c",
            cordoned_at="2026-04-01T12:00:00Z",
            model_tree_sha256="a" * 64,
            warm_standby_path="",
        )
    )
    store.record(
        fleet_warm_standby.CordonedEngine(
            iid="n1",
            role="engine-1",
            node="host-a",
            cordoned_at="2026-04-01T11:00:00Z",
            model_tree_sha256="a" * 64,
            warm_standby_path="/mnt/ws",
        )
    )
    fleet_autoscaling.AutoscalingStore(run_dir).save(
        fleet_autoscaling.AutoscalingState(scale_down_since=100.0, in_flight=None, last_holder="r0")
    )

    base_state = {
        "pools": {"prefill": ["n1"], "decode": ["n2"]},
        "resident": {"n1": {"prefill": 1, "decode": 0}, "n2": {"prefill": 0, "decode": 1}},
    }
    enriched = enrich_state_with_run_stores(base_state, run_dir, now=500.0)
    assert "autoscaling" not in enriched
    assert [row["iid"] for row in enriched["cordoned"]] == ["n3"]
    assert enriched["cordoned"][0]["warm_standby"] is False

    conflicting_state = {
        **base_state,
        "cordoned": [
            {"iid": "n1", "node": "host-a", "warm_standby": True},
            {"iid": "n3", "node": "host-c", "warm_standby": False},
        ],
    }
    shown = dev_watch.view(
        None, dev_watch.parse(500.0, conflicting_state, "narwhal_served_total 5\n")
    )
    by_id = {row["iid"]: row for row in shown["engines"]}
    assert by_id["n1"]["state"] == "live"
    assert by_id["n1"]["role"] == "prefill"
    assert by_id["n3"]["state"] == "cordoned"
    assert by_id["n3"]["warm_standby"] is False
    assert [row["iid"] for row in shown["cordoned"]] == ["n3"]
