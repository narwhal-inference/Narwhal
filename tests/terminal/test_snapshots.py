"""Tests for deterministic terminal text and SVG snapshots across CLI and TUI views."""

from __future__ import annotations

import io
import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from rich.cells import cell_len
from rich.console import Console, Group
from rich.terminal_theme import DEFAULT_TERMINAL_THEME, TerminalTheme
from rich.text import Text

from narwhal import command
from narwhal.deployment.logs import LogLine
from narwhal.deployment.pipeline import progress
from narwhal.deployment.spec import init_wizard
from narwhal.dev import cli as dev_cli
from narwhal.dev import demo as dev_demo
from narwhal.dev import watch as dev_watch
from narwhal.fleet import cli as fleet_cli
from narwhal.fleet import console as fleet_console
from narwhal.terminal import (
    DARK_THEME,
    LIGHT_THEME,
    NO_COLOR_THEME,
    KeyStream,
    NarwhalArgumentParser,
    NarwhalTheme,
    build_diagnostic_renderable,
    build_help_renderable,
    build_welcome,
    reset_color_mode,
    reset_theme_mode,
    set_color_mode,
    set_theme_mode,
)
from narwhal.terminal.ask_stream import (
    TurnRecord,
    TurnStreamRenderer,
    render_markdown_reply,
    render_reasoning_block,
    render_split_summary,
)
from narwhal.terminal.stepper import FramelessStepper, Step

VIEWPORTS: tuple[tuple[int, int], ...] = ((80, 24), (120, 36))
MODES: tuple[str, ...] = ("dark", "light", "no_color", "ascii")
ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;]*m")

SVG_DARK_TERMINAL = DEFAULT_TERMINAL_THEME
SVG_LIGHT_TERMINAL = TerminalTheme(
    (248, 250, 252),
    (15, 23, 42),
    [
        (15, 23, 42),
        (185, 28, 28),
        (21, 128, 61),
        (180, 83, 9),
        (29, 78, 216),
        (162, 28, 175),
        (14, 116, 144),
        (71, 85, 105),
    ],
    [
        (100, 116, 139),
        (220, 38, 38),
        (22, 163, 74),
        (217, 119, 6),
        (37, 99, 235),
        (192, 38, 211),
        (2, 132, 199),
        (15, 23, 42),
    ],
)


class _AsciiStringIO(io.StringIO):
    encoding = "ascii"


@dataclass(frozen=True)
class RenderedSnapshot:
    """Captured raw stream output, plain text, and SVG string for one view render."""

    raw_output: str
    plain_text: str
    svg: str


@dataclass(frozen=True)
class ViewCase:
    """Declarative specification for one terminal text and SVG snapshot case."""

    name: str
    is_dashboard: bool
    landmarks: tuple[str, ...]
    no_color_badges: tuple[str, ...]
    render: Callable[[Console, NarwhalTheme, int, int, Path], None]


def _theme_for_mode(mode: str) -> NarwhalTheme:
    if mode == "light":
        return LIGHT_THEME
    if mode in ("no_color", "ascii"):
        return NO_COLOR_THEME
    return DARK_THEME


def _make_recording_console(width: int, height: int, mode: str) -> tuple[Console, io.StringIO]:
    muted = mode in ("no_color", "ascii")
    ascii_mode = mode == "ascii"
    stream: io.StringIO = _AsciiStringIO() if ascii_mode else io.StringIO()
    console = Console(
        file=stream,
        width=width,
        height=height,
        record=True,
        highlight=False,
        markup=False,
        no_color=muted,
        color_system=None if muted else "truecolor",
        force_terminal=not muted,
        legacy_windows=ascii_mode,
        get_time=lambda: 100.0,
    )
    return console, stream


