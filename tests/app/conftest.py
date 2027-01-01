"""Fixtures for the app tests: router answers, fleet sources and a stand-in for Node."""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from narwhal.app.fleets import Source

TOKEN = "ab" * 32


def answer(
    served: float = 10, prefill: tuple[str, ...] = ("n1",), **state: Any
) -> tuple[dict[str, Any], str]:
    """Router state and metrics of a fleet with one decode engine."""
    return (
        {"pools": {"prefill": list(prefill), "decode": ["n9"]}, **state},
        f"narwhal_served_total {served}\nnarwhal_output_tokens_total {served * 10}\n",
    )


@pytest.fixture
def source() -> Callable[..., Source]:
    """Build a fleet source with a router token."""

    def build(name: str = "a", tokens: tuple[str, ...] = (TOKEN,), port: int = 1) -> Source:
        return Source(name, f"/runs/{name}", f"http://127.0.0.1:{port}", tokens, "tiny", 8)

    return build


@pytest.fixture
def stand_in(tmp_path: Path) -> Callable[[str], Path]:
    """Write an executable that takes the place of Node and runs Python code."""

    def write(code: str) -> Path:
        path = tmp_path / "node"
        path.write_text(
            f"#!{sys.executable} -S\nimport json, os, sys\n"
            "reads = os.fdopen(int(os.environ['NARWHAL_APP_IN']))\n"
            "writes = os.fdopen(int(os.environ['NARWHAL_APP_OUT']), 'w', buffering=1)\n" + code
        )
        path.chmod(0o755)
        return path

    return write
