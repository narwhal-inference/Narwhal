"""Tests for the HTTP checks run on a host."""

from __future__ import annotations

import json
import threading
import time

import pytest
from prometheus_client.samples import Sample

from narwhal.deployment import host_http, remote
from narwhal.fleet import actions
from narwhal.observability.metrics import families
from narwhal.runtime import witness

from .conftest import Answer

BASE = "http://10.0.0.1:8000"
OTHER = "http://10.0.0.2:8000"
TOKEN = "ab" * 32


class Clock:
    """Fake clock, advanced by sleeping."""

    def __init__(self) -> None:
        self.now = 0.0

    def sleep(self, seconds: float) -> None:
        """Move the clock forward."""
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """Fake clock behind time.monotonic and time.sleep."""
    found = Clock()
    monkeypatch.setattr(time, "monotonic", lambda: found.now)
    monkeypatch.setattr(time, "sleep", found.sleep)
    return found


def test_status_prints_the_answer_or_zero_when_nothing_answers(web, capsys):
    web.add(f"{BASE}/ready", Answer(503))

    host_http.status(f"{BASE}/ready")
    host_http.status(f"{OTHER}/ready")

    assert capsys.readouterr().out.split() == ["503", "0"]


def test_wait_returns_once_the_route_answers_200(web, clock):
    answers = iter([Answer(503), Answer(200)])
    web.add(f"{BASE}/health", lambda url, headers: next(answers))

    assert host_http.wait(f"{BASE}/health", 5) == 0


def test_wait_fails_naming_the_route_after_the_deadline(web, clock, capsys):
    assert host_http.wait(f"{BASE}/health", 3) == 1
    assert f"{BASE}/health did not answer HTTP 200 within 3 seconds" in capsys.readouterr().err


def authorization(web, url: str) -> str | None:
    """Authorization header of the last request to a URL."""
    [*_, sent] = [headers for found, headers in web.requests if found == url]
    return {name.lower(): value for name, value in sent.items()}.get("authorization")


def ready(controls: bool) -> Answer:
    """Response of /ready from a router that controls the fleet or does not."""
    return Answer(503, json.dumps({"status": "not_ready", "controls_fleet": controls}).encode())


@pytest.mark.parametrize(
    ("answers", "status", "out", "err"),
    [
        pytest.param({BASE: False, OTHER: True}, 0, OTHER, "", id="one"),
        pytest.param({BASE: True, OTHER: True}, 1, "", "all report controls_fleet", id="two"),
        pytest.param({BASE: False}, 1, "", f"{OTHER} answered nothing", id="none"),
    ],
)
def test_control_finds_the_one_router_that_controls_the_fleet(
    web, clock, capsys, answers, status, out, err
):
    for base, controls in answers.items():
        web.add(base + "/ready", ready(controls))

    assert host_http.control(2, [BASE, OTHER]) == status

    found = capsys.readouterr()
    assert found.out.strip() == out
    assert err in found.err
    assert all(authorization(web, url) is None for url, _ in web.requests)


@pytest.mark.parametrize(
    ("answer", "out"),
    [(ready(True), "true"), (ready(False), "false"), (Answer(200, b"[]"), "false")],
    ids=["controls", "standby", "not-json-object"],
)
def test_controls_reads_controls_fleet_from_ready(web, capsys, answer, out):
    web.add(f"{BASE}/ready", answer)

    assert host_http.main(["controls", BASE]) == 0
    assert capsys.readouterr().out.strip() == out


def test_responses_keeps_each_answer_and_names_the_routes_that_failed(web, monkeypatch, capsys):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    for name, path in host_http.ROUTES:
        web.add(BASE + path, Answer(200, name.encode()))
    web.add(f"{BASE}/narwhal/state", Answer(503, b"standby"))
    web.add(f"{BASE}/v1/completions", Answer(200, b"{}"))

    status = host_http.responses(BASE, '{"prompt": "hi"}')

    out, err = capsys.readouterr()
    assert status == 1
    assert remote.files(out)["state.json"] == b"standby"
    assert remote.files(out)["completion.json"] == b"{}"
    assert "/narwhal/state answered HTTP 503" in err
    assert authorization(web, f"{BASE}/metrics") == f"Bearer {TOKEN}"