def _execute_render(
    case: ViewCase,
    *,
    width: int,
    height: int,
    mode: str,
    workspace: Path,
) -> RenderedSnapshot:
    theme = _theme_for_mode(mode)
    color_tok = set_color_mode("never" if mode in ("no_color", "ascii") else "always")
    theme_tok = set_theme_mode("light" if mode == "light" else "dark")
    try:
        console, stream = _make_recording_console(width, height, mode)
        case.render(console, theme, width, height, workspace)
        plain = console.export_text(clear=False)
        svg_theme = SVG_LIGHT_TERMINAL if mode == "light" else SVG_DARK_TERMINAL
        svg = console.export_svg(title=f"narwhal-{case.name}", theme=svg_theme, clear=False)
        return RenderedSnapshot(raw_output=stream.getvalue(), plain_text=plain, svg=svg)
    finally:
        reset_theme_mode(theme_tok)
        reset_color_mode(color_tok)


def _sample_router_state() -> dict[str, Any]:
    return {
        "pools": {"prefill": ["n1", "n2"], "decode": ["n3", "n4"]},
        "resident": {
            "n1": {"prefill": 2, "decode": 0},
            "n2": {"prefill": 1, "decode": 0},
            "n3": {"prefill": 0, "decode": 3},
            "n4": {"prefill": 0, "decode": 1},
        },
        "load": {"n1": 0.45, "n2": 0.25, "n3": 0.78, "n4": 0.31},
        "residency": {"n1": 12, "n2": 8, "n3": 19, "n4": 6},
        "slo": {"ttft_s": 0.50, "tpot_s": 0.04},
        "min_prefill": 1,
        "min_decode": 1,
        "served": 42,
        "slo_met": 40,
        "demand_evidence": {"arrivals": 28},
        "ha": {"role": "primary", "epoch": 7, "holder": "router-0", "blocked": False},
        "flips": [{"iid": "n2", "to": "prefill"}, {"iid": "n3", "to": "decode"}],
        "control": {
            "advisory": False,
            "decisions": 11,
            "flips": {"n2": 1, "n3": 1},
            "flips_refused": 0,
            "flip_inflight": False,
            "last_decision": {
                "result": "held",
                "applied": False,
                "by": "controller",
                "prefill": 2,
                "decode": 2,
                "current_prefill": 2,
                "current_decode": 2,
                "reason": "balanced_slo",
                "projected_ttft_s": 0.22,
                "candidate_projected_ttft_s": 0.22,
                "projected_ttft_improvement_s": 0.0,
                "current_decode_ratio": 0.55,
                "candidate_decode_ratio": 0.55,
                "evidence_arrivals": 28,
                "evidence_required_arrivals": 10,
                "evidence_span_s": 12.0,
                "evidence_required_span_s": 5.0,
                "decode_capacity_safe": True,
                "role_floors_safe": True,
                "source_pressure_safe": True,
                "evidence_blocked_gate": None,
            },
        },
    }


def _sample_metrics(step: int) -> str:
    served = 36 + step * 6
    met = 35 + step * 5
    tokens = 360 + step * 120
    return (
        f"narwhal_served_total {served}\n"
        f"narwhal_slo_met_total {met}\n"
        f"narwhal_output_tokens_total {tokens}\n"
        "narwhal_failed_total 0\n"
        f'narwhal_ttft_seconds_bucket{{le="0.25"}} {served}\n'
        f'narwhal_ttft_seconds_bucket{{le="+Inf"}} {served}\n'
        f'narwhal_tpot_seconds_bucket{{le="0.03"}} {served}\n'
        f'narwhal_tpot_seconds_bucket{{le="+Inf"}} {served}\n'
    )


