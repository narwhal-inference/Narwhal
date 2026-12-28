"""Tests for `narwhal fleet logs` multiplexing, redaction, and signals."""

from __future__ import annotations

import json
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


def test_fleet_logs_local_interleaves_and_respects_tail(tmp_path: Path, capsys):
    (tmp_path / "router.log").write_text(
        "2026-12-28T10:00:01Z r1\n2026-12-28T10:00:03Z r2\n", encoding="utf-8"
    )
    (tmp_path / "engine-0.log").write_text(
        "2026-12-28T10:00:02Z e1\n2026-12-28T10:00:04Z e2\n", encoding="utf-8"
    )

    code = command.main(
        ["fleet", "logs", "all", "--target", "local", "--run", str(tmp_path), "--format", "json"]
    )
    lines = json.loads(capsys.readouterr().out)["data"]["lines"]

    assert code == 0
    assert [line["text"] for line in lines] == ["r1", "e1", "r2", "e2"]

    code_single = command.main(
        [
            "fleet",
            "logs",
            "router",
            "--target",
            "local",
            "--run",
            str(tmp_path),
            "--tail",
            "1",
        ]
    )
    out = capsys.readouterr().out
    assert code_single == 0
    assert "r2" in out
    assert "r1" not in out


def test_fleet_logs_ssh_multiplexes_and_redacts_secrets():
    redactor = logs.build_redactor({}, extra_secrets=["canary_tok_555"])

    def fake_popen(argv, **kwargs: Any):
        if "narwhal-router" in argv[-1]:
            return _FakeProc(["2026-12-28T10:00:02Z auth=canary_tok_555\n"])
        return _FakeProc(["2026-12-28T10:00:01Z ready Authorization: Bearer raw_bearer_777\n"])

    emitted = logs.read_ssh_container_logs(
        [
            ("h1:router", "router", "deploy@host-a.example.com", "narwhal-router"),
            ("h2:engine-1", "engine-1", "deploy@host-b.example.com", "narwhal-engine-1"),
        ],
        redactor,
        popen=fake_popen,
    )

    assert [line.source for line in emitted] == ["h2:engine-1", "h1:router"]
    assert "raw_bearer_777" not in emitted[0].text
    assert "canary_tok_555" not in emitted[1].text


def test_fleet_logs_rejects_follow_with_json(tmp_path: Path, capsys):
    code = command.main(
        [
            "fleet",
            "logs",
            "router",
            "--target",
            "local",
            "--run",
            str(tmp_path),
            "--follow",
            "--format",
            "json",
        ]
    )
    assert code == 2
    assert "--follow" in capsys.readouterr().out


def test_fleet_logs_keyboard_interrupt_returns_130(tmp_path: Path, monkeypatch):
    def boom(*args: Any, **kwargs: Any):
        raise KeyboardInterrupt

    monkeypatch.setattr(logs, "read_local_logs", boom)
    code = command.main(["fleet", "logs", "router", "--target", "local", "--run", str(tmp_path)])
    assert code == 130


def test_fleet_logs_routers_plural_and_multisource_tail(tmp_path: Path, capsys):
    (tmp_path / "router.log").write_text(
        "2026-12-28T10:00:01Z r1\n2026-12-28T10:00:03Z r2\n", encoding="utf-8"
    )
    (tmp_path / "standby-router.log").write_text(
        "2026-12-28T10:00:02Z s1\n2026-12-28T10:00:04Z s2\n", encoding="utf-8"
    )
    code = command.main(
        [
            "fleet",
            "logs",
            "routers",
            "--target",
            "local",
            "--run",
            str(tmp_path),
            "--tail",
            "2",
            "--format",
            "json",
        ]
    )
    lines = json.loads(capsys.readouterr().out)["data"]["lines"]
    assert code == 0
    assert [line["text"] for line in lines] == ["r2", "s2"]


def test_resolve_ssh_entries_uses_run_id_container_names(tmp_path: Path, monkeypatch):
    from narwhal.deployment.pipeline import run_record

    run_id = "a" * 32
    discover_dir = tmp_path / "discover" / "config"
    discover_dir.mkdir(parents=True)
    (discover_dir / "hosts.local.json").write_text(
        json.dumps(
            {
                "hosts": [
                    {
                        "id": "h1",
                        "ssh_env": "NARWHAL_H1_SSH",
                        "roles": ["router", "engine-1"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / run_record.RECORD).write_text("{}", encoding="utf-8")
    fake_record = {
        "run_id": run_id,
        "stages": {
            "discover": {"directory": "discover"},
            "router-start": {
                "processes": [
                    {
                        "host": "h1",
                        "name": "router",
                        "container": f"narwhal-{run_id}-router",
                    }
                ]
            },
        },
    }
    monkeypatch.setattr(run_record, "read", lambda _dir: fake_record)
    entries = logs.resolve_ssh_entries(
        tmp_path,
        {"NARWHAL_H1_SSH": "deploy@host-a.example.com"},
        targets=["routers", "engines"],
    )
    assert entries == [
        ("h1:router", "router", "deploy@host-a.example.com", f"narwhal-{run_id}-router"),
        ("h1:engine-1", "engine-1", "deploy@host-a.example.com", f"narwhal-{run_id}-engine-1"),
    ]
