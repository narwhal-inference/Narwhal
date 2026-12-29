"""Tests for the Helm chart router and engine NetworkPolicy resources."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from tools.maintenance import chart_check

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy/helm/narwhal"


def helm() -> str:
    """Path of helm, from `make chart-tools` or the PATH."""
    local = ROOT / "local/bin/helm"
    found = str(local) if local.is_file() else shutil.which("helm")
    if found is None:
        if "helm" in os.environ.get("NARWHAL_REQUIRE_TOOLS", "").split(","):
            pytest.fail("helm is not present; run make chart-tools")
        pytest.skip("helm is not present")
    return found


def render(values: dict, tmp_path: Path) -> dict[tuple[str, str], dict]:
    """Objects that the chart renders for the values, by kind and name."""
    path = tmp_path / "values.json"
    path.write_text(json.dumps(values))
    rendered = subprocess.run(
        [helm(), "template", "narwhal", str(CHART), "--namespace", "example", "-f", str(path)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    found = [item for item in yaml.safe_load_all(rendered) if item]
    return {(item["kind"], item["metadata"]["name"]): item for item in found}


@pytest.mark.slow
def test_engine_egress_policy_allows_dns_and_fleet_peers_without_media_hosts(tmp_path):
    objects = render(chart_check.values(), tmp_path)

    policy = objects["NetworkPolicy", "narwhal-engines"]
    spec = policy["spec"]
    assert spec["policyTypes"] == ["Egress"]
    assert spec["podSelector"] == {
        "matchLabels": {"app.kubernetes.io/name": "narwhal"},
        "matchExpressions": [
            {
                "key": "app.kubernetes.io/component",
                "operator": "In",
                "values": ["engine", "direct-engine"],
            }
        ],
    }
    assert spec["egress"] == [
        {
            "to": [{"namespaceSelector": {}}],
            "ports": [
                {"protocol": "UDP", "port": 53},
                {"protocol": "TCP", "port": 53},
            ],
        },
        {
            "to": [
                {
                    "podSelector": {
                        "matchLabels": {"app.kubernetes.io/name": "narwhal"},
                        "matchExpressions": [
                            {
                                "key": "app.kubernetes.io/component",
                                "operator": "In",
                                "values": ["engine", "direct-engine"],
                            }
                        ],
                    }
                },
                {
                    "podSelector": {
                        "matchLabels": {
                            "app.kubernetes.io/name": "narwhal",
                            "app.kubernetes.io/component": "router",
                        }
                    }
                },
            ]
        },
    ]


@pytest.mark.slow
def test_engine_egress_policy_includes_model_store_and_media_hosts(tmp_path):
    model_store = [{"ipBlock": {"cidr": "198.51.100.10/32"}}]
    media_hosts = [{"ipBlock": {"cidr": "203.0.113.20/32"}}]
    values = chart_check.values()
    values["networkPolicy"] = {
        "enabled": True,
        "engineEgress": {
            "enabled": True,
            "modelStore": model_store,
            "mediaHosts": media_hosts,
        },
    }

    objects = render(values, tmp_path)

    egress = objects["NetworkPolicy", "narwhal-engines"]["spec"]["egress"]
    assert {"to": model_store} in egress
    assert {"to": media_hosts} in egress


@pytest.mark.slow
def test_engine_egress_policy_can_be_disabled_independently(tmp_path):
    values = chart_check.values()
    values["networkPolicy"] = {"enabled": True, "engineEgress": {"enabled": False}}

    objects = render(values, tmp_path)

    assert ("NetworkPolicy", "narwhal-routers") in objects
    assert ("NetworkPolicy", "narwhal-engines") not in objects

    values["networkPolicy"] = {"enabled": False}
    disabled = render(values, tmp_path)
    assert ("NetworkPolicy", "narwhal-routers") not in disabled
    assert ("NetworkPolicy", "narwhal-engines") not in disabled


@pytest.mark.slow
def test_engine_egress_policy_renders_with_earlier_release_values(tmp_path):
    values = chart_check.values()
    values["networkPolicy"] = {"enabled": True}

    objects = render(values, tmp_path)

    assert ("NetworkPolicy", "narwhal-engines") in objects


@pytest.mark.slow
def test_engine_egress_policy_includes_api_server_and_extra_dns_peers(tmp_path):
    api_server = [{"ipBlock": {"cidr": "192.0.2.1/32"}}]
    extra_dns = [{"ipBlock": {"cidr": "169.254.20.10/32"}}]
    values = chart_check.values()
    values["networkPolicy"] = {
        "enabled": True,
        "engineEgress": {
            "enabled": True,
            "apiServer": api_server,
            "dns": extra_dns,
        },
    }

    objects = render(values, tmp_path)

    egress = objects["NetworkPolicy", "narwhal-engines"]["spec"]["egress"]
    assert egress[0] == {
        "to": [{"namespaceSelector": {}}, *extra_dns],
        "ports": [
            {"protocol": "UDP", "port": 53},
            {"protocol": "TCP", "port": 53},
        ],
    }
    assert {"to": api_server} in egress
