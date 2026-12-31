"""Tests for serving requests while the router accepts two engine builds."""

from __future__ import annotations

import asyncio

import anyio
import httpx
import pytest

from narwhal.engines.prefix import CacheNamespace, block_identities
from narwhal.profiling.store import ProfileStore
from narwhal.runtime.lifecycle.builds import promote_build
from narwhal.runtime.transfer_refresh import refresh_consumers, refresh_idle_consumers
from narwhal.serving.policy import ServingPolicy
from narwhal.types import Phase, Request, Role

from ..conftest import CONTRACT
from .conftest import MODEL, profile

pytestmark = pytest.mark.anyio

PROMPT = {"prompt": "hi", "max_tokens": 4}


HOLDS = {
    "ejected": lambda scheduler: scheduler.eject("d0", "liveness"),
    "quarantined": lambda scheduler: scheduler.quarantine("d0", 60.0),
}


@pytest.mark.parametrize("hold", sorted(HOLDS))
@pytest.mark.parametrize(
    "queue", [{}, {"queue_capacity": 4, "queue_timeout_s": 5.0}], ids=["no-queue", "queue"]
)
async def test_decode_leg_retries_on_build_with_decode_engine(
    build, connect, make_config, engines, journal, two_builds, queue, hold
):
    fleet = [("p0", Role.PREFILL), ("p1", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE)]
    serving = ServingPolicy(retry_base_s=0.001, retry_cap_s=0.001, **queue)
    app = build(make_config(fleet, pin=True, serving=serving))
    router = app.state.router
    two_builds(router, ["p0", "d0"])
    client = await connect(app)
    held = asyncio.Event()
    engines.queue("p0", held)

    sent = asyncio.create_task(client.post("/v1/completions", json=PROMPT))
    await engines.arrived(1)
    HOLDS[hold](router.scheduler)
    held.set()
    response = await asyncio.wait_for(sent, 5)

    assert response.status_code == 200
    [row] = journal()
    assert (row["attempts"], row["prefill_iid"], row["decode_iid"]) == (2, "p1", "d1")
    assert row["attempt_failures"][0]["error_type"] == "NoBuildDecode"


async def test_retry_skips_build_whose_decode_engine_failed(
    build, connect, make_config, engines, journal, two_builds
):
    fleet = [("p0", Role.PREFILL), ("p1", Role.PREFILL), ("p2", Role.PREFILL)]
    fleet += [("d0", Role.DECODE), ("d1", Role.DECODE)]
    serving = ServingPolicy(retry_base_s=0.001, retry_cap_s=0.001)
    app = build(make_config(fleet, pin=True, serving=serving))
    two_builds(app.state.router, ["p0", "p1", "d0"])
    client = await connect(app)
    engines.queue("d0", (500, "boom"))

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 200
    [row] = journal()
    assert (row["attempts"], row["prefill_iid"], row["decode_iid"]) == (2, "p2", "d1")


async def test_queued_prefill_takes_build_once_its_decode_engine_returns(
    build, connect, make_config, journal, two_builds
):
    fleet = [("p0", Role.PREFILL), ("p1", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE)]
    serving = ServingPolicy(queue_capacity=4, queue_timeout_s=1.0)
    app = build(make_config(fleet, pin=True, serving=serving))
    router = app.state.router
    two_builds(router, ["p1", "d1"])
    router.scheduler.eject("p0", "liveness")
    switching = router.scheduler.availability.switching
    switching.add("d1")
    client = await connect(app)

    sent = asyncio.create_task(client.post("/v1/completions", json=PROMPT))
    await anyio.wait_all_tasks_blocked()
    switching.discard("d1")
    router.dispatcher.notify()
    response = await asyncio.wait_for(sent, 5)

    assert response.status_code == 200
    assert (journal()[0]["prefill_iid"], journal()[0]["decode_iid"]) == ("p1", "d1")


@pytest.mark.parametrize(
    ("pin", "ejected", "last"),
    [(True, "p0", "d1"), (False, "d1", "d0")],
    ids=["pinned", "unpinned"],
)
async def test_last_decode_engine_of_serving_build_stays_live(
    build, connect, make_config, two_builds, pin, ejected, last
):
    fleet = [("p0", Role.PREFILL), ("p1", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE)]
    app = build(make_config(fleet, pin=pin))
    router = app.state.router
    two_builds(router, ["p1", "d1"])
    router.scheduler.eject(ejected, "liveness")
    client = await connect(app)

    held = router.scheduler.quarantine(last, 60.0)
    response = await client.post("/v1/completions", json=PROMPT)

    assert (held, response.status_code) == (False, 200)


