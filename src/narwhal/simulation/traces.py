"""Streaming trace readers, synthetic multi-phase shapes, and profile domain checks."""

from __future__ import annotations

import csv
import itertools
import json
import math
import random
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from ..profiling.model import Profile

TRACE_FORMATS = ("journal", "block-trace", "usage-jsonl", "azure-csv", "burst-csv")
ArrivalKind = Literal["poisson", "uniform"]
WindowSpec = float | tuple[float, float | None] | str | None

_SHARED_PREFIX_OFFSET = 1
_UNIQUE_BLOCK_OFFSET = 10_000_000

_PRESET_PHASES: dict[str, tuple[dict[str, Any], ...]] = {
    "steady": (
        {
            "name": "steady",
            "duration_s": 120.0,
            "rate_rps": 16.0,
            "input_tokens": 2048,
            "output_tokens": 256,
            "arrival": "poisson",
        },
    ),
    "balanced": (
        {
            "name": "balanced",
            "duration_s": 120.0,
            "rate_rps": 16.0,
            "input_tokens": 2048,
            "output_tokens": 256,
            "arrival": "poisson",
        },
    ),
    "prefill-heavy": (
        {
            "name": "prefill_heavy",
            "duration_s": 120.0,
            "rate_rps": 28.0,
            "input_tokens": 8192,
            "output_tokens": 256,
            "arrival": "poisson",
        },
    ),
    "decode-heavy": (
        {
            "name": "decode_heavy",
            "duration_s": 180.0,
            "rate_rps": 6.0,
            "input_tokens": 1024,
            "output_tokens": 4096,
            "arrival": "poisson",
        },
    ),
    "agentic": (
        {
            "name": "agentic",
            "duration_s": 120.0,
            "rate_rps": 32.0,
            "input_tokens": 8192,
            "output_tokens": 512,
            "prefix_tokens": 6400,
            "sessions": 32,
            "arrival": "poisson",
        },
    ),
    "burst": (
        {
            "name": "burst",
            "duration_s": 90.0,
            "rate_rps": 36.0,
            "input_tokens": 12288,
            "output_tokens": 256,
            "arrival": "poisson",
        },
    ),
    "phase-shift": (
        {
            "name": "prefill_wave",
            "duration_s": 120.0,
            "rate_rps": 28.0,
            "input_tokens": 6144,
            "output_tokens": 512,
            "arrival": "poisson",
        },
        {
            "name": "decode_wave",
            "duration_s": 150.0,
            "rate_rps": 6.0,
            "input_tokens": 1024,
            "output_tokens": 4096,
            "arrival": "poisson",
        },
        {
            "name": "agentic_wave",
            "duration_s": 120.0,
            "rate_rps": 32.0,
            "input_tokens": 8192,
            "output_tokens": 512,
            "prefix_tokens": 6400,
            "sessions": 32,
            "arrival": "poisson",
        },
    ),
}


@dataclass(frozen=True, slots=True)
class TraceArrival:
    """Normalized request arrival with token counts and optional prefix block IDs."""

    at_s: float
    input_tokens: int
    output_tokens: int
    hash_ids: tuple[int, ...] = ()
    request_id: str | None = None
    session_id: str | None = None
    phase: str | None = None
    priority: str = "P0"

    @property
    def input_len(self) -> int:
        """Prompt length alias matching `Request.input_len`."""
        return self.input_tokens

    @property
    def output_len(self) -> int:
        """Target output length alias matching `Request.output_len`."""
        return self.output_tokens


@dataclass(frozen=True, slots=True)
class PhaseSpec:
    """Parameters for one open-loop synthetic workload phase."""

    name: str
    duration_s: float
    rate_rps: float
    input_tokens: int
    output_tokens: int
    prefix_tokens: int = 0
    sessions: int = 0
    arrival: ArrivalKind = "poisson"

    def __post_init__(self) -> None:
        if not self.name or not all(c.isalnum() or c in "-_" for c in self.name):
            raise ValueError(f"invalid phase name {self.name!r}")
        _require_positive_float(self.duration_s, f"{self.name}.duration_s")
        _require_positive_float(self.rate_rps, f"{self.name}.rate_rps")
        _require_int(self.input_tokens, f"{self.name}.input_tokens", minimum=1)
        _require_int(self.output_tokens, f"{self.name}.output_tokens", minimum=1)
        _require_int(self.prefix_tokens, f"{self.name}.prefix_tokens", minimum=0)
        if self.prefix_tokens >= self.input_tokens:
            raise ValueError(f"{self.name}.prefix_tokens must be smaller than input_tokens")
        _require_int(self.sessions, f"{self.name}.sessions", minimum=0)
        if self.arrival not in ("poisson", "uniform"):
            raise ValueError(f"{self.name}.arrival must be poisson or uniform")


