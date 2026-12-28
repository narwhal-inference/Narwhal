"""Tests for offline NarwhalFleet YAML validation, inspection, and config diff."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

from narwhal.config.cli import main

MODEL_CONFIG = {
    "architectures": ["TestForCausalLM"],
    "num_hidden_layers": 32,
    "num_attention_heads": 32,
    "num_key_value_heads": 8,
    "head_dim": 128,
    "hidden_size": 4096,
    "intermediate_size": 11008,
    "vocab_size": 32000,
    "max_position_embeddings": 16384,
    "torch_dtype": "bfloat16",
}


def _ssh_manifest(
    *,
    ttft_s: str = "2.0",
    tpot_s: str = "0.05",
    secrets_file: str = "/nonexistent/fleet-secrets.yaml",
) -> dict[str, object]:
    return {
        "apiVersion": "narwhal-inference.com/v1alpha1",
        "kind": "NarwhalFleet",
        "metadata": {"name": "fleet"},
        "spec": {
            "release": {"version": "0.65.0", "manifestSha256": "a" * 64},
            "engines": {
                "image": "registry.example.com/engine@sha256:" + "b" * 64,
                "model": {"name": "served-model", "treeSha256": "c" * 64},
                "nodes": [{"node": "host-a"}, {"node": "host-b"}],
            },
            "slo": {"ttftS": ttft_s, "tpotS": tpot_s},
            "ssh": {
                "knownHosts": "ssh.known_hosts",
                "secretsFile": secrets_file,
                "modelDir": "/srv/models/served-model",
                "runDir": "/srv/narwhal-run",
                "hosts": [
                    {"name": "host-a", "destination": "deploy@host-a.example.com"},
                    {"name": "host-b", "destination": "deploy@host-b.example.com"},
                ],
                "router": {"host": "host-a", "url": "http://192.0.2.11:8000"},
            },
        },
    }


def _k8s_manifest(*, replicas: int = 1, secret_name: str = "router-token-a") -> dict[str, object]:
    return {
        "apiVersion": "narwhal-inference.com/v1alpha1",
        "kind": "NarwhalFleet",
        "metadata": {"name": "fleet", "namespace": "narwhal-test"},
        "spec": {
            "engines": {
                "image": "registry.example.com/engine@sha256:" + "b" * 64,
                "model": {"name": "served-model"},
                "modelVolume": {"nfs": {"server": "192.0.2.20", "path": "/models"}},
                "nodeCount": 2,
            },
            "haproxy": {"replicas": replicas},
            "controlTokenSecret": {"name": secret_name, "key": "token"},
            "slo": {"ttftS": "2.0", "tpotS": "0.05"},
        },
    }


def _local_manifest(*, engine_count: int = 2) -> dict[str, object]:
    return {
        "apiVersion": "narwhal-inference.com/v1alpha1",
        "kind": "NarwhalFleet",
        "metadata": {"name": "fleet"},
        "spec": {
            "local": {
                "template": "direct-ernie45-03b-v1.json",
                "engineCount": engine_count,
                "portBase": 18000,
            }
        },
    }


def _write_yaml(path: Path, doc: dict[str, object]) -> Path:
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return path


def test_validate_and_inspect_ssh_yaml_offline_without_secrets_file(tmp_path, capsys):
    path = _write_yaml(tmp_path / "narwhal-fleet.yaml", _ssh_manifest())

    assert main(["validate", "--fleet", str(path)]) == 0
    out, err = capsys.readouterr()
    assert err == ""
    assert f"Validated {path.resolve()}: NarwhalFleet (ssh, 2 engines)" in out

    assert main(["inspect", "--fleet", str(path)]) == 0
    out = capsys.readouterr().out
    unwrapped = re.sub(r"[│\s]+", "", out)
    assert "NarwhalFleet(ssh)" in unwrapped
    assert "served-model" in out
    assert "2 engines" in out


def test_inspect_ssh_yaml_with_model_reports_ttft_budget(tmp_path, capsys):
    path = _write_yaml(tmp_path / "narwhal-fleet.yaml", _ssh_manifest(ttft_s="5.0"))
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    (model_dir / "config.json").write_text(json.dumps(MODEL_CONFIG), encoding="utf-8")

    assert (
        main(["inspect", "--fleet", str(path), "--model", str(model_dir), "--format", "json"]) == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "success"
    assert payload["data"]["target"] == "ssh"
    assert payload["data"]["estimate"]["verdict"] in ("fits", "close", "exceeds")


def test_validate_kubernetes_and_local_yaml_offline(tmp_path, capsys):
    k8s_path = _write_yaml(tmp_path / "k8s-fleet.yaml", _k8s_manifest())
    assert main(["validate", "--fleet", str(k8s_path)]) == 0
    assert "NarwhalFleet (kubernetes, 2 engines)" in capsys.readouterr().out

    local_path = _write_yaml(tmp_path / "local-fleet.yaml", _local_manifest(engine_count=3))
    assert main(["validate", "--fleet", str(local_path)]) == 0
    assert "NarwhalFleet (local, 3 engines)" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("doc", "expected"),
    [
        (_k8s_manifest() | {"metadata": {"name": "fleet"}}, "metadata.namespace"),
        (
            {
                **_k8s_manifest(),
                "spec": {
                    **_k8s_manifest()["spec"],  # type: ignore[dict-item]
                    "local": {"template": "direct-ernie45-03b-v1.json"},
                },
            },
            "spec.local",
        ),
        (
            {
                "apiVersion": "narwhal-inference.com/v1alpha1",
                "kind": "NarwhalFleet",
                "metadata": {"name": "fleet"},
                "spec": {"ssh": {"hosts": []}},
            },
            "spec.ssh",
        ),
    ],
    ids=["k8s-missing-namespace", "k8s-with-local", "ssh-missing-required"],
)
def test_invalid_yaml_exits_2_with_field_path(tmp_path, capsys, doc, expected):
    path = _write_yaml(tmp_path / "bad.yaml", doc)

    status = main(["validate", "--fleet", str(path)])

    out, err = capsys.readouterr()
    assert status == 2
    assert out == ""
    assert expected in err


def test_inspect_model_rejects_router_json(fleet, write_fleet, tmp_path, capsys):
    path = write_fleet(fleet)
    status = main(["inspect", "--fleet", str(path), "--model", str(tmp_path)])
    assert status == 2
    assert "NarwhalFleet YAML" in capsys.readouterr().err


def test_diff_yaml_reports_changes_and_redacts_secret_references(tmp_path, capsys):
    left = _write_yaml(
        tmp_path / "left.yaml",
        _k8s_manifest(replicas=1, secret_name="very-secret-name-one"),
    )
    right = _write_yaml(
        tmp_path / "right.yaml",
        _k8s_manifest(replicas=2, secret_name="very-secret-name-two"),
    )

    assert main(["diff", "--left", str(left), "--right", str(right), "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["data"]["equal"] is False
    fields = {row["field"]: row for row in payload["data"]["differences"]}
    assert "spec.haproxy.replicas" in fields
    assert fields["spec.haproxy.replicas"]["left"] == 1
    assert fields["spec.haproxy.replicas"]["right"] == 2
    dumped = json.dumps(payload)
    assert "very-secret-name-one" not in dumped
    assert "very-secret-name-two" not in dumped

    assert main(["diff", "--left", str(left), "--right", str(left)]) == 0
    assert capsys.readouterr().out.strip() == "No differences."


def test_diff_rejects_secret_file_exposure_and_mismatched_kinds(
    fleet, write_fleet, tmp_path, capsys
):
    left_yaml = _write_yaml(tmp_path / "a.yaml", _ssh_manifest(secrets_file="/tmp/secret-a.yaml"))
    right_yaml = _write_yaml(tmp_path / "b.yaml", _ssh_manifest(secrets_file="/tmp/secret-b.yaml"))
    assert main(["diff", "--left", str(left_yaml), "--right", str(right_yaml)]) == 0
    out = capsys.readouterr().out
    assert "secret-a" not in out
    assert "secret-b" not in out

    json_path = write_fleet(fleet)
    status = main(["diff", "--left", str(left_yaml), "--right", str(json_path)])
    assert status == 2
    assert "cannot diff" in capsys.readouterr().err


def test_diff_json_fleets(fleet_with, capsys):
    left = fleet_with({"slo.ttft_s": 2.0})
    right = fleet_with({"slo.ttft_s": 4.0})
    assert main(["diff", "--left", str(left), "--right", str(right)]) == 0
    out = capsys.readouterr().out
    assert "slo.ttft_s" in out
    assert "2.0" in out
    assert "4.0" in out
