"""Tests for the router view of the prefix cache blocks on each engine."""

from __future__ import annotations

from dataclasses import replace

import httpx
import pytest

from narwhal.config import EngineSpec
from narwhal.runtime.residency import ResidencySubscriptions

A, B, C = bytes([1]) * 4, bytes([2]) * 4, bytes([3]) * 4
SIDECAR = "http://e0:8010"


def snapshot(sequence=5, epoch="ep-1", blocks=(A, B)) -> dict:
    """Residency snapshot of a sidecar with one group of blocks."""
    return {
        "epoch": epoch,
        "process_start_time_seconds": 1500.0,
        "sequence": sequence,
        "block_size": 16,
        "known": True,
        "reason": "synchronized",
        "groups": [
            {"group": "0", "kind": "full_attention", "identities": [b.hex() for b in blocks]}
        ],
    }


def events(changes, epoch="ep-1") -> dict:
    """Residency events answer of a sidecar."""
    return {"epoch": epoch, "block_size": 16, "changes": changes}


def change(sequence, stored=(), removed=(), cleared=False) -> dict:
    """One cache change of group 0."""
    delta = {"stored": [b.hex() for b in stored], "removed": [b.hex() for b in removed]}
    return {"sequence": sequence, "cleared": cleared, "groups": {"0": delta}}


