"""Offline HTML reports, Markdown scorecards, and `NarwhalFleet` YAML manifests."""

from __future__ import annotations

import html
import math
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

import yaml

import narwhal
from narwhal import contracts
from narwhal.deployment.spec import fleet_spec
from narwhal.deployment.spec.fleet_resource import patterns as fleet_patterns
from narwhal.deployment.spec.fleet_resource.identity import API_VERSION, KIND, NAME
from narwhal.profiling.card import ProfileCard
from narwhal.scheduling.control import SLO

from .runner import CounterfactualReport, RateCliffResult, StrategySummary

FleetTarget = Literal["kubernetes", "ssh"]

_DECIMAL_RE = re.compile(fleet_patterns.DECIMAL)
_RELEASE_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
_SLUG_CLEAN_RE = re.compile(r"[^A-Za-z0-9._-]+")
_ZERO_SHA256 = "0" * 64


def _esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _format_decimal(value: float, *, allow_zero: bool = False) -> str:
    if isinstance(value, bool) or not math.isfinite(value) or value < 0.0:
        raise ValueError(f"decimal value must be finite and nonnegative, got {value!r}")
    if value == 0.0:
        if not allow_zero:
            raise ValueError("decimal field requires a positive number")
        return "0"
    clamped = max(1e-6, min(9_999_999.0, float(value)))
    formatted = f"{clamped:.6f}".rstrip("0").rstrip(".")
    if not _DECIMAL_RE.fullmatch(formatted):
        raise ValueError(f"cannot format {value!r} as a NarwhalFleet decimal")
    return formatted


def _release_version(raw: str | None = None) -> str:
    source = narwhal.__version__ if raw is None else raw
    match = _RELEASE_RE.match(source.strip())
    if match is None:
        return "0.1.0"
    return match.group(0)


def _safe_model_dir_name(model_name: str) -> str:
    tail = model_name.strip().rsplit("/", 1)[-1] or "served-model"
    cleaned = _SLUG_CLEAN_RE.sub("-", tail).strip("-")
    return cleaned or "served-model"


def _resolve_winner_and_slo(
    source: StrategySummary | CounterfactualReport,
    slo: SLO | None,
) -> tuple[StrategySummary, SLO]:
    if isinstance(source, CounterfactualReport):
        return source.winner, source.slo if slo is None else slo
    if isinstance(source, StrategySummary):
        if slo is None:
            raise ValueError("slo is required when building a fleet document from StrategySummary")
        return source, slo
    raise ValueError("source must be a CounterfactualReport or StrategySummary")


