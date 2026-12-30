"""Tests for Unicode Braille plots, WhatIfStudio TUI views, keystrokes, and termios safety."""

from __future__ import annotations

import base64
import io
import json
import os
import re
import termios
import tty
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console

from narwhal.deployment.spec import fleet_spec
from narwhal.scheduling.control import SLO
from narwhal.simulation.braille import BraillePlot, BrailleSeries, ReferenceLine
from narwhal.simulation.cards import BundledCard, load_bundled_card
from narwhal.simulation.tui import (
    KeyStream,
    PosixKeyReader,
    RawTerminal,
    WhatIfStudio,
    detect_trace_format,
    discover_workspace,
    fuzzy_match_commands,
)

ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
OSC52_RE = re.compile(r"\x1b\]52;c;([A-Za-z0-9+/=]+)(?:\x07|\x1b\\)")


def _strip_terminal_codes(text: str) -> str:
    without_osc = OSC52_RE.sub("", text)
    return ANSI_CSI_RE.sub("", without_osc)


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
        plain = _strip_terminal_codes(raw)
        lines = [line for line in plain.splitlines() if line]
        assert lines
        assert all(len(line) <= width for line in lines)
        assert any(0x2800 < ord(ch) <= 0x28FF for ch in plain)
        assert "SLO" in plain

    with pytest.raises(ValueError, match="height"):
        BraillePlot((), height=1)


@pytest.mark.parametrize(("width", "height"), [(80, 24), (120, 36)])
def test_what_if_studio_keystroke_scrubbing_at_80x24_and_120x36(
    tmp_path: Path,
    width: int,
    height: int,
) -> None:
    card = load_bundled_card("b200-tp1-vllm-qwen4-35b-a3b-fp8")
    fleet_out = tmp_path / f"fleet-{width}x{height}.yaml"
    keys = KeyStream(["UP", "DOWN", "+", "-", "t", "t", "v", "v", "f", "m", "q"])
    out_buf = io.StringIO()
    console = Console(
        file=out_buf,
        width=width,
        height=height,
        force_terminal=True,
        color_system="standard",
    )
    studio = WhatIfStudio(
        card=card,
        card_slug="b200-tp1-vllm-qwen4-35b-a3b-fp8",
        shape_spec="name=steady,duration=3s,rps=3,in=2048,out=64,arrival=uniform",
        num_engines=4,
        gpu_hour_usd=5.5,
        slo=SLO(ttft_s=2.0, tpot_s=0.045, router_overhead_s=0.05),
        fleet_out_path=fleet_out,
        console=console,
        key_reader=keys,
        use_alt_screen=False,
        record_frames=True,
    )

    report = studio.run()
    assert report.offered_requests > 0
    assert fleet_out.is_file()
    loaded_fleet = fleet_spec.read_document(fleet_out)
    assert fleet_spec.check_document(loaded_fleet, target="kubernetes") == []

    raw_output = out_buf.getvalue()
    osc_matches = OSC52_RE.findall(raw_output)
    assert osc_matches
    decoded_md = base64.b64decode(osc_matches[-1]).decode("utf-8")
    assert "Narwhal Adaptive" in decoded_md

    for idx, frame in enumerate(studio.rendered_frames):
        plain_frame = _strip_terminal_codes(frame)
        for line in plain_frame.splitlines():
            assert len(line) <= width, f"frame {idx} wrapped at {width} cols: {line!r}"


def test_what_if_studio_picker_compare_and_discovery(tmp_path: Path) -> None:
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

    matches = fuzzy_match_commands("cl")
    assert matches
    assert matches[0] == "/cliff"
    assert fuzzy_match_commands("")

    mini_catalog = (
        BundledCard(
            slug="b200-tp1-vllm-qwen4-35b-a3b-fp8",
            filename="b200-tp1-vllm-qwen4-35b-a3b-fp8.card.json",
            card=load_bundled_card("b200-tp1-vllm-qwen4-35b-a3b-fp8"),
        ),
        BundledCard(
            slug="b200-tp2-vllm-qwen3-235b-a22b-fp8",
            filename="b200-tp2-vllm-qwen3-235b-a22b-fp8.card.json",
            card=load_bundled_card("b200-tp2-vllm-qwen3-235b-a22b-fp8"),
        ),
    )
    fast_presets = (
        "name=fast1,duration=2s,rps=2,in=1024,out=32,arrival=uniform",
        "name=fast2,duration=2s,rps=2,in=512,out=32,arrival=uniform",
    )
    script: list[str] = [
        *"235x",
        "BACKSPACE",
        "b",
        "TAB",
        "DOWN",
        "UP",
        "ENTER",
        "c",
        "c",
        "q",
    ]
    out_buf = io.StringIO()
    console = Console(file=out_buf, width=80, height=24, no_color=True, color_system=None)
    studio = WhatIfStudio(
        workspace=tmp_path,
        shape_spec=fast_presets[0],
        start_in_picker=True,
        num_engines=4,
        console=console,
        key_reader=KeyStream(script),
        use_alt_screen=False,
        catalog=mini_catalog,
        presets=fast_presets,
    )
    studio.run()
    assert "235b" in studio.card_slug


