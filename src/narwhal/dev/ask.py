"""Prompt client for a local fleet router (`narwhal dev ask`)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from ..observability.journal import journal_files
from ..runtime.control_token import token_problem
from . import lifecycle

CONTROL_HEADER = "X-Narwhal-Control-Token"

REQUEST_TIMEOUT_S = 300.0
JOURNAL_WAIT_S = 2.0
JOURNAL_TAIL_BYTES = 1 << 20
PHASES = ("launched", "ready", "degraded")
PROMPTS = (
    "What is the capital of Japan?",
    "Explain in one sentence why the sky is blue.",
    "List three uses of a paperclip.",
    "What is 17 multiplied by 6?",
    "Give a synonym for the word quick.",
    "Describe the taste of a lemon in one sentence.",
    "Name two planets that have rings.",
    "What does a thermometer measure?",
    "Write a one-sentence weather report for a rainy day.",
    "Which is heavier, a kilogram of iron or a kilogram of feathers?",
    "Translate the word water into French.",
    "Why do people sleep? Answer in one sentence.",
)


@dataclass(frozen=True)
class Answer:
    """Reply text, reasoning trace, token timings, and attribution from one streamed request."""

    ok: bool
    text: str = ""
    error: str = ""
    request_id: str | None = None
    ttft_s: float | None = None
    tpot_s: float | None = None
    output_tokens: int | None = None
    seconds: float = 0.0
    reasoning: str = ""
    reasoning_tokens: int = 0
    reasoning_seconds: float = 0.0
    narwhal: dict[str, Any] | None = None
    fleet: str | None = None


def _body(
    model: str,
    prompt: str,
    max_tokens: int,
    extra: dict[str, Any],
    *,
    messages: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the request payload for one streamed chat completion."""
    chat_messages = (
        [dict(item) for item in messages]
        if messages is not None
        else [{"role": "user", "content": prompt}]
    )
    return {
        **extra,
        "model": model,
        "messages": chat_messages,
        "max_tokens": max_tokens,
        "stream": True,
        "stream_options": {"include_usage": True},
    }


def _pieces(chunk: dict[str, Any]) -> tuple[str, str, bool]:
    """Extract reply content and reasoning text from one completion chunk or message."""
    text, reasoning, output = "", "", False
    choices = chunk.get("choices")
    for choice in choices if isinstance(choices, list) else []:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta")
        source = delta if isinstance(delta, dict) else choice.get("message")
        if not isinstance(source, dict):
            continue
        content = source.get("content")
        if isinstance(content, str):
            text += content
        thought = source.get("reasoning_content")
        if not isinstance(thought, str):
            thought = source.get("reasoning")
        if isinstance(thought, str):
            reasoning += thought
        output = output or bool(content or thought)
    return text, reasoning, output


def _piece(chunk: dict[str, Any]) -> tuple[str, bool]:
    """Extract reply text from one stream chunk and report if it carries output."""
    text, _, output = _pieces(chunk)
    return text, output


def _usage_reasoning_tokens(usage: Any) -> int | None:
    """Extract `completion_tokens_details.reasoning_tokens` from a usage object, or None."""
    if not isinstance(usage, dict):
        return None
    details = usage.get("completion_tokens_details")
    count = details.get("reasoning_tokens") if isinstance(details, dict) else None
    return count if type(count) is int and count >= 0 else None


