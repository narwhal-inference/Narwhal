"""Tests for `narwhal fleet cordon`, `narwhal fleet restore`, and warm-standby helpers."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from narwhal import command
from narwhal.deployment.launch_engine import checkpoint as checkpoint_module
from narwhal.fleet import cli
from narwhal.fleet import warm_standby as ws
from narwhal.fleet.routers import RouterClient

from .conftest import HOLDER, TOKEN


def _write_checkpoint(directory: Path) -> str:
    """Create a small model checkpoint directory and return its `model_tree_sha256`."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "config.json").write_text('{"model_type": "llama"}\n', encoding="utf-8")
    (directory / "model-00001.safetensors").write_bytes(b"warm-standby-weights-shard-1")
    return str(checkpoint_module.inspect_checkpoint(directory, contained=True)["model_tree_sha256"])


def _fleet_entries() -> list[dict[str, Any]]:
    """Return a four-engine mixed-rack fleet entry list for selector tests."""
    return [
        {"iid": "p0", "url": "http://p0:8000", "role": "prefill", "node": "rack1-tray0"},
        {"iid": "d0", "url": "http://d0:8000", "role": "decode", "node": "rack1-tray1"},
        {"iid": "d1", "url": "http://d1:8000", "role": "decode", "node": "rack2-tray0"},
        {
            "iid": "d2",
            "url": "http://d2:8000",
            "role": "decode",
            "node": "rack2-tray1",
            "group": "swing",
        },
    ]


def test_select_engines_and_select_cordoned_support_ids_node_group_and_all(tmp_path):
    entries = _fleet_entries()

    assert [e["iid"] for e in ws.select_engines(entries, engines=("d0", "d0"))] == ["d0"]
    assert [e["iid"] for e in ws.select_engines(entries, node="rack1-tray1")] == ["d0"]
    assert [e["iid"] for e in ws.select_engines(entries, group="rack1")] == ["p0", "d0"]
    assert [e["iid"] for e in ws.select_engines(entries, group="swing")] == ["d2"]

    with pytest.raises(ValueError, match="exactly one"):
        ws.select_engines(entries, engines=("d0",), node="rack1-tray1")
    with pytest.raises(ValueError, match="no engine"):
        ws.select_engines(entries, engines=("n99",))

    store = ws.CordonStore(tmp_path)
    for entry in entries[1:3]:
        store.record(
            ws.CordonedEngine(
                iid=entry["iid"],
                role="engine-2",
                node=entry["node"],
                cordoned_at="2026-01-01T00:00:00Z",
                model_tree_sha256="a" * 64,
                engine_entry=entry,
            )
        )

    assert [c.iid for c in ws.select_cordoned(store, all_engines=True)] == ["d0", "d1"]
    assert [c.iid for c in ws.select_cordoned(store, node="rack2-tray0")] == ["d1"]
    assert [c.iid for c in ws.select_cordoned(store, group="rack1")] == ["d0"]
    assert [c.iid for c in ws.select_cordoned(store, engines=("d1",))] == ["d1"]
    with pytest.raises(ValueError, match="not cordoned"):
        ws.select_cordoned(store, engines=("p0",))


def test_verify_tmpfs_manifest_accepts_intact_cache_and_rejects_tampering_or_eviction(tmp_path):
    cache = tmp_path / "tmpfs-cache"
    digest = _write_checkpoint(cache)

    verified = ws.verify_tmpfs_manifest(cache, digest, expected_file_count=2)
    assert verified["model_tree_sha256"] == digest
    assert verified["file_count"] == 2

    (cache / "model-00001.safetensors").write_bytes(b"tampered-weights-bytes-here!")
    with pytest.raises(ValueError, match="differs from expected"):
        ws.verify_tmpfs_manifest(cache, digest)

    (cache / "model-00001.safetensors").unlink()
    with pytest.raises(ValueError, match="differs from expected"):
        ws.verify_tmpfs_manifest(cache, digest)

    with pytest.raises(ValueError, match="64 lowercase hex"):
        ws.verify_tmpfs_manifest(cache, "not-a-digest")