def _prepare_fixture_workspace(base: Path) -> Path:
    ws = base / "snapshot_ws"
    if ws.exists():
        return ws
    ws.mkdir(parents=True)
    (ws / "narwhal-fleet.yaml").write_text(
        "apiVersion: narwhal-inference.com/v1alpha1\n"
        "kind: NarwhalFleet\n"
        "metadata:\n"
        "  name: prod-fleet\n"
        "spec:\n"
        "  ssh:\n"
        "    hosts:\n"
        "    - name: host-1\n"
        "      destination: deploy@192.0.2.10\n",
        encoding="utf-8",
    )
    run_dir = ws / ".narwhal" / "runs" / "prod-fleet"
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(
        json.dumps({"target": "ssh", "stages": {}}),
        encoding="utf-8",
    )
    bad_dir = ws / "invalid"
    bad_dir.mkdir()
    (bad_dir / "narwhal-fleet.yaml").write_text(
        "apiVersion: narwhal-inference.com/v1alpha1\n"
        "kind: NarwhalFleet\n"
        "metadata:\n"
        "  name: broken\n"
        "spec:\n"
        "  routerToken: SuperSecretSnapshotToken99\n"
        "  unknownSnapshotField: 42\n",
        encoding="utf-8",
    )
    journal_dir = ws / "journal_run"
    journal_dir.mkdir()
    rows = [
        {
            "rid": "req-0001aaaa",
            "terminal": "completed",
            "input_len": 256,
            "output_len": 64,
            "ttft_s": 0.14,
            "tpot_s": 0.022,
            "prefill_iid": "n1",
            "decode_iid": "n3",
            "placed_cached_tokens": 128,
            "slo_ttft_s": 0.50,
            "slo_tpot_s": 0.04,
            "ttft_met": True,
            "tpot_met": True,
        },
        {
            "rid": "req-0002bbbb",
            "terminal": "completed",
            "input_len": 512,
            "output_len": 96,
            "ttft_s": 0.19,
            "tpot_s": 0.025,
            "prefill_iid": "n2",
            "decode_iid": "n4",
            "placed_cached_tokens": 256,
            "slo_ttft_s": 0.50,
            "slo_tpot_s": 0.04,
            "ttft_met": True,
            "tpot_met": True,
        },
    ]
    (journal_dir / "journal.jsonl").write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n",
        encoding="utf-8",
    )
    return ws


def _render_welcome_case(
    console: Console, theme: NarwhalTheme, width: int, _height: int, ws: Path
) -> None:
    console.print(
        build_welcome(
            cwd=ws,
            theme=theme,
            width=width,
            ascii_only=bool(console.options.ascii_only),
        )
    )


def _render_root_help_case(
    console: Console, theme: NarwhalTheme, _width: int, _height: int, _ws: Path
) -> None:
    console.print(build_help_renderable(command.build_parser(), theme=theme))


def _render_fleet_help_case(
    console: Console, theme: NarwhalTheme, _width: int, _height: int, _ws: Path
) -> None:
    root = NarwhalArgumentParser(prog="narwhal")
    subparsers = root.add_subparsers(dest="command", required=True)
    fleet_cli.add_commands(subparsers)
    fleet_parser = subparsers.choices["fleet"]
    console.print(build_help_renderable(fleet_parser, theme=theme))


def _render_diagnostics_case(
    console: Console, theme: NarwhalTheme, width: int, _height: int, ws: Path
) -> None:
    bad_yaml = ws / "invalid" / "narwhal-fleet.yaml"
    console.print(
        build_diagnostic_renderable(
            command="narwhal",
            operation="deploy plan",
            detail="unknown spec key 'unknownSnapshotField'",
            source_path=bad_yaml,
            theme=theme,
            width=width,
            ascii_only=bool(console.options.ascii_only),
        )
    )


def _render_stepper_case(
    console: Console, theme: NarwhalTheme, _width: int, _height: int, _ws: Path
) -> None:
    def steps_fn(values: Any) -> list[Step]:
        base = [
            Step(
                key="target",
                title="Target",
                kind="choice",
                options=("local", "ssh", "kubernetes"),
                notes=("Choose where this Narwhal fleet runs.",),
            )
        ]
        if values.get("target") == "local":
            base.append(
                Step(
                    key="template",
                    title="Dev template",
                    kind="choice",
                    options=("reference-v1.json", "direct-ernie45-03b-v1.json"),
                    notes=("Select the local template and engine count.",),
                )
            )
        return base

    probe_console = Console(
        file=io.StringIO(),
        width=console.width,
        height=console.size.height,
        no_color=console.no_color,
        color_system=None,
        legacy_windows=bool(console.options.ascii_only),
    )
    stepper = FramelessStepper(
        probe_console,
        KeyStream(["ENTER", "ESC"]),
        steps_fn,
        heading="narwhal deploy init",
        theme=theme,
    )
    stepper.run()
    stepper.console = console
    console.print(stepper.frame())


