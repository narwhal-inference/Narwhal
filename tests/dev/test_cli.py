"""Tests for the arguments and exit statuses of `narwhal dev`."""

from __future__ import annotations

import json

import pytest

from narwhal.command import main

from .conftest import write_json


def result(capsys: pytest.CaptureFixture[str]) -> dict:
    """JSON result printed by the command."""
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(
    ("argv", "option"),
    [
        (["watch", "--interval", "0"], "--interval"),
        (["demo", "--interval", "nan"], "--interval"),
        (["demo", "--concurrency", "0"], "--concurrency"),
        (["demo", "--phase-seconds", "-1"], "--phase-seconds"),
        (["ask"], "--repeat"),
        (["ask", "hi", "--max-tokens", "0"], "--max-tokens"),
    ],
    ids=["interval", "interval-nan", "concurrency", "phase-seconds", "no-prompt", "max-tokens"],
)
def test_an_option_out_of_range_is_an_argument_error(capsys, argv, option):
    status = main(["--format", "json", "dev", *argv])

    error = result(capsys)["errors"][0]
    assert (status, error["code"]) == (2, "invalid_arguments")
    assert option in error["message"]


def test_a_run_directory_without_a_fleet_names_the_command_that_starts_one(tmp_path, capsys):
    status = main(["dev", "ask", "hi", "--run", str(tmp_path)])

    assert status == 2
    assert f"deploy run --target local --run {tmp_path}" in capsys.readouterr().err


def test_json_format_reports_a_missing_fleet_as_missing_input(tmp_path, capsys):
    status = main(["--format", "json", "dev", "watch", "--run", str(tmp_path)])

    found = result(capsys)
    assert (status, found["errors"][0]["code"]) == (2, "input_missing")


def test_an_instance_from_another_python_environment_exits_2(launched, capsys):
    root = launched()
    instance = json.loads((root / "instance.json").read_text())
    write_json(root / "instance.json", {**instance, "python_executable": "/usr/bin/true"})

    assert main(["dev", "ask", "hi", "--run", str(root)]) == 2
    assert "load instance" in capsys.readouterr().err


def test_an_unreadable_lifecycle_record_exits_2_naming_the_field(launched, capsys):
    root = launched()
    write_json(root / "lifecycle.json", {"run": 1, "phase": "ready", "processes": []})

    assert main(["dev", "ask", "hi", "--run", str(root)]) == 2
    assert "load lifecycle" in capsys.readouterr().err


def test_ask_exits_1_for_a_fleet_that_is_not_up(launched, capsys):
    root = launched(phase=None)

    assert main(["dev", "ask", "hi", "--run", str(root)]) == 1
    assert "this one is stopped" in capsys.readouterr().err


def test_demo_refuses_setup_options_for_a_run_directory_with_a_fleet_file(
    tmp_path, fleet_file, capsys
):
    root = tmp_path / "run"
    fleet_file(root)

    status = main(["dev", "demo", "--run", str(root), "--engine-count", "3"])

    assert status == 2
    assert "spec.local" in capsys.readouterr().err


def test_demo_refuses_a_model_no_installed_template_serves(tmp_path, capsys):
    status = main(["dev", "demo", "--run", str(tmp_path), "--model-name", "gpt-2"])

    assert status == 1
    assert "no installed template serves gpt-2" in capsys.readouterr().err
    assert not (tmp_path / "fleet.yaml").exists()


def test_ask_text_mode_streams_reply_and_attribution(launched, monkeypatch, capsys):
    root = launched()
    chunks: list[str] = []

    def fake_run(run_root, *, prompt, repeat, concurrency, max_tokens, on_text=None):
        assert repeat is None
        assert on_text is not None
        on_text("Par")
        chunks.append("Par")
        on_text("is.")
        chunks.append("is.")
        return {
            "status": "answered",
            "reply": "Paris.",
            "ttft_s": 0.038,
            "output_tokens": 2,
            "tokens_per_second": 74.2,
            "engines": {"prefill": "engine-1", "decode": "engine-3"},
        }

    monkeypatch.setattr("narwhal.dev.ask.run", fake_run)

    status = main(["--color", "never", "dev", "ask", "--run", str(root), "Capital?"])

    out = capsys.readouterr().out
    assert status == 0
    assert chunks == ["Par", "is."]
    assert "Paris." in out
    assert "engine-1" in out
    assert "engine-3" in out
    assert "38.0 ms" in out
    assert not out.lstrip().startswith("{")


