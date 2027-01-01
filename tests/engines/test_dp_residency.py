"""Tests for multi-DP KV event decoding, merged residency indexing, and ZMQ feeds."""

from __future__ import annotations

import msgpack
import pytest
import zmq

from narwhal.backends.sglang.kv_events import SglangKvEvents
from narwhal.backends.vllm.kv_events import VllmKvEvents
from narwhal.deployment.attestation_contract.sidecar import residency_arguments
from narwhal.engines.attestation import EngineIdentity
from narwhal.engines.kv_events import CacheCleared, RemovedBlocks, StoredBlocks
from narwhal.engines.prefix import CacheNamespace, block_identities
from narwhal.engines.residency import DpResidencyIndex
from narwhal.engines.residency_feed import ResidencyFeed, dp_endpoint
from narwhal.engines.residency_state import ResidencyState

END = (-1).to_bytes(8, "big", signed=True)
ENGINE = EngineIdentity("0.34.0", 1500.0)


def stored_event(block_hash: int, tokens: tuple[int, ...], *, size: int = 2) -> StoredBlocks:
    """Build a root StoredBlocks event."""
    return StoredBlocks((block_hash,), None, tokens, size)


def test_kv_events_decode_batch_with_rank_extracts_dp_rank():
    item = {
        "type": "BlockStored",
        "block_hashes": [11],
        "parent_block_hash": None,
        "token_ids": [1, 2],
        "block_size": 2,
    }
    vllm_events, vllm_rank = VllmKvEvents().decode_batch_with_rank(msgpack.packb([1.0, [item], 3]))
    sg_events, sg_rank = SglangKvEvents().decode_batch_with_rank(msgpack.packb([1.0, [item], 1]))
    legacy_events, legacy_rank = VllmKvEvents().decode_batch_with_rank(msgpack.packb([1.0, [item]]))

    assert (len(vllm_events), vllm_rank) == (1, 3)
    assert (len(sg_events), sg_rank) == (1, 1)
    assert (len(legacy_events), legacy_rank) == (1, None)

    with pytest.raises(ValueError, match="dp_rank"):
        VllmKvEvents().decode_batch_with_rank(msgpack.packb([1.0, [item], -1]))


def test_dp_residency_index_merges_independent_dp_rank_sequences_and_clears():
    index = DpResidencyIndex("m", "t", dp_size=2)
    shared = stored_event(10, (1, 2))
    only_r0 = stored_event(11, (3, 4))
    only_r1 = stored_event(12, (5, 6))

    index.apply_rank(0, 0, [shared, only_r0])
    assert index.snapshot()["known"] is False

    index.apply_rank(1, 0, [shared, only_r1])
    snap = index.snapshot()
    assert snap["known"] is True
    assert snap["sequence"] == 1
    expected_shared = block_identities(CacheNamespace("m", "t"), [1, 2], 2)[0].hex()
    expected_r0 = block_identities(CacheNamespace("m", "t"), [3, 4], 2)[0].hex()
    expected_r1 = block_identities(CacheNamespace("m", "t"), [5, 6], 2)[0].hex()
    assert set(snap["groups"][0]["identities"]) == {expected_shared, expected_r0, expected_r1}

    index.apply_rank(0, 1, [CacheCleared()])
    after_clear = index.snapshot()
    assert after_clear["known"] is True
    assert set(after_clear["groups"][0]["identities"]) == {expected_shared, expected_r1}

    delta = index.changes_after(1)
    assert delta is not None
    assert delta.sequence == 2
    assert delta.changes[0]["groups"]["None"]["removed"] == [expected_r0]
    assert delta.changes[0]["groups"]["None"]["stored"] == []

    index.apply_rank(1, 1, [RemovedBlocks((10,))])
    final = index.snapshot()
    assert set(final["groups"][0]["identities"]) == {expected_r1}


def test_dp_residency_index_isolates_page_runs_and_persists_state(tmp_path):
    index = DpResidencyIndex("m", "t", dp_size=2, min_block_tokens=4)
    r0_a = StoredBlocks((1,), None, (1, 2), 2)
    r0_b = StoredBlocks((2,), 1, (3, 4), 2)
    r1_a = StoredBlocks((1,), None, (9, 8), 2)
    r1_b = StoredBlocks((2,), 1, (7, 6), 2)

    index.apply_rank(0, 0, [r0_a, r0_b])
    index.apply_rank(1, 0, [r1_a, r1_b])

    state = ResidencyState(tmp_path / "dp-residency.msgpack", ENGINE)
    state.save(index)
    restored = DpResidencyIndex("m", "t", dp_size=2, min_block_tokens=4)
    assert state.restore(restored) is True
    assert restored.snapshot()["groups"] == index.snapshot()["groups"]


