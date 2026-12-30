"""Tests for stage synchronization of Kubernetes `progress.View` in a headless console."""

from __future__ import annotations

import io
import re

from rich.console import Console

from narwhal.deployment.kubernetes import commands as k8s_commands
from narwhal.deployment.kubernetes.graph import KUBERNETES_GRAPH
from narwhal.deployment.pipeline import progress
from narwhal.deployment.spec.fleet_resource import identity as fleet_resource

ANSI = re.compile(r"\x1b\[[0-9;]*m")


def test_sync_cluster_view_maps_stage_conditions_and_activity():
    buf = io.StringIO()
    console = Console(file=buf, width=100, force_terminal=True, color_system="standard")
    view = progress.View(
        console,
        title="narwhal deploy run",
        refresh_per_second=0,
        heading=progress.Heading(fleet="ns", hosts="ns", chips=("kubernetes", "ns")),
    )
    stages = list(KUBERNETES_GRAPH.stages.values())
    view.begin(stages, {}, {})
    first = stages[0].name
    second = stages[1].name
    fleet = {
        "status": {
            "stage": second,
            "engines": "1/2",
            "stages": {
                first: {"passed": 2, "total": 2},
                second: {"passed": 1, "total": 2},
            },
            "conditions": [
                {
                    "type": fleet_resource.stage_condition(first),
                    "status": "True",
                    "reason": "Reused",
                    "message": "",
                },
                {
                    "type": fleet_resource.stage_condition(second),
                    "status": "False",
                    "reason": "Running",
                    "message": "",
                },
            ],
        },
        "spec": {"reuseFrom": "prev-run-42"},
    }
    k8s_commands.sync_cluster_view(view, fleet)
    assert view.rows[first].instances["i1"].state == progress.REUSED
    assert "prev-run-42" in view.rows[first].instances["i1"].status
    view.succeeded("Kubernetes fleet is ready", [("Namespace", "ns"), ("Engines", "1/2")])
    text = ANSI.sub("", buf.getvalue())
    assert "Kubernetes fleet is ready" in text
    assert "engines 1/2" in view.latest


def test_cluster_roll_renders_frameless_summary_and_notifies_ready_and_timeout(
    tmp_path, monkeypatch, capsys
):
    import argparse
    import contextlib
    from types import SimpleNamespace

    from narwhal.deployment.kubernetes import cli as kubernetes_cli
    from narwhal.deployment.spec.fleet_resource.crd import with_defaults

    class _FakeTTY(io.StringIO):
        def isatty(self) -> bool:
            return True

    live_fleet = with_defaults(
        {
            "apiVersion": "narwhal-inference.com/v1alpha1",
            "kind": "NarwhalFleet",
            "metadata": {"name": "fleet", "namespace": "ns", "uid": "u1", "generation": 1},
            "spec": {
                "engines": {
                    "image": "ghcr.io/example/engine@sha256:" + "1" * 64,
                    "model": {"name": "m"},
                    "nodeCount": 2,
                    "modelVolume": {"persistentVolumeClaim": {"claimName": "models"}},
                },
                "release": {"version": "0.64.1", "manifestSha256": "a" * 64},
            },
            "status": {"stage": "router-start", "engines": "2/2"},
        }
    )
    wanted_fleet = {
        "apiVersion": "narwhal-inference.com/v1alpha1",
        "kind": "NarwhalFleet",
        "metadata": {"name": "fleet", "namespace": "ns"},
        "spec": {
            "engines": {
                "image": "ghcr.io/example/engine@sha256:" + "2" * 64,
                "model": {"name": "m"},
                "nodeCount": 2,
                "modelVolume": {"persistentVolumeClaim": {"claimName": "models"}},
            },
            "release": {"version": "0.64.1", "manifestSha256": "a" * 64},
        },
    }
    outcome_state = {"outcome": "ready"}

    class _FakeSession:
        def __init__(self, directory, env, announce=None, logs=None):
            self.directory = directory
            self.env = env
            self.announce = announce

        def check_target(self) -> None:
            return None

        def check_bound(self, _live) -> None:
            return None

        def live(self):
            return live_fleet

        def apply(self, fleet, dry_run=False):
            return {**fleet, "metadata": {**live_fleet["metadata"], "generation": 2}}

        def bind(self, _live) -> None:
            return None

        def follow(self, *, uid, stopped, timeout_s, stale_stall=None, on_update=None):
            if on_update is not None:
                on_update(live_fleet)
            return kubernetes_cli.Followed(
                outcome=outcome_state["outcome"],
                fleet=live_fleet,
                stall=None,
            )

        def export(self):
            return SimpleNamespace(data=lambda: {})

    monkeypatch.setattr(kubernetes_cli, "Session", _FakeSession)
    monkeypatch.setattr(kubernetes_cli, "locked", lambda _directory: contextlib.nullcontext())
    monkeypatch.setattr(kubernetes_cli, "spec_managers", lambda _live: [])
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("NARWHAL_NOTIFY", "osc9")
    monkeypatch.delenv("NO_COLOR", raising=False)

    tty = _FakeTTY()
    console = Console(file=tty, width=100, force_terminal=True, color_system="standard")
    monkeypatch.setattr(progress, "terminal", lambda json=False: None if json else console)

    run_dir = tmp_path / "k8s-roll-run"
    args = argparse.Namespace(
        action="roll",
        target="kubernetes",
        fleet=tmp_path / "fleet.yaml",
        fleet_document=wanted_fleet,
        run=run_dir,
        timeout=30.0,
        stop_after=None,
        allow_outage=False,
        release=None,
        release_manifest=None,
        skip_signature_check=False,
        until=None,
    )
    env = {"NARWHAL_KUBERNETES_NAMESPACE": "ns"}

    code = k8s_commands.CLUSTER_COMMANDS["roll"](args, env)
    raw = tty.getvalue()
    assert code == 0
    assert "\x1b]9;narwhal deploy roll: done\x07" in raw
    cleaned = ANSI.sub("", raw.replace("\x1b]9;narwhal deploy roll: done\x07", ""))
    assert "Kubernetes rollout is ready" in cleaned
    for border in ("╭", "╮", "╰", "╯", "┌", "┐", "└", "┘"):
        assert border not in cleaned
    _ = capsys.readouterr()

    outcome_state["outcome"] = "timeout"
    fail_tty = _FakeTTY()
    fail_console = Console(file=fail_tty, width=100, force_terminal=True, color_system="standard")
    monkeypatch.setattr(progress, "terminal", lambda json=False: None if json else fail_console)

    fail_code = k8s_commands.CLUSTER_COMMANDS["roll"](args, env)
    fail_raw = fail_tty.getvalue()
    err_out = capsys.readouterr().err
    assert fail_code == 4
    assert "\x1b]9;narwhal deploy roll: failed\x07" in fail_raw
    assert "narwhal: deploy roll:" in err_out
    assert "narwhal: deploy run:" not in err_out