def _build_watch_frames() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    state_a = {
        **_sample_router_state(),
        "pools": {"prefill": ["n1"], "decode": ["n2", "n3", "n4"]},
    }
    state_b = _sample_router_state()
    s0 = dev_watch.parse(0.0, state_a, _sample_metrics(0), "http://127.0.0.1:18000")
    s1 = dev_watch.parse(5.0, state_a, _sample_metrics(1), "http://127.0.0.1:18000")
    s2 = dev_watch.parse(10.0, state_b, _sample_metrics(2), "http://127.0.0.1:18000")
    frame_prev = dev_watch.view(s0, s1)
    frame_curr = dev_watch.view(s1, s2)
    return frame_curr, [frame_prev]


def _render_watch_case(
    console: Console, theme: NarwhalTheme, width: int, height: int, _ws: Path
) -> None:
    shown, history = _build_watch_frames()
    ctx = dev_watch.Context(
        instance=Path("runs/dev"),
        router="http://127.0.0.1:18000",
        model="demo-model",
        slots=4,
        interval=1.0,
        ttft_slo_s=0.50,
        tpot_slo_s=0.04,
    )
    console.print(
        dev_watch.panel(
            shown,
            ctx,
            history,
            switched={"n2"},
            ages=[4.0, 9.0],
            emblem=width >= 80,
            max_height=height,
            interactive=True,
            theme=theme,
            no_color=theme.no_color,
        )
    )


def _render_demo_case(
    console: Console, theme: NarwhalTheme, width: int, height: int, _ws: Path
) -> None:
    shown, history = _build_watch_frames()
    ctx = dev_watch.Context(
        instance=Path("runs/dev"),
        router="http://127.0.0.1:18000",
        model="demo-model",
        slots=4,
        interval=1.0,
        ttft_slo_s=0.50,
        tpot_slo_s=0.04,
    )
    load = dev_demo.Load(
        "http://127.0.0.1:18000",
        "demo-model",
        {},
        seconds=30.0,
        concurrency=4,
        clock=lambda: 12.0,
    )
    load.current = load.phases[0]
    load.current.started = 2.0
    load.current.requests = 16
    console.print(
        dev_watch.panel(
            shown,
            ctx,
            history,
            emblem=width >= 80,
            title="narwhal dev demo",
            max_height=height,
            workload=load.progress(),
            theme=theme,
            no_color=theme.no_color,
        )
    )


def _render_ask_case(
    console: Console, theme: NarwhalTheme, width: int, _height: int, _ws: Path
) -> None:
    ascii_only = bool(console.options.ascii_only)
    result = {
        "reply": (
            "## KV Cache Handoff\n\n"
            "- Prefill computes prompt KV blocks\n"
            "- Decode streams output tokens"
        ),
        "engines": {"prefill": "n1", "decode": "n3"},
        "ttft_s": 0.142,
        "tokens_per_second": 64.5,
        "output_tokens": 28,
        "prefix_cache": {"cached_tokens": 64, "prompt_tokens": 128, "hit_rate": 0.5},
    }
    reasoning = render_reasoning_block(
        "Inspecting prefix-cache residency on n1 before transferring KV blocks to decode n3.",
        1.4,
        18,
        active=False,
        expanded=True,
        interactive=True,
        width=width,
        ascii_only=ascii_only,
        theme=theme,
    )
    reply_md = render_markdown_reply(str(result["reply"]), theme=theme)
    split_view = render_split_summary(
        state=_sample_router_state(),
        router="http://127.0.0.1:18000",
        last_result=result,
        ascii_only=ascii_only,
        theme=theme,
    )
    console.print(Group(reasoning, Text(""), reply_md, Text(""), split_view))
    dev_cli.print_ask_footer(
        result,
        {"wrote": True, "ended_nl": True},
        console=console,
    )