@dataclass(frozen=True, slots=True)
class WorkloadShape:
    """Ordered sequence of synthetic workload phases and deterministic RNG seed."""

    phases: tuple[PhaseSpec, ...]
    seed: int = 42

    def __post_init__(self) -> None:
        if not self.phases:
            raise ValueError("workload shape requires at least one phase")
        _require_int(self.seed, "seed", minimum=0)
        seen: set[str] = set()
        for phase in self.phases:
            if phase.name in seen:
                raise ValueError(f"duplicate phase name {phase.name!r}")
            seen.add(phase.name)


@dataclass(frozen=True, slots=True)
class DomainCheck:
    """Result of validating a request's token lengths against profile bounds."""

    in_domain: bool
    reason: str | None = None


def parse_window(window: WindowSpec) -> tuple[float, float | None] | None:
    """Parse `window` into a normalized `(start_s, end_s)` time range, or return None."""
    if window is None:
        return None
    if isinstance(window, int | float) and not isinstance(window, bool):
        duration = _require_positive_float(window, "window")
        return (0.0, duration)
    if isinstance(window, tuple):
        if len(window) != 2:
            raise ValueError("window tuple must be (start_s, end_s)")
        start_s = _require_nonnegative_float(window[0], "window[0]")
        end_s = None if window[1] is None else _require_positive_float(window[1], "window[1]")
        if end_s is not None and end_s <= start_s:
            raise ValueError("window end_s must exceed start_s")
        return (start_s, end_s)
    if isinstance(window, str):
        raw = window.strip()
        if not raw:
            return None
        for sep in ("..", ":", ","):
            if sep in raw:
                left, right = raw.split(sep, 1)
                start_s = _parse_seconds(left, "window start") if left.strip() else 0.0
                end_s = _parse_seconds(right, "window end") if right.strip() else None
                if end_s is not None and end_s <= start_s:
                    raise ValueError("window end_s must exceed start_s")
                return (start_s, end_s)
        duration = _parse_seconds(raw, "window")
        if duration <= 0.0:
            raise ValueError("window duration must be positive")
        return (0.0, duration)
    raise ValueError(f"unsupported window specification {window!r}")


def request_domain_violation(
    profile: Profile,
    input_tokens: int,
    output_tokens: int,
) -> str | None:
    """Return the first profile bound violated by the token counts, or None if in domain."""
    if input_tokens < 1 or output_tokens < 1:
        return "nonpositive_tokens"
    if profile.prefill_max_tokens is not None and input_tokens > profile.prefill_max_tokens:
        return "prefill_max_tokens"
    total_tokens = input_tokens + output_tokens
    if profile.decode_max_kv_tokens is not None and total_tokens > profile.decode_max_kv_tokens:
        if (
            profile.kv_capacity_tokens is not None
            and profile.kv_capacity_tokens <= profile.decode_max_kv_tokens
            and total_tokens > profile.kv_capacity_tokens
        ):
            return "kv_capacity_tokens"
        return "decode_max_kv_tokens"
    if profile.kv_capacity_tokens is not None and total_tokens > profile.kv_capacity_tokens:
        return "kv_capacity_tokens"
    return None


def check_request_domain(
    profile: Profile,
    input_tokens: int,
    output_tokens: int,
) -> DomainCheck:
    """Check request token lengths against `profile` prefill and KV capacity bounds."""
    violation = request_domain_violation(profile, input_tokens, output_tokens)
    return DomainCheck(in_domain=violation is None, reason=violation)


def filter_in_domain(
    arrivals: Iterable[TraceArrival],
    profile: Profile,
) -> Iterator[tuple[TraceArrival, str | None]]:
    """Yield each arrival paired with its profile domain violation, or None if in domain."""
    for arrival in arrivals:
        yield (
            arrival,
            request_domain_violation(profile, arrival.input_tokens, arrival.output_tokens),
        )


