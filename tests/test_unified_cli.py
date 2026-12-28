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
