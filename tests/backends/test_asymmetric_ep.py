"""Tests for KV connector compatibility between pinned expert-parallel and unpinned engines."""

from __future__ import annotations

import pytest

from narwhal.backends import load as load_backend
from narwhal.engines.connector import EngineShape, transfer_pair_problems


@pytest.mark.parametrize(
    ("prefill", "decode", "kv_heads", "mla"),
    [
        pytest.param(
            EngineShape(2, 128, data_parallel=1, expert_parallel=False),
            EngineShape(1, 128, data_parallel=4, expert_parallel=True),
            8,
            False,
            id="vllm-tp2-to-dep4-gqa",
        ),
        pytest.param(
            EngineShape(1, 128, data_parallel=2, expert_parallel=True),
            EngineShape(1, 128, data_parallel=4, expert_parallel=True),
            8,
            False,
            id="vllm-dep2-to-dep4-gqa",
        ),
        pytest.param(
            EngineShape(8, 128, data_parallel=1, expert_parallel=False),
            EngineShape(1, 128, data_parallel=36, expert_parallel=True),
            8,
            False,
            id="vllm-tp8-to-dep36-gqa",
        ),
        pytest.param(
            EngineShape(8, 128, data_parallel=1, expert_parallel=False),
            EngineShape(1, 128, data_parallel=48, expert_parallel=True),
            1,
            True,
            id="vllm-tp8-to-dep48-mla",
        ),
        pytest.param(
            EngineShape(1, 128, data_parallel=8, expert_parallel=True),
            EngineShape(1, 128, data_parallel=36, expert_parallel=True),
            1,
            True,
            id="vllm-dep8-to-dep36-mla",
        ),
        pytest.param(
            EngineShape(1, 128, data_parallel=8, expert_parallel=True),
            EngineShape(1, 128, data_parallel=48, expert_parallel=True),
            128,
            False,
            id="vllm-dep8-to-dep48-gqa",
        ),
        pytest.param(
            EngineShape(2, 128, data_parallel=1, expert_parallel=False, dcp_size=1),
            EngineShape(4, 128, data_parallel=4, expert_parallel=True, dcp_size=2),
            2,
            False,
            id="vllm-tp2-to-dp4-tp4-dcp2",
        ),
    ],
)
def test_vllm_nixl_accepts_valid_asymmetric_wide_ep_pairs(prefill, decode, kv_heads, mla):
    kv = load_backend("vllm").connector("nixl")

    assert kv.transfer_pair_problem(prefill, decode, kv_heads=kv_heads, mla=mla) is None


@pytest.mark.parametrize(
    ("prefill", "decode", "kv_heads", "mla", "match"),
    [
        pytest.param(
            EngineShape(8, 128, data_parallel=1),
            EngineShape(3, 128, data_parallel=12, expert_parallel=True),
            24,
            False,
            "divide",
            id="indivisible-tp",
        ),
        pytest.param(
            EngineShape(8, 128, data_parallel=1),
            EngineShape(1, 128, data_parallel=36, expert_parallel=True),
            4,
            False,
            "KV heads",
            id="gqa-kv-heads-below-tp",
        ),
        pytest.param(
            EngineShape(4, 128, data_parallel=1),
            EngineShape(1, 128, data_parallel=4, expert_parallel=True),
            6,
            False,
            "divisible",
            id="gqa-kv-heads-indivisible",
        ),
        pytest.param(
            EngineShape(1, 64, data_parallel=2, expert_parallel=True),
            EngineShape(1, 128, data_parallel=4, expert_parallel=True),
            8,
            False,
            "equal block sizes",
            id="equal-kv-shards-mismatched-block",
        ),
        pytest.param(
            EngineShape(8, 128, data_parallel=1),
            EngineShape(1, 64, data_parallel=36, expert_parallel=True),
            8,
            False,
            "equal block sizes",
            id="larger-prefill-mismatched-block",
        ),
        pytest.param(
            EngineShape(2, 48, data_parallel=1),
            EngineShape(4, 128, data_parallel=2, expert_parallel=True),
            8,
            False,
            "multiple of prefill block size",
            id="smaller-prefill-non-multiple-block",
        ),
        pytest.param(
            EngineShape(4, 128, data_parallel=2, expert_parallel=True, dcp_size=2),
            EngineShape(6, 128, data_parallel=2, expert_parallel=True, dcp_size=3),
            12,
            False,
            "decode context-parallel size to divide",
            id="indivisible-dcp",
        ),
        pytest.param(
            EngineShape(2, 64, data_parallel=1, dcp_size=1),
            EngineShape(4, 128, data_parallel=4, expert_parallel=True, dcp_size=2),
            8,
            False,
            "equal block sizes when decode context parallelism",
            id="dcp-mismatched-block",
        ),
    ],
)
def test_vllm_nixl_rejects_incompatible_asymmetric_pairs(prefill, decode, kv_heads, mla, match):
    kv = load_backend("vllm").connector("nixl")

    problem = kv.transfer_pair_problem(prefill, decode, kv_heads=kv_heads, mla=mla)

    assert problem is not None
    assert match in problem