async def test_lone_unpinned_decode_engine_of_build_covers_quarantine(
    build, connect, make_config, journal, two_builds
):
    fleet = [("p0", Role.PREFILL), ("p1", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE)]
    app = build(make_config(fleet, pin=False))
    router = app.state.router
    two_builds(router, ["p1", "d1"])
    router.scheduler.eject("p1", "liveness")
    client = await connect(app)

    held = router.scheduler.quarantine("d0", 60.0)
    response = await client.post("/v1/completions", json=PROMPT)

    assert (held, response.status_code) == (True, 200)
    assert (journal()[0]["prefill_iid"], journal()[0]["decode_iid"]) == ("d1", "d1")


async def test_decode_seat_check_counts_build_of_prefill_engine(
    build, connect, make_config, journal, two_builds
):
    fleet = [("p0", Role.PREFILL), ("p1", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE)]
    app = build(make_config(fleet, pin=True, admission="predictive"))
    router = app.state.router
    two_builds(router, ["p1", "d1"])
    router.scheduler.eject("p0", "liveness")
    router.sequence_limits["d1"] = 1
    resident = Request("r0", 100, Phase.DECODE, prefill_instance="p1", wanted_len=4000)
    router.monitor.dispatched("d1", resident)
    client = await connect(app)

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 429
    assert journal()[0]["attempt_failures"][0]["reason"] == "slot_wait"


async def test_full_decode_engine_of_build_waits_for_its_seat(
    build, make_config, connect, engines, journal, two_builds
):
    four = (("p0", Role.PREFILL), ("p1", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE))
    app = build(make_config(four, pin=True))
    router = app.state.router
    two_builds(router, ["p1", "d1"])
    router.scheduler.eject("p1", "liveness")
    router.sequence_limits["d0"] = 1
    client = await connect(app)
    finish = asyncio.Event()
    engines.queue("d0", finish)
    body = {"model": MODEL, "prompt": "hi", "max_tokens": 4}

    first = asyncio.create_task(client.post("/v1/completions", json=body))
    await engines.arrived(2)
    second = asyncio.create_task(client.post("/v1/completions", json=body))
    await asyncio.wait_for(engines.arrived(4), 2)
    finish.set()
    replies = await asyncio.gather(first, second)

    assert [reply.status_code for reply in replies] == [200, 200]
    assert [row["decode_iid"] for row in journal()] == ["d0", "d0"]


async def test_leg_waits_for_first_seat_of_its_build(
    build, make_config, connect, engines, two_builds
):
    fleet = (("p0", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE), ("d2", Role.DECODE))
    cfg = make_config(fleet, pin=True)
    store = ProfileStore(cfg.profiles_path, load=False)
    for iid in ("p0", "d0", "d1"):
        store.put(profile(iid))
    app = build(cfg)
    router = app.state.router
    two_builds(router, ["d2"])
    router.sequence_limits.update(d0=1, d1=1)
    client = await connect(app)
    finish = asyncio.Event()
    engines.queue("d0", finish)
    engines.queue("d1", finish)
    sent = []

    for count, tokens in enumerate((400, 4, 4), 1):
        body = {"model": MODEL, "prompt": "hi", "max_tokens": tokens}
        sent.append(asyncio.create_task(client.post("/v1/completions", json=body)))
        await asyncio.wait_for(engines.arrived(2 * count), 2)
    finish.set()
    await asyncio.gather(*sent)

    assert [len(engines.legs(iid)) for iid in ("d0", "d1", "d2")] == [1, 2, 0]


@pytest.fixture
async def sglang_builds(build, connect, make_config, two_builds):
    """Router of an SGLang fleet whose p1 and d1 run the next build."""
    fleet = [("p0", Role.PREFILL), ("p1", Role.PREFILL)]
    fleet += [("d0", Role.DECODE), ("d1", Role.DECODE), ("d2", Role.DECODE)]
    app = build(make_config(fleet, backend="sglang", connector="mooncake"))
    two_builds(app.state.router, ["p1", "d1"])
    await connect(app)
    return app.state.router


@pytest.mark.parametrize("suspect", ["p1", "d1"])
async def test_inference_probe_pairs_suspect_within_its_build(sglang_builds, engines, suspect):
    router = sglang_builds

    router.verifier.start(suspect, "verify_inference")
    await asyncio.gather(*router.verifier.tasks)

    probed = {host for host, path, _ in engines.requests if path == "/v1/completions"}
    assert probed == {"p1", "d1"}


