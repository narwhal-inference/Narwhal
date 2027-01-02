"""Styled `explain`, `logs`, and `journal` tab rows for the terminal app."""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..fleet.names import SavedFleet

if TYPE_CHECKING:
    from ..deployment import logs as deploy_logs

TAIL = 400
LABEL = 30
Row = list[tuple[str, str]]


def _table(title: str, pairs: list[tuple[str, str | None, str]]) -> list[Row]:
    known = [(label, value, token) for label, value, token in pairs if value is not None]
    if not known:
        return []
    return [
        [],
        [(title, "strong")],
        *([(label.ljust(LABEL), "muted"), (value, token)] for label, value, token in known),
    ]


def _change(before: object, after: object, show: Callable[[Any], str]) -> str | None:
    if before is None:
        return None
    return show(before) if after in (None, before) else f"{show(before)}, {show(after)} after"


def _progress(seen: object, needed: object, show: Callable[[Any], str]) -> str | None:
    if seen is None:
        return None
    return show(seen) if needed is None else f"{show(seen)} of {show(needed)} needed"


def explain(state: Mapping[str, Any], target: str) -> list[Row]:
    """Styled rows summarizing split scoring, demand evidence, and safety guards."""
    from ..fleet import explain as fleet_explain

    document = fleet_explain.build_explanation(state, router="", target=target)
    scoring, evidence, guards = document["scoring"], document["evidence"], document["guards"]
    split, floors = document["split"], document["floors"]
    seconds, percent = fleet_explain._fmt_s, fleet_explain._fmt_pct
    count, guard = fleet_explain._fmt_count_value, fleet_explain._fmt_guard
    fewest = [floors["min_prefill"], floors["min_decode"]]
    rows = _table(
        "split",
        [
            ("now", f"{split['prefill']} prefill, {split['decode']} decode", ""),
            (
                "fewest allowed",
                None
                if None in fewest
                else f"{count(fewest[0])} prefill, {count(fewest[1])} decode",
                "",
            ),
        ],
    )[1:]
    if scoring is None:
        return [*rows, [], [("the controller has made no decision yet", "muted")]]
    moved = scoring["candidate_split"] not in (None, scoring["current_split"])
    checks = [
        ("decode capacity", guards["decode_capacity_safe"]),
        ("role floors", guards["role_floors_safe"]),
        ("source pressure", guards["source_pressure_safe"]),
    ]
    return [
        *rows,
        *_table(
            "last decision",
            [
                ("result", scoring["result"], "ok" if scoring["applied"] else "warn"),
                ("reason", scoring["reason"], ""),
                (
                    "change considered",
                    f"{scoring['current_split']} to {scoring['candidate_split']}"
                    if moved
                    else None,
                    "",
                ),
                (
                    "projected time to first token",
                    _change(
                        scoring["projected_ttft_s"], scoring["candidate_projected_ttft_s"], seconds
                    ),
                    "",
                ),
                (
                    "decode capacity in use",
                    _change(
                        scoring["current_decode_ratio"], scoring["candidate_decode_ratio"], percent
                    ),
                    "",
                ),
            ],
        ),
        *_table(
            "evidence",
            [
                (
                    "requests seen",
                    _progress(
                        evidence["evidence_arrivals"], evidence["evidence_required_arrivals"], count
                    ),
                    "",
                ),
                (
                    "time observed",
                    _progress(
                        evidence["evidence_span_s"], evidence["evidence_required_span_s"], seconds
                    ),
                    "",
                ),
            ],
        ),
        *_table(
            "safety checks",
            [
                (label, None if safe is None else guard(safe), "ok" if safe else "bad")
                for label, safe in checks
            ],
        ),
    ]


def _belongs(line: deploy_logs.LogLine, engine: str) -> bool:
    number = re.search(r"\d+$", engine)
    names = {engine.lower()} | ({f"engine-{number[0]}"} if number else set())
    return line.role.lower() in names or Path(line.source).stem.lower() in names


def _level(text: str) -> str:
    if re.search(r"\b(ERROR|CRITICAL|FATAL|Traceback)\b", text):
        return "bad"
    return "warn" if re.search(r"\bWARN(ING)?\b", text) else ""


def logs(root: Path, engine: str) -> list[Row]:
    """Redacted log rows for a local fleet or a single selected engine."""
    from ..deployment import logs as deploy_logs

    redactor = deploy_logs.build_redactor(os.environ, extra_secrets=deploy_logs.local_secrets(root))
    lines = deploy_logs.read_local_logs(root, redactor, targets=("all",), tail=TAIL)
    chosen = [line for line in lines if not engine or _belongs(line, engine)]
    if not chosen:
        return [[(f"no log lines for {engine}" if engine else "no log lines yet", "muted")]]
    return [
        [
            (f"{line.timestamp} " if line.timestamp else "", "muted"),
            (f"{redactor.text(line.source)} ", _role_token(line.role)),
            (redactor.text(line.text), _level(line.text)),
        ]
        for line in chosen[-TAIL:]
    ]


def _role_token(role: str) -> str:
    return "info" if role.startswith("router") else "strong"


def journal(root: Path, engine: str) -> list[Row]:
    """Formatted request journal rows for a local fleet or a selected engine."""
    from ..observability import journal_cli

    try:
        path = journal_cli.resolve_journal(None, root)
        found, _ = journal_cli.tail_journal(path, limit=TAIL, follow=False)
    except (OSError, ValueError):
        return [[("this fleet has no request journal", "muted")]]
    rows = [
        row
        for row in found
        if not engine or engine in (row.get("prefill_iid"), row.get("decode_iid"))
    ]
    if not rows:
        return [[("no requests yet", "muted")]]
    shown: list[Row] = [
        [
            (
                f"{'request':10}{'result':14}{'prefill':9}{'decode':9}"
                f"{'input':>8}{'output':>8}{'TTFT':>11}{'TPOT':>11}",
                "strong",
            )
        ]
    ]
    for row in rows:
        ended = str(row.get("terminal") or "unknown")
        milliseconds = journal_cli._fmt_ms
        shown.append(
            [
                (f"{str(row.get('rid') or '-')[:8]:10}", "muted"),
                (f"{ended[:13]:14}", "ok" if ended == "completed" else "bad"),
                (f"{str(row.get('prefill_iid') or '-')[:8]:9}", "prefill"),
                (f"{str(row.get('decode_iid') or '-')[:8]:9}", "decode"),
                (f"{row.get('input_len', 0)!s:>8}{row.get('output_len', '-')!s:>8}", ""),
                (f"{milliseconds(row.get('ttft_s')):>11}", ""),
                (f"{milliseconds(row.get('tpot_s')):>11}", ""),
            ]
        )
    return shown


def elsewhere(view: str, name: str, saved: SavedFleet) -> str:
    """Guidance line explaining how to read logs or journals of a remote fleet."""
    if saved.host:
        return f"the {view} of this fleet is on {saved.host}; open narwhal there to read it"
    if view == "logs":
        return f"to read the logs of this fleet, run narwhal deploy logs --fleet {name}"
    return "the request journal is on the router's host"


FILES: dict[str, Callable[[Path, str], list[Row]]] = {"logs": logs, "journal": journal}
