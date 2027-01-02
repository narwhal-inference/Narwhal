"""Categorized Rich help parser and frameless command-reference renderer."""

from __future__ import annotations

import argparse
import io
import re
import sys
from collections.abc import Sequence
from typing import Any, TextIO

from rich.console import Group, RenderableType
from rich.table import Table
from rich.text import Text

from .console import NarwhalTheme, active_theme, osc8_link, render_console

COMMAND_CATEGORIES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "Setup",
        "Validate fleet manifests, check prerequisites, and print shell completions",
        ("config", "doctor", "completion"),
    ),
    (
        "Deploy",
        "Deploy fleets to SSH hosts, Kubernetes, or this workstation",
        ("deploy", "dev"),
    ),
    (
        "Operate",
        "Inspect, drain, readmit, roll, and monitor running fleets",
        ("fleet", "fleets", "observe"),
    ),
    (
        "Measure",
        "Sweep engine profiles, verify cards, run trials, and replay traces",
        ("profile", "card", "trial", "what-if"),
    ),
    (
        "Diagnose",
        "Run preflight gates, summarize request journals, and collect bundles",
        ("check", "journal", "diagnostics"),
    ),
)

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_SENTENCE_SPLIT = re.compile(r"(?<!\bvs\.)(?<!\be\.g\.)(?<!\bi\.e\.)(?<=[.!?])\s+")
_GLOBAL_OPTION_DESTS = frozenset({"help", "version", "format", "color", "theme"})

SUBCOMMAND_GROUPS: dict[str, tuple[tuple[str, tuple[str, ...]], ...]] = {
    "narwhal": tuple((title, cmds) for title, _purpose, cmds in COMMAND_CATEGORIES),
    "narwhal deploy": (
        ("Lifecycle", ("init", "plan", "run", "status", "down", "roll", "logs")),
        (
            "SSH & Fabric",
            (
                "discover",
                "access",
                "transfer-measure",
                "cache-groups",
                "fabric",
                "shell",
                "tunnel",
            ),
        ),
    ),
    "narwhal fleet": (
        ("Inspect & Traffic", ("status", "watch", "console", "explain", "logs", "ask")),
        (
            "Placement & Lifecycle",
            ("drain", "readmit", "join", "remove", "restart", "reset"),
        ),
    ),
}

