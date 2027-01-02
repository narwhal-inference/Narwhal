"""Shared Rich console builders, adaptive theme tokens, split pills, and OSC-8 link helpers."""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Literal, TextIO

from rich.console import Console
from rich.style import Style
from rich.text import Text

COLOR_CHOICES: tuple[str, ...] = ("auto", "always", "never")
ColorMode = Literal["auto", "always", "never"]
THEME_CHOICES: tuple[str, ...] = ("auto", "dark", "light")
ThemeMode = Literal["auto", "dark", "light"]
ThemeKind = Literal["dark", "light", "no_color"]
ForcedColorSystem = Literal["truecolor", "256", "standard"]

_color_mode: ContextVar[ColorMode] = ContextVar("narwhal_color_mode", default="auto")
_theme_mode: ContextVar[ThemeMode] = ContextVar("narwhal_theme_mode", default="auto")
_theme_explicit: ContextVar[bool] = ContextVar("narwhal_theme_explicit", default=False)


@dataclass(frozen=True)
class NarwhalTheme:
    """Semantic terminal style palette for dark, light, or `NO_COLOR` rendering."""

    kind: ThemeKind
    no_color: bool
    brand: str
    logo_tusk: str
    logo_body: str
    prefill: str
    decode: str
    prefill_pill: str
    decode_pill: str
    ok: str
    warn: str
    bad: str
    info: str
    strong: str
    muted: str
    border: str
    rule: str
    command: str
    keycap: str
    code: str
    link: str


DARK_THEME = NarwhalTheme(
    kind="dark",
    no_color=False,
    brand="bold bright_cyan",
    logo_tusk="bright_cyan",
    logo_body="bright_white",
    prefill="cyan",
    decode="magenta",
    prefill_pill="bold black on cyan",
    decode_pill="bold black on magenta",
    ok="green",
    warn="yellow",
    bad="red",
    info="bright_cyan",
    strong="bold",
    muted="dim",
    border="blue",
    rule="bright_black",
    command="bright_cyan",
    keycap="bold cyan",
    code="cyan",
    link="underline bright_cyan",
)

LIGHT_THEME = NarwhalTheme(
    kind="light",
    no_color=False,
    brand="bold #0369a1",
    logo_tusk="#0284c7",
    logo_body="#1e293b",
    prefill="#0e7490",
    decode="#a21caf",
    prefill_pill="bold #ffffff on #0e7490",
    decode_pill="bold #ffffff on #a21caf",
    ok="#15803d",
    warn="#b45309",
    bad="#b91c1c",
    info="#0369a1",
    strong="bold #0f172a",
    muted="#475569",
    border="#1d4ed8",
    rule="#94a3b8",
    command="#0369a1",
    keycap="bold #0369a1",
    code="#0e7490",
    link="underline #0369a1",
)

NO_COLOR_THEME = NarwhalTheme(
    kind="no_color",
    no_color=True,
    brand="",
    logo_tusk="",
    logo_body="",
    prefill="",
    decode="",
    prefill_pill="",
    decode_pill="",
    ok="",
    warn="",
    bad="",
    info="",
    strong="",
    muted="",
    border="",
    rule="",
    command="",
    keycap="",
    code="",
    link="",
)

THEMES: dict[ThemeKind, NarwhalTheme] = {
    "dark": DARK_THEME,
    "light": LIGHT_THEME,
    "no_color": NO_COLOR_THEME,
}


def color_mode() -> ColorMode:
    """Return the active terminal color mode for the current command."""
    return _color_mode.get()


def set_color_mode(mode: ColorMode) -> Token[ColorMode]:
    """Set the active terminal color mode and return the reset token."""
    return _color_mode.set(mode)


def reset_color_mode(token: Token[ColorMode]) -> None:
    """Restore the previous terminal color mode from a context token."""
    _color_mode.reset(token)


def theme_mode() -> ThemeMode:
    """Return the active terminal theme mode for the current command."""
    return _theme_mode.get()


def set_theme_mode(mode: ThemeMode) -> Token[ThemeMode]:
    """Set the active terminal theme mode and return the reset token."""
    return _theme_mode.set(mode)


def reset_theme_mode(token: Token[ThemeMode]) -> None:
    """Restore the previous terminal theme mode from a context token."""
    _theme_mode.reset(token)


def theme_explicit() -> bool:
    """Whether `--theme` was explicitly provided on the command line."""
    return _theme_explicit.get()


def set_theme_explicit(explicit: bool) -> Token[bool]:
    """Record whether `--theme` was explicitly provided and return the reset token."""
    return _theme_explicit.set(explicit)


def reset_theme_explicit(token: Token[bool]) -> None:
    """Restore the previous explicit-theme flag from a context token."""
    _theme_explicit.reset(token)


