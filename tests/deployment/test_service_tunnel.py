"""Tests for `--service` presets and port reassignment in `narwhal deploy tunnel`."""

from __future__ import annotations

import socket
from types import SimpleNamespace

import pytest

from narwhal import command
from narwhal.deployment import tunnel_services


def test_parse_services_expands_all_and_deduplicates():
    assert tunnel_services.parse_services(["router,grafana", "router"]) == [
        "router",
        "grafana",
    ]
    assert tunnel_services.parse_services(["all"]) == [
        "router",
        "grafana",
        "prometheus",
        "witness",
    ]
    assert tunnel_services.parse_services(["all"], target="kubernetes") == [
        "router",
        "grafana",
        "prometheus",
    ]
    with pytest.raises(ValueError, match="no witness service"):
        tunnel_services.parse_services(["witness"], target="kubernetes")
    with pytest.raises(ValueError, match="unknown service"):
        tunnel_services.parse_services(["mystery"])


def test_pick_local_port_reassigns_when_preferred_port_is_busy():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as holder:
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        busy_port = int(holder.getsockname()[1])

        chosen, reassigned = tunnel_services.pick_local_port(busy_port)

    assert reassigned is True
    assert chosen != busy_port
    assert 1 <= chosen <= 65535


def test_resolve_ssh_forwards_and_render_panel(capsys):
    hosts = [
        SimpleNamespace(id="h1", roles=("router", "load-balancer")),
        SimpleNamespace(id="h2", roles=("witness",)),
    ]
    pairs = tunnel_services.resolve_ssh_forwards(
        ["router", "grafana", "witness"],
        [(19000, 9000)],
        hosts,
        {"NARWHAL_LOAD_BALANCER_URL": "http://127.0.0.1:8080"},
        port_picker=lambda port: (port + 100, True) if port == 8080 else (port, False),
    )

    entries = [entry for _, entry in pairs]
    assert [e.service for e in entries] == ["router", "grafana", "witness", "router:9000"]
    assert entries[0].local_port == 8180
    assert entries[0].reassigned is True
    assert entries[2].remote_target == "h2:127.0.0.1:8470"

    tunnel_services.render_forwards(entries)
    out = capsys.readouterr().out
    assert "Active Port Forwards" in out
    assert "reassigned from :8080" in out
    assert "http://127.0.0.1:8180" in out


def test_run_kubernetes_tunnels_assembles_port_forward_argv():
    seen: list[list[str]] = []

    class _FakeProc:
        def __init__(self, argv, **kwargs):
            seen.append(list(argv))

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

        def terminate(self):
            pass

        def kill(self):
            pass

    entries = tunnel_services.resolve_k8s_forwards(
        "demo",
        ["router", "grafana"],
        [(18080, 8000)],
        port_picker=lambda port: (port, False),
    )
    code = tunnel_services.run_kubernetes_tunnels(
        "demo",
        entries,
        kubectl="kubectl",
        popen=_FakeProc,
    )

    assert code == 0
    assert seen == [
        ["kubectl", "-n", "demo", "port-forward", "svc/haproxy", "8000:8000"],
        ["kubectl", "-n", "demo", "port-forward", "svc/grafana", "3000:3000"],
        ["kubectl", "-n", "demo", "port-forward", "svc/haproxy", "18080:8000"],
    ]


def test_run_kubernetes_tunnels_raises_on_nonzero_exit():
    class _FailProc:
        def __init__(self, argv, **kwargs):
            pass

        def poll(self):
            return 1

        def terminate(self):
            pass

        def kill(self):
            pass

    entries = tunnel_services.resolve_k8s_forwards(
        "demo",
        ["router"],
        [],
        port_picker=lambda port: (port, False),
    )
    with pytest.raises(RuntimeError, match="exited 1"):
        tunnel_services.run_kubernetes_tunnels(
            "demo",
            entries,
            kubectl="kubectl",
            popen=_FailProc,
        )


def test_deploy_tunnel_rejects_local_and_missing_targets(capsys):
    with pytest.raises(SystemExit):
        command.main(["deploy", "tunnel", "--target", "local", "--service", "router"])

    code = command.main(["deploy", "tunnel", "--target", "ssh"])
    assert code == 2
    assert "--service" in capsys.readouterr().err


def test_ssh_tunnels_terminates_sibling_on_failure(tmp_path, monkeypatch):
    from narwhal.deployment.pipeline.commands import RemoteError
    from narwhal.deployment.spec import hosts as hosts_mod

    known = tmp_path / "known_hosts"
    known.write_text("", encoding="utf-8")
    h1 = hosts_mod.Host("h1", "NARWHAL_H1_SSH", None, ("router",))
    h2 = hosts_mod.Host("h2", "NARWHAL_H2_SSH", None, ("witness",))
    env = {
        "NARWHAL_SSH_KNOWN_HOSTS": str(known),
        "NARWHAL_H1_SSH": "deploy@host-a.example.com",
        "NARWHAL_H2_SSH": "deploy@host-b.example.com",
    }
    ssh = hosts_mod.SSH(env, tmp_path / "logs")
    ended: list[str] = []

    class _FakeProc:
        def __init__(self, name: str, code: int | None) -> None:
            self.name = name
            self.returncode = code

        def poll(self) -> int | None:
            return self.returncode

    procs = [_FakeProc("h1", 255), _FakeProc("h2", None)]
    calls = iter(procs)

    monkeypatch.setattr(hosts_mod.subprocess, "Popen", lambda *a, **kw: next(calls))

    def fake_end(proc):
        ended.append(proc.name)
        proc.returncode = -15

    monkeypatch.setattr(hosts_mod, "_end", fake_end)
    with pytest.raises(RemoteError):
        ssh.tunnels(
            [
                (h1, ["127.0.0.1:8000:127.0.0.1:8000"]),
                (h2, ["127.0.0.1:8470:127.0.0.1:8470"]),
            ]
        )
    assert ended == ["h2"]
