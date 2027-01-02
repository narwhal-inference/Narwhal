"""Styled `explain`, `details`, `logs`, and `journal` tab rows for the terminal app."""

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
    before, after = scoring["current_split"], scoring["candidate_split"]
    moved = None not in (before, after) and before != after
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
                    f"{before} to {after}" if moved else None,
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


def details(state: Mapping[str, Any], target: str, address: str, selection: str) -> list[Row]:
    """Styled detail rows for a selected engine or router from the latest router state."""
    from ..dev import watch

    pools = state.get("pools") or {}
    roles = {
        str(iid): str(role)
        for role, members in (pools.items() if isinstance(pools, Mapping) else ())
        for iid in (members or ())
    }
    raw_res = state.get("resident")
    resident: Mapping[str, Any] = raw_res if isinstance(raw_res, Mapping) else {}
    raw_load_map = state.get("load")
    load_map: Mapping[str, Any] = raw_load_map if isinstance(raw_load_map, Mapping) else {}
    raw_residency = state.get("residency")
    residency: Mapping[str, Any] = raw_residency if isinstance(raw_residency, Mapping) else {}
    ejected = {str(x) for x in (state.get("ejected") or ())}
    draining = {str(x) for x in (state.get("draining") or ())}
    quarantined = {str(x) for x in (state.get("quarantined") or ())}
    cordoned = {entry["iid"]: entry for entry in watch._extract_cordoned(state)}
    raw_ha = state.get("ha")
    ha: Mapping[str, Any] | None = raw_ha if isinstance(raw_ha, Mapping) else None

    if selection in ("router", "standby-router"):
        lease_role = (
            str(ha.get("role") or "primary")
            if selection == "router" and ha is not None
            else ("standby" if selection == "standby-router" else "primary")
        )
        epoch = str(ha["epoch"]) if ha is not None and ha.get("epoch") is not None else None
        live_count = len((set(roles) | set(resident)) - ejected - draining - quarantined)
        raw_slo = state.get("slo")
        slo: Mapping[str, Any] = raw_slo if isinstance(raw_slo, Mapping) else {}
        ttft_slo = f"{slo['ttft_s']}s" if slo.get("ttft_s") else None
        tpot_slo = f"{slo['tpot_s']}s" if slo.get("tpot_s") else None
        raw_ctrl = state.get("control")
        control: Mapping[str, Any] | None = raw_ctrl if isinstance(raw_ctrl, Mapping) else None
        last_dec = (
            watch.decision_text(control.get("last_decision"))
            if control is not None and isinstance(control.get("last_decision"), Mapping)
            else None
        )
        return _table(
            f"router ({selection})",
            [
                ("role", lease_role, "info"),
                ("address", address if selection == "router" else "standby peer", ""),
                ("target", target, ""),
                ("lease epoch", epoch, ""),
                ("live engines", str(live_count), "ok" if live_count else "bad"),
                ("draining engines", str(len(draining)), "warn" if draining else ""),
                (
                    "ejected or quarantined",
                    str(len(ejected | quarantined)),
                    "bad" if (ejected | quarantined) else "",
                ),
                ("cordoned engines", str(len(cordoned)), "info" if cordoned else ""),
                ("TTFT SLO", ttft_slo, ""),
                ("TPOT SLO", tpot_slo, ""),
                ("last controller decision", last_dec, ""),
            ],
        )[1:]

    chosen = selection or next(iter(roles), "")
    if not chosen:
        return [[("select an engine or router to inspect its details", "muted")]]
    if chosen in cordoned and chosen not in roles and chosen not in resident:
        entry = cordoned[chosen]
        warm = "yes" if entry.get("warm_standby", True) else "no"
        mib = f"{entry['gpu_footprint_mib']} MiB" if entry.get("gpu_footprint_mib") else None
        return _table(
            f"engine {chosen}",
            [
                ("role", "standby", "info"),
                ("state", "cordoned", "info"),
                ("warm-standby cache", warm, "ok" if warm == "yes" else "muted"),
                ("node", entry.get("node") or None, ""),
                ("warm-standby path", entry.get("warm_standby_path") or None, ""),
                ("cordoned at", entry.get("cordoned_at") or None, ""),
                ("GPU footprint", mib, ""),
            ],
        )[1:]
    if chosen not in roles and chosen not in resident:
        return _table(
            f"engine {chosen}",
            [
                ("role", "-", "muted"),
                ("state", "removed from router membership", "warn"),
                ("next step", "press g to join this engine back into placement", "info"),
            ],
        )[1:]
    raw_counts = resident.get(chosen)
    counts: Mapping[str, Any] = raw_counts if isinstance(raw_counts, Mapping) else {}
    prefill_req = int(counts.get("prefill", 0) or 0)
    decode_req = int(counts.get("decode", 0) or 0)
    total_req = sum(int(v or 0) for v in counts.values())
    eng_state = (
        "ejected"
        if chosen in ejected
        else "quarantined"
        if chosen in quarantined
        else "draining"
        if chosen in draining
        else "live"
    )
    tone = {"live": "ok", "draining": "warn"}.get(eng_state, "bad")
    role = roles.get(chosen, "-")
    raw_load = load_map.get(chosen)
    load_str = (
        f"{float(raw_load):.2f}"
        if isinstance(raw_load, int | float) and not isinstance(raw_load, bool)
        else None
    )
    cached = watch._cached_entries(residency.get(chosen))
    return _table(
        f"engine {chosen}",
        [
            ("role", role, role if role in ("prefill", "decode") else ""),
            ("state", eng_state, tone),
            ("placement", "in placement" if eng_state == "live" else "out of placement", tone),
            ("in-flight requests", str(total_req), ""),
            ("prefill requests", str(prefill_req), ""),
            ("decode requests", str(decode_req), ""),
            ("load", load_str, ""),
            ("cached prefix entries", None if cached is None else str(cached), ""),
            ("target", target, ""),
        ],
    )[1:]


def elsewhere(view: str, name: str, saved: SavedFleet) -> str:
    """Guidance line explaining how to read logs or journals of a remote fleet."""
    if saved.host:
        return f"the {view} of this fleet is on {saved.host}; open narwhal there to read it"
    if view == "logs":
        return f"to read the logs of this fleet, run narwhal deploy logs --fleet {name}"
    return "the request journal is on the router's host"


FILES: dict[str, Callable[[Path, str], list[Row]]] = {"logs": logs, "journal": journal}