@pytest.mark.parametrize(
    ("prefill", "decode", "kv_heads", "mla"),
    [
        pytest.param(
            EngineShape(2, 64, data_parallel=1, expert_parallel=False),
            EngineShape(1, 64, data_parallel=4, expert_parallel=True),
            8,
            False,
            id="sglang-tp2-to-dep4",
        ),
        pytest.param(
            EngineShape(1, 64, data_parallel=2, expert_parallel=True),
            EngineShape(1, 64, data_parallel=4, expert_parallel=True),
            8,
            False,
            id="sglang-dep2-to-dep4",
        ),
        pytest.param(
            EngineShape(8, 64, data_parallel=1, expert_parallel=False),
            EngineShape(1, 64, data_parallel=36, expert_parallel=True),
            1,
            True,
            id="sglang-tp8-to-dep36-mla",
        ),
        pytest.param(
            EngineShape(1, 64, data_parallel=8, expert_parallel=True),
            EngineShape(1, 64, data_parallel=48, expert_parallel=True),
            128,
            False,
            id="sglang-dep8-to-dep48",
        ),
    ],
)
def test_sglang_mooncake_accepts_valid_asymmetric_wide_ep_pairs(prefill, decode, kv_heads, mla):
    kv = load_backend("sglang").connector("mooncake")

    assert kv.transfer_pair_problem(prefill, decode, kv_heads=kv_heads, mla=mla) is None


@pytest.mark.parametrize(
    ("prefill", "decode", "kv_heads", "mla", "match"),
    [
        pytest.param(
            EngineShape(2, 64, data_parallel=1),
            EngineShape(1, 1, data_parallel=4, expert_parallel=True),
            8,
            False,
            "equal page sizes",
            id="sglang-page-size-mismatch",
        ),
        pytest.param(
            EngineShape(8, 64, data_parallel=1),
            EngineShape(3, 64, data_parallel=12, expert_parallel=True),
            24,
            False,
            "divide",
            id="sglang-indivisible-tp",
        ),
        pytest.param(
            EngineShape(8, 64, data_parallel=1),
            EngineShape(1, 64, data_parallel=36, expert_parallel=True),
            4,
            False,
            "KV heads",
            id="sglang-gqa-kv-heads-exceeded",
        ),
        pytest.param(
            EngineShape(4, 64, data_parallel=1),
            EngineShape(1, 64, data_parallel=4, expert_parallel=True),
            6,
            False,
            "divisible",
            id="sglang-gqa-kv-heads-indivisible",
        ),
        pytest.param(
            EngineShape(2, 64, data_parallel=1, dcp_size=2),
            EngineShape(1, 64, data_parallel=4, expert_parallel=True, dcp_size=1),
            8,
            False,
            "decode context parallelism",
            id="sglang-dcp-rejected",
        ),
    ],
)
def test_sglang_mooncake_rejects_incompatible_asymmetric_pairs(
    prefill, decode, kv_heads, mla, match
):
    kv = load_backend("sglang").connector("mooncake")

    problem = kv.transfer_pair_problem(prefill, decode, kv_heads=kv_heads, mla=mla)

    assert problem is not None
    assert match in problem


def test_directional_pair_validation_allows_decode_pinned_wide_ep_consumer():
    kv = load_backend("vllm").connector("nixl")
    shapes = {
        "swing-1": EngineShape(2, 64, data_parallel=1),
        "swing-2": EngineShape(2, 64, data_parallel=1),
        "decode-ep": EngineShape(4, 128, data_parallel=4, expert_parallel=True),
    }

    assert transfer_pair_problems(kv, shapes, kv_heads=8)
    directed = [
        ("swing-1", "swing-2"),
        ("swing-2", "swing-1"),
        ("swing-1", "decode-ep"),
        ("swing-2", "decode-ep"),
    ]
    assert transfer_pair_problems(kv, shapes, pairs=directed, kv_heads=8) == []


def test_sglang_mooncake_rendezvous_and_directional_pairs_with_attn_dp():
    kv = load_backend("sglang").connector("mooncake")
    shapes = {
        "n1": EngineShape(1, 64, data_parallel=4, expert_parallel=True),
        "n2": EngineShape(2, 64, data_parallel=1),
        "n3": EngineShape(2, 64, data_parallel=1),
    }
    directed = [("n2", "n1"), ("n3", "n1"), ("n2", "n3"), ("n3", "n2")]
    assert transfer_pair_problems(kv, shapes, pairs=directed, kv_heads=8) == []
    producer = {
        "bootstrap": {"bootstrap_host": "192.0.2.10", "bootstrap_port": 8998},
        "args": ["--tp-size", "4", "--attn-dp-size=4", "--ep-size", "4"],
    }
    rooms = [kv.rendezvous(producer)["bootstrap_room"] for _ in range(4)]
    assert [room % 4 for room in rooms] == [0, 1, 2, 3]