def test_dp_endpoint_offsets_ipc_and_tcp_endpoints():
    assert dp_endpoint("ipc:///tmp/narwhal/events.sock", 0) == "ipc:///tmp/narwhal/events.sock"
    assert dp_endpoint("ipc:///tmp/narwhal/events.sock", 2) == "ipc:///tmp/narwhal/events.sock_dp2"
    assert dp_endpoint("tcp://127.0.0.1:5557", 0) == "tcp://127.0.0.1:5557"
    assert dp_endpoint("tcp://127.0.0.1:5557", 3) == "tcp://127.0.0.1:5560"


def test_residency_feed_replays_and_merges_multiple_dp_rank_endpoints(tmp_path):
    context = zmq.Context()
    replay_base = f"ipc://{tmp_path / 'replay.sock'}"
    pub_base = f"ipc://{tmp_path / 'events.sock'}"
    routers = []
    try:
        for rank in range(2):
            router = context.socket(zmq.ROUTER)
            router.setsockopt(zmq.LINGER, 0)
            router.bind(dp_endpoint(replay_base, rank))
            routers.append(router)
        index = DpResidencyIndex("m", "t", dp_size=2)
        feed = ResidencyFeed(
            index,
            pub_base,
            replay_base,
            decoder=VllmKvEvents(),
            replay_timeout_s=0.5,
            dp_size=2,
        )
        feed.start()
        for rank, router in enumerate(routers):
            assert router.poll(900)
            peer, _, start = router.recv_multipart()
            assert int.from_bytes(start, "big") == 0
            item = {
                "type": "BlockStored",
                "block_hashes": [100 + rank],
                "parent_block_hash": None,
                "token_ids": [rank + 1, rank + 2],
                "block_size": 2,
            }
            payload = msgpack.packb([1.0, [item], rank])
            router.send_multipart([peer, b"", (0).to_bytes(8, "big"), payload])
            router.send_multipart([peer, b"", END, b""])
        feed.stop()
    finally:
        for router in routers:
            router.close()
        context.term()

    snap = index.snapshot()
    assert snap["known"] is True
    assert len(snap["groups"][0]["identities"]) == 2


def test_residency_feed_replays_and_subscribes_multi_dp_over_loopback_tcp():
    import socket
    import threading

    def reserve_contiguous_ports(count: int) -> int:
        # Probe a small range above 31000 so contiguous pub+replay ports are free.
        for base in range(31200, 32000, count):
            sockets = []
            try:
                for offset in range(count):
                    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    sock.bind(("127.0.0.1", base + offset))
                    sockets.append(sock)
                return base
            except OSError:
                continue
            finally:
                for sock in sockets:
                    sock.close()
        raise RuntimeError("could not reserve contiguous loopback TCP ports")

    base = reserve_contiguous_ports(4)
    pub_base = f"tcp://127.0.0.1:{base}"
    replay_base = f"tcp://127.0.0.1:{base + 2}"
    context = zmq.Context()
    pubs = []
    routers = []
    live_applied = threading.Event()

    class NotifyingIndex(DpResidencyIndex):
        def apply_rank(self, dp_rank, sequence, events):
            super().apply_rank(dp_rank, sequence, events)
            if dp_rank == 1 and sequence == 1:
                live_applied.set()

    try:
        for rank in range(2):
            pub = context.socket(zmq.XPUB)
            pub.setsockopt(zmq.LINGER, 0)
            pub.bind(dp_endpoint(pub_base, rank))
            pubs.append(pub)
            router = context.socket(zmq.ROUTER)
            router.setsockopt(zmq.LINGER, 0)
            router.bind(dp_endpoint(replay_base, rank))
            routers.append(router)
        index = NotifyingIndex("m", "t", dp_size=2)
        feed = ResidencyFeed(
            index,
            pub_base,
            replay_base,
            decoder=VllmKvEvents(),
            replay_timeout_s=0.5,
            poll_s=0.05,
            dp_size=2,
        )
        feed.start()
        for pub in pubs:
            assert pub.poll(900)
            assert pub.recv() == b"\x01"
        for rank, router in enumerate(routers):
            assert router.poll(900)
            peer, _, start = router.recv_multipart()
            assert int.from_bytes(start, "big") == 0
            item = {
                "type": "BlockStored",
                "block_hashes": [200 + rank],
                "parent_block_hash": None,
                "token_ids": [10 + rank, 20 + rank],
                "block_size": 2,
            }
            payload = msgpack.packb([1.0, [item], rank])
            router.send_multipart([peer, b"", (0).to_bytes(8, "big"), payload])
            router.send_multipart([peer, b"", END, b""])
        live_item = {
            "type": "BlockStored",
            "block_hashes": [301],
            "parent_block_hash": None,
            "token_ids": [31, 32],
            "block_size": 2,
        }
        live_payload = msgpack.packb([2.0, [live_item], 1])
        pubs[1].send_multipart([b"kv", (1).to_bytes(8, "big"), live_payload])
        assert live_applied.wait(timeout=2.0)
        feed.stop()
    finally:
        for sock in (*pubs, *routers):
            sock.close()
        context.term()

    snap = index.snapshot()
    assert snap["known"] is True
    assert len(snap["groups"][0]["identities"]) == 3