def test_cordon_engines_drains_zero_drop_stops_process_and_preserves_cache_and_profiles(
    fleet, client: RouterClient, tmp_path
):
    fleet.leave_polls = 2
    cache = tmp_path / "tmpfs"
    digest = _write_checkpoint(cache)
    profiles = tmp_path / "profiles.json"
    profiles.write_text('{"profiles": {"d0": {}}}\n', encoding="utf-8")
    calibration = tmp_path / "calibration.json"
    calibration.write_text('{"candidate_deadline_s": 1.5}\n', encoding="utf-8")
    store = ws.CordonStore(tmp_path / "run")
    stopped: list[tuple[str, str]] = []
    entries = [
        {"iid": "p0", "url": "http://p0:8000", "role": "prefill", "node": "host-a"},
        {"iid": "d0", "url": "http://d0:8000", "role": "decode", "node": "host-b"},
    ]

    result = asyncio.run(
        ws.cordon_engines(
            client,
            [entries[1]],
            fleet_engines=entries,
            store=store,
            stop_engine=lambda iid, role: (
                stopped.append((iid, role)),
                ("host-b", "0 MiB GPU HBM"),
            )[1],
            metadata_for=lambda _entry, _role: {
                "node": "host-b",
                "model_tree_sha256": digest,
                "warm_standby_path": str(cache),
                "hardware_fingerprint": "h100:2:tp2",
                "profile_path": str(profiles),
                "calibration_path": str(calibration),
            },
            poll_s=0.0,
        )
    )

    assert result["outcome"] == "ok"
    assert stopped == [("d0", "engine-2")]
    assert [e["iid"] for e in fleet.membership["engines"]] == ["p0"]
    assert cache.is_dir()
    assert (cache / "model-00001.safetensors").is_file()
    assert profiles.is_file()
    assert calibration.is_file()
    cordoned = store.get("d0")
    assert cordoned is not None
    assert cordoned.gpu_footprint_mib == 0
    assert cordoned.model_tree_sha256 == digest
    assert cordoned.warm_standby_path == str(cache)


def test_cordon_engines_does_not_stop_process_when_router_refuses_drain(
    fleet, client: RouterClient, tmp_path
):
    fleet.answers[("/narwhal/engines/d0", "d0")] = (409, {"error": "below min_decode"})
    store = ws.CordonStore(tmp_path / "run")
    stopped: list[str] = []
    entries = [
        {"iid": "p0", "url": "http://p0:8000", "role": "prefill"},
        {"iid": "d0", "url": "http://d0:8000", "role": "decode"},
    ]

    result = asyncio.run(
        ws.cordon_engines(
            client,
            [entries[1]],
            fleet_engines=entries,
            store=store,
            stop_engine=lambda iid, _role: (stopped.append(iid), ("host-b", "stopped"))[1],
            poll_s=0.0,
        )
    )

    assert result["outcome"] == "refused"
    assert stopped == []
    assert store.load() == {}


