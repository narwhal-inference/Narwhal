"""`narwhal journal` subcommands for router request journals."""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, TextIO

from rich import box
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .. import command_results as results
from ..cli_support import documentation, failure, positive_seconds
from ..redaction import Redactor
from ..terminal.console import chip, interactive_console, render_console
from .journal import journal_files

DEFAULT_TTFT_S = 2.0
DEFAULT_TPOT_S = 0.0333
DEFAULT_TAIL = 20
FOLLOW_POLL_S = 0.2
DESCRIPTION = "Summarize and tail router request journals."


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("use a positive integer") from None
    if parsed < 1:
        raise argparse.ArgumentTypeError("use at least 1")
    return parsed


def _non_negative_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("use a number") from None
    if not (math.isfinite(parsed) and parsed >= 0):
        raise argparse.ArgumentTypeError("use a finite non-negative number")
    return parsed


def add_commands(commands: Any) -> None:
    """Register `narwhal journal` and its `summary` and `tail` subcommands."""
    journal = commands.add_parser(
        "journal",
        help="Summarize and tail router request journals",
        description=DESCRIPTION,
        epilog=documentation("reference/cli/journal.md"),
    )
    verbs = journal.add_subparsers(dest="action", required=True)

    summary = verbs.add_parser(
        "summary",
        help="Print outcomes, latency percentiles, cache hits, lending, and handoffs",
        description="Summarize outcomes, SLO attainment, latencies, prefix-cache hits, decode "
        "lending, retries, and handoffs across rotated request journals.",
    )
    results.add_format(summary)
    _add_source_args(summary)
    summary.add_argument(
        "--ttft-s",
        type=positive_seconds,
        default=DEFAULT_TTFT_S,
        metavar="SECONDS",
        help="time-to-first-token SLO target in seconds (default: %(default)s)",
    )
    summary.add_argument(
        "--tpot-s",
        type=positive_seconds,
        default=DEFAULT_TPOT_S,
        metavar="SECONDS",
        help="time-per-output-token SLO target in seconds (default: %(default)s)",
    )
    summary.add_argument(
        "--strict",
        action="store_true",
        help="fail with exit status 1 when the journal contains malformed JSON lines",
    )

    tail = verbs.add_parser(
        "tail",
        help="Print or follow matching request rows from a journal",
        description="Print the newest matching request rows from a journal, or follow "
        "appended and rotated rows.",
    )
    results.add_format(tail)
    _add_source_args(tail)
    tail.add_argument(
        "--tail",
        type=_positive_int,
        default=DEFAULT_TAIL,
        metavar="N",
        help="number of matching rows to print (default: %(default)s)",
    )
    tail.add_argument(
        "--follow",
        action="store_true",
        help="stream appended and rotated request rows until interrupted",
    )
    tail.add_argument(
        "--slow-ms",
        type=_non_negative_float,
        metavar="MS",
        help="minimum TTFT or total duration in milliseconds",
    )
    tail.add_argument(
        "--failed",
        action="store_true",
        help="print only rows whose terminal outcome is not completed",
    )
    tail.add_argument(
        "--retries",
        action="store_true",
        help="print only rows with multiple attempts or failed attempts",
    )
    tail.add_argument(
        "--lending",
        action="store_true",
        help="print only rows where a decode engine ran prefill",
    )
    tail.add_argument(
        "--strict",
        action="store_true",
        help="fail with exit status 1 when the journal contains malformed JSON lines",
    )


def _add_source_args(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--journal",
        type=Path,
        metavar="PATH",
        help="JSON Lines file for the request journal",
    )
    group.add_argument(
        "--run",
        type=Path,
        metavar="DIR",
        help="run directory containing journal.jsonl or lifecycle.json",
    )
    group.add_argument("--fleet", metavar="NAME", help="saved fleet name")


