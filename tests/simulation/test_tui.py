"""Tests for Unicode Braille plots, simulation workspace discovery, and termios safety."""

from __future__ import annotations

import io
import json
import os
import re
import sys
import termios
import tty
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console

from narwhal import command
from narwhal.app import host
from narwhal.simulation.braille import BraillePlot, BrailleSeries, ReferenceLine
from narwhal.simulation.workspace import detect_trace_format, discover_workspace
from narwhal.terminal.keys import PosixKeyReader, RawTerminal

ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def test_braille_plot_renders_2x4_subpixels_slo_reference_and_respects_no_color() -> None:
    plot = BraillePlot(
        series=(
            BrailleSeries("Prefill load", ((0.0, 0.2), (30.0, 0.9), (60.0, 1.3)), style="cyan"),
            BrailleSeries("Decode load", ((0.0, 0.8), (30.0, 0.5), (60.0, 0.7)), style="magenta"),
        ),
        references=(ReferenceLine(1.0, label="SLO 1.0", style="yellow"),),
        height=8,
        title="Phase load",
        x_label="time (s)",
        y_min=0.0,
    )

    for width, no_color in ((80, False), (120, False), (80, True)):
        buf = io.StringIO()
        console = Console(
            file=buf,
            width=width,
            force_terminal=not no_color,
            no_color=no_color,
            color_system=None if no_color else "standard",
        )
        console.print(plot)
        raw = buf.getvalue()
        if no_color:
            assert "\x1b[" not in raw
        plain = ANSI_CSI_RE.sub("", raw)
        lines = [line for line in plain.splitlines() if line]
        assert lines
        assert all(len(line) <= width for line in lines)
        assert any(0x2800 < ord(ch) <= 0x28FF for ch in plain)
        assert "SLO" in plain

    with pytest.raises(ValueError, match="height"):
        BraillePlot((), height=1)


def test_workspace_discovery_and_trace_format_detection(tmp_path: Path) -> None:
    journal = tmp_path / "router-journal.jsonl"
    journal.write_text(
        json.dumps({"arrived": 10.0, "rid": "r1", "input_len": 1024, "output_len": 64})
        + "\n"
        + json.dumps({"arrived": 10.5, "rid": "r2", "input_len": 2048, "output_len": 64})
        + "\n",
        encoding="utf-8",
    )
    usage_file = tmp_path / "usage.jsonl"
    usage_file.write_text(
        json.dumps({"usage": {"prompt_tokens": 512, "completion_tokens": 32}}) + "\n",
        encoding="utf-8",
    )
    azure_csv = tmp_path / "azure.csv"
    azure_csv.write_text(
        "TIMESTAMP,ContextTokens,GeneratedTokens\n2026-01-01T00:00:00Z,512,32\n",
        encoding="utf-8",
    )
    (tmp_path / "fleet.json").write_text("{}\n", encoding="utf-8")
    (tmp_path / "narwhal-fleet-secrets.yaml").write_text("routerToken: secret\n", encoding="utf-8")

    discovered = discover_workspace(tmp_path)
    assert journal in discovered.journals
    assert len(discovered.fleets) == 1
    assert all("secret" not in p.name.lower() for p in discovered.traces)
    assert detect_trace_format(journal) == "journal"
    assert detect_trace_format(usage_file) == "usage-jsonl"
    assert detect_trace_format(azure_csv) == "azure-csv"


def test_interactive_what_if_opens_measure_app_screen(monkeypatch: pytest.MonkeyPatch) -> None:
    launched: list[dict[str, object]] = []
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(
        host,
        "launch_screen",
        lambda place, **kw: (launched.append({"place": place, **kw}), 0)[1],
    )

    assert command.main(["what-if", "--engines", "6"]) == 0
    assert len(launched) == 1
    place = launched[0]["place"]
    assert isinstance(place, dict)
    assert place["page"] == "measure"
    assert place["form"] == "what-if"
    assert place["preset"]["engines"] == "6"


def test_raw_terminal_and_posix_key_reader_restore_and_decode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, Any]] = []
    saved_attrs = [1, 2, 3, 4, 5, 6, []]

    class FakeTtyStream(io.StringIO):
        def isatty(self) -> bool:
            return True

        def fileno(self) -> int:
            return 42

    def fake_tcgetattr(fd: int) -> list[Any]:
        calls.append(("tcgetattr", fd))
        return list(saved_attrs)

    def fake_setcbreak(fd: int, when: int = termios.TCSAFLUSH) -> None:
        calls.append(("setcbreak", (fd, when)))

    def fake_tcsetattr(fd: int, when: int, attrs: Any) -> None:
        calls.append(("tcsetattr", (fd, when, attrs)))

    monkeypatch.setattr(termios, "tcgetattr", fake_tcgetattr)
    monkeypatch.setattr(tty, "setcbreak", fake_setcbreak)
    monkeypatch.setattr(termios, "tcsetattr", fake_tcsetattr)

    fake_stdin = FakeTtyStream()
    with RawTerminal(fake_stdin):
        pass
    assert calls[-1] == ("tcsetattr", (42, termios.TCSADRAIN, saved_attrs))

    calls.clear()
    with pytest.raises(RuntimeError, match="boom"), RawTerminal(fake_stdin):
        raise RuntimeError("boom")
    assert calls[-1] == ("tcsetattr", (42, termios.TCSADRAIN, saved_attrs))

    r_fd, w_fd = os.pipe()
    try:
        os.write(w_fd, b"\x1b[A\x1b[B\r\x7f\tq")
        with os.fdopen(r_fd, "r", encoding="utf-8", closefd=False) as reader_stream:
            reader = PosixKeyReader(reader_stream)
            decoded = [reader.read_key(0.05) for _ in range(6)]
        assert decoded == ["UP", "DOWN", "ENTER", "BACKSPACE", "TAB", "q"]
    finally:
        os.close(r_fd)
        os.close(w_fd)
