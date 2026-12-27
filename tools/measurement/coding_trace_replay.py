"""Deterministic block-hashed production coding-agent trace replay and SLO scorer."""

from __future__ import annotations

import argparse
import asyncio
import functools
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
    "Replay timestamped block-hashed production coding-agent sessions (such as "
    "semianalysisai/cc-traces-weka-062126-256k) with exact 64-token prefix sharing and subagent "
    "fan-outs, and score recorded runs into single-SLO, multi-SLO, and unit-economics summaries."
)

ENDPOINTS = ("/v1/completions", "/v1/chat/completions")
DEFAULT_TTFT_GRID_S = (1.0, 1.5, 2.1, 2.5)
DEFAULT_TPOT_GRID_S = (0.015, 0.020, 0.025, 0.035, 0.045, 0.070)
DEFAULT_KWH_USD = 0.10
DEFAULT_PUE = 1.25

# Basic 3-4 letter English words that tokenize to exactly 1 BPE token per space-prefixed word
# across Qwen, DeepSeek, and Llama tokenizers, preserving 64- and 128-token KV page boundaries.
SINGLE_TOKEN_WORDS = (
    "cat",
    "dog",
    "red",
    "blue",
    "tree",
    "book",
    "road",
    "ship",
    "star",
    "wind",
    "rain",
    "snow",
    "gold",
    "iron",
    "rock",
    "lake",
    "hill",
    "bird",
    "fish",
    "door",
    "wall",
    "hand",
    "foot",
    "time",
    "year",
    "work",
    "home",
    "city",
    "park",
    "line",
    "page",
    "note",
)

_DELTA_TOKEN_FIELDS = (
    "content",
    "reasoning",
    "reasoning_content",
    "tool_calls",
    "function_call",
    "refusal",
)
_GPU_METRIC_NAMES = tuple(name for pairs in READINGS.values() for name, _ in pairs)
_CLIENT_SHARDS = 64
_SHARD_CONNECTIONS = 512


@dataclass(frozen=True, slots=True)
class TraceRequest:
    """One scheduled coding-agent model request preserving block-level prefix hashes."""

    index: int
    session_id: str
    agent_id: str | None
    is_subagent: bool
    offset_s: float
    session_offset_s: float
    input_tokens: int
    target_prompt_words: int
    output_tokens: int
    block_size: int
    scope_key: str
    hash_ids: tuple[int, ...]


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


