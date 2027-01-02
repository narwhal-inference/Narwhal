"""Frameless blast-radius previews and interactive confirmation prompts."""

from __future__ import annotations

import argparse
import io
import sys
import termios
from collections.abc import Sequence
from typing import TextIO

from rich.console import Console
from rich.text import Text

from .. import command_results as results
from ..redaction import Redactor
from .console import NO_COLOR_THEME, NarwhalTheme, active_theme, color_mode, render_console
from .keys import RESIZE_KEY, KeyReader, PosixKeyReader, RawTerminal, paste_text


def add_yes_argument(parser: argparse.ArgumentParser) -> None:
    """Add `--yes` and `-y` to bypass interactive confirmation prompts."""
    parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="skip interactive confirmation prompts for traffic-impacting actions",
    )


def _is_tty(stream: object) -> bool:
    """Return True when `stream` reports an interactive terminal."""
    checker = getattr(stream, "isatty", None)
    return bool(callable(checker) and checker())


def _supports_cbreak(stream: TextIO) -> bool:
    """Return True when `stream` exposes a POSIX file descriptor with `termios` attributes."""
    if not _is_tty(stream) or not hasattr(stream, "fileno"):
        return False
    try:
        fd = stream.fileno()
        termios.tcgetattr(fd)
    except (OSError, ValueError, io.UnsupportedOperation, termios.error):
        return False
    return True


def _resolve_theme(console: Console) -> NarwhalTheme:
    """Return the active `NarwhalTheme` honoring `console.no_color`."""
    if console.no_color:
        return NO_COLOR_THEME
    if not console.is_terminal and color_mode() != "always":
        return NO_COLOR_THEME
    return active_theme()


def _render_preview(
    console: Console,
    theme: NarwhalTheme,
    *,
    command: str,
    action: str,
    target_summary: str,
    impact: str,
    details: Sequence[str],
) -> None:
    """Print the frameless left-gutter blast-radius preview and `[y/N]` prompt."""
    ascii_only = bool(console.options.ascii_only)
    arrow = ">" if ascii_only else "▸"
    bar = "|" if ascii_only else "│"
    muted = theme.no_color

    gutter_st = "" if muted else theme.rule
    warn_st = "" if muted else theme.warn
    bad_st = "" if muted else theme.bad
    strong_st = "" if muted else theme.strong
    label_st = "" if muted else theme.muted
    info_st = "" if muted else theme.info

    headline = f"{command} {action}".strip() if action else command.strip()
    console.print(
        Text.assemble(
            (f"  {arrow} ", warn_st),
            (headline, strong_st),
        ),
        soft_wrap=True,
    )
    console.print(
        Text.assemble(
            (f"  {bar} ", gutter_st),
            ("Target: ", label_st),
            (target_summary, info_st),
        ),
        soft_wrap=True,
    )
    console.print(
        Text.assemble(
            (f"  {bar} ", gutter_st),
            ("Impact: ", warn_st),
            (impact, bad_st),
        ),
        soft_wrap=True,
    )
    for item in details:
        console.print(
            Text.assemble(
                (f"  {bar} ", gutter_st),
                ("Detail: ", label_st),
                (item, ""),
            ),
            soft_wrap=True,
        )
    console.print(
        Text.assemble(
            (f"  {bar} ", gutter_st),
            ("Proceed? ", strong_st),
            ("[y/N] ", warn_st),
        ),
        end="",
        soft_wrap=True,
    )
    console.file.flush()