def test_responses_of_a_load_balancer_keep_the_serving_routes(web, capsys):
    web.add(f"{BASE}/health", b"{}")
    web.add(f"{BASE}/ready", b"{}")

    assert host_http.responses(BASE, None, serving=True) == 0
    assert set(remote.files(capsys.readouterr().out)) == {"health.json", "ready.json"}


def scrape(count: float, ttft: float, upstream: float, waits: float) -> list[Sample]:
    """Metric samples of the TTFT, prefill upstream and queue wait counters of a router."""
    return families.samples(
        f"narwhal_ttft_seconds_count {count}\n"
        f"narwhal_ttft_seconds_sum {ttft}\n"
        f'narwhal_upstream_seconds_total{{phase="prefill"}} {upstream}\n'
        f'narwhal_queue_wait_seconds_sum{{stage="admission"}} {waits}\n'
        f'narwhal_queue_wait_seconds_sum{{stage="prefill"}} {waits}\n'
    )


def test_overhead_terms_give_the_router_time_per_first_token():
    terms = host_http.overhead_terms(scrape(10, 5, 3, 0.5), scrape(14, 7, 4, 0.7))

    assert terms["requests"] == 4
    assert terms["overhead_seconds"] == pytest.approx((2 - 1 - 0.4) / 4)


def test_overhead_terms_refuse_counters_that_went_back():
    with pytest.raises(host_http.CounterReset, match="requests"):
        host_http.overhead_terms(scrape(10, 5, 3, 0.5), scrape(2, 6, 4, 0.6))


class Router:
    """Fake router that counts completions in its TTFT metrics."""

    def __init__(self, ttft: float, status: int = 200, counts: bool = True) -> None:
        self.ttft, self.status, self.counts = ttft, status, counts
        self.requests = 0
        self.lock = threading.Lock()

    def complete(self, url: str, headers: dict) -> Answer:
        """Count a completion and answer it."""
        with self.lock:
            self.requests += self.counts
        return Answer(self.status, b"{}")

    def metrics(self, url: str, headers: dict) -> Answer:
        """Answer the TTFT count and sum of the completions so far."""
        n = self.requests
        text = f"narwhal_ttft_seconds_count {n}\nnarwhal_ttft_seconds_sum {n * self.ttft}\n"
        return Answer(200, text.encode())


@pytest.mark.parametrize(
    ("router", "limit", "problem"),
    [
        pytest.param(Router(0.05), 0.1, None, id="within"),
        pytest.param(Router(0.05), 0.01, "exceeds NARWHAL_ROUTER_OVERHEAD_S", id="over"),
        pytest.param(
            Router(0.05, status=500), 0.1, "4 of 4 measurement requests failed", id="failed"
        ),
        pytest.param(Router(0.05, counts=False), 0.1, "counters reset in 3", id="uncounted"),
    ],
)
def test_overhead_reports_the_median_window_against_the_limit(
    web, monkeypatch, capsys, router, limit, problem
):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    web.add(f"{BASE}/v1/completions", router.complete)
    web.add(f"{BASE}/metrics", router.metrics)

    status = host_http.overhead(BASE, "{}", 4, 2, limit, rounds=3, warmup=1)

    result = json.loads(remote.files(capsys.readouterr().out)["overhead.json"])
    assert status == 0
    assert authorization(web, f"{BASE}/metrics") == f"Bearer {TOKEN}"
    assert result["problem"] == problem or problem in result["problem"]
    if problem is None:
        assert result["overhead_seconds"] == pytest.approx(0.05)
        assert len(result["rounds"]) == 3


