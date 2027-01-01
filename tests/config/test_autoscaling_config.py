"""Tests for loading, validating, serializing, and inspecting fleet autoscaling config."""

from __future__ import annotations

import pytest

from narwhal.config import AutoscalingConfig
from narwhal.config.inspection import inspect_config
from narwhal.config.loading import load
from narwhal.config.serialization import document


def test_autoscaling_omitted_by_default_and_loads_defaults_when_empty_object(fleet, write_fleet):
    bare = load(write_fleet(fleet))
    assert bare.autoscaling is None
    assert "autoscaling" not in document(bare)
    assert inspect_config(bare, "fleet.json")["settings"]["autoscaling"] is None

    with_empty = dict(fleet) | {"autoscaling": {}}
    loaded = load(write_fleet(with_empty))
    assert loaded.autoscaling == AutoscalingConfig()
    assert document(loaded)["autoscaling"] == AutoscalingConfig().fields()


def test_autoscaling_round_trips_through_save_and_load(fleet_with, tmp_path):
    path = fleet_with(
        {
            "autoscaling": {
                "advisory": False,
                "min_engines": 2,
                "max_engines": 12,
                "target_utilization": 0.7,
                "kv_headroom_ratio": 0.75,
                "refusal_window_s": 45.0,
                "refusal_count_trigger": 2,
                "scale_up_cooldown_s": 15.0,
                "scale_down_cooldown_s": 90.0,
                "hysteresis_margin": 0.12,
                "scale_up_confirmations": 3,
                "scale_down_confirmations": 4,
            }
        }
    )
    loaded = load(path)
    saved = tmp_path / "saved.json"
    loaded.save(saved)
    assert load(saved) == loaded


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"autoscaling.advisory": "yes"}, "autoscaling.advisory"),
        ({"autoscaling.min_engines": -1}, "autoscaling.min_engines"),
        ({"autoscaling.max_engines": -1}, "autoscaling.max_engines"),
        ({"autoscaling.min_engines": 6, "autoscaling.max_engines": 4}, "autoscaling.max_engines"),
        ({"autoscaling.max_engines": 1}, "min_prefill plus controller.min_decode"),
        ({"autoscaling.target_utilization": 0.0}, "autoscaling.target_utilization"),
        ({"autoscaling.target_utilization": 1.1}, "autoscaling.target_utilization"),
        ({"autoscaling.kv_headroom_ratio": 0.0}, "autoscaling.kv_headroom_ratio"),
        ({"autoscaling.kv_headroom_ratio": 1.5}, "autoscaling.kv_headroom_ratio"),
        ({"autoscaling.refusal_window_s": 0.0}, "autoscaling.refusal_window_s"),
        ({"autoscaling.refusal_count_trigger": 0}, "autoscaling.refusal_count_trigger"),
        ({"autoscaling.scale_up_cooldown_s": -1.0}, "autoscaling.scale_up_cooldown_s"),
        ({"autoscaling.scale_down_cooldown_s": -5.0}, "autoscaling.scale_down_cooldown_s"),
        ({"autoscaling.hysteresis_margin": -0.1}, "autoscaling.hysteresis_margin"),
        ({"autoscaling.hysteresis_margin": 1.0}, "autoscaling.hysteresis_margin"),
        ({"autoscaling.scale_up_confirmations": 0}, "autoscaling.scale_up_confirmations"),
        ({"autoscaling.scale_down_confirmations": 0}, "autoscaling.scale_down_confirmations"),
        ({"autoscaling.unknown_key": 1}, "unknown_key"),
    ],
)
def test_autoscaling_validation_rejects_invalid_values(fleet_with, overrides, match):
    with pytest.raises(ValueError, match=match):
        load(fleet_with(overrides))


def test_autoscaling_rejects_max_engines_below_pinned_count(fleet_with):
    path = fleet_with(
        {
            "engines.0.pin": True,
            "engines.1.pin": True,
            "autoscaling": {"max_engines": 1},
        }
    )
    with pytest.raises(ValueError, match=r"autoscaling\.max_engines"):
        load(path)


def test_autoscaling_enabled_enforces_role_floor_and_swing_shapes(fleet_with):
    with pytest.raises(ValueError, match=r"min_prefill plus controller\.min_decode"):
        load(
            fleet_with(
                {
                    "engines": [
                        {"iid": "p0", "url": "http://p0:8000", "role": "prefill"},
                        {"iid": "p1", "url": "http://p1:8000", "role": "prefill"},
                        {"iid": "d0", "url": "http://d0:8000", "role": "decode"},
                    ],
                    "controller": {"min_prefill": 2, "min_decode": 1},
                    "autoscaling": {"enabled": True, "min_engines": 2, "max_engines": 4},
                }
            )
        )

    with pytest.raises(ValueError, match="unknown shape"):
        load(
            fleet_with(
                {
                    "hardware": {
                        "accelerator": "B200",
                        "accelerators_per_engine": 2,
                        "tensor_parallel": 2,
                    },
                    "autoscaling": {
                        "enabled": True,
                        "min_engines": 2,
                        "max_engines": 4,
                        "swing_shapes": ["gpu8"],
                    },
                }
            )
        )

    with pytest.raises(ValueError, match="pinned"):
        load(
            fleet_with(
                {
                    "engines": [
                        {
                            "iid": "p0",
                            "url": "http://p0:8000",
                            "role": "prefill",
                            "pin": True,
                            "hardware": {
                                "accelerator": "B200",
                                "accelerators_per_engine": 4,
                                "tensor_parallel": 4,
                            },
                        },
                        {
                            "iid": "d0",
                            "url": "http://d0:8000",
                            "role": "decode",
                            "hardware": {
                                "accelerator": "B200",
                                "accelerators_per_engine": 2,
                                "tensor_parallel": 2,
                            },
                        },
                    ],
                    "autoscaling": {
                        "enabled": True,
                        "min_engines": 2,
                        "max_engines": 4,
                        "swing_shapes": ["gpu4"],
                    },
                }
            )
        )

    valid = load(
        fleet_with(
            {
                "hardware": {
                    "accelerator": "B200",
                    "accelerators_per_engine": 2,
                    "tensor_parallel": 2,
                },
                "autoscaling": {
                    "enabled": True,
                    "min_engines": 2,
                    "max_engines": 6,
                    "scale_down_stabilization_s": 180.0,
                    "poll_interval_s": 10.0,
                    "swing_shapes": ["gpu2"],
                },
            }
        )
    )
    assert valid.autoscaling is not None
    assert valid.autoscaling.enabled is True
    assert valid.autoscaling.swing_shapes == ("gpu2",)