def test_restore_engines_reuses_profiles_when_manifest_and_hardware_match(
    fleet, client: RouterClient, tmp_path
):
    cache = tmp_path / "tmpfs"
    digest = _write_checkpoint(cache)
    profiles = tmp_path / "profiles.json"
    profiles.write_text('{"profiles": {}}\n', encoding="utf-8")
    calibration = tmp_path / "calibration.json"
    calibration.write_text('{"candidate_deadline_s": 1.5}\n', encoding="utf-8")
    store = ws.CordonStore(tmp_path / "run")
    fleet.membership["engines"] = [{"iid": "p0", "role": "prefill"}]
    cordoned = ws.CordonedEngine(
        iid="d0",
        role="engine-2",
        node="host-b",
        cordoned_at="2026-01-01T00:00:00Z",
        model_tree_sha256=digest,
        warm_standby_path=str(cache),
        hardware_fingerprint="h100:2:tp2",
        profile_path=str(profiles),
        calibration_path=str(calibration),
        engine_entry={"iid": "d0", "url": "http://d0:8000", "role": "decode", "node": "host-b"},
    )
    store.record(cordoned)
    events: list[str] = []

    result = asyncio.run(
        ws.restore_engines(
            client,
            [cordoned],
            store=store,
            verify_cache=lambda item: (
                events.append("verify"),
                ws.verify_tmpfs_manifest(Path(item.warm_standby_path), item.model_tree_sha256),
            )[1],
            start_engine=lambda item, reuse: (
                events.append(f"start:reuse={reuse}"),
                item.node,
            )[1],
            verify_attestation=lambda _item: events.append("attest"),
            current_tree_sha256=digest,
            current_hardware_fingerprint="h100:2:tp2",
            poll_s=0.0,
        )
    )

    assert result["outcome"] == "ok"
    assert events == ["verify", "start:reuse=True", "attest"]
    assert result["reused_profiles"] == {"d0": True}
    assert store.load() == {}
    assert any(path == "/narwhal/engines" for path, _, _ in fleet.sent)


def test_restore_engines_refuses_tampered_or_evicted_tmpfs_before_start_or_readmit(
    fleet, client: RouterClient, tmp_path
):
    cache = tmp_path / "tmpfs"
    digest = _write_checkpoint(cache)
    (cache / "model-00001.safetensors").write_bytes(b"corrupted-by-eviction-or-tamper")
    store = ws.CordonStore(tmp_path / "run")
    cordoned = ws.CordonedEngine(
        iid="d0",
        role="engine-2",
        node="host-b",
        cordoned_at="2026-01-01T00:00:00Z",
        model_tree_sha256=digest,
        warm_standby_path=str(cache),
        engine_entry={"iid": "d0", "url": "http://d0:8000", "role": "decode"},
    )
    store.record(cordoned)
    started = False
    attested = False

    def _start(_item: ws.CordonedEngine, _reuse: bool) -> str:
        nonlocal started
        started = True
        return "host-b"

    def _attest(_item: ws.CordonedEngine) -> None:
        nonlocal attested
        attested = True

    result = asyncio.run(
        ws.restore_engines(
            client,
            [cordoned],
            store=store,
            verify_cache=lambda item: ws.verify_tmpfs_manifest(
                Path(item.warm_standby_path), item.model_tree_sha256
            ),
            start_engine=_start,
            verify_attestation=_attest,
            current_tree_sha256=digest,
            poll_s=0.0,
        )
    )

    assert result["outcome"] == "refused"
    assert "differs from expected" in str(result["error"])
    assert started is False
    assert attested is False
    assert fleet.sent == []
    assert store.get("d0") is not None


def test_restore_engines_marks_reused_profiles_false_when_hardware_changes(
    fleet, client: RouterClient, tmp_path
):
    cache = tmp_path / "tmpfs"
    digest = _write_checkpoint(cache)
    store = ws.CordonStore(tmp_path / "run")
    fleet.membership["engines"] = [{"iid": "p0", "role": "prefill"}]
    cordoned = ws.CordonedEngine(
        iid="d0",
        role="engine-2",
        node="host-b",
        cordoned_at="2026-01-01T00:00:00Z",
        model_tree_sha256=digest,
        warm_standby_path=str(cache),
        hardware_fingerprint="h100:2:tp2",
        engine_entry={"iid": "d0", "url": "http://d0:8000", "role": "decode"},
    )
    store.record(cordoned)

    result = asyncio.run(
        ws.restore_engines(
            client,
            [cordoned],
            store=store,
            verify_cache=lambda item: ws.verify_tmpfs_manifest(
                Path(item.warm_standby_path), item.model_tree_sha256
            ),
            start_engine=lambda item, _reuse: item.node,
            current_tree_sha256=digest,
            current_hardware_fingerprint="b200:2:tp2",
            poll_s=0.0,
        )
    )

    assert result["outcome"] == "ok"
    assert result["reused_profiles"] == {"d0": False}


