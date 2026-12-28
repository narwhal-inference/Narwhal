"""Shared Rich console, color-mode, status-badge, key-reader, and Braille plotting helpers."""

from .braille import BraillePlot, BrailleSeries, ReferenceLine
from .console import (
    COLOR_CHOICES,
    ColorMode,
    chip,
    color_mode,
    interactive_console,
    no_color_active,
    render_console,
    reset_color_mode,
    set_color_mode,
)
from .keys import KeyReader, KeyStream, PosixKeyReader, RawTerminal

__all__ = [
    "COLOR_CHOICES",
    "BraillePlot",
    "BrailleSeries",
    "ColorMode",
    "KeyReader",
    "KeyStream",
    "PosixKeyReader",
    "RawTerminal",
    "ReferenceLine",
    "chip",
    "color_mode",
    "interactive_console",
    "no_color_active",
    "render_console",
    "reset_color_mode",
    "set_color_mode",
]
