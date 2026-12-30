"""Tests for multi-priority admission queues, pressure gates, tagging, and telemetry."""

from __future__ import annotations

import asyncio
import json

import anyio.lowlevel
import pytest

from narwhal.serving.admission import AdmissionQueue, QueueFull
from narwhal.serving.policy import ServingPolicy
from narwhal.serving.priority import classify_priority
from narwhal.types import Phase, Request

pytestmark = pytest.mark.anyio

PROMPT = {"prompt": "hi", "max_tokens": 4}


async def _wait_until(predicate) -> None:
    for _ in range(200):
        if predicate():
            return
        await anyio.lowlevel.checkpoint()
    raise AssertionError("condition did not become true")


async def test_admission_queue_grants_strict_priority_order_and_fifo_within_class():
    now = 0.0
    slots = 0
    order: list[str] = []
    queue: AdmissionQueue[str] = AdmissionQueue(
        capacity=2,
        wait_s=5.0,
        clock=lambda: now,
        capacities={"P0": 2, "P1": 2, "P2": 2},
        waits={"P0": 5.0, "P1": 5.0, "P2": 5.0},
    )

    def make_reserve(label: str):
        def reserve() -> str | None:
            nonlocal slots
            if slots <= 0:
                return None
            slots -= 1
            order.append(label)
            return label

        return reserve

    tasks = [
        asyncio.create_task(queue.acquire(make_reserve("p2-a"), deadline=10.0, priority="P2")),
        asyncio.create_task(queue.acquire(make_reserve("p2-b"), deadline=10.0, priority="P2")),
        asyncio.create_task(queue.acquire(make_reserve("p1-a"), deadline=10.0, priority="P1")),
        asyncio.create_task(queue.acquire(make_reserve("p0-a"), deadline=10.0, priority="P0")),
        asyncio.create_task(queue.acquire(make_reserve("p0-b"), deadline=10.0, priority="P0")),
    ]
    await _wait_until(lambda: len(queue) == 5)
    assert queue.depths() == {"P0": 2, "P1": 1, "P2": 2}

    slots = 5
    queue.notify()
    results = await asyncio.gather(*tasks)

    assert results == ["p2-a", "p2-b", "p1-a", "p0-a", "p0-b"]
    assert order == ["p0-a", "p0-b", "p1-a", "p2-a", "p2-b"]


async def test_p0_never_gets_queue_full_from_p2_occupancy():
    slots = 0
    queue: AdmissionQueue[str] = AdmissionQueue(
        capacity=1,
        wait_s=5.0,
        clock=lambda: 0.0,
        capacities={"P0": 1, "P1": 0, "P2": 2},
    )

    def reserve(label: str):
        def _reserve() -> str | None:
            nonlocal slots
            if slots <= 0:
                return None
            slots -= 1
            return label

        return _reserve

    p2_a = asyncio.create_task(queue.acquire(reserve("p2-a"), deadline=10_000.0, priority="P2"))
    p2_b = asyncio.create_task(queue.acquire(reserve("p2-b"), deadline=10_000.0, priority="P2"))
    await _wait_until(lambda: queue.depth("P2") == 2)

    with pytest.raises(QueueFull):
        await queue.acquire(reserve("p2-c"), deadline=10_000.0, priority="P2")

    p0 = asyncio.create_task(queue.acquire(reserve("p0"), deadline=10_000.0, priority="P0"))
    await _wait_until(lambda: queue.depth("P0") == 1)
    assert queue.depths() == {"P0": 1, "P1": 0, "P2": 2}

    slots = 1
    queue.notify()
    assert await p0 == "p0"
    assert not p2_a.done()

    slots = 2
    queue.notify()
    assert await asyncio.gather(p2_a, p2_b) == ["p2-a", "p2-b"]