def test_readmit_waits_while_the_router_recovers_the_whole_fleet(monkeypatch, capsys):
    wave = {"wave_id": "wave-1", "state": "blocked", "restart_required": False}
    back = {"state": "active", "accepts_new": True}
    answers = iter(
        [
            {"wave": {"active": True, "id": "wave-1"}, "engines": {"p0": wave, "d0": wave}},
            {"wave": {}, "engines": {"p0": back, "d0": back}, "process_starts": {"p0": 2.0}},
        ]
    )

    async def lifecycle(client, deadline):
        return next(answers)

    async def sleep(seconds):
        pass

    monkeypatch.setattr(actions, "lifecycle", lifecycle)
    monkeypatch.setattr(host_http.asyncio, "sleep", sleep)
    monkeypatch.setattr(host_http, "read_token", lambda: TOKEN)

    assert host_http.readmit(BASE, ["p0=1.0"], 60) == 0


def lease(body: dict, status: int = 200, signed: bool = True):
    """Route that answers a lease with the signature of the witness."""
    data = json.dumps(body).encode()

    def answer(url: str, headers: dict) -> Answer:
        nonce = {k.lower(): v for k, v in headers.items()}[witness.NONCE_HEADER.lower()]
        signature = witness.answer_signature(TOKEN, status, data, nonce)
        return Answer(status, data, {witness.SIGNATURE_HEADER: signature} if signed else {})

    return answer


@pytest.mark.parametrize(
    ("epoch", "holder"), [(4, "router-a"), (0, None)], ids=["held", "never-held"]
)
def test_witness_prints_the_signed_lease(web, monkeypatch, capsys, epoch, holder):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    body = {"holder": "router-a", "epoch": epoch, "remaining_s": 2.0, "hold_s": 5.0}
    web.add(f"{BASE}/lease", lease(body))

    assert host_http.witness(BASE) == 0

    found = json.loads(capsys.readouterr().out)
    assert (found["holder"], found["epoch"], found["hold_s"]) == (holder, epoch, 5.0)
    assert found["expires_at"] == pytest.approx(found["now"] + 2.0)


@pytest.mark.parametrize(
    ("route", "named"),
    [
        (lease({}, signed=False), "without the witness's signature"),
        (lease({"detail": "replay"}, status=409), "answered HTTP 409"),
    ],
    ids=["unsigned", "refused"],
)
def test_witness_fails_on_an_unsigned_or_refused_answer(web, monkeypatch, capsys, route, named):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    web.add(f"{BASE}/lease", route)

    assert host_http.witness(BASE) == 1
    assert named in capsys.readouterr().err


@pytest.mark.parametrize(
    ("argv", "named"),
    [
        (["witness", BASE], "NARWHAL_ROUTER_TOKEN"),
        (["fleet", "--request", "{", BASE], "Expecting"),
    ],
    ids=["no-token", "bad-request"],
)
def test_main_fails_with_a_host_cause(monkeypatch, capsys, argv, named):
    monkeypatch.delenv("NARWHAL_ROUTER_TOKEN", raising=False)

    assert host_http.main(argv) == 1

    err = capsys.readouterr().err
    assert err.startswith(host_http.CAUSE)
    assert named in err


def test_main_runs_the_named_check(web, capsys):
    web.add(f"{BASE}/ready", Answer(200))

    assert host_http.main(["status", f"{BASE}/ready"]) == 0
    assert capsys.readouterr().out.strip() == "200"


def test_fleet_runs_join_from_request_entry(monkeypatch, capsys):
    import functools

    import httpx

    from narwhal.fleet import routers as fleet_routers

    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            sent.append((request.url.path, json.loads(request.content)))
            return httpx.Response(200, json={"generation": 2, "engines": [{"iid": "n3"}]})
        bodies = {
            "/narwhal/state": {"pools": {}, "ha": {"epoch": 1}},
            "/narwhal/lifecycle": {"engines": {}},
            "/narwhal/engines": {"generation": 2, "engines": [{"iid": "n3", "role": "decode"}]},
        }
        return httpx.Response(200, json=bodies[request.url.path])

    monkeypatch.setattr(
        fleet_routers,
        "RouterClient",
        functools.partial(
            fleet_routers.RouterClient, transport=httpx.MockTransport(handler), retry_s=0
        ),
    )
    payload = {
        "verb": "join",
        "entry": {"iid": "n3", "url": "http://n3:8000", "role": "decode"},
        "timeout_s": 1.0,
    }

    assert host_http.fleet(payload, [BASE]) == 0

    result = json.loads(remote.files(capsys.readouterr().out)["result.json"])
    assert (result["action"], result["outcome"], result["engines"]) == ("join", "ok", ["n3"])
    assert sent == [("/narwhal/engines", {"iid": "n3", "url": "http://n3:8000", "role": "decode"})]


