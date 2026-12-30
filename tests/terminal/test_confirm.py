"""Tests for frameless blast-radius previews and interactive confirmations."""

from __future__ import annotations

import io
import re

import pytest

from narwhal import command_results as results
from narwhal.terminal.confirm import add_yes_argument, confirm_blast_radius
from narwhal.terminal.help_formatter import NarwhalArgumentParser
from narwhal.terminal.keys import KeyStream


class _FakeTTYIn(io.StringIO):
    def isatty(self) -> bool:
        return True


class _FakeTTYOut(io.StringIO):
    def isatty(self) -> bool:
        return True


def test_add_yes_argument_parses_short_and_long_flags():
    parser = NarwhalArgumentParser(prog="narwhal")
    add_yes_argument(parser)

    assert parser.parse_args([]).yes is False
    assert parser.parse_args(["--yes"]).yes is True
    assert parser.parse_args(["-y"]).yes is True


@pytest.mark.parametrize(
    ("tokens", "expected"),
    [
        (["y"], True),
        (["Y"], True),
        (["PASTE:yes"], True),
        (["n"], False),
        (["ENTER"], False),
        (["ESC"], False),
        (["\x03"], False),
        ([], False),
    ],
)
def test_confirm_blast_radius_interactive_accept_reject_esc_and_eof(tokens, expected):
    out = _FakeTTYOut()
    decision = confirm_blast_radius(
        command="narwhal fleet",
        action="drain --wave",
        target_summary="ssh fleet prod (4 engines)",
        impact="HTTP 503 outage across all engines during whole-wave drain",
        details=("Wave members: n1, n2, n3, n4",),
        stdout=out,
        keys=KeyStream(tokens),
    )

    rendered = out.getvalue()
    assert decision is expected
    assert "╭" not in rendered
    assert "┌" not in rendered
    assert "▸" in rendered or ">" in rendered
    assert "│" in rendered or "|" in rendered
    assert "HTTP 503 outage across all engines" in rendered
    assert "Wave members: n1, n2, n3, n4" in rendered
    if not expected:
        assert "Cancelled." in rendered
    else:
        assert "Cancelled." not in rendered


@pytest.mark.parametrize(
    ("raw_input", "expected"),
    [
        ("y\n", True),
        ("yes\n", True),
        ("YES\n", True),
        ("n\n", False),
        ("\n", False),
        ("", False),
    ],
)
def test_confirm_blast_radius_line_input_fallback_on_simulated_tty(raw_input, expected):
    stdin = _FakeTTYIn(raw_input)
    stdout = _FakeTTYOut()
    decision = confirm_blast_radius(
        command="narwhal deploy",
        action="down --delete",
        target_summary="runs/dev",
        impact="Deletes run directory runs/dev",
        stdin=stdin,
        stdout=stdout,
    )

    assert decision is expected
    if not expected:
        assert "Cancelled." in stdout.getvalue()


def test_confirm_blast_radius_bypasses_with_assume_yes_and_json_mode(capsys):
    out = _FakeTTYOut()
    assert (
        confirm_blast_radius(
            command="narwhal fleet",
            action="remove n1",
            target_summary="n1",
            impact="Drains and removes n1 from router membership",
            assume_yes=True,
            stdout=out,
            keys=KeyStream(["n"]),
        )
        is True
    )
    assert out.getvalue() == ""

    recorded: list[bool] = []

    def run_inside_json(_argv: list[str]) -> int:
        decision = confirm_blast_radius(
            command="narwhal fleet",
            action="drain --wave",
            target_summary="all engines",
            impact="HTTP 503 outage",
            require_yes_on_non_tty=True,
        )
        recorded.append(decision)
        return 0

    exit_code = results.invoke("narwhal", ["--format", "json"], run_inside_json)
    _ = capsys.readouterr()
    assert exit_code == 0
    assert recorded == [True]


def test_confirm_blast_radius_non_tty_honors_require_yes_flag(capsys):
    non_tty_in = io.StringIO("")
    non_tty_out = io.StringIO()

    assert (
        confirm_blast_radius(
            command="narwhal fleet",
            action="remove n1",
            target_summary="n1",
            impact="Removes n1",
            require_yes_on_non_tty=False,
            stdin=non_tty_in,
            stdout=non_tty_out,
        )
        is True
    )
    assert capsys.readouterr().err == ""

    assert (
        confirm_blast_radius(
            command="narwhal fleet",
            action="drain --wave",
            target_summary="all engines",
            impact="HTTP 503 outage",
            require_yes_on_non_tty=True,
            stdin=non_tty_in,
            stdout=non_tty_out,
        )
        is False
    )
    err_text = capsys.readouterr().err
    assert "pass --yes to confirm non-interactively" in err_text


def test_confirm_blast_radius_redacts_secrets_and_honors_no_color(monkeypatch, capsys):
    canary = "rt_secret_confirm_canary_777"
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", canary)
    monkeypatch.setenv("NO_COLOR", "1")

    out = _FakeTTYOut()
    decision = confirm_blast_radius(
        command="narwhal fleet",
        action="restart --role router --allow-outage",
        target_summary=f"http://127.0.0.1:8000 (token={canary})",
        impact=f"Serving outage while restarting router ({canary})",
        details=(f"Credential {canary}",),
        stdout=out,
        keys=KeyStream(["n"]),
    )

    rendered = out.getvalue()
    assert decision is False
    assert canary not in rendered
    assert "[REDACTED]" in rendered
    assert not re.search(r"\x1b\[[0-9;]*m", rendered)

    assert (
        confirm_blast_radius(
            command="narwhal fleet",
            action=f"drain {canary}",
            target_summary="fleet",
            impact="outage",
            require_yes_on_non_tty=True,
            stdin=io.StringIO(""),
            stdout=io.StringIO(),
        )
        is False
    )
    assert canary not in capsys.readouterr().err