async def test_http_p0_overtakes_queued_p2_and_never_hits_429_from_p2_queue(
    build, connect, make_config, engines, journal
):
    serving = ServingPolicy(
        queue_capacity=2,
        queue_timeout_s=5.0,
        priority_header="x-narwhal-priority",
        p2_queue_capacity=2,
        p2_queue_timeout_s=5.0,
    )
    app = build(make_config(serving=serving), max_concurrent=1)
    client = await connect(app)
    gate = asyncio.Event()
    engines.queue("p0", gate)

    active = asyncio.create_task(
        client.post("/v1/completions", json=PROMPT, headers={"x-narwhal-priority": "P2"})
    )
    await engines.arrived(1)

    p2_first = asyncio.create_task(
        client.post("/v1/completions", json=PROMPT, headers={"x-narwhal-priority": "P2"})
    )
    p2_second = asyncio.create_task(
        client.post("/v1/completions", json=PROMPT, headers={"x-narwhal-priority": "P2"})
    )
    await _wait_until(lambda: app.state.router.admission_queue.depth("P2") == 2)

    p2_overflow = await client.post(
        "/v1/completions", json=PROMPT, headers={"x-narwhal-priority": "P2"}
    )
    assert p2_overflow.status_code == 429

    p0_waiter = asyncio.create_task(client.post("/v1/completions", json=PROMPT))
    await _wait_until(lambda: app.state.router.admission_queue.depth("P0") == 1)
    assert app.state.router.admission_queue.depths() == {"P0": 1, "P1": 0, "P2": 2}

    gate.set()
    responses = await asyncio.gather(active, p0_waiter, p2_first, p2_second)
    assert [r.status_code for r in responses] == [200, 200, 200, 200]

    rows = journal()
    priorities = [row["priority"] for row in rows if row["terminal"] == "completed"]
    assert priorities[1] == "P0"


async def test_p2_refuses_when_unqueued_and_pressure_exceeds_ceiling(
    build, connect, make_config, journal, monkeypatch
):
    serving = ServingPolicy(
        priority_header="x-narwhal-priority",
        p2_max_pressure=0.5,
    )
    app = build(make_config(serving=serving))
    client = await connect(app)
    monkeypatch.setattr(app.state.router, "pool_pressure", lambda: 0.75)

    p2 = await client.post("/v1/completions", json=PROMPT, headers={"x-narwhal-priority": "P2"})
    p0 = await client.post("/v1/completions", json=PROMPT)

    assert p2.status_code == 429
    assert "P2 traffic is held" in p2.json()["error"]["message"]
    assert p0.status_code == 200

    rows = journal()
    assert (rows[0]["priority"], rows[0]["terminal"], rows[0]["reason"]) == (
        "P2",
        "refused",
        "priority_pressure",
    )
    assert (rows[1]["priority"], rows[1]["terminal"]) == ("P0", "completed")


async def test_p2_holds_in_queue_until_pool_pressure_drops(
    build, connect, make_config, monkeypatch
):
    serving = ServingPolicy(
        queue_capacity=2,
        queue_timeout_s=5.0,
        priority_header="x-narwhal-priority",
        p2_queue_capacity=2,
        p2_queue_timeout_s=5.0,
        p2_max_pressure=0.5,
    )
    app = build(make_config(serving=serving))
    client = await connect(app)
    pressure = [0.8]
    monkeypatch.setattr(app.state.router, "pool_pressure", lambda: pressure[0])

    task = asyncio.create_task(
        client.post("/v1/completions", json=PROMPT, headers={"x-narwhal-priority": "P2"})
    )
    await _wait_until(lambda: app.state.router.admission_queue.depth("P2") == 1)
    assert not task.done()
    assert app.state.router.admission_queue.depth("P2") == 1

    pressure[0] = 0.2
    app.state.router.admission_queue.notify()
    response = await task
    assert response.status_code == 200


async def test_priority_tagging_enforces_credentials_and_strips_body_field(
    build, connect, make_config, engines, journal, monkeypatch
):
    tokens = json.dumps({"tok-p1": "P1", "tok-p2": "P2"})
    monkeypatch.setenv("TEST_NARWHAL_PRIO_TOKENS", tokens)
    serving = ServingPolicy(
        priority_header="x-narwhal-priority",
        priority_auth_env="TEST_NARWHAL_PRIO_TOKENS",
    )
    assert classify_priority({}, serving) == "P0"
    assert classify_priority({"x-narwhal-priority": "P2"}, serving) == "P0"
    assert (
        classify_priority(
            {"authorization": "Bearer tok-p2", "x-narwhal-priority": "P0"},
            serving,
        )
        == "P2"
    )
    assert (
        classify_priority(
            {"authorization": "Bearer tok-p1", "x-narwhal-priority": "P2"},
            serving,
        )
        == "P2"
    )

    app = build(make_config(serving=serving))
    client = await connect(app)
    bad = await client.post("/v1/completions", json={**PROMPT, "narwhal_priority": "P9"})
    assert bad.status_code == 400
    assert bad.json()["error"]["param"] == "narwhal_priority"

    downgrade = await client.post(
        "/v1/completions",
        json={**PROMPT, "narwhal_priority": "P2"},
        headers={"authorization": "Bearer tok-p1"},
    )
    blocked_upgrade = await client.post(
        "/v1/completions",
        json={**PROMPT, "narwhal_priority": "P0"},
        headers={"authorization": "Bearer tok-p2"},
    )
    assert (downgrade.status_code, blocked_upgrade.status_code) == (200, 200)
    assert all("narwhal_priority" not in body for _, _, body in engines.requests)
    rows = journal()
    assert rows[-2]["priority"] == "P2"
    assert rows[-1]["priority"] == "P2"

    monkeypatch.setenv("TEST_NARWHAL_PRIO_SECRET", "shared-sec")
    secret_app = build(
        make_config(
            serving=ServingPolicy(
                priority_header="x-narwhal-priority",
                priority_auth_env="TEST_NARWHAL_PRIO_SECRET",
            )
        )
    )
    secret_client = await connect(secret_app)
    unauth = await secret_client.post("/v1/completions", json={**PROMPT, "narwhal_priority": "P2"})
    auth = await secret_client.post(
        "/v1/completions",
        json={**PROMPT, "narwhal_priority": "P1"},
        headers={"authorization": "Bearer shared-sec"},
    )
    assert (unauth.status_code, auth.status_code) == (200, 200)
    secret_rows = journal()
    assert secret_rows[-2]["priority"] == "P0"
    assert secret_rows[-1]["priority"] == "P1"