def build_fleet_document(
    source: StrategySummary | CounterfactualReport,
    *,
    card: ProfileCard,
    slo: SLO | None = None,
    target: FleetTarget = "kubernetes",
    namespace: str = "narwhal",
    model_claim: str = "models",
    release_version: str | None = None,
) -> dict[str, Any]:
    """Build and validate a Kubernetes or SSH `NarwhalFleet` manifest dictionary."""
    if target not in ("kubernetes", "ssh"):
        raise ValueError(f"unsupported target {target!r}; expected 'kubernetes' or 'ssh'")
    summary, resolved_slo = _resolve_winner_and_slo(source, slo)
    num_engines = summary.num_engines
    if num_engines < 2:
        raise ValueError("NarwhalFleet requires at least 2 engines")

    env = card.environment
    tp_size = env.tp_size

    launch: list[dict[str, str]] = [
        {"name": "NARWHAL_ENGINE_BACKEND", "value": env.backend},
        {"name": "NARWHAL_ENGINE_CONNECTOR", "value": env.connector},
        {"name": "NARWHAL_MODEL_DTYPE", "value": env.dtype},
        {"name": "NARWHAL_KV_CACHE_DTYPE", "value": env.kv_cache_dtype},
        {"name": "NARWHAL_BLOCK_SIZE", "value": str(env.block_size)},
        {"name": "NARWHAL_MAX_SEQUENCES", "value": str(env.max_num_seqs)},
    ]
    if card.handoff is not None:
        launch.append({"name": "NARWHAL_TRANSFER_TRANSPORT", "value": card.handoff.transport})
    max_model_len = card.samples.get("max_model_len")
    if isinstance(max_model_len, int) and not isinstance(max_model_len, bool) and max_model_len > 0:
        launch.append({"name": "NARWHAL_CONTEXT_LENGTH", "value": str(max_model_len)})

    if summary.mode in ("adaptive", "elastic"):
        opening_p = summary.opening_split[0] if 1 <= summary.opening_split[0] < num_engines else 0
        controller: dict[str, Any] = {
            "advisory": False,
            "minPrefill": 1,
            "minDecode": 1,
            "openingPrefill": opening_p,
        }
    elif summary.mode == "fixed":
        prefill_n = summary.fixed_prefill or max(1, min(num_engines - 1, summary.opening_split[0]))
        decode_n = num_engines - prefill_n
        controller = {
            "advisory": True,
            "minPrefill": prefill_n,
            "minDecode": decode_n,
            "openingPrefill": prefill_n,
        }
    else:
        controller = {
            "advisory": True,
            "minPrefill": 1,
            "minDecode": num_engines - 1,
            "openingPrefill": 1,
        }

    slo_block: dict[str, str] = {
        "ttftS": _format_decimal(resolved_slo.ttft_s),
        "tpotS": _format_decimal(resolved_slo.tpot_s),
        "routerOverheadS": _format_decimal(resolved_slo.router_overhead_s, allow_zero=True),
    }
    serving_block: dict[str, Any] = {
        "admission": "predictive" if summary.admission == "predictive" else "open",
    }

    if target == "kubernetes":
        if not namespace.strip():
            raise ValueError("namespace must be nonempty for Kubernetes NarwhalFleet")
        document: dict[str, Any] = {
            "apiVersion": API_VERSION,
            "kind": KIND,
            "metadata": {"name": NAME, "namespace": namespace.strip()},
            "spec": {
                "engines": {
                    "gpusPerEngine": tp_size,
                    "nodeCount": num_engines,
                    "model": {"name": env.model},
                    "modelVolume": {"persistentVolumeClaim": {"claimName": model_claim}},
                    "launch": launch,
                },
                "slo": slo_block,
                "controller": controller,
                "serving": serving_block,
            },
        }
    else:
        host_names = [f"host-{idx + 1}" for idx in range(num_engines)]
        document = {
            "apiVersion": API_VERSION,
            "kind": KIND,
            "metadata": {"name": NAME},
            "spec": {
                "release": {
                    "version": _release_version(release_version),
                    "manifestSha256": _ZERO_SHA256,
                },
                "engines": {
                    "image": f"ghcr.io/narwhal-inference/engine@sha256:{_ZERO_SHA256}",
                    "gpusPerEngine": tp_size,
                    "model": {"name": env.model, "treeSha256": _ZERO_SHA256},
                    "nodes": [{"node": name} for name in host_names],
                    "launch": launch,
                },
                "slo": slo_block,
                "controller": controller,
                "serving": serving_block,
                "ssh": {
                    "knownHosts": "known_hosts",
                    "secretsFile": "narwhal-fleet-secrets.yaml",
                    "hosts": [
                        {"name": name, "destination": f"deploy@{name}.example.com"}
                        for name in host_names
                    ],
                    "router": {
                        "host": host_names[0],
                        "url": f"http://{host_names[0]}.example.com:8000",
                    },
                    "modelDir": f"/srv/models/{_safe_model_dir_name(env.model)}",
                    "runDir": "/srv/narwhal/runs",
                },
            },
        }

    problems = fleet_spec.check_document(document, target=target)
    if problems:
        raise ValueError("generated NarwhalFleet failed schema validation: " + "; ".join(problems))
    return document


def render_fleet_yaml(
    source: StrategySummary | CounterfactualReport,
    *,
    card: ProfileCard,
    slo: SLO | None = None,
    target: FleetTarget = "kubernetes",
    namespace: str = "narwhal",
    model_claim: str = "models",
    release_version: str | None = None,
) -> str:
    """Render a validated `NarwhalFleet` YAML manifest with target-specific header comments."""
    summary, _ = _resolve_winner_and_slo(source, slo)
    document = build_fleet_document(
        source,
        card=card,
        slo=slo,
        target=target,
        namespace=namespace,
        model_claim=model_claim,
        release_version=release_version,
    )
    header = [
        f"# Generated by narwhal what-if for {summary.label} "
        f"({summary.num_engines}x TP{card.environment.tp_size} {card.environment.gpu_model}).",
    ]
    if target == "ssh":
        header.append(
            "# Replace placeholder SHA-256 digests and .example SSH destinations before running "
            "narwhal deploy plan."
        )
    else:
        header.append(
            "# Adjust metadata.namespace and spec.engines.modelVolume to match your cluster."
        )
    dumped = yaml.safe_dump(document, sort_keys=False, default_flow_style=False)
    return "\n".join(header) + "\n" + dumped


