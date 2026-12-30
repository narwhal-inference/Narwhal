"""Tests for unified profile, card, check, trial, and observe command families."""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest

from narwhal import command
from narwhal.deployment import load_trial
from narwhal.diagnostics.check import cli as check_cli
from narwhal.observability.stack.start import cli as start_cli
from narwhal.profiling.probe import cli as probe_cli


@pytest.mark.parametrize(
    "argv",
    [
        ["profile", "sweep", "--help"],
        ["profile", "refit", "--help"],
        ["profile", "merge", "--help"],
        ["profile", "copy", "--help"],
        ["card", "export", "--help"],
        ["card", "verify", "--help"],
        ["card", "list", "--help"],
        ["check", "preflight", "--help"],
        ["check", "calibrate", "--help"],
        ["check", "output", "--help"],
        ["check", "verify-evidence", "--help"],
        ["trial", "prepare", "--help"],
        ["trial", "run", "--help"],
        ["observe", "up", "--help"],
        ["observe", "targets", "--help"],
    ],
)
def test_unified_subcommands_expose_help(argv, capsys):
    with pytest.raises(SystemExit) as excinfo:
        command.main(argv)
    assert excinfo.value.code == 0
    assert "usage:" in capsys.readouterr().out


def test_profile_and_check_dispatch_to_shared_runners(monkeypatch):
    seen_profile: list[list[str]] = []
    seen_check: list[list[str]] = []
    monkeypatch.setattr(probe_cli, "_main", lambda argv: seen_profile.append(list(argv)) or 0)
    monkeypatch.setattr(check_cli, "_main", lambda argv: seen_check.append(list(argv)) or 0)

    assert (
        command.main(
            ["profile", "refit", "--fleet", "f.json", "--samples", "s.json", "--out", "o.json"]
        )
        == 0
    )
    assert seen_profile[-1] == ["--fleet", "f.json", "--refit-samples", "s.json", "--out", "o.json"]

    assert (
        command.main(
            [
                "profile",
                "merge",
                "--fleet",
                "f.json",
                "--store",
                "a.json",
                "--store",
                "b.json",
                "--out",
                "o.json",
            ]
        )
        == 0
    )
    assert seen_profile[-1] == [
        "--fleet",
        "f.json",
        "--out",
        "o.json",
        "--merge",
        "a.json",
        "--merge",
        "b.json",
    ]

    assert (
        command.main(
            [
                "profile",
                "copy",
                "--fleet",
                "f.json",
                "--from",
                "e1",
                "--to",
                "e2",
                "--out",
                "o.json",
            ]
        )
        == 0
    )
    assert seen_profile[-1] == [
        "--fleet",
        "f.json",
        "--copy-from",
        "e1",
        "--only",
        "e2",
        "--out",
        "o.json",
    ]

    assert command.main(["check", "preflight", "--fleet", "f.json", "--ring", "--no-kv"]) == 0
    assert "--ring" in seen_check[-1]
    assert "--no-kv" in seen_check[-1]

    assert (
        command.main(["check", "verify-evidence", "--fleet", "f.json", "--evidence", "ev.json"])
        == 0
    )
    assert seen_check[-1] == ["--fleet", "f.json", "--verify-evidence", "ev.json"]


def test_observe_targets_and_up_dispatch(tmp_path, monkeypatch, capsys):
    out_dir = tmp_path / "targets"
    assert (
        command.main(
            [
                "observe",
                "targets",
                "--router-url",
                "http://127.0.0.1:8000",
                "--output-dir",
                str(out_dir),
            ]
        )
        == 0
    )
    assert (out_dir / "router.json").is_file()
    assert "wrote routers" in capsys.readouterr().out

    seen_up: list[list[str]] = []
    monkeypatch.setattr(start_cli, "main", lambda argv: seen_up.append(list(argv)) or 0)
    assert command.main(["observe", "up", "--router-url", "http://127.0.0.1:8000"]) == 0
    assert "--router-url" in seen_up[-1]


