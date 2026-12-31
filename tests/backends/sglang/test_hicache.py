"""Tests for SGLang hierarchical KV cache launch options."""

from __future__ import annotations

from typing import Any

import pytest

from narwhal.backends import load
from narwhal.profiling.probe.warm import has_host_kv_tier

SERVE = {"model": "/model", "served_name": "m", "host": "0.0.0.0", "port": 8000}


def sglang_launcher() -> Any:
    """Return the SGLang engine launcher."""
    return load("sglang").engine_launcher()


@pytest.mark.parametrize(
    "extra_args",
    [
        ["--enable-hierarchical-cache"],
        ["--enable-hierarchical-cache", "--hicache-ratio", "2"],
        ["--enable-hierarchical-cache", "--hicache-ratio", "1.5"],
        ["--enable-hierarchical-cache", "--hicache-size", "64"],
        ["--enable-hierarchical-cache", "--hicache-size", "0"],
        [
            "--enable-hierarchical-cache",
            "--hicache-ratio",
            "2.0",
            "--hicache-io-backend",
            "kernel",
            "--hicache-mem-layout",
            "page_first",
            "--hicache-write-policy",
            "write_through",
        ],
    ],
)
def test_sglang_validate_runtime_accepts_hierarchical_cache_options(runtime, extra_args):
    record = runtime("sglang", extra_args=extra_args)
    launcher = sglang_launcher()

    launcher.validate_runtime(record)
    args, _ = launcher.serve(
        {"runtime": record, "tensor_parallel_size": 2},
        **SERVE,
        kv_events=None,
        evict_peers=False,
    )

    for item in extra_args:
        assert item in args
    assert has_host_kv_tier({"launch": {"args": args}}, None) is True


@pytest.mark.parametrize(
    ("extra_args", "problem"),
    [
        pytest.param(
            ["--enable-hierarchical-cache", "--hicache-ratio", "0"],
            "--hicache-ratio must be positive",
            id="zero-ratio",
        ),
        pytest.param(
            ["--enable-hierarchical-cache", "--hicache-ratio", "-1"],
            "--hicache-ratio must be positive",
            id="negative-ratio",
        ),
        pytest.param(
            ["--enable-hierarchical-cache", "--hicache-ratio", "nan"],
            "--hicache-ratio must be positive",
            id="nan-ratio",
        ),
        pytest.param(
            ["--enable-hierarchical-cache", "--hicache-ratio", "inf"],
            "--hicache-ratio must be positive",
            id="inf-ratio",
        ),
        pytest.param(
            ["--enable-hierarchical-cache", "--hicache-ratio", "abc"],
            "--hicache-ratio must be positive",
            id="non-numeric-ratio",
        ),
        pytest.param(
            ["--enable-hierarchical-cache", "--hicache-size", "-1"],
            "--hicache-size must be a nonnegative integer",
            id="negative-size",
        ),
        pytest.param(
            ["--enable-hierarchical-cache", "--hicache-size", "64.5"],
            "--hicache-size must be a nonnegative integer",
            id="fractional-size",
        ),
        pytest.param(
            ["--enable-hierarchical-cache", "--hicache-size", "nan"],
            "--hicache-size must be a nonnegative integer",
            id="nan-size",
        ),
        pytest.param(
            ["--enable-hierarchical-cache", "--hicache-size", "inf"],
            "--hicache-size must be a nonnegative integer",
            id="inf-size",
        ),
        pytest.param(
            ["--enable-hierarchical-cache", "--hicache-size", "abc"],
            "--hicache-size must be a nonnegative integer",
            id="non-numeric-size",
        ),
        pytest.param(
            ["--hicache-ratio", "2"],
            "--hicache-ratio requires --enable-hierarchical-cache",
            id="ratio-without-enable",
        ),
        pytest.param(
            ["--hicache-size", "64"],
            "--hicache-size requires --enable-hierarchical-cache",
            id="size-without-enable",
        ),
        pytest.param(
            ["--hicache-io-backend", "kernel"],
            "--hicache-io-backend requires --enable-hierarchical-cache",
            id="io-backend-without-enable",
        ),
        pytest.param(
            ["--hicache-mem-layout", "page_first"],
            "--hicache-mem-layout requires --enable-hierarchical-cache",
            id="mem-layout-without-enable",
        ),
        pytest.param(
            ["--hicache-write-policy", "write_through"],
            "--hicache-write-policy requires --enable-hierarchical-cache",
            id="write-policy-without-enable",
        ),
        pytest.param(
            ["--hicache-io-backend"],
            "unsupported or incomplete runtime option: --hicache-io-backend",
            id="missing-io-backend",
        ),
        pytest.param(
            ["--hicache-mem-layout"],
            "unsupported or incomplete runtime option: --hicache-mem-layout",
            id="missing-mem-layout",
        ),
        pytest.param(
            ["--hicache-write-policy"],
            "unsupported or incomplete runtime option: --hicache-write-policy",
            id="missing-write-policy",
        ),
        pytest.param(
            ["--enable-hierarchical-cache", "--enable-hierarchical-cache"],
            "repeats --enable-hierarchical-cache",
            id="repeated-flag",
        ),
        pytest.param(
            ["--enable-hierarchical-cache", "--hicache-ratio", "2", "--hicache-ratio", "3"],
            "repeats --hicache-ratio",
            id="repeated-ratio",
        ),
    ],
)
def test_sglang_validate_runtime_rejects_invalid_hierarchical_cache_options(
    runtime, extra_args, problem
):
    with pytest.raises(ValueError, match=problem):
        sglang_launcher().validate_runtime(runtime("sglang", extra_args=extra_args))


def test_sglang_validate_runtime_rejects_hierarchical_cache_without_prefix_caching(runtime):
    record = runtime(
        "sglang",
        prefix_caching=False,
        kv_events=False,
        extra_args=["--enable-hierarchical-cache"],
    )
    with pytest.raises(ValueError, match="--enable-hierarchical-cache requires prefix caching"):
        sglang_launcher().validate_runtime(record)