def write_fleet_yaml(
    source: StrategySummary | CounterfactualReport,
    path: Path | str,
    *,
    card: ProfileCard,
    slo: SLO | None = None,
    target: FleetTarget = "kubernetes",
    namespace: str = "narwhal",
    model_claim: str = "models",
    release_version: str | None = None,
    overwrite: bool = False,
) -> Path:
    """Write a validated `NarwhalFleet` YAML manifest to `path` and return the path."""
    destination = Path(path)
    if not overwrite and (destination.exists() or destination.is_symlink()):
        raise FileExistsError(f"{destination} already exists")
    destination.parent.mkdir(parents=True, exist_ok=True)
    text = render_fleet_yaml(
        source,
        card=card,
        slo=slo,
        target=target,
        namespace=namespace,
        model_claim=model_claim,
        release_version=release_version,
    )
    destination.write_text(text, encoding="utf-8")
    return destination


def render_markdown_summary(report: CounterfactualReport | Mapping[str, Any]) -> str:
    """Render a Markdown strategy scorecard for terminal output or pull requests."""
    doc = (
        report.to_document(include_timelines=False)
        if isinstance(report, CounterfactualReport)
        else dict(report)
    )
    contracts.validate_document(doc, contracts.SIMULATION_REPORT)
    card = doc.get("card") or {}
    slo = doc.get("slo") or {}
    winner = doc.get("winner") or {}
    strategies = doc.get("strategies") or []
    has_cost = doc.get("gpu_hour_usd") is not None
    has_elastic = any(row.get("mode") == "elastic" for row in strategies)

    lines = [
        f"### Narwhal What-If: {card.get('model', 'model')} "
        f"({doc.get('num_engines', 0)}x TP{card.get('tp_size', 1)} {card.get('gpu_model', 'GPU')})",
        "",
        f"SLO targets: TTFT <= {slo.get('ttft_s')}s, TPOT <= {slo.get('tpot_s')}s "
        f"(router overhead {slo.get('router_overhead_s')}s).",
        f"Winning strategy: `{winner.get('label', '-')}` "
        f"({float(winner.get('attainment', 0.0)) * 100.0:.1f}% SLO attainment, "
        f"{float(winner.get('goodput_tokens_per_s', 0.0)):.1f} goodput tok/s).",
        "",
    ]
    headers = ["Strategy", "Attainment", "Goodput tok/s", "TTFT p95", "TPOT p95", "Flips"]
    aligns = ["---", "---:", "---:", "---:", "---:", "---:"]
    if has_elastic:
        headers.extend(["Mean Eng", "Active GPU-h", "Scale +/-"])
        aligns.extend(["---:", "---:", "---:"])
    if has_cost:
        headers.append("USD / 1M tok")
        aligns.append("---:")
    headers.append("Bottleneck")
    aligns.append("---")
    lines.append("| " + " | ".join(headers) + " |")
    lines.append("| " + " | ".join(aligns) + " |")

    for row in strategies[:12]:
        att = f"{float(row.get('attainment', 0.0)) * 100.0:.1f}%"
        gtok = f"{float(row.get('goodput_tokens_per_s', 0.0)):.1f}"
        ttft = "-" if row.get("ttft_p95_s") is None else f"{float(row['ttft_p95_s']):.3f}s"
        tpot = (
            "-" if row.get("tpot_p95_s") is None else f"{float(row['tpot_p95_s']) * 1000.0:.1f}ms"
        )
        flips = str(row.get("role_switches", 0))
        bneck = str(row.get("dominant_bottleneck", "none"))
        cells = [str(row.get("label")), att, gtok, ttft, tpot, flips]
        if has_elastic:
            mean_eng = float(row.get("mean_active_engines") or row.get("num_engines") or 0.0)
            gpu_h = float(row.get("active_gpu_hours") or 0.0)
            up_n = int(row.get("scale_up_events", 0))
            dn_n = int(row.get("scale_down_events", 0))
            cells.extend([f"{mean_eng:.2f}", f"{gpu_h:.3f}", f"+{up_n}/-{dn_n}"])
        if has_cost:
            cost_val = row.get("usd_per_1m_goodput_tokens")
            cells.append("-" if cost_val is None else f"${float(cost_val):.2f}")
        cells.append(f"`{bneck}`")
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def _svg_attainment_bars(strategies: Sequence[Mapping[str, Any]], winner_id: str) -> str:
    shown = list(strategies[:12])
    if not shown:
        return '<svg viewBox="0 0 720 80" role="img" aria-label="No strategies"></svg>'
    row_h = 30
    top_pad = 32
    height = top_pad + len(shown) * row_h + 24
    bar_x = 220
    bar_w = 400
    parts = [
        f'<svg viewBox="0 0 720 {height}" role="img" aria-label="SLO attainment by strategy">',
        '<rect x="0" y="0" width="720" height="100%" fill="#0f172a" rx="8"/>',
        '<text x="16" y="21" fill="#cbd5e1" font-size="12" font-weight="600">'
        "SLO Attainment by Counterfactual Strategy</text>",
    ]
    target_x = bar_x + 0.95 * bar_w
    parts.append(
        f'<line x1="{target_x:.1f}" y1="{top_pad - 4}" x2="{target_x:.1f}" '
        f'y2="{height - 16}" stroke="#38bdf8" stroke-dasharray="4 3" stroke-width="1.2"/>'
    )
    for idx, item in enumerate(shown):
        y = top_pad + idx * row_h
        att = max(0.0, min(1.0, float(item.get("attainment", 0.0))))
        width = max(2.0, att * bar_w)
        is_winner = item.get("strategy_id") == winner_id
        fill = (
            "#22c55e"
            if is_winner
            else (
                "#a855f7"
                if item.get("mode") == "elastic"
                else ("#06b6d4" if item.get("mode") == "adaptive" else "#64748b")
            )
        )
        label = _esc(str(item.get("label", ""))[:30])
        parts.append(f'<text x="16" y="{y + 16}" fill="#e2e8f0" font-size="11">{label}</text>')
        parts.append(
            f'<rect x="{bar_x}" y="{y + 4}" width="{bar_w}" height="16" fill="#1e293b" rx="3"/>'
        )
        parts.append(
            f'<rect x="{bar_x}" y="{y + 4}" width="{width:.1f}" height="16" fill="{fill}" rx="3"/>'
        )
        parts.append(
            f'<text x="{bar_x + bar_w + 10}" y="{y + 16}" fill="#f8fafc" font-size="11">'
            f"{att * 100.0:.1f}%</text>"
        )
    parts.append("</svg>")
    return "".join(parts)