async def test_p2_does_not_trigger_urgent_prefill_or_decode_role_switch_alarms(
    build, connect, make_config, engines
):
    import dataclasses

    from narwhal.profiling.store import ProfileStore
    from narwhal.types import Role

    from .conftest import HANG, profile

    cfg = make_config(
        [("p0", Role.PREFILL), ("d0", Role.DECODE)],
        admission="predictive",
        reactive_decode_recovery=True,
        serving=ServingPolicy(priority_header="x-narwhal-priority"),
    )
    ProfileStore(cfg.profiles_path).put(dataclasses.replace(profile("d0"), decode_max_requests=1))
    app = build(cfg)
    router = app.state.router
    client = await connect(app)
    p2_req = Request(rid="p2-huge", input_len=200_000, phase=Phase.PREFILL, priority="P2")
    router.monitor.waiting[p2_req.rid] = p2_req

    assert router.controller.note_prefill_risk(p2_req, at=router._clock()) is False
    assert router.controller.scorer.project_prefill(router._clock()) is None

    engines.queue("d0", (200, [HANG]))
    holder = asyncio.create_task(
        client.post("/v1/completions", json={"prompt": "hi", "max_tokens": 2000})
    )
    await _wait_until(lambda: len(router.monitor.instances["d0"].decode) == 1)
    refused = await client.post(
        "/v1/completions", json=PROMPT, headers={"x-narwhal-priority": "P2"}
    )
    assert refused.status_code == 429
    assert router.controller.decode_risk_pending is False
    holder.cancel()
    with pytest.raises(asyncio.CancelledError):
        await holder


async def test_priority_state_and_prometheus_metrics_record_by_class(
    build, connect, make_config, monkeypatch
):
    serving = ServingPolicy(priority_header="x-narwhal-priority", p2_max_pressure=0.4)
    app = build(make_config(serving=serving))
    client = await connect(app)
    monkeypatch.setattr(app.state.router, "pool_pressure", lambda: 0.9)

    p0 = await client.post("/v1/completions", json=PROMPT)
    p2 = await client.post("/v1/completions", json=PROMPT, headers={"x-narwhal-priority": "P2"})
    assert (p0.status_code, p2.status_code) == (200, 429)

    state = (await client.get("/narwhal/state")).json()
    assert state["admission"]["priority_outcomes"]["P0"]["completed"] == 1
    assert state["admission"]["priority_outcomes"]["P2"]["refused"] == 1

    metrics = (await client.get("/metrics")).text
    assert 'narwhal_priority_requests_total{priority="P0",terminal="completed"} 1.0' in metrics
    assert 'narwhal_priority_requests_total{priority="P2",terminal="refused"} 1.0' in metrics
    assert 'narwhal_priority_queued{priority="P0"} 0.0' in metrics
    assert 'narwhal_priority_admission_wait_seconds_count{priority="P0"' in metrics