def test_cli_cordon_and_restore_validate_selectors_and_dispatch(monkeypatch, capsys, tmp_path):
    captured: list[tuple[str, Any]] = []
    fleet_file = tmp_path / "narwhal-fleet.yaml"
    fleet_file.write_text("kind: NarwhalFleet\n", encoding="utf-8")

    def _fake_cordon(args: Any, **_kwargs: Any) -> dict[str, Any]:
        captured.append(("cordon", args))
        return ws.build_document(
            "cordon",
            ["d0"],
            [
                {
                    "action": "cordon",
                    "step": "drain",
                    "engine": "d0",
                    "router": HOLDER,
                    "outcome": "ok",
                },
                {
                    "action": "cordon",
                    "step": "stop",
                    "engine": "d0",
                    "host": "host-b",
                    "outcome": "ok",
                    "gpu_footprint_mib": 0,
                },
            ],
            outcome="ok",
            router=HOLDER,
            extra={"cordoned": [{"iid": "d0", "gpu_footprint_mib": 0}]},
        )

    def _fake_restore(args: Any, **_kwargs: Any) -> dict[str, Any]:
        captured.append(("restore", args))
        return ws.build_document(
            "restore",
            ["d0"],
            [
                {
                    "action": "restore",
                    "step": "verify-cache",
                    "engine": "d0",
                    "host": "host-b",
                    "outcome": "ok",
                    "reason": "model_tree_sha256 verified",
                },
                {
                    "action": "restore",
                    "step": "readmit",
                    "engine": "d0",
                    "router": HOLDER,
                    "outcome": "ok",
                    "reason": "active in placement",
                },
            ],
            outcome="ok",
            router=HOLDER,
            extra={"reused_profiles": {"d0": True}},
        )

    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    monkeypatch.setattr(cli, "_loaded", lambda _args: {"NARWHAL_ROUTER_URL": HOLDER})
    monkeypatch.setattr(
        cli,
        "run_engines",
        lambda _dir: [{"iid": "d0", "url": "http://d0:8000", "role": "decode"}],
    )
    monkeypatch.setattr(cli, "run_variables", lambda _dir: {})
    monkeypatch.setattr(ws, "ssh_cordon", _fake_cordon)
    monkeypatch.setattr(ws, "ssh_restore", _fake_restore)

    run_dir = tmp_path / "run"
    run_dir.mkdir(mode=0o700)
    run_dir.chmod(0o700)
    cordon_code = command.main(
        [
            "fleet",
            "cordon",
            "d0",
            "--target",
            "ssh",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--yes",
            "--format",
            "json",
        ]
    )
    cordon_out = json.loads(capsys.readouterr().out)
    assert cordon_code == 0
    assert cordon_out["status"] == "success"
    assert cordon_out["operation"] == "fleet cordon"

    restore_code = command.main(
        [
            "fleet",
            "restore",
            "--all",
            "--target",
            "ssh",
            "--fleet",
            str(fleet_file),
            "--run",
            str(run_dir),
            "--format",
            "json",
        ]
    )
    restore_out = json.loads(capsys.readouterr().out)
    assert restore_code == 0
    assert restore_out["status"] == "success"
    assert restore_out["operation"] == "fleet restore"
    assert [verb for verb, _ in captured] == ["cordon", "restore"]

    assert (
        command.main(
            [
                "fleet",
                "cordon",
                "--target",
                "ssh",
                "--fleet",
                str(fleet_file),
                "--run",
                str(run_dir),
            ]
        )
        == 2
    )
    assert (
        command.main(
            [
                "fleet",
                "restore",
                "d0",
                "--all",
                "--target",
                "ssh",
                "--fleet",
                str(fleet_file),
                "--run",
                str(run_dir),
            ]
        )
        == 2
    )