def test_ask_repeat_text_mode_prints_table(launched, monkeypatch, capsys):
    root = launched()
    monkeypatch.setattr(
        "narwhal.dev.ask.run",
        lambda *args, **kwargs: {
            "status": "completed",
            "requests": 4,
            "failed": 0,
            "concurrency": 2,
            "seconds": 1.25,
            "ttft_s": {"p50": 0.044, "p95": 0.112},
            "tpot_s": {"p50": 0.0138, "p95": 0.0214},
            "requests_per_second": 3.2,
            "output_tokens_per_second": 184.2,
        },
    )

    status = main(["dev", "ask", "--color", "never", "--run", str(root), "--repeat", "4"])

    out = capsys.readouterr().out
    assert status == 0
    assert "time to first token" in out
    assert "4 / 4 served" in out
    assert "184.2 output tok/s" in out
    assert not out.lstrip().startswith("{")


def test_watch_once_text_mode_prints_plain_frame_not_json(launched, monkeypatch, capsys):
    root = launched()
    monkeypatch.setattr(
        "narwhal.dev.watch.run",
        lambda *args, **kwargs: {
            "status": "observed",
            "engines": [{"iid": "n1", "role": "prefill", "requests": 1, "state": "live"}],
            "ttft_s": {"p50": 0.1, "p95": 0.2},
            "tpot_s": {"p50": 0.02, "p95": 0.03},
            "requests_per_second": 2.0,
            "output_tokens_per_second": 20.0,
            "served": 5,
            "failed": 0,
            "unserved": 0,
            "role_switches": 1,
            "recent_switches": [],
            "controller": None,
            "window_s": 1.0,
        },
    )

    status = main(["dev", "watch", "--once", "--run", str(root)])

    out = capsys.readouterr().out
    assert status == 0
    assert "narwhal dev watch" in out
    assert "1 prefill, 0 decode" in out
    assert not out.lstrip().startswith("{")


def test_demo_text_mode_prints_completion_panel(launched, monkeypatch, capsys):
    root = launched()
    monkeypatch.setattr(
        "narwhal.dev.cli._demo",
        lambda *args, **kwargs: {
            "status": "completed",
            "concurrency": 2,
            "phase_seconds": 5.0,
            "phases": [
                {"name": "long replies", "requests": 6, "failed": 0},
                {"name": "long prompts", "requests": 4, "failed": 0},
            ],
            "requests": 10,
            "failed": 0,
            "role_switches": 2,
            "split": {"prefill": 3, "decode": 1},
        },
    )

    status = main(["--color", "never", "dev", "demo", "--run", str(root)])

    out = capsys.readouterr().out
    assert status == 0
    assert "demo completed" in out
    assert "2 role switches" in out
    assert "[3 prefill]" in out
    assert "[1 decode]" in out
    assert "Next" in out
    assert not out.lstrip().startswith("{")


def test_invalid_color_argument_exits_2(capsys):
    with pytest.raises(SystemExit) as exited:
        main(["--color", "rainbow", "config", "--help"])

    assert exited.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_dev_ask_tty_renders_reasoning_and_markdown_and_ctrl_o_expands_left_gutter(
    launched, monkeypatch, capsys
):
    from rich.console import Console

    from narwhal.terminal.ask_stream import TurnStreamRenderer
    from narwhal.terminal.keys import KeyStream

    from .conftest import Terminal

    root = launched()
    code_reply = "Use **this**:\n\n```python\nx = 6 * 7\n```"

    def fake_run(
        run_root, *, prompt, repeat, concurrency, max_tokens, on_text=None, on_reasoning=None
    ):
        assert on_reasoning is not None
        assert on_text is not None
        on_reasoning("Factor 6 and 7.\n")
        on_reasoning("Multiply to 42.")
        on_text(code_reply)
        return {
            "status": "answered",
            "reply": code_reply,
            "reasoning": "Factor 6 and 7.\nMultiply to 42.",
            "reasoning_tokens": 8,
            "reasoning_seconds": 1.6,
            "ttft_s": 0.042,
            "output_tokens": 9,
            "tokens_per_second": 90.0,
            "engines": {"prefill": "engine-1", "decode": "engine-2"},
            "prefix_cache": {"cached_tokens": 24, "prompt_tokens": 48, "hit_rate": 0.5},
        }

    monkeypatch.setattr("narwhal.dev.ask.run", fake_run)
    monkeypatch.setenv("TERM", "xterm-256color")

    import re

    status = main(["--color", "always", "dev", "ask", "--run", str(root), "Compute?"])
    out = capsys.readouterr().out
    plain_out = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", out)
    assert status == 0
    assert "⎿" in plain_out
    assert "Thought for 1.6 s (8 tokens)" in plain_out
    assert "x = 6 * 7" in plain_out
    assert "24/48 (50%)" in plain_out
    assert "\x1b[" in out
    assert not any(ch in plain_out for ch in ("┐", "┘", "┤", "╮", "╯"))

    buf = Terminal()
    console = Console(file=buf, width=80, no_color=True, color_system=None)
    ticks = iter([1.0, 1.5, 2.8, 2.8]).__next__
    with TurnStreamRenderer(console, keys=KeyStream(["\x0f"]), clock=ticks) as renderer:
        renderer.on_reasoning("Line one of trace.\nLine two of trace.")
        renderer.on_text("Final answer.")
        record = renderer.finish()
    expanded_out = buf.getvalue()
    assert record.expanded is True
    assert "⎿ Thought for 1.8 s (1 token) · Ctrl+O to collapse" in expanded_out
    assert "  │ Line one of trace." in expanded_out
    assert "  │ Line two of trace." in expanded_out
    assert not any(ch in expanded_out for ch in ("┐", "┘", "┤", "╮", "╯"))