def _build_roll_view(console: Console) -> progress.View:
    stages, instances = progress.roll_stages(
        engine_roll=True,
        release_roll=True,
        paired_routers=True,
        host_ids=["host-1", "host-2"],
        engine_ids=["n1", "n2", "n3", "n4"],
        engine_roles=["engine-1", "engine-2", "engine-3", "engine-4"],
    )
    ticks = 118.0
    view = progress.View(
        console,
        title="narwhal deploy roll",
        concurrency=2,
        now=lambda: ticks,
        refresh_per_second=0,
        animated=True,
        frameless=True,
    )
    view.began = 100.0
    view.begin(stages, {"run_id": "a1b2c3d4e5f60718", "stages": {}}, instances)
    for prep in ("router-precheck", "release-images", "candidate-inspect"):
        view.stage(prep, instances[prep])
        for inst in instances[prep]:
            view.started(prep, inst, 1)
            view.passed(prep, inst)
    view.stage("canary-drain", ["prefill", "decode"])
    view.started("canary-drain", "prefill", 1)
    view.passed("canary-drain", "prefill")
    view.started("canary-drain", "decode", 1)
    view.activity("host-2: draining active decode requests on engine-3")
    return view


def _render_deploy_roll_live_case(
    console: Console, _theme: NarwhalTheme, _width: int, _height: int, _ws: Path
) -> None:
    view = _build_roll_view(console)
    console.print(view.frame())


def _render_deploy_roll_summary_case(
    console: Console, _theme: NarwhalTheme, _width: int, _height: int, _ws: Path
) -> None:
    stages, instances = progress.roll_stages(
        engine_roll=True,
        release_roll=False,
        paired_routers=False,
        host_ids=["host-1"],
        engine_ids=["n1", "n2"],
        engine_roles=["engine-1", "engine-2"],
    )
    view = progress.View(
        console,
        title="narwhal deploy roll",
        now=lambda: 124.0,
        refresh_per_second=0,
        animated=True,
        frameless=True,
    )
    view.began = 100.0
    view.begin(stages, {"run_id": "a1b2c3d4e5f60718", "stages": {}}, instances)
    for st in stages:
        view.stage(st.name, instances[st.name])
        for inst in instances[st.name]:
            view.started(st.name, inst, 1)
            view.passed(st.name, inst)
    view.succeeded(
        "Rolled prod-fleet",
        [("Engines", "2 upgraded"), ("Router", "http://127.0.0.1:18000")],
        ["narwhal fleet status  # Verify active fleet placement"],
    )


def _build_fleet_console(
    console: Console,
    theme: NarwhalTheme,
    ws: Path,
    *,
    tab: int,
    palette_open: bool = False,
) -> fleet_console.FleetConsole:
    step = 0

    def fetch_watch() -> tuple[dict[str, Any], str]:
        nonlocal step
        step += 1
        return _sample_router_state(), _sample_metrics(step)

    def fetch_logs(limit: int) -> tuple[list[LogLine], str | None]:
        rows = [
            LogLine("router-0", "router", "2026-04-01T12:00:01Z", f"routed request {idx}")
            for idx in range(1, min(limit, 6) + 1)
        ]
        return rows, None

    journal_dir = ws / "journal_run"

    def fetch_journal(limit: int) -> dict[str, Any]:
        return fleet_console.read_local_journal_snapshot(journal_dir, limit)

    session = fleet_console.ConsoleSession(
        target="local",
        router=lambda: "http://127.0.0.1:18000",
        fetch_watch=fetch_watch,
        fetch_logs=fetch_logs,
        fetch_journal=fetch_journal,
        send_ask=lambda _m, _t, _ot, _or: {},
        model="demo-model",
        instance=journal_dir,
        slots=4,
        interval=1.0,
        ttft_slo_s=0.50,
        tpot_slo_s=0.04,
    )
    clock_times = iter([10.0, 15.0, 20.0, 25.0])
    fc = fleet_console.FleetConsole(
        session,
        console=console,
        clock=lambda: next(clock_times, 25.0),
        sleep=lambda _s: None,
        theme=theme,
        no_color=theme.no_color,
    )
    fc.poll_watch()
    fc.poll_watch()
    if tab == 2:
        fc.handle_key("3", None)
    elif tab == 3:
        fc.handle_key("4", None)
    elif tab == 4:
        fc.active_tab = 4
        fc.ask_exchanges.append(
            fleet_console.AskExchange(
                prompt="Explain active split.",
                turn=TurnRecord(
                    reasoning="Checking prefill and decode pools.",
                    reasoning_seconds=0.8,
                    reasoning_tokens=9,
                    reply="Two prefill and two decode engines are serving.",
                    expanded=False,
                ),
                result={
                    "engines": {"prefill": "n1", "decode": "n3"},
                    "ttft_s": 0.14,
                    "tokens_per_second": 52.0,
                    "prefix_cache": {"cached_tokens": 64, "prompt_tokens": 128},
                },
            )
        )
    else:
        fc.active_tab = tab
    if palette_open:
        fc.handle_key("/", None)
    return fc


