"""Continuous multi-phase open-loop trace runner and per-window SLO goodput scorer."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import random
import resource
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from narwhal.engines.stream import event_choices, parse_event
from tools.measurement.attainment import DEFAULT_SHARE, percentiles
from tools.measurement.benchmark_evidence import gpu_evidence
from tools.measurement.gpu_usage import READINGS

DESCRIPTION = (
    "Run a continuous multi-phase open-loop trace without restarting servers, or score recorded "
    "phase request rows and DCGM GPU samples into single-SLO or multi-SLO unit-economics summaries."
)

ENDPOINTS = ("/v1/completions", "/v1/chat/completions")
ARRIVALS = ("uniform", "poisson")
RECOVERY_STREAK = 5
DEFAULT_TTFT_GRID_S = (1.0, 1.5, 2.1, 2.5)
DEFAULT_TPOT_GRID_S = (0.012, 0.015, 0.020, 0.025, 0.030, 0.035, 0.045, 0.070)
DEFAULT_KWH_USD = 0.10
DEFAULT_PUE = 1.25
# Distinct common English words so BPE tokenizers map roughly one word per token without control
# tokens, while shared-prefix blocks hit prefix caches identically across OpenAI frontends.
VOCAB = (
    "alpha",
    "bravo",
    "charlie",
    "delta",
    "echo",
    "foxtrot",
    "golf",
    "hotel",
    "india",
    "juliet",
    "kilo",
    "lima",
    "mike",
    "november",
    "oscar",
    "papa",
    "quebec",
    "romeo",
    "sierra",
    "tango",
    "uniform",
    "victor",
    "whiskey",
    "xray",
    "yankee",
    "zulu",
    "north",
    "south",
    "east",
    "west",
    "river",
    "mountain",
)


@dataclass(frozen=True, slots=True)
class ScheduledRequest:
    """One scheduled open-loop request inside a named phase window."""

    index: int
    phase: str
    phase_index: int
    offset_s: float
    phase_offset_s: float
    input_tokens: int
    output_tokens: int
    prefix_tokens: int
    session_id: str | None


def _positive(value: object, name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError(f"{name} must be finite and positive")
    return float(value)


def _non_negative(value: object, name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not math.isfinite(value)
        or value < 0
    ):
        raise ValueError(f"{name} must be finite and non-negative")
    return float(value)


def _parse_float_grid(raw: str | Sequence[float], name: str) -> tuple[float, ...]:
    items: list[float] = []
    if isinstance(raw, str):
        parts = [part.strip() for part in raw.split(",") if part.strip()]
        if not parts:
            raise ValueError(f"{name} must list at least one positive number")
        for part in parts:
            try:
                parsed = float(part)
            except ValueError as error:
                raise ValueError(f"{name} contains non-numeric entry {part!r}") from error
            items.append(_positive(parsed, name))
    else:
        items.extend(_positive(entry, name) for entry in raw)
        if not items:
            raise ValueError(f"{name} must list at least one positive number")
    deduped: list[float] = []
    for val in items:
        if val not in deduped:
            deduped.append(val)
    return tuple(deduped)


def _positive_int(value: object, name: str, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value


def _identifier(value: object) -> bool:
    return isinstance(value, str) and bool(value) and all(c.isalnum() or c in "-_" for c in value)


def write_private_json(path: Path, value: object) -> None:
    """Write a JSON document to a new owner-only file."""
    with open(
        path, "x", encoding="utf-8", opener=lambda p, flags: os.open(p, flags, 0o600)
    ) as stream:
        json.dump(value, stream, indent=2, allow_nan=False)
        stream.write("\n")


def load_phases(path: Path) -> dict[str, Any]:
    """Read and validate a multi-phase open-loop trace specification."""
    return validate_phases(json.loads(path.read_text(encoding="utf-8")))


def validate_phases(spec: dict[str, Any]) -> dict[str, Any]:
    """Validate a multi-phase trace dictionary and return it."""
    if not isinstance(spec, dict) or spec.get("schema") != 1:
        raise ValueError("phase trace spec requires schema 1")
    endpoint = spec.get("endpoint", "/v1/chat/completions")
    if endpoint not in ENDPOINTS:
        raise ValueError(f"endpoint must be one of {', '.join(ENDPOINTS)}")
    _positive_int(spec.get("seed", 42), "seed", minimum=0)
    _positive(spec.get("request_timeout_s", 120.0), "request_timeout_s")
    slo = spec.get("slo")
    if not isinstance(slo, dict):
        raise ValueError("phase trace spec requires an slo object")
    _positive(slo.get("ttft_s"), "slo.ttft_s")
    _positive(slo.get("tpot_s"), "slo.tpot_s")
    share = slo.get("share", DEFAULT_SHARE)
    if isinstance(share, bool) or not isinstance(share, int | float) or not 0 < share <= 1:
        raise ValueError("slo.share must be above 0 and at most 1")
    phases = spec.get("phases")
    if not isinstance(phases, list) or not phases:
        raise ValueError("phase trace spec requires a nonempty phases array")
    seen: set[str] = set()
    for phase in phases:
        if not isinstance(phase, dict):
            raise ValueError("each phase must be an object")
        name = phase.get("name")
        if not _identifier(name):
            raise ValueError(
                "phase name must contain only letters, digits, hyphens, or underscores"
            )
        assert isinstance(name, str)
        if name in seen:
            raise ValueError(f"duplicate phase name: {name}")
        seen.add(name)
        _positive(phase.get("duration_s"), f"{name}.duration_s")
        _positive(phase.get("rate_rps"), f"{name}.rate_rps")
        inp = _positive_int(phase.get("input_tokens"), f"{name}.input_tokens")
        _positive_int(phase.get("output_tokens"), f"{name}.output_tokens")
        prefix = _positive_int(phase.get("prefix_tokens", 0), f"{name}.prefix_tokens", minimum=0)
        if prefix >= inp:
            raise ValueError(f"{name}.prefix_tokens must be smaller than input_tokens")
        _positive_int(phase.get("sessions", 0), f"{name}.sessions", minimum=0)
        if phase.get("arrival", "uniform") not in ARRIVALS:
            raise ValueError(f"{name}.arrival must be one of {', '.join(ARRIVALS)}")
    return spec


def build_schedule(spec: Mapping[str, Any]) -> tuple[list[ScheduledRequest], list[dict[str, Any]]]:
    """Deterministic open-loop arrival schedule and phase window metadata across all phases."""
    seed = int(spec.get("seed", 42))
    cursor = 0.0
    index = 0
    scheduled: list[ScheduledRequest] = []
    windows: list[dict[str, Any]] = []
    for phase_num, phase in enumerate(spec["phases"]):
        name = str(phase["name"])
        duration_s = float(phase["duration_s"])
        rate_rps = float(phase["rate_rps"])
        inp = int(phase["input_tokens"])
        out = int(phase["output_tokens"])
        prefix = int(phase.get("prefix_tokens", 0))
        sessions = int(phase.get("sessions", 0))
        arrival = phase.get("arrival", "uniform")
        rng = random.Random(f"{seed}:phase:{phase_num}:{name}")
        offsets: list[float] = []
        if arrival == "uniform":
            count = max(1, round(duration_s * rate_rps))
            step = duration_s / count
            offsets = [i * step for i in range(count)]
        else:
            t = 0.0
            while True:
                t += rng.expovariate(rate_rps)
                if t >= duration_s:
                    break
                offsets.append(t)
        for local_idx, rel in enumerate(offsets):
            session_id = f"{name}-s{local_idx % sessions}" if sessions > 0 else None
            scheduled.append(
                ScheduledRequest(
                    index=index,
                    phase=name,
                    phase_index=phase_num,
                    offset_s=cursor + rel,
                    phase_offset_s=rel,
                    input_tokens=inp,
                    output_tokens=out,
                    prefix_tokens=prefix,
                    session_id=session_id,
                )
            )
            index += 1
        windows.append(
            {
                "name": name,
                "start_offset_s": cursor,
                "end_offset_s": cursor + duration_s,
                "duration_s": duration_s,
                "configured_rate_rps": rate_rps,
                "offered": len(offsets),
            }
        )
        cursor += duration_s
    return scheduled, windows


def prompt_text(item: ScheduledRequest, seed: int) -> str:
    """Deterministic word prompt with optional session-shared prefix block."""
    parts: list[str] = []
    if item.prefix_tokens > 0:
        prefix_key = item.session_id or f"shared-{item.phase}"
        prefix_rng = random.Random(f"{seed}:prefix:{prefix_key}")
        parts.extend(prefix_rng.choice(VOCAB) for _ in range(item.prefix_tokens))
    suffix_len = item.input_tokens - item.prefix_tokens
    suffix_rng = random.Random(f"{seed}:suffix:{item.index}")
    parts.extend(suffix_rng.choice(VOCAB) for _ in range(suffix_len))
    return " ".join(parts)


def request_body(model: str, endpoint: str, prompt: str, output_tokens: int) -> dict[str, Any]:
    """Streaming OpenAI request payload compatible with Narwhal, vLLM and Dynamo frontends."""
    common: dict[str, Any] = {
        "model": model,
        "max_tokens": output_tokens,
        "ignore_eos": True,
        "temperature": 0.0,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if endpoint == "/v1/chat/completions":
        return common | {"messages": [{"role": "user", "content": prompt}]}
    return common | {"prompt": prompt}


_DELTA_TOKEN_FIELDS = (
    "content",
    "reasoning",
    "reasoning_content",
    "tool_calls",
    "function_call",
    "refusal",
)


def _chunk_has_token(choice: Mapping[str, Any]) -> bool:
    if isinstance(choice.get("text"), str) and choice["text"]:
        return True
    delta = choice.get("delta")
    if isinstance(delta, Mapping):
        return any(bool(delta.get(field)) for field in _DELTA_TOKEN_FIELDS)
    return False


async def send_one(
    client: httpx.AsyncClient,
    base: str,
    endpoint: str,
    model: str,
    item: ScheduledRequest,
    seed: int,
    scheduled_mono: float,
    timeout_s: float,
    *,
    clock: Callable[[], float] = time.monotonic,
    wall_clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Send one streaming request and record status, outcome, TTFT, TPOT and token counts."""
    started_mono = clock()
    started_epoch = wall_clock()
    headers = {"x-request-id": f"phase-{item.index}"}
    if item.session_id is not None:
        headers["x-correlation-id"] = item.session_id
    body = request_body(model, endpoint, prompt_text(item, seed), item.output_tokens)
    row: dict[str, Any] = {
        "index": item.index,
        "phase": item.phase,
        "phase_index": item.phase_index,
        "offset_s": item.offset_s,
        "phase_offset_s": item.phase_offset_s,
        "schedule_lag_s": max(0.0, started_mono - scheduled_mono),
        "started_epoch_s": started_epoch,
        "finished_epoch_s": None,
        "status_code": None,
        "outcome": "error",
        "ttft_s": None,
        "tpot_s": None,
        "input_tokens": None,
        "output_tokens": 0,
        "session_id": item.session_id,
    }
    first_mono: float | None = None
    last_mono: float | None = None
    chunk_tokens = 0
    usage_output: int | None = None
    done = False
    try:
        async with asyncio.timeout(timeout_s):
            async with client.stream(
                "POST", base + endpoint, json=body, headers=headers
            ) as response:
                row["status_code"] = response.status_code
                if response.status_code != 200:
                    await response.aread()
                    row["outcome"] = f"http_{response.status_code}"
                    return row
                async for line in response.aiter_lines():
                    parsed = parse_event(line)
                    if parsed.done:
                        done = True
                        break
                    event = parsed.data
                    if event is None:
                        continue
                    now_mono = clock()
                    for choice in event_choices(event):
                        if _chunk_has_token(choice):
                            chunk_tokens += 1
                            if first_mono is None:
                                first_mono = now_mono
                            last_mono = now_mono
                    usage = event.get("usage")
                    if isinstance(usage, dict):
                        if isinstance(usage.get("prompt_tokens"), int):
                            row["input_tokens"] = usage["prompt_tokens"]
                        if isinstance(usage.get("completion_tokens"), int):
                            usage_output = usage["completion_tokens"]
                tokens = usage_output if usage_output is not None else chunk_tokens
                row["output_tokens"] = tokens
                if first_mono is None or tokens < 1 or (not done and usage_output is None):
                    row["outcome"] = "incomplete_stream"
                else:
                    row["outcome"] = "completed"
    except TimeoutError:
        row["outcome"] = "timeout"
    except httpx.HTTPError as error:
        row["outcome"] = "transport_error"
        row["error"] = str(error)[:512]
    finally:
        row["finished_epoch_s"] = wall_clock()
        if first_mono is not None:
            row["ttft_s"] = first_mono - started_mono
        if first_mono is not None and last_mono is not None and row["output_tokens"] >= 2:
            row["tpot_s"] = (last_mono - first_mono) / (row["output_tokens"] - 1)
    return row