async def make_stale(router, engines, *paths: tuple[str, str]) -> None:
    """Refresh every decode engine, then make the path of each producer and consumer stale."""
    router.lifecycle_transport = httpx.MockTransport(engines.http)
    for inst in router.monitor.pool(Role.DECODE):
        engines.queue(f"{inst.iid}/pd_role_switch", *[(200, {"success": True})] * 2)
        assert await router.refresh_transfer_state(inst.iid) is None
    for producer, consumer in paths:
        router.note_handoff(producer, consumer)
        engines.queue(f"{producer}/pd_role_switch", (200, {"success": True}))
        assert await router.switch_role(producer, Role.PREFILL) is None
    engines.requests.clear()


@pytest.mark.parametrize(("producer", "refreshed"), [("p0", True), ("p1", False)])
async def test_transfer_refresh_skips_producer_of_other_build(
    sglang_builds, engines, producer, refreshed
):
    router = sglang_builds
    await make_stale(router, engines, (producer, "d0"))

    await refresh_idle_consumers(router)

    assert bool(engines.legs("d0")) is refreshed


async def test_transfer_refresh_holds_consumer_of_build_without_fresh_one(sglang_builds, engines):
    router = sglang_builds
    await make_stale(router, engines, ("p0", "d0"), ("p1", "d1"))
    for iid, legs in (("d0", 1), ("d1", 2)):
        resident = router.monitor.instances[iid].decode
        resident.update({f"{iid}-{n}": Request(f"{iid}-{n}", 8) for n in range(legs)})

    refresh_consumers(router)

    assert router.transfer_refresh.held == "d1"


async def test_transfer_refresh_keeps_last_decode_engine_of_serving_build(
    build, connect, make_config, engines, two_builds
):
    fleet = [("p0", Role.PREFILL), ("p1", Role.PREFILL), ("p2", Role.PREFILL)]
    fleet += [("d0", Role.DECODE), ("d1", Role.DECODE)]
    app = build(make_config(fleet, backend="sglang", connector="mooncake"))
    router = app.state.router
    two_builds(router, ["p1", "p2", "d1"])
    client = await connect(app)
    await make_stale(router, engines, ("p2", "d1"))
    for iid in ("p0", "p2"):
        router.scheduler.eject(iid, "liveness")
    router.transfer_refresh.waiting.add("p2")
    router.monitor.instances["d1"].decode["r0"] = Request("r0", 8)

    refresh_consumers(router)
    response = await client.post("/v1/completions", json=PROMPT)

    assert (router.transfer_refresh.held, response.status_code) == (None, 200)


def test_prefill_lending_slot_wait_counts_build_of_lender(build, make_config, two_builds, tmp_path):
    import dataclasses

    upgrade = dataclasses.replace(CONTRACT, engine_version="0.2")
    fleet = [
        ("p0", Role.PREFILL),
        ("d0", Role.DECODE),
        ("d2", Role.DECODE),
        ("p1", Role.PREFILL),
        ("d1", Role.DECODE),
        ("d3", Role.DECODE),
    ]
    cfg = make_config(fleet, serving=ServingPolicy(prefill_on_decode=True))
    store = ProfileStore(tmp_path / "profiles.json", load=False)
    for iid, _ in fleet:
        store.put(
            dataclasses.replace(
                profile(iid),
                decode_prefill_slowdown=0.01,
                decode_prefill_max_share=0.5,
                ttft_queue_b=0.0,
                ttft_queue_c=0.5,
            )
        )
    app = build(cfg)
    router = app.state.router
    two_builds(router, ["p1", "d1", "d3"], upgrade)
    for iid in ("p0", "p1"):
        router.monitor.dispatched(iid, Request(f"busy-{iid}", 8000, Phase.PREFILL))
    router.monitor.dispatched("d0", Request("busy-d0", 4000, Phase.PREFILL))
    for iid in ("d1", "d3"):
        router.sequence_limits[iid] = 1
        router.monitor.dispatched(
            iid, Request(f"hold-{iid}", 100, Phase.DECODE, prefill_instance="p1", wanted_len=4000)
        )

    chosen = router.scheduler.place(Request("arrival", 500, Phase.PREFILL))

    assert chosen is not None
    assert chosen.iid == "d2"