def no_color_active(
    mode: ColorMode | None = None, *, environ: Mapping[str, str] | None = None
) -> bool:
    """Return True when the active color mode or `NO_COLOR` disables ANSI color output."""
    effective = _color_mode.get() if mode is None else mode
    if effective == "never":
        return True
    if effective == "always":
        return False
    env = os.environ if environ is None else environ
    return bool(env.get("NO_COLOR"))


def _is_light_background_index(bg: int) -> bool:
    """Return True when an ANSI or 256-color `COLORFGBG` background index is light."""
    if 0 <= bg <= 15:
        return bg == 7 or bg >= 9
    if 16 <= bg <= 231:
        cube = bg - 16
        red, green, blue = cube // 36, (cube // 6) % 6, cube % 6
        return (0.299 * red + 0.587 * green + 0.114 * blue) >= 2.5
    if 232 <= bg <= 255:
        return bg >= 244
    return False


def resolve_theme_kind(
    mode: ThemeMode | None = None,
    *,
    color: ColorMode | None = None,
    environ: Mapping[str, str] | None = None,
) -> ThemeKind:
    """Resolve `'dark'`, `'light'`, or `'no_color'` from flags, env, settings, and `COLORFGBG`."""
    from . import settings as user_settings

    env = os.environ if environ is None else environ
    if no_color_active(color, environ=env):
        return "no_color"
    effective = _theme_mode.get() if mode is None else mode
    if effective in ("dark", "light"):
        return effective
    if mode in (None, "auto") and not _theme_explicit.get():
        env_theme = env.get("NARWHAL_THEME", "").strip().lower()
        if env_theme in ("dark", "light"):
            return "light" if env_theme == "light" else "dark"
        if env_theme != "auto":
            saved_theme = user_settings.load(env).theme
            if saved_theme in ("dark", "light"):
                return "light" if saved_theme == "light" else "dark"
    else:
        env_theme = env.get("NARWHAL_THEME", "").strip().lower()
        if mode is None and _theme_explicit.get():
            env_theme = "auto"
        if env_theme in ("dark", "light"):
            return "light" if env_theme == "light" else "dark"
    colorfgbg = env.get("COLORFGBG", "").strip()
    if colorfgbg:
        for part in reversed(colorfgbg.split(";")):
            token = part.strip()
            if token.isdigit():
                return "light" if _is_light_background_index(int(token)) else "dark"
    return "dark"


def active_theme(
    mode: ThemeMode | None = None,
    *,
    color: ColorMode | None = None,
    environ: Mapping[str, str] | None = None,
) -> NarwhalTheme:
    """Return the resolved `NarwhalTheme` palette for the active color and theme settings."""
    return THEMES[resolve_theme_kind(mode, color=color, environ=environ)]


def _forced_color_system(environ: Mapping[str, str] | None = None) -> ForcedColorSystem:
    """Select Truecolor, 256-color, or standard ANSI output when `--color always` is active."""
    env = os.environ if environ is None else environ
    colorterm = env.get("COLORTERM", "").strip().lower()
    if colorterm in ("truecolor", "24bit"):
        return "truecolor"
    term = env.get("TERM", "").strip().lower()
    if "256color" in term or term.endswith("-256"):
        return "256"
    return "standard"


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
            color_system=_forced_color_system(),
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
            color_system=_forced_color_system(),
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


def split_pills(
    prefill: int,
    decode: int,
    *,
    no_color: bool | None = None,
    theme: NarwhalTheme | None = None,
) -> Text:
    """Format flush adjacent prefill and decode pills with a `NO_COLOR` bracket fallback."""
    resolved = active_theme() if theme is None else theme
    muted = resolved.no_color if no_color is None else no_color
    if muted:
        return Text(f"[{prefill} prefill][{decode} decode]", no_wrap=True)
    palette = DARK_THEME if resolved.no_color else resolved
    return Text.assemble(
        (f" {prefill} prefill ", palette.prefill_pill),
        (f" {decode} decode ", palette.decode_pill),
        no_wrap=True,
    )


def osc8_link(
    label: str,
    url: str,
    *,
    style: str | None = None,
    no_color: bool | None = None,
    theme: NarwhalTheme | None = None,
) -> Text:
    """Format `label` as an OSC-8 terminal hyperlink, or plain text when color is disabled."""
    resolved = active_theme() if theme is None else theme
    muted = resolved.no_color if no_color is None else no_color
    clean_url = url.strip()
    dumb_term = color_mode() != "always" and os.environ.get("TERM", "").strip().lower() == "dumb"
    if (
        muted
        or dumb_term
        or not clean_url
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in clean_url)
    ):
        return Text(label)
    palette = DARK_THEME if resolved.no_color else resolved
    base_style = palette.link if style is None else style
    link_style = (
        Style.parse(base_style) + Style(link=clean_url) if base_style else Style(link=clean_url)
    )
    return Text(label, style=link_style)