def _status_bucket(code: object) -> str:
    if code == 200:
        return "200"
    if code == 429:
        return "429"
    if isinstance(code, int) and 500 <= code <= 599:
        return "5xx"
    return "other"


def _classify_row(row: Mapping[str, Any], ttft_s: float, tpot_s: float) -> str | None:
    outcome = str(row.get("outcome") or "error")
    if outcome != "completed":
        return outcome
    ttft = row.get("ttft_s")
    tpot = row.get("tpot_s")
    tokens = row.get("output_tokens", 0)
    ttft_ok = isinstance(ttft, int | float) and not isinstance(ttft, bool) and ttft <= ttft_s
    tpot_ok = (
        (isinstance(tpot, int | float) and not isinstance(tpot, bool) and tpot <= tpot_s)
        if tpot is not None
        else tokens == 1
    )
    if ttft_ok and tpot_ok:
        return None
    if not ttft_ok and tpot_ok:
        return "ttft_exceeded"
    if ttft_ok and not tpot_ok:
        return "tpot_exceeded"
    return "both_exceeded"


def _recovery_offset(rows: Sequence[Mapping[str, Any]], ttft_s: float) -> float | None:
    ordered = sorted(rows, key=lambda r: float(r.get("phase_offset_s", 0.0)))
    completed = [
        r for r in ordered if r.get("outcome") == "completed" and r.get("ttft_s") is not None
    ]
    if not completed:
        return None
    streak = 0
    start_offset: float | None = None
    for row in completed:
        if float(row["ttft_s"]) <= ttft_s:
            if streak == 0:
                start_offset = float(row.get("phase_offset_s", 0.0))
            streak += 1
            if streak >= RECOVERY_STREAK:
                return start_offset
        else:
            streak = 0
            start_offset = None
    return start_offset