def _positive_int(value: object, name: str, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value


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


def write_private_json(path: Path, value: object) -> None:
    """Write a JSON document to a new owner-only file."""
    with open(
        path, "x", encoding="utf-8", opener=lambda p, flags: os.open(p, flags, 0o600)
    ) as stream:
        json.dump(value, stream, indent=2, allow_nan=False)
        stream.write("\n")


@functools.lru_cache(maxsize=65536)
def _block_words_text(seed: int, scope_key: str, hash_id: int, block_size: int) -> str:
    rng = random.Random(f"{seed}:block:{scope_key}:{hash_id}:{block_size}")
    return " ".join(rng.choice(SINGLE_TOKEN_WORDS) for _ in range(block_size))


def synthesize_block_prompt(item: TraceRequest, seed: int) -> str:
    """Reconstruct a deterministic prompt whose shared hash_ids produce identical token prefixes."""
    target = max(1, item.target_prompt_words)
    full_blocks_needed = target // item.block_size
    remainder = target % item.block_size
    used_blocks = min(len(item.hash_ids), full_blocks_needed)
    pieces = [
        _block_words_text(seed, item.scope_key, item.hash_ids[idx], item.block_size)
        for idx in range(used_blocks)
    ]
    words_emitted = used_blocks * item.block_size
    if words_emitted < target and used_blocks < len(item.hash_ids) and remainder > 0:
        partial_block = _block_words_text(
            seed, item.scope_key, item.hash_ids[used_blocks], item.block_size
        ).split(" ")
        pieces.append(" ".join(partial_block[:remainder]))
        words_emitted += remainder
    if words_emitted < target:
        tail_rng = random.Random(f"{seed}:tail:{item.scope_key}:{item.index}")
        pieces.append(
            " ".join(tail_rng.choice(SINGLE_TOKEN_WORDS) for _ in range(target - words_emitted))
        )
    return " ".join(pieces)


def _flatten_session_requests(
    session: Mapping[str, Any],
    *,
    max_total_tokens: int,
    max_idle_gap_s: float | None,
) -> list[dict[str, Any]]:
    raw_requests = session.get("requests")
    if not isinstance(raw_requests, list):
        raise ValueError("each trace session requires a requests list")
    extracted: list[dict[str, Any]] = []
    for entry in raw_requests:
        if not isinstance(entry, dict):
            raise ValueError("session request entry must be an object")
        if entry.get("type") == "subagent":
            agent_id = str(entry.get("agent_id") or "subagent")
            inners = entry.get("requests")
            if not isinstance(inners, list):
                raise ValueError("subagent entry requires an inner requests list")
            for inner in inners:
                if not isinstance(inner, dict):
                    raise ValueError("subagent inner request must be an object")
                inp = _positive_int(inner.get("in"), "request.in", minimum=0)
                out = _positive_int(inner.get("out"), "request.out", minimum=0)
                if inp >= 1 and out >= 1 and inp + out <= max_total_tokens:
                    extracted.append(
                        {
                            "t": _non_negative(inner.get("t", 0.0), "request.t"),
                            "in": inp,
                            "out": out,
                            "hash_ids": tuple(int(h) for h in (inner.get("hash_ids") or ())),
                            "agent_id": agent_id,
                            "is_subagent": True,
                        }
                    )
        else:
            inp = _positive_int(entry.get("in"), "request.in", minimum=0)
            out = _positive_int(entry.get("out"), "request.out", minimum=0)
            if inp >= 1 and out >= 1 and inp + out <= max_total_tokens:
                extracted.append(
                    {
                        "t": _non_negative(entry.get("t", 0.0), "request.t"),
                        "in": inp,
                        "out": out,
                        "hash_ids": tuple(int(h) for h in (entry.get("hash_ids") or ())),
                        "agent_id": None,
                        "is_subagent": False,
                    }
                )
    extracted.sort(key=lambda item: float(item["t"]))
    if not extracted:
        return []
    origin_t = float(extracted[0]["t"])
    compressed_t = 0.0
    prev_raw_t = origin_t
    for item in extracted:
        raw_t = float(item["t"])
        delta = max(0.0, raw_t - prev_raw_t)
        if max_idle_gap_s is not None and delta > max_idle_gap_s:
            delta = max_idle_gap_s
        compressed_t += delta
        prev_raw_t = raw_t
        item["rel_t"] = compressed_t
    return extracted


def load_trace_schedule(
    traces_path: Path,
    *,
    duration_s: float,
    max_sessions: int = 0,
    max_total_tokens: int = 256000,
    max_idle_gap_s: float | None = None,
    chat_overhead_tokens: int = 32,
    stagger_window_s: float | None = None,
    seed: int = 42,
) -> tuple[list[TraceRequest], dict[str, Any]]:
    """Build a deterministic multi-session replay schedule from a block-hashed traces.jsonl file."""
    _positive(duration_s, "duration_s")
    _positive_int(max_sessions, "max_sessions", minimum=0)
    _positive_int(max_total_tokens, "max_total_tokens", minimum=64)
    _positive_int(chat_overhead_tokens, "chat_overhead_tokens", minimum=0)
    if max_idle_gap_s is not None:
        _positive(max_idle_gap_s, "max_idle_gap_s")
    if stagger_window_s is not None:
        _non_negative(stagger_window_s, "stagger_window_s")

    sessions: list[dict[str, Any]] = []
    with traces_path.open("r", encoding="utf-8") as handle:
        for line_num, raw_line in enumerate(handle, 1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            obj = json.loads(stripped)
            if not isinstance(obj, dict) or not isinstance(obj.get("id"), str) or not obj["id"]:
                raise ValueError(f"line {line_num}: session requires a nonempty string id")
            sessions.append(obj)
    if not sessions:
        raise ValueError("traces file contains no sessions")

    ordered_sessions = list(sessions)
    if max_sessions > 0 and max_sessions < len(ordered_sessions):
        picker = random.Random(f"{seed}:select-sessions")
        indices = sorted(picker.sample(range(len(ordered_sessions)), max_sessions))
        ordered_sessions = [ordered_sessions[i] for i in indices]

    effective_stagger = duration_s if stagger_window_s is None else stagger_window_s
    raw_candidates: list[dict[str, Any]] = []
    included_sessions = 0
    for session in ordered_sessions:
        session_id = str(session["id"])
        block_size = _positive_int(session.get("block_size", 64), "block_size")
        scope = str(session.get("hash_id_scope", "local"))
        if scope not in ("local", "global"):
            raise ValueError(f"session {session_id}: unsupported hash_id_scope {scope!r}")
        scope_key = session_id if scope == "local" else "global"
        flattened = _flatten_session_requests(
            session,
            max_total_tokens=max_total_tokens,
            max_idle_gap_s=max_idle_gap_s,
        )
        if not flattened:
            continue
        start_rng = random.Random(f"{seed}:session-start:{session_id}")
        start_offset_s = start_rng.uniform(0.0, effective_stagger) if effective_stagger > 0 else 0.0
        session_emitted = False
        for req in flattened:
            offset_s = start_offset_s + float(req["rel_t"])
            if offset_s >= duration_s:
                continue
            inp = int(req["in"])
            out = int(req["out"])
            max_prompt_words = max(1, max_total_tokens - out - chat_overhead_tokens)
            target_words = min(inp, max_prompt_words)
            raw_candidates.append(
                {
                    "session_id": session_id,
                    "agent_id": req["agent_id"],
                    "is_subagent": bool(req["is_subagent"]),
                    "offset_s": offset_s,
                    "session_offset_s": float(req["rel_t"]),
                    "input_tokens": inp,
                    "target_prompt_words": target_words,
                    "output_tokens": out,
                    "block_size": block_size,
                    "scope_key": scope_key,
                    "hash_ids": req["hash_ids"],
                }
            )
            session_emitted = True
        if session_emitted:
            included_sessions += 1

    if not raw_candidates:
        raise ValueError(
            "no trace requests fit inside the requested duration_s and max_total_tokens"
        )

    raw_candidates.sort(key=lambda r: (float(r["offset_s"]), str(r["session_id"])))
    schedule: list[TraceRequest] = []
    seen_blocks: set[tuple[str, int]] = set()
    total_blocks = 0
    reused_blocks = 0
    subagent_count = 0
    for index, item in enumerate(raw_candidates):
        hids: tuple[int, ...] = item["hash_ids"]
        skey = str(item["scope_key"])
        for hid in hids:
            total_blocks += 1
            bkey = (skey, hid)
            if bkey in seen_blocks:
                reused_blocks += 1
            else:
                seen_blocks.add(bkey)
        if item["is_subagent"]:
            subagent_count += 1
        schedule.append(
            TraceRequest(
                index=index,
                session_id=str(item["session_id"]),
                agent_id=item["agent_id"],
                is_subagent=bool(item["is_subagent"]),
                offset_s=float(item["offset_s"]),
                session_offset_s=float(item["session_offset_s"]),
                input_tokens=int(item["input_tokens"]),
                target_prompt_words=int(item["target_prompt_words"]),
                output_tokens=int(item["output_tokens"]),
                block_size=int(item["block_size"]),
                scope_key=skey,
                hash_ids=hids,
            )
        )

    in_lengths = [float(r.input_tokens) for r in schedule]
    out_lengths = [float(r.output_tokens) for r in schedule]
    metadata = {
        "schema": 1,
        "traces_file": traces_path.name,
        "duration_s": float(duration_s),
        "seed": int(seed),
        "max_sessions": int(max_sessions),
        "active_sessions": included_sessions,
        "max_total_tokens": int(max_total_tokens),
        "max_idle_gap_s": max_idle_gap_s,
        "chat_overhead_tokens": int(chat_overhead_tokens),
        "stagger_window_s": float(effective_stagger),
        "offered": len(schedule),
        "main_turn_offered": len(schedule) - subagent_count,
        "subagent_offered": subagent_count,
        "offered_rps": len(schedule) / float(duration_s),
        "input_tokens": percentiles(in_lengths),
        "output_tokens": percentiles(out_lengths),
        "total_input_tokens": sum(r.input_tokens for r in schedule),
        "total_target_output_tokens": sum(r.output_tokens for r in schedule),
        "prefix_blocks": {
            "total_blocks": total_blocks,
            "unique_blocks": len(seen_blocks),
            "reused_blocks": reused_blocks,
            "corpus_prefix_reuse_ratio": (reused_blocks / total_blocks)
            if total_blocks > 0
            else 0.0,
        },
    }
    return schedule, metadata


def request_body(model: str, endpoint: str, prompt: str, output_tokens: int) -> dict[str, Any]:
    """Streaming OpenAI request payload compatible with Narwhal, vLLM, SGLang, and Dynamo."""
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
    item: TraceRequest,
    seed: int,
    scheduled_mono: float,
    timeout_s: float,
    *,
    send_session_header: bool = False,
    clock: Callable[[], float] = time.monotonic,
    wall_clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Send one streaming coding-trace request and record latency, status, and token counts."""
    prompt = synthesize_block_prompt(item, seed)
    body = request_body(model, endpoint, prompt, item.output_tokens)
    started_mono = clock()
    started_epoch = wall_clock()
    headers = {"x-request-id": f"cctrace-{item.index}"}
    if send_session_header:
        headers["x-correlation-id"] = item.session_id
        headers["x-dynamo-session-id"] = item.session_id
    row: dict[str, Any] = {
        "index": item.index,
        "session_id": item.session_id,
        "agent_id": item.agent_id,
        "is_subagent": item.is_subagent,
        "offset_s": item.offset_s,
        "session_offset_s": item.session_offset_s,
        "schedule_lag_s": max(0.0, started_mono - scheduled_mono),
        "started_epoch_s": started_epoch,
        "finished_epoch_s": None,
        "status_code": None,
        "outcome": "error",
        "ttft_s": None,
        "tpot_s": None,
        "trace_input_tokens": item.input_tokens,
        "target_output_tokens": item.output_tokens,
        "input_tokens": None,
        "output_tokens": 0,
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


def _wh_per_1k_tokens(energy_j: float | None, goodput_tokens: int) -> float | None:
    if energy_j is None or goodput_tokens <= 0:
        return None
    return (energy_j / 3600.0) / (goodput_tokens / 1000.0)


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


def _score_subset(
    rows: Sequence[Mapping[str, Any]],
    offered: int,
    duration_s: float,
    ttft_s: float,
    tpot_s: float,
    share: float,
    *,
    energy_j: float | None = None,
    gpus: int | None = None,
    gpu_hour_usd: float | None = None,
    kwh_usd: float = DEFAULT_KWH_USD,
    pue: float = DEFAULT_PUE,
    reference_goodput_tok_per_s: float | None = None,
) -> dict[str, Any]:
    if len(rows) > offered:
        raise ValueError(f"recorded {len(rows)} rows for a trace offering {offered} requests")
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
        reason = _classify_row(row, ttft_s, tpot_s)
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
    goodput_tps = goodput_tokens / duration_s
    goodput_per_gpu = goodput_tps / gpus if gpus is not None else None
    multiplier = (
        reference_goodput_tok_per_s / goodput_tps
        if (
            reference_goodput_tok_per_s is not None
            and reference_goodput_tok_per_s > 0.0
            and goodput_tps > 0.0
        )
        else None
    )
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
        "goodput_tok_per_s": goodput_tps,
        "goodput_tok_per_s_per_gpu": goodput_per_gpu,
        "fleet_size_multiplier": multiplier,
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
        "energy_j": energy_j,
        "wh_per_1k_goodput_tokens": _wh_per_1k_tokens(energy_j, goodput_tokens),
    }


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


def _trace_energy_j(
    rows: Sequence[Mapping[str, Any]],
    gpu_samples: Sequence[Mapping[str, Any]] | None,
    gpu_exporters: Mapping[str, Any] | None,
) -> float | None:
    if not gpu_samples or not gpu_exporters or not rows:
        return None
    starts = [
        float(r["started_epoch_s"])
        for r in rows
        if isinstance(r.get("started_epoch_s"), int | float)
    ]
    ends = [
        float(r["finished_epoch_s"])
        for r in rows
        if isinstance(r.get("finished_epoch_s"), int | float)
    ]
    if not starts or not ends or max(ends) <= min(starts):
        return None
    prepared = _trim_gpu_samples(gpu_samples)
    usage = gpu_evidence(prepared, dict(gpu_exporters), (min(starts), max(ends)), None)
    return None if usage is None else usage["energy_j"]


def score_replay(
    manifest: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    *,
    ttft_s: float | None = None,
    tpot_s: float | None = None,
    share: float | None = None,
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
    """Score recorded coding-trace requests across primary SLO, stream split, and SLO grid."""
    if not isinstance(manifest, Mapping) or manifest.get("schema") != 1:
        raise ValueError("replay manifest requires schema 1")
    duration_s = _positive(manifest.get("duration_s"), "manifest.duration_s")
    offered = _positive_int(manifest.get("offered"), "manifest.offered")
    main_offered = _positive_int(
        manifest.get("main_turn_offered", offered), "manifest.main_turn_offered", minimum=0
    )
    sub_offered = _positive_int(
        manifest.get("subagent_offered", 0), "manifest.subagent_offered", minimum=0
    )
    raw_slo = manifest.get("slo")
    manifest_slo: Mapping[str, Any] = raw_slo if isinstance(raw_slo, Mapping) else {}
    primary_ttft = _positive(
        ttft_s if ttft_s is not None else manifest_slo.get("ttft_s", 2.5), "ttft_s"
    )
    primary_tpot = _positive(
        tpot_s if tpot_s is not None else manifest_slo.get("tpot_s", 0.025), "tpot_s"
    )
    primary_share = float(share if share is not None else manifest_slo.get("share", DEFAULT_SHARE))
    if not 0 < primary_share <= 1:
        raise ValueError("share must be above 0 and at most 1")

    resolved_gpus = (
        _positive_int(gpus, "gpus") if gpus is not None else _exporter_gpu_count(gpu_exporters)
    )
    resolved_gpu_usd = _positive(gpu_hour_usd, "gpu_hour_usd") if gpu_hour_usd is not None else None
    resolved_kwh = _non_negative(kwh_usd, "kwh_usd")
    resolved_pue = _positive(pue, "pue")
    if resolved_pue < 1.0:
        raise ValueError("pue must be >= 1.0")
    ttfts = _parse_float_grid(ttft_grid_s, "ttft_grid_s")
    tpots = _parse_float_grid(tpot_grid_s, "tpot_grid_s")

    energy_j = _trace_energy_j(rows, gpu_samples, gpu_exporters)
    main_rows = [r for r in rows if not r.get("is_subagent")]
    sub_rows = [r for r in rows if r.get("is_subagent")]

    ref_primary_tps: float | None = None
    if reference_rows is not None:
        ref_primary = _score_subset(
            reference_rows, offered, duration_s, primary_ttft, primary_tpot, primary_share
        )
        ref_primary_tps = float(ref_primary["goodput_tok_per_s"])

    aggregate = _score_subset(
        rows,
        offered,
        duration_s,
        primary_ttft,
        primary_tpot,
        primary_share,
        energy_j=energy_j,
        gpus=resolved_gpus,
        gpu_hour_usd=resolved_gpu_usd,
        kwh_usd=resolved_kwh,
        pue=resolved_pue,
        reference_goodput_tok_per_s=ref_primary_tps,
    )
    streams = {
        "main_turns": _score_subset(
            main_rows, main_offered, duration_s, primary_ttft, primary_tpot, primary_share
        ),
        "subagents": _score_subset(
            sub_rows, sub_offered, duration_s, primary_ttft, primary_tpot, primary_share
        ),
    }

    cells: list[dict[str, Any]] = []
    for cell_ttft in ttfts:
        for cell_tpot in tpots:
            ref_cell_tps: float | None = None
            if reference_rows is not None:
                ref_cell = _score_subset(
                    reference_rows, offered, duration_s, cell_ttft, cell_tpot, primary_share
                )
                ref_cell_tps = float(ref_cell["goodput_tok_per_s"])
            cells.append(
                {
                    "slo": {
                        "ttft_s": cell_ttft,
                        "tpot_s": cell_tpot,
                        "min_tok_per_s_per_user": round(1.0 / cell_tpot, 3),
                        "share": primary_share,
                    },
                    "aggregate": _score_subset(
                        rows,
                        offered,
                        duration_s,
                        cell_ttft,
                        cell_tpot,
                        primary_share,
                        energy_j=energy_j,
                        gpus=resolved_gpus,
                        gpu_hour_usd=resolved_gpu_usd,
                        kwh_usd=resolved_kwh,
                        pue=resolved_pue,
                        reference_goodput_tok_per_s=ref_cell_tps,
                    ),
                }
            )

    return {
        "schema": 1,
        "slo": {"ttft_s": primary_ttft, "tpot_s": primary_tpot, "share": primary_share},
        "prefix_blocks": manifest.get("prefix_blocks"),
        "unit_economics": {
            "gpus": resolved_gpus,
            "gpu_hour_usd": resolved_gpu_usd,
            "kwh_usd": resolved_kwh,
            "pue": resolved_pue,
        },
        "aggregate": aggregate,
        "streams": streams,
        "slo_grid": cells,
    }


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


async def execute_replay(
    base: str,
    model: str,
    traces_path: Path,
    out: Path,
    *,
    duration_s: float,
    max_sessions: int = 0,
    max_total_tokens: int = 256000,
    max_idle_gap_s: float | None = None,
    chat_overhead_tokens: int = 32,
    stagger_window_s: float | None = None,
    endpoint: str = "/v1/chat/completions",
    seed: int = 42,
    timeout_s: float = 300.0,
    ttft_s: float = 2.5,
    tpot_s: float = 0.025,
    share: float = DEFAULT_SHARE,
    send_session_header: bool = False,
    headers: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Replay timestamped coding-trace sessions against an OpenAI endpoint and write artifacts."""
    if endpoint not in ENDPOINTS:
        raise ValueError(f"endpoint must be one of {', '.join(ENDPOINTS)}")
    _positive(timeout_s, "timeout_s")
    _positive(ttft_s, "ttft_s")
    _positive(tpot_s, "tpot_s")
    if not 0 < share <= 1:
        raise ValueError("share must be above 0 and at most 1")

    schedule, meta = load_trace_schedule(
        traces_path,
        duration_s=duration_s,
        max_sessions=max_sessions,
        max_total_tokens=max_total_tokens,
        max_idle_gap_s=max_idle_gap_s,
        chat_overhead_tokens=chat_overhead_tokens,
        stagger_window_s=stagger_window_s,
        seed=seed,
    )
    manifest = meta | {
        "endpoint": endpoint,
        "request_timeout_s": timeout_s,
        "send_session_header": send_session_header,
        "slo": {"ttft_s": ttft_s, "tpot_s": tpot_s, "share": share},
    }
    _raise_nofile()
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    write_private_json(out / "replay_manifest.json", manifest)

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

            async def send_and_record(item: TraceRequest, target: float) -> None:
                client = clients[item.index % shard_count]
                row = await send_one(
                    client,
                    base,
                    endpoint,
                    model,
                    item,
                    seed,
                    target,
                    timeout_s,
                    send_session_header=send_session_header,
                )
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
    summary = score_replay(manifest, rows)
    write_private_json(out / "summary.json", summary)
    return summary


def _load_jsonl_rows(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def main(argv: list[str] | None = None) -> int:
    """Parse CLI arguments to replay or score block-hashed production coding traces."""
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    sub = parser.add_subparsers(dest="command", required=True)

    run_cmd = sub.add_parser("run", help="Replay timestamped block-hashed coding-agent traces")
    run_cmd.add_argument("--base", required=True, help="HTTP base URL of the target endpoint")
    run_cmd.add_argument("--model", required=True, help="served model identifier")
    run_cmd.add_argument("--traces", required=True, type=Path, help="traces.jsonl dataset file")
    run_cmd.add_argument("--out", required=True, type=Path, help="output directory, must not exist")
    run_cmd.add_argument(
        "--duration-s", type=float, default=1200.0, help="replay window duration in seconds"
    )
    run_cmd.add_argument(
        "--max-sessions",
        type=int,
        default=0,
        help="deterministic cap on concurrent sessions sampled (0 uses all sessions)",
    )
    run_cmd.add_argument(
        "--max-total-tokens",
        type=int,
        default=256000,
        help="per-request input + output token cap (e.g. 256000 for 262K context, 32000 for 32K)",
    )
    run_cmd.add_argument(
        "--max-idle-gap-s",
        type=float,
        help="optional cap on multi-hour intra-session idle gaps while preserving sub-gap bursts",
    )
    run_cmd.add_argument(
        "--chat-overhead-tokens",
        type=int,
        default=32,
        help="token margin reserved for chat-template framing near max-total-tokens",
    )
    run_cmd.add_argument(
        "--stagger-window-s",
        type=float,
        help="window across which session start offsets are staggered (default: --duration-s)",
    )
    run_cmd.add_argument(
        "--endpoint",
        default="/v1/chat/completions",
        choices=ENDPOINTS,
        help="OpenAI streaming endpoint path",
    )
    run_cmd.add_argument("--seed", type=int, default=42, help="deterministic RNG seed")
    run_cmd.add_argument(
        "--request-timeout-s", type=float, default=300.0, help="per-request timeout in seconds"
    )
    run_cmd.add_argument("--ttft-s", type=float, default=2.5, help="primary TTFT SLO in seconds")
    run_cmd.add_argument("--tpot-s", type=float, default=0.025, help="primary TPOT SLO in seconds")
    run_cmd.add_argument(
        "--share", type=float, default=DEFAULT_SHARE, help="required SLO attainment share"
    )
    run_cmd.add_argument(
        "--send-session-header",
        action="store_true",
        help="attach x-correlation-id and x-dynamo-session-id with the trace session ID",
    )
    run_cmd.add_argument(
        "--api-key-env", help="environment variable containing the optional bearer token"
    )

    score_cmd = sub.add_parser(
        "score", help="Score recorded coding-trace replay requests across SLOs and unit economics"
    )
    score_cmd.add_argument(
        "--manifest", required=True, type=Path, help="replay_manifest.json written by run"
    )
    score_cmd.add_argument("--requests", required=True, type=Path, help="recorded requests.jsonl")
    score_cmd.add_argument("--out", required=True, type=Path, help="output summary JSON path")
    score_cmd.add_argument("--ttft-s", type=float, help="override primary TTFT SLO in seconds")
    score_cmd.add_argument("--tpot-s", type=float, help="override primary TPOT SLO in seconds")
    score_cmd.add_argument("--share", type=float, help="override primary attainment share")
    score_cmd.add_argument(
        "--ttft-grid",
        default=",".join(str(x) for x in DEFAULT_TTFT_GRID_S),
        help="comma-separated TTFT thresholds in seconds",
    )
    score_cmd.add_argument(
        "--tpot-grid",
        default=",".join(str(x) for x in DEFAULT_TPOT_GRID_S),
        help="comma-separated TPOT thresholds in seconds",
    )
    score_cmd.add_argument("--gpu-samples", type=Path, help="optional gpu-samples.json path")
    score_cmd.add_argument(
        "--gpu-exporters", type=Path, help="optional JSON file mapping engine names to GPU UUIDs"
    )
    score_cmd.add_argument("--gpus", type=int, help="number of GPUs in the evaluated pool")
    score_cmd.add_argument(
        "--gpu-hour-usd", type=float, default=4.50, help="hourly GPU rate in USD for TCO per 1M"
    )
    score_cmd.add_argument(
        "--kwh-usd", type=float, default=DEFAULT_KWH_USD, help="electricity rate in USD per kWh"
    )
    score_cmd.add_argument("--pue", type=float, default=DEFAULT_PUE, help="facility PUE >= 1.0")
    score_cmd.add_argument(
        "--reference-requests",
        type=Path,
        help="optional reference requests.jsonl used to compute fleet_size_multiplier",
    )

    args = parser.parse_args(argv)
    try:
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
            asyncio.run(
                execute_replay(
                    args.base.rstrip("/"),
                    args.model,
                    args.traces,
                    args.out,
                    duration_s=args.duration_s,
                    max_sessions=args.max_sessions,
                    max_total_tokens=args.max_total_tokens,
                    max_idle_gap_s=args.max_idle_gap_s,
                    chat_overhead_tokens=args.chat_overhead_tokens,
                    stagger_window_s=args.stagger_window_s,
                    endpoint=args.endpoint,
                    seed=args.seed,
                    timeout_s=args.request_timeout_s,
                    ttft_s=args.ttft_s,
                    tpot_s=args.tpot_s,
                    share=args.share,
                    send_session_header=args.send_session_header,
                    headers=headers,
                )
            )
            return 0

        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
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
        write_private_json(
            args.out,
            score_replay(
                manifest,
                rows,
                ttft_s=args.ttft_s,
                tpot_s=args.tpot_s,
                share=args.share,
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
        print(f"Coding trace replay failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