HELP_EXAMPLES: dict[str, tuple[tuple[str, str], ...]] = {
    "narwhal": (
        ("narwhal dev demo", "Start a local fleet and watch live role switches"),
        (
            "narwhal deploy init --target local",
            "Initialize a local workstation fleet manifest",
        ),
        (
            "narwhal config validate --fleet narwhal-fleet.yaml",
            "Validate a NarwhalFleet manifest offline",
        ),
        ("narwhal fleet status", "Inspect router and engine placement state"),
    ),
    "narwhal config": (
        (
            "narwhal config validate --fleet narwhal-fleet.yaml",
            "Check manifest schema and cross-field rules offline",
        ),
        (
            "narwhal config inspect --fleet fleet.json",
            "Print effective settings, SLO targets, and limits",
        ),
        (
            "narwhal config diff --left fleet-a.yaml --right fleet-b.yaml",
            "Compare two manifests with secrets redacted",
        ),
    ),
    "narwhal doctor": (
        ("narwhal doctor", "Check local workstation prerequisites"),
        (
            "narwhal doctor --target ssh --fleet narwhal-fleet.yaml",
            "Verify SSH manifest inputs and permissions",
        ),
        (
            "narwhal doctor --fix",
            "Repair local secrets permissions and missing dev manifests",
        ),
    ),
    "narwhal completion": (
        ("narwhal completion bash", "Print the bash completion script"),
        ("narwhal completion zsh", "Print the zsh completion script"),
        ("narwhal completion powershell", "Print the PowerShell completion script"),
        ("narwhal completion install", "Install completions for the active shell"),
    ),
    "narwhal deploy": (
        ("narwhal deploy init --target local", "Write a local fleet manifest"),
        ("narwhal deploy plan --fleet narwhal-fleet.yaml", "Preview deployment stages"),
        ("narwhal deploy run --fleet narwhal-fleet.yaml", "Execute deployment stages"),
        ("narwhal deploy status", "Inspect recorded stages and live processes"),
    ),
    "narwhal dev": (
        ("narwhal dev demo", "Run a two-phase traffic demo with live role changes"),
        ("narwhal dev ask 'Explain KV cache handoff.'", "Send a prompt through the local router"),
        ("narwhal dev watch", "Watch live prefill and decode metrics"),
    ),
    "narwhal fleet": (
        ("narwhal fleet status", "Show active router, engines, and placement state"),
        ("narwhal fleet watch", "Stream live fleet roles and request latency"),
        (
            "narwhal fleet console",
            "Open the tabbed Watch, Explain, Logs, Journal, and Ask console",
        ),
        ("narwhal fleet drain engine-1 --wait", "Drain in-flight requests from an engine"),
        ("narwhal fleet explain", "Explain recent placement and controller decisions"),
    ),
    "narwhal observe": (
        (
            "narwhal observe up --router-url http://127.0.0.1:8000",
            "Launch Prometheus and Grafana for a router",
        ),
        ("narwhal observe status", "Inspect Prometheus and Grafana service states"),
        ("narwhal observe down", "Stop and remove the local monitoring stack"),
        (
            "narwhal observe targets --router-url http://127.0.0.1:8000 --output-dir targets",
            "Write Prometheus file-discovery targets",
        ),
    ),
    "narwhal profile": (
        ("narwhal profile sweep --fleet fleet.json", "Measure prefill and decode curves"),
        (
            "narwhal profile copy --fleet fleet.json --from e0 --to e1 --out profiles.json",
            "Copy a measured profile to another engine",
        ),
    ),
    "narwhal card": (
        ("narwhal card list", "List bundled hardware profile cards"),
        ("narwhal card verify --card profile.card.json", "Verify a portable profile card"),
    ),
    "narwhal trial": (
        (
            "narwhal trial prepare --run runs/dev --out runs/trial",
            "Generate a calibrated capacity trial workload",
        ),
        (
            "narwhal trial run --workload runs/trial/workload.json --out runs/trial/results",
            "Run a capacity trial against a router",
        ),
    ),
    "narwhal what-if": (
        (
            "narwhal what-if --trace workload.jsonl",
            "Replay a request trace against bundled profile cards",
        ),
    ),
    "narwhal check": (
        ("narwhal check preflight --fleet fleet.json", "Run preflight readiness gates"),
        (
            "narwhal check calibrate --fleet fleet.json --input-tokens 512,2048 "
            "--observation-timeout-s 30 --out calibration.json",
            "Calibrate first-token margin",
        ),
    ),
    "narwhal journal": (
        ("narwhal journal summary --journal journal.jsonl", "Summarize latency and SLO attainment"),
        ("narwhal journal tail --journal journal.jsonl", "Tail request entries from a journal"),
    ),
    "narwhal diagnostics": (
        (
            "narwhal diagnostics collect --router http://127.0.0.1:8000 --out runs/diag-bundle",
            "Collect a redacted router diagnostic bundle",
        ),
    ),
}


def _clean_summary(raw: str | None) -> str:
    """Extract a clean one-line summary sentence from `raw` help text."""
    compact = " ".join((raw or "").split())
    if not compact:
        return ""
    first = _SENTENCE_SPLIT.split(compact, maxsplit=1)[0].rstrip(".")
    if first and first[0].islower() and not first.startswith(("-", "narwhal", "http")):
        return first[0].upper() + first[1:]
    return first


