"""Tests for P0 prefix-cache protection and P2 decode stream preemption under P0 bursts."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import time

import anyio.lowlevel
import pytest

from narwhal.backends.sglang.dialect import SglangDialect
from narwhal.backends.vllm.dialect import VllmDialect
from narwhal.config import EngineSpec
from narwhal.profiling.store import ProfileStore
from narwhal.runtime.monitoring import urgent_control_once
from narwhal.serving.policy import ServingPolicy
from narwhal.types import Phase, Request, Role

from .conftest import HANG, profile

pytestmark = pytest.mark.anyio

PROMPT = {"prompt": "hi", "max_tokens": 16}


async def _wait_until(predicate) -> None:
    for _ in range(400):
        if predicate():
            return
        await anyio.lowlevel.checkpoint()
    raise AssertionError("condition did not become true")


def test_vllm_and_sglang_dialects_attach_isolated_cache_salt_for_p2():
    for dialect in (VllmDialect(), SglangDialect()):
        assert dialect.backfill_cache_fields({"prompt": "hi"}) == {
            "cache_salt": "narwhal-p2-backfill"
        }
        assert dialect.backfill_cache_fields({"prompt": "hi", "cache_salt": None}) == {
            "cache_salt": "narwhal-p2-backfill"
        }
        assert dialect.backfill_cache_fields({"prompt": "hi", "cache_salt": ""}) == {
            "cache_salt": "narwhal-p2-backfill"
        }
        assert dialect.backfill_cache_fields({"prompt": "hi", "cache_salt": "custom"}) == {}


async def test_p2_attaches_cache_salt_and_respects_backfill_engine_confinement(
    build, connect, make_config, engines, journal
):
    cfg = make_config(
        [("p0", Role.PREFILL), ("p_backfill", Role.PREFILL), ("d0", Role.DECODE)],
        serving=ServingPolicy(priority_header="x-narwhal-priority"),
    )
    cfg.engines = [
        EngineSpec("p0", "http://p0:8000", role=Role.PREFILL),
        EngineSpec("p_backfill", "http://p_backfill:8000", role=Role.PREFILL, backfill=True),
        EngineSpec("d0", "http://d0:8000", role=Role.DECODE),
    ]
    app = build(cfg)
    client = await connect(app)

    p2_resp = await client.post(
        "/v1/completions", json=PROMPT, headers={"x-narwhal-priority": "P2"}
    )
    p0_resp = await client.post("/v1/completions", json=PROMPT)

    assert (p2_resp.status_code, p0_resp.status_code) == (200, 200)
    rows = journal()
    assert rows[0]["prefill_iid"] == "p_backfill"
    p2_prefills = [body for iid, _, body in engines.requests if iid == "p_backfill"]
    assert p2_prefills
    assert p2_prefills[0]["cache_salt"] == "narwhal-p2-backfill"
    p0_prefills = [body for iid, _, body in engines.requests if iid == "p0"]
    assert p0_prefills
    assert "cache_salt" not in p0_prefills[0]


async def test_p0_burst_preempts_in_flight_p2_decode_under_500ms_without_health_penalties(
    build, connect, make_config, engines, journal
):
    cfg = make_config(
        [("p0", Role.PREFILL), ("d0", Role.DECODE)],
        admission="predictive",
        serving=ServingPolicy(
            priority_header="x-narwhal-priority",
            queue_capacity=4,
            queue_timeout_s=5.0,
        ),
        failure_quarantine_s=30.0,
    )
    ProfileStore(cfg.profiles_path).put(dataclasses.replace(profile("d0"), decode_max_requests=1))
    app = build(cfg)
    router = app.state.router
    client = await connect(app)

    first_chunk = (
        'data: {"id":"cmpl-1","object":"text_completion","choices":[{"index":0,'
        '"text":"tok","token_ids":[42],"finish_reason":null}]}\n\n'
    )
    engines.queue("d0", (200, [first_chunk, HANG]))

    async def read_p2_stream() -> tuple[int, list[str]]:
        async with client.stream(
            "POST",
            "/v1/completions",
            json={**PROMPT, "stream": True},
            headers={"x-narwhal-priority": "P2"},
        ) as resp:
            chunks = [line async for line in resp.aiter_lines() if line]
            return resp.status_code, chunks

    p2_task = asyncio.create_task(read_p2_stream())
    await _wait_until(
        lambda: (
            len(router.preemptible_decodes) == 1
            and next(iter(router.preemptible_decodes.values()))[3].tokens >= 1
        )
    )
    assert len(router.monitor.instances["d0"].decode) == 1

    started = time.monotonic()
    p0_resp = await client.post("/v1/completions", json=PROMPT)
    p2_status, p2_lines = await p2_task
    elapsed_s = time.monotonic() - started

    assert p0_resp.status_code == 200
    assert p2_status == 200
    assert elapsed_s < 0.5
    assert router.preemptible_decodes == {}

    data_payloads = [
        json.loads(line.removeprefix("data: "))
        for line in p2_lines
        if line.startswith("data: ") and line != "data: [DONE]"
    ]
    assert data_payloads[0]["choices"][0]["text"] == "tok"
    assert data_payloads[-1]["choices"][0]["finish_reason"] == "preempted"
    assert data_payloads[-1]["narwhal_resume"] == {
        "preempted": True,
        "generated_tokens": 1,
        "reason": "p0_slot_wait",
    }
    assert p2_lines[-1] == "data: [DONE]"

    assert router.scheduler.ejected == {}
    assert router.scheduler.quarantined == {}
    assert router.attempt_failures == {}
    assert (
        router.controller.safety.consolidation_evidence_snapshot()["risk_events"][
            "first_token_timeout"
        ]
        == 0
    )

    rows = {row["priority"]: row for row in journal()}
    assert (rows["P2"]["terminal"], rows["P2"]["outcome"], rows["P2"]["preempted"]) == (
        "preempted",
        "preempted",
        True,
    )
    assert rows["P0"]["terminal"] == "completed"

    metrics = (await client.get("/metrics")).text
    assert 'narwhal_preempted_total{reason="p0_slot_wait"} 1.0' in metrics
    assert 'narwhal_priority_requests_total{priority="P2",terminal="preempted"} 1.0' in metrics


async def test_urgent_p0_demand_preempts_active_p2_decode_stream(
    build, connect, make_config, engines, journal
):
    cfg = make_config(
        [("p0", Role.PREFILL), ("d0", Role.DECODE)],
        serving=ServingPolicy(priority_header="x-narwhal-priority"),
    )
    app = build(cfg)
    router = app.state.router
    client = await connect(app)

    first_chunk = (
        'data: {"id":"cmpl-2","object":"text_completion","choices":[{"index":0,'
        '"text":"partial","token_ids":[7],"finish_reason":null}]}\n\n'
    )
    engines.queue("d0", (200, [first_chunk, HANG]))

    p2_task = asyncio.create_task(
        client.post("/v1/completions", json=PROMPT, headers={"x-narwhal-priority": "P2"})
    )
    await _wait_until(
        lambda: (
            len(router.preemptible_decodes) == 1
            and next(iter(router.preemptible_decodes.values()))[3].tokens >= 1
        )
    )

    p0_waiting = Request(rid="p0-urgent", input_len=200_000, phase=Phase.PREFILL, priority="P0")
    router.monitor.waiting[p0_waiting.rid] = p0_waiting
    assert router.controller.note_prefill_risk(p0_waiting, at=router._clock()) is True

    await urgent_control_once(router)
    p2_resp = await p2_task
    router.monitor.waiting.pop(p0_waiting.rid, None)

    assert p2_resp.status_code == 200
    body = p2_resp.json()
    assert body["choices"][0]["text"] == "partial"
    assert body["choices"][0]["finish_reason"] == "preempted"
    assert body["narwhal_resume"] == {
        "preempted": True,
        "generated_tokens": 1,
        "reason": "p0_urgent_demand",
    }
    assert journal()[0]["outcome"] == "preempted"


async def test_p0_preemption_does_not_lose_seat_to_queued_p1_and_works_on_chat_and_early_close(
    build, connect, make_config, engines, journal
):
    from narwhal.runtime.state import HANDOFF_COUNTERS

    assert "preempted" in HANDOFF_COUNTERS

    cfg = make_config(
        [("p0", Role.PREFILL), ("d0", Role.DECODE)],
        admission="predictive",
        serving=ServingPolicy(
            priority_header="x-narwhal-priority",
            queue_capacity=4,
            queue_timeout_s=5.0,
            p1_queue_capacity=2,
            p2_queue_capacity=2,
        ),
    )
    ProfileStore(cfg.profiles_path).put(dataclasses.replace(profile("d0"), decode_max_requests=1))
    app = build(cfg)
    router = app.state.router
    client = await connect(app)

    engines.queue("d0", (200, [HANG]))

    async def read_chat_until_done() -> tuple[int, list[str]]:
        async with client.stream(
            "POST",
            "/v1/chat/completions",
            json={
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 16,
                "stream": True,
            },
            headers={"x-narwhal-priority": "P2"},
        ) as resp:
            lines: list[str] = []
            async for line in resp.aiter_lines():
                if line:
                    lines.append(line)
                if line == "data: [DONE]":
                    break
            return resp.status_code, lines

    p2_task = asyncio.create_task(read_chat_until_done())
    await _wait_until(lambda: len(router.preemptible_decodes) == 1)

    p1_waiting = asyncio.create_task(
        client.post("/v1/completions", json=PROMPT, headers={"x-narwhal-priority": "P1"})
    )
    await _wait_until(lambda: len(router.monitor.instances["d0"].decode) == 1)

    p0_resp = await client.post("/v1/completions", json=PROMPT)
    p2_status, p2_lines = await p2_task
    p1_resp = await p1_waiting

    assert p0_resp.status_code == 200
    assert p2_status == 200
    assert p1_resp.status_code in (200, 429)
    payloads = [
        json.loads(line.removeprefix("data: "))
        for line in p2_lines
        if line.startswith("data: ") and line != "data: [DONE]"
    ]
    assert payloads[-1]["object"] == "chat.completion.chunk"
    assert payloads[-1]["choices"][0]["finish_reason"] == "preempted"
    assert payloads[-1]["narwhal_resume"]["generated_tokens"] == 0
    rows = {row["priority"]: row for row in journal() if row["priority"] in ("P0", "P2")}
    assert rows["P2"]["terminal"] == "preempted"
    assert rows["P0"]["terminal"] == "completed"


async def test_p0_preempts_p2_with_default_zero_queue_capacity_and_backfill_ejected_fails_fast(
    build, connect, make_config, engines
):
    cfg = make_config(
        [("p0", Role.PREFILL), ("p_backfill", Role.PREFILL), ("d0", Role.DECODE)],
        admission="open",
        serving=ServingPolicy(priority_header="x-narwhal-priority", queue_capacity=0),
    )
    cfg.engines = [
        EngineSpec("p0", "http://p0:8000", role=Role.PREFILL),
        EngineSpec("p_backfill", "http://p_backfill:8000", role=Role.PREFILL, backfill=True),
        EngineSpec("d0", "http://d0:8000", role=Role.DECODE),
    ]
    ProfileStore(cfg.profiles_path).put(dataclasses.replace(profile("d0"), decode_max_requests=1))
    app = build(cfg)
    router = app.state.router
    client = await connect(app)

    engines.queue("d0", (200, [HANG]))
    p2_task = asyncio.create_task(
        client.post("/v1/completions", json=PROMPT, headers={"x-narwhal-priority": "P2"})
    )
    await _wait_until(lambda: len(router.preemptible_decodes) == 1)

    p0_resp = await client.post("/v1/completions", json=PROMPT)
    p2_resp = await p2_task
    assert p0_resp.status_code == 200
    assert p2_resp.status_code == 200
    assert p2_resp.json()["choices"][0]["finish_reason"] == "preempted"

    router.scheduler.eject("p_backfill", "down")
    fast_fail = await client.post(
        "/v1/completions", json=PROMPT, headers={"x-narwhal-priority": "P2"}
    )
    assert fast_fail.status_code == 503
