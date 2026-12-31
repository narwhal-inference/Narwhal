"""Structured result rows and terminal output for `narwhal deploy` commands."""

from __future__ import annotations

import argparse
import sys
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ... import command_results as results
from ...redaction import Redactor
from ...terminal.console import color_mode
from ...terminal.diagnostics import has_source_diagnostic, render_diagnostic
from ..spec import deploy_init, fleet_spec
from ..spec.inputs import recovery_url
from . import deployment_status, progress, run_record
from .deploy_graph import DEPLOY_GRAPH, TRIAL_STAGE


def access_logs() -> Path:
    """Return a fresh log directory path for commands without a run directory."""
    return Path("runs") / f"access-{uuid.uuid4().hex}"


def invalid(
    action: str,
    problems: Sequence[str],
    *,
    source_path: Path | None = None,
) -> None:
    """Report deploy input errors and set the command status to `invalid_input`."""
    redactor = Redactor()
    sanitized = [redactor.text(problem) for problem in problems]
    for problem in sanitized:
        results.record_error("invalid_input", problem, stage="inputs")
    results.set_status("invalid_input")
    if results.json_mode():
        for problem in sanitized:
            print(f"narwhal: deploy {action}: {problem}", file=sys.stderr)
        return
    joined = "; ".join(sanitized)
    if (
        has_source_diagnostic(
            detail=joined,
            operation=f"deploy {action}",
            source_path=source_path,
        )
        or sys.stderr.isatty()
        or color_mode() == "always"
    ):
        render_diagnostic(
            command="narwhal",
            operation=f"deploy {action}",
            detail=joined,
            problems=sanitized,
            source_path=source_path,
            file=sys.stderr,
        )
        return
    for problem in sanitized:
        print(f"narwhal: deploy {action}: {problem}", file=sys.stderr)


def reuse_row(check: Any) -> tuple[dict[str, Any], str]:
    """Format a result row and status phrase for an evidence reuse check."""
    row = {
        "run_id": check.run_id,
        "reused": check.reusable,
        "mismatches": list(check.mismatches),
        "pending": list(check.pending),
    }
    if check.reusable:
        return row, f"reuses run {check.run_id}'s evidence"
    if check.mismatches:
        return row, f"reuse of run {check.run_id} blocked: {', '.join(check.mismatches)}"
    return row, f"reuses run {check.run_id}'s evidence if {', '.join(check.pending)} match"


def decision_rows(decisions: Any, console: Any = None) -> list[dict[str, Any]]:
    """Print stage plan decisions and return their structured result rows."""
    rows = []
    shown = []
    for decision in decisions:
        row = {"stage": decision.key, "runs": decision.ran, "reasons": list(decision.reasons)}
        if decision.unobserved:
            row["unobserved"] = list(decision.unobserved)
        rows.append(row)
        compared = ""
        if decision.reuse is not None:
            row["reuse"], compared = reuse_row(decision.reuse)
            if decision.reuse.reusable:
                line = f"{decision.key}: {compared}; {'; '.join(decision.reasons)}"
            else:
                line = f"{decision.key}: runs; {'; '.join(decision.reasons)}; {compared}"
        elif decision.ran:
            line = f"{decision.key}: runs; {'; '.join(decision.reasons)}"
        elif decision.unobserved:
            facts = ", ".join(decision.unobserved)
            line = f"{decision.key}: skipped unless run finds a change; {facts} not observed"
        else:
            line = f"{decision.key}: skipped; its recorded result holds"
        shown.append({**row, "line": compared})
        if console is None:
            print(line)
    if console is not None:
        progress.print_plan(console, list(DEPLOY_GRAPH.stages.values()), shown)
    return rows


def stage_rows(
    record: Mapping[str, Any], directory: Path, quiet: bool = False
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Print recorded stage states and return all rows alongside failed or timed-out rows."""
    rows = []
    stopped = []
    for name, entry in record["stages"].items():
        if run_record.departed(entry):
            continue
        row = {
            "stage": name,
            "status": entry["status"],
            "attempt": entry["attempt"],
            "evidence": str(directory / entry["directory"]),
        }
        line = f"{name}: {entry['status']}, attempt {entry['attempt']}, {row['evidence']}"
        if reused := entry.get("reused"):
            row["reused_from"] = reused["run_id"]
            line = (
                f"{name}: {entry['status']}, reused from run {reused['run_id']} "
                f"({reused['run']}), attempt {entry['attempt']}, {row['evidence']}"
            )
        if entry["failure"]:
            row["failure"] = entry["failure"]["message"]
            row["recovery"] = recovery_url(entry["failure"]["recovery"])
            line += f"\n  {row['failure']}\n  Recovery: {row['recovery']}"
        if entry["status"] in (run_record.FAILED, run_record.TIMEOUT):
            stopped.append(row)
        if not quiet:
            print(line)
        rows.append(row)
    return rows, stopped


def slo_row(record: Mapping[str, Any], directory: Path) -> dict[str, Any] | None:
    """Print and return SLO targets from a passed `fleet-limits` stage, if available."""
    targets = deployment_status.slo(record, directory)
    if targets is not None:
        print(f"slo: ttft {targets['ttft_s']}s, tpot {targets['tpot_s']}s, {targets['origin']}")
    return targets


def live_rows(checks: Any, quiet: bool = False) -> list[dict[str, Any]]:
    """Print live check results unless `quiet` is set and return them as result rows."""
    for check in checks:
        if not quiet:
            print(f"{check.key}: {check.state}{': ' + check.detail if check.detail else ''}")
    return [vars(check) for check in checks]


def stopped_stages(stopped: list[dict[str, Any]]) -> None:
    """Record each failed or timed-out stage as a failed gate."""
    for row in stopped:
        results.record_error(
            "failed_gate",
            ": ".join(filter(None, (f"{row['stage']} {row['status']}", row.get("failure")))),
            stage=row["stage"],
            context={"recovery": row["recovery"]} if "recovery" in row else None,
        )
    results.set_status("failed_gate")


def until(args: argparse.Namespace, last_stage: str) -> str:
    """Resolve the final stage to run from `--until`, `--trial`, or `last_stage`."""
    if args.until:
        return str(args.until)
    if args.trial:
        return TRIAL_STAGE
    return last_stage


HEALTHY = ("holds", "restarted and checked", "not recorded")


def degraded(checks: Any, *, unobserved: bool = False) -> bool:
    """Return True when any live check reports a non-healthy state."""
    fine = set(HEALTHY)
    if unobserved:
        fine.add("not observed")
    return any(check.state not in fine for check in checks)


RUNS = Path(".narwhal/runs")


def default_run(args: argparse.Namespace) -> Path:
    """Derive the default run directory path from the fleet file."""
    if args.fleet is None:
        raise ValueError("--run: name the run directory that holds the run record")
    try:
        document = fleet_spec.read_document(args.fleet)
    except FileNotFoundError:
        raise ValueError(
            f"--fleet {args.fleet}: no such file; write it with narwhal deploy init, or name "
            "the fleet file"
        ) from None
    except (OSError, ValueError):
        return RUNS / deploy_init.FLEET_NAME
    if getattr(args, "target", "ssh") == "kubernetes":
        name = (document.get("metadata") or {}).get("namespace")
    else:
        spec = document.get("spec") or {}
        name = ((spec.get("ssh") or {}).get("monitoring") or {}).get("fleetName")
    if isinstance(name, str) and deploy_init.FLEET_LABEL.fullmatch(name):
        return RUNS / name
    return RUNS / deploy_init.FLEET_NAME