def transform_arrivals(
    arrivals: Iterable[TraceArrival],
    *,
    rate_scale: float = 1.0,
    window: WindowSpec = None,
) -> Iterator[TraceArrival]:
    """Clip a monotonic arrival stream to a source time window and rescale arrival gaps."""
    scale = _require_positive_float(rate_scale, "rate_scale")
    bounds = parse_window(window)
    start_s = 0.0 if bounds is None else bounds[0]
    end_s = None if bounds is None else bounds[1]
    origin_s: float | None = None
    rebasing_s: float | None = None
    for arrival in arrivals:
        if origin_s is None:
            origin_s = arrival.at_s
        offset_s = max(0.0, arrival.at_s - origin_s)
        if offset_s < start_s:
            continue
        if end_s is not None and offset_s >= end_s:
            continue
        if rebasing_s is None:
            rebasing_s = offset_s if start_s > 0.0 else 0.0
        scaled_at = max(0.0, (offset_s - rebasing_s) / scale)
        yield TraceArrival(
            at_s=scaled_at,
            input_tokens=arrival.input_tokens,
            output_tokens=arrival.output_tokens,
            hash_ids=arrival.hash_ids,
            request_id=arrival.request_id,
            session_id=arrival.session_id,
            phase=arrival.phase,
            priority=arrival.priority,
        )


def read_trace(
    path: Path,
    fmt: str,
    *,
    block_size: int = 64,
    rate_scale: float = 1.0,
    window: WindowSpec = None,
) -> Iterator[TraceArrival]:
    """Stream normalized request arrivals from a trace file in format `fmt`."""
    _require_int(block_size, "block_size", minimum=1)
    _require_positive_float(rate_scale, "rate_scale")
    parse_window(window)
    if fmt not in TRACE_FORMATS:
        known = ", ".join(TRACE_FORMATS)
        raise ValueError(f"unknown trace format {fmt!r}; expected one of {known}")
    if fmt == "journal":
        raw = _read_journal(path)
    elif fmt == "block-trace":
        raw = _read_block_trace(path)
    elif fmt == "usage-jsonl":
        raw = _read_usage_jsonl(path, block_size=block_size)
    elif fmt == "azure-csv":
        raw = _read_csv_trace(
            path,
            columns=("TIMESTAMP", "ContextTokens", "GeneratedTokens"),
            iso_time=True,
        )
    else:
        raw = _read_csv_trace(
            path,
            columns=("Timestamp", "Request tokens", "Response tokens"),
            iso_time=False,
        )
    return transform_arrivals(raw, rate_scale=rate_scale, window=window)


def parse_shape(
    spec: (
        str | Path | Mapping[str, Any] | Sequence[Mapping[str, Any] | PhaseSpec] | WorkloadShape
    ),
    *,
    seed: int = 42,
) -> WorkloadShape:
    """Parse a preset name, inline phase DSL, or JSON specification into a `WorkloadShape`."""
    if isinstance(spec, WorkloadShape):
        return spec
    if isinstance(spec, Path):
        loaded = json.loads(spec.read_text(encoding="utf-8"))
        return parse_shape(loaded, seed=seed)
    if isinstance(spec, Mapping):
        raw_seed = int(spec.get("seed", seed))
        raw_phases = spec.get("phases")
        if isinstance(raw_phases, Sequence) and not isinstance(raw_phases, str | bytes):
            return WorkloadShape(
                phases=tuple(_phase_from_mapping(item, idx) for idx, item in enumerate(raw_phases)),
                seed=raw_seed,
            )
        return WorkloadShape(phases=(_phase_from_mapping(spec, 0),), seed=raw_seed)
    if isinstance(spec, Sequence) and not isinstance(spec, str | bytes):
        phases = tuple(
            item if isinstance(item, PhaseSpec) else _phase_from_mapping(item, idx)
            for idx, item in enumerate(spec)
        )
        return WorkloadShape(phases=phases, seed=seed)
    if isinstance(spec, str):
        text = spec.strip()
        if not text:
            raise ValueError("shape specification must be nonempty")
        preset_key = text.lower().replace("_", "-")
        if preset_key in _PRESET_PHASES:
            return parse_shape(_PRESET_PHASES[preset_key], seed=seed)
        if text.startswith(("{", "[")):
            return parse_shape(json.loads(text), seed=seed)
        candidate = Path(text)
        if text.endswith(".json") and candidate.is_file():
            return parse_shape(candidate, seed=seed)
        return _parse_shape_dsl(text, seed=seed)
    raise ValueError(f"unsupported shape specification {spec!r}")


