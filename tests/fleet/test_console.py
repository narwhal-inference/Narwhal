"""Tests for `narwhal fleet console` CLI routing and fleet blast-radius confirmations."""

from __future__ import annotations

import functools
import io
import json
import sys
from pathlib import Path

import httpx

from narwhal import command
from narwhal.app import host
from narwhal.dev import deploy_commands
from narwhal.fleet import cli as fleet_cli
from narwhal.fleet.routers import RouterClient


class _FakeTTYOut(io.StringIO):
    def isatty(self) -> bool:
        return True


class _TTYIn(io.StringIO):
    def isatty(self) -> bool:
        return True


def test_fleet_console_rejects_json_mode_and_non_tty(monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", _TTYIn(""))
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    code_json = command.main(
        ["--format", "json", "fleet", "console", "--router", "http://127.0.0.1:8000"]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code_json == 2
    assert payload["status"] == "invalid_input"

    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    code_pipe = command.main(["fleet", "console", "--router", "http://127.0.0.1:8000"])
    assert code_pipe == 2
    assert "interactive terminal" in capsys.readouterr().err


def test_fleet_console_rejects_non_positive_tail_and_max_tokens(monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", _TTYIn(""))
    monkeypatch.setattr(sys, "stdout", _FakeTTYOut())
    for bad_flag in ("--tail", "--max-tokens"):
        code = command.main(
            ["fleet", "console", "--router", "http://127.0.0.1:8000", bad_flag, "0"]
        )
        assert code == 2
        assert bad_flag in capsys.readouterr().err


def test_fleet_console_tty_opens_fleet_app_screen(monkeypatch):
    launched: list[dict[str, object]] = []
    monkeypatch.setattr(sys, "stdin", _TTYIn(""))
    monkeypatch.setattr(sys, "stdout", _FakeTTYOut())
    monkeypatch.setattr(
        host,
        "launch_screen",
        lambda place, **kw: (launched.append({"place": place, **kw}), 0)[1],
    )

    code = command.main(["fleet", "console", "--router", "http://127.0.0.1:8000"])
    assert code == 0
    assert len(launched) == 1
    assert launched[0]["place"] == {
        "page": "fleet",
        "fleet": "http://127.0.0.1:8000",
        "name": "127.0.0.1:8000",
    }


def test_cli_blast_radius_confirmations_and_yes_bypasses(tmp_path: Path, fleet, monkeypatch):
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