def _expand_action_help(parser: argparse.ArgumentParser, action: argparse.Action) -> str:
    """Expand `%(default)s`, `%(prog)s`, and `%(choices)s` placeholders in `action.help`."""
    raw = action.help
    if not raw or raw is argparse.SUPPRESS:
        return ""
    params = {
        key: getattr(val, "__name__", val)
        for key, val in vars(action).items()
        if val is not argparse.SUPPRESS
    }
    params["prog"] = parser.prog
    if action.choices is not None:
        params["choices"] = ", ".join(str(choice) for choice in action.choices)
    try:
        expanded = raw % params
    except (KeyError, TypeError, ValueError):
        expanded = raw
    compact = " ".join(expanded.split())
    if compact and compact[0].islower() and not compact.startswith(("-", "narwhal", "http")):
        compact = compact[0].upper() + compact[1:]
    return compact


def _format_metavar(action: argparse.Action) -> str:
    """Format the argument placeholder shown beside an option or positional name."""
    if isinstance(action.metavar, str):
        base = action.metavar
    elif isinstance(action.metavar, tuple):
        return " ".join(str(item) for item in action.metavar)
    elif action.choices is not None:
        choices = [str(choice) for choice in action.choices]
        base = "{" + ",".join(choices) + "}" if len(choices) <= 4 else action.dest.upper()
    else:
        base = action.dest.upper()
    if action.nargs == "?":
        return f"[{base}]"
    if action.nargs == "*":
        return f"[{base} ...]"
    if action.nargs == "+":
        return f"{base} [{base} ...]"
    if isinstance(action.nargs, int) and action.nargs > 1:
        return " ".join([base] * action.nargs)
    return base


def _option_label(action: argparse.Action) -> str:
    """Format the left-column signature for an optional or positional `action`."""
    if not action.option_strings:
        if isinstance(action.metavar, str):
            return action.metavar
        return action.dest
    names = ", ".join(action.option_strings)
    if action.nargs == 0:
        return names
    return f"{names} {_format_metavar(action)}"


def _subcommand_entries(parser: argparse.ArgumentParser) -> list[tuple[str, str]]:
    """Return `(name, summary)` pairs for all subcommands registered on `parser`."""
    entries: list[tuple[str, str]] = []
    seen: set[str] = set()
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        pseudo_help = {
            choice_action.dest: _clean_summary(choice_action.help)
            for choice_action in getattr(action, "_choices_actions", ())
        }
        for name, child in action.choices.items():
            if name in seen:
                continue
            seen.add(name)
            summary = pseudo_help.get(name) or _clean_summary(child.description)
            entries.append((name, summary))
    return entries


def _group_subcommands(
    prog: str, entries: Sequence[tuple[str, str]]
) -> list[tuple[str, list[tuple[str, str]]]]:
    """Organize `entries` into lifecycle categories for `prog` without dropping any item."""
    if not entries:
        return []
    by_name = dict(entries)
    spec = SUBCOMMAND_GROUPS.get(prog)
    if spec is None:
        return [("Commands", list(entries))]
    grouped: list[tuple[str, list[tuple[str, str]]]] = []
    placed: set[str] = set()
    for title, names in spec:
        rows = [(name, by_name[name]) for name in names if name in by_name]
        if rows:
            grouped.append((title, rows))
            placed.update(name for name, _ in rows)
    remaining = [(name, summary) for name, summary in entries if name not in placed]
    if remaining:
        grouped.append(("Other", remaining))
    return grouped


def _usage_text(
    parser: argparse.ArgumentParser,
    sub_names: Sequence[str],
    theme: NarwhalTheme,
) -> Text:
    """Format a compact, themed `usage:` header line for `parser`."""
    raw = _ANSI_RE.sub("", parser.format_usage()).strip()
    body = " ".join(raw.removeprefix("usage:").split())
    if len(sub_names) > 5:
        brace = "{" + ",".join(sub_names) + "}"
        body = re.sub(re.escape(brace) + r"(?:\s*\.\.\.)?", "<command> [args]", body, count=1)
    prog = parser.prog
    rest = body[len(prog) :].strip() if body.startswith(prog) else body
    prog_style = theme.brand if prog == "narwhal" else theme.command
    assembled = Text.assemble(
        ("usage: ", theme.strong),
        (prog, prog_style),
    )
    if rest:
        assembled.append(f" {rest}", style=theme.muted)
    return assembled


