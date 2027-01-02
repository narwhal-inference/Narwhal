"""Rich theme palette and logo serialization for the Ink terminal UI."""

from __future__ import annotations

import dataclasses
import itertools
from typing import Any

from rich.color import ColorType
from rich.console import Console
from rich.style import Style

from ..logo import HERO, LARGE, SMALL
from ..terminal.console import NarwhalTheme, active_theme, no_color_active

ATTRIBUTES = (("bold", "bold"), ("dim", "dimColor"), ("underline", "underline"))


def _color(color: Any) -> str:
    if color.type is ColorType.TRUECOLOR:
        return str(color.triplet.hex)
    name = str(color.name)
    return f"{name.removeprefix('bright_')}Bright" if name.startswith("bright_") else name


def token(style: str) -> dict[str, Any]:
    """Ink `<Text>` style properties converted from a Rich style string."""
    parsed = Style.parse(style or "none")
    found: dict[str, Any] = {}
    if parsed.color is not None:
        found["color"] = _color(parsed.color)
    if parsed.bgcolor is not None:
        found["backgroundColor"] = _color(parsed.bgcolor)
    found.update({prop: True for name, prop in ATTRIBUTES if getattr(parsed, name)})
    return found


def _art(rows: tuple[tuple[str, str], ...]) -> list[list[list[str]]]:
    return [
        [
            ["".join(glyph for glyph, _ in run), {"t": "logo_tusk", "b": "logo_body"}.get(part, "")]
            for part, run in itertools.groupby(zip(glyphs, parts, strict=True), lambda c: c[1])
        ]
        for glyphs, parts in rows
    ]


def describe(
    theme: NarwhalTheme | None = None, *, ascii_only: bool | None = None
) -> dict[str, Any]:
    """Theme tokens, logo art, and color/ASCII flags sent in the `hello` message."""
    palette = active_theme() if theme is None else theme
    muted = palette.no_color or (theme is None and no_color_active())
    tokens = {
        field.name: {} if muted else token(value)
        for field in dataclasses.fields(palette)
        if field.name != "kind" and isinstance(value := getattr(palette, field.name), str)
    }
    if not muted:
        tokens["chosen"] = {**tokens["info"], "bold": True}
    plain = bool(Console().options.ascii_only) if ascii_only is None else ascii_only
    return {
        "theme": palette.kind,
        "tokens": tokens,
        "emblem": [] if plain else _art(SMALL),
        "splash": [] if plain else _art(LARGE),
        "hero": [] if plain else _art(HERO),
        "ascii": plain,
        "muted": muted,
    }
