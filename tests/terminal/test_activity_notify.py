"""Tests for BEL and OSC-9 terminal completion notifications and activity detail lines."""

from __future__ import annotations

import io
import re

import pytest
from rich.console import Console

from narwhal.observability.tools import ToolActivity
from narwhal.terminal.activity_view import (
    live_activity,
    notify_completion,
    render_activity_frame,
)

ANSI = re.compile(r"\x1b\[[0-9;]*m")


class _FakeTTY(io.StringIO):
    """In-memory text stream reporting itself as an interactive TTY."""

    def isatty(self) -> bool:
        """Return True to emulate an attached terminal."""
        return True


def test_notify_completion_silent_by_default_and_on_non_tty_pipes():
    tty = _FakeTTY()
    assert (
        notify_completion(tty, title="narwhal deploy roll", environ={"TERM": "xterm-256color"})
        is False
    )
    assert (
        notify_completion(
            tty,
            title="narwhal deploy roll",
            environ={"TERM": "xterm-256color", "NARWHAL_NOTIFY": "off"},
        )
        is False
    )
    assert tty.getvalue() == ""

    pipe = io.StringIO()
    assert (
        notify_completion(
            pipe,
            title="narwhal deploy roll",
            environ={"TERM": "xterm-256color", "NARWHAL_NOTIFY": "bell"},
        )
        is False
    )
    assert (
        notify_completion(
            pipe,
            title="narwhal deploy roll",
            environ={"TERM": "xterm-256color", "NARWHAL_NOTIFY": "osc9"},
        )
        is False
    )
    assert pipe.getvalue() == ""


def test_notify_completion_respects_dumb_term_and_no_color():
    tty = _FakeTTY()
    assert (
        notify_completion(
            tty,
            title="narwhal fleet restart",
            environ={"TERM": "dumb", "NARWHAL_NOTIFY": "bell"},
        )
        is False
    )
    assert (
        notify_completion(
            tty,
            title="narwhal fleet restart",
            environ={"TERM": "xterm-256color", "NO_COLOR": "1", "NARWHAL_NOTIFY": "osc9"},
        )
        is False
    )
    assert tty.getvalue() == ""


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"TERM": "xterm-256color", "NARWHAL_NOTIFY": "bell"}, "\a"),
        (
            {"TERM": "xterm-256color", "NARWHAL_NOTIFY": "osc9"},
            "\x1b]9;narwhal deploy roll: done\x07",
        ),
        ({"TERM": "xterm-256color", "NARWHAL_NOTIFY": "1"}, "\a"),
        (
            {
                "TERM": "xterm-256color",
                "TERM_PROGRAM": "WezTerm",
                "NARWHAL_NOTIFY": "auto",
            },
            "\x1b]9;narwhal deploy roll: done\x07",
        ),
        (
            {
                "TERM": "xterm-256color",
                "WT_SESSION": "session-1",
                "NARWHAL_NOTIFY": "1",
            },
            "\x1b]9;narwhal deploy roll: done\x07",
        ),
    ],
)
def test_notify_completion_emits_bel_and_osc9_when_opted_in(env, expected):
    tty = _FakeTTY()
    assert notify_completion(tty, title="narwhal deploy roll", status="done", environ=env) is True
    assert tty.getvalue() == expected


def test_notify_completion_strips_control_characters_and_semicolons_from_osc9():
    tty = _FakeTTY()
    emitted = notify_completion(
        tty,
        title="deploy\x1b]0;pwn\x07\x9c\x9b\x9d;roll",
        status="failed\nnow\x9c",
        environ={"TERM": "xterm-256color", "NARWHAL_NOTIFY": "osc9"},
    )
    assert emitted is True
    payload = tty.getvalue()
    assert payload.startswith("\x1b]9;")
    assert payload.endswith("\x07")
    inner = payload[4:-1]
    assert "\x1b" not in inner
    assert "\x07" not in inner
    assert "\x9b" not in inner
    assert "\x9c" not in inner
    assert "\x9d" not in inner
    assert ";" not in inner


def test_live_activity_renders_running_gate_detail_and_notifies_on_tty(monkeypatch):
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("NARWHAL_NOTIFY", "osc9")
    monkeypatch.delenv("NO_COLOR", raising=False)

    activity = ToolActivity("diagnostics-collect")
    activity.plan(5)
    activity.record_gate("health", "ok")
    activity.record_gate("state", "running", detail="GET /narwhal/state")
    activity.advance(1)

    tty = _FakeTTY()
    console = Console(file=tty, width=100, force_terminal=True, color_system="standard")
    console.print(
        render_activity_frame(
            activity.snapshot(),
            title="narwhal diagnostics collect",
            width=100,
        )
    )
    rendered = ANSI.sub("", tty.getvalue())
    assert "GET /narwhal/state" in rendered

    notify_tty = _FakeTTY()
    live_console = Console(file=notify_tty, width=100, force_terminal=True, color_system="standard")
    with live_activity(
        activity,
        title="narwhal diagnostics collect",
        console=live_console,
        refresh_per_second=0,
    ):
        activity.advance(4)
    assert "\x1b]9;narwhal diagnostics collect: done\x07" in notify_tty.getvalue()

    fail_tty = _FakeTTY()
    fail_console = Console(file=fail_tty, width=100, force_terminal=True, color_system="standard")
    with (
        pytest.raises(RuntimeError, match="boom"),
        live_activity(
            activity,
            title="narwhal check output",
            console=fail_console,
            refresh_per_second=0,
        ),
    ):
        raise RuntimeError("boom")
    assert "\x1b]9;narwhal check output: failed\x07" in fail_tty.getvalue()

    gate_fail_activity = ToolActivity("check-output")
    gate_fail_tty = _FakeTTY()
    gate_fail_console = Console(
        file=gate_fail_tty, width=100, force_terminal=True, color_system="standard"
    )
    with live_activity(
        gate_fail_activity,
        title="narwhal check output",
        console=gate_fail_console,
        refresh_per_second=0,
    ):
        gate_fail_activity.record_gate("router split", "fail")
    assert "\x1b]9;narwhal check output: failed\x07" in gate_fail_tty.getvalue()