def test_fleet_runs_remove_with_deadline_and_fleet_engines(monkeypatch, capsys):
    import functools

    import httpx

    from narwhal.fleet import routers as fleet_routers

    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            sent.append((request.url.path, request.url.query.decode()))
            return httpx.Response(
                200, json={"generation": 2, "engines": [{"iid": "n1"}], "leaving": []}
            )
        bodies = {
            "/narwhal/state": {"pools": {}, "ha": {"epoch": 1}},
            "/narwhal/lifecycle": {"engines": {}},
            "/narwhal/engines": {
                "generation": 1,
                "engines": [{"iid": "n1", "role": "prefill"}],
                "leaving": [],
            },
        }
        return httpx.Response(200, json=bodies[request.url.path])

    monkeypatch.setattr(
        fleet_routers,
        "RouterClient",
        functools.partial(
            fleet_routers.RouterClient, transport=httpx.MockTransport(handler), retry_s=0
        ),
    )
    payload = {
        "verb": "remove",
        "engines": ["n2"],
        "deadline_s": 120.0,
        "fleet_engines": [
            {"iid": "n1", "url": "http://n1:8000", "role": "prefill"},
            {"iid": "n2", "url": "http://n2:8000", "role": "decode"},
        ],
        "timeout_s": 1.0,
    }

    assert host_http.fleet(payload, [BASE]) == 0

    result = json.loads(remote.files(capsys.readouterr().out)["result.json"])
    assert (result["action"], result["outcome"], result["engines"]) == ("remove", "ok", ["n2"])
    assert (result["changes"][0]["left"], result["changes"][0]["in_fleet_file"]) == (True, True)
    assert sent == [("/narwhal/engines/n2", "deadline_s=120")]


def test_fleet_runs_wave_drain_request(monkeypatch, capsys):
    import functools

    import httpx

    from narwhal.fleet import routers as fleet_routers

    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            sent.append((request.url.path, json.loads(request.content)))
            return httpx.Response(
                200,
                json={
                    "wave": {"id": "w1", "active": True, "ready_to_stop": True},
                    "engines": {
                        "n1": {"state": "drained", "wave_id": "w1"},
                        "n2": {"state": "drained", "wave_id": "w1"},
                    },
                },
            )
        bodies = {
            "/narwhal/state": {"pools": {}, "ha": {"epoch": 1}},
            "/narwhal/lifecycle": {
                "wave": {"id": "w1", "active": True, "ready_to_stop": True},
                "engines": {
                    "n1": {"state": "drained", "wave_id": "w1"},
                    "n2": {"state": "drained", "wave_id": "w1"},
                },
            },
            "/narwhal/engines": {
                "generation": 1,
                "engines": [{"iid": "n1", "role": "prefill"}, {"iid": "n2", "role": "decode"}],
                "leaving": [],
            },
        }
        return httpx.Response(200, json=bodies[request.url.path])

    monkeypatch.setattr(
        fleet_routers,
        "RouterClient",
        functools.partial(
            fleet_routers.RouterClient, transport=httpx.MockTransport(handler), retry_s=0
        ),
    )
    payload = {
        "verb": "drain",
        "engines": [],
        "wave": True,
        "deadline_s": 600.0,
        "timeout_s": 1.0,
    }

    assert host_http.fleet(payload, [BASE]) == 0

    result = json.loads(remote.files(capsys.readouterr().out)["result.json"])
    assert (result["action"], result["wave"], result["outcome"]) == ("drain", True, "ok")
    assert sent == [("/narwhal/lifecycle/drain", {"wave": True, "deadline_s": 600.0})]


