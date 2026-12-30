"""Tests for speculative and MTP prefix-cache residency in request sizing."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from narwhal.engines.prefix import CacheNamespace, block_identities
from narwhal.runtime.lifecycle.builds import promote_build
from narwhal.types import Request, Role

from ..conftest import CONTRACT
from .conftest import MODEL

pytestmark = pytest.mark.anyio

PROMPT = {"prompt": [1, 2, 3, 4, 5, 6, 7, 8, 9], "max_tokens": 4}
TOKENS = PROMPT["prompt"]


def _seed_mtp_views(router: Any, iid: str, contract: Any, *, draft_blocks: int) -> None:
    """Seed `iid` with target (block_size=2) and MTP draft (block_size=4) cache groups."""
    ns = CacheNamespace(MODEL, contract.fingerprint())
    ids_2 = block_identities(ns, TOKENS[:-1], 2)
    ids_4 = block_identities(ns, TOKENS[:-1], 4)
    view = router.residency.view(iid)
    view.known = True
    view.block_size = 2
    view.sequence = 12
    view.groups = {
        "0": ("full_attention", None, set(ids_2)),
        "1": ("mtp", None, set(ids_4[:draft_blocks])),
    }
    view.group_block_sizes = {"0": 2, "1": 4}


async def test_mtp_compatible_contract_matches_multi_block_size_groups_and_rechecks_evictions(
    build, make_config, attestation_key
):
    contract = dataclasses.replace(
        CONTRACT,
        speculative_config='{"method": "qwen3_5_mtp", "num_speculative_tokens": 1}',
        speculative_cache_compatible=True,
    )
    app = build(
        make_config(
            [("p0", Role.PREFILL), ("d0", Role.DECODE)],
            engine_contract=contract,
            attestation_key_path=attestation_key,
        )
    )
    router = app.state.router
    _seed_mtp_views(router, "p0", contract, draft_blocks=2)

    count, cached, sequences, identities, source = await router.sizer.size(PROMPT)

    assert (count, source) == (9, "prompt")
    assert cached == {"p0": 8}
    assert sequences == {"p0": 12}

    # Evict the second draft block and recheck: cached credit drops to 4 tokens.
    request = Request(
        "r1",
        count,
        cached_tokens=dict(cached),
        cache_sequences=dict(sequences),
        cache_identities=identities,
    )
    _seed_mtp_views(router, "p0", contract, draft_blocks=1)
    router.residency.view("p0").sequence = 13

    router.sizer.recheck_cache_evidence(request)

    assert request.cached_tokens == {"p0": 4}
    assert request.cache_sequences == {"p0": 13}


@pytest.mark.parametrize(
    ("spec_cfg", "compatible"),
    [
        ('{"method": "ngram", "prompt_lookup_max": 4}', False),
        ('{"method": "draft_model", "model": "/draft"}', False),
        ('{"method": "mtp", "num_speculative_tokens": 1}', None),
        ("STANDALONE", False),
    ],
    ids=["ngram-false", "draft-model-false", "unattested-none", "sglang-standalone-false"],
)
async def test_incompatible_or_unattested_speculative_contract_falls_back_to_cold(
    build, make_config, attestation_key, spec_cfg, compatible
):
    contract = dataclasses.replace(
        CONTRACT,
        speculative_config=spec_cfg,
        speculative_cache_compatible=compatible,
    )
    app = build(
        make_config(
            [("p0", Role.PREFILL), ("d0", Role.DECODE)],
            engine_contract=contract,
            attestation_key_path=attestation_key,
        )
    )
    router = app.state.router
    _seed_mtp_views(router, "p0", contract, draft_blocks=2)

    count, cached, sequences, identities, source = await router.sizer.size(PROMPT)

    assert (count, cached, sequences, identities, source) == (9, {}, {}, {}, "prompt")


async def test_two_build_rollout_matches_only_speculative_cache_compatible_build(
    build, make_config, two_builds, attestation_key
):
    current = dataclasses.replace(
        CONTRACT,
        speculative_config='{"method": "ngram"}',
        speculative_cache_compatible=False,
    )
    upgraded = dataclasses.replace(
        CONTRACT,
        engine_version="0.35.0",
        speculative_config='{"method": "mtp", "num_speculative_tokens": 1}',
        speculative_cache_compatible=True,
    )
    fleet = [("p0", Role.PREFILL), ("d0", Role.DECODE), ("p1", Role.PREFILL), ("d1", Role.DECODE)]
    app = build(make_config(fleet, engine_contract=current, attestation_key_path=attestation_key))
    router = app.state.router
    two_builds(router, ["p1", "d1"], upgraded)
    _seed_mtp_views(router, "p0", current, draft_blocks=2)
    _seed_mtp_views(router, "p1", upgraded, draft_blocks=2)

    _, cached, _, _, _ = await router.sizer.size(PROMPT)

    assert cached == {"p1": 8}

    router.builds.accept(upgraded, ["p0", "d0", "p1", "d1"])
    for iid in ("p0", "d0", "p1", "d1"):
        router.builds.record(iid, upgraded)
    promote_build(router)
    _seed_mtp_views(router, "p0", upgraded, draft_blocks=1)

    _, cached_after, _, _, _ = await router.sizer.size(PROMPT)

    assert cached_after == {"p0": 4, "p1": 8}
