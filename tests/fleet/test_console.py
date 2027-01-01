"""Tests for the single-panel tabbed `narwhal fleet console` operator view."""

from __future__ import annotations

import contextlib
import io
import json
import re
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console

from narwhal import command_results as results
from narwhal.deployment.logs import LogLine
from narwhal.fleet import ask as fleet_ask
from narwhal.fleet import cli as fleet_cli
from narwhal.fleet import console as fleet_console
from narwhal.terminal.console import (
    DARK_THEME,
    LIGHT_THEME,
    NO_COLOR_THEME,
    reset_color_mode,
    reset_theme_mode,
    set_color_mode,
    set_theme_mode,
)
from narwhal.terminal.help_formatter import NarwhalArgumentParser
from narwhal.terminal.keys import KeyStream


class _FakeTTYOut(io.StringIO):
    def isatty(self) -> bool:
        return True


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
    served = 40 + step * 4
    met = 38 + step * 4
    tokens = 400 + step * 80
    return (
        f"narwhal_served_total {served}\n"
        f"narwhal_slo_met_total {met}\n"
        f"narwhal_output_tokens_total {tokens}\n"
        "narwhal_failed_total 0\n"
        'narwhal_ttft_seconds_bucket{le="0.25"} '
        f"{served}\n"
        'narwhal_ttft_seconds_bucket{le="+Inf"} '
        f"{served}\n"
        'narwhal_tpot_seconds_bucket{le="0.03"} '
        f"{served}\n"
        'narwhal_tpot_seconds_bucket{le="+Inf"} '
        f"{served}\n"
    )


def _make_fake_session(
    *,
    journal_path: Path | None = None,
    ask_calls: list[list[dict[str, str]]] | None = None,
) -> fleet_console.ConsoleSession:
    counter = 0

    def fetch_watch() -> tuple[dict[str, Any], str]:
        nonlocal counter
        counter += 1
        return _sample_router_state(), _sample_metrics(counter)

    def fetch_logs(limit: int) -> tuple[list[LogLine], str | None]:
        lines = [
            LogLine("router-0", "router", "2026-04-01T12:00:01Z", f"accepted request {idx}")
            for idx in range(1, min(limit, 8) + 1)
        ]
        return lines, None

    def fetch_journal(limit: int) -> dict[str, Any]:
        if journal_path is not None:
            return fleet_console.read_local_journal_snapshot(journal_path.parent, limit)
        return {
            "mode": "fallback",
            "summary": None,
            "rows": [],
            "note": "Remote request journal is not mounted locally. Showing live router telemetry.",
        }

    def send_ask(
        messages: list[dict[str, str]],
        max_tokens: int,
        on_text: Any,
        on_reasoning: Any,
    ) -> dict[str, Any]:
        _ = max_tokens
        if ask_calls is not None:
            ask_calls.append(list(messages))
        if on_reasoning is not None:
            on_reasoning("Evaluating KV handoff ")
            on_reasoning("across prefill and decode pools.")
        if on_text is not None:
            on_text("# Answer Heading\n")
            on_text("Disaggregated prefill and decode ready.")
        return {
            "status": "answered",
            "router": "http://127.0.0.1:18000",
            "model": "demo-model",
            "reply": "# Answer Heading\nDisaggregated prefill and decode ready.",
            "ttft_s": 0.14,
            "output_tokens": 12,
            "tokens_per_second": 52.5,
            "engines": {"prefill": "n1", "decode": "n3"},
            "prefix_cache": {"cached_tokens": 64, "prompt_tokens": 128, "hit_rate": 0.5},
            "reasoning": "Evaluating KV handoff across prefill and decode pools.",
            "reasoning_tokens": 9,
            "reasoning_seconds": 0.4,
        }

    return fleet_console.ConsoleSession(
        target="ssh",
        router=lambda: "http://127.0.0.1:18000",
        fetch_watch=fetch_watch,
        fetch_logs=fetch_logs,
        fetch_journal=fetch_journal,
        send_ask=send_ask,
        model="demo-model",
        interval=1.0,
    )