def test_watch_streams_compact_state_and_filtered_metrics_and_tracks_failover(
    web, clock, monkeypatch, capsys
):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    tick = 0

    def base_ready(_url, _headers):
        return ready(tick == 0)

    def other_ready(_url, _headers):
        return ready(tick == 1)

    def base_state(_url, _headers):
        if tick != 0:
            return Answer(503, b'{"reason":"not lease holder"}')
        return Answer(
            200,
            json.dumps(
                {
                    "pools": {"prefill": ["n1"], "decode": ["n2"]},
                    "resident": {"n1": {"prefill": 2}, "n2": {"decode": 3}},
                    "load": {"prefill": 0.4, "decode": 0.6, "n1": 0.4},
                    "residency": {"n1": {"resident_blocks": {"g1": 7}}, "n2": 3},
                    "ha": {"role": "active", "epoch": 9, "holder": "router-0", "blocked": ""},
                    "served": 12,
                    "slo_met": 11,
                    "ejected": [],
                    "draining": ["n2"],
                    "quarantined": [],
                    "flips": [{"iid": f"n{i}", "to": "decode", "extra": i} for i in range(7)],
                    "control": {
                        "advisory": False,
                        "flips": {"n1": 2},
                        "last_decision": {
                            "result": "applied",
                            "by": "reactive",
                            "prefill": 1,
                            "decode": 1,
                            "current_prefill": 1,
                            "current_decode": 1,
                            "reason": "balanced",
                            "projected_ttft_s": 0.12,
                            "candidate_projected_ttft_s": 0.09,
                            "decode_capacity_safe": True,
                            "unused": "drop",
                        },
                        "extra": "drop",
                    },
                    "large_unneeded": "x" * 2048,
                }
            ).encode(),
        )

    def other_state(_url, _headers):
        if tick != 1:
            return Answer(503, b'{"reason":"fenced"}')
        return Answer(
            200,
            json.dumps(
                {
                    "pools": {"prefill": ["n1"], "decode": ["n2"]},
                    "resident": {"n1": {"prefill": 1}, "n2": {"decode": 1}},
                    "ejected": ["n2"],
                    "draining": [],
                    "quarantined": [],
                    "flips": [],
                    "control": {},
                }
            ).encode(),
        )

    metrics_body = (
        b"# HELP narwhal_served_total Requests served.\n"
        b"# TYPE narwhal_served_total counter\n"
        b"narwhal_served_total 12\n"
        b"narwhal_output_tokens_total 240\n"
        b"narwhal_failed_total 1\n"
        b'narwhal_ttft_seconds_bucket{le="0.1",slo="2"} 10\n'
        b'narwhal_ttft_seconds_bucket{le="+Inf",slo="2"} 12\n'
        b'narwhal_tpot_seconds_bucket{le="0.05",slo="0.1"} 200\n'
        b'narwhal_tpot_seconds_bucket{le="+Inf",slo="0.1"} 240\n'
        b"narwhal_unrelated_gauge 999\n"
    )

    def advance_sleep(seconds: float) -> None:
        nonlocal tick
        tick += 1
        clock.sleep(seconds)

    monkeypatch.setattr(time, "sleep", advance_sleep)
    web.add(f"{BASE}/ready", base_ready)
    web.add(f"{OTHER}/ready", other_ready)
    web.add(f"{BASE}/narwhal/state", base_state)
    web.add(f"{OTHER}/narwhal/state", other_state)
    web.add(f"{BASE}/metrics", Answer(200, metrics_body))
    web.add(f"{OTHER}/metrics", Answer(200, metrics_body))

    code = host_http.main(
        ["watch", "--interval", "0.5", "--duration", "10", "--samples", "3", BASE, OTHER]
    )

    assert code == 0
    lines = [
        json.loads(line.removeprefix("narwhal-watch "))
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("narwhal-watch ")
    ]
    assert [item["seq"] for item in lines] == [1, 2, 3]
    assert lines[0]["router"] == BASE
    assert "large_unneeded" not in lines[0]["state"]
    assert lines[0]["state"]["ha"]["epoch"] == 9
    assert lines[0]["state"]["load"]["n1"] == pytest.approx(0.4)
    assert lines[0]["state"]["residency"] == {"n1": 7, "n2": 3}
    assert lines[0]["state"]["control"]["last_decision"]["decode_capacity_safe"] is True
    assert len(lines[0]["state"]["flips"]) == 5
    assert "unused" not in lines[0]["state"]["control"]["last_decision"]
    assert "narwhal_unrelated_gauge" not in lines[0]["metrics"]
    assert "narwhal_served_total 12" in lines[0]["metrics"]
    assert lines[1]["router"] == OTHER
    assert lines[1]["state"]["ejected"] == ["n2"]
    assert lines[2]["error"].startswith("no router controls the fleet:")


