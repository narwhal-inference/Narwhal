"""Run the tests of the Ink screens, with sparkline cases from the Python view."""

from __future__ import annotations

import json
import os
import random
import subprocess
from pathlib import Path

import pytest

from narwhal.app import host, look, node
from narwhal.dev import watch

UI = Path(host.__file__).with_name("ui")


def sparkline_cases():
    """Reference sparkline inputs and Python `watch.trend` outputs for UI parity tests."""
    rng = random.Random(1)
    series = [[], [None], [0, 0], [5], [1, 100], [1, 2, 90], [0, 0, 0, 0, 7], [3] * 9 + [400]]
    series += [
        [rng.choice([None, rng.random() * 10 ** rng.randint(-3, 3)]) for _ in range(size)]
        for size in range(3, 60)
    ]
    return [
        {"values": values, "slo": slo, "ticks": watch.trend(values, slo=slo)}
        for values in series
        for slo in (None, 0.5, 40)
    ]


@pytest.mark.slow
@pytest.mark.timeout(60)
@pytest.mark.skipif(
    node.find() is None or not (UI / "node_modules").is_dir(), reason="needs npm ci in the UI"
)
def test_the_screens_pass_their_own_tests():
    binary = str(node.find())
    described_look = look.describe(ascii_only=False)
    environment = {
        **os.environ,
        "SPARKLINE_CASES": json.dumps(sparkline_cases()),
        "SPLASH_ART": json.dumps(described_look["splash"]),
        "HERO_ART": json.dumps(described_look["hero"]),
    }
    subprocess.run([binary, "build.mjs", "--test"], cwd=UI, check=True, capture_output=True)

    done = subprocess.run(
        [binary, "--test", "build/test.mjs"],
        cwd=UI,
        env=environment,
        capture_output=True,
        text=True,
    )

    assert done.returncode == 0, done.stdout[-4000:]
