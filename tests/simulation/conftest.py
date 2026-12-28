"""Fixtures for discrete-event virtual engine pool, prefix cache, and trace reader tests."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from narwhal.profiling.model import Profile
from narwhal.provenance import stamp
from narwhal.scheduling.control import SLO

BASE_PROFILE_FIELDS: dict[str, object] = {
    "ttft_a": 2.0e-10,
    "ttft_b": 4.0e-5,
    "ttft_c": 0.02,
    "tpot_slope": 1.0e-8,
    "tpot_request_slope": 1.0e-4,
    "tpot_intercept": 0.01,
    "kv_capacity_tokens": 65_536,
    "decode_min_requests": 1,
    "decode_max_requests": 8,
    "decode_min_kv_tokens": 64,
    "decode_max_kv_tokens": 49_152,
    "decode_fit_mape": 0.02,
    "decode_cv_mape": 0.03,
    "prefill_min_tokens": 64,
    "prefill_max_tokens": 16_384,
    "decode_min_output_tokens": 1,
    "decode_max_output_tokens": 512,
    "ttft_queue_b": 1.0e-6,
    "ttft_queue_c": 0.002,
}

WARM_PROFILE_FIELDS: dict[str, object] = {
    "cached_ttft_a": 1.0e-10,
    "cached_ttft_b": 4.0e-5,
    "cached_ttft_c": 0.01,
    "cached_ttft_d": 2.0e-6,
    "cached_cv_mape": 0.02,
    "cached_min_prefix_tokens": 64,
    "cached_max_prefix_tokens": 16_384,
    "cached_min_suffix_tokens": 1,
    "cached_max_suffix_tokens": 16_384,
}

SLOWDOWN_PROFILE_FIELDS: dict[str, object] = {
    "decode_prefill_slowdown": 0.6,
    "decode_prefill_max_share": 0.5,
}


@pytest.fixture(scope="session", autouse=True)
def build_stamp() -> None:
    """Provenance stamp computed once for the test session."""
    stamp()


@pytest.fixture
def make_sim_profile() -> Callable[..., Profile]:
    """Builder for measured engine profiles with optional warm-prefix and slowdown fits."""

    def build(
        iid: str = "card",
        *,
        warm: bool = True,
        slowdown: bool = True,
        **overrides: object,
    ) -> Profile:
        fields = dict(BASE_PROFILE_FIELDS)
        if warm:
            fields.update(WARM_PROFILE_FIELDS)
        if slowdown:
            fields.update(SLOWDOWN_PROFILE_FIELDS)
        fields.update(overrides)
        return Profile(iid=iid, **fields)  # type: ignore[arg-type]

    return build


@pytest.fixture
def default_slo() -> SLO:
    """Default TTFT and TPOT targets for simulation tests."""
    return SLO(ttft_s=2.0, tpot_s=0.04)