async def test_prefix_cache_matches_and_rechecks_each_build_under_its_contract(
    build, make_config, two_builds, attestation_key
):
    import dataclasses

    base = dataclasses.replace(CONTRACT, speculative_config="")
    upgrade = dataclasses.replace(base, engine_version="0.2")
    fleet = [("p0", Role.PREFILL), ("d0", Role.DECODE), ("p1", Role.PREFILL), ("d1", Role.DECODE)]
    app = build(make_config(fleet, engine_contract=base, attestation_key_path=attestation_key))
    router = app.state.router
    two_builds(router, ["p1", "d1"], upgrade)
    current_blocks = block_identities(
        CacheNamespace(MODEL, base.fingerprint()), [10, 11, 12, 13], 2
    )
    next_blocks = block_identities(
        CacheNamespace(MODEL, upgrade.fingerprint()), [10, 11, 12, 13], 2
    )
    view_p0 = router.residency.view("p0")
    view_p0.known, view_p0.block_size, view_p0.sequence = True, 2, 4
    view_p0.groups = {"0": ("full_attention", None, {current_blocks[0]})}
    view_p1 = router.residency.view("p1")
    view_p1.known, view_p1.block_size, view_p1.sequence = True, 2, 7
    view_p1.groups = {"0": ("full_attention", None, set(next_blocks))}

    count, cached, sequences, identities, source = await router.sizer.size(
        {"prompt": [10, 11, 12, 13, 14], "max_tokens": 4}
    )

    assert (count, source) == (5, "prompt")
    assert cached == {"p0": 2, "p1": 4}
    assert sequences == {"p0": 4, "p1": 7}
    request = Request(
        "r1",
        count,
        cached_tokens=dict(cached),
        cache_sequences=dict(sequences),
        cache_identities=identities,
    )
    view_p1.sequence = 8
    view_p1.groups = {"0": ("full_attention", None, {next_blocks[0]})}

    router.sizer.recheck_cache_evidence(request)

    assert request.cached_tokens == {"p0": 2, "p1": 2}
    assert request.cache_sequences == {"p0": 4, "p1": 8}

    router.builds.accept(upgrade, ["p0", "d0", "p1", "d1"])
    for iid in ("p0", "d0", "p1", "d1"):
        router.builds.record(iid, upgrade)
    promote_build(router)
    request.cache_checked_at = None

    router.sizer.recheck_cache_evidence(request)

    assert request.cached_tokens == {"p1": 2}


async def test_unpinned_current_decode_engine_prefills_when_next_build_has_no_live_decode(
    build, connect, make_config, journal, two_builds
):
    fleet = [("p0", Role.PREFILL), ("d0", Role.DECODE), ("p1", Role.PREFILL), ("d1", Role.DECODE)]
    app = build(make_config(fleet, pin=False))
    router = app.state.router
    two_builds(router, ["p1", "d1"])
    router.scheduler.drain("p0")
    router.scheduler.drain("d1")
    client = await connect(app)
    router.scheduler.availability.roles_bound = False

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 200
    [row] = journal()
    assert (row["prefill_iid"], row["decode_iid"]) == ("d0", "d0")


async def test_record_build_tracks_dep4_engine_on_next_build_in_mixed_parallel_fleet(
    build, make_config, attestation_key
):
    import dataclasses

    from narwhal.config import EngineSpec, HardwareSpec

    hw_tp2 = HardwareSpec("NVIDIA B200", 2, 2)
    hw_dep4 = HardwareSpec("NVIDIA B200", 4, 1, data_parallel=4, expert_parallel=True)
    base = dataclasses.replace(CONTRACT, speculative_config="", dp_size=0, ep_size=0, dwdp=None)
    upgrade = dataclasses.replace(base, engine_version="0.2")
    cfg = make_config(
        [("n1", Role.PREFILL), ("n2", Role.PREFILL), ("n3", Role.DECODE)],
        engine_contract=base,
        attestation_key_path=attestation_key,
    )
    cfg = dataclasses.replace(
        cfg,
        hardware=None,
        engines=[
            EngineSpec("n1", "http://n1:8001", Role.PREFILL, hardware=hw_tp2),
            EngineSpec("n2", "http://n2:8002", Role.PREFILL, hardware=hw_tp2),
            EngineSpec("n3", "http://n3:8003", Role.DECODE, pin=True, hardware=hw_dep4),
        ],
    )
    app = build(cfg)
    router = app.state.router
    router.builds.accept(upgrade, ["n1", "n2", "n3"])

    dep4_next = dataclasses.replace(upgrade, dp_size=4, ep_size=4)
    dep4_current = dataclasses.replace(base, dp_size=4, ep_size=4)

    router.record_build("n3", {"contract": dep4_next.fields()})
    assert "n3" in router.builds.on_next
    assert router.builds.build("n3") == "next"

    router.record_build("n3", {"contract": dep4_current.fields()})
    assert "n3" not in router.builds.on_next
    assert router.builds.build("n3") == "current"

    router.record_build("n1", {"contract": upgrade.fields()})
    router.record_build("n2", {"contract": upgrade.fields()})
    router.record_build("n3", {"contract": dep4_next.fields()})
    assert router.builds.on_next == {"n1", "n2", "n3"}

    promote_build(router)
    assert router.builds.current == upgrade
    assert router.builds.next is None
