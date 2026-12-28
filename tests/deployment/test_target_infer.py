"""Tests for workspace target inference."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from narwhal.deployment.target_infer import resolve_target


def _write_fleet(path: Path, section: str) -> Path:
    body: dict[str, object] = {
        "apiVersion": "narwhal-inference.com/v1alpha1",
        "kind": "NarwhalFleet",
        "metadata": {"name": "fleet"},
        "spec": {},
    }
    spec = body["spec"]
    assert isinstance(spec, dict)
    if section == "ssh":
        spec["ssh"] = {}
    elif section == "local":
        spec["local"] = {"template": "direct-ernie45-03b-v1.json"}
    path.write_text(yaml.safe_dump(body), encoding="utf-8")
    return path


def test_explicit_and_flag_precedence(tmp_path):
    fleet = _write_fleet(tmp_path / "narwhal-fleet.yaml", "kubernetes")
    assert resolve_target("ssh", fleet=fleet, cwd=tmp_path) == "ssh"
    assert resolve_target(None, router=["http://127.0.0.1:8000"], cwd=tmp_path) == "ssh"
    assert resolve_target("local", fleet=fleet, cwd=tmp_path) == "local"


def test_infers_from_explicit_fleet_and_run_directory(tmp_path):
    assert (
        resolve_target(None, fleet=_write_fleet(tmp_path / "k.yaml", "kubernetes")) == "kubernetes"
    )
    assert resolve_target(None, fleet=_write_fleet(tmp_path / "s.yaml", "ssh")) == "ssh"
    assert resolve_target(None, fleet=_write_fleet(tmp_path / "l.yaml", "local")) == "local"

    local_run = tmp_path / "local-run"
    local_run.mkdir()
    (local_run / "instance.json").write_text("{}", encoding="utf-8")
    assert resolve_target(None, run=local_run, cwd=tmp_path) == "local"

    k8s_run = tmp_path / "k8s-run"
    k8s_run.mkdir()
    (k8s_run / "run.json").write_text(json.dumps({"target": "kubernetes"}), encoding="utf-8")
    assert resolve_target(None, run=k8s_run, cwd=tmp_path) == "kubernetes"


def test_workspace_defaults_and_ambiguity(tmp_path):
    assert resolve_target(None, cwd=tmp_path) == "ssh"

    _write_fleet(tmp_path / "narwhal-fleet.yaml", "kubernetes")
    assert resolve_target(None, cwd=tmp_path) == "kubernetes"

    local_dev = tmp_path / "runs" / "dev"
    local_dev.mkdir(parents=True)
    (local_dev / "fleet.yaml").write_text("kind: NarwhalFleet\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"both narwhal-fleet\.yaml and runs/dev"):
        resolve_target(None, cwd=tmp_path)

    (tmp_path / "narwhal-fleet.yaml").unlink()
    assert resolve_target(None, cwd=tmp_path) == "local"
