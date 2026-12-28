"""Tests for self-contained offline HTML reports and NarwhalFleet YAML generation."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

from narwhal.deployment.spec import fleet_env, fleet_spec, router_settings
from narwhal.profiling.card import CardEnvironment, CardHandoff, ProfileCard
from narwhal.profiling.model import Profile
from narwhal.scheduling.control import SLO
from narwhal.simulation.cards import load_bundled_card
from narwhal.simulation.report import (
    build_fleet_document,
    render_fleet_yaml,
    render_html_report,
    render_markdown_summary,
    write_fleet_yaml,
    write_html_report,
)
from narwhal.simulation.runner import run_counterfactual, sweep_rate_cliff
from narwhal.simulation.traces import PhaseSpec, WorkloadShape, generate_shape

EXTERNAL_URL_RE = re.compile(r"(?:https?:)?//", re.I)


def _sample_card(make_sim_profile: Callable[..., Profile], *, tp_size: int = 2) -> ProfileCard:
    profile = make_sim_profile("card", warm=True, slowdown=True)
    env = CardEnvironment(
        gpu_model="NVIDIA B200",
        gpu_memory_gib=180.0,
        tp_size=tp_size,
        backend="vllm",
        backend_version="0.19.0",
        connector="nixl",
        model="Qwen/Qwen3-235B-A22B-FP8",
        dtype="fp8",
        kv_cache_dtype="fp8",
        max_num_seqs=128,
        block_size=64,
        attention_backend="flashinfer",
        graph_mode="piecewise",
        driver_version="570.124",
        kv_bytes_per_token=98_304,
    )
    handoff = CardHandoff(
        transport="ucx_rdma",
        fixed_s=0.002,
        per_token_s=1.5e-6,
        bytes_per_s=4.0e10,
        calibrated_max_tokens=16_384,
    )
    return ProfileCard(
        environment=env,
        profile=profile,
        samples={"prefill_block_tokens": 64, "max_model_len": 16_384},
        handoff=handoff,
    )


def test_html_report_is_self_contained_with_inline_svgs_and_escapes_html(
    tmp_path: Path,
    make_sim_profile: Callable[..., Profile],
) -> None:
    card = _sample_card(make_sim_profile, tp_size=1)
    slo = SLO(ttft_s=1.5, tpot_s=0.04, router_overhead_s=0.03)
    shape = WorkloadShape(
        phases=(
            PhaseSpec("prefill_burst", 4.0, 5.0, 4096, 64, arrival="uniform"),
            PhaseSpec("decode_tail", 4.0, 3.0, 512, 128, arrival="uniform"),
        ),
        seed=3,
    )
    arrivals = tuple(generate_shape(shape, block_size=64))
    report = run_counterfactual(
        card,
        arrivals,
        slo=slo,
        num_engines=4,
        fixed_splits=(1, 2),
        gpu_hour_usd=6.25,
        trace_label="trace-<script>alert(1)</script>",
    )
    cliff = sweep_rate_cliff(
        card,
        arrivals,
        slo=slo,
        num_engines=4,
        rate_scales=(0.75, 1.0, 1.5),
        fixed_splits=(2,),
    )

    html_path = tmp_path / "what-if-report.html"
    write_html_report(report, html_path, rate_cliff=cliff, card=card, target="kubernetes")
    rendered = html_path.read_text(encoding="utf-8")

    assert rendered.startswith("<!DOCTYPE html>")
    assert rendered.count("<svg") >= 4
    assert "<script>alert(1)</script>" not in rendered
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered
    assert "USD / 1M" in rendered
    assert "NarwhalFleet" in rendered

    # Confirm zero external network URLs exist anywhere in the HTML report.
    assert EXTERNAL_URL_RE.search(rendered) is None

    # Rendering from a serialized narwhal.simulation-report dict produces valid offline HTML too.
    from_doc = render_html_report(report.to_document())
    assert "<svg" in from_doc
    assert EXTERNAL_URL_RE.search(from_doc) is None

    md = render_markdown_summary(report)
    assert "Narwhal Adaptive" in md
    assert "| Strategy |" in md


@pytest.mark.parametrize("target", ["kubernetes", "ssh"])
def test_fleet_yaml_passes_narwhal_schema_and_environment_checks(
    tmp_path: Path,
    make_sim_profile: Callable[..., Profile],
    target: str,
) -> None:
    card = _sample_card(make_sim_profile, tp_size=2)
    slo = SLO(ttft_s=2.1, tpot_s=0.045, router_overhead_s=0.05)
    arrivals = tuple(
        generate_shape(
            WorkloadShape((PhaseSpec("wave", 4.0, 4.0, 2048, 64, arrival="uniform"),)),
            block_size=64,
        )
    )
    report = run_counterfactual(card, arrivals, slo=slo, num_engines=4, fixed_splits=(1, 2, 3))

    for strategy in (report.adaptive, report.best_fixed_predictive, report.best_fixed_unbounded):
        assert strategy is not None
        out_path = tmp_path / f"fleet-{target}-{strategy.strategy_id}.yaml"
        write_fleet_yaml(strategy, out_path, card=card, slo=slo, target=target)

        loaded_doc = fleet_spec.read_document(out_path)
        assert fleet_spec.check_document(loaded_doc, target=target) == []

        if target == "kubernetes":
            env = fleet_env.spec_env(
                loaded_doc,
                state_claim="narwhal-state",
                policy=fleet_env.VolumePolicy(),
            )
            assert loaded_doc["metadata"]["namespace"] == "narwhal"
            assert loaded_doc["spec"]["engines"]["gpusPerEngine"] == 2
            assert loaded_doc["spec"]["engines"]["nodeCount"] == 4
        else:
            env = fleet_spec.ssh_env(
                loaded_doc,
                secrets={"routerToken": "r" * 64, "attestationKey": "a" * 64},
            )
            assert len(loaded_doc["spec"]["engines"]["nodes"]) == 4
            assert len(loaded_doc["spec"]["ssh"]["hosts"]) == 4

        assert router_settings.problems(env, engines=4) == []
        expected_admission = "predictive" if strategy.admission == "predictive" else "open"
        assert loaded_doc["spec"]["serving"]["admission"] == expected_admission


def test_fleet_yaml_with_bundled_card_and_invalid_inputs(tmp_path: Path) -> None:
    card = load_bundled_card("b200-tp1-sglang-qwen3-8-27b-fp8")
    slo = SLO(ttft_s=1.8, tpot_s=0.035, router_overhead_s=0.05)
    arrivals = tuple(
        generate_shape(
            WorkloadShape((PhaseSpec("short", 4.0, 3.0, 2048, 64, arrival="uniform"),)),
            block_size=64,
        )
    )
    report = run_counterfactual(card, arrivals, slo=slo, num_engines=4, fixed_splits=(2,))

    for target in ("kubernetes", "ssh"):
        yaml_text = render_fleet_yaml(report, card=card, slo=slo, target=target)
        parsed = yaml.safe_load(yaml_text)
        assert fleet_spec.check_document(parsed, target=target) == []

    with pytest.raises(ValueError, match="target"):
        build_fleet_document(report, card=card, slo=slo, target="invalid")  # type: ignore[arg-type]

    existing = tmp_path / "existing.yaml"
    existing.write_text("occupied\n", encoding="utf-8")
    with pytest.raises(FileExistsError):
        write_fleet_yaml(report, existing, card=card, slo=slo, target="kubernetes", overwrite=False)
