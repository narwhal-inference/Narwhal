"""Tests for the `narwhal what-if` CLI subcommand in headless text and JSON modes."""

from __future__ import annotations

import json
import termios
from pathlib import Path

import pytest

from narwhal import command, contracts
from narwhal.deployment.spec import fleet_spec
from narwhal.simulation import cli as simulation_cli


def test_what_if_list_cards_text_and_json(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbid_termios(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("termios must not be called in --list-cards or JSON mode")

    monkeypatch.setattr(termios, "tcgetattr", forbid_termios)

    code_text = command.main(["what-if", "--list-cards"])
    out_text = capsys.readouterr()
    assert code_text == 0
    assert "b200-tp1-vllm-qwen4-35b-a3b-fp8" in out_text.out
    assert out_text.err == ""

    code_json = command.main(["--format", "json", "what-if", "--list-cards"])
    out_json = capsys.readouterr()
    assert code_json == 0
    envelope = json.loads(out_json.out)
    assert contracts.validate_document(envelope, contracts.COMMAND_RESULT) == 1
    assert envelope["status"] == "success"
    assert envelope["operation"] == "what-if"
    assert len(envelope["data"]["cards"]) == 10


def test_what_if_headless_artifacts_and_csv_trace(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbid_termios(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("termios must never run in non-interactive or JSON invocations")

    monkeypatch.setattr(termios, "tcgetattr", forbid_termios)

    html_out = tmp_path / "report.html"
    fleet_out = tmp_path / "narwhal-fleet.yaml"
    code = command.main(
        [
            "--format",
            "json",
            "what-if",
            "--card",
            "b200-tp1-vllm-qwen4-35b-a3b-fp8",
            "--shape",
            "name=steady,duration=3s,rps=3,in=2048,out=64,arrival=uniform",
            "--engines",
            "4",
            "--transport",
            "ucx_tcp",
            "--gpu-hour-usd",
            "6.0",
            "--html-out",
            str(html_out),
            "--fleet-out",
            str(fleet_out),
            "--target",
            "kubernetes",
        ]
    )
    captured = capsys.readouterr()
    assert code == 0
    envelope = json.loads(captured.out)
    assert contracts.validate_document(envelope, contracts.COMMAND_RESULT) == 1
    assert contracts.validate_document(envelope["data"], contracts.SIMULATION_REPORT) == 1
    assert envelope["data"]["kind"] == "counterfactual"
    assert html_out.is_file()
    assert fleet_out.is_file()
    assert fleet_spec.check_document(fleet_spec.read_document(fleet_out), target="kubernetes") == []
    artifact_kinds = {row["kind"]: row["state"] for row in envelope["artifacts"]}
    assert artifact_kinds == {"html_report": "created", "fleet_yaml": "created"}

    csv_trace = tmp_path / "burst.csv"
    csv_trace.write_text(
        "Timestamp,Request tokens,Response tokens\n0.0,1024,64\n0.5,2048,64\n1.0,1024,128\n",
        encoding="utf-8",
    )
    code_csv = simulation_cli.main(
        [
            "--no-interactive",
            "--card",
            "b200-tp1-sglang-qwen3-8-27b-fp8",
            "--trace",
            str(csv_trace),
            "--engines",
            "4",
        ]
    )
    csv_out = capsys.readouterr()
    assert code_csv == 0
    assert "Narwhal Adaptive" in csv_out.out


def test_what_if_min_engines_cliff_and_compare_modes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    min_fleet = tmp_path / "min-fleet.yaml"
    for extra_args, expected_kind in (
        (
            ["--find-min-engines", "--max-engines", "6", "--fleet-out", str(min_fleet)],
            "min_engines",
        ),
        (["--cliff"], "rate_cliff"),
        (
            [
                "--compare",
                "b200-tp1-vllm-qwen4-35b-a3b-fp8,b200-tp2-vllm-qwen3-235b-a22b-fp8",
                "--total-gpus",
                "8",
            ],
            "compare_cards",
        ),
    ):
        rc = command.main(
            [
                "--format",
                "json",
                "what-if",
                "--card",
                "b200-tp1-vllm-qwen4-35b-a3b-fp8",
                "--shape",
                "name=steady,duration=3s,rps=3,in=1024,out=32,arrival=uniform",
                "--engines",
                "4",
                *extra_args,
            ]
        )
        doc = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert contracts.validate_document(doc, contracts.COMMAND_RESULT) == 1
        assert contracts.validate_document(doc["data"], contracts.SIMULATION_REPORT) == 1
        assert doc["data"]["kind"] == expected_kind

    for text_args in (
        ["--find-min-engines", "--max-engines", "4"],
        ["--cliff"],
        ["--compare", "b200-tp1-vllm-qwen4-35b-a3b-fp8", "--total-gpus", "4"],
    ):
        rc_txt = command.main(
            [
                "what-if",
                "--no-interactive",
                "--card",
                "b200-tp1-vllm-qwen4-35b-a3b-fp8",
                "--shape",
                "name=steady,duration=2s,rps=2,in=1024,out=32,arrival=uniform",
                "--engines",
                "4",
                *text_args,
            ]
        )
        assert rc_txt == 0
        assert capsys.readouterr().out


def test_what_if_invalid_inputs_return_status_2_without_traceback(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    existing = tmp_path / "occupied.yaml"
    existing.write_text("existing\n", encoding="utf-8")

    bad_cases = [
        ["what-if", "--no-interactive", "--card", "nonexistent-card-slug"],
        ["what-if", "--no-interactive", "--engines", "1"],
        ["what-if", "--no-interactive", "--ttft-s", "0"],
        ["what-if", "--no-interactive", "--tpot-s", "-1"],
        ["what-if", "--no-interactive", "--router-overhead-s", "-0.1"],
        ["what-if", "--no-interactive", "--rate-scale", "0"],
        ["what-if", "--no-interactive", "--target-attainment", "1.5"],
        ["what-if", "--no-interactive", "--max-engines", "1"],
        ["what-if", "--no-interactive", "--gpu-hour-usd", "-5"],
        ["what-if", "--no-interactive", "--trace", str(tmp_path / "missing.jsonl")],
        [
            "what-if",
            "--no-interactive",
            "--card",
            "b200-tp1-vllm-qwen4-35b-a3b-fp8",
            "--shape",
            "name=steady,duration=2s,rps=2,in=512,out=32,arrival=uniform",
            "--fleet-out",
            str(existing),
        ],
    ]
    for argv in bad_cases:
        rc = command.main(["--format", "json", *argv])
        captured = capsys.readouterr()
        assert rc == 2, (argv, captured)
        payload = json.loads(captured.out)
        assert payload["status"] == "invalid_input"
        assert "Traceback" not in captured.err

    for conflict_argv in (
        ["what-if", "--compare", "all", "--cliff"],
        ["what-if", "--find-min-engines", "--cliff"],
        ["what-if", "--compare", "all", "--fleet-out", str(tmp_path / "c.yaml")],
        ["what-if", "--cliff", "--fleet-out", str(tmp_path / "cl.yaml")],
        ["what-if", "--find-min-engines", "--html-out", str(tmp_path / "m.html")],
    ):
        rc_c = command.main(["--format", "json", *conflict_argv])
        cap_c = capsys.readouterr()
        assert rc_c == 2
        assert json.loads(cap_c.out)["status"] == "invalid_input"


def test_what_if_defaults_to_discovered_workspace_card_when_card_flag_is_omitted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from narwhal.simulation.cards import bundled_card_paths

    src_card = next(p for p in bundled_card_paths() if "deepseek" in p.name)
    local_card = tmp_path / "workspace-deepseek.card.json"
    local_card.write_bytes(src_card.read_bytes())
    monkeypatch.chdir(tmp_path)

    rc = command.main(
        [
            "--format",
            "json",
            "what-if",
            "--no-interactive",
            "--shape",
            "name=mini,duration=2s,rps=2,in=1024,out=32,arrival=uniform",
            "--engines",
            "2",
        ]
    )
    out_doc = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out_doc["data"]["card"]["slug"] == "workspace-deepseek.card"
    assert "DeepSeek" in out_doc["data"]["card"]["model"]


@pytest.mark.timeout(20)
def test_what_if_headless_tty_modes_render_rich_tables_and_braille_plots(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TERM", "xterm-256color")

    con_120 = simulation_cli.Console(file=simulation_cli.sys.stdout, width=120, force_terminal=True)
    monkeypatch.setattr(simulation_cli, "interactive_console", lambda json=False: con_120)
    rc_cards_wide = command.main(["what-if", "--list-cards"])
    cards_wide_out = capsys.readouterr().out
    assert rc_cards_wide == 0
    assert "──" in cards_wide_out
    assert "KV" in cards_wide_out
    assert "b200-tp1-vllm-qwen4-35b-a3b-fp8" in cards_wide_out
    monkeypatch.undo()
    monkeypatch.setenv("TERM", "xterm-256color")

    rc_cards = command.main(["--color", "always", "what-if", "--list-cards"])
    cards_out = capsys.readouterr().out
    assert rc_cards == 0
    assert "──" in cards_out
    assert "KV" in cards_out

    base = [
        "--color",
        "always",
        "--theme",
        "light",
        "what-if",
        "--no-interactive",
        "--card",
        "b200-tp1-vllm-qwen4-35b-a3b-fp8",
        "--shape",
        "name=steady,duration=2s,rps=2,in=1024,out=32,arrival=uniform",
        "--engines",
        "4",
    ]

    rc_cmp = command.main(
        [*base, "--compare", "b200-tp1-vllm-qwen4-35b-a3b-fp8", "--total-gpus", "4"]
    )
    cmp_out = capsys.readouterr().out
    assert rc_cmp == 0
    assert "──" in cmp_out
    assert "Winner" in cmp_out
    assert "Tok/GPU/s" in cmp_out

    rc_min = command.main([*base, "--find-min-engines", "--max-engines", "4"])
    min_out = capsys.readouterr().out
    assert rc_min == 0
    assert "──" in min_out
    assert "Goodput tok/s" in min_out

    rc_cliff = command.main([*base, "--cliff"])
    cliff_out = capsys.readouterr().out
    assert rc_cliff == 0
    assert "──" in cliff_out
    assert "Max Passing req/s" in cliff_out
    assert any(0x2800 < ord(ch) <= 0x28FF for ch in cliff_out)