def _make_console_renderer(
    tab: int, *, palette_open: bool = False
) -> Callable[[Console, NarwhalTheme, int, int, Path], None]:
    def _render(console: Console, theme: NarwhalTheme, width: int, height: int, ws: Path) -> None:
        fc = _build_fleet_console(console, theme, ws, tab=tab, palette_open=palette_open)
        console.print(fc.render_frame(width=width, height=height))

    return _render


VIEW_CASES: tuple[ViewCase, ...] = (
    ViewCase(
        name="welcome",
        is_dashboard=False,
        landmarks=("Narwhal", "Command families", "Get started", "narwhal-fleet.yaml"),
        no_color_badges=(),
        render=_render_welcome_case,
    ),
    ViewCase(
        name="help_root",
        is_dashboard=False,
        landmarks=("usage:", "Setup", "Deploy", "Examples", "Installed commands:"),
        no_color_badges=(),
        render=_render_root_help_case,
    ),
    ViewCase(
        name="help_fleet",
        is_dashboard=False,
        landmarks=("usage:", "Inspect & Traffic", "Placement & Lifecycle", "Examples"),
        no_color_badges=(),
        render=_render_fleet_help_case,
    ),
    ViewCase(
        name="diagnostics",
        is_dashboard=False,
        landmarks=("narwhal: deploy plan:", "unknownSnapshotField", "^", "Fix:", "Docs:"),
        no_color_badges=(),
        render=_render_diagnostics_case,
    ),
    ViewCase(
        name="deploy_init_stepper",
        is_dashboard=False,
        landmarks=("narwhal deploy init", "Target", "local", "Dev template", "Enter confirm"),
        no_color_badges=(),
        render=_render_stepper_case,
    ),
    ViewCase(
        name="watch",
        is_dashboard=True,
        landmarks=("2 prefill", "2 decode", "time to first token", "role switches"),
        no_color_badges=("[2 prefill][2 decode]", "[prefill]", "[decode]", "P", "D"),
        render=_render_watch_case,
    ),
    ViewCase(
        name="dev_demo",
        is_dashboard=True,
        landmarks=("narwhal dev demo", "2 prefill", "2 decode", "long replies"),
        no_color_badges=("[2 prefill][2 decode]", "[prefill]", "[decode]"),
        render=_render_demo_case,
    ),
    ViewCase(
        name="ask",
        is_dashboard=False,
        landmarks=("Thought for 1.4 s (18 tokens)", "KV Cache Handoff", "64/128 (50%)"),
        no_color_badges=("[2 prefill][2 decode]",),
        render=_render_ask_case,
    ),
    ViewCase(
        name="deploy_roll_live",
        is_dashboard=False,
        landmarks=("narwhal deploy roll", "1 Validate and prepare", "canary-drain"),
        no_color_badges=(),
        render=_render_deploy_roll_live_case,
    ),
    ViewCase(
        name="deploy_roll_summary",
        is_dashboard=False,
        landmarks=("Rolled prod-fleet", "2 upgraded", "Next"),
        no_color_badges=(),
        render=_render_deploy_roll_summary_case,
    ),
    ViewCase(
        name="fleet_console_watch",
        is_dashboard=True,
        landmarks=("narwhal fleet console", "1 Watch", "time to first token", "n1"),
        no_color_badges=("[2 prefill][2 decode]", "[1 Watch]", "[prefill]", "[decode]"),
        render=_make_console_renderer(0),
    ),
    ViewCase(
        name="fleet_console_explain",
        is_dashboard=True,
        landmarks=("narwhal fleet console", "2 Explain", "Split 2P:2D", "Split Decision"),
        no_color_badges=("[2 prefill][2 decode]", "[2 Explain]", "[HELD]"),
        render=_make_console_renderer(1),
    ),
    ViewCase(
        name="fleet_console_logs",
        is_dashboard=True,
        landmarks=("narwhal fleet console", "3 Logs", "Redacted logs", "routed request 1"),
        no_color_badges=("[2 prefill][2 decode]", "[3 Logs]"),
        render=_make_console_renderer(2),
    ),
    ViewCase(
        name="fleet_console_journal",
        is_dashboard=True,
        landmarks=("narwhal fleet console", "4 Journal", "TTFT", "n1->n3"),
        no_color_badges=("[2 prefill][2 decode]", "[4 Journal]", "[completed]"),
        render=_make_console_renderer(3),
    ),
    ViewCase(
        name="fleet_console_ask",
        is_dashboard=True,
        landmarks=("narwhal fleet console", "5 Ask", "Explain active split.", "prefill n1"),
        no_color_badges=("[2 prefill][2 decode]", "[5 Ask]"),
        render=_make_console_renderer(4),
    ),
    ViewCase(
        name="fleet_console_palette",
        is_dashboard=True,
        landmarks=("narwhal fleet console", "1 Watch", "Enter execute", "/watch"),
        no_color_badges=("[2 prefill][2 decode]", "[1 Watch]"),
        render=_make_console_renderer(0, palette_open=True),
    ),
)


