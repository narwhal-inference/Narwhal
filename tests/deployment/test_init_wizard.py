"""Tests for `narwhal deploy init` CLI targets, flags, and interactive app routing."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml

from narwhal import command
from narwhal.app import host
from narwhal.backends import DEFAULT_BACKEND, names
from narwhal.deployment.spec import deploy_init, fleet_spec


def test_non_tty_zero_flag_deploy_init_uses_standard_exit_two(capsys):
    code = command.main(["deploy", "init"])
    err = capsys.readouterr().err
    assert code == 2
    assert "--hosts" in err


def test_tty_zero_flag_deploy_init_opens_deploy_app_screen(monkeypatch):
    launched: list[dict[str, object]] = []
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(
        host,
        "launch_screen",
        lambda place, **kw: (launched.append({"place": place, **kw}), 0)[1],
    )

    assert command.main(["deploy", "init"]) == 0
    assert len(launched) == 1
    assert launched[0]["place"] == {"page": "deploy", "section": "setup"}
    assert launched[0]["command_name"] == "deploy init"


def test_kubernetes_init_helper_writes_schema_valid_manifests(tmp_path: Path):
    second_backend = sorted(names())[-1]
    staged_dir = tmp_path / "k8s-staged"
    staged_dir.mkdir()
    written_staged = deploy_init.kubernetes_init(
        staged_dir / "narwhal-fleet.yaml",
        namespace="narwhal",
        model="served-model",
        model_claim="models",
        engines=2,
        gpus_per_engine=1,
        backend=second_backend,
        transport="ucx_tcp",
        ttft_s="2.0",
        tpot_s="0.05",
    )
    assert command.main(["config", "validate", "--fleet", str(written_staged.out)]) == 0


def test_cli_deploy_init_target_kubernetes_flags_force_and_json(
    tmp_path: Path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)

    code_default = command.main(["deploy", "init", "--target", "kubernetes"])
    out_default = capsys.readouterr().out
    default_manifest = tmp_path / "narwhal-fleet.yaml"
    assert code_default == 0
    assert default_manifest.is_file()
    assert "narwhal deploy plan --target kubernetes" in out_default
    assert command.main(["config", "validate", "--fleet", str(default_manifest)]) == 0
    capsys.readouterr()

    assert command.main(["deploy", "init", "--target", "kubernetes"]) == 2
    assert "exists" in capsys.readouterr().err

    custom_path = tmp_path / "cluster-fleet.yaml"
    code_json = command.main(
        [
            "--format",
            "json",
            "deploy",
            "init",
            "--target",
            "kubernetes",
            "--fleet",
            str(custom_path),
            "--namespace",
            "team-alpha",
            "--model",
            "s3://models-bucket/checkpoints/model-v1",
            "--model-claim",
            "models-pvc",
            "--backend",
            DEFAULT_BACKEND,
            "--transport",
            "ucx_rdma",
            "--engines",
            "3",
            "--gpus-per-engine",
            "4",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code_json == 0
    assert payload["status"] == "success"
    assert payload["data"]["target"] == "kubernetes"
    assert payload["data"]["secrets"]["file"] is None
    assert "narwhal-router-token" in payload["data"]["secrets"]["names"]
    assert command.main(["config", "validate", "--fleet", str(custom_path)]) == 0
    capsys.readouterr()

    code_force = command.main(
        [
            "deploy",
            "init",
            "--target",
            "kubernetes",
            "--fleet",
            str(custom_path),
            "--namespace",
            "team-beta",
            "--model",
            "served-v2",
            "--force",
        ]
    )
    capsys.readouterr()
    assert code_force == 0
    overwritten = yaml.safe_load(custom_path.read_text(encoding="utf-8"))
    assert overwritten["metadata"] == {"name": "fleet", "namespace": "team-beta"}
    assert overwritten["spec"]["engines"]["model"] == {"name": "served-v2"}
    assert command.main(["config", "validate", "--fleet", str(custom_path)]) == 0


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["--target", "kubernetes", "--hosts", "deploy@a"], "--hosts applies to --target ssh only"),
        (
            ["--target", "kubernetes", "--port-base", "19000"],
            "--port-base applies to --target local only",
        ),
        (["--target", "kubernetes", "--engines", "0"], "--engines 0"),
        (["--target", "kubernetes", "--namespace", "Bad_NS"], "--namespace Bad_NS"),
        (
            ["--target", "local", "--namespace", "prod"],
            "--namespace does not apply to --target local",
        ),
        (["--target", "ssh", "--namespace", "prod"], "--namespace applies to --target kubernetes"),
    ],
)
def test_cli_deploy_init_rejects_mismatched_target_flags(
    tmp_path: Path, monkeypatch, capsys, argv: list[str], expected: str
):
    monkeypatch.chdir(tmp_path)
    code = command.main(["deploy", "init", *argv])
    err = capsys.readouterr().err
    assert code == 2
    assert expected in err


def test_cli_deploy_init_kubernetes_warm_standby_autoscale_and_node_flags(
    tmp_path: Path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    out_file = tmp_path / "elastic-k8s.yaml"

    code = command.main(
        [
            "deploy",
            "init",
            "--target",
            "kubernetes",
            "--fleet",
            str(out_file),
            "--gpus-per-engine",
            "2",
            "--warm-standby",
            "--warm-standby-size-limit",
            "96Gi",
            "--warm-standby-tmpfs-path",
            "/mnt/narwhal-warm-standby",
            "--warm-standby-min-ram-reserve-gib",
            "40",
            "--autoscale",
            "--min-engines",
            "2",
            "--max-engines",
            "4",
            "--target-utilization",
            "0.7",
            "--scale-down-stabilization",
            "120",
            "--autoscale-poll-interval",
            "10",
            "--swing-shape",
            "gpu2",
            "--node",
            "node-1,node-2,node-3",
            "--node-role",
            "1=prefill",
            "--node-role",
            "2=decode",
        ]
    )
    capsys.readouterr()

    assert code == 0
    doc = yaml.safe_load(out_file.read_text(encoding="utf-8"))
    assert fleet_spec.check_document(doc, target="kubernetes") == []
    assert doc["spec"]["engines"]["warmStandby"] == {
        "enabled": True,
        "sizeLimit": "96Gi",
        "tmpfsPath": "/mnt/narwhal-warm-standby",
        "minHostRamReserveGib": 40,
    }
    assert doc["spec"]["autoscaling"] == {
        "enabled": True,
        "minEngines": 2,
        "maxEngines": 4,
        "targetUtilization": "0.7",
        "scaleDownStabilizationS": "120",
        "pollIntervalS": "10",
        "swingShapes": ["gpu2"],
    }
    assert doc["spec"]["engines"]["nodes"] == [
        {"node": "node-1", "role": "prefill"},
        {"node": "node-2", "role": "decode"},
        {"node": "node-3"},
    ]

    bad_ws = command.main(["deploy", "init", "--target", "kubernetes", "--warm-standby"])
    assert bad_ws == 2
    assert "--warm-standby-size-limit" in capsys.readouterr().err

    bad_auto = command.main(["deploy", "init", "--target", "kubernetes", "--autoscale"])
    assert bad_auto == 2
    assert "--min-engines" in capsys.readouterr().err

    bad_local = command.main(
        [
            "deploy",
            "init",
            "--target",
            "local",
            "--warm-standby",
            "--warm-standby-size-limit",
            "64Gi",
        ]
    )
    assert bad_local == 2
    assert "does not apply to --target local" in capsys.readouterr().err


def test_cli_deploy_init_local_rejects_falsy_zero_flags(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    for flag in (
        "--min-engines",
        "--max-engines",
        "--warm-standby-min-ram-reserve-gib",
        "--engines",
    ):
        code = command.main(["deploy", "init", "--target", "local", flag, "0"])
        assert code == 2
        assert f"{flag} does not apply to --target local" in capsys.readouterr().err