async def ask(
    client: httpx.AsyncClient,
    url: str,
    body: dict[str, Any],
    clock: Any = time.monotonic,
    on_text: Callable[[str], None] | None = None,
    *,
    on_reasoning: Callable[[str], None] | None = None,
) -> Answer:
    """Send one streamed chat request and measure first-token and inter-token latency."""
    started = clock()
    first = last = None
    text, reasoning = "", ""
    tokens: int | None = None
    reported_reasoning_tokens: int | None = None
    reasoning_chunks = 0
    reasoning_started: float | None = None
    reasoning_ended: float | None = None
    content_started = False
    request_id: str | None = None
    served_fleet: str | None = None
    narwhal_meta: dict[str, Any] | None = None
    try:
        async with client.stream("POST", url + "/v1/chat/completions", json=body) as response:
            request_id = response.headers.get("x-request-id")
            raw_fleet = (response.headers.get("x-narwhal-fleet") or "").strip()
            served_fleet = raw_fleet or None
            if response.status_code != 200:
                detail = (await response.aread()).decode(errors="replace")[:200]
                return Answer(
                    False,
                    error=f"HTTP {response.status_code}: {detail}",
                    request_id=request_id,
                    fleet=served_fleet,
                )
            content_type = (response.headers.get("content-type") or "").lower()
            if "application/json" in content_type:
                raw_payload = json.loads((await response.aread()).decode(errors="replace"))
                if not isinstance(raw_payload, dict):
                    return Answer(
                        False,
                        error="Invalid JSON completion body",
                        request_id=request_id,
                        fleet=served_fleet,
                    )
                if raw_payload.get("error"):
                    return Answer(
                        False,
                        error=json.dumps(raw_payload["error"])[:200],
                        request_id=request_id,
                        fleet=served_fleet,
                    )
                piece, thought, output = _pieces(raw_payload)
                if thought:
                    reasoning += thought
                    reasoning_chunks += max(1, len(thought.split()))
                    if on_reasoning is not None:
                        on_reasoning(thought)
                if piece:
                    text += piece
                    if on_text is not None:
                        on_text(piece)
                if output:
                    last = clock()
                    first = last
                    if thought:
                        reasoning_started = started
                        reasoning_ended = last
                        content_started = bool(piece)
                usage = raw_payload.get("usage")
                if isinstance(usage, dict) and type(usage.get("completion_tokens")) is int:
                    tokens = usage["completion_tokens"]
                rep_reason = _usage_reasoning_tokens(usage)
                if rep_reason is not None:
                    reported_reasoning_tokens = rep_reason
                if isinstance(raw_payload.get("narwhal"), dict):
                    narwhal_meta = dict(raw_payload["narwhal"])
            else:
                async for line in response.aiter_lines():
                    if not line.startswith("data: {"):
                        continue
                    chunk = json.loads(line[6:])
                    if chunk.get("error"):
                        return Answer(
                            False,
                            error=json.dumps(chunk["error"])[:200],
                            request_id=request_id,
                            fleet=served_fleet,
                        )
                    piece, thought, output = _pieces(chunk)
                    if thought:
                        reasoning += thought
                        reasoning_chunks += 1
                        if on_reasoning is not None:
                            on_reasoning(thought)
                    text += piece
                    if piece and on_text is not None:
                        on_text(piece)
                    if output:
                        last = clock()
                        if first is None:
                            first = last
                        if thought:
                            if reasoning_started is None:
                                reasoning_started = last
                            reasoning_ended = last
                        if piece and not content_started:
                            content_started = True
                            if reasoning_started is not None:
                                reasoning_ended = last
                    usage = chunk.get("usage")
                    if isinstance(usage, dict) and type(usage.get("completion_tokens")) is int:
                        tokens = usage["completion_tokens"]
                    rep_reason = _usage_reasoning_tokens(usage)
                    if rep_reason is not None:
                        reported_reasoning_tokens = rep_reason
                    if isinstance(chunk.get("narwhal"), dict):
                        narwhal_meta = dict(chunk["narwhal"])
    except (httpx.HTTPError, ValueError) as exc:
        return Answer(
            False,
            error=f"{type(exc).__name__}: {exc}"[:200],
            request_id=request_id,
            fleet=served_fleet,
        )
    ended = clock()
    interval = (
        (last - first) / (tokens - 1)
        if first is not None and last is not None and last > first and tokens and tokens > 1
        else None
    )
    reasoning_seconds = 0.0
    if reasoning_started is not None:
        thought_end = (reasoning_ended or ended) if content_started else ended
        reasoning_seconds = max(0.0, thought_end - reasoning_started)
    final_reasoning_tokens = (
        reported_reasoning_tokens if reported_reasoning_tokens is not None else reasoning_chunks
    )
    return Answer(
        True,
        text=text,
        request_id=request_id,
        ttft_s=None if first is None else first - started,
        tpot_s=interval,
        output_tokens=tokens,
        seconds=ended - started,
        reasoning=reasoning,
        reasoning_tokens=final_reasoning_tokens,
        reasoning_seconds=reasoning_seconds,
        narwhal=narwhal_meta,
        fleet=served_fleet,
    )