def test_autoscaling_swing_shapes_rejects_nonexistent_suffix_and_split_pinned_runs(fleet_with):
    hw2 = {"accelerator": "B200", "accelerators_per_engine": 2, "tensor_parallel": 2}
    hw4 = {"accelerator": "B200", "accelerators_per_engine": 4, "tensor_parallel": 4}
    engines = [
        {"iid": "p0", "url": "http://p0:8000", "role": "prefill", "pin": True, "hardware": hw2},
        {"iid": "p1", "url": "http://p1:8000", "role": "prefill", "pin": False, "hardware": hw4},
        {"iid": "d0", "url": "http://d0:8000", "role": "decode", "pin": False, "hardware": hw2},
    ]
    with pytest.raises(ValueError, match="unknown shape"):
        load(
            fleet_with(
                {
                    "engines": engines,
                    "autoscaling": {
                        "enabled": True,
                        "min_engines": 2,
                        "max_engines": 4,
                        "swing_shapes": ["gpu2-s99"],
                    },
                }
            )
        )
    with pytest.raises(ValueError, match="pinned shape"):
        load(
            fleet_with(
                {
                    "engines": engines,
                    "autoscaling": {
                        "enabled": True,
                        "min_engines": 2,
                        "max_engines": 4,
                        "swing_shapes": ["gpu2"],
                    },
                }
            )
        )
    accepted = load(
        fleet_with(
            {
                "engines": engines,
                "autoscaling": {
                    "enabled": True,
                    "min_engines": 2,
                    "max_engines": 4,
                    "swing_shapes": ["gpu2-s3"],
                },
            }
        )
    )
    assert accepted.autoscaling is not None
    assert accepted.autoscaling.swing_shapes == ("gpu2-s3",)


def test_autoscaling_config_enforces_pinned_role_floor_and_rejects_mixed_pin_shape(fleet_with):
    hw2 = {"accelerator": "B200", "accelerators_per_engine": 2, "tensor_parallel": 2}
    hw4_dep = {
        "accelerator": "B200",
        "accelerators_per_engine": 4,
        "tensor_parallel": 1,
        "data_parallel": 4,
        "expert_parallel": True,
    }
    hw4_tp = {"accelerator": "B200", "accelerators_per_engine": 4, "tensor_parallel": 4}

    # 2 pinned decode + 2 swing with min_prefill=1, min_decode=1 requires min_viable == 3.
    two_pinned_decode = [
        {"iid": "d0", "url": "http://d0:8001", "role": "decode", "pin": True, "hardware": hw4_dep},
        {"iid": "d1", "url": "http://d1:8002", "role": "decode", "pin": True, "hardware": hw4_dep},
        {"iid": "s0", "url": "http://s0:8003", "role": "prefill", "hardware": hw2},
        {"iid": "s1", "url": "http://s1:8004", "role": "decode", "hardware": hw2},
    ]
    with pytest.raises(ValueError, match="minimum viable engine count 3"):
        load(
            fleet_with(
                {
                    "engines": two_pinned_decode,
                    "autoscaling": {
                        "enabled": True,
                        "min_engines": 2,
                        "max_engines": 4,
                        "swing_shapes": ["gpu2"],
                    },
                }
            )
        )
    valid = load(
        fleet_with(
            {
                "engines": two_pinned_decode,
                "autoscaling": {
                    "enabled": True,
                    "min_engines": 3,
                    "max_engines": 5,
                    "swing_shapes": ["gpu2"],
                },
            }
        )
    )
    assert valid.autoscaling is not None
    assert valid.autoscaling.min_engines == 3

    # Same-GPU asymmetric EP (TP4 swing + DEP4 pinned decode) collapses into gpu4 -> rejected.
    same_gpu_mixed = [
        {"iid": "n1", "url": "http://n1:8001", "role": "prefill", "hardware": hw4_tp},
        {"iid": "n2", "url": "http://n2:8002", "role": "decode", "hardware": hw4_tp},
        {"iid": "n3", "url": "http://n3:8003", "role": "decode", "pin": True, "hardware": hw4_dep},
    ]
    with pytest.raises(ValueError, match="pinned shape"):
        load(
            fleet_with(
                {
                    "engines": same_gpu_mixed,
                    "autoscaling": {
                        "enabled": True,
                        "min_engines": 2,
                        "max_engines": 4,
                        "swing_shapes": ["gpu4"],
                    },
                }
            )
        )