def test_builds_evidence_uploads_to_every_router_and_fails_on_rejection(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    (tmp_path / "profiles.json").write_text('{"profiles": {}}')
    (tmp_path / "profiles.samples.json").write_text('{"samples": []}')
    (tmp_path / "first-token-calibration.json").write_text('{"status": "complete"}')
    calls = []

    def fake_request(url, data=None, timeout=30, token=None, context=None, method=None):
        calls.append((method, url, token, json.loads(data.decode())))
        return 200, b'{"current": null, "next": null, "engines": {}}'

    monkeypatch.setattr(host_http, "_request", fake_request)

    code = host_http.main(
        [
            "builds",
            "--request",
            json.dumps({"verb": "evidence", "timeout_s": 15.0}),
            "--evidence-dir",
            str(tmp_path),
            BASE,
            OTHER,
        ]
    )

    assert code == 0
    result = json.loads(remote.files(capsys.readouterr().out)["result.json"])
    assert result == {"outcome": "ok", "routers": {BASE: 200, OTHER: 200}}
    assert [(m, u, t) for m, u, t, _ in calls] == [
        ("PUT", f"{BASE}/narwhal/engine-builds/evidence", TOKEN),
        ("PUT", f"{OTHER}/narwhal/engine-builds/evidence", TOKEN),
    ]
    assert calls[0][3] == {
        "profiles": {"profiles": {}},
        "profiles_samples": {"samples": []},
        "calibration": {"status": "complete"},
    }

    def reject_second(url, data=None, timeout=30, token=None, context=None, method=None):
        if url.startswith(OTHER):
            return 422, b'{"error": "invalid calibration"}'
        return 200, b"{}"

    monkeypatch.setattr(host_http, "_request", reject_second)
    failed = host_http.builds({"verb": "evidence"}, [BASE, OTHER], evidence_dir=str(tmp_path))
    assert failed == 1
    err = capsys.readouterr().err
    assert OTHER in err
    assert "invalid calibration" in err


def test_builds_accept_pair_and_promote_actions(monkeypatch, capsys):
    import functools

    import httpx

    from narwhal.fleet import routers as fleet_routers

    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        sent.append((request.method, request.url.path, body))
        return httpx.Response(200, json={"current": {}, "next": {}, "engines": {}})

    monkeypatch.setattr(
        fleet_routers,
        "RouterClient",
        functools.partial(
            fleet_routers.RouterClient, transport=httpx.MockTransport(handler), retry_s=0
        ),
    )

    assert (
        host_http.builds(
            {"verb": "accept", "contract": {"model": "m"}, "engines": ["n1", "n2"]},
            [BASE],
        )
        == 0
    )
    assert json.loads(remote.files(capsys.readouterr().out)["result.json"])["outcome"] == "ok"

    assert (
        host_http.builds(
            {
                "verb": "pair",
                "prefill": {"iid": "n1", "url": "http://n1:8000", "role": "prefill"},
                "decode": {"iid": "n2", "url": "http://n2:8000", "role": "decode"},
            },
            [BASE],
        )
        == 0
    )
    assert json.loads(remote.files(capsys.readouterr().out)["result.json"])["outcome"] == "ok"

    assert host_http.builds({"verb": "promote"}, [BASE]) == 0
    assert json.loads(remote.files(capsys.readouterr().out)["result.json"])["outcome"] == "ok"

    assert [(m, p) for m, p, _ in sent] == [
        ("PUT", "/narwhal/engine-builds"),
        ("POST", "/narwhal/engine-builds/pair"),
        ("POST", "/narwhal/engine-builds/promote"),
    ]