def _wh_per_1k_tokens(energy_j: float | None, goodput_tokens: int) -> float | None:
    if energy_j is None or goodput_tokens <= 0:
        return None
    return (energy_j / 3600.0) / (goodput_tokens / 1000.0)


def _exporter_gpu_count(gpu_exporters: Mapping[str, Any] | None) -> int | None:
    if not gpu_exporters:
        return None
    uuids = {
        gpu.lower()
        for item in gpu_exporters.values()
        if isinstance(item, Mapping)
        for gpu in (item.get("gpus") or [])
        if isinstance(gpu, str) and gpu
    }
    return len(uuids) if uuids else None


def _tco_per_1m_tokens(
    goodput_tokens: int,
    duration_s: float,
    *,
    gpus: int | None,
    gpu_hour_usd: float | None,
    energy_j: float | None,
    kwh_usd: float,
    pue: float,
) -> float | None:
    if goodput_tokens <= 0 or gpus is None or gpu_hour_usd is None:
        return None
    compute_usd = gpus * (duration_s / 3600.0) * gpu_hour_usd
    if kwh_usd == 0.0:
        electricity_usd = 0.0
    elif energy_j is None:
        return None
    else:
        electricity_usd = (energy_j / 3_600_000.0) * pue * kwh_usd
    return ((compute_usd + electricity_usd) / goodput_tokens) * 1_000_000.0