def _read_key_decision(reader: KeyReader, out_stream: TextIO) -> bool:
    """Read a `[y/N]` answer from `reader` and return True only on explicit `y` or `yes`."""
    while True:
        if getattr(reader, "eof", False):
            out_stream.write("\n")
            out_stream.flush()
            return False
        try:
            key = reader.read_key(timeout_s=0.25)
        except KeyboardInterrupt:
            out_stream.write("\n")
            out_stream.flush()
            return False
        if getattr(reader, "eof", False):
            out_stream.write("\n")
            out_stream.flush()
            return False
        if key is None or key == RESIZE_KEY:
            continue
        pasted = paste_text(key)
        if pasted is not None:
            answer = pasted.strip().lower()
            accepted = answer in ("y", "yes")
            out_stream.write(("yes\n" if answer == "yes" else "y\n") if accepted else "\n")
            out_stream.flush()
            return accepted
        if key in ("y", "Y"):
            out_stream.write(f"{key}\n")
            out_stream.flush()
            return True
        out_stream.write("\n")
        out_stream.flush()
        return False


def _read_line_decision(in_stream: TextIO) -> bool:
    """Read one line from `in_stream` and return True when the trimmed answer is `y` or `yes`."""
    try:
        line = in_stream.readline()
    except KeyboardInterrupt:
        return False
    if not line:
        return False
    return line.strip().lower() in ("y", "yes")


def confirm_blast_radius(
    *,
    command: str,
    action: str,
    target_summary: str,
    impact: str,
    details: Sequence[str] = (),
    assume_yes: bool = False,
    require_yes_on_non_tty: bool = False,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    keys: KeyReader | None = None,
) -> bool:
    """Preview an action's blast radius on interactive terminals and return True when confirmed."""
    if assume_yes or results.json_mode():
        return True

    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if stdout is None else stdout
    interactive = keys is not None or (_is_tty(in_stream) and _is_tty(out_stream))
    redactor = Redactor()
    safe_command = redactor.text(command)
    safe_action = redactor.text(action)

    if not interactive:
        if require_yes_on_non_tty:
            label = f"{safe_command}: {safe_action}" if safe_action else safe_command
            print(
                f"{label}: interactive confirmation required; "
                "pass --yes to confirm non-interactively",
                file=sys.stderr,
            )
            return False
        return True

    safe_target = redactor.text(target_summary)
    safe_impact = redactor.text(impact)
    safe_details = [redactor.text(item) for item in details if str(item).strip()]

    console = render_console(file=out_stream)
    theme = _resolve_theme(console)
    _render_preview(
        console,
        theme,
        command=safe_command,
        action=safe_action,
        target_summary=safe_target,
        impact=safe_impact,
        details=safe_details,
    )

    if keys is not None:
        confirmed = _read_key_decision(keys, out_stream)
    elif _supports_cbreak(in_stream):
        with RawTerminal(in_stream):
            confirmed = _read_key_decision(PosixKeyReader(in_stream), out_stream)
    else:
        confirmed = _read_line_decision(in_stream)

    if not confirmed:
        muted = theme.no_color
        console.print(Text("Cancelled.", style="" if muted else theme.muted))
        return False
    return True


def prompt_confirmation(
    *,
    command: str,
    action: str,
    target_summary: str,
    impact: str,
    details: Sequence[str] = (),
    assume_yes: bool = False,
    json_error: str = "confirmation with --format json requires --yes",
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    keys: KeyReader | None = None,
) -> bool:
    """Render a blast-radius preview and prompt `[y/N]` unless `assume_yes` is True."""
    if assume_yes:
        return True
    if results.json_mode():
        raise ValueError(json_error)
    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if stdout is None else stdout
    redactor = Redactor()
    console = render_console(file=out_stream)
    theme = _resolve_theme(console)
    _render_preview(
        console,
        theme,
        command=redactor.text(command),
        action=redactor.text(action),
        target_summary=redactor.text(target_summary),
        impact=redactor.text(impact),
        details=[redactor.text(item) for item in details if str(item).strip()],
    )
    if keys is not None:
        accepted = _read_key_decision(keys, out_stream)
    elif _supports_cbreak(in_stream) and _is_tty(out_stream):
        with RawTerminal(in_stream):
            accepted = _read_key_decision(PosixKeyReader(in_stream), out_stream)
    else:
        accepted = _read_line_decision(in_stream)
    if not accepted:
        muted = theme.no_color
        console.print(Text("Cancelled.", style="" if muted else theme.muted))
        return False
    return True
