"""Tests for `narwhal observe status` and `narwhal observe down` lifecycle commands."""

from __future__ import annotations

import io
import json

import pytest

from narwhal import command
from narwhal.observability.stack import cli as observe_cli

COMPOSE_VERSION = ["docker", "compose", "version"]
SERVICES = ("prometheus", "grafana", "renderer")


class _FakeTTYOut(io.StringIO):
    def isatty(self) -> bool:
        return True


def _register_service(
    fp,
    service: str,
    *,
    cid: str | None,
    status: str = "running",
    restarting: bool = False,
) -> None:
    fp.register(
        ["docker", "compose", fp.any(), "ps", "--all", "--quiet", service],
        stdout="" if cid is None else f"{cid}\n",
    )
    if cid is not None:
        config_map = {
            "prometheus": {
                "Image": "prom/prometheus:v3.16.0",
                "Cmd": ["--web.listen-address=127.0.0.1:9090"],
            },
            "grafana": {
                "Image": "grafana/grafana:13.3.2",
                "Env": ["GF_SERVER_HTTP_ADDR=127.0.0.1", "GF_SERVER_HTTP_PORT=3000"],
            },
            "renderer": {
                "Image": "grafana/grafana-image-renderer:v5.12.12",
                "Env": ["SERVER_ADDR=127.0.0.1:8081"],
            },
        }[service]
        fp.register(
            ["docker", "inspect", cid],
            stdout=json.dumps(
                [
                    {
                        "State": {"Status": status, "Restarting": restarting},
                        "Config": config_map,
                    }
                ]
            ),
        )


def test_observe_status_running_stopped_and_degraded_json(tmp_path, monkeypatch, fp, capsys):
    monkeypatch.chdir(tmp_path)

    fp.register(COMPOSE_VERSION)
    for idx, svc in enumerate(SERVICES, start=1):
        _register_service(fp, svc, cid=f"{idx:012d}" + "a" * 52, status="running")

    code_run = command.main(["observe", "status", "--fleet-name", "prod", "--format", "json"])
    payload_run = json.loads(capsys.readouterr().out)
    assert code_run == 0
    assert payload_run["status"] == "success"
    assert payload_run["data"]["status"] == "running"
    assert payload_run["data"]["project"] == "narwhal-observability-prod"
    assert [row["service"] for row in payload_run["data"]["services"]] == list(SERVICES)
    assert [row["port"] for row in payload_run["data"]["services"]] == [9090, 3000, 8081]
    assert not (tmp_path / "runs").exists()

    fp.register(COMPOSE_VERSION)
    for svc in SERVICES:
        _register_service(fp, svc, cid=None)

    code_stop = command.main(["observe", "status", "--fleet-name", "prod", "--format", "json"])
    payload_stop = json.loads(capsys.readouterr().out)
    assert code_stop == 0
    assert payload_stop["status"] == "success"
    assert payload_stop["data"]["status"] == "stopped"

    fp.register(COMPOSE_VERSION)
    _register_service(fp, "prometheus", cid="1" * 64, status="running")
    _register_service(fp, "grafana", cid="2" * 64, status="exited")
    _register_service(fp, "renderer", cid=None)

    code_deg = command.main(["observe", "status", "--fleet-name", "prod", "--format", "json"])
    payload_deg = json.loads(capsys.readouterr().out)
    assert code_deg == 3
    assert payload_deg["status"] == "degraded"
    assert payload_deg["data"]["status"] == "degraded"


def test_observe_status_renders_simple_head_table_on_tty_and_plain_lines_on_pipe():
    document = {
        "fleet": "prod",
        "project": "narwhal-observability-prod",
        "status": "running",
        "services": [
            {
                "service": "prometheus",
                "label": "Prometheus",
                "state": "running",
                "container_id": "111122223333",
                "image": "prom/prometheus",
                "restarting": False,
                "listener": "127.0.0.1:9090",
                "port": 9090,
                "url": "http://127.0.0.1:9090",
            },
            {
                "service": "grafana",
                "label": "Grafana",
                "state": "running",
                "container_id": "444455556666",
                "image": "grafana/grafana",
                "restarting": False,
                "listener": "127.0.0.1:3000",
                "port": 3000,
                "url": "http://127.0.0.1:3000",
            },
            {
                "service": "renderer",
                "label": "Grafana image renderer",
                "state": "running",
                "container_id": "777788889999",
                "image": "grafana/grafana-image-renderer",
                "restarting": False,
                "listener": "127.0.0.1:8081",
                "port": 8081,
                "url": "http://127.0.0.1:8081",
            },
        ],
    }

    tty_out = _FakeTTYOut()
    observe_cli.render_status(document, file=tty_out)
    tty_rendered = tty_out.getvalue()
    assert "narwhal observe status (prod, running)" in tty_rendered
    assert "http://127.0.0.1:9090" in tty_rendered
    assert "http://127.0.0.1:3000" in tty_rendered
    assert "╭" not in tty_rendered
    assert "┌" not in tty_rendered

    pipe_out = io.StringIO()
    observe_cli.render_status(document, file=pipe_out)
    pipe_rendered = pipe_out.getvalue()
    assert "narwhal-observability-prod (prod): running" in pipe_rendered
    assert "prometheus: running  http://127.0.0.1:9090  (111122223333)" in pipe_rendered


def test_observe_down_stops_project_and_supports_volumes_in_text_and_json(
    tmp_path, monkeypatch, fp, capsys
):
    monkeypatch.chdir(tmp_path)

    fp.register(COMPOSE_VERSION)
    down_plain = fp.register(["docker", "compose", fp.any(), "down"])
    code_text = command.main(["observe", "down", "--fleet-name", "prod"])
    out_text = capsys.readouterr().out
    assert code_text == 0
    assert "stopped narwhal-observability-prod" in out_text
    cmd_args = down_plain.last_call.args
    assert cmd_args[cmd_args.index("--project-name") + 1] == "narwhal-observability-prod"
    assert "--volumes" not in cmd_args

    fp.register(COMPOSE_VERSION)
    down_vols = fp.register(["docker", "compose", fp.any(), "down", "--volumes"])
    code_json = command.main(
        ["observe", "down", "--fleet-name", "prod", "--volumes", "--format", "json"]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code_json == 0
    assert down_vols.call_count() == 1
    assert payload["status"] == "success"
    assert payload["data"] == {
        "fleet": "prod",
        "project": "narwhal-observability-prod",
        "status": "stopped",
        "volumes_removed": True,
    }


@pytest.mark.parametrize("subcmd", ["status", "down"])
def test_observe_status_and_down_report_clean_error_when_docker_unavailable(
    tmp_path, monkeypatch, fp, capsys, subcmd
):
    monkeypatch.chdir(tmp_path)

    fp.register(COMPOSE_VERSION, returncode=1, stderr="docker daemon unreachable\n")
    code = command.main(["observe", subcmd])
    err = capsys.readouterr().err
    assert code == 4
    assert "docker-compose-plugin" in err

    fp.register(COMPOSE_VERSION, returncode=1, stderr="docker daemon unreachable\n")
    code_json = command.main(["observe", subcmd, "--format", "json"])
    payload = json.loads(capsys.readouterr().out)
    assert code_json == 4
    assert payload["status"] == "error"
    assert "docker-compose-plugin" in payload["errors"][0]["message"]
