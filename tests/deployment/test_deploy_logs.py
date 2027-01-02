"""Tests for `narwhal deploy logs` across local, SSH, and Kubernetes targets."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from narwhal import command
from narwhal.deployment import logs


class _FakeProc:
    def __init__(self, lines: list[str]) -> None:
        self.stdout = iter(lines)
        self._code: int | None = None

    def poll(self) -> int | None:
        return self._code

    def terminate(self) -> None:
        self._code = 0

    def wait(self, timeout: float | None = None) -> int:
        self._code = 0
        return 0

    def kill(self) -> None:
        self._code = -9


def test_deploy_logs_local_redacts_secrets_and_filters_stage(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", "super_secret_env_tok_9876")
    stage_dir = tmp_path / "stages" / "discover"
    stage_dir.mkdir(parents=True)
    (stage_dir / "discover.log").write_text(
        "2026-12-28T10:00:01Z ok header Authorization: Bearer bearer_secret_1234\n"
        "2026-12-28T10:00:03Z leaked super_secret_env_tok_9876\n",
        encoding="utf-8",
    )
    other_dir = tmp_path / "stages" / "roles"
    other_dir.mkdir(parents=True)
    (other_dir / "router.log").write_text("2026-12-28T10:00:02Z router started\n", encoding="utf-8")

    code = command.main(
        [
            "deploy",
            "logs",
            "--target",
            "local",
            "--run",
            str(tmp_path),
            "--stage",
            "discover",
            "--format",
            "json",
        ]
    )
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    lines = payload["data"]["lines"]

    assert code == 0
    assert len(lines) == 2
    rendered = json.dumps(lines)
    assert "bearer_secret_1234" not in rendered
    assert "super_secret_env_tok_9876" not in rendered
    assert "[REDACTED]" in rendered


def test_deploy_logs_rejects_follow_with_json(tmp_path: Path, capsys):
    code = command.main(
        [
            "deploy",
            "logs",
            "--target",
            "local",
            "--run",
            str(tmp_path),
            "--follow",
            "--format",
            "json",
        ]
    )
    out = capsys.readouterr().out
    assert code == 2
    assert "--follow" in out


def test_deploy_logs_kubernetes_multiplexes_and_redacts():
    pods = {
        "items": [
            {
                "metadata": {
                    "name": "router-0",
                    "labels": {"app.kubernetes.io/component": "router"},
                },
                "spec": {"containers": [{"name": "router"}]},
            },
            {
                "metadata": {
                    "name": "gate-profile-1",
                    "labels": {"app.kubernetes.io/component": "gate"},
                },
                "spec": {"containers": [{"name": "gate"}]},
            },
        ]
    }
    seen_argv: list[list[str]] = []

    def fake_run(argv, **kwargs: Any):
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(pods), stderr="")

    def fake_popen(argv, **kwargs: Any):
        seen_argv.append(list(argv))
        if "router-0" in argv:
            return _FakeProc(["2026-12-28T10:00:02Z token=secret_xyz\n"])
        return _FakeProc(["2026-12-28T10:00:01Z gate step ok\n"])

    redactor = logs.build_redactor({"NARWHAL_API_KEY": "secret_xyz"})
    emitted = logs.read_kubernetes_logs(
        "demo",
        redactor,
        tail=10,
        kubectl="kubectl",
        run_cmd=fake_run,
        popen=fake_popen,
    )

    assert len(seen_argv) == 2
    assert [line.source for line in emitted] == ["gate-profile-1", "router-0"]
    assert "secret_xyz" not in emitted[1].text
    assert "[REDACTED]" in emitted[1].text


def test_ssh_log_argv_enforces_strict_host_keys():
    import pytest

    argv = logs.ssh_log_argv(
        "deploy@host-a.example.com",
        "narwhal-router",
        known_hosts="/tmp/known_hosts",
        jump="bastion@jump.example.com",
        tail=25,
        follow=True,
    )
    assert "-T" in argv
    assert "BatchMode=yes" in argv
    assert "StrictHostKeyChecking=yes" in argv
    assert "UserKnownHostsFile=/tmp/known_hosts" in argv
    assert "GlobalKnownHostsFile=/dev/null" in argv
    assert "ForwardAgent=no" in argv
    assert "PermitLocalCommand=no" in argv
    assert "ClearAllForwardings=yes" in argv
    assert "ProxyJump=bastion@jump.example.com" in argv
    assert "--" in argv
    assert argv[argv.index("--") + 1] == "deploy@host-a.example.com"
    assert "docker logs --timestamps --tail 25 -f narwhal-router" in argv[-1]

    with pytest.raises(ValueError, match="SSH alias"):
        logs.ssh_log_argv("-oProxyCommand=evil", "narwhal-router")


def test_deploy_logs_loads_default_fleet_secrets_and_local_router_token(
    tmp_path: Path, monkeypatch, capsys
):
    from types import SimpleNamespace

    from narwhal.deployment.spec import fleet_spec

    local_dir = tmp_path / "local-run"
    local_dir.mkdir()
    (local_dir / "router-token").write_text("local_bare_token_9999\n", encoding="utf-8")
    (local_dir / "router.log").write_text(
        "2026-12-28T10:00:01Z bare token local_bare_token_9999\n", encoding="utf-8"
    )
    assert (
        command.main(
            ["deploy", "logs", "--target", "local", "--run", str(local_dir), "--format", "json"]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "local_bare_token_9999" not in out
    assert "[REDACTED]" in out

    ssh_ws = tmp_path / "ssh-ws"
    ssh_ws.mkdir()
    (ssh_ws / "narwhal-fleet.yaml").write_text(
        "apiVersion: narwhal-inference.com/v1alpha1\nkind: NarwhalFleet\nspec:\n  ssh: {}\n",
        encoding="utf-8",
    )
    ssh_run = ssh_ws / "run1"
    ssh_run.mkdir()
    (ssh_run / "stage.log").write_text(
        "2026-12-28T10:00:01Z leaked bare_fleet_secret_7777\n", encoding="utf-8"
    )
    monkeypatch.chdir(ssh_ws)
    monkeypatch.setattr(
        fleet_spec,
        "load",
        lambda path, **kw: SimpleNamespace(env={"NARWHAL_ROUTER_TOKEN": "bare_fleet_secret_7777"}),
    )
    assert command.main(["deploy", "logs", "--run", str(ssh_run), "--format", "json"]) == 0
    ssh_out = capsys.readouterr().out
    assert "bare_fleet_secret_7777" not in ssh_out
    assert "[REDACTED]" in ssh_out


def test_multiplex_streams_never_mutates_caller_stop_event_on_eof_or_error():
    import threading

    import pytest

    from narwhal.deployment import logs as deploy_logs

    shared = threading.Event()
    redactor = deploy_logs.build_redactor()
    lines = deploy_logs.multiplex_streams(
        [("router-0", "router", iter(["ready\n"]))],
        redactor,
        follow=True,
        stop_event=shared,
    )
    assert len(lines) == 1
    assert shared.is_set() is False

    def failing_iter():
        yield "before-crash\n"
        raise OSError("broken stream")

    with pytest.raises(OSError, match="broken stream"):
        deploy_logs.multiplex_streams(
            [("router-1", "router", failing_iter())],
            redactor,
            follow=True,
            stop_event=shared,
        )
    assert shared.is_set() is False
