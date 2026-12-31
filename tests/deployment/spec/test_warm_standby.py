"""Tests for spec.engines.warmStandby schema, host-RAM checks, and tmpfs verification."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from narwhal.config.inspection import inspect_config
from narwhal.config.loading import load as load_fleet_config
from narwhal.config.model import EngineSpec, FleetConfig, WarmStandbyConfig
from narwhal.config.serialization import document as fleet_document
from narwhal.deployment import model_host
from narwhal.deployment.launch_engine import checkpoint
from narwhal.deployment.spec import fleet_env, fleet_spec, warm_standby
from narwhal.deployment.spec.fleet_resource import crd, schema
from narwhal.scheduling.control import SLO

TREE_SHA = "a" * 64
ENGINE_DIGEST = "registry.example.com/vllm@sha256:" + "b" * 64
MANIFEST_SHA = "c" * 64


def _k8s_fleet(warm: dict | None = None) -> dict:
    engines: dict = {
        "model": {"name": "served-model"},
        "modelVolume": {"persistentVolumeClaim": {"claimName": "models"}},
    }
    if warm is not None:
        engines["warmStandby"] = warm
    return {
        "apiVersion": "narwhal-inference.com/v1alpha1",
        "kind": "NarwhalFleet",
        "metadata": {
            "name": "fleet",
            "namespace": "inference",
            "uid": "1" * 8 + "-1111-4111-8111-" + "1" * 12,
        },
        "spec": {"engines": engines},
    }


def _ssh_fleet(tmp_path: Path, warm: dict | None = None) -> dict:
    known = tmp_path / "known_hosts"
    known.write_text("host-a ssh-ed25519 AAAA\n", encoding="utf-8")
    secrets = tmp_path / "secrets.yaml"
    secrets.write_text(f"routerToken: {'1' * 64}\n", encoding="utf-8")
    secrets.chmod(0o600)
    engines: dict = {
        "image": "sha256:" + "d" * 64,
        "model": {"name": "served-model", "treeSha256": TREE_SHA},
    }
    if warm is not None:
        engines["warmStandby"] = warm
    return {
        "apiVersion": "narwhal-inference.com/v1alpha1",
        "kind": "NarwhalFleet",
        "metadata": {"name": "fleet"},
        "spec": {
            "release": {"version": "0.67.0", "manifestSha256": MANIFEST_SHA},
            "engines": engines,
            "ssh": {
                "knownHosts": str(known),
                "secretsFile": str(secrets),
                "hosts": [
                    {"name": "host-a", "destination": "deploy@192.0.2.10"},
                    {"name": "host-b", "destination": "deploy@192.0.2.11"},
                ],
                "router": {"host": "host-a", "url": "http://192.0.2.10:8000"},
                "modelDir": "/srv/models/served",
                "runDir": "/srv/narwhal-run",
            },
        },
    }


def _make_checkpoint(root: Path) -> dict:
    root.mkdir(parents=True, exist_ok=True)
    (root / "config.json").write_text('{"model_type": "llama"}\n', encoding="utf-8")
    (root / "model-00001-of-00002.safetensors").write_bytes(b"shard-one-payload-0123456789")
    (root / "model-00002-of-00002.safetensors").write_bytes(b"shard-two-payload-abcdefghij")
    return checkpoint.inspect_checkpoint(root)


def test_warm_standby_schema_defaults_and_crd_validation_rules():
    engines_props = schema.SCHEMA["properties"]["spec"]["properties"]["engines"]["properties"]
    assert "warmStandby" in engines_props
    ws_props = engines_props["warmStandby"]["properties"]
    assert ws_props["enabled"]["default"] is False
    assert ws_props["minHostRamReserveGib"]["default"] == 32
    assert "sizeLimit" in ws_props
    assert "tmpfsPath" in ws_props
    filled = crd.with_defaults(_k8s_fleet({"enabled": True, "sizeLimit": "96Gi"}))
    assert filled["spec"]["engines"]["warmStandby"]["minHostRamReserveGib"] == 32


def test_warm_standby_env_emits_only_when_enabled_and_rejects_missing_size_limit(tmp_path):
    policy = fleet_env.VolumePolicy(("persistentVolumeClaim",))
    disabled_env = fleet_env.spec_env(_k8s_fleet(), state_claim="narwhal-state", policy=policy)
    assert warm_standby.ENABLED_ENV not in disabled_env
    assert warm_standby.SIZE_LIMIT_ENV not in disabled_env

    enabled_env = fleet_env.spec_env(
        _k8s_fleet({"enabled": True, "sizeLimit": "96Gi", "minHostRamReserveGib": 48}),
        state_claim="narwhal-state",
        policy=policy,
    )
    assert enabled_env[warm_standby.ENABLED_ENV] == "true"
    assert enabled_env[warm_standby.SIZE_LIMIT_ENV] == "96Gi"
    assert enabled_env[warm_standby.RESERVE_GIB_ENV] == "48"

    with pytest.raises(ValueError, match="sizeLimit"):
        fleet_env.spec_env(
            _k8s_fleet({"enabled": True}),
            state_claim="narwhal-state",
            policy=policy,
        )

    ssh_doc = _ssh_fleet(
        tmp_path,
        {
            "enabled": True,
            "sizeLimit": "80Gi",
            "minHostRamReserveGib": 64,
            "tmpfsPath": "/mnt/narwhal-tmpfs",
        },
    )
    assert fleet_spec.check_document(ssh_doc, target="ssh") == []
    env = fleet_spec.ssh_env(ssh_doc, {"routerToken": "1" * 64})
    assert env[warm_standby.ENABLED_ENV] == "true"
    assert env[warm_standby.SIZE_LIMIT_ENV] == "80Gi"
    assert env[warm_standby.RESERVE_GIB_ENV] == "64"
    assert env[warm_standby.TMPFS_PATH_ENV] == "/mnt/narwhal-tmpfs"


@pytest.mark.parametrize(
    "bad_path",
    [
        "/etc/narwhal",
        "/proc/model",
        "/dev/shm/model",
        "/mnt/../etc/model",
        "relative/tmpfs",
        "/var/lib/docker/model",
    ],
)
def test_warm_standby_rejects_unsafe_tmpfs_paths(tmp_path, bad_path):
    doc = _ssh_fleet(
        tmp_path,
        {"enabled": True, "sizeLimit": "64Gi", "tmpfsPath": bad_path},
    )
    problems = fleet_spec.check_document(doc, target="ssh")
    assert problems


def test_discover_host_ram_validation_refuses_reserve_breach_and_small_tmpfs():
    settings = warm_standby.from_env(
        {
            warm_standby.ENABLED_ENV: "true",
            warm_standby.SIZE_LIMIT_ENV: "80Gi",
            warm_standby.RESERVE_GIB_ENV: "32",
            warm_standby.TMPFS_PATH_ENV: "/mnt/narwhal-tmpfs",
        }
    )
    assert settings is not None
    gib = 1024**3

    warm_standby.validate_host_ram_headroom(
        settings,
        warm_standby.HostRamObservation(
            host="tray-0",
            mem_available_bytes=120 * gib,
            tmpfs_total_bytes=96 * gib,
            tmpfs_available_bytes=90 * gib,
            tmpfs_fstype="tmpfs",
            checkpoint_bytes=70 * gib,
        ),
        require_tmpfs=True,
    )

    with pytest.raises(ValueError, match=r"minHostRamReserveGib|reserve"):
        warm_standby.validate_host_ram_headroom(
            settings,
            warm_standby.HostRamObservation(
                host="tray-0",
                mem_available_bytes=100 * gib,
                tmpfs_total_bytes=96 * gib,
                tmpfs_available_bytes=90 * gib,
                tmpfs_fstype="tmpfs",
                checkpoint_bytes=70 * gib,
            ),
            require_tmpfs=True,
        )

    with pytest.raises(ValueError, match="sizeLimit"):
        warm_standby.validate_host_ram_headroom(
            settings,
            warm_standby.HostRamObservation(
                host="tray-0",
                mem_available_bytes=200 * gib,
                tmpfs_total_bytes=128 * gib,
                tmpfs_available_bytes=120 * gib,
                tmpfs_fstype="tmpfs",
                checkpoint_bytes=85 * gib,
            ),
            require_tmpfs=True,
        )

    with pytest.raises(ValueError, match="tmpfs"):
        warm_standby.validate_host_ram_headroom(
            settings,
            warm_standby.HostRamObservation(
                host="tray-0",
                mem_available_bytes=200 * gib,
                tmpfs_total_bytes=64 * gib,
                tmpfs_available_bytes=64 * gib,
                tmpfs_fstype="tmpfs",
                checkpoint_bytes=50 * gib,
            ),
            require_tmpfs=True,
        )

    with pytest.raises(ValueError, match="tmpfs"):
        warm_standby.validate_host_ram_headroom(
            settings,
            warm_standby.HostRamObservation(
                host="tray-0",
                mem_available_bytes=200 * gib,
                tmpfs_total_bytes=128 * gib,
                tmpfs_available_bytes=120 * gib,
                tmpfs_fstype="ext4",
                checkpoint_bytes=50 * gib,
            ),
            require_tmpfs=True,
        )


def test_parse_meminfo_available_bytes():
    meminfo = (
        "MemTotal:       983040000 kB\nMemFree:        500000000 kB\nMemAvailable:   786432000 kB\n"
    )
    assert warm_standby.parse_meminfo_available_bytes(meminfo) == 786432000 * 1024


def test_model_host_verify_action_catches_tampered_and_evicted_files(tmp_path):
    source = tmp_path / "src-model"
    target = tmp_path / "tmpfs-model"
    manifest = _make_checkpoint(source)
    tree_sha = manifest["model_tree_sha256"]

    staged = model_host.stage(checkpoint, target, tree_sha, source=source)
    assert staged["action"] == "staged"

    verified = model_host.verify(checkpoint, target, tree_sha)
    assert verified["verified"] is True
    assert verified["model_tree_sha256"] == tree_sha
    assert verified["file_count"] == manifest["file_count"]

    tampered = target / "model-00001-of-00002.safetensors"
    tampered.write_bytes(b"TAMPERED-payload-0123456789!")
    with pytest.raises(ValueError, match=r"model_tree_sha256|differs"):
        model_host.verify(checkpoint, target, tree_sha)

    tampered.unlink()
    with pytest.raises(ValueError, match=r"model_tree_sha256|differs"):
        model_host.verify(checkpoint, target, tree_sha)


def test_model_host_cli_verify_action_runs_over_stdin(tmp_path):
    target = tmp_path / "tmpfs-model"
    manifest = _make_checkpoint(target)
    payload = (
        json.dumps(
            {
                "action": "verify",
                "model_dir": str(target),
                "tree_sha256": manifest["model_tree_sha256"],
                "checkpoint": Path(checkpoint.__file__).read_text(encoding="utf-8"),
            }
        ).encode()
        + b"\n"
    )
    completed = subprocess.run(
        [sys.executable, str(Path(model_host.__file__))],
        input=payload,
        capture_output=True,
        check=True,
    )
    result = json.loads(completed.stdout.decode())
    assert result["verified"] is True
    assert result["model_tree_sha256"] == manifest["model_tree_sha256"]


def test_fleet_config_warm_standby_round_trips_and_validates(tmp_path):
    bare = FleetConfig(
        model="served",
        engines=[EngineSpec("n1", "http://127.0.0.1:8001")],
        slo=SLO(1.0, 0.1),
    )
    assert bare.warm_standby is None
    assert "warm_standby" not in fleet_document(bare)
    assert inspect_config(bare, tmp_path / "fleet.json")["settings"]["warm_standby"] is None

    configured = FleetConfig(
        model="served",
        engines=[EngineSpec("n1", "http://127.0.0.1:8001")],
        slo=SLO(1.0, 0.1),
        warm_standby=WarmStandbyConfig(
            enabled=True,
            size_limit="96Gi",
            min_host_ram_reserve_gib=48,
            tmpfs_path="/mnt/narwhal-tmpfs",
        ),
    )
    path = tmp_path / "fleet.json"
    configured.save(path)
    loaded = load_fleet_config(path)
    assert loaded.warm_standby == configured.warm_standby