def _latest_journal_in(directory: Path) -> Path | None:
    direct = directory / "journal.jsonl"
    if direct.exists() or direct.with_name("journal.jsonl.1").exists():
        return direct
    lifecycle = directory / "lifecycle.json"
    if lifecycle.is_file():
        try:
            run_value = json.loads(lifecycle.read_text(encoding="utf-8")).get("run")
            if isinstance(run_value, str) and run_value:
                candidate = Path(run_value) / "journal.jsonl"
                if candidate.exists() or candidate.with_name("journal.jsonl.1").exists():
                    return candidate
        except (OSError, ValueError):
            pass
    matches = sorted(
        (p for p in directory.glob("run-*/journal.jsonl") if p.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return matches[0] if matches else None


def resolve_journal(journal: Path | None, run_dir: Path | None, *, cwd: Path | None = None) -> Path:
    """Resolve the active journal path from `--journal`, `--run`, or workspace defaults."""
    if journal is not None:
        if not journal_files(journal):
            raise FileNotFoundError(f"journal not found: {journal}")
        return journal
    if run_dir is not None:
        found = _latest_journal_in(run_dir)
        if found is None:
            raise FileNotFoundError(f"no journal.jsonl found under {run_dir}")
        return found
    base = Path.cwd() if cwd is None else cwd
    for candidate_root in (base / "runs" / "dev", base):
        found = _latest_journal_in(candidate_root)
        if found is not None:
            return found
    raise FileNotFoundError("no journal.jsonl found; pass --journal PATH or --run DIR")


def _parse_rows(
    paths: Sequence[Path],
) -> tuple[list[dict[str, Any]], int, int]:
    """Parse request rows and count events and malformed lines across `paths`."""
    requests: list[dict[str, Any]] = []
    events = 0
    malformed = 0
    for file in paths:
        with file.open("r", encoding="utf-8", errors="replace") as stream:
            for raw in stream:
                line = raw.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    malformed += 1
                    continue
                if not isinstance(row, dict):
                    malformed += 1
                    continue
                if "meta" in row:
                    continue
                if "event" in row:
                    events += 1
                    continue
                if "terminal" in row:
                    requests.append(row)
    return requests, events, malformed


def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, math.ceil(fraction * len(ordered)) - 1)
    return ordered[index]


def _spread(values: list[float]) -> dict[str, float | None]:
    return {
        "p50": _round_opt(_percentile(values, 0.5)),
        "p95": _round_opt(_percentile(values, 0.95)),
        "p99": _round_opt(_percentile(values, 0.99)),
    }


def _round_opt(value: float | None, digits: int = 4) -> float | None:
    return None if value is None else round(value, digits)


def _placed_cached_tokens(row: Mapping[str, Any]) -> int:
    placement = row.get("cache_placement")
    if isinstance(placement, Mapping):
        placed = placement.get("placed_cached_tokens")
        if isinstance(placed, int) and not isinstance(placed, bool):
            return max(0, placed)
    cached = row.get("cached_tokens")
    if isinstance(cached, Mapping):
        counts = [v for v in cached.values() if isinstance(v, int) and not isinstance(v, bool)]
        return max(counts, default=0)
    return 0


def _is_lending(row: Mapping[str, Any]) -> bool:
    return row.get("prefill_role") == "decode" and not bool(row.get("single_leg", False))


def _has_retry(row: Mapping[str, Any]) -> bool:
    attempts = row.get("attempts")
    if isinstance(attempts, int) and attempts > 1:
        return True
    failures = row.get("attempt_failures")
    return isinstance(failures, list) and bool(failures)


def summarize(
    path: Path,
    *,
    ttft_s: float = DEFAULT_TTFT_S,
    tpot_s: float = DEFAULT_TPOT_S,
) -> dict[str, Any]:
    """Compute outcome counts, SLO attainment, latencies, and handoffs for `path`."""
    files = journal_files(path)
    requests, events, malformed = _parse_rows(files)
    outcomes = Counter(str(row.get("terminal") or "unknown") for row in requests)
    completed = [row for row in requests if row.get("terminal") == "completed"]
    ttfts = [
        float(row["ttft_s"])
        for row in completed
        if isinstance(row.get("ttft_s"), int | float) and not isinstance(row.get("ttft_s"), bool)
    ]
    tpots = [
        float(row["tpot_s"])
        for row in completed
        if isinstance(row.get("tpot_s"), int | float) and not isinstance(row.get("tpot_s"), bool)
    ]
    durations = [
        float(row["duration_s"])
        for row in requests
        if isinstance(row.get("duration_s"), int | float)
        and not isinstance(row.get("duration_s"), bool)
    ]
    slo_met = 0
    for row in completed:
        ttft = row.get("ttft_s")
        tpot = row.get("tpot_s")
        if (
            isinstance(ttft, int | float)
            and not isinstance(ttft, bool)
            and ttft <= ttft_s
            and (
                tpot is None
                or (isinstance(tpot, int | float) and not isinstance(tpot, bool) and tpot <= tpot_s)
            )
        ):
            slo_met += 1
    cache_hits = 0
    total_cached = 0
    total_input = 0
    lending_count = 0
    retry_count = 0
    failure_causes: Counter[str] = Counter()
    handoffs: Counter[str] = Counter()
    single_leg_count = 0
    engine_ids: set[str] = set()
    for row in requests:
        placed = _placed_cached_tokens(row)
        total_cached += placed
        if placed > 0:
            cache_hits += 1
        inp = row.get("input_len")
        if isinstance(inp, int) and not isinstance(inp, bool) and inp > 0:
            total_input += inp
        if _is_lending(row):
            lending_count += 1
        if _has_retry(row):
            retry_count += 1
        failures = row.get("attempt_failures")
        if isinstance(failures, list):
            for entry in failures:
                if isinstance(entry, Mapping):
                    phase = str(entry.get("phase") or "unknown")
                    reason = str(entry.get("reason") or "unknown")
                    failure_causes[f"{phase}:{reason}"] += 1
        prefill_iid = row.get("prefill_iid")
        decode_iid = row.get("decode_iid")
        if isinstance(prefill_iid, str) and prefill_iid:
            engine_ids.add(prefill_iid)
        if isinstance(decode_iid, str) and decode_iid:
            engine_ids.add(decode_iid)
        if row.get("single_leg"):
            single_leg_count += 1
        elif prefill_iid and decode_iid:
            handoffs[f"{prefill_iid} -> {decode_iid}"] += 1
    total = len(requests)
    resolved = str(path.resolve())
    what_if = f"narwhal what-if --trace {resolved}"
    if len(engine_ids) >= 2:
        what_if += f" --engines {len(engine_ids)}"
    return {
        "journal": resolved,
        "files": [str(file.resolve()) for file in files],
        "requests": total,
        "events": events,
        "malformed_lines": malformed,
        "outcomes": dict(sorted(outcomes.items())),
        "slo": {
            "ttft_s": ttft_s,
            "tpot_s": tpot_s,
            "met": slo_met,
            "completed_attainment": _round_opt(slo_met / len(completed)) if completed else None,
            "overall_attainment": _round_opt(slo_met / total) if total else None,
        },
        "ttft_s": _spread(ttfts),
        "tpot_s": _spread(tpots),
        "duration_s": _spread(durations),
        "prefix_cache": {
            "hit_requests": cache_hits,
            "hit_rate": _round_opt(cache_hits / total) if total else None,
            "cached_tokens": total_cached,
            "input_tokens": total_input,
            "token_hit_rate": _round_opt(total_cached / total_input) if total_input else None,
        },
        "lending": {
            "requests": lending_count,
            "rate": _round_opt(lending_count / total) if total else None,
        },
        "retries": {
            "requests": retry_count,
            "causes": dict(failure_causes.most_common()),
        },
        "handoffs": dict(handoffs.most_common()),
        "single_leg": single_leg_count,
        "engines": sorted(engine_ids),
        "what_if_command": what_if,
    }


def _matches(
    row: Mapping[str, Any],
    *,
    slow_ms: float | None = None,
    failed: bool = False,
    retries: bool = False,
    lending: bool = False,
) -> bool:
    if failed and row.get("terminal") == "completed":
        return False
    if retries and not _has_retry(row):
        return False
    if lending and not _is_lending(row):
        return False
    if slow_ms is not None:
        ttft = row.get("ttft_s")
        duration = row.get("duration_s")
        ttft_ms = (
            float(ttft) * 1000
            if isinstance(ttft, int | float) and not isinstance(ttft, bool)
            else -1.0
        )
        dur_ms = (
            float(duration) * 1000
            if isinstance(duration, int | float) and not isinstance(duration, bool)
            else -1.0
        )
        if max(ttft_ms, dur_ms) < slow_ms:
            return False
    return True


def _fmt_ms(value: Any) -> str:
    if not isinstance(value, int | float) or isinstance(value, bool):
        return "-"
    return f"{float(value) * 1000:.0f}ms" if value < 1 else f"{float(value):.2f}s"


def _fmt_pct(value: Any) -> str:
    if not isinstance(value, int | float) or isinstance(value, bool):
        return "-"
    return f"{float(value) * 100:.1f}%"


def render_summary(data: Mapping[str, Any], *, file: TextIO | None = None) -> None:
    """Print the journal summary as Rich tables on a terminal or plain text on a pipe."""
    console = interactive_console(file=file)
    if console is not None:
        _render_summary_rich(console, data)
        return
    slo = data["slo"]
    cache = data["prefix_cache"]
    lending = data["lending"]
    retries = data["retries"]
    lines = [
        f"narwhal journal summary  {data['journal']}",
        f"Requests: {data['requests']}   Events: {data['events']}   "
        f"Malformed lines: {data['malformed_lines']}",
        f"Outcomes: {json.dumps(data['outcomes'])}",
        f"SLO (ttft<={slo['ttft_s']}s tpot<={slo['tpot_s']}s): "
        f"{_fmt_pct(slo['overall_attainment'])} overall, "
        f"{_fmt_pct(slo['completed_attainment'])} completed ({slo['met']} met)",
        f"TTFT: p50={_fmt_ms(data['ttft_s']['p50'])} p95={_fmt_ms(data['ttft_s']['p95'])} "
        f"p99={_fmt_ms(data['ttft_s']['p99'])}",
        f"TPOT: p50={_fmt_ms(data['tpot_s']['p50'])} p95={_fmt_ms(data['tpot_s']['p95'])} "
        f"p99={_fmt_ms(data['tpot_s']['p99'])}",
        f"Prefix cache: {cache['hit_requests']} hits ({_fmt_pct(cache['hit_rate'])}), "
        f"token share {_fmt_pct(cache['token_hit_rate'])}",
        f"Decode lending: {lending['requests']} ({_fmt_pct(lending['rate'])})",
        f"Retries: {retries['requests']}   Single-leg: {data['single_leg']}",
    ]
    if retries["causes"]:
        redactor = Redactor()
        clean_causes = {redactor.text(str(k)): v for k, v in retries["causes"].items()}
        lines.append(f"Failure causes: {json.dumps(clean_causes)}")
    if data["handoffs"]:
        lines.append("Handoffs:")
        lines.extend(f"  {edge}: {count}" for edge, count in data["handoffs"].items())
    lines.append(f"Replay: {data['what_if_command']}")
    text = Redactor().text("\n".join(lines) + "\n")
    if file is not None:
        file.write(text)
    else:
        print(text, end="")


def _render_summary_rich(console: Any, data: Mapping[str, Any]) -> None:
    muted = bool(console.no_color)
    slo = data["slo"]
    cache = data["prefix_cache"]
    lending = data["lending"]
    retries = data["retries"]
    header = Text.assemble(
        (str(data["journal"]), "" if muted else "bold blue"),
        f"\nrequests {data['requests']}   events {data['events']}   "
        f"malformed {data['malformed_lines']}   "
        f"SLO {_fmt_pct(slo['overall_attainment'])} overall / "
        f"{_fmt_pct(slo['completed_attainment'])} completed",
    )
    console.print(Panel(header, title="narwhal journal summary", border_style="blue"))

    stats = Table(box=box.SIMPLE_HEAD, pad_edge=False)
    stats.add_column("Metric", no_wrap=True)
    stats.add_column("p50", justify="right", no_wrap=True)
    stats.add_column("p95", justify="right", no_wrap=True)
    stats.add_column("p99", justify="right", no_wrap=True)
    for label, key in (
        ("TTFT", "ttft_s"),
        ("TPOT", "tpot_s"),
        ("Duration", "duration_s"),
    ):
        stats.add_row(
            label,
            _fmt_ms(data[key]["p50"]),
            _fmt_ms(data[key]["p95"]),
            _fmt_ms(data[key]["p99"]),
        )
    console.print(stats)

    detail = Table(box=box.SIMPLE_HEAD, pad_edge=False)
    detail.add_column("Section", no_wrap=True)
    detail.add_column("Summary", overflow="fold")
    detail.add_row("Outcomes", ", ".join(f"{k}={v}" for k, v in data["outcomes"].items()) or "-")
    detail.add_row(
        "Prefix cache",
        f"{cache['hit_requests']} hits ({_fmt_pct(cache['hit_rate'])})  "
        f"tokens {_fmt_pct(cache['token_hit_rate'])}",
    )
    detail.add_row("Decode lending", f"{lending['requests']} ({_fmt_pct(lending['rate'])})")
    detail.add_row("Retries", f"{retries['requests']}   single-leg {data['single_leg']}")
    if retries["causes"]:
        redactor = Redactor()
        detail.add_row(
            "Failure causes",
            ", ".join(f"{redactor.text(str(k))}={v}" for k, v in retries["causes"].items()),
        )
    if data["handoffs"]:
        detail.add_row(
            "Handoffs",
            ", ".join(f"{edge}: {count}" for edge, count in data["handoffs"].items()),
        )
    detail.add_row("Replay", str(data["what_if_command"]))
    console.print(detail)


def _format_tail_row(row: Mapping[str, Any], *, no_color: bool) -> Text:
    redactor = Redactor()
    terminal = redactor.text(str(row.get("terminal") or "unknown"))
    color = "green" if terminal == "completed" else "red"
    prefill = redactor.text(str(row.get("prefill_iid") or "-"))
    decode = redactor.text(str(row.get("decode_iid") or "-"))
    flags = []
    if _is_lending(row):
        flags.append("lent")
    if _has_retry(row):
        flags.append(f"att={row.get('attempts', 1)}")
    cached = _placed_cached_tokens(row)
    if cached > 0:
        flags.append(f"cache={cached}")
    extra = f"  {' '.join(flags)}" if flags else ""
    badge = chip(terminal, color, no_color=no_color)
    return Text.assemble(
        badge,
        " ",
        (redactor.text(str(row.get("rid") or "-"))[:8], "" if no_color else "dim"),
        f"  in={row.get('input_len', 0)} out={row.get('output_len', '-')}",
        f"  ttft={_fmt_ms(row.get('ttft_s'))} tpot={_fmt_ms(row.get('tpot_s'))}",
        f"  {prefill}->{decode}",
        extra,
    )


def _print_tail_row(row: Mapping[str, Any], console: Any) -> None:
    if console is not None:
        console.print(_format_tail_row(row, no_color=bool(console.no_color)))
        return
    print(_format_tail_row(row, no_color=True).plain)


def tail_journal(
    path: Path,
    *,
    limit: int = DEFAULT_TAIL,
    follow: bool = False,
    slow_ms: float | None = None,
    failed: bool = False,
    retries: bool = False,
    lending: bool = False,
    sleep: Callable[[float], None] = time.sleep,
    max_polls: int | None = None,
    on_row: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Read or follow matching request rows and return them with the malformed-line count."""
    rows, _, malformed = _parse_rows(journal_files(path))
    matched = [
        row
        for row in rows
        if _matches(row, slow_ms=slow_ms, failed=failed, retries=retries, lending=lending)
    ]
    shown = matched[-limit:]
    if on_row is not None:
        for row in shown:
            on_row(row)
    if not follow:
        return shown, malformed
    try:
        stat = path.stat()
        inode, offset = stat.st_ino, stat.st_size
    except OSError:
        inode, offset = -1, 0
    polls = 0
    while max_polls is None or polls < max_polls:
        sleep(FOLLOW_POLL_S)
        polls += 1
        try:
            current = path.stat()
        except OSError:
            continue
        if current.st_ino != inode or current.st_size < offset:
            inode, offset = current.st_ino, 0
        if current.st_size <= offset:
            continue
        with path.open("rb") as stream:
            stream.seek(offset)
            raw_bytes = stream.read()
        cut = raw_bytes.rfind(b"\n")
        if cut < 0:
            continue
        offset += cut + 1
        chunk = raw_bytes[: cut + 1].decode("utf-8", errors="replace")
        for raw in chunk.splitlines():
            line = raw.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                malformed += 1
                continue
            if not isinstance(row, dict) or "terminal" not in row:
                continue
            if _matches(row, slow_ms=slow_ms, failed=failed, retries=retries, lending=lending):
                shown.append(row)
                if on_row is not None:
                    on_row(row)
    return shown, malformed


def _remote_local_run(run_dir: Path | None) -> tuple[str, str] | None:
    """Split `run_dir` into `(host, run)` when it names a remote `HOST:DIR` fleet."""
    if run_dir is None or run_dir.exists():
        return None
    import re

    from ..fleet import remote as remote_mod

    matched = re.fullmatch(r"([^\s:/]+):(.+)", str(run_dir))
    if not matched or matched[2].startswith("//"):
        return None
    if not remote_mod.DESTINATION.fullmatch(matched[1]):
        return None
    return matched[1], matched[2]


def _run_remote_journal(args: argparse.Namespace, host: str, remote_dir: str) -> int:
    """Execute `narwhal journal {summary,tail}` on `host` over non-interactive SSH."""
    from ..fleet import remote

    context = f"journal {args.action}"
    if args.action == "summary":
        tail = [
            "journal",
            "summary",
            "--ttft-s",
            str(args.ttft_s),
            "--tpot-s",
            str(args.tpot_s),
            *(["--strict"] if args.strict else []),
        ]
    else:
        if args.follow:
            raise ValueError(
                "journal tail --follow applies to local journal files; "
                f"{host}:{remote_dir} is remote"
            )
        tail = [
            "journal",
            "tail",
            "--tail",
            str(args.tail),
            *(["--slow-ms", str(args.slow_ms)] if args.slow_ms is not None else []),
            *(["--failed"] if args.failed else []),
            *(["--retries"] if args.retries else []),
            *(["--lending"] if args.lending else []),
            *(["--strict"] if args.strict else []),
        ]
    code, doc, stderr = remote.run_remote_narwhal(host, remote_dir, tail)
    if doc is None:
        raise remote.RemoteFleetError(stderr or f"remote {context} exited {code}")
    remote_status = str(doc.get("status") or "error")
    errors = doc.get("errors") or []
    first_msg = (
        str(errors[0].get("message") or remote_status)
        if errors and isinstance(errors[0], Mapping)
        else (stderr or remote_status)
    )
    first_code = (
        str(errors[0].get("code") or "") if errors and isinstance(errors[0], Mapping) else ""
    )
    if remote_status == "invalid_input" or code == 2:
        if first_code == "input_missing" or "not found" in first_msg.lower():
            raise FileNotFoundError(first_msg)
        raise ValueError(first_msg)
    data = doc.get("data")
    if not isinstance(data, Mapping):
        raise remote.RemoteFleetError(first_msg)
    results.set_data(data)
    if args.action == "summary":
        if not results.json_mode():
            render_summary(data)
    else:
        console = None if results.json_mode() else render_console()
        if not results.json_mode():
            for row in data.get("rows") or []:
                if isinstance(row, Mapping):
                    _print_tail_row(row, console)
    if remote_status == "failed_gate" or code == 1:
        results.record_error("malformed_journal", first_msg)
        results.set_status("failed_gate")
        return 1
    results.set_status("success")
    return 0


def run(args: argparse.Namespace) -> int:
    """Run `narwhal journal` and return its exit status."""
    results.set_operation(f"journal {args.action}")
    context = f"journal {args.action}"
    try:
        if args.action == "tail" and args.follow and results.json_mode():
            raise ValueError("--follow streams continuously; run it without --format json")
        if remote_loc := _remote_local_run(args.run):
            return _run_remote_journal(args, *remote_loc)
        path = resolve_journal(args.journal, args.run)
        if args.action == "summary":
            data = summarize(path, ttft_s=args.ttft_s, tpot_s=args.tpot_s)
            results.set_data(data)
            malformed = int(data["malformed_lines"])
            if malformed:
                print(
                    f"narwhal: {context}: skipped {malformed} malformed line(s)",
                    file=sys.stderr,
                )
            if not results.json_mode():
                render_summary(data)
            if args.strict and malformed:
                results.record_error(
                    "malformed_journal", f"journal contains {malformed} malformed line(s)"
                )
                results.set_status("failed_gate")
                return 1
            results.set_status("success")
            return 0
        console = None if results.json_mode() else render_console()
        emitter = None if results.json_mode() else (lambda row: _print_tail_row(row, console))
        rows, malformed = tail_journal(
            path,
            limit=args.tail,
            follow=args.follow,
            slow_ms=args.slow_ms,
            failed=args.failed,
            retries=args.retries,
            lending=args.lending,
            on_row=emitter,
        )
        results.set_data(
            {"journal": str(path.resolve()), "rows": rows, "malformed_lines": malformed}
        )
        if malformed:
            print(
                f"narwhal: {context}: skipped {malformed} malformed line(s)",
                file=sys.stderr,
            )
        if args.strict and malformed:
            results.record_error(
                "malformed_journal", f"journal contains {malformed} malformed line(s)"
            )
            results.set_status("failed_gate")
            return 1
        results.set_status("success")
        return 0
    except KeyboardInterrupt:
        if results.json_mode():
            raise
        return 130
    except (ValueError, FileNotFoundError) as error:
        if results.json_mode():
            raise
        return failure("narwhal", context, error, 2)
    except OSError as error:
        if results.json_mode():
            raise
        return failure("narwhal", context, error, 4)