def percentile(values: list[float], fraction: float) -> float | None:
    """Return the nearest-rank percentile of `values`, or None when empty."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def _round(value: float | None, digits: int) -> float | None:
    return None if value is None else round(value, digits)


def _spread(values: list[float]) -> dict[str, float | None]:
    """Return the median and 95th percentile of `values`."""
    return {"p50": _round(percentile(values, 0.5), 4), "p95": _round(percentile(values, 0.95), 4)}


def summarize_answers(
    answers: Sequence[Answer],
    seconds: float,
    concurrency: int,
    *,
    fleet_names: Sequence[str] = (),
) -> dict[str, Any]:
    """Aggregate combined and per-fleet request counts, throughput, TTFT, and TPOT."""
    served = [answer for answer in answers if answer.ok]
    failed = len(answers) - len(served)
    counts = [answer.output_tokens for answer in served if answer.output_tokens is not None]
    combined: dict[str, Any] = {
        "status": "completed",
        "requests": len(answers),
        "served": len(served),
        "failed": failed,
        "concurrency": concurrency,
        "seconds": round(seconds, 2),
        "ttft_s": _spread([a.ttft_s for a in served if a.ttft_s is not None]),
        "tpot_s": _spread([a.tpot_s for a in served if a.tpot_s is not None]),
        "requests_per_second": _round(len(served) / seconds if seconds > 0 else None, 1),
        "output_tokens_per_second": _round(
            sum(counts) / seconds if counts and seconds > 0 else None, 1
        ),
        "replies_without_token_count": len(served) - len(counts),
        **({"errors": sorted({a.error for a in answers if not a.ok})[:5]} if failed else {}),
    }
    if not fleet_names:
        return combined

    ordered = list(dict.fromkeys(fleet_names))
    by_fleet: dict[str, list[Answer]] = {name: [] for name in ordered}
    unattributed: list[Answer] = []
    for item in answers:
        if item.fleet and item.fleet in by_fleet:
            by_fleet[item.fleet].append(item)
        elif item.fleet:
            by_fleet.setdefault(item.fleet, []).append(item)
        else:
            unattributed.append(item)
    per_fleet: list[dict[str, Any]] = []
    for name, bucket in by_fleet.items():
        f_served = [a for a in bucket if a.ok]
        f_failed = len(bucket) - len(f_served)
        f_counts = [a.output_tokens for a in f_served if a.output_tokens is not None]
        per_fleet.append(
            {
                "fleet": name,
                "requests": len(bucket),
                "served": len(f_served),
                "failed": f_failed,
                "ttft_s": _spread([a.ttft_s for a in f_served if a.ttft_s is not None]),
                "tpot_s": _spread([a.tpot_s for a in f_served if a.tpot_s is not None]),
                "requests_per_second": _round(len(f_served) / seconds if seconds > 0 else None, 1),
                "output_tokens_per_second": _round(
                    sum(f_counts) / seconds if f_counts and seconds > 0 else None, 1
                ),
            }
        )
    combined["fleets"] = per_fleet
    if unattributed:
        combined["unattributed_requests"] = len(unattributed)
    return combined


def _rows(journal: Path) -> list[dict]:
    """Parse JSON objects from the tail of `journal`, newest first."""
    try:
        with journal.open("rb") as stream:
            stream.seek(0, 2)
            stream.seek(max(0, stream.tell() - JOURNAL_TAIL_BYTES))
            lines = stream.read().decode(errors="replace").splitlines()
    except OSError:
        return []
    rows = []
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _row_prefix_cache(row: Mapping[str, Any]) -> dict[str, Any] | None:
    """Extract prefix-cache token hit statistics from a journal row, or return None."""
    prompt_tokens = row.get("input_len")
    if type(prompt_tokens) is not int or prompt_tokens < 0:
        return None
    prefill_iid = row.get("prefill_iid")
    cached_map = row.get("cached_tokens")
    host_map = row.get("host_cached_tokens")
    gpu_cached = (
        cached_map.get(prefill_iid, 0)
        if isinstance(cached_map, Mapping) and isinstance(prefill_iid, str)
        else 0
    )
    host_cached = (
        host_map.get(prefill_iid, 0)
        if isinstance(host_map, Mapping) and isinstance(prefill_iid, str)
        else 0
    )
    placement = row.get("cache_placement")
    if isinstance(placement, Mapping):
        placed_gpu = placement.get("placed_cached_tokens")
        if type(placed_gpu) is int and placed_gpu > gpu_cached:
            gpu_cached = placed_gpu
        placed_host = placement.get("placed_host_cached_tokens")
        if type(placed_host) is int and placed_host > host_cached:
            host_cached = placed_host
    total_cached = max(0, int(gpu_cached) + int(host_cached))
    if prompt_tokens > 0:
        total_cached = min(prompt_tokens, total_cached)
        hit_rate = round(total_cached / prompt_tokens, 4)
    else:
        hit_rate = 0.0
    return {
        "cached_tokens": total_cached,
        "prompt_tokens": prompt_tokens,
        "hit_rate": hit_rate,
    }


def _journal_attribution(
    journal: Path, request_id: str | None
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Read engine leg IDs and prefix-cache stats for `request_id` from `journal`."""
    deadline = time.monotonic() + JOURNAL_WAIT_S
    while request_id is not None:
        for file in reversed(journal_files(journal)):
            for row in _rows(file):
                if row.get("rid") == request_id:
                    engines = {"prefill": row.get("prefill_iid"), "decode": row.get("decode_iid")}
                    return engines, _row_prefix_cache(row)
        if time.monotonic() >= deadline:
            break
        time.sleep(0.1)
    return {"prefill": None, "decode": None}, None