def test_verify_tmpfs_manifest_handles_model_subdir_and_manifest_file(tmp_path):
    tmpfs_root = tmp_path / "tmpfs-mount"
    model_dir = tmpfs_root / "model"
    digest = _write_checkpoint(model_dir)
    manifest_file = tmpfs_root / "manifest.json"
    manifest_file.write_text(json.dumps({"model_tree_sha256": digest}) + "\n", encoding="utf-8")

    verified = ws.verify_tmpfs_manifest(tmpfs_root, digest, expected_file_count=2)
    assert verified["model_tree_sha256"] == digest

    manifest_file.write_text(json.dumps({"model_tree_sha256": "0" * 64}) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="manifest"):
        ws.verify_tmpfs_manifest(tmpfs_root, digest)


def test_ssh_engine_probes_keep_other_cordoned_engines_stopped_during_restore(tmp_path):
    from narwhal.deployment.ssh.target.engines import Engines as SshEngines

    run_dir = tmp_path / "run"
    run_dir.mkdir(mode=0o700)
    store = ws.CordonStore(run_dir)
    for iid, role, node in (("n2", "engine-2", "host-b"), ("n3", "engine-3", "host-c")):
        store.record(
            ws.CordonedEngine(
                iid=iid,
                role=role,
                node=node,
                cordoned_at="2026-01-01T00:00:00Z",
                model_tree_sha256="a" * 64,
                gpu_footprint_mib=0,
            )
        )
    probed: list[str] = []

    class _SshDep:
        def __init__(self) -> None:
            self.directory = run_dir
            self.restoring_roles = {"engine-2"}

        def live_ssh(self, instance: str) -> Any:
            probed.append(instance)
            return object()

        def host(self, host_id: str) -> Any:
            return host_id

    stages = SshEngines(_SshDep())  # type: ignore[arg-type]
    stages.container_state = staticmethod(lambda _ssh, _host, _stage, _rec: None)  # type: ignore[method-assign]
    rec2 = {"host": "host-b", "container_id": "cid-2", "started_at": "t2"}
    rec3 = {"host": "host-c", "container_id": "cid-3", "started_at": "t3"}

    # Restoring engine-2 probes engine-2, while cordoned engine-3 holds without restarting.
    assert stages.engine_running("engine-3", rec3) == rec3
    assert stages.launch_usable("engine-3", rec3) == rec3
    assert stages.sidecar_running("engine-3", rec3) == rec3
    assert stages.engine_running("engine-2", rec2) is None
    assert probed == ["engine-2"]


def test_resolve_local_artifact_maps_remote_stage_path_to_run_dir(tmp_path):
    run_dir = tmp_path / "run"
    limits = run_dir / "stages" / "fleet-limits" / "attempt-1"
    limits.mkdir(parents=True)
    profile = limits / "profiles.json"
    cal = limits / "first-token-calibration.json"
    profile.write_text("{}\n", encoding="utf-8")
    cal.write_text("{}\n", encoding="utf-8")

    remote_prof = "runs/deploy/deadbeef/stages/fleet-limits/attempt-1/profiles.json"
    remote_cal = "runs/deploy/deadbeef/stages/fleet-limits/attempt-1/first-token-calibration.json"
    assert ws._resolve_local_artifact(remote_prof, run_dir) == profile
    assert ws._resolve_local_artifact(remote_cal, run_dir) == cal

    cordoned = ws.CordonedEngine(
        iid="n7",
        role="engine-7",
        node="node-1",
        cordoned_at="2026-12-31T00:00:00Z",
        model_tree_sha256="a" * 64,
        profile_path=remote_prof,
        calibration_path=remote_cal,
    )
    assert ws.profiles_reusable(
        cordoned,
        current_tree_sha256="a" * 64,
        profile_path=ws._resolve_local_artifact(cordoned.profile_path, run_dir),
        calibration_path=ws._resolve_local_artifact(cordoned.calibration_path, run_dir),
    )