def _fleet_size_multiplier(
    goodput_tok_per_s: float,
    reference_goodput_tok_per_s: float | None,
) -> float | None:
    if (
        reference_goodput_tok_per_s is None
        or reference_goodput_tok_per_s <= 0.0
        or goodput_tok_per_s <= 0.0
    ):
        return None
    return reference_goodput_tok_per_s / goodput_tok_per_s


def _score_window(
    rows: Sequence[Mapping[str, Any]],
    offered: int,
    duration_s: float,
    ttft_limit_s: float,
    tpot_limit_s: float,
    share: float,
    energy_j: float | None = None,
    *,
    gpus: int | None = None,
    gpu_hour_usd: float | None = None,
    kwh_usd: float = DEFAULT_KWH_USD,
    pue: float = DEFAULT_PUE,
    reference_goodput_tok_per_s: float | None = None,
) -> dict[str, Any]:
    if len(rows) > offered:
        raise ValueError(f"recorded {len(rows)} rows for a window offering {offered} requests")
    statuses = {"200": 0, "429": 0, "5xx": 0, "other": 0}
    misses: dict[str, int] = {
        "ttft_exceeded": 0,
        "tpot_exceeded": 0,
        "both_exceeded": 0,
    }
    ttfts: list[float] = []
    tpots: list[float] = []
    completed = within = goodput_tokens = completed_tokens = 0
    for row in rows:
        statuses[_status_bucket(row.get("status_code"))] += 1
        reason = _classify_row(row, ttft_limit_s, tpot_limit_s)
        if row.get("outcome") == "completed":
            completed += 1
            tokens = int(row.get("output_tokens") or 0)
            completed_tokens += tokens
            if isinstance(row.get("ttft_s"), int | float):
                ttfts.append(float(row["ttft_s"]))
            if isinstance(row.get("tpot_s"), int | float):
                tpots.append(float(row["tpot_s"]))
            if reason is None:
                within += 1
                goodput_tokens += tokens
        if reason is not None:
            misses[reason] = misses.get(reason, 0) + 1
    misses["unrecorded"] = offered - len(rows)
    attainment = within / offered if offered > 0 else 0.0
    goodput_tok_per_s = goodput_tokens / duration_s
    goodput_per_gpu = goodput_tok_per_s / gpus if gpus is not None else None
    return {
        "offered": offered,
        "recorded": len(rows),
        "completed": completed,
        "within_slo": within,
        "attainment": attainment,
        "met": attainment >= share,
        "duration_s": duration_s,
        "offered_rps": offered / duration_s,
        "goodput_rps": within / duration_s,
        "completed_output_tokens": completed_tokens,
        "goodput_output_tokens": goodput_tokens,
        "goodput_tok_per_s": goodput_tok_per_s,
        "goodput_tok_per_s_per_gpu": goodput_per_gpu,
        "fleet_size_multiplier": _fleet_size_multiplier(
            goodput_tok_per_s, reference_goodput_tok_per_s
        ),
        "tco_per_1m_goodput_tokens": _tco_per_1m_tokens(
            goodput_tokens,
            duration_s,
            gpus=gpus,
            gpu_hour_usd=gpu_hour_usd,
            energy_j=energy_j,
            kwh_usd=kwh_usd,
            pue=pue,
        ),
        "status_counts": statuses,
        "misses": misses,
        "ttft_s": percentiles(ttfts),
        "tpot_s": percentiles(tpots),
        "recovery_to_ttft_slo_s": _recovery_offset(rows, ttft_limit_s),
        "energy_j": energy_j,
        "wh_per_1k_goodput_tokens": _wh_per_1k_tokens(energy_j, goodput_tokens),
    }