def _legs(journal: Path, request_id: str | None) -> dict[str, Any]:
    """Read the prefill and decode engine IDs for `request_id` from `journal`."""
    engines, _ = _journal_attribution(journal, request_id)
    return engines


def _local_control_headers(root: Path) -> dict[str, str]:
    """Read the local router control token from `root` when present and valid."""
    token_path = root / "router-token"
    with contextlib.suppress(OSError):
        if token_path.is_file():
            token = token_path.read_text(encoding="utf-8").strip()
            if token and token_problem(token) is None:
                return {CONTROL_HEADER: token}
    return {}


async def _many(
    url: str,
    bodies: list[dict[str, Any]],
    concurrency: int,
    transport: Any,
    on_text: Callable[[str], None] | None = None,
    *,
    on_reasoning: Callable[[str], None] | None = None,
    headers: Mapping[str, str] | None = None,
    timeout_s: float = REQUEST_TIMEOUT_S,
) -> tuple[list[Answer], float]:
    """Send requests up to the concurrency limit and return answers with elapsed time."""
    gate = asyncio.Semaphore(concurrency)
    async with httpx.AsyncClient(
        timeout=timeout_s,
        headers=dict(headers or {}),
        trust_env=False,
        transport=transport,
        limits=httpx.Limits(max_connections=concurrency),
    ) as client:

        async def one(body: dict[str, Any]) -> Answer:
            async with gate:
                return await ask(client, url, body, on_text=on_text, on_reasoning=on_reasoning)

        started = time.monotonic()
        answers = await asyncio.gather(*(one(body) for body in bodies))
        return list(answers), time.monotonic() - started


