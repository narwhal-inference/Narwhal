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
    k8s_commands._sync_cluster_view(view, fleet)
    assert view.rows[first].instances["i1"].state == progress.REUSED
    assert "prev-run-42" in view.rows[first].instances["i1"].status
    view.succeeded("Kubernetes fleet is ready", [("Namespace", "ns"), ("Engines", "1/2")])
    text = ANSI.sub("", buf.getvalue())
    assert "Kubernetes fleet is ready" in text
    assert "engines 1/2" in view.latest