def generate_shape(
    shape: (
        str | Path | Mapping[str, Any] | Sequence[Mapping[str, Any] | PhaseSpec] | WorkloadShape
    ),
    *,
    block_size: int = 64,
    rate_scale: float = 1.0,
    window: WindowSpec = None,
    seed: int | None = None,
) -> Iterator[TraceArrival]:
    """Generate deterministic request arrivals for a synthetic workload shape."""
    _require_int(block_size, "block_size", minimum=1)
    scale = _require_positive_float(rate_scale, "rate_scale")
    bounds = parse_window(window)
    parsed = parse_shape(shape, seed=42 if seed is None else seed)
    effective_seed = parsed.seed if seed is None else seed
    return _stream_shape(
        parsed,
        seed=effective_seed,
        block_size=block_size,
        rate_scale=scale,
        bounds=bounds,
    )


def _stream_shape(
    shape: WorkloadShape,
    *,
    seed: int,
    block_size: int,
    rate_scale: float,
    bounds: tuple[float, float | None] | None,
) -> Iterator[TraceArrival]:
    start_s = 0.0 if bounds is None else bounds[0]
    end_s = None if bounds is None else bounds[1]
    cursor_s = 0.0
    index = 0
    unique_counter = itertools.count(_UNIQUE_BLOCK_OFFSET)
    session_prefixes: dict[str, tuple[int, ...]] = {}
    next_prefix_id = itertools.count(_SHARED_PREFIX_OFFSET)

    for phase_num, phase in enumerate(shape.phases):
        effective_rps = phase.rate_rps * rate_scale
        rng = random.Random(f"{seed}:phase:{phase_num}:{phase.name}")  # noqa: S311
        if phase.arrival == "uniform":
            count = max(1, round(phase.duration_s * effective_rps))
            step_s = phase.duration_s / count
            offsets = [i * step_s for i in range(count)]
        else:
            offsets = []
            rel_t = 0.0
            while True:
                rel_t += rng.expovariate(effective_rps)
                if rel_t >= phase.duration_s:
                    break
                offsets.append(rel_t)

        full_blocks = phase.input_tokens // block_size
        prefix_blocks = min(full_blocks, phase.prefix_tokens // block_size)
        suffix_blocks = max(0, full_blocks - prefix_blocks)

        for local_idx, rel_s in enumerate(offsets):
            raw_at = cursor_s + rel_s
            session_id = (
                f"{phase.name}-s{local_idx % phase.sessions}" if phase.sessions > 0 else None
            )
            hash_ids: tuple[int, ...] = ()
            if prefix_blocks > 0:
                prefix_key = session_id or f"shared-{phase.name}"
                shared = session_prefixes.get(prefix_key)
                if shared is None or len(shared) < prefix_blocks:
                    shared = tuple(next(next_prefix_id) for _ in range(prefix_blocks))
                    session_prefixes[prefix_key] = shared
                tail = tuple(next(unique_counter) for _ in range(suffix_blocks))
                hash_ids = (*shared[:prefix_blocks], *tail)
            req_idx = index
            index += 1
            if raw_at < start_s:
                continue
            if end_s is not None and raw_at >= end_s:
                continue
            yield TraceArrival(
                at_s=raw_at - start_s,
                input_tokens=phase.input_tokens,
                output_tokens=phase.output_tokens,
                hash_ids=hash_ids,
                request_id=f"{phase.name}-{req_idx}",
                session_id=session_id,
                phase=phase.name,
            )
        cursor_s += phase.duration_s


def _read_journal(path: Path) -> Iterator[TraceArrival]:
    rows: list[tuple[float, int, int, int, tuple[int, ...], str, str | None, str]] = []
    with path.open(encoding="utf-8") as stream:
        for line_no, text in enumerate(stream, 1):
            stripped = text.strip()
            if not stripped:
                continue
            where = f"{path}:{line_no}"
            row = _load_json_object(stripped, where)
            if "meta" in row and "rid" not in row:
                continue
            if "event" in row:
                continue
            if "arrived" not in row or "rid" not in row:
                continue
            arrived = _parse_float_field(row.get("arrived"), f"{where}.arrived")
            raw_in = row.get("input_len")
            if isinstance(raw_in, bool) or not isinstance(raw_in, int) or raw_in < 1:
                continue
            raw_out = row.get("output_len")
            raw_wanted = row.get("wanted_len")
            if not isinstance(raw_out, bool) and isinstance(raw_out, int) and raw_out > 0:
                out_tokens = raw_out
            elif (
                not isinstance(raw_wanted, bool) and isinstance(raw_wanted, int) and raw_wanted > 0
            ):
                out_tokens = raw_wanted
            else:
                continue
            raw_hashes = row.get("hash_ids") if "hash_ids" in row else row.get("prefix_hashes")
            hash_ids = _optional_hash_ids(raw_hashes, where)
            req_id = (
                str(row["client_rid"])
                if isinstance(row.get("client_rid"), str) and row["client_rid"]
                else str(row["rid"])
            )
            session_id = str(row["session_id"]) if isinstance(row.get("session_id"), str) else None
            raw_priority = row.get("priority")
            priority = (
                raw_priority
                if isinstance(raw_priority, str) and raw_priority in ("P0", "P1", "P2")
                else "P0"
            )
            rows.append(
                (arrived, line_no, raw_in, out_tokens, hash_ids, req_id, session_id, priority)
            )
    rows.sort(key=lambda item: (item[0], item[1]))
    origin = rows[0][0] if rows else 0.0
    for arrived, _, in_tok, out_tok, hashes, req_id, sess_id, priority in rows:
        yield TraceArrival(
            at_s=max(0.0, arrived - origin),
            input_tokens=in_tok,
            output_tokens=out_tok,
            hash_ids=hashes,
            request_id=req_id,
            session_id=sess_id,
            priority=priority,
        )


def _read_block_trace(path: Path) -> Iterator[TraceArrival]:
    origin_s: float | None = None
    prev_s = 0.0
    with path.open(encoding="utf-8") as stream:
        for line_no, text in enumerate(stream, 1):
            stripped = text.strip()
            if not stripped:
                continue
            where = f"{path}:{line_no}"
            row = _load_json_object(stripped, where)
            if "requests" in row and isinstance(row.get("id"), str):
                yield from _session_block_entries(row, where)
                continue
            if "timestamp" not in row:
                raise ValueError(f"{where}: block-trace row requires timestamp")
            stamp_ms = _parse_float_field(row["timestamp"], f"{where}.timestamp")
            raw_s = stamp_ms / 1000.0
            in_tok = _parse_int_field(row.get("input_length"), f"{where}.input_length")
            out_tok = _parse_int_field(row.get("output_length"), f"{where}.output_length")
            if in_tok < 1 or out_tok < 1:
                continue
            hashes = _optional_hash_ids(row.get("hash_ids"), where)
            if origin_s is None:
                origin_s = raw_s
            at_s = max(prev_s, raw_s - origin_s)
            prev_s = at_s
            req_id = str(row["request_id"]) if isinstance(row.get("request_id"), str) else None
            sess_id = str(row["session_id"]) if isinstance(row.get("session_id"), str) else None
            yield TraceArrival(
                at_s=at_s,
                input_tokens=in_tok,
                output_tokens=out_tok,
                hash_ids=hashes,
                request_id=req_id,
                session_id=sess_id,
            )


def _session_block_entries(session: Mapping[str, Any], where: str) -> Iterator[TraceArrival]:
    session_id = str(session["id"])
    entries = session.get("requests")
    if not isinstance(entries, list):
        raise ValueError(f"{where}: session requests must be a list")
    for idx, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            raise ValueError(f"{where}: request entry must be an object")
        if entry.get("type") == "subagent" and isinstance(entry.get("requests"), list):
            for sub in entry["requests"]:
                if isinstance(sub, Mapping):
                    in_tok = _parse_int_field(sub.get("in"), f"{where}.in")
                    out_tok = _parse_int_field(sub.get("out"), f"{where}.out")
                    if in_tok >= 1 and out_tok >= 1:
                        t_s = _parse_float_field(sub.get("t", 0.0), f"{where}.t")
                        hashes = _optional_hash_ids(sub.get("hash_ids"), where)
                        yield TraceArrival(
                            at_s=max(0.0, t_s),
                            input_tokens=in_tok,
                            output_tokens=out_tok,
                            hash_ids=hashes,
                            request_id=f"{session_id}-sub-{idx}",
                            session_id=session_id,
                        )
            continue
        in_tok = _parse_int_field(entry.get("in"), f"{where}.in")
        out_tok = _parse_int_field(entry.get("out"), f"{where}.out")
        if in_tok >= 1 and out_tok >= 1:
            t_s = _parse_float_field(entry.get("t", 0.0), f"{where}.t")
            hashes = _optional_hash_ids(entry.get("hash_ids"), where)
            yield TraceArrival(
                at_s=max(0.0, t_s),
                input_tokens=in_tok,
                output_tokens=out_tok,
                hash_ids=hashes,
                request_id=f"{session_id}-{idx}",
                session_id=session_id,
            )


def _read_usage_jsonl(path: Path, *, block_size: int) -> Iterator[TraceArrival]:
    origin_s: float | None = None
    prev_s = 0.0
    unique_ids = itertools.count(_UNIQUE_BLOCK_OFFSET)
    session_chains: dict[str, list[int]] = {}
    with path.open(encoding="utf-8") as stream:
        for line_no, text in enumerate(stream, 1):
            stripped = text.strip()
            if not stripped:
                continue
            where = f"{path}:{line_no}"
            row = _load_json_object(stripped, where)
            raw_s = _extract_usage_timestamp(row, where, fallback_index=line_no - 1)
            raw_usage = row.get("usage")
            usage: Mapping[str, Any] = raw_usage if isinstance(raw_usage, Mapping) else row
            prompt_tokens = _parse_int_field(usage.get("prompt_tokens"), f"{where}.prompt_tokens")
            completion_tokens = _parse_int_field(
                usage.get("completion_tokens"), f"{where}.completion_tokens"
            )
            if prompt_tokens < 1 or completion_tokens < 1:
                continue
            details = usage.get("prompt_tokens_details")
            if details is None and isinstance(row.get("prompt_tokens_details"), Mapping):
                details = row["prompt_tokens_details"]
            cached_tokens: int | None = None
            if details is not None:
                if not isinstance(details, Mapping):
                    raise ValueError(f"{where}: prompt_tokens_details must be an object")
                if details.get("cached_tokens") is not None:
                    cached_tokens = _parse_int_field(
                        details["cached_tokens"], f"{where}.cached_tokens"
                    )
            session_id = _extract_session_id(row)
            hash_ids = _synthesize_usage_hashes(
                prompt_tokens=prompt_tokens,
                cached_tokens=cached_tokens,
                session_id=session_id,
                block_size=block_size,
                session_chains=session_chains,
                unique_ids=unique_ids,
            )
            if origin_s is None:
                origin_s = raw_s
            at_s = max(prev_s, raw_s - origin_s)
            prev_s = at_s
            req_id = str(row["id"]) if isinstance(row.get("id"), str) and row["id"] else None
            yield TraceArrival(
                at_s=at_s,
                input_tokens=prompt_tokens,
                output_tokens=completion_tokens,
                hash_ids=hash_ids,
                request_id=req_id,
                session_id=session_id,
            )


def _synthesize_usage_hashes(
    *,
    prompt_tokens: int,
    cached_tokens: int | None,
    session_id: str | None,
    block_size: int,
    session_chains: dict[str, list[int]],
    unique_ids: Iterator[int],
) -> tuple[int, ...]:
    total_blocks = prompt_tokens // block_size
    if total_blocks <= 0:
        return ()
    prev = session_chains.get(session_id, []) if session_id is not None else []
    if cached_tokens is None:
        reused_target = min(len(prev), max(0, (prompt_tokens - 1) // block_size))
    else:
        reused_target = min(total_blocks, max(0, cached_tokens) // block_size)

    blocks: list[int] = []
    if prev and reused_target > 0:
        take = min(len(prev), reused_target)
        blocks.extend(prev[:take])
    if len(blocks) < reused_target:
        missing = reused_target - len(blocks)
        start = _SHARED_PREFIX_OFFSET + len(blocks)
        blocks.extend(range(start, start + missing))
    while len(blocks) < total_blocks:
        blocks.append(next(unique_ids))
    if session_id is not None:
        session_chains[session_id] = list(blocks)
    return tuple(blocks)


def _read_csv_trace(
    path: Path,
    *,
    columns: tuple[str, str, str],
    iso_time: bool,
) -> Iterator[TraceArrival]:
    time_col, in_col, out_col = columns
    origin_dt: datetime | None = None
    origin_s: float | None = None
    prev_s = 0.0
    with path.open(newline="", encoding="utf-8") as stream:
        reader = csv.DictReader(stream)
        fieldnames = reader.fieldnames or ()
        missing = [col for col in columns if col not in fieldnames]
        if missing:
            raise ValueError(f"{path}: missing required columns: {', '.join(missing)}")
        for line_no, row in enumerate(reader, 2):
            where = f"{path}:{line_no}"
            raw_time = row.get(time_col)
            if not isinstance(raw_time, str) or not raw_time.strip():
                raise ValueError(f"{where}: missing timestamp")
            try:
                if iso_time:
                    stamp = datetime.fromisoformat(raw_time.strip())
                    if origin_dt is None:
                        origin_dt = stamp
                    raw_s = (stamp - origin_dt).total_seconds()
                else:
                    raw_s = float(raw_time.strip())
                    if not math.isfinite(raw_s):
                        raise ValueError
            except ValueError as exc:
                raise ValueError(f"{where}: unreadable timestamp {raw_time!r}") from exc
            in_tok = _parse_csv_int(row.get(in_col), f"{where}.{in_col}")
            out_tok = _parse_csv_int(row.get(out_col), f"{where}.{out_col}")
            if in_tok < 1 or out_tok < 1:
                continue
            if origin_s is None:
                origin_s = raw_s
            at_s = max(prev_s, raw_s - origin_s)
            prev_s = at_s
            yield TraceArrival(at_s=at_s, input_tokens=in_tok, output_tokens=out_tok)


def _extract_usage_timestamp(row: Mapping[str, Any], where: str, *, fallback_index: int) -> float:
    if "timestamp_ms" in row and row["timestamp_ms"] is not None:
        return _parse_float_field(row["timestamp_ms"], f"{where}.timestamp_ms") / 1000.0
    for key in ("timestamp", "created", "created_at", "at_s"):
        val = row.get(key)
        if val is None:
            continue
        if isinstance(val, str):
            text = val.strip()
            try:
                return float(text)
            except ValueError:
                pass
            try:
                return datetime.fromisoformat(text).timestamp()
            except ValueError as exc:
                raise ValueError(f"{where}: unreadable timestamp {val!r}") from exc
        return _parse_float_field(val, f"{where}.{key}")
    return float(fallback_index)


def _extract_session_id(row: Mapping[str, Any]) -> str | None:
    for key in ("session_id", "conversation_id"):
        val = row.get(key)
        if isinstance(val, str) and val:
            return val
    meta = row.get("metadata")
    if isinstance(meta, Mapping):
        for key in ("session_id", "conversation_id"):
            val = meta.get(key)
            if isinstance(val, str) and val:
                return val
    return None


def _phase_from_mapping(raw: Mapping[str, Any], index: int) -> PhaseSpec:
    if not isinstance(raw, Mapping):
        raise ValueError("phase entry must be an object")
    arrival_raw = str(raw.get("arrival", "poisson")).lower()
    if arrival_raw not in ("poisson", "uniform"):
        raise ValueError(f"unsupported arrival distribution {arrival_raw!r}")
    arrival: ArrivalKind = "uniform" if arrival_raw == "uniform" else "poisson"
    return PhaseSpec(
        name=str(raw.get("name") or f"phase_{index}"),
        duration_s=_require_positive_float(raw.get("duration_s", 60.0), "duration_s"),
        rate_rps=_require_positive_float(
            raw["rate_rps"] if "rate_rps" in raw else raw.get("rps", 10.0), "rate_rps"
        ),
        input_tokens=_parse_int_field(
            raw["input_tokens"] if "input_tokens" in raw else raw.get("in"), "input_tokens"
        ),
        output_tokens=_parse_int_field(
            raw["output_tokens"] if "output_tokens" in raw else raw.get("out"), "output_tokens"
        ),
        prefix_tokens=_parse_int_field(raw.get("prefix_tokens", 0), "prefix_tokens"),
        sessions=_parse_int_field(raw.get("sessions", 0), "sessions"),
        arrival=arrival,
    )


def _parse_shape_dsl(text: str, *, seed: int) -> WorkloadShape:
    normalized = text.replace("->", ";")
    chunks = [chunk.strip() for chunk in normalized.split(";") if chunk.strip()]
    if not chunks:
        raise ValueError("shape specification contains no phases")
    phases = tuple(_parse_phase_clause(chunk, idx) for idx, chunk in enumerate(chunks))
    return WorkloadShape(phases=phases, seed=seed)


def _parse_phase_clause(clause: str, index: int) -> PhaseSpec:
    if "," in clause and "=" in clause and "@" not in clause:
        kv: dict[str, str] = {}
        for item in clause.split(","):
            part = item.strip()
            if not part:
                continue
            if "=" not in part:
                raise ValueError(f"expected key=value in shape clause {clause!r}")
            k, v = part.split("=", 1)
            kv[k.strip().lower()] = v.strip()
        return PhaseSpec(
            name=kv.get("name", f"phase_{index}"),
            duration_s=_parse_seconds(
                kv.get("duration_s") or kv.get("duration") or "60", "duration_s"
            ),
            rate_rps=_require_positive_float(
                float(kv.get("rate_rps") or kv.get("rps") or kv.get("rate") or "10"), "rate_rps"
            ),
            input_tokens=int(kv.get("input_tokens") or kv.get("input") or kv.get("in") or "1024"),
            output_tokens=int(
                kv.get("output_tokens") or kv.get("output") or kv.get("out") or "256"
            ),
            prefix_tokens=int(kv.get("prefix_tokens") or kv.get("prefix") or "0"),
            sessions=int(kv.get("sessions") or "0"),
            arrival="uniform" if kv.get("arrival") == "uniform" else "poisson",
        )

    name = f"phase_{index}"
    body = clause
    if "=" in clause.split("@", 1)[0]:
        candidate_name, rest = clause.split("=", 1)
        if "/" in rest and "@" in rest:
            name = candidate_name.strip()
            body = rest.strip()

    if "@" not in body or "/" not in body.split("@", 1)[0]:
        raise ValueError(f"unrecognized shape clause {clause!r}")
    lengths_part, tail = body.split("@", 1)
    in_str, out_str = lengths_part.split("/", 1)
    input_tokens = int(in_str.strip())
    output_tokens = int(out_str.strip())

    parts = [p.strip() for p in tail.split(":") if p.strip()]
    if not parts:
        raise ValueError(f"missing rate in shape clause {clause!r}")
    rate_str = parts[0].lower().removesuffix("rps").strip()
    rate_rps = _require_positive_float(float(rate_str), "rate_rps")
    duration_s = 60.0
    prefix_tokens = 0
    sessions = 0
    arrival: ArrivalKind = "poisson"
    for extra in parts[1:]:
        lower = extra.lower()
        if lower in ("poisson", "uniform"):
            arrival = "uniform" if lower == "uniform" else "poisson"
        elif "=" in extra:
            k, v = extra.split("=", 1)
            key = k.strip().lower()
            val = v.strip()
            if key in ("prefix", "prefix_tokens"):
                prefix_tokens = int(val)
            elif key == "sessions":
                sessions = int(val)
            elif key in ("duration", "duration_s"):
                duration_s = _parse_seconds(val, "duration_s")
            elif key == "arrival":
                if val.lower() not in ("poisson", "uniform"):
                    raise ValueError(f"unsupported arrival {val!r}")
                arrival = "uniform" if val.lower() == "uniform" else "poisson"
            else:
                raise ValueError(f"unknown shape option {key!r}")
        else:
            duration_s = _parse_seconds(extra, "duration_s")
    return PhaseSpec(
        name=name,
        duration_s=duration_s,
        rate_rps=rate_rps,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        prefix_tokens=prefix_tokens,
        sessions=sessions,
        arrival=arrival,
    )


def _load_json_object(line: str, where: str) -> Mapping[str, Any]:
    try:
        parsed = json.loads(line)
    except ValueError as exc:
        raise ValueError(f"{where}: malformed JSON") from exc
    if not isinstance(parsed, Mapping):
        raise ValueError(f"{where}: expected a JSON object")
    return parsed


def _optional_hash_ids(raw: object, where: str) -> tuple[int, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list | tuple) or any(
        isinstance(item, bool) or not isinstance(item, int) for item in raw
    ):
        raise ValueError(f"{where}: hash_ids must be a list of integers")
    return tuple(raw)


def _parse_seconds(raw: str, name: str) -> float:
    text = raw.strip().lower().removesuffix("s").strip()
    try:
        val = float(text)
    except ValueError as exc:
        raise ValueError(f"{name}: invalid seconds {raw!r}") from exc
    return _require_nonnegative_float(val, name)


def _parse_float_field(value: object, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ValueError(f"{where}: expected a finite number")
    return float(value)


def _parse_int_field(value: object, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{where}: expected an integer")
    if value < 0:
        raise ValueError(f"{where}: integer must be nonnegative")
    return value


def _parse_csv_int(value: object, where: str) -> int:
    if not isinstance(value, str):
        raise ValueError(f"{where}: expected integer column")
    try:
        parsed = int(value.strip())
    except ValueError as exc:
        raise ValueError(f"{where}: expected integer column") from exc
    if parsed < 0:
        raise ValueError(f"{where}: token count must be nonnegative")
    return parsed


def _require_positive_float(value: object, name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not math.isfinite(value)
        or value <= 0.0
    ):
        raise ValueError(f"{name} must be finite and positive")
    return float(value)


def _require_nonnegative_float(value: object, name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not math.isfinite(value)
        or value < 0.0
    ):
        raise ValueError(f"{name} must be finite and nonnegative")
    return float(value)


def _require_int(value: object, name: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value