def test_dev_ask_raw_prints_unformatted_markdown_without_escape_sequences(
    launched, monkeypatch, capsys
):
    root = launched()
    raw_md = "# Heading\n\n**bold** and `code`"

    def fake_run(run_root, *, prompt, repeat, concurrency, max_tokens, on_text=None):
        assert on_text is not None
        on_text(raw_md)
        return {
            "status": "answered",
            "reply": raw_md,
            "ttft_s": 0.02,
            "output_tokens": 5,
            "tokens_per_second": 100.0,
            "engines": {"prefill": "engine-1", "decode": "engine-2"},
        }

    monkeypatch.setattr("narwhal.dev.ask.run", fake_run)

    status = main(["--color", "always", "dev", "ask", "--raw", "--run", str(root), "Give markdown"])
    out = capsys.readouterr().out
    assert status == 0
    assert "# Heading\n\n**bold** and `code`" in out
    assert "\x1b[" not in out


def test_dev_ask_zero_prompt_launches_repl_on_tty_and_exits_2_for_json_or_pipe(
    launched, monkeypatch, capsys
):
    import sys

    from narwhal.terminal.keys import KeyStream

    from .conftest import Terminal

    root = launched()
    fake_in = Terminal()
    fake_out = Terminal()
    monkeypatch.setattr(sys, "stdin", fake_in)
    monkeypatch.setattr(sys, "stdout", fake_out)

    json_status = main(["--format", "json", "dev", "ask", "--run", str(root)])
    assert json_status == 2

    recorded_messages: list[list[dict[str, str]]] = []

    def fake_run(
        run_root,
        *,
        prompt=None,
        messages=None,
        repeat=None,
        concurrency=1,
        max_tokens=128,
        on_text=None,
        on_reasoning=None,
    ):
        assert messages is not None
        recorded_messages.append([dict(m) for m in messages])
        if on_reasoning is not None:
            on_reasoning("Private chain of thought")
        reply = f"Turn {len(recorded_messages)} (cap={max_tokens})"
        if on_text is not None:
            on_text(reply)
        return {
            "status": "answered",
            "reply": reply,
            "reasoning": "Private chain of thought",
            "reasoning_tokens": 4,
            "reasoning_seconds": 0.9,
            "ttft_s": 0.03,
            "output_tokens": 3,
            "tokens_per_second": 60.0,
            "engines": {"prefill": "n1", "decode": "n2"},
        }

    monkeypatch.setattr("narwhal.dev.ask.run", fake_run)
    script = KeyStream(
        [
            *list("Helxo"),
            "LEFT",
            "BACKSPACE",
            "l",
            "ENTER",
            *list("/max-tokens 96"),
            "ENTER",
            *list("Second turn"),
            "ENTER",
            "\x04",
        ]
    )
    monkeypatch.setattr(
        "narwhal.terminal.ask_stream.PosixKeyReader",
        lambda stream=None: script,
    )
    monkeypatch.setattr(
        "narwhal.terminal.ask_stream.RawTerminal.__enter__",
        lambda self: self,
    )
    monkeypatch.setattr(
        "narwhal.terminal.ask_stream.RawTerminal.__exit__",
        lambda self, *exc: None,
    )

    repl_status = main(["--color", "never", "dev", "ask", "--run", str(root)])
    assert repl_status == 0
    assert recorded_messages == [
        [{"role": "user", "content": "Hello"}],
        [
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "content": "Turn 1 (cap=128)"},
            {"role": "user", "content": "Second turn"},
        ],
    ]
    rendered = fake_out.getvalue()
    assert "Turn 1 (cap=128)" in rendered
    assert "Turn 2 (cap=96)" in rendered
    assert not any(ch in rendered for ch in ("┐", "┘", "┤", "╮", "╯"))