def _render_to_string(
    app: fleet_console.FleetConsole,
    *,
    width: int = 120,
    height: int = 36,
    no_color: bool = False,
) -> str:
    buf = io.StringIO()
    probe = Console(
        file=buf,
        width=width,
        height=height,
        force_terminal=not no_color,
        no_color=no_color,
        color_system=None if no_color else "truecolor",
        highlight=False,
        markup=False,
    )
    probe.print(app.render_frame(width=width, height=height))
    return buf.getvalue()


def test_console_all_five_tabs_tab_backtab_and_zero_nested_boxes(tmp_path: Path):
    journal_file = tmp_path / "journal.jsonl"
    journal_file.write_text(
        json.dumps(
            {
                "rid": "req-1001",
                "terminal": "completed",
                "input_len": 256,
                "output_len": 64,
                "ttft_s": 0.18,
                "tpot_s": 0.025,
                "duration_s": 1.78,
                "prefill_iid": "n1",
                "decode_iid": "n3",
                "cache_placement": {"placed_cached_tokens": 128},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    session = _make_fake_session(journal_path=journal_file)
    app = fleet_console.FleetConsole(session, clock=lambda: 10.0)
    app.poll_watch()
    app.poll_watch()

    for key, expected_idx, marker in (
        ("1", 0, "time to first token"),
        ("2", 1, "balanced_slo"),
        ("3", 2, "accepted request 1"),
        ("4", 3, "req-1001"),
        ("5", 4, "compose a prompt"),
        ("TAB", 0, "output tokens per second"),
        ("BACKTAB", 4, "ask (Enter/i)>"),
    ):
        assert app.handle_key(key) is False
        assert app.active_tab == expected_idx
        rendered = _render_to_string(app, width=120, height=36)
        assert rendered.count("╭") == 1
        assert "┌" not in rendered
        assert "┏" not in rendered
        assert marker in rendered


def test_console_up_down_updates_two_line_selected_engine_footer():
    session = _make_fake_session()
    app = fleet_console.FleetConsole(session, clock=lambda: 5.0)
    app.poll_watch()

    first_frame = _render_to_string(app, width=120, height=36, no_color=True)
    assert "> n1  [prefill]" in first_frame
    assert "in-flight 2P/0D" in first_frame
    assert "cache 12" in first_frame

    app.handle_key("DOWN")
    app.handle_key("DOWN")
    third_frame = _render_to_string(app, width=120, height=36, no_color=True)
    assert app.selected_engine_id == "n3"
    assert "> n3  [decode]" in third_frame
    assert "in-flight 0P/3D" in third_frame
    assert "load 0.78" in third_frame
    assert "cache 19" in third_frame

    app.handle_key("UP")
    assert app.selected_engine_id == "n2"


def test_console_command_palette_switches_tabs_selects_engine_filters_and_escapes():
    session = _make_fake_session()
    out = _FakeTTYOut()
    keys = KeyStream(
        [
            "/",
            *"/explain",
            "ENTER",
            "/",
            *"logs",
            "ENTER",
            "/",
            *"/journal",
            "ENTER",
            "/",
            *"/ask",
            "ENTER",
            "/",
            *"/watch",
            "ENTER",
            "/",
            *"/engine n4",
            "ENTER",
            "/",
            *"decode",
            "ENTER",
            "ESC",
            "/",
            *"aborted",
            "ESC",
            "q",
        ]
    )
    app = fleet_console.FleetConsole(session, out=out, keys=keys, clock=lambda: 20.0)
    assert app.run() == 0
    assert app.active_tab == 0
    assert app.palette_active is False
    assert app.filter_query == ""
    assert app.selected_engine_id == "n4"
    rendered = out.getvalue()
    assert "balanced_slo" in rendered
    assert "Remote request journal is not mounted locally" in rendered


def test_console_ask_tab_sanitizes_paste_edits_cjk_and_streams_reasoning_and_legs():
    ask_calls: list[list[dict[str, str]]] = []
    session = _make_fake_session(ask_calls=ask_calls)
    out = _FakeTTYOut()
    keys = KeyStream(
        [
            "5",
            "ENTER",
            "PASTE:Hello\x07\n世界x!",
            "LEFT",
            "BACKSPACE",
            "ENTER",
            "\x0f",
            "ESC",
            "1",
            "q",
        ]
    )
    app = fleet_console.FleetConsole(session, out=out, keys=keys, clock=lambda: 30.0)
    assert app.run() == 0
    assert app.active_tab == 0

    assert len(ask_calls) == 1
    assert ask_calls[0] == [{"role": "user", "content": "Hello 世界!"}]
    assert app.handle_key("5", None) is False
    frame = _render_to_string(app, width=120, height=36)
    plain_frame = re.sub(r"\x1b\[[0-9;]*m", "", frame)
    assert frame.count("╭") == 1
    assert "┌" not in frame
    assert "┏" not in frame
    assert "⎿" in plain_frame
    assert "Evaluating KV handoff" in plain_frame
    assert "Disaggregated prefill and decode ready." in plain_frame
    assert "prefill n1 → decode n3" in plain_frame
    assert "cache 64/128 (50%)" in plain_frame


@pytest.mark.parametrize(("width", "height"), [(80, 24), (120, 36)])
@pytest.mark.parametrize(
    ("theme_obj", "no_color_flag"),
    [
        (DARK_THEME, False),
        (LIGHT_THEME, False),
        (NO_COLOR_THEME, True),
    ],
)
def test_console_viewports_80x24_120x36_themes_and_no_color(
    monkeypatch, width, height, theme_obj, no_color_flag
):
    if no_color_flag:
        monkeypatch.setenv("NO_COLOR", "1")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)
    color_tok = set_color_mode("never" if no_color_flag else "always")
    theme_tok = set_theme_mode("light" if theme_obj is LIGHT_THEME else "dark")
    try:
        session = _make_fake_session()
        app = fleet_console.FleetConsole(
            session,
            theme=theme_obj,
            no_color=no_color_flag,
            clock=lambda: 40.0,
        )
        app.poll_watch()
        app.poll_watch()

        for tab_idx in range(len(fleet_console.TABS)):
            app.handle_key(str(tab_idx + 1), None)
            rendered = _render_to_string(
                app,
                width=width,
                height=height,
                no_color=no_color_flag,
            )
            lines = [ln for ln in rendered.splitlines() if ln.strip()]
            assert len(lines) <= height
            assert rendered.count("╭") == 1
            assert "┌" not in rendered
            if no_color_flag:
                assert not re.search(r"\x1b\[[0-9;]*m", rendered)
                assert "[2 prefill][2 decode]" in rendered
                expected_tab = f"[{tab_idx + 1} {fleet_console.TABS[tab_idx][1]}]"
                assert expected_tab in rendered
                if tab_idx == 0:
                    assert "PP" in rendered or "P" in rendered
                    assert "DD" in rendered or "D" in rendered
    finally:
        reset_theme_mode(theme_tok)
        reset_color_mode(color_tok)


@pytest.mark.parametrize(
    "eof_sequence",
    [
        ["2", "3"],
        ["/", "e", "x", "p"],
        ["5", "i", "h", "e", "l", "l", "o"],
        [],
    ],
    ids=["watch-nav-eof", "palette-eof", "ask-composer-eof", "immediate-eof"],
)
def test_console_exits_cleanly_on_keystream_eof_in_every_mode(eof_sequence):
    session = _make_fake_session()
    out = _FakeTTYOut()
    app = fleet_console.FleetConsole(
        session,
        out=out,
        keys=KeyStream(eof_sequence),
        clock=lambda: 50.0,
    )
    assert app.run() == 0


def test_run_console_rejects_json_format_with_exit_code_two(capsys):
    parser = NarwhalArgumentParser(prog="narwhal")
    subs = parser.add_subparsers(dest="action", required=True)
    fleet_console.add_console_parser(subs)

    args = parser.parse_args(["console", "--format", "json"])
    assert fleet_console.run_console(args) == 2
    assert "without --format json" in capsys.readouterr().err

    def invoke_cb(argv: list[str]) -> int:
        parsed = parser.parse_args(argv)
        return fleet_console.run_console(parsed)

    code = results.invoke("narwhal", ["console", "--format", "json"], invoke_cb)
    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["exit_code"] == 2
    assert payload["status"] == "invalid_input"


def test_run_console_reuses_one_ssh_tunnel_across_watch_explain_and_ask(
    tmp_path: Path, monkeypatch
):
    parser = NarwhalArgumentParser(prog="narwhal")
    subs = parser.add_subparsers(dest="action", required=True)
    fleet_console.add_console_parser(subs)

    from narwhal.files import write_private

    monkeypatch.chdir(tmp_path)
    layout_yaml = Path(__file__).resolve().parents[2] / "deploy/layouts/ssh/fleet.yaml"
    fleet_file = tmp_path / "narwhal-fleet.yaml"
    fleet_file.write_text(layout_yaml.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "ssh.known_hosts").write_text(
        "host-a ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIA==\n", encoding="utf-8"
    )
    write_private(
        tmp_path / "narwhal-fleet-secrets.yaml",
        f"routerToken: {'ab' * 32}\nattestationKey: {'cd' * 32}\nengineKey: {'ef' * 32}\n".encode(),
    )
    sock_path = tmp_path / "router.sock"

    forward_opens = 0
    seen_sockets: list[Any] = []

    @contextlib.contextmanager
    def fake_forwarded(_env, _logs):
        nonlocal forward_opens
        forward_opens += 1
        yield fleet_cli.Reach(sockets={"http://192.0.2.10:8000": sock_path}, held=())

    class FakeReader:
        def __init__(self, client, check=None):
            self.client = client
            self.check = check
            self.url = "http://192.0.2.10:8000"

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def fetch(self, _url: str):
            return _sample_router_state(), _sample_metrics(1)

    async def fake_ask_remote(urls, **kwargs):
        seen_sockets.append(kwargs.get("sockets"))
        if kwargs.get("on_text"):
            kwargs["on_text"]("tunnel reply")
        return {
            "status": "answered",
            "router": urls[0],
            "model": "served-model",
            "reply": "tunnel reply",
            "ttft_s": 0.1,
            "output_tokens": 2,
            "tokens_per_second": 20.0,
            "engines": {"prefill": "n1", "decode": "n3"},
        }

    monkeypatch.setattr(fleet_cli, "forwarded", fake_forwarded)
    monkeypatch.setattr(fleet_console, "Reader", FakeReader)
    monkeypatch.setattr(fleet_ask, "ask_remote", fake_ask_remote)

    args = parser.parse_args(["console", "--target", "ssh", "--fleet", str(fleet_file)])
    out = _FakeTTYOut()
    keys = KeyStream(["2", "5", "ENTER", *"ping", "ENTER", "1", "q"])
    assert fleet_console.run_console(args, keys=keys, out=out) == 0
    assert forward_opens == 1
    assert seen_sockets == [{"http://192.0.2.10:8000": sock_path}]


def test_run_console_rejects_non_tty_streams_with_exit_code_two(capsys):
    from narwhal import command

    parser = command.build_parser()
    args = parser.parse_args(["fleet", "console", "--router", "http://127.0.0.1:8000"])
    assert fleet_console.run_console(args, stdin=io.StringIO(""), out=io.StringIO()) == 2
    assert "interactive terminal" in capsys.readouterr().err


def test_console_logs_tab_strips_escape_sequences():
    def bad_logs(_limit: int):
        return (
            [
                LogLine(
                    "router\x1b]9;pwn\x07",
                    "router",
                    "2026-04-01T12:00:01Z",
                    "hello\x1b[2J\x9cworld",
                )
            ],
            None,
        )

    session = _make_fake_session()
    session.fetch_logs = bad_logs
    app = fleet_console.FleetConsole(session, clock=lambda: 50.0)
    app.poll_watch()
    app.handle_key("3", None)
    rendered = _render_to_string(app, width=100, height=28, no_color=True)
    assert "\x1b" not in rendered
    assert "\x9c" not in rendered
    assert "hello[2Jworld" in rendered


def test_run_console_rejects_non_positive_tail_and_max_tokens(capsys):
    from narwhal import command

    parser = command.build_parser()
    for bad_flag in ("--tail", "--max-tokens"):
        args = parser.parse_args(
            ["fleet", "console", "--router", "http://127.0.0.1:8000", bad_flag, "0"]
        )
        assert fleet_console.run_console(args, keys=KeyStream(["q"]), out=_FakeTTYOut()) == 2
        assert bad_flag in capsys.readouterr().err


def test_cli_blast_radius_confirmations_and_yes_bypasses(tmp_path: Path, fleet, monkeypatch):
    import functools

    import httpx

    from narwhal import command
    from narwhal.dev import deploy_commands
    from narwhal.fleet.routers import RouterClient

    class _TTYIn(io.StringIO):
        def isatty(self) -> bool:
            return True

    parser = command.build_parser()
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", "a" * 64)

    router_requests: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        router_requests.append(f"{req.method} {req.url.path}")
        return fleet.handle(req)

    monkeypatch.setattr(
        fleet_cli,
        "RouterClient",
        functools.partial(RouterClient, transport=httpx.MockTransport(handler), retry_s=0),
    )
    monkeypatch.setattr("sys.stdin", _TTYIn("n\n"))
    monkeypatch.setattr("sys.stdout", _FakeTTYOut())

    holder_url = fleet.urls[0]
    declined = parser.parse_args(["fleet", "drain", "--wave", "--router", holder_url])
    assert fleet_cli.run(declined) == 130
    assert router_requests == []

    bypassed = parser.parse_args(["fleet", "drain", "--wave", "--yes", "--router", holder_url])
    assert fleet_cli.run(bypassed) == 0
    assert any("drain" in item for item in router_requests)
    count_after_wave = len(router_requests)

    monkeypatch.setattr("sys.stdin", _TTYIn("n\n"))
    monkeypatch.setattr("sys.stdout", _FakeTTYOut())
    remove_declined = parser.parse_args(["fleet", "remove", "n1", "--router", holder_url])
    assert fleet_cli.run(remove_declined) == 130
    assert len(router_requests) == count_after_wave

    fleet_yaml = tmp_path / "narwhal-fleet.yaml"
    fleet_yaml.write_text("kind: NarwhalFleet\n", encoding="utf-8")
    run_dir = tmp_path / "run-ssh"
    run_dir.mkdir()
    monkeypatch.setattr("sys.stdin", _TTYIn("n\n"))
    monkeypatch.setattr("sys.stdout", _FakeTTYOut())
    restart_declined = parser.parse_args(
        [
            "fleet",
            "restart",
            "--role",
            "router",
            "--allow-outage",
            "--fleet",
            str(fleet_yaml),
            "--run",
            str(run_dir),
        ]
    )
    assert fleet_cli.run(restart_declined) == 130
    assert len(router_requests) == count_after_wave

    local_run = tmp_path / "local-dev"
    local_run.mkdir()
    (local_run / "instance.json").write_text("{}", encoding="utf-8")
    down_calls = 0

    def fake_local_down(_root: Path, *, delete: bool = False, on_progress=None):
        nonlocal down_calls
        _ = (delete, on_progress)
        down_calls += 1
        return {"status": "removed", "run": str(local_run), "stopped": []}

    monkeypatch.setattr(deploy_commands.local_target, "down", fake_local_down)
    monkeypatch.setattr(deploy_commands.local_target, "check_deletable", lambda _root: None)

    monkeypatch.setattr("sys.stdin", _TTYIn("n\n"))
    monkeypatch.setattr("sys.stdout", _FakeTTYOut())
    down_declined = parser.parse_args(
        ["deploy", "down", "--target", "local", "--run", str(local_run), "--delete"]
    )
    assert deploy_commands.local_command(down_declined) == 130
    assert down_calls == 0

    down_yes = parser.parse_args(
        ["deploy", "down", "--target", "local", "--run", str(local_run), "--delete", "--yes"]
    )
    assert deploy_commands.local_command(down_yes) == 0
    assert down_calls == 1


def test_console_renders_cordoned_warm_standby_and_autoscaling_advisory_in_color_and_no_color():
    state = {
        **_sample_router_state(),
        "cordoned": [
            {
                "iid": "n5",
                "node": "host-5",
                "warm_standby": True,
                "warm_standby_path": "/mnt/narwhal-warm-standby",
            }
        ],
        "autoscaling": {
            "enabled": True,
            "advisory": True,
            "min_engines": 2,
            "max_engines": 6,
            "active_total": 4,
            "desired_total": 5,
            "stabilization_remaining_s": 42.0,
            "last_decision": {
                "action": "scale_up",
                "reason": "utilization",
                "cooldown_remaining_s": 0.0,
            },
        },
    }
    counter = 0

    def fetch_watch() -> tuple[dict[str, Any], str]:
        nonlocal counter
        counter += 1
        return state, _sample_metrics(counter)

    session = fleet_console.ConsoleSession(
        target="ssh",
        router=lambda: "http://127.0.0.1:18000",
        fetch_watch=fetch_watch,
        fetch_logs=lambda _n: ([], None),
        fetch_journal=lambda _n: {"mode": "fallback", "summary": None, "rows": [], "note": None},
        send_ask=lambda _m, _t, _a, _b: {},
        model="demo-model",
        interval=1.0,
    )
    app = fleet_console.FleetConsole(session, clock=lambda: 10.0)
    app.poll_watch()

    colored = _render_to_string(app, width=120, height=32, no_color=False)
    assert "1 cordoned" in colored
    assert "n5" in colored
    assert "warm RAM" in colored
    assert "AUTOSCALE ADVISORY" in colored
    assert "2..6" in colored
    assert "stabilizing 42s" in colored
    assert "lease router-0" in colored

    nc_app = fleet_console.FleetConsole(
        session, clock=lambda: 10.0, theme=NO_COLOR_THEME, no_color=True
    )
    nc_app.poll_watch()
    nc_wide = _render_to_string(nc_app, width=110, height=32, no_color=True)
    assert not re.search(r"\x1b\[[0-9;]*m", nc_wide)
    assert "[~1 cordoned]" in nc_wide
    assert "[~standby]" in nc_wide
    assert "[~cordoned]" in nc_wide
    assert "[AUTOSCALE ADVISORY]" in nc_wide

    nc_narrow = _render_to_string(nc_app, width=80, height=24, no_color=True)
    assert not re.search(r"\x1b\[[0-9;]*m", nc_narrow)
    assert "[AUTOSCALE ADVISORY]" in nc_narrow
    assert len(nc_narrow.rstrip("\n").splitlines()) <= 24

    assert app.handle_key("2") is False
    explain_rendered = _render_to_string(app, width=120, height=32, no_color=False)
    assert "AUTOSCALE ADVISORY" in explain_rendered