def test_card_list_reports_bundled_cards(capsys):
    assert command.main(["card", "list", "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "success"
    assert len(payload["data"]["cards"]) >= 1


def _start_trial_router() -> tuple[HTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return None

        def _json(self, code: int, body: dict[str, Any]) -> None:
            data = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            if self.path == "/v1/models":
                self._json(200, {"data": [{"id": "demo-model"}]})
                return
            self._json(404, {"error": "not found"})

        def do_POST(self) -> None:
            if self.path == "/v1/completions":
                self._json(
                    200,
                    {
                        "choices": [{"text": "words", "token_ids": list(range(100, 132))}],
                        "usage": {"prompt_tokens": 16, "completion_tokens": 32},
                    },
                )
                return
            self._json(404, {"error": "not found"})

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}"


def test_trial_prepare_autowires_local_run_directory(tmp_path, capsys):
    server, url = _start_trial_router()
    try:
        run_dir = tmp_path / "local-run"
        run_dir.mkdir()
        (run_dir / "instance.json").write_text(
            json.dumps(
                {
                    "schema": "narwhal.dev-instance",
                    "schema_version": 1,
                    "python_executable": sys.executable,
                    "router_url": url,
                    "engine_count": 2,
                    "start": "direct",
                }
            ),
            encoding="utf-8",
        )
        (run_dir / "router-token").write_text("b" * 64 + "\n", encoding="utf-8")
        (run_dir / "router-token").chmod(0o600)
        out_dir = tmp_path / "trial-out"
        assert (
            command.main(
                [
                    "trial",
                    "prepare",
                    "--run",
                    str(run_dir),
                    "--out",
                    str(out_dir),
                    "--input-tokens",
                    "32",
                    "--output-tokens",
                    "8",
                ]
            )
            == 0
        )
        assert (out_dir / "workload.json").is_file()
        assert "demo-model" in capsys.readouterr().out
    finally:
        server.shutdown()
        server.server_close()


def test_legacy_entrypoints_still_parse():
    assert probe_cli.build_parser() is not None
    assert check_cli.build_parser() is not None
    assert load_trial.build_parser() is not None


def test_trial_rejects_url_credentials_before_writing_manifest(tmp_path, capsys):
    out_dir = tmp_path / "trial-creds"
    code = command.main(
        [
            "trial",
            "prepare",
            "--base",
            "http://user:secret@127.0.0.1:8000",
            "--out",
            str(out_dir),
        ]
    )
    assert code == 2
    assert not out_dir.exists()
    assert "secret" not in capsys.readouterr().err


def test_trial_ssh_autowire_uses_ready_socket_and_api_key_without_unforwarded_state_base(
    tmp_path, monkeypatch
):
    import contextlib
    from types import SimpleNamespace

    from narwhal.deployment import trial_cli
    from narwhal.deployment.spec import fleet_spec
    from narwhal.fleet import cli as fleet_cli

    fleet_yaml = tmp_path / "narwhal-fleet.yaml"
    fleet_yaml.write_text(
        "apiVersion: narwhal-inference.com/v1alpha1\nkind: NarwhalFleet\nspec:\n  ssh: {}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        fleet_spec,
        "load",
        lambda path, **kw: SimpleNamespace(
            env={
                "NARWHAL_ROUTER_URL": "http://192.0.2.11:8000",
                "NARWHAL_STANDBY_ROUTER_URL": "http://192.0.2.12:8000",
                "NARWHAL_API_KEY": "ssh_api_key_secret",
                "NARWHAL_ROUTER_TOKEN": "ssh_router_tok_secret",
            }
        ),
    )

    @contextlib.contextmanager
    def fake_forwarded(env, logs):
        yield SimpleNamespace(
            sockets={
                "http://192.0.2.11:8000": tmp_path / "r0.sock",
                "http://192.0.2.12:8000": tmp_path / "r1.sock",
            }
        )

    monkeypatch.setattr(fleet_cli, "forwarded", fake_forwarded)
    monkeypatch.setattr(
        trial_cli,
        "_pick_ready_socket",
        lambda sockets, timeout: "http://192.0.2.12:8000",
    )
    args = SimpleNamespace(
        trial_action="run",
        base=None,
        unix_socket=None,
        state_base=None,
        state_socket=None,
        fleet=fleet_yaml,
        run=None,
        backend=None,
        api_key_env=None,
        router_token_env=None,
        timeout=30.0,
    )
    with contextlib.ExitStack() as stack:
        base, unix_socket, state_base, state_socket, api_headers, router_headers, _ = (
            trial_cli._resolve_connection(args, stack)
        )
    assert base == "http://192.0.2.12:8000"
    assert unix_socket == tmp_path / "r1.sock"
    assert state_base is None
    assert state_socket is None
    assert api_headers == {"authorization": "Bearer ssh_api_key_secret"}
    assert router_headers == {"authorization": "Bearer ssh_router_tok_secret"}


def test_zero_arg_interactive_tty_renders_welcome_and_workspace_summary(
    tmp_path, monkeypatch, capsys
):
    import argparse
    import os

    import narwhal
    from narwhal import logo

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    assert command.main([]) == 0
    empty_out, empty_err = capsys.readouterr()
    assert empty_err == ""
    assert "Narwhal" in empty_out
    assert f"v{narwhal.__version__}" in empty_out
    assert logo.SMALL[0][0] in empty_out
    assert "no fleet manifest in current directory" in empty_out
    for category in ("Setup", "Deploy", "Operate", "Measure", "Diagnose"):
        assert category in empty_out
    for starter in ("narwhal dev demo", "narwhal deploy init", "narwhal doctor", "narwhal --help"):
        assert starter in empty_out

    (tmp_path / "fleet-secrets.yaml").write_text(
        "routerToken: ultra-secret-welcome-token\n", encoding="utf-8"
    )
    (tmp_path / "narwhal-fleet.yaml").write_text(
        "apiVersion: narwhal-inference.com/v1alpha1\n"
        "kind: NarwhalFleet\n"
        "spec:\n"
        "  ssh:\n"
        "    secretsFile: fleet-secrets.yaml\n",
        encoding="utf-8",
    )
    runs_dev = tmp_path / "runs" / "dev"
    runs_dev.mkdir(parents=True)
    (runs_dev / "instance.json").write_text(
        json.dumps({"engine_count": 2, "router_url": "http://127.0.0.1:18000"}),
        encoding="utf-8",
    )
    (runs_dev / "lifecycle.json").write_text(
        json.dumps(
            {
                "run": str(runs_dev / "run-1"),
                "phase": "ready",
                "processes": [
                    {
                        "name": "router",
                        "identity": {"pid": os.getpid(), "boot_id": "b", "start_ticks": 1},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    assert command.main(["--theme", "light", "--color", "always"]) == 0
    ws_out = capsys.readouterr().out
    import re

    ws_plain = " ".join(re.sub(r"\x1b\[[0-9;]*m", "", ws_out).split())
    assert "narwhal-fleet.yaml (target: ssh)" in ws_plain
    assert "runs/dev ready (2 engines)" in ws_plain
    assert "ultra-secret-welcome-token" not in ws_out
    assert "\x1b[" in ws_out

    monkeypatch.setenv("NO_COLOR", "1")
    assert command.main([]) == 0
    plain_out = capsys.readouterr().out
    assert "\x1b[" not in plain_out
    assert "narwhal-fleet.yaml (target: ssh)" in plain_out
    assert not any(ch in plain_out for ch in ("┌", "┐", "└", "┘"))
    _ = argparse


def test_zero_arg_non_tty_and_json_preserve_exit_code_2(monkeypatch, capsys):
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    with pytest.raises(SystemExit) as excinfo:
        command.main([])
    assert excinfo.value.code == 2
    assert "usage:" in capsys.readouterr().err

    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert command.main(["--format", "json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "invalid_input"
    assert payload["exit_code"] == 2
    assert payload["errors"][0]["code"] == "invalid_arguments"


def test_root_and_subcommand_help_group_all_commands_across_themes(monkeypatch, capsys):
    import argparse

    parser = command.build_parser()
    subparsers_action = next(
        action for action in parser._actions if isinstance(action, argparse._SubParsersAction)
    )
    all_root_commands = list(subparsers_action.choices)
    assert len(all_root_commands) == 14

    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    with pytest.raises(SystemExit) as excinfo:
        command.main(["--color", "always", "--theme", "dark", "--help"])
    assert excinfo.value.code == 0
    dark_help = capsys.readouterr().out
    assert "usage:" in dark_help
    assert "\x1b[" in dark_help
    assert "\x1b]8;" in dark_help

    monkeypatch.setenv("NO_COLOR", "1")
    with pytest.raises(SystemExit) as excinfo:
        command.main(["--help"])
    assert excinfo.value.code == 0
    plain_help = capsys.readouterr().out
    assert "\x1b[" not in plain_help
    assert "\x1b]8;" not in plain_help
    assert "{config,completion," not in plain_help
    positions = [
        plain_help.index(f"\n{cat}\n")
        for cat in ("Setup", "Deploy", "Operate", "Measure", "Diagnose")
    ]
    assert positions == sorted(positions)
    for sub in all_root_commands:
        assert f"  {sub} " in plain_help
    assert "compare adaptive vs. fixed fleet" in " ".join(plain_help.split())
    assert "Examples" in plain_help
    assert "Documentation: https://docs.narwhal-inference.com/reference/cli/narwhal/" in plain_help

    for sub_argv, expected_heading in (
        (["deploy", "--help"], "SSH & Fabric"),
        (["fleet", "--help"], "Placement & Lifecycle"),
        (["fleet", "drain", "--help"], "Options"),
        (["config", "--help"], "Commands"),
        (["config", "validate", "--help"], "Required options"),
    ):
        with pytest.raises(SystemExit) as sub_exc:
            command.main(["--theme", "light", *sub_argv])
        assert sub_exc.value.code == 0
        sub_out = capsys.readouterr().out
        assert "usage:" in sub_out
        assert expected_heading in sub_out
        assert "Examples" in sub_out


def test_every_help_and_welcome_example_command_parses_cleanly():
    import shlex

    from narwhal.terminal.help_formatter import HELP_EXAMPLES
    from narwhal.terminal.welcome import STARTER_COMMANDS

    parser = command.build_parser()
    examples = [cmd for group in HELP_EXAMPLES.values() for cmd, _ in group] + [
        cmd for cmd, _ in STARTER_COMMANDS
    ]
    for raw_cmd in examples:
        tokens = shlex.split(raw_cmd)
        assert tokens[0] == "narwhal"
        argv = tokens[1:]
        if "--help" in argv or "-h" in argv:
            continue
        parsed = parser.parse_args(argv)
        assert parsed.command is not None


def test_root_help_preserves_installed_commands_on_pipes_and_folds_at_80_columns(
    monkeypatch, capsys
):
    import io

    from narwhal.terminal.help_formatter import render_parser_help

    expected_entries = {
        "narwhal",
        "narwhal-attest",
        "narwhal-check",
        "narwhal-engine",
        "narwhal-profile",
        "narwhal-serve",
        "narwhal-witness",
    }
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("COLUMNS", "60")
    with pytest.raises(SystemExit) as excinfo:
        command.main(["--help"])
    assert excinfo.value.code == 0
    piped_help = capsys.readouterr().out
    inventory = piped_help.split("Installed commands:\n", 1)[1]
    purposes = dict(line.strip().split(maxsplit=1) for line in inventory.splitlines())
    assert set(purposes) == expected_entries
    assert all(purposes.values())

    buf = io.StringIO()
    render_parser_help(command.build_parser(), file=buf, width=80)
    narrow_help = buf.getvalue()
    assert all(len(line) <= 80 for line in narrow_help.splitlines())
    assert "profiles.path of the fleet config" in " ".join(narrow_help.split())


def test_deploy_manifest_error_renders_frameless_left_gutter_snippet_and_json_parity(
    tmp_path, monkeypatch, capsys
):
    bad_yaml = tmp_path / "narwhal-fleet.yaml"
    bad_yaml.write_text(
        "apiVersion: narwhal-inference.com/v1alpha1\n"
        "kind: NarwhalFleet\n"
        "metadata:\n"
        "  name: fleet\n"
        "spec:\n"
        "  apiKey: deploy-secret-value-123\n"
        "  unknownDeployField: 42\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("NO_COLOR", "1")
    code = command.main(["deploy", "plan", "--target", "kubernetes", "--fleet", str(bad_yaml)])
    out, err = capsys.readouterr()
    assert (code, out) == (2, "")
    assert "deploy plan" in err
    assert "spec.unknownDeployField" in err
    assert f"{bad_yaml}:7:" in err
    assert "│" in err
    assert "^" in err
    assert "Fix:" in err
    assert "Docs:" in err
    assert "deploy-secret-value-123" not in err
    assert "[REDACTED]" in err
    assert not any(border in err for border in ("┐", "┘", "┤"))

    json_code = command.main(
        ["--format", "json", "deploy", "plan", "--target", "kubernetes", "--fleet", str(bad_yaml)]
    )
    payload = json.loads(capsys.readouterr().out)
    assert json_code == 2
    assert payload["status"] == "invalid_input"
    assert any("unknownDeployField" in item["message"] for item in payload["errors"])
