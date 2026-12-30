"""Tests for frameless live rollout progress views on SSH hosts."""

from __future__ import annotations

import io
import json
import re
from pathlib import Path

import pytest
from rich.console import Console

from narwhal.command import main
from narwhal.deployment.pipeline import progress

from .test_rollout import NEXT_IMAGE, RollHarness, _install_harness

ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
BOX_CHARS = ("╭", "╮", "╰", "╯", "┌", "┐", "└", "┘")


class _FakeTTY(io.StringIO):
    """In-memory text stream reporting itself as an interactive TTY."""

    def isatty(self) -> bool:
        """Return True to emulate an attached terminal."""
        return True


def test_ssh_roll_renders_frameless_gates_summary_and_osc9_notification_on_tty(
    tmp_path: Path,
    fleet_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = RollHarness(tmp_path, fleet_file, count=6)
    harness.set_next_image(NEXT_IMAGE)
    _install_harness(monkeypatch, harness)

    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("NARWHAL_NOTIFY", "osc9")
    monkeypatch.delenv("NO_COLOR", raising=False)

    tty = _FakeTTY()
    console = Console(file=tty, width=110, height=45, force_terminal=True, color_system="standard")
    monkeypatch.setattr(progress, "terminal", lambda json=False: None if json else console)

    code = main(
        [
            "deploy",
            "roll",
            "--fleet",
            str(fleet_file),
            "--run",
            str(harness.run_dir),
            "--release-manifest",
            str(tmp_path / "manifest.json"),
            "--skip-signature-check",
        ]
    )

    raw = tty.getvalue()
    assert code == 0
    assert "\x1b]9;narwhal deploy roll: done\x07" in raw
    cleaned = ANSI.sub("", raw.replace("\x1b]9;narwhal deploy roll: done\x07", ""))
    assert "1 Validate and prepare" in cleaned
    assert "2 Canary engine upgrade" in cleaned
    assert "3 Canary sweep and calibration" in cleaned
    assert "4 Remaining engines" in cleaned
    assert "5 SLO health and promotion" in cleaned
    assert "Promoted build" in cleaned
    for border in BOX_CHARS:
        assert border not in cleaned


def test_ssh_roll_failure_renders_frameless_stopped_gate_on_tty(
    tmp_path: Path,
    fleet_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = RollHarness(tmp_path, fleet_file, count=6)
    harness.set_next_image(NEXT_IMAGE)
    for idx in range(1, 7):
        harness.fail_relaunch[f"n{idx}"] = "candidate container health check timed out"
    _install_harness(monkeypatch, harness)

    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("NARWHAL_NOTIFY", "bell")
    monkeypatch.delenv("NO_COLOR", raising=False)

    tty = _FakeTTY()
    console = Console(file=tty, width=110, height=45, force_terminal=True, color_system="standard")
    monkeypatch.setattr(progress, "terminal", lambda json=False: None if json else console)

    code = main(
        [
            "deploy",
            "roll",
            "--fleet",
            str(fleet_file),
            "--run",
            str(harness.run_dir),
            "--release-manifest",
            str(tmp_path / "manifest.json"),
            "--skip-signature-check",
        ]
    )

    raw = tty.getvalue()
    assert code == 1
    assert "\a" in raw
    cleaned = ANSI.sub("", raw.replace("\a", ""))
    assert "2 Canary engine upgrade" in cleaned
    assert "canary-upgrade" in cleaned
    assert "candidate container health check timed out" in cleaned
    for border in BOX_CHARS:
        assert border not in cleaned


def test_ssh_roll_preserves_non_tty_plain_and_json_command_result(
    tmp_path: Path,
    fleet_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    harness = RollHarness(tmp_path, fleet_file, count=6)
    harness.set_next_image(NEXT_IMAGE)
    _install_harness(monkeypatch, harness)
    monkeypatch.setenv("NARWHAL_NOTIFY", "bell")

    text_code = main(
        [
            "deploy",
            "roll",
            "--fleet",
            str(fleet_file),
            "--run",
            str(harness.run_dir),
            "--stop-after",
            "2",
            "--release-manifest",
            str(tmp_path / "manifest.json"),
            "--skip-signature-check",
        ]
    )
    text_out = capsys.readouterr().out
    assert text_code == 0
    assert "\a" not in text_out
    assert "Rolled 2 of 6 engines to" in text_out

    json_code = main(
        [
            "--format",
            "json",
            "deploy",
            "roll",
            "--fleet",
            str(fleet_file),
            "--run",
            str(harness.run_dir),
            "--release-manifest",
            str(tmp_path / "manifest.json"),
            "--skip-signature-check",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert (json_code, payload["status"], payload["data"]["promoted"]) == (0, "success", True)
    assert len(payload["data"]["replaced"]) == 6
