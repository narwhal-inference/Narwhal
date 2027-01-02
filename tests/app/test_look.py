"""Tests for the theme that the app receives."""

from __future__ import annotations

import pytest

from narwhal.app import look
from narwhal.terminal.console import DARK_THEME, LIGHT_THEME, NO_COLOR_THEME


@pytest.mark.parametrize(
    ("style", "expected"),
    [
        ("", {}),
        ("bright_cyan", {"color": "cyanBright"}),
        ("bold black on magenta", {"color": "black", "backgroundColor": "magenta", "bold": True}),
        ("dim", {"dimColor": True}),
        ("underline #0369a1", {"color": "#0369a1", "underline": True}),
    ],
)
def test_token_converts_a_rich_style(style, expected):
    assert look.token(style) == expected


def test_the_dark_theme_names_terminal_colors_only():
    tokens = look.describe(DARK_THEME, ascii_only=False)["tokens"]
    colors = {v for t in tokens.values() for k, v in t.items() if "olor" in k and v is not True}

    assert colors
    assert not [color for color in colors if color.startswith("#")]


def test_the_light_theme_keeps_its_own_colors():
    tokens = look.describe(LIGHT_THEME, ascii_only=False)["tokens"]

    assert tokens["bad"] == {"color": LIGHT_THEME.bad}


def test_no_color_sends_no_styles_and_ascii_sends_no_emblem():
    described = look.describe(NO_COLOR_THEME, ascii_only=True)

    assert not any(described["tokens"].values())
    assert (
        described["emblem"],
        described["splash"],
        described["hero"],
        described["ascii"],
        described["muted"],
    ) == ([], [], [], True, True)
    assert len(look.describe(DARK_THEME, ascii_only=False)["hero"]) == 18