def test_what_if_studio_slash_commands_and_no_color(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    journal = tmp_path / "t.jsonl"
    journal.write_text(
        json.dumps({"arrived": 1.0, "rid": "r1", "input_len": 1024, "output_len": 32})
        + "\n"
        + json.dumps({"arrived": 1.5, "rid": "r2", "input_len": 1024, "output_len": 32})
        + "\n",
        encoding="utf-8",
    )
    html_out = tmp_path / "r.html"
    fleet_out = tmp_path / "f.yaml"
    card = load_bundled_card("b200-tp1-vllm-qwen4-35b-a3b-fp8")

    script: list[str] = [
        *"/x",
        "ESC",
        *"/slo 2.2 0.05",
        "ENTER",
        *"/cost 6.5",
        "ENTER",
        *"/trace t.jsonl",
        "ENTER",
        *"/trace",
        "ENTER",
        *"/html r.html",
        "ENTER",
        *"/fleet f.yaml",
        "ENTER",
        *"/copy",
        "ENTER",
        *"/slo -1 0",
        "ENTER",
        *"/nope",
        "ENTER",
        *"/cl",
        "TAB",
        "ENTER",
        "q",
    ]
    monkeypatch.setenv("NO_COLOR", "1")
    out_buf = io.StringIO()
    console = Console(file=out_buf, width=80, height=24, no_color=True, color_system=None)
    fast_presets = (
        "name=fast,duration=2s,rps=2,in=1024,out=32,arrival=uniform",
        "name=fast2,duration=2s,rps=2,in=512,out=32,arrival=uniform",
    )
    studio = WhatIfStudio(
        card=card,
        card_slug="b200-tp1-vllm-qwen4-35b-a3b-fp8",
        shape_spec=fast_presets[0],
        num_engines=4,
        console=console,
        key_reader=KeyStream(script),
        use_alt_screen=False,
        presets=fast_presets,
        record_frames=True,
    )
    studio.run()

    assert html_out.is_file()
    assert "<svg" in html_out.read_text(encoding="utf-8")
    assert fleet_out.is_file()
    assert studio.gpu_hour_usd == pytest.approx(6.5)
    assert studio.slo.ttft_s == pytest.approx(2.2)

    for frame in studio.rendered_frames:
        without_osc = OSC52_RE.sub("", frame)
        assert "\x1b[" not in without_osc
        for line in without_osc.splitlines():
            assert len(line) <= 80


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


@pytest.mark.parametrize(("width", "height", "no_color"), [(80, 24, False), (120, 36, True)])
def test_what_if_studio_left_right_home_end_time_cursor_scrubbing(
    width: int,
    height: int,
    no_color: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if no_color:
        monkeypatch.setenv("NO_COLOR", "1")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)
    card = load_bundled_card("b200-tp1-vllm-qwen4-35b-a3b-fp8")
    keys = KeyStream(["RIGHT", "RIGHT", "LEFT", "END", "HOME", "RIGHT", "v", "RIGHT", "ESC", "q"])
    out_buf = io.StringIO()
    console = Console(
        file=out_buf,
        width=width,
        height=height,
        no_color=no_color,
        force_terminal=not no_color,
        color_system=None if no_color else "standard",
    )
    studio = WhatIfStudio(
        card=card,
        card_slug="b200-tp1-vllm-qwen4-35b-a3b-fp8",
        shape_spec="name=steady,duration=4s,rps=3,in=1024,out=32,arrival=uniform",
        num_engines=4,
        slo=SLO(ttft_s=2.0, tpot_s=0.045, router_overhead_s=0.05),
        console=console,
        key_reader=keys,
        use_alt_screen=False,
        record_frames=True,
    )
    studio.run()
    assert studio.cursor_index is None

    plain_frames = [_strip_terminal_codes(frame) for frame in studio.rendered_frames]
    scrub_frames = [frame for frame in plain_frames if "Cursor t=" in frame]
    assert len(scrub_frames) >= 4
    assert any("[1/" in frame for frame in scrub_frames)
    assert any("load P=" in frame and "SLO" in frame for frame in scrub_frames)
    assert any("┼" in frame for frame in scrub_frames)
    assert any("req/s" in frame and "Cursor [" in frame for frame in plain_frames)

    for frame in plain_frames:
        lines = [ln for ln in frame.splitlines() if ln.strip()]
        assert len(lines) <= height
        assert frame.count("╭") == 1
        assert frame.count("╰") == 1
        for line in frame.splitlines():
            assert len(line) <= width


def test_whatif_studio_exits_cleanly_on_key_stream_eof_inside_command_prompt():
    card = load_bundled_card("b200-tp1-vllm-qwen4-35b-a3b-fp8")
    console = Console(file=io.StringIO(), width=100, height=32, no_color=True, color_system=None)
    studio = WhatIfStudio(
        card=card,
        card_slug="b200-tp1-vllm-qwen4-35b-a3b-fp8",
        shape_spec="name=steady,duration=4s,rps=3,in=1024,out=32,arrival=uniform",
        num_engines=4,
        slo=SLO(ttft_s=2.0, tpot_s=0.045, router_overhead_s=0.05),
        console=console,
        key_reader=KeyStream(["/", "h", "e"]),
        use_alt_screen=False,
    )
    report = studio.run()
    assert report is not None
