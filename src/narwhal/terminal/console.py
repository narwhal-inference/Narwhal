"""Shared Rich console builders, color mode state, and status badge helpers."""

from __future__ import annotations

import os
import sys
from contextvars import ContextVar, Token
from typing import Literal, TextIO

from rich.console import Console

COLOR_CHOICES: tuple[str, ...] = ("auto", "always", "never")
ColorMode = Literal["auto", "always", "never"]

_color_mode: ContextVar[ColorMode] = ContextVar("narwhal_color_mode", default="auto")


def color_mode() -> ColorMode:
    """Return the active terminal color mode for the current command."""
    return _color_mode.get()


def set_color_mode(mode: ColorMode) -> Token[ColorMode]:
    """Set the active terminal color mode and return the reset token."""
    return _color_mode.set(mode)


def reset_color_mode(token: Token[ColorMode]) -> None:
    """Restore the previous terminal color mode from a context token."""
    _color_mode.reset(token)


def no_color_active(mode: ColorMode | None = None) -> bool:
    """Return True when the active color mode or `NO_COLOR` disables ANSI color output."""
    effective = _color_mode.get() if mode is None else mode
    if effective == "never":
        return True
    if effective == "always":
        return False
    return bool(os.environ.get("NO_COLOR"))


def interactive_console(*, json: bool = False, file: TextIO | None = None) -> Console | None:
    """Create an interactive Rich console, or return None for JSON, pipes, or `--color never`."""
    if json:
        return None
    mode = _color_mode.get()
    if mode == "never":
        return None
    stream = sys.stdout if file is None else file
    if mode == "always":
        return Console(
            file=stream,
            highlight=False,
            markup=False,
            force_terminal=True,
            no_color=False,
            color_system="standard",
        )
    muted = no_color_active(mode)
    console = Console(
        file=stream,
        highlight=False,
        markup=False,
        no_color=muted,
        color_system=None if muted else "auto",
    )
    return console if console.is_interactive else None


def render_console(*, file: TextIO | None = None, width: int | None = None) -> Console:
    """Create a Rich console for text output that honors `--color` and `NO_COLOR`."""
    stream = sys.stdout if file is None else file
    mode = _color_mode.get()
    if no_color_active(mode):
        return Console(
            file=stream,
            width=width,
            highlight=False,
            markup=False,
            no_color=True,
            color_system=None,
            force_terminal=False,
        )
    if mode == "always":
        return Console(
            file=stream,
            width=width,
            highlight=False,
            markup=False,
            no_color=False,
            force_terminal=True,
            color_system="standard",
        )
    return Console(
        file=stream,
        width=width,
        highlight=False,
        markup=False,
        color_system="auto",
    )


def chip(label: str, color: str, *, no_color: bool = False) -> tuple[str, str]:
    """Format a styled `(text, style)` pair for a compact status badge."""
    if no_color:
        return (f"[{label}]", "")
    return (f" {label} ", f"bold black on {color}")