def test_serving_policy_validates_priority_fields():
    with pytest.raises(ValueError, match="priority_header"):
        ServingPolicy(priority_header="X-Bad-Upper").validate()
    with pytest.raises(ValueError, match="priority_auth_env"):
        ServingPolicy(priority_auth_env="lowercase_env").validate()
    with pytest.raises(ValueError, match="p2_max_pressure"):
        ServingPolicy(p1_max_pressure=0.5, p2_max_pressure=0.8).validate()
    with pytest.raises(ValueError, match="p1_queue_capacity"):
        ServingPolicy(p1_queue_capacity=2).validate()
    with pytest.raises(ValueError, match="p2_queue_capacity"):
        ServingPolicy(p2_queue_capacity=2).validate()
    ServingPolicy(
        queue_capacity=2,
        queue_timeout_s=1.0,
        priority_header="x-narwhal-priority",
        priority_auth_env="NARWHAL_PRIO",
        p1_queue_capacity=2,
        p1_max_pressure=0.85,
        p2_queue_capacity=4,
        p2_max_pressure=0.6,
    ).validate()


async def test_lower_priority_ingress_never_exhausts_reserved_p0_queue_slots(
    build, connect, make_config, engines
):
    from .conftest import HANG

    serving = ServingPolicy(
        queue_capacity=2,
        queue_timeout_s=5.0,
        priority_header="x-narwhal-priority",
        p1_queue_capacity=1,
        p2_queue_capacity=1,
    )
    app = build(make_config(max_connections=1, serving=serving))
    router = app.state.router
    client = await connect(app)
    engines.queue("d0", (200, [HANG]))

    p0_active = asyncio.create_task(client.post("/v1/completions", json=PROMPT))
    await _wait_until(lambda: router.inflight == 1)

    p1_queued = asyncio.create_task(
        client.post("/v1/completions", json=PROMPT, headers={"x-narwhal-priority": "P1"})
    )
    p2_queued = asyncio.create_task(
        client.post("/v1/completions", json=PROMPT, headers={"x-narwhal-priority": "P2"})
    )
    await _wait_until(
        lambda: router.admission_queue.depth("P1") == 1 and router.admission_queue.depth("P2") == 1
    )

    p2_excess = await client.post(
        "/v1/completions", json=PROMPT, headers={"x-narwhal-priority": "P2"}
    )
    assert p2_excess.status_code == 429

    p0_wait1 = asyncio.create_task(client.post("/v1/completions", json=PROMPT))
    p0_wait2 = asyncio.create_task(client.post("/v1/completions", json=PROMPT))
    await _wait_until(lambda: router.admission_queue.depth("P0") == 2)
    assert not p0_wait1.done()
    assert not p0_wait2.done()

    for task in (p0_active, p1_queued, p2_queued, p0_wait1, p0_wait2):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_p1_pressure_gate_and_queue_only_without_p0_queue(
    build, connect, make_config, monkeypatch
):
    serving = ServingPolicy(
        priority_header="x-narwhal-priority",
        p1_queue_capacity=1,
        p1_queue_timeout_s=0.1,
        p1_max_pressure=0.5,
    )
    app = build(make_config(serving=serving))
    client = await connect(app)
    monkeypatch.setattr(app.state.router, "pool_pressure", lambda: 0.9)

    expired = await client.post(
        "/v1/completions", json=PROMPT, headers={"x-narwhal-priority": "P1"}
    )
    assert expired.status_code == 504

    monkeypatch.setattr(app.state.router, "pool_pressure", lambda: 0.2)
    ok = await client.post("/v1/completions", json=PROMPT, headers={"x-narwhal-priority": "P1"})
    assert ok.status_code == 200


def test_priority_auth_redaction_and_role_env(monkeypatch):
    from narwhal.deployment.spec import role_env
    from narwhal.redaction import Redactor, credential_field

    assert credential_field("priority_auth") is True
    monkeypatch.setenv("NARWHAL_PRIO_MAP", json.dumps({"super-secret-tok": "P2"}))
    redactor = Redactor()
    redactor.references({"serving": {"priority_auth_env": "NARWHAL_PRIO_MAP"}})
    assert "super-secret-tok" not in redactor.text("Authorization: Bearer super-secret-tok")

    fleet = {
        "engine": {"backend": "vllm"},
        "serving": {"priority_auth_env": "NARWHAL_PRIO_MAP"},
        "engines": [],
    }
    assert "NARWHAL_PRIO_MAP" in role_env.credential_names(fleet)
    selected = role_env.select_values(
        "router",
        None,
        fleet,
        {"NARWHAL_ROUTER_TOKEN": "rtok", "NARWHAL_PRIO_MAP": '{"super-secret-tok": "P2"}'},
    )
    assert selected["NARWHAL_PRIO_MAP"] == '{"super-secret-tok": "P2"}'
