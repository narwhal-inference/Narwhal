"""Tests for shared terminal console, color mode, chip, key, and Braille helpers."""

from __future__ import annotations

import io
import os

import pytest

from narwhal import command_results as results
from narwhal.terminal import (
    BraillePlot,
    BrailleSeries,
    KeyStream,
    RawTerminal,
    chip,
    color_mode,
    interactive_console,
    no_color_active,
    render_console,
    reset_color_mode,
    set_color_mode,
)


@pytest.mark.parametrize(
    ("argv", "expected_args", "expected_mode"),
    [
        (["dev", "ask", "hi"], ["dev", "ask", "hi"], "auto"),
        (["--color", "never", "dev", "ask"], ["dev", "ask"], "never"),
        (["dev", "ask", "--color=always"], ["dev", "ask"], "always"),
        (["--color", "invalid", "dev"], ["--color", "invalid", "dev"], "auto"),
        (["dev", "--", "--color", "never"], ["dev", "--", "--color", "never"], "auto"),
    ],
)
def test_color_arguments_strips_valid_flags_only(argv, expected_args, expected_mode):
    args, mode = results.color_arguments(argv)

    assert (args, mode) == (expected_args, expected_mode)


def test_color_mode_and_no_color_resolution(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    assert color_mode() == "auto"
    assert not no_color_active()

    monkeypatch.setenv("NO_COLOR", "1")
    assert no_color_active()

    tok = set_color_mode("always")
    try:
        assert not no_color_active()
        stream = io.StringIO()
        assert interactive_console(file=stream) is not None
    finally:
        reset_color_mode(tok)

    tok = set_color_mode("never")
    try:
        assert no_color_active()
        assert interactive_console(file=io.StringIO()) is None
        buf = io.StringIO()
        console = render_console(file=buf, width=80)
        console.print(BraillePlot([BrailleSeries("a", [(0, 0), (1, 1)])], height=4))
        assert "\x1b[" not in buf.getvalue()
    finally:
        reset_color_mode(tok)

    assert interactive_console(json=True, file=io.StringIO()) is None
    assert os.environ["NO_COLOR"] == "1"


def test_chip_and_key_stream_helpers():
    assert chip("prefill", "cyan", no_color=False) == (" prefill ", "bold black on cyan")
    assert chip("prefill", "cyan", no_color=True) == ("[prefill]", "")

    stream = KeyStream(["UP", "c"])
    assert [stream.read_key(), stream.read_key(), stream.read_key()] == ["UP", "c", "q"]

    with RawTerminal(io.StringIO()):
        pass