_GPU_METRIC_NAMES = tuple(name for pairs in READINGS.values() for name, _ in pairs)


def _trim_gpu_samples(samples: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    trimmed: list[dict[str, Any]] = []
    for sample in samples:
        item = dict(sample)
        for key, value in list(item.items()):
            if key.startswith("gpu:") and isinstance(value, str):
                item[key] = "\n".join(
                    line for line in value.splitlines() if line.startswith(_GPU_METRIC_NAMES)
                )
        trimmed.append(item)
    return trimmed


def _validate_economics(
    gpus: int | None,
    gpu_hour_usd: float | None,
    kwh_usd: float,
    pue: float,
) -> tuple[int | None, float | None, float, float]:
    resolved_gpus = _positive_int(gpus, "gpus") if gpus is not None else None
    resolved_gpu_usd = _positive(gpu_hour_usd, "gpu_hour_usd") if gpu_hour_usd is not None else None
    resolved_kwh = _non_negative(kwh_usd, "kwh_usd")
    resolved_pue = _positive(pue, "pue")
    if resolved_pue < 1.0:
        raise ValueError("pue must be >= 1.0")
    return resolved_gpus, resolved_gpu_usd, resolved_kwh, resolved_pue


def _group_rows_by_phase(
    windows: Sequence[Mapping[str, Any]],
    rows: Sequence[Mapping[str, Any]],
) -> dict[str, list[Mapping[str, Any]]]:
    by_phase: dict[str, list[Mapping[str, Any]]] = {str(w["name"]): [] for w in windows}
    for row in rows:
        phase = str(row.get("phase", ""))
        if phase not in by_phase:
            raise ValueError(f"row references unknown phase {phase!r}")
        by_phase[phase].append(row)
    return by_phase


def _compute_window_energies(
    windows: Sequence[Mapping[str, Any]],
    by_phase: Mapping[str, Sequence[Mapping[str, Any]]],
    rows: Sequence[Mapping[str, Any]],
    gpu_samples: Sequence[Mapping[str, Any]] | None,
    gpu_exporters: Mapping[str, Any] | None,
) -> tuple[dict[str, float | None], float | None]:
    prepared = _trim_gpu_samples(gpu_samples) if gpu_samples and gpu_exporters else None

    def window_energy(subset: Sequence[Mapping[str, Any]]) -> float | None:
        if not prepared or not gpu_exporters or not subset:
            return None
        starts = [
            float(r["started_epoch_s"])
            for r in subset
            if isinstance(r.get("started_epoch_s"), int | float)
        ]
        ends = [
            float(r["finished_epoch_s"])
            for r in subset
            if isinstance(r.get("finished_epoch_s"), int | float)
        ]
        if not starts or not ends or max(ends) <= min(starts):
            return None
        usage = gpu_evidence(prepared, dict(gpu_exporters), (min(starts), max(ends)), None)
        return None if usage is None else usage["energy_j"]

    phase_energies = {str(w["name"]): window_energy(by_phase[str(w["name"])]) for w in windows}
    return phase_energies, window_energy(rows)


def score_phases(
    spec: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    *,
    gpu_samples: Sequence[Mapping[str, Any]] | None = None,
    gpu_exporters: Mapping[str, Any] | None = None,
    gpus: int | None = None,
    gpu_hour_usd: float | None = None,
    kwh_usd: float = DEFAULT_KWH_USD,
    pue: float = DEFAULT_PUE,
    reference_rows: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Score per-phase and overall SLO goodput, HTTP statuses, percentiles and unit economics."""
    validated = validate_phases(dict(spec))
    resolved_gpus, resolved_gpu_usd, resolved_kwh, resolved_pue = _validate_economics(
        gpus if gpus is not None else _exporter_gpu_count(gpu_exporters),
        gpu_hour_usd,
        kwh_usd,
        pue,
    )
    _, windows = build_schedule(validated)
    slo = validated["slo"]
    ttft_s = float(slo["ttft_s"])
    tpot_s = float(slo["tpot_s"])
    share = float(slo.get("share", DEFAULT_SHARE))
    by_phase = _group_rows_by_phase(windows, rows)
    ref_by_phase = (
        _group_rows_by_phase(windows, reference_rows) if reference_rows is not None else None
    )
    phase_energies, agg_energy = _compute_window_energies(
        windows, by_phase, rows, gpu_samples, gpu_exporters
    )

    per_phase: dict[str, dict[str, Any]] = {}
    for window in windows:
        name = window["name"]
        ref_tps: float | None = None
        if ref_by_phase is not None:
            ref_scored = _score_window(
                ref_by_phase[name],
                window["offered"],
                window["duration_s"],
                ttft_s,
                tpot_s,
                share,
            )
            ref_tps = float(ref_scored["goodput_tok_per_s"])
        per_phase[name] = _score_window(
            by_phase[name],
            window["offered"],
            window["duration_s"],
            ttft_s,
            tpot_s,
            share,
            phase_energies[name],
            gpus=resolved_gpus,
            gpu_hour_usd=resolved_gpu_usd,
            kwh_usd=resolved_kwh,
            pue=resolved_pue,
            reference_goodput_tok_per_s=ref_tps,
        )
    total_offered = sum(w["offered"] for w in windows)
    total_duration = sum(w["duration_s"] for w in windows)
    ref_agg_tps: float | None = None
    if reference_rows is not None:
        ref_agg = _score_window(
            reference_rows,
            total_offered,
            total_duration,
            ttft_s,
            tpot_s,
            share,
        )
        ref_agg_tps = float(ref_agg["goodput_tok_per_s"])
    aggregate = _score_window(
        rows,
        total_offered,
        total_duration,
        ttft_s,
        tpot_s,
        share,
        agg_energy,
        gpus=resolved_gpus,
        gpu_hour_usd=resolved_gpu_usd,
        kwh_usd=resolved_kwh,
        pue=resolved_pue,
        reference_goodput_tok_per_s=ref_agg_tps,
    )
    return {
        "schema": 1,
        "slo": {"ttft_s": ttft_s, "tpot_s": tpot_s, "share": share},
        "unit_economics": {
            "gpus": resolved_gpus,
            "gpu_hour_usd": resolved_gpu_usd,
            "kwh_usd": resolved_kwh,
            "pue": resolved_pue,
        },
        "aggregate": aggregate,
        "phases": per_phase,
    }


def sweep_slo_grid(
    spec: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    *,
    ttft_grid_s: Sequence[float] = DEFAULT_TTFT_GRID_S,
    tpot_grid_s: Sequence[float] = DEFAULT_TPOT_GRID_S,
    gpu_samples: Sequence[Mapping[str, Any]] | None = None,
    gpu_exporters: Mapping[str, Any] | None = None,
    gpus: int | None = None,
    gpu_hour_usd: float | None = 4.50,
    kwh_usd: float = DEFAULT_KWH_USD,
    pue: float = DEFAULT_PUE,
    reference_rows: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Score recorded phase rows and DCGM energy across a grid of TTFT and TPOT thresholds."""
    validated = validate_phases(dict(spec))
    ttfts = _parse_float_grid(ttft_grid_s, "ttft_grid_s")
    tpots = _parse_float_grid(tpot_grid_s, "tpot_grid_s")
    resolved_gpus, resolved_gpu_usd, resolved_kwh, resolved_pue = _validate_economics(
        gpus if gpus is not None else _exporter_gpu_count(gpu_exporters),
        gpu_hour_usd,
        kwh_usd,
        pue,
    )
    _, windows = build_schedule(validated)
    share = float(validated["slo"].get("share", DEFAULT_SHARE))
    by_phase = _group_rows_by_phase(windows, rows)
    ref_by_phase = (
        _group_rows_by_phase(windows, reference_rows) if reference_rows is not None else None
    )
    phase_energies, agg_energy = _compute_window_energies(
        windows, by_phase, rows, gpu_samples, gpu_exporters
    )
    total_offered = sum(w["offered"] for w in windows)
    total_duration = sum(w["duration_s"] for w in windows)

    cells: list[dict[str, Any]] = []
    for ttft_s in ttfts:
        for tpot_s in tpots:
            per_phase: dict[str, dict[str, Any]] = {}
            for window in windows:
                name = window["name"]
                ref_tps: float | None = None
                if ref_by_phase is not None:
                    ref_scored = _score_window(
                        ref_by_phase[name],
                        window["offered"],
                        window["duration_s"],
                        ttft_s,
                        tpot_s,
                        share,
                    )
                    ref_tps = float(ref_scored["goodput_tok_per_s"])
                per_phase[name] = _score_window(
                    by_phase[name],
                    window["offered"],
                    window["duration_s"],
                    ttft_s,
                    tpot_s,
                    share,
                    phase_energies[name],
                    gpus=resolved_gpus,
                    gpu_hour_usd=resolved_gpu_usd,
                    kwh_usd=resolved_kwh,
                    pue=resolved_pue,
                    reference_goodput_tok_per_s=ref_tps,
                )
            ref_agg_tps: float | None = None
            if reference_rows is not None:
                ref_agg = _score_window(
                    reference_rows,
                    total_offered,
                    total_duration,
                    ttft_s,
                    tpot_s,
                    share,
                )
                ref_agg_tps = float(ref_agg["goodput_tok_per_s"])
            aggregate = _score_window(
                rows,
                total_offered,
                total_duration,
                ttft_s,
                tpot_s,
                share,
                agg_energy,
                gpus=resolved_gpus,
                gpu_hour_usd=resolved_gpu_usd,
                kwh_usd=resolved_kwh,
                pue=resolved_pue,
                reference_goodput_tok_per_s=ref_agg_tps,
            )
            cells.append(
                {
                    "slo": {
                        "ttft_s": ttft_s,
                        "tpot_s": tpot_s,
                        "min_tok_per_s_per_user": round(1.0 / tpot_s, 3),
                        "share": share,
                    },
                    "aggregate": aggregate,
                    "phases": per_phase,
                }
            )
    return {
        "schema": 1,
        "ttft_grid_s": list(ttfts),
        "tpot_grid_s": list(tpots),
        "share": share,
        "unit_economics": {
            "gpus": resolved_gpus,
            "gpu_hour_usd": resolved_gpu_usd,
            "kwh_usd": resolved_kwh,
            "pue": resolved_pue,
        },
        "cells": cells,
    }


_CLIENT_SHARDS = 64
_SHARD_CONNECTIONS = 512


def _raise_nofile(minimum: int = 65535) -> None:
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    except (AttributeError, OSError, ValueError):
        return
    target = min(hard, minimum) if hard > 0 else minimum
    if soft < target:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
        except (OSError, ValueError):
            return


async def execute_phases(
    base: str,
    model: str,
    spec: Mapping[str, Any],
    out: Path,
    headers: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run all phases across sharded HTTP pools and write requests.jsonl and summary.json."""
    validated = validate_phases(dict(spec))
    schedule, _ = build_schedule(validated)
    endpoint = str(validated.get("endpoint", "/v1/chat/completions"))
    seed = int(validated.get("seed", 42))
    timeout_s = float(validated.get("request_timeout_s", 120.0))
    _raise_nofile()
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    shard_count = min(_CLIENT_SHARDS, max(1, len(schedule)))
    limits = httpx.Limits(
        max_connections=_SHARD_CONNECTIONS,
        max_keepalive_connections=_SHARD_CONNECTIONS,
        keepalive_expiry=4.0,
    )
    client_headers = dict(headers or {})
    rows: list[dict[str, Any]] = []
    async with AsyncExitStack() as stack:
        clients = [
            await stack.enter_async_context(
                httpx.AsyncClient(
                    headers=client_headers, timeout=None, trust_env=False, limits=limits
                )
            )
            for _ in range(shard_count)
        ]
        origin_mono = time.monotonic()
        in_flight: set[asyncio.Task[None]] = set()
        with open(
            out / "requests.jsonl", "x", encoding="utf-8", opener=lambda p, f: os.open(p, f, 0o600)
        ) as stream:

            def _release(done: asyncio.Task[None]) -> None:
                if not done.cancelled() and done.exception() is None:
                    in_flight.discard(done)

            async def send_and_record(item: ScheduledRequest, target: float) -> None:
                client = clients[item.index % shard_count]
                row = await send_one(client, base, endpoint, model, item, seed, target, timeout_s)
                rows.append(row)
                stream.write(json.dumps(row, allow_nan=False) + "\n")
                if len(rows) % 32 == 0:
                    stream.flush()

            for item in schedule:
                target = origin_mono + item.offset_s
                delay = target - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
                task = asyncio.create_task(send_and_record(item, target))
                in_flight.add(task)
                task.add_done_callback(_release)
            if in_flight:
                await asyncio.gather(*tuple(in_flight))
            stream.flush()
    rows.sort(key=lambda r: int(r["index"]))
    summary = score_phases(validated, rows)
    write_private_json(out / "summary.json", summary)
    return summary


def _load_jsonl_rows(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def _add_economics_args(cmd: argparse.ArgumentParser, *, default_gpu_usd: float | None) -> None:
    cmd.add_argument("--gpu-samples", type=Path, help="optional gpu-samples.json path")
    cmd.add_argument(
        "--gpu-exporters", type=Path, help="optional JSON file mapping engine names to GPU UUIDs"
    )
    cmd.add_argument(
        "--gpus",
        type=int,
        help="number of GPUs in the evaluated pool (defaults to unique GPUs in --gpu-exporters)",
    )
    cmd.add_argument(
        "--gpu-hour-usd",
        type=float,
        default=default_gpu_usd,
        help="loaded or CapEx hourly rate per GPU in USD for TCO per 1M goodput tokens",
    )
    cmd.add_argument(
        "--kwh-usd",
        type=float,
        default=DEFAULT_KWH_USD,
        help=f"electricity rate in USD per kWh (default: {DEFAULT_KWH_USD})",
    )
    cmd.add_argument(
        "--pue",
        type=float,
        default=DEFAULT_PUE,
        help=f"facility power usage effectiveness >= 1.0 (default: {DEFAULT_PUE})",
    )
    cmd.add_argument(
        "--reference-requests",
        type=Path,
        help="optional reference requests.jsonl used to compute fleet_size_multiplier",
    )


def main(argv: list[str] | None = None) -> int:
    """Parse CLI arguments to run, score, or sweep SLOs on a multi-phase open-loop trace."""
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    sub = parser.add_subparsers(dest="command", required=True)

    run_cmd = sub.add_parser("run", help="Run a continuous multi-phase open-loop trace")
    run_cmd.add_argument("--base", required=True, help="HTTP base URL of the target endpoint")
    run_cmd.add_argument("--model", required=True, help="served model identifier")
    run_cmd.add_argument("--phases", required=True, type=Path, help="phase trace JSON file")
    run_cmd.add_argument("--out", required=True, type=Path, help="output directory, must not exist")
    run_cmd.add_argument(
        "--api-key-env", help="environment variable containing the optional bearer token"
    )

    score_cmd = sub.add_parser("score", help="Score recorded phase requests and optional GPU usage")
    score_cmd.add_argument("--phases", required=True, type=Path, help="phase trace JSON file")
    score_cmd.add_argument("--requests", required=True, type=Path, help="recorded requests.jsonl")
    score_cmd.add_argument("--out", required=True, type=Path, help="output summary JSON path")
    _add_economics_args(score_cmd, default_gpu_usd=None)

    sweep_cmd = sub.add_parser(
        "sweep-slo",
        help="Score recorded phase requests across a TTFT/TPOT grid with unit economics",
    )
    sweep_cmd.add_argument("--phases", required=True, type=Path, help="phase trace JSON file")
    sweep_cmd.add_argument("--requests", required=True, type=Path, help="recorded requests.jsonl")
    sweep_cmd.add_argument("--out", required=True, type=Path, help="output grid JSON path")
    sweep_cmd.add_argument(
        "--ttft-grid",
        default=",".join(str(x) for x in DEFAULT_TTFT_GRID_S),
        help="comma-separated TTFT thresholds in seconds",
    )
    sweep_cmd.add_argument(
        "--tpot-grid",
        default=",".join(str(x) for x in DEFAULT_TPOT_GRID_S),
        help="comma-separated TPOT thresholds in seconds",
    )
    _add_economics_args(sweep_cmd, default_gpu_usd=4.50)

    args = parser.parse_args(argv)
    try:
        spec = load_phases(args.phases)
        if args.command == "run":
            url = urlsplit(args.base)
            if (
                url.scheme not in ("http", "https")
                or not url.netloc
                or url.username
                or url.password
                or url.query
                or url.fragment
            ):
                parser.error(
                    "--base must be an HTTP URL without embedded credentials, query, or fragment"
                )
            headers: dict[str, str] = {}
            if args.api_key_env:
                token = os.environ.get(args.api_key_env)
                if not token:
                    parser.error("named API key environment variable is empty")
                headers["authorization"] = f"Bearer {token}"
            asyncio.run(execute_phases(args.base.rstrip("/"), args.model, spec, args.out, headers))
            return 0
        rows = _load_jsonl_rows(args.requests)
        ref_rows = _load_jsonl_rows(args.reference_requests) if args.reference_requests else None
        samples = (
            json.loads(args.gpu_samples.read_text(encoding="utf-8")) if args.gpu_samples else None
        )
        exporters = (
            json.loads(args.gpu_exporters.read_text(encoding="utf-8"))
            if args.gpu_exporters
            else None
        )
        if isinstance(exporters, dict) and isinstance(exporters.get("gpu_metrics"), dict):
            exporters = exporters["gpu_metrics"]
        if args.command == "score":
            write_private_json(
                args.out,
                score_phases(
                    spec,
                    rows,
                    gpu_samples=samples,
                    gpu_exporters=exporters,
                    gpus=args.gpus,
                    gpu_hour_usd=args.gpu_hour_usd,
                    kwh_usd=args.kwh_usd,
                    pue=args.pue,
                    reference_rows=ref_rows,
                ),
            )
            return 0
        write_private_json(
            args.out,
            sweep_slo_grid(
                spec,
                rows,
                ttft_grid_s=_parse_float_grid(args.ttft_grid, "ttft_grid"),
                tpot_grid_s=_parse_float_grid(args.tpot_grid, "tpot_grid"),
                gpu_samples=samples,
                gpu_exporters=exporters,
                gpus=args.gpus,
                gpu_hour_usd=args.gpu_hour_usd,
                kwh_usd=args.kwh_usd,
                pue=args.pue,
                reference_rows=ref_rows,
            ),
        )
        return 0
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"Phase trace failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