def _examples_for(prog: str) -> list[tuple[str, str]]:
    """Look up runnable examples for `prog` or its parent command family."""
    if prog in HELP_EXAMPLES:
        return list(HELP_EXAMPLES[prog])
    parts = prog.split()
    if len(parts) >= 3:
        family = " ".join(parts[:2])
        family_examples = HELP_EXAMPLES.get(family, ())
        matched = [row for row in family_examples if row[0].startswith(prog)]
        return matched or list(family_examples[:2])
    return []


def _render_epilog(
    epilog: str | None,
    theme: NarwhalTheme,
    *,
    wrap_inventory: bool = True,
    col_width: int = 18,
) -> list[RenderableType]:
    """Render `epilog` lines with `osc8_link` URLs and optional two-column inventory folding."""
    if not epilog:
        return []
    blocks: list[RenderableType] = []
    other_lines: list[str] = []

    def _flush_other() -> None:
        """Append accumulated non-URL `epilog` text or inventory rows to `blocks`."""
        trailing = "\n".join(other_lines).strip("\n")
        other_lines.clear()
        if not trailing:
            return
        if wrap_inventory and "Installed commands:\n" in trailing:
            before, after = trailing.split("Installed commands:\n", 1)
            if before.strip():
                blocks.append(Text(before.strip("\n"), style=theme.muted))
            rows = [
                (parts[0], parts[1])
                for raw_row in after.splitlines()
                if len(parts := raw_row.strip().split(maxsplit=1)) == 2
            ]
            if rows:
                inv_width = max(col_width, max(len(name) for name, _ in rows) + 2)
                grid = Table.grid(padding=(0, 2))
                grid.add_column(no_wrap=True, min_width=inv_width + 2)
                grid.add_column(ratio=1, overflow="fold")
                for cmd_name, cmd_desc in rows:
                    grid.add_row(
                        Text(f"  {cmd_name}", style=theme.command),
                        Text(cmd_desc, style=theme.muted),
                    )
                blocks.append(Group(Text("Installed commands:", style=theme.strong), grid))
                return
        blocks.append(Text(trailing, style=theme.muted))

    for line in epilog.splitlines():
        if line.startswith("Documentation: "):
            _flush_other()
            url = line.removeprefix("Documentation: ").strip()
            blocks.append(
                Text.assemble(
                    ("Documentation: ", theme.muted),
                    osc8_link(url, url, theme=theme),
                )
            )
        else:
            other_lines.append(line)
    _flush_other()
    return blocks