@pytest.fixture(scope="module")
def snapshot_workspace(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build a shared temporary workspace for terminal snapshot renders."""
    return _prepare_fixture_workspace(tmp_path_factory.mktemp("terminal_snapshots"))


@pytest.mark.parametrize("case", VIEW_CASES, ids=lambda item: item.name)
@pytest.mark.parametrize(("width", "height"), VIEWPORTS, ids=["80x24", "120x36"])
@pytest.mark.parametrize("mode", MODES)
def test_terminal_views_satisfy_layout_theme_ascii_and_deterministic_svg_invariants(
    case: ViewCase,
    width: int,
    height: int,
    mode: str,
    snapshot_workspace: Path,
) -> None:
    first = _execute_render(
        case,
        width=width,
        height=height,
        mode=mode,
        workspace=snapshot_workspace,
    )
    second = _execute_render(
        case,
        width=width,
        height=height,
        mode=mode,
        workspace=snapshot_workspace,
    )

    assert first.plain_text == second.plain_text
    assert first.svg == second.svg

    lines = first.plain_text.rstrip("\n").splitlines()
    assert lines
    for row in lines:
        assert cell_len(row.rstrip("\r\n")) <= width

    if case.is_dashboard:
        assert len(lines) <= height
        assert "┌" not in first.plain_text
        assert "┏" not in first.plain_text
        if mode == "ascii":
            assert first.plain_text.count("╭") == 0
            assert sum(1 for row in lines if row.startswith("+--")) == 2
            assert "| +--" not in first.plain_text
        else:
            assert first.plain_text.count("╭") == 1
    else:
        assert first.plain_text.count("╭") == 0
        assert "┌" not in first.plain_text
        assert "┏" not in first.plain_text
        assert "+--" not in first.plain_text

    for landmark in case.landmarks:
        assert landmark in first.plain_text

    if case.name == "diagnostics":
        assert "SuperSecretSnapshotToken99" not in first.plain_text
        assert "SuperSecretSnapshotToken99" not in first.svg

    if mode == "no_color":
        assert ANSI_CSI_RE.search(first.raw_output) is None
        for badge in case.no_color_badges:
            assert badge in first.plain_text

    if mode == "ascii":
        assert ANSI_CSI_RE.search(first.raw_output) is None
        assert all(ord(ch) < 128 for ch in first.plain_text)
        for badge in case.no_color_badges:
            assert badge in first.plain_text

    root = ET.fromstring(first.svg)
    assert root.tag.endswith("svg")
    svg_plain = " ".join("".join(root.itertext()).split())
    svg_normalized = svg_plain.replace("\xa0", " ")
    for landmark in case.landmarks:
        assert landmark in svg_normalized


@pytest.mark.parametrize("case", VIEW_CASES, ids=lambda item: item.name)
def test_dark_and_light_svg_exports_reflect_distinct_theme_palettes(
    case: ViewCase,
    snapshot_workspace: Path,
) -> None:
    dark_snap = _execute_render(
        case,
        width=120,
        height=36,
        mode="dark",
        workspace=snapshot_workspace,
    )
    light_snap = _execute_render(
        case,
        width=120,
        height=36,
        mode="light",
        workspace=snapshot_workspace,
    )
    assert dark_snap.svg != light_snap.svg
    assert "#f8fafc" in light_snap.svg.lower()
    assert "#f8fafc" not in dark_snap.svg.lower()


def test_init_wizard_and_turn_stream_renderer_produce_frameless_deterministic_scrollback(
    tmp_path: Path,
) -> None:
    written: list[Path] = []

    def fake_local_writer(
        base: Path,
        _template_name: str,
        _engine_count: int,
        _port_base: int,
        _accelerator: str,
    ) -> Path:
        rel = Path("runs/dev/fleet.yaml")
        full = base / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text("kind: NarwhalFleet\n", encoding="utf-8")
        written.append(full)
        return rel

    wiz_console = Console(
        file=io.StringIO(),
        width=80,
        height=24,
        record=True,
        highlight=False,
        markup=False,
        force_terminal=False,
        color_system="truecolor",
        get_time=lambda: 100.0,
    )
    code = init_wizard.run_init_wizard(
        keys=KeyStream(["ENTER", "ENTER", "ENTER", "ENTER", "ENTER", "ENTER"]),
        cwd=tmp_path,
        console=wiz_console,
        theme=DARK_THEME,
        local_writer=fake_local_writer,
    )
    assert code == 0
    assert len(written) == 1
    wiz_text = wiz_console.export_text(clear=False)
    assert "Wrote " in wiz_text
    assert "Next:" in wiz_text
    assert "╭" not in wiz_text
    assert all(cell_len(line) <= 80 for line in wiz_text.splitlines())
    ET.fromstring(wiz_console.export_svg(title="init-wizard", clear=False))

    ticks = iter([10.0, 10.4, 11.2, 11.5])
    ask_console = Console(
        file=io.StringIO(),
        width=80,
        height=24,
        record=True,
        highlight=False,
        markup=False,
        force_terminal=False,
        color_system="truecolor",
        get_time=lambda: 100.0,
    )
    with TurnStreamRenderer(
        ask_console,
        clock=lambda: next(ticks, 11.5),
        interactive_keys=True,
        initial_expanded=True,
    ) as renderer:
        renderer.on_reasoning("Evaluating KV transfer budget.")
        renderer.on_text("Prefill and decode pools are balanced.")
        record = renderer.finish()
    assert record.expanded is True
    ask_text = ask_console.export_text(clear=False)
    assert "Evaluating KV transfer budget." in ask_text
    assert "Prefill and decode pools are balanced." in ask_text
    assert "╭" not in ask_text
    assert all(cell_len(line) <= 80 for line in ask_text.splitlines())
    ET.fromstring(
        ask_console.export_svg(title="turn-stream", theme=SVG_LIGHT_TERMINAL, clear=False)
    )