def test_sidecar_residency_arguments_pass_dp_size_when_above_one(tmp_path):
    plan = {
        "engine": "vllm",
        "args": [
            "--served-model-name",
            "m",
            "--tensor-parallel-size",
            "2",
            "--data-parallel-size",
            "4",
        ],
        "kv_events": {"socket_dir": "/tmp/kv"},
    }
    checked = {"prefix_caching": True, "kv_events": {"endpoint": "ipc:///tmp/kv/events.sock"}}

    args = residency_arguments(plan, checked, tmp_path)

    assert "--dp-size" in args
    assert args[args.index("--dp-size") + 1] == "4"


def test_dp_residency_mark_empty_retains_replayed_blocks_from_other_ranks():
    index = DpResidencyIndex("m", "t", dp_size=2)
    r0_block = stored_event(10, (1, 2))
    r1_later = stored_event(20, (3, 4))
    expected_r0 = block_identities(CacheNamespace("m", "t"), [1, 2], 2)
    expected_r1 = block_identities(CacheNamespace("m", "t"), [3, 4], 2)

    index.apply_rank(0, 0, [r0_block])
    assert index.known is False

    # Rank 1 finishes replay with no events; transitioning known False -> True must keep rank 0.
    index.mark_empty(1)
    assert index.known is True
    snap = index.snapshot()
    assert snap["known"] is True
    assert snap["sequence"] == 0
    assert snap["groups"][0]["identities"] == [expected_r0[0].hex()]
    assert index.cached_prefix_blocks(expected_r0) == 1
    assert index.cached_prefix_tokens({2: expected_r0}) == 2
    assert index.cached_prefix_tiers({2: expected_r0}) == (2, 0)

    # Subsequent deltas build cleanly on top of the retained rank-0 blocks.
    index.apply_rank(1, 0, [r1_later])
    delta = index.changes_after(0)
    assert delta is not None
    assert delta.sequence == 1
    assert delta.changes[0]["groups"]["None"]["stored"] == [expected_r1[0].hex()]
    assert set(index.snapshot()["groups"][0]["identities"]) == {
        expected_r0[0].hex(),
        expected_r1[0].hex(),
    }


def test_asymmetric_tp2_and_dep4_engines_share_cache_namespace_tokenizer_hash():
    from narwhal.config import EngineContract

    shared = EngineContract(
        engine_version="0.34.0",
        model_architecture="DeepseekV3ForCausalLM",
        model_dtype="bfloat16",
        kv_heads=1,
        head_size=576,
        hidden_layers=61,
        attention_backend="triton",
        kv_cache_dtype="fp8_e4m3",
        connector="mooncake",
        mla=True,
    )
    tp2 = shared
    dep4 = EngineContract(**{**shared.fields(), "dp_size": 4, "ep_size": 4})

    ns_shared = CacheNamespace("deepseek-v3", shared.residency_fingerprint())
    ns_tp2 = CacheNamespace("deepseek-v3", tp2.residency_fingerprint())
    ns_dep4 = CacheNamespace("deepseek-v3", dep4.residency_fingerprint())

    assert ns_tp2.tokenizer == ns_dep4.tokenizer == ns_shared.tokenizer
    assert dep4.fingerprint() != tp2.fingerprint()
    assert (
        block_identities(ns_tp2, [10, 20, 30, 40], 2)
        == block_identities(ns_dep4, [10, 20, 30, 40], 2)
        == block_identities(ns_shared, [10, 20, 30, 40], 2)
    )