def build_help_renderable(
    parser: argparse.ArgumentParser,
    *,
    theme: NarwhalTheme | None = None,
    include_epilog: bool = True,
) -> RenderableType:
    """Build a frameless, categorized Rich help renderable for `parser`."""
    resolved = active_theme() if theme is None else theme
    sub_entries = _subcommand_entries(parser)
    parts: list[RenderableType] = [_usage_text(parser, [name for name, _ in sub_entries], resolved)]

    description = " ".join((parser.description or "").split())
    if description:
        parts.extend([Text(""), Text(description)])

    sub_groups = _group_subcommands(parser.prog, sub_entries)
    positionals: list[tuple[str, str]] = []
    required_opts: list[tuple[str, str]] = []
    command_opts: list[tuple[str, str]] = []
    global_opts: list[tuple[str, str]] = []

    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction) or action.help is argparse.SUPPRESS:
            continue
        label = _option_label(action)
        desc = _expand_action_help(parser, action)
        if not action.option_strings:
            positionals.append((label, desc))
        elif action.dest in _GLOBAL_OPTION_DESTS:
            global_opts.append((label, desc))
        elif action.required:
            required_opts.append((label, desc))
        else:
            command_opts.append((label, desc))

    all_labels = [
        *(name for name, _ in sub_entries),
        *(label for label, _ in positionals),
        *(label for label, _ in required_opts),
        *(label for label, _ in command_opts),
        *(label for label, _ in global_opts),
    ]
    col_width = min(max((len(item) for item in all_labels), default=12) + 2, 34)

    def _section_table(rows: Sequence[tuple[str, str]]) -> Table:
        """Build an aligned two-column frameless grid for commands or options."""
        grid = Table.grid(padding=(0, 2))
        grid.add_column(no_wrap=True, min_width=col_width + 2)
        grid.add_column(ratio=1, overflow="fold")
        for left, right in rows:
            grid.add_row(
                Text(f"  {left}", style=resolved.command),
                Text(right),
            )
        return grid

    for group_title, rows in sub_groups:
        parts.extend([Text(""), Text(group_title, style=resolved.strong), _section_table(rows)])

    for section_title, rows in (
        ("Arguments", positionals),
        ("Required options", required_opts),
        ("Options", command_opts),
        ("Global options", global_opts),
    ):
        if rows:
            parts.extend(
                [Text(""), Text(section_title, style=resolved.strong), _section_table(rows)]
            )

    examples = _examples_for(parser.prog)
    if examples:
        ex_grid = Table.grid(padding=(0, 3))
        ex_grid.add_column(no_wrap=True)
        ex_grid.add_column(ratio=1, overflow="fold")
        for cmd, comment in examples:
            ex_grid.add_row(
                Text(f"  {cmd}", style=resolved.command),
                Text(f"# {comment}", style=resolved.muted),
            )
        parts.extend([Text(""), Text("Examples", style=resolved.strong), ex_grid])

    if include_epilog:
        for block in _render_epilog(parser.epilog, resolved, col_width=col_width):
            parts.extend([Text(""), block])

    return Group(*parts)


def _uses_raw_epilog(parser: argparse.ArgumentParser) -> bool:
    """Return True when `parser.formatter_class` preserves preformatted `epilog` lines."""
    fmt = parser.formatter_class
    return isinstance(fmt, type) and issubclass(fmt, argparse.RawDescriptionHelpFormatter)


def render_parser_help(
    parser: argparse.ArgumentParser,
    *,
    file: TextIO | None = None,
    width: int | None = None,
) -> None:
    """Render categorized Rich `--help` output for `parser` to `file`."""
    stream = sys.stdout if file is None else file
    is_tty = bool(getattr(stream, "isatty", lambda: False)())
    raw_epilog = not is_tty and width is None and _uses_raw_epilog(parser)
    console = render_console(file=stream, width=width)
    resolved = active_theme()
    console.print(build_help_renderable(parser, theme=resolved, include_epilog=not raw_epilog))
    if raw_epilog:
        for block in _render_epilog(parser.epilog, resolved, wrap_inventory=False):
            console.print(Text(""))
            console.print(block, soft_wrap=True)


class NarwhalArgumentParser(argparse.ArgumentParser):
    """ArgumentParser rendering categorized Rich `--help` with standard `format_usage()`."""

    def format_help(self) -> str:
        """Render categorized help text into a string buffer."""
        buffer = io.StringIO()
        render_parser_help(self, file=buffer)
        return buffer.getvalue()

    def print_help(self, file: Any = None) -> None:
        """Print categorized Rich help directly to `file` (default `sys.stdout`)."""
        target = sys.stdout if file is None else file
        if hasattr(target, "isatty") or hasattr(target, "encoding"):
            render_parser_help(self, file=target)
        else:
            target.write(self.format_help())