def _svg_split_timeline(
    timeline: Sequence[Mapping[str, Any]],
    flips: Sequence[Mapping[str, Any]],
    num_engines: int,
) -> str:
    width, height = 720, 210
    pad_l, pad_r, pad_t, pad_b = 46, 20, 32, 28
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b
    parts = [
        f'<svg viewBox="0 0 {width} {height}" '
        'role="img" aria-label="Role split and load timeline">',
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="#0f172a" rx="8"/>',
        '<text x="16" y="21" fill="#cbd5e1" font-size="12" font-weight="600">'
        "Prefill Engines (cyan), Decode Engines (magenta), and Role Switches</text>",
    ]
    if not timeline:
        parts.append(
            '<text x="360" y="115" fill="#94a3b8" font-size="12" text-anchor="middle">'
            "No timeline samples recorded</text></svg>"
        )
        return "".join(parts)

    max_t = max(1.0, max(float(pt.get("at_s", 0.0)) for pt in timeline))
    max_y = max(2.0, float(num_engines))
    step = max(1, len(timeline) // 360)
    sampled = timeline[::step]

    def xy(at_s: float, val: float) -> tuple[float, float]:
        x = pad_l + (max(0.0, min(max_t, at_s)) / max_t) * plot_w
        y = pad_t + plot_h - (max(0.0, min(max_y, val)) / max_y) * plot_h
        return x, y

    parts.append(
        f'<rect x="{pad_l}" y="{pad_t}" width="{plot_w}" height="{plot_h}" fill="#1e293b" rx="4"/>'
    )
    for flip in flips[:60]:
        fx, _ = xy(float(flip.get("at_s", 0.0)), 0.0)
        parts.append(
            f'<line x1="{fx:.1f}" y1="{pad_t}" x2="{fx:.1f}" y2="{pad_t + plot_h}" '
            'stroke="#f59e0b" stroke-opacity="0.45" stroke-dasharray="2 2" stroke-width="1"/>'
        )

    p_pts = " ".join(
        f"{x:.1f},{y:.1f}"
        for x, y in (
            xy(float(s.get("at_s", 0.0)), float(s.get("prefill_engines", 0))) for s in sampled
        )
    )
    d_pts = " ".join(
        f"{x:.1f},{y:.1f}"
        for x, y in (
            xy(float(s.get("at_s", 0.0)), float(s.get("decode_engines", 0))) for s in sampled
        )
    )
    parts.append(f'<polyline fill="none" stroke="#22d3ee" stroke-width="2" points="{p_pts}"/>')
    parts.append(f'<polyline fill="none" stroke="#e879f9" stroke-width="2" points="{d_pts}"/>')
    parts.append(
        f'<text x="{pad_l}" y="{height - 8}" fill="#94a3b8" font-size="10">0s</text>'
        f'<text x="{pad_l + plot_w}" y="{height - 8}" fill="#94a3b8" font-size="10" '
        f'text-anchor="end">{max_t:.0f}s</text>'
        f'<text x="{pad_l - 8}" y="{pad_t + 10}" fill="#94a3b8" font-size="10" '
        f'text-anchor="end">{num_engines}</text>'
        f'<text x="{pad_l - 8}" y="{pad_t + plot_h}" fill="#94a3b8" font-size="10" '
        'text-anchor="end">0</text>'
    )
    parts.append("</svg>")
    return "".join(parts)


def _svg_latency_percentiles(
    strategies: Sequence[Mapping[str, Any]],
    slo: Mapping[str, Any],
) -> str:
    shown = [s for s in strategies if s.get("completed", 0) > 0][:6]
    width, height = 720, 190
    parts = [
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="TTFT and TPOT percentiles">',
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="#0f172a" rx="8"/>',
        '<text x="16" y="21" fill="#cbd5e1" font-size="12" font-weight="600">'
        "TTFT p95 (left) and TPOT p95 (right) vs. SLO Targets</text>",
    ]
    if not shown:
        parts.append(
            '<text x="360" y="105" fill="#94a3b8" font-size="12" text-anchor="middle">'
            "No completed requests to chart</text></svg>"
        )
        return "".join(parts)

    ttft_slo = max(1e-4, float(slo.get("ttft_s", 1.0)))
    tpot_slo = max(1e-5, float(slo.get("tpot_s", 0.05)))
    max_ttft = max([ttft_slo * 1.2, *(float(s.get("ttft_p95_s") or 0.0) for s in shown)])
    max_tpot = max([tpot_slo * 1.2, *(float(s.get("tpot_p95_s") or 0.0) for s in shown)])

    for idx, item in enumerate(shown):
        y = 38 + idx * 23
        lbl = _esc(str(item.get("label", ""))[:22])
        ttft_v = float(item.get("ttft_p95_s") or 0.0)
        tpot_v = float(item.get("tpot_p95_s") or 0.0)
        tw = min(170.0, (ttft_v / max_ttft) * 170.0)
        pw = min(170.0, (tpot_v / max_tpot) * 170.0)
        t_col = "#22c55e" if ttft_v <= ttft_slo else "#ef4444"
        p_col = "#22c55e" if tpot_v <= tpot_slo else "#ef4444"
        parts.append(f'<text x="16" y="{y + 12}" fill="#e2e8f0" font-size="10">{lbl}</text>')
        parts.append(f'<rect x="165" y="{y}" width="170" height="14" fill="#1e293b" rx="2"/>')
        parts.append(f'<rect x="165" y="{y}" width="{tw:.1f}" height="14" fill="{t_col}" rx="2"/>')
        parts.append(
            f'<text x="341" y="{y + 11}" fill="#cbd5e1" font-size="10">{ttft_v:.2f}s</text>'
        )
        parts.append(f'<rect x="440" y="{y}" width="170" height="14" fill="#1e293b" rx="2"/>')
        parts.append(f'<rect x="440" y="{y}" width="{pw:.1f}" height="14" fill="{p_col}" rx="2"/>')
        parts.append(
            f'<text x="616" y="{y + 11}" fill="#cbd5e1" font-size="10">'
            f"{tpot_v * 1000.0:.1f}ms</text>"
        )
    ttft_line = 165.0 + min(170.0, (ttft_slo / max_ttft) * 170.0)
    tpot_line = 440.0 + min(170.0, (tpot_slo / max_tpot) * 170.0)
    parts.append(
        f'<line x1="{ttft_line:.1f}" y1="34" x2="{ttft_line:.1f}" y2="{height - 12}" '
        'stroke="#38bdf8" stroke-dasharray="3 2" stroke-width="1.2"/>'
        f'<line x1="{tpot_line:.1f}" y1="34" x2="{tpot_line:.1f}" y2="{height - 12}" '
        'stroke="#38bdf8" stroke-dasharray="3 2" stroke-width="1.2"/>'
    )
    parts.append("</svg>")
    return "".join(parts)


def _svg_rate_cliff(cliff_doc: Mapping[str, Any]) -> str:
    points = cliff_doc.get("points") or []
    width, height = 720, 190
    pad_l, pad_r, pad_t, pad_b = 46, 24, 32, 28
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b
    parts = [
        f'<svg viewBox="0 0 {width} {height}" '
        'role="img" aria-label="Rate-cliff attainment curves">',
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="#0f172a" rx="8"/>',
        '<text x="16" y="21" fill="#cbd5e1" font-size="12" font-weight="600">'
        "Rate-Cliff Sweep: SLO Attainment vs. Offered Request Rate (req/s)</text>",
        f'<rect x="{pad_l}" y="{pad_t}" width="{plot_w}" height="{plot_h}" fill="#1e293b" rx="4"/>',
    ]
    if not points:
        parts.append("</svg>")
        return "".join(parts)

    max_rps = max(1.0, max(float(pt.get("offered_rps", 0.0)) for pt in points))
    series: dict[str, list[tuple[float, float]]] = {}
    for pt in points:
        rps = float(pt.get("offered_rps", 0.0))
        for strat in pt.get("strategies") or []:
            sid = str(strat.get("strategy_id", ""))
            series.setdefault(sid, []).append((rps, float(strat.get("attainment", 0.0))))

    palette = ("#22d3ee", "#f59e0b", "#e879f9", "#22c55e", "#94a3b8")
    for idx, (_sid, coords) in enumerate(list(series.items())[:5]):
        poly = " ".join(
            f"{pad_l + (rps / max_rps) * plot_w:.1f},"
            f"{pad_t + plot_h - max(0.0, min(1.0, att)) * plot_h:.1f}"
            for rps, att in coords
        )
        color = palette[idx % len(palette)]
        parts.append(f'<polyline fill="none" stroke="{color}" stroke-width="2" points="{poly}"/>')
    target = float(cliff_doc.get("target_attainment", 0.95))
    ty = pad_t + plot_h - max(0.0, min(1.0, target)) * plot_h
    parts.append(
        f'<line x1="{pad_l}" y1="{ty:.1f}" x2="{pad_l + plot_w}" y2="{ty:.1f}" '
        'stroke="#38bdf8" stroke-dasharray="4 3" stroke-width="1.2"/>'
        f'<text x="{pad_l + plot_w}" y="{height - 8}" fill="#94a3b8" font-size="10" '
        f'text-anchor="end">{max_rps:.1f} req/s</text>'
    )
    parts.append("</svg>")
    return "".join(parts)


def render_html_report(
    report: CounterfactualReport | Mapping[str, Any],
    *,
    rate_cliff: RateCliffResult | Mapping[str, Any] | None = None,
    card: ProfileCard | None = None,
    target: FleetTarget = "kubernetes",
) -> str:
    """Render an offline HTML5 counterfactual report with inline SVG charts."""
    doc = (
        report.to_document(include_timelines=True)
        if isinstance(report, CounterfactualReport)
        else dict(report)
    )
    contracts.validate_document(doc, contracts.SIMULATION_REPORT)

    card_meta = doc.get("card") or {}
    slo = doc.get("slo") or {}
    winner = doc.get("winner") or {}
    strategies = doc.get("strategies") or []
    domain = doc.get("domain") or {}
    has_cost = doc.get("gpu_hour_usd") is not None
    has_elastic = any(row.get("mode") == "elastic" for row in strategies)
    trace_label = doc.get("trace_label") or "workload"

    adaptive_row = next(
        (s for s in strategies if s.get("mode") == "elastic"),
        next((s for s in strategies if s.get("mode") == "adaptive"), winner),
    )
    timeline_max_engines = max(
        int(doc.get("num_engines", 2)),
        int(adaptive_row.get("peak_active_engines") or 0),
    )
    bars_svg = _svg_attainment_bars(strategies, str(winner.get("strategy_id", "")))
    timeline_svg = _svg_split_timeline(
        adaptive_row.get("split_timeline") or [],
        adaptive_row.get("flips") or [],
        timeline_max_engines,
    )
    latency_svg = _svg_latency_percentiles(strategies, slo)

    cliff_section = ""
    if rate_cliff is not None:
        cliff_doc = (
            rate_cliff.to_document()
            if isinstance(rate_cliff, RateCliffResult)
            else dict(rate_cliff)
        )
        cliff_section = (
            '<section class="panel"><h2>Rate-Cliff Envelope</h2>'
            + _svg_rate_cliff(cliff_doc)
            + "</section>"
        )

    fleet_section = ""
    if card is not None and isinstance(report, CounterfactualReport):
        yaml_snippet = render_fleet_yaml(report, card=card, target=target)
        fleet_section = (
            f'<section class="panel"><h2>Winning NarwhalFleet ({_esc(target)})</h2>'
            f"<pre>{_esc(yaml_snippet)}</pre></section>"
        )

    elastic_headers = (
        "<th>Mean Eng</th><th>Active GPU-h</th><th>Scale +/-</th>" if has_elastic else ""
    )
    cost_header = "<th>USD / 1M tok</th>" if has_cost else ""
    table_rows: list[str] = []
    for row in strategies:
        att_pct = float(row.get("attainment", 0.0)) * 100.0
        gtok = float(row.get("goodput_tokens_per_s", 0.0))
        ttft95 = "-" if row.get("ttft_p95_s") is None else f"{float(row['ttft_p95_s']):.3f}s"
        tpot95 = (
            "-" if row.get("tpot_p95_s") is None else f"{float(row['tpot_p95_s']) * 1000.0:.1f}ms"
        )
        elastic_td = ""
        if has_elastic:
            mean_eng = float(row.get("mean_active_engines") or row.get("num_engines") or 0.0)
            gpu_h = float(row.get("active_gpu_hours") or 0.0)
            up_n = int(row.get("scale_up_events", 0))
            dn_n = int(row.get("scale_down_events", 0))
            elastic_td = f"<td>{mean_eng:.2f}</td><td>{gpu_h:.3f}</td><td>+{up_n}/-{dn_n}</td>"
        cost_td = ""
        if has_cost:
            cval = row.get("usd_per_1m_goodput_tokens")
            cost_td = f"<td>{'-' if cval is None else f'${float(cval):.2f}'}</td>"
        row_cls = ' class="winner"' if row.get("strategy_id") == winner.get("strategy_id") else ""
        table_rows.append(
            f"<tr{row_cls}>"
            f"<td>{_esc(row.get('label', ''))}</td>"
            f"<td>{att_pct:.2f}%</td>"
            f"<td>{gtok:.1f}</td>"
            f"<td>{int(row.get('completed', 0))}</td>"
            f"<td>{int(row.get('refused', 0))}</td>"
            f"<td>{ttft95}</td>"
            f"<td>{tpot95}</td>"
            f"<td>{int(row.get('role_switches', 0))}</td>"
            f"{elastic_td}"
            f"{cost_td}"
            f"<td><code>{_esc(row.get('dominant_bottleneck', 'none'))}</code></td>"
            "</tr>"
        )

    agg_note = _esc(doc.get("aggregated_status", "not_profiled"))
    gain_val = doc.get("adaptive_gain_pp")
    gain_str = "-" if gain_val is None else f"{float(gain_val):+.2f} pp"

    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>Narwhal What-If Report — {_esc(card_meta.get('model', 'Fleet'))}</title>\n"
        "<style>\n"
        "body{font-family:system-ui,-apple-system,sans-serif;background:#020617;color:#e2e8f0;"
        "margin:0;padding:24px;line-height:1.5}"
        ".wrap{max-width:980px;margin:0 auto}"
        "h1{font-size:1.45rem;margin:0 0 6px;color:#f8fafc}"
        "h2{font-size:1.05rem;margin:0 0 12px;color:#bae6fd}"
        ".meta{color:#94a3b8;font-size:0.88rem;margin-bottom:18px}"
        ".cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));"
        "gap:12px;margin-bottom:18px}"
        ".kpi{background:#0f172a;border:1px solid #1e293b;border-radius:8px;padding:12px 14px}"
        ".kpi .k{font-size:0.76rem;color:#94a3b8;text-transform:uppercase}"
        ".kpi .v{font-size:1.2rem;font-weight:700;color:#f8fafc;margin-top:2px}"
        ".panel{background:#0b1120;border:1px solid #1e293b;border-radius:10px;"
        "padding:16px;margin-bottom:18px}"
        "svg{width:100%;height:auto;display:block}"
        "table{width:100%;border-collapse:collapse;font-size:0.84rem}"
        "th,td{padding:8px 9px;border-bottom:1px solid #1e293b;text-align:right}"
        "th:first-child,td:first-child,th:last-child,td:last-child{text-align:left}"
        "tr.winner{background:#052e16}"
        "code,pre{font-family:ui-monospace,monospace;font-size:0.8rem}"
        "pre{background:#0f172a;padding:12px;border-radius:6px;overflow-x:auto;color:#cbd5e1}"
        "@media print{body{background:#fff;color:#0f172a}}"
        '\n</style>\n</head>\n<body>\n<div class="wrap">\n'
        f"<h1>Narwhal Counterfactual Fleet Report — {_esc(card_meta.get('model', 'Fleet'))}</h1>\n"
        f'<div class="meta">Trace: <strong>{_esc(trace_label)}</strong> '
        f"({int(doc.get('offered_requests', 0))} requests) · "
        f"Fleet: {int(doc.get('num_engines', 0))} engines "
        f"({int(doc.get('total_gpus', 0))}x {_esc(card_meta.get('gpu_model', 'GPU'))}, "
        f"TP{int(card_meta.get('tp_size', 1))}) · "
        f"SLO: TTFT &le; {_esc(slo.get('ttft_s'))}s, TPOT &le; {_esc(slo.get('tpot_s'))}s · "
        f"Aggregated baseline: <code>{agg_note}</code></div>\n"
        '<div class="cards">'
        f'<div class="kpi"><div class="k">Winning Strategy</div>'
        f'<div class="v">{_esc(winner.get("label", "-"))}</div></div>'
        f'<div class="kpi"><div class="k">Winner Attainment</div>'
        f'<div class="v">{float(winner.get("attainment", 0.0)) * 100.0:.2f}%</div></div>'
        f'<div class="kpi"><div class="k">Adaptive vs. Best Fixed</div>'
        f'<div class="v">{_esc(gain_str)}</div></div>'
        f'<div class="kpi"><div class="k">Out-of-Domain / Above Batch</div>'
        f'<div class="v">{int(domain.get("out_of_domain_requests", 0))} / '
        f"{int(domain.get('above_measured_requests', 0))}</div></div>"
        "</div>\n"
        f'<section class="panel"><h2>Strategy Attainment</h2>{bars_svg}</section>\n'
        f'<section class="panel"><h2>Adaptive Split &amp; Switch Timeline</h2>'
        f"{timeline_svg}</section>\n"
        f'<section class="panel"><h2>Tail Latency vs. SLO</h2>{latency_svg}</section>\n'
        f"{cliff_section}\n"
        '<section class="panel"><h2>Counterfactual Scorecard</h2>\n'
        "<table><thead><tr><th>Strategy</th><th>Attainment</th><th>Goodput tok/s</th>"
        "<th>Completed</th><th>Refused</th><th>TTFT p95</th><th>TPOT p95</th>"
        f"<th>Flips</th>{elastic_headers}{cost_header}<th>Bottleneck</th></tr></thead>\n"
        f"<tbody>{''.join(table_rows)}</tbody></table></section>\n"
        f"{fleet_section}\n"
        "</div>\n</body>\n</html>\n"
    )


def write_html_report(
    report: CounterfactualReport | Mapping[str, Any],
    path: Path | str,
    *,
    rate_cliff: RateCliffResult | Mapping[str, Any] | None = None,
    card: ProfileCard | None = None,
    target: FleetTarget = "kubernetes",
    overwrite: bool = True,
) -> Path:
    """Write an offline HTML5 counterfactual report to `path` and return the path."""
    destination = Path(path)
    if not overwrite and (destination.exists() or destination.is_symlink()):
        raise FileExistsError(f"{destination} already exists")
    destination.parent.mkdir(parents=True, exist_ok=True)
    rendered = render_html_report(report, rate_cliff=rate_cliff, card=card, target=target)
    destination.write_text(rendered, encoding="utf-8")
    return destination