class Sidecar:
    """Fake attestation sidecar that serves scripted answers and records the paths."""

    def __init__(self) -> None:
        self.answers: list[httpx.Response | Exception] = []
        self.paths: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Serve the next scripted answer and record the path."""
        self.paths.append(request.url.path)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def sidecar() -> Sidecar:
    """Fake sidecar with no answers scripted."""
    return Sidecar()


@pytest.fixture
def sidecar_client(sidecar):
    """HTTP client whose requests reach the fake sidecar."""
    return httpx.AsyncClient(transport=httpx.MockTransport(sidecar))


@pytest.fixture
def spec() -> EngineSpec:
    """Engine e0 with an attestation sidecar."""
    return EngineSpec("e0", "http://e0:8000", attestation_url=f"{SIDECAR}/v1/attestation")


@pytest.fixture
def views(spec) -> ResidencySubscriptions:
    """Residency views of engine e0."""
    return ResidencySubscriptions([spec])


def test_a_new_engine_starts_cold(views):
    assert views.snapshot()["e0"] == {
        "known": False,
        "reason": "not yet synchronized",
        "epoch": None,
        "sequence": None,
        "block_size": None,
        "resident_blocks": {},
        "host_known": False,
        "host_reason": "not yet synchronized",
        "host_block_size": None,
        "host_pool": None,
        "host_resident_blocks": {},
        "resyncs": 0,
    }
    assert views.view("e0").cached_prefix_blocks([A]) == 0


@pytest.mark.anyio
async def test_refresh_takes_a_snapshot_and_prices_the_resident_prefix(
    views, sidecar, sidecar_client
):
    sidecar.answers.append(httpx.Response(200, json=snapshot()))

    await views.refresh(sidecar_client)

    assert sidecar.paths == ["/v1/residency"]
    assert views.snapshot()["e0"]["resident_blocks"] == {"0": 2}
    assert views.block_sizes() == {16}
    cached, sequences, matched = views.match({16: [A, B, C]})
    assert (cached, sequences, matched) == ({"e0": 32}, {"e0": 5}, {16: [A, B]})
    assert views.match({16: [A]}, engines=["other"]) == ({}, {}, {})


@pytest.mark.anyio
async def test_refresh_follows_ordered_changes_after_a_snapshot(views, sidecar, sidecar_client):
    sidecar.answers += [
        httpx.Response(200, json=snapshot()),
        httpx.Response(200, json=events([change(6, stored=[C], removed=[B])])),
    ]

    await views.refresh(sidecar_client)
    await views.refresh(sidecar_client)

    view = views.view("e0")
    assert (view.sequence, view.resyncs) == (6, 1)
    assert view.groups["0"][2] == {A, C}
    assert sidecar.paths[-1] == "/v1/residency/events"


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(httpx.Response(410), id="changes-expired"),
        pytest.param(httpx.Response(200, json=events([], epoch="ep-2")), id="new-epoch"),
        pytest.param(httpx.Response(200, json=events([change(8)])), id="sequence-gap"),
    ],
)
@pytest.mark.anyio
async def test_refresh_takes_a_new_snapshot_after_lost_changes(
    views, sidecar, sidecar_client, answer
):
    sidecar.answers += [
        httpx.Response(200, json=snapshot()),
        answer,
        httpx.Response(200, json=snapshot(sequence=9, blocks=[C])),
    ]

    await views.refresh(sidecar_client)
    await views.refresh(sidecar_client)

    view = views.view("e0")
    assert (view.sequence, view.resyncs, view.groups["0"][2]) == (9, 2, {C})


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        pytest.param(httpx.Response(404), "engine does not publish cache events", id="no-events"),
        pytest.param(httpx.Response(500), "residency refresh failed: HTTP 500", id="server-error"),
        pytest.param(
            httpx.ConnectError("down"), "residency refresh failed: ConnectError", id="down"
        ),
    ],
)
@pytest.mark.anyio
async def test_a_failed_refresh_leaves_the_engine_cold_with_a_reason(
    views, sidecar, sidecar_client, answer, reason
):
    sidecar.answers += [httpx.Response(200, json=snapshot()), answer]
    await views.refresh(sidecar_client)
    sidecar.answers.insert(0, httpx.Response(410))

    await views.refresh(sidecar_client)

    assert (views.view("e0").known, views.view("e0").reason) == (False, reason)


@pytest.mark.anyio
async def test_an_engine_without_a_sidecar_stays_cold(sidecar_client):
    views = ResidencySubscriptions([EngineSpec("e1", "http://e1:8000")])

    await views.refresh(sidecar_client)

    assert views.view("e1").reason == "engine has no attestation sidecar"


@pytest.mark.anyio
async def test_sync_drops_a_removed_engine_and_restarts_a_replaced_one(
    views, spec, sidecar, sidecar_client
):
    sidecar.answers.append(httpx.Response(200, json=snapshot()))
    await views.refresh(sidecar_client)

    views.sync([replace(spec, url="http://e0:9000"), EngineSpec("e1", "http://e1:8000")])

    assert sorted(views.views) == ["e0", "e1"]
    assert not views.view("e0").known
    views.sync([EngineSpec("e1", "http://e1:8000")])
    assert sorted(views.views) == ["e1"]


@pytest.mark.anyio
async def test_refresh_tracks_per_group_block_sizes_and_draft_evictions(
    views, sidecar, sidecar_client
):
    D, E, F = bytes([4]) * 4, bytes([5]) * 4, bytes([6]) * 4
    X, Y = bytes([10]) * 4, bytes([11]) * 4
    multi_snap = {
        "epoch": "ep-mtp",
        "process_start_time_seconds": 1500.0,
        "sequence": 10,
        "block_size": 16,
        "known": True,
        "reason": "synchronized",
        "groups": [
            {
                "group": 0,
                "kind": "full_attention",
                "sliding_window": None,
                "block_size": 16,
                "identities": [b.hex() for b in (A, B, C, D)],
            },
            {
                "group": 1,
                "kind": "mtp",
                "sliding_window": None,
                "block_size": 32,
                "identities": [b.hex() for b in (X, Y)],
            },
        ],
    }
    evict_draft = {
        "epoch": "ep-mtp",
        "block_size": 16,
        "changes": [
            {
                "sequence": 11,
                "cleared": False,
                "groups": {
                    "1": {
                        "kind": "mtp",
                        "sliding_window": None,
                        "block_size": 32,
                        "stored": [],
                        "removed": [Y.hex()],
                    }
                },
            }
        ],
    }
    sidecar.answers += [
        httpx.Response(200, json=multi_snap),
        httpx.Response(200, json=evict_draft),
    ]

    await views.refresh(sidecar_client)
    assert views.block_sizes() == {16, 32}
    cached, sequences, matched = views.match({16: [A, B, C, D, E], 32: [X, Y, F]})
    assert (cached, sequences) == ({"e0": 64}, {"e0": 10})
    assert matched == {16: [A, B, C, D], 32: [X, Y]}

    await views.refresh(sidecar_client)
    cached2, sequences2, matched2 = views.match({16: [A, B, C, D, E], 32: [X, Y, F]})
    assert (cached2, sequences2) == ({"e0": 32}, {"e0": 11})
    assert matched2 == {16: [A, B], 32: [X]}


@pytest.mark.anyio
async def test_shared_host_pool_shares_blocks_across_engines_and_role_switches():
    D = bytes([4]) * 4
    s0, s1 = Sidecar(), Sidecar()
    e0_snap = {
        "epoch": "ep-e0",
        "process_start_time_seconds": 1500.0,
        "sequence": 4,
        "block_size": 16,
        "known": True,
        "reason": "complete event history",
        "groups": [],
        "host_known": True,
        "host_reason": "complete event history",
        "host_block_size": 16,
        "host_pool": "rack-c2c",
        "host_groups": [
            {
                "group": 0,
                "kind": "full_attention",
                "sliding_window": None,
                "block_size": 16,
                "pool": "rack-c2c",
                "identities": [b.hex() for b in (A, B, C)],
            }
        ],
    }
    e1_snap = {
        "epoch": "ep-e1",
        "process_start_time_seconds": 1501.0,
        "sequence": 2,
        "block_size": 16,
        "known": True,
        "reason": "complete event history",
        "groups": [
            {
                "group": 0,
                "kind": "full_attention",
                "sliding_window": None,
                "block_size": 16,
                "identities": [A.hex()],
            }
        ],
        "host_known": True,
        "host_reason": "complete event history",
        "host_block_size": 16,
        "host_pool": "rack-c2c",
        "host_groups": [],
    }
    e0_evict = {
        "epoch": "ep-e0",
        "block_size": 16,
        "host_known": True,
        "host_reason": "complete event history",
        "host_block_size": 16,
        "changes": [
            {
                "sequence": 5,
                "cleared": False,
                "groups": {},
                "host_cleared": False,
                "host_groups": {
                    "0": {
                        "kind": "full_attention",
                        "sliding_window": None,
                        "block_size": 16,
                        "pool": "rack-c2c",
                        "stored": [],
                        "removed": [C.hex()],
                    }
                },
            }
        ],
    }
    e1_noop = {
        "epoch": "ep-e1",
        "block_size": 16,
        "host_known": True,
        "host_reason": "complete event history",
        "host_block_size": 16,
        "changes": [],
    }
    s0.answers += [httpx.Response(200, json=e0_snap), httpx.Response(200, json=e0_evict)]
    s1.answers += [httpx.Response(200, json=e1_snap), httpx.Response(200, json=e1_noop)]

    def dispatch(request: httpx.Request) -> httpx.Response:
        return s0(request) if request.url.host == "e0" else s1(request)

    specs = [
        EngineSpec("e0", "http://e0:8000", attestation_url="http://e0:8010/v1/attestation"),
        EngineSpec("e1", "http://e1:8000", attestation_url="http://e1:8010/v1/attestation"),
    ]
    views = ResidencySubscriptions(specs)
    client = httpx.AsyncClient(transport=httpx.MockTransport(dispatch))

    await views.refresh(client)
    tiered, seqs, matched = views.match({16: [A, B, C, D]}, engines=["e1"], tiers=True)
    assert tiered == {"e1": (16, 32)}
    assert seqs == {"e1": 2}
    assert matched == {16: [A, B, C]}
    assert views.snapshot()["e0"]["host_resident_blocks"] == {"0": 3}
    assert views.snapshot()["e0"]["host_pool"] == "rack-c2c"

    await views.refresh(client)
    tiered2, _, matched2 = views.match({16: [A, B, C, D]}, engines=["e1"], tiers=True)
    assert tiered2 == {"e1": (16, 16)}
    assert matched2 == {16: [A, B]}


def test_match_tiers_retains_distinct_host_block_size_and_isolates_pools():
    specs = [
        EngineSpec("e0", "http://e0:8000", attestation_url="http://e0:8010/v1/attestation"),
        EngineSpec("e1", "http://e1:8000", attestation_url="http://e1:8010/v1/attestation"),
        EngineSpec("e2", "http://e2:8000", attestation_url="http://e2:8010/v1/attestation"),
    ]
    views = ResidencySubscriptions(specs)
    v0, v1, v2 = views.view("e0"), views.view("e1"), views.view("e2")
    for v in (v0, v1, v2):
        v.known = True
        v.host_known = True
        v.block_size = 16
        v.host_block_size = 32
        v.sequence = 1
    v0.host_pool = "rack-a"
    v1.host_pool = "rack-b"
    v2.host_pool = None
    v0.groups = {"0": ("full_attention", None, {A, B})}
    v0.group_block_sizes = {"0": 16}

    ids = {16: [A, B], 32: [C]}
    tiered, _, matched = views.match(ids, engines=["e0"], tiers=True)
    assert tiered == {"e0": (32, 0)}
    assert 32 in matched
    assert matched[32] == [C]

    v0.groups = {"0": ("full_attention", None, set())}
    v0.host_groups = {"0": ("full_attention", None, {C})}
    v0.host_group_block_sizes = {"0": 32}
    v0.host_group_pools = {"0": "rack-a"}
    rechecked, _, _ = views.match(matched, engines=["e0", "e1", "e2"], tiers=True)
    assert rechecked == {"e0": (0, 32)}
