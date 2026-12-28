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
    argv = logs.ssh_log_argv(
        "deploy@host-a.example.com",
        "narwhal-router",
        known_hosts="/tmp/known_hosts",
        tail=25,
        follow=True,
    )
    assert "BatchMode=yes" in argv
    assert "StrictHostKeyChecking=yes" in argv
    assert "UserKnownHostsFile=/tmp/known_hosts" in argv
    assert "docker logs --timestamps --tail 25 -f narwhal-router" in argv[-1]