def run(
    root: Path,
    *,
    prompt: str | None = None,
    messages: Sequence[Mapping[str, Any]] | None = None,
    repeat: int | None = None,
    concurrency: int = 1,
    max_tokens: int = 128,
    transport: Any = None,
    on_text: Callable[[str], None] | None = None,
    on_reasoning: Callable[[str], None] | None = None,
) -> dict:
    """Send one prompt or a repeated batch to the router and return the summary."""
    if prompt is None and repeat is None and not messages:
        raise ValueError("give a prompt, --repeat for the built-in prompts, or both")
    if (repeat is not None and repeat < 1) or concurrency < 1 or max_tokens < 1:
        raise ValueError("--repeat, --concurrency and --max-tokens must be positive")
    config = lifecycle.instance(root)
    state = lifecycle._read_state(root) if (root / "lifecycle.json").exists() else {}
    if state.get("phase") not in PHASES:
        raise ValueError(
            f"dev ask requires a launched instance; this one is {state.get('phase', 'stopped')}"
        )
    run_directory = Path(state["run"])
    model = lifecycle.read(run_directory / "fleet.json")["model"]
    extra = lifecycle.read(root / "template.json").get("request", {})
    url = config["router_url"]
    if repeat is None:
        extra = {"temperature": 0, **extra}
        bodies = [_body(model, prompt or "", max_tokens, extra, messages=messages)]
    else:
        prompts = [prompt or PROMPTS[i % len(PROMPTS)] for i in range(repeat)]
        bodies = [_body(model, text, max_tokens, extra) for text in prompts]
    callback = on_text if repeat is None else None
    reasoning_cb = on_reasoning if repeat is None else None
    control_headers = _local_control_headers(root)
    answers, seconds = asyncio.run(
        _many(
            url,
            bodies,
            concurrency,
            transport,
            on_text=callback,
            on_reasoning=reasoning_cb,
            headers=control_headers or None,
        )
    )
    if repeat is None:
        answer = answers[0]
        if not answer.ok:
            raise lifecycle.LifecycleOperationError(f"the request failed: {answer.error}")
        engines: dict[str, Any]
        prefix_cache: dict[str, Any] | None = None
        meta = answer.narwhal if isinstance(answer.narwhal, Mapping) else None
        meta_engines = meta.get("engines") if isinstance(meta, Mapping) else None
        if isinstance(meta_engines, Mapping) and (
            meta_engines.get("prefill") is not None or meta_engines.get("decode") is not None
        ):
            engines = {
                "prefill": meta_engines.get("prefill"),
                "decode": meta_engines.get("decode"),
            }
            raw_cache = meta.get("prefix_cache") if isinstance(meta, Mapping) else None
            if isinstance(raw_cache, Mapping):
                prefix_cache = dict(raw_cache)
        else:
            engines, prefix_cache = _journal_attribution(
                run_directory / "journal.jsonl", answer.request_id
            )
        summary: dict[str, Any] = {
            "status": "answered",
            "reply": answer.text,
            "ttft_s": _round(answer.ttft_s, 4),
            "output_tokens": answer.output_tokens,
            "tokens_per_second": _round(None if not answer.tpot_s else 1 / answer.tpot_s, 1),
            "engines": engines,
        }
        if prefix_cache is not None:
            summary["prefix_cache"] = prefix_cache
        if answer.reasoning:
            summary["reasoning"] = answer.reasoning
            summary["reasoning_tokens"] = answer.reasoning_tokens
            summary["reasoning_seconds"] = _round(answer.reasoning_seconds, 4)
        return summary
    served = [answer for answer in answers if answer.ok]
    failed = len(answers) - len(served)
    counts = [answer.output_tokens for answer in served if answer.output_tokens is not None]
    return {
        "status": "completed",
        "requests": len(answers),
        "failed": failed,
        "concurrency": concurrency,
        "seconds": round(seconds, 2),
        "ttft_s": _spread([a.ttft_s for a in served if a.ttft_s is not None]),
        "tpot_s": _spread([a.tpot_s for a in served if a.tpot_s is not None]),
        "requests_per_second": _round(len(served) / seconds if seconds > 0 else None, 1),
        "output_tokens_per_second": _round(
            sum(counts) / seconds if counts and seconds > 0 else None, 1
        ),
        "replies_without_token_count": len(served) - len(counts),
        **({"errors": sorted({a.error for a in answers if not a.ok})[:5]} if failed else {}),
    }
