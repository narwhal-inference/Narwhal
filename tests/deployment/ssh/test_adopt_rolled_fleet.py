"""Tests for adopting a promoted `narwhal deploy roll` in `narwhal deploy plan` and `run`."""

from __future__ import annotations

import base64
import io
import json
from collections.abc import Mapping
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from narwhal import command_results
from narwhal.contracts import ATTESTATION, versioned
from narwhal.deployment import remote
from narwhal.deployment.attestation_contract.capture import PUBLISHED
from narwhal.deployment.capacity import cache_groups
from narwhal.deployment.pipeline import run_record, supervision
from narwhal.deployment.provision import images
from narwhal.deployment.spec.hosts import Host
from narwhal.deployment.ssh import commands as ssh_commands
from narwhal.deployment.ssh import rollout as ssh_rollout
from narwhal.deployment.ssh.target import deployment as ssh_target
from narwhal.files import digest as file_digest
from narwhal.profiling.calibration import write_build_evidence

from .conftest import IMAGE
from .test_adopt_membership import (
    HOST_IMAGE_ID,
    NEXT_IMAGE,
    NEXT_IMAGE_ID,
    FakeSSHCluster,
    _contract,
    _node_env,
)

pytestmark = pytest.mark.timeout(30)

THIRD_IMAGE = "ghcr.io/example/engine@sha256:" + "7" * 64


def _pinned_five_env(base_env: Mapping[str, str], *, image: str = IMAGE) -> dict[str, str]:
    values = _node_env(base_env, 5, image=image, multi_host=False)
    values.setdefault("NARWHAL_RELEASE_VERSION", "1.0.0")
    values.setdefault("NARWHAL_RELEASE_MANIFEST_SHA256", "a" * 64)
    for n in range(1, 6):
        values[f"NARWHAL_NODE_{n}_ROLE"] = "prefill" if n <= 2 else "decode"
        values[f"NARWHAL_NODE_{n}_PIN"] = "true"
    return values


def _args(run_dir: Path, action: str, *, until: str | None = None) -> Any:
    return SimpleNamespace(
        action=action,
        target="ssh",
        run=run_dir,
        fleet=None,
        model=None,
        release=None,
        release_manifest=None,
        release_loaded=None,
        skip_signature_check=False,
        until=until,
        trial=None,
        concurrency=None,
        reuse_from=None,
    )


def _deploy_run(
    monkeypatch: pytest.MonkeyPatch,
    cluster: FakeSSHCluster,
    run_dir: Path,
    env: dict[str, str],
    *,
    action: str = "run",
    until: str | None = None,
) -> tuple[int, dict[str, Any]]:
    cluster.ran_stages.clear()
    monkeypatch.setattr(ssh_commands, "_host_checks", lambda *_a, **_kw: _ok_checked())
    monkeypatch.setattr(ssh_commands, "_console", lambda _args: None)
    monkeypatch.setattr(ssh_commands, "_publish", lambda _dep: None)
    monkeypatch.setattr(ssh_commands, "_strays", lambda _dep: ([], []))

    orig_deployment = ssh_target.Deployment

    def make_deployment(args: Any, run_env: dict[str, str], *, dry: bool = False) -> Any:
        dep = orig_deployment(
            args.run.resolve(),
            run_env,
            dry=dry,
            release=cluster.manifest,
        )
        cluster.bind(dep, monkeypatch)
        return dep

    def make_status_deployment(
        directory: Path, run_env: dict[str, str], *, dry: bool = False, **kwargs: Any
    ) -> Any:
        kwargs.setdefault("release", cluster.manifest)
        dep = orig_deployment(directory, run_env, dry=dry, **kwargs)
        cluster.bind(dep, monkeypatch)
        return dep

    monkeypatch.setattr(ssh_commands, "_deployment", make_deployment)
    monkeypatch.setattr(ssh_target, "Deployment", make_status_deployment)
    args = _args(run_dir, action, until=until)
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = command_results.invoke(
            "deploy",
            ["--format", "json"],
            lambda _argv: ssh_commands.STAGE_COMMANDS[action](args, dict(env)),
            operation=action,
            capture_child_stdout=False,
        )
    payload = json.loads(buf.getvalue())
    return code, payload["data"]


def _ok_checked() -> Any:
    return SimpleNamespace(
        problems={},
        estimated=SimpleNamespace(code=None, notes=[], data={}),
        refused=[],
        unchecked="",
    )


def _emit_line(name: str, payload: dict[str, Any]) -> str:
    raw = base64.b64encode(json.dumps(payload).encode()).decode()
    return f"{remote.FILE}{name} {raw}\n"


def _bind_driver_to_cluster(
    monkeypatch: pytest.MonkeyPatch,
    driver: ssh_rollout.SSHHostDriver,
    cluster: FakeSSHCluster,
    next_image: str,
    next_image_id: str,
) -> None:
    next_contract = _contract(next_image_id)
    pending_cids: dict[str, dict[str, str]] = {}

    def fake_ssh_run(
        host: Host,
        stage: str,
        operation: str,
        script: str,
        payload: Path | None = None,
        **_kwargs: Any,
    ) -> str:
        if "pull the next engine image" in operation:
            return f"{next_image_id}\n"
        if "back up " in operation:
            role = operation.split()[2]
            _, _, roles_dir = driver.deployment.recorded_package()
            return (roles_dir / host.id / f".env.{role}").read_text()
        if "restore " in operation or "create sidecar directory" in operation:
            return ""
        if "save pre-roll profiles" in operation:
            return ""
        if "inspect " in operation and "candidate image" in operation:
            assert payload is not None
            probe_in = json.loads(payload.read_text())
            return json.dumps(
                {
                    "image_id": next_image_id,
                    "model_sha256": "d" * 64,
                    "model_tree_sha256": "c" * 64,
                    "gpus": [
                        {
                            "id": "0",
                            "name": "NVIDIA B200",
                            "uuid": "GPU-00000001-0000-0000-0000-000000000000",
                        }
                    ],
                    "image": probe_in["image"],
                }
            )
        if payload is not None and "upload " in operation:
            cluster.remote_files[(host.id, operation)] = payload.read_bytes()
            return ""
        if payload is not None and ("replace " in operation or "> " in script):
            cluster.remote_files[(host.id, operation)] = payload.read_bytes()
            return ""
        lines = [f"{remote.STATUS}0\n"]
        if "precheck " in operation:
            lines.append(_emit_line("checked.json", {"ok": True, "peer_release": True}))
        elif "prepare and check " in operation:
            role = operation.split()[-1]
            lines.append(_emit_line("launch.json", {"role": role, "image": next_image_id}))
            lines.append(_emit_line("checked.json", {"ok": True}))
        elif "start and probe " in operation:
            role = operation.split()[-1]
            cid = cluster._next_cid(f"{role}-roll")
            started = {"container_id": cid, "started_at": f"roll-t-{cluster._seq}"}
            identity = {"host": host.id, **started}
            cluster.engine_containers[role] = identity
            pending_cids[role] = identity
            lines.append(_emit_line("container-start.json", started))
        elif "capture " in operation and "cache layout" in operation:
            role = operation.split()[1]
            _, _, roles_dir = driver.deployment.recorded_package()
            cand_launch = driver.roll_dir / "roles" / host.id / f"engine-launch.{role}.json"
            launch_file = (
                cand_launch
                if cand_launch.is_file()
                else roles_dir / host.id / f"engine-launch.{role}.json"
            )
            lines.append(
                _emit_line(
                    "cache-layout.json",
                    {
                        "schema_version": 1,
                        "sizing": cache_groups.LAYOUT_SIZING,
                        "image": next_image_id,
                        "model_config_sha256": "d" * 64,
                        "launch_config_sha256": file_digest(launch_file),
                        "plan_sha256": "p" * 64,
                        "ranks": [{"rank": 0, "layers": [{"layer": "0", "bytes": 1024}]}],
                    },
                )
            )
        elif "capture " in operation and "attestation" in operation:
            att = versioned(
                ATTESTATION,
                {
                    "contract": next_contract.fields(),
                    "sources": dict.fromkeys(next_contract.fields(), "launch"),
                    "launch": {"args": [], "image": next_image_id},
                },
            )
            lines.append(_emit_line(PUBLISHED, {"attempt": "attempt-1"}))
            lines.append(_emit_line("attestation/engine-attestation.json", att))
        elif "verify " in operation and "sidecar" in operation:
            lines.append(_emit_line("verified.json", {"ok": True}))
        return "".join(lines)

    class FakeSupervisor:
        def __init__(self, host: Host) -> None:
            self._host = host

        def name(self, unit: str) -> str:
            return f"narwhal-{driver.run_id}-{unit}"

        def discard(self, unit: str) -> bool:
            return True

        def start(self, spec: Any, **_kwargs: Any) -> Any:
            unit = spec.name
            n = int(unit.split("-")[1])
            role = f"engine-{n}"
            cid = cluster._next_cid(f"sidecar-{n}-roll")
            rec = {
                "kind": supervision.DockerContainer.kind,
                "container": self.name(unit),
                "container_id": cid,
                "image_id": HOST_IMAGE_ID,
                "started_at": f"ts-roll-{cluster._seq}",
                "restarts": 0,
            }
            cluster.sidecar_containers[role] = {"host": self._host.id, **rec}
            return SimpleNamespace(record=lambda: dict(rec))

    monkeypatch.setattr(driver.ssh, "run", fake_ssh_run)
    monkeypatch.setattr(
        driver.deployment.supervised,
        "supervisor",
        lambda _ssh, host, _stage, _run_id: FakeSupervisor(host),
    )
    monkeypatch.setattr(driver.deployment.supervised, "home", lambda *_a, **_kw: "/root")
    monkeypatch.setattr(driver.deployment.supervised, "wait", lambda *_a, **_kw: None)
    monkeypatch.setattr(driver.deployment.teardown, "remove_launched", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        ssh_rollout.discovery,
        "build_records",
        lambda hosts, env, observations, _out: _fake_build_records(
            hosts, env, observations, next_image_id
        ),
    )
    monkeypatch.setattr(
        images,
        "write_roles",
        lambda hosts, stage_env, roles_root, _rev: _fake_write_roles(
            hosts, stage_env, roles_root, next_image
        ),
    )


def _fake_build_records(
    hosts: Any,
    env: Mapping[str, str],
    observations: Mapping[str, Any],
    image_id: str,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, str]]:
    fleet_engines = []
    launches: dict[str, Any] = {}
    derived: dict[str, str] = {"NARWHAL_TRANSFER_TRANSPORT": "ucx_tcp"}
    for role in sorted(observations, key=lambda r: int(r.split("-")[1])):
        n = int(role.split("-")[1])
        derived[f"NARWHAL_NODE_{n}_URL"] = env[f"NARWHAL_NODE_{n}_URL"]
        derived[f"NARWHAL_NODE_{n}_ATTESTATION_URL"] = env[f"NARWHAL_NODE_{n}_ATTESTATION_URL"]
        fleet_engines.append(
            {
                "iid": f"n{n}",
                "url": f"${{NARWHAL_NODE_{n}_URL}}",
                "attestation_url": f"${{NARWHAL_NODE_{n}_ATTESTATION_URL}}",
                "role": "prefill" if n <= 2 else "decode",
                "pin": True,
            }
        )
        launches[role] = {
            "accelerator": "cuda",
            "tensor_parallel_size": 1,
            "gpu_visibility_env": "CUDA_VISIBLE_DEVICES",
            "gpu_ids": [str(n - 1)],
            "runtime": {"backend": env.get("NARWHAL_ENGINE_BACKEND", "vllm")},
            "transfer": {"transport": "ucx_tcp", "net_devices": "eth0"},
            "sources": {"runtime": f"discovery/{role}.json"},
            "image": image_id,
        }
    fleet_doc = {
        "schema": "narwhal.fleet",
        "schema_version": 2,
        "model": "served-model",
        "engines": fleet_engines,
        "slo": {"ttft_s": 5.0, "tpot_s": 0.1},
        "profiles": {"path": "profiles.json"},
        "engine": {
            "attestation_key_path": "runs/deployment/attestation.key",
            "engine_api_key_env": "NARWHAL_ENGINE_KEY",
        },
    }
    return (
        fleet_doc,
        {"schema": "narwhal.engine-launch", "schema_version": 1, "engines": launches},
        {},
        derived,
    )


def _fake_write_roles(
    hosts: Any, stage_env: Mapping[str, str], roles_root: Path, image: str
) -> None:
    from narwhal.deployment.launch_engine.backend import launcher
    from narwhal.deployment.spec.role_env import helpers, write_environment

    launches = ssh_target.read_json(Path(stage_env["NARWHAL_LAUNCH_CONFIG"]))["engines"]
    backend_helpers = helpers(launcher(stage_env.get("NARWHAL_ENGINE_BACKEND")))
    for host in hosts:
        hdir = roles_root / host.id
        hdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        for helper in backend_helpers:
            (hdir / helper.name).write_bytes(b"# helper\n")
        for role in host.roles:
            if role.startswith("engine-"):
                n = int(role.split("-")[1])
                write_environment(
                    hdir / f".env.{role}",
                    {
                        "NARWHAL_ENGINE_IMAGE": image,
                        "NARWHAL_MODEL_CONFIG_SHA256": "d" * 64,
                        "NARWHAL_FABRIC_INTERFACE": "eth0",
                        f"NARWHAL_NODE_{n}_IP": "192.0.2.10",
                        f"NARWHAL_NODE_{n}_URL": stage_env[f"NARWHAL_NODE_{n}_URL"],
                        f"NARWHAL_NODE_{n}_ATTESTATION_URL": stage_env[
                            f"NARWHAL_NODE_{n}_ATTESTATION_URL"
                        ],
                    },
                )
                ssh_target.write_json(hdir / f"engine-launch.{role}.json", launches[role])
            elif role == "router":
                router_vars = {
                    k: v
                    for k, v in stage_env.items()
                    if k.startswith("NARWHAL_NODE_") and k.endswith(("_URL", "_ATTESTATION_URL"))
                }
                write_environment(hdir / ".env.router", router_vars)
                (hdir / "fleet.local.json").write_bytes(
                    Path(stage_env["NARWHAL_FLEET"]).read_bytes()
                )
                ssh_target.write_json(
                    hdir / "profiling-limits.json",
                    {"engines": {f"n{n}": 64 for n in range(1, 6)}},
                )


def _run_driver_roll(
    monkeypatch: pytest.MonkeyPatch,
    cluster: FakeSSHCluster,
    run_dir: Path,
    roll_env: dict[str, str],
    *,
    iids: list[str],
    promote: bool,
    attempt_id: str = "roll1",
    next_image: str = NEXT_IMAGE,
    next_image_id: str = NEXT_IMAGE_ID,
) -> ssh_rollout.SSHHostDriver:
    record = run_record.read(run_dir)
    deployment = ssh_target.Deployment(run_dir, roll_env, release=cluster.manifest)
    cluster.bind(deployment, monkeypatch)
    stage_env, remote_dir, _ = deployment.recorded_package()
    limits_dir = deployment.recorded("fleet-limits")
    loaded_fleet = ssh_target.read_json(limits_dir / "fleet.json")
    specs_by_id = {
        entry["iid"]: SimpleNamespace(
            iid=entry["iid"],
            url=f"http://192.0.2.10:{8000 + int(entry['iid'][1:])}",
            role=SimpleNamespace(value=entry["role"]),
            pin=bool(entry.get("pin", False)),
            attestation_url=f"http://192.0.2.10:{9000 + int(entry['iid'][1:])}/v1/attestation",
            node=str(entry.get("node", "")),
        )
        for entry in loaded_fleet["engines"]
    }
    roll_dir = run_dir / "roll" / f"attempt-{attempt_id}"
    roll_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    driver = ssh_rollout.SSHHostDriver(
        deployment,
        record,
        stage_env,
        remote_dir,
        roll_dir,
        attempt_id,
        specs_by_id,  # type: ignore[arg-type]
        loaded_fleet,
    )
    _bind_driver_to_cluster(monkeypatch, driver, cluster, next_image, next_image_id)
    discover_disc = deployment.recorded("discover") / "discovery"
    for role in deployment.engines():
        inputs_file = discover_disc / f"{role}-inputs.json"
        if not inputs_file.is_file():
            ssh_target.write_json(inputs_file, {"image": IMAGE, "model_dir": "/models/test"})
    candidate = driver.prepare_candidate(next_image)
    current_contract = _contract(loaded_fleet["engine_contract"]["image_digest"])
    next_contract = _contract(next_image_id)
    for idx, iid in enumerate(iids):
        driver.relaunch_engine(
            iid,
            candidate=candidate,
            current_contract=current_contract,
            expected_next=None if idx == 0 else next_contract,
        )
    if promote:
        cal_path = limits_dir / "first-token-calibration.json"
        cal_doc = ssh_target.read_json(cal_path)
        next_cal = {**cal_doc, "contract_fingerprint": next_contract.fingerprint()}
        write_build_evidence(cal_path, next_cal)
        (limits_dir / "profiles.json").unlink(missing_ok=True)
        (limits_dir / "profiles.samples.json").unlink(missing_ok=True)
        cluster._write_profiles_and_samples(
            limits_dir,
            [e["iid"] for e in loaded_fleet["engines"]],
            "sha256:" + "8" * 64,
        )
        driver.promote_router_files(next_contract, next_image, next_image_id)
    return driver


def test_promoted_roll_adopted_by_plan_and_run_with_zero_restarts(
    tmp_path: Path, env: Mapping[str, str], manifest: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    env_v1 = _pinned_five_env(env, image=IMAGE)
    cluster = FakeSSHCluster(tmp_path, manifest)

    code, _ = _deploy_run(monkeypatch, cluster, run_dir, env_v1)
    assert code == 0

    env_v2 = _pinned_five_env(env, image=NEXT_IMAGE)
    _run_driver_roll(
        monkeypatch,
        cluster,
        run_dir,
        env_v2,
        iids=["n1", "n2", "n3", "n4", "n5"],
        promote=True,
    )

    engines_after_roll = dict(cluster.engine_containers)
    sidecars_after_roll = dict(cluster.sidecar_containers)
    routers_after_roll = dict(cluster.router_containers)
    assert (run_dir / "roll" / "promoted.json").is_file()

    plan_code, plan_data = _deploy_run(monkeypatch, cluster, run_dir, env_v2, action="plan")
    assert plan_code == 0
    assert all(not row["runs"] for row in plan_data["stages"])
    assert plan_data["engines"] == {
        "starts": [],
        "joins": [],
        "removes": [],
        "keeps": ["n1", "n2", "n3", "n4", "n5"],
    }
    assert (run_dir / "roll" / "promoted.json").is_file()

    run_code, run_data = _deploy_run(monkeypatch, cluster, run_dir, env_v2, action="run")
    assert run_code == 0
    assert run_data["ran"] == []
    assert cluster.ran_stages == []
    assert cluster.engine_containers == engines_after_roll
    assert cluster.sidecar_containers == sidecars_after_roll
    assert cluster.router_containers == routers_after_roll
    assert not (run_dir / "roll" / "promoted.json").exists()

    second_code, second_data = _deploy_run(monkeypatch, cluster, run_dir, env_v2, action="run")
    assert second_code == 0
    assert second_data["ran"] == []

    status_code, _ = _deploy_run(monkeypatch, cluster, run_dir, env_v2, action="status")
    assert status_code == 0


def test_incomplete_stop_after_roll_is_not_adopted(
    tmp_path: Path, env: Mapping[str, str], manifest: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    env_v1 = _pinned_five_env(env, image=IMAGE)
    cluster = FakeSSHCluster(tmp_path, manifest)

    assert _deploy_run(monkeypatch, cluster, run_dir, env_v1)[0] == 0

    env_v2 = _pinned_five_env(env, image=NEXT_IMAGE)
    _run_driver_roll(
        monkeypatch,
        cluster,
        run_dir,
        env_v2,
        iids=["n1", "n3"],
        promote=False,
    )
    assert not (run_dir / "roll" / "promoted.json").exists()

    run_code, run_data = _deploy_run(monkeypatch, cluster, run_dir, env_v2, action="run")
    assert run_code == 0
    assert "discover" in run_data["ran"]


def test_failed_subsequent_roll_invalidates_earlier_promoted_roll(
    tmp_path: Path, env: Mapping[str, str], manifest: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    env_v1 = _pinned_five_env(env, image=IMAGE)
    cluster = FakeSSHCluster(tmp_path, manifest)

    assert _deploy_run(monkeypatch, cluster, run_dir, env_v1)[0] == 0

    env_v2 = _pinned_five_env(env, image=NEXT_IMAGE)
    _run_driver_roll(
        monkeypatch,
        cluster,
        run_dir,
        env_v2,
        iids=["n1", "n2", "n3", "n4", "n5"],
        promote=True,
        attempt_id="roll1",
    )
    assert (run_dir / "roll" / "promoted.json").is_file()

    env_v3 = _pinned_five_env(env, image=THIRD_IMAGE)
    _run_driver_roll(
        monkeypatch,
        cluster,
        run_dir,
        env_v3,
        iids=["n1"],
        promote=False,
        attempt_id="roll2",
        next_image=THIRD_IMAGE,
        next_image_id="sha256:" + "7" * 64,
    )
    assert not (run_dir / "roll" / "promoted.json").exists()

    run_code, run_data = _deploy_run(monkeypatch, cluster, run_dir, env_v2, action="run")
    assert run_code == 0
    assert "discover" in run_data["ran"]


def test_promoted_roll_plus_slo_change_reconciles_router_without_restarting_engines(
    tmp_path: Path, env: Mapping[str, str], manifest: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    env_v1 = _pinned_five_env(env, image=IMAGE)
    cluster = FakeSSHCluster(tmp_path, manifest)

    assert _deploy_run(monkeypatch, cluster, run_dir, env_v1)[0] == 0

    env_v2 = _pinned_five_env(env, image=NEXT_IMAGE)
    _run_driver_roll(
        monkeypatch,
        cluster,
        run_dir,
        env_v2,
        iids=["n1", "n2", "n3", "n4", "n5"],
        promote=True,
    )
    engines_after_roll = dict(cluster.engine_containers)
    sidecars_after_roll = dict(cluster.sidecar_containers)

    env_v2_slo = {**env_v2, "NARWHAL_TTFT_S": "3.5"}
    run_code, run_data = _deploy_run(monkeypatch, cluster, run_dir, env_v2_slo, action="run")
    assert run_code == 0
    assert cluster.engine_containers == engines_after_roll
    assert cluster.sidecar_containers == sidecars_after_roll
    assert "discover" not in run_data["ran"]
    assert "profile" not in run_data["ran"]
    assert "calibrate" not in run_data["ran"]
    assert "fleet-limits" in run_data["ran"]
    assert any(stage.startswith("router-start[") for stage in run_data["ran"])


def test_promoted_roll_plus_engine_setting_change_restarts_from_discover(
    tmp_path: Path, env: Mapping[str, str], manifest: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    env_v1 = _pinned_five_env(env, image=IMAGE)
    cluster = FakeSSHCluster(tmp_path, manifest)

    assert _deploy_run(monkeypatch, cluster, run_dir, env_v1)[0] == 0

    env_v2 = _pinned_five_env(env, image=NEXT_IMAGE)
    _run_driver_roll(
        monkeypatch,
        cluster,
        run_dir,
        env_v2,
        iids=["n1", "n2", "n3", "n4", "n5"],
        promote=True,
    )

    env_v2_ctx = {**env_v2, "NARWHAL_CONTEXT_LENGTH": "16384"}
    run_code, run_data = _deploy_run(monkeypatch, cluster, run_dir, env_v2_ctx, action="run")
    assert run_code == 0
    assert "discover" in run_data["ran"]
    assert any(stage.startswith("engine-start[") for stage in run_data["ran"])


def test_resumed_two_step_roll_merges_earlier_engine_metadata_for_adoption(
    tmp_path: Path, env: Mapping[str, str], manifest: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    env_v1 = _pinned_five_env(env, image=IMAGE)
    cluster = FakeSSHCluster(tmp_path, manifest)

    assert _deploy_run(monkeypatch, cluster, run_dir, env_v1)[0] == 0

    env_v2 = _pinned_five_env(env, image=NEXT_IMAGE)
    _run_driver_roll(
        monkeypatch,
        cluster,
        run_dir,
        env_v2,
        iids=["n1", "n3"],
        promote=False,
        attempt_id="roll-step1",
    )
    _run_driver_roll(
        monkeypatch,
        cluster,
        run_dir,
        env_v2,
        iids=["n2", "n4", "n5"],
        promote=True,
        attempt_id="roll-step2",
    )
    engines_after_roll = dict(cluster.engine_containers)
    sidecars_after_roll = dict(cluster.sidecar_containers)

    run_code, run_data = _deploy_run(monkeypatch, cluster, run_dir, env_v2, action="run")
    assert run_code == 0
    assert run_data["ran"] == []
    assert cluster.engine_containers == engines_after_roll
    assert cluster.sidecar_containers == sidecars_after_roll


def test_dead_rolled_container_is_detected_by_plan_and_repaired_by_run(
    tmp_path: Path, env: Mapping[str, str], manifest: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    env_v1 = _pinned_five_env(env, image=IMAGE)
    cluster = FakeSSHCluster(tmp_path, manifest)

    assert _deploy_run(monkeypatch, cluster, run_dir, env_v1)[0] == 0

    env_v2 = _pinned_five_env(env, image=NEXT_IMAGE)
    _run_driver_roll(
        monkeypatch,
        cluster,
        run_dir,
        env_v2,
        iids=["n1", "n2", "n3", "n4", "n5"],
        promote=True,
    )
    engines_after_roll = dict(cluster.engine_containers)
    sidecars_after_roll = dict(cluster.sidecar_containers)
    router_after_roll = dict(cluster.router_containers)
    del cluster.engine_containers["engine-3"]

    plan_code, plan_data = _deploy_run(monkeypatch, cluster, run_dir, env_v2, action="plan")
    assert plan_code == 0
    stage_by_name = {row["stage"]: row for row in plan_data["stages"]}
    assert stage_by_name["engine-start[engine-3]"]["runs"] is True
    assert stage_by_name["engine-start[engine-1]"]["runs"] is False
    assert stage_by_name["discover"]["runs"] is False

    run_code, run_data = _deploy_run(monkeypatch, cluster, run_dir, env_v2, action="run")
    assert run_code == 0
    assert "engine-start[engine-3]" in run_data["ran"]
    assert "discover" not in run_data["ran"]
    assert "engine-start[engine-1]" not in run_data["ran"]
    assert not (run_dir / "roll" / "promoted.json").exists()
    for healthy in ("engine-1", "engine-2", "engine-4", "engine-5"):
        assert cluster.engine_containers[healthy] == engines_after_roll[healthy]
        assert cluster.sidecar_containers[healthy] == sidecars_after_roll[healthy]
    assert cluster.router_containers == router_after_roll


def test_adopt_flattens_merged_profile_samples_sidecar(
    tmp_path: Path, env: Mapping[str, str], manifest: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from narwhal.profiling.probe.offline import merge_profiles
    from narwhal.profiling.store import measured_evidence

    run_dir = tmp_path / "run"
    env_v1 = _pinned_five_env(env, image=IMAGE)
    cluster = FakeSSHCluster(tmp_path, manifest)

    assert _deploy_run(monkeypatch, cluster, run_dir, env_v1)[0] == 0

    env_v2 = _pinned_five_env(env, image=NEXT_IMAGE)
    _run_driver_roll(
        monkeypatch,
        cluster,
        run_dir,
        env_v2,
        iids=["n1", "n2", "n3", "n4", "n5"],
        promote=True,
    )
    record = run_record.read(run_dir)
    limits_dir = run_dir / record["stages"]["fleet-limits"]["directory"]
    src_a = limits_dir / "roll-src-a"
    src_b = limits_dir / "roll-src-b"
    src_a.mkdir(parents=True, exist_ok=True)
    src_b.mkdir(parents=True, exist_ok=True)
    cluster._write_profiles_and_samples(src_a, ["n1", "n2", "n3"], "sha256:" + "8" * 64)
    cluster._write_profiles_and_samples(src_b, ["n4", "n5"], "sha256:" + "8" * 64)
    (limits_dir / "profiles.json").unlink()
    (limits_dir / "profiles.samples.json").unlink()
    assert (
        merge_profiles(
            [src_a / "profiles.json", src_b / "profiles.json"],
            limits_dir / "profiles.json",
            {"n1", "n2", "n3", "n4", "n5"},
        )
        == 0
    )
    merged_raw = json.loads((limits_dir / "profiles.samples.json").read_text())
    assert "sources" in merged_raw

    run_code, run_data = _deploy_run(monkeypatch, cluster, run_dir, env_v2, action="run")
    assert run_code == 0
    assert run_data["ran"] == []

    updated = run_record.read(run_dir)
    adopted_samples = (
        run_dir / updated["stages"]["profile"]["directory"] / "host" / "profiles.samples.json"
    )
    flattened = json.loads(adopted_samples.read_text())
    assert "engines" in flattened
    assert "sources" not in flattened
    assert sorted(flattened["engines"]) == ["n1", "n2", "n3", "n4", "n5"]
    evidence, problems = measured_evidence(adopted_samples)
    assert not problems
    assert sorted(evidence) == ["n1", "n2", "n3", "n4", "n5"]
    # Unprobed LIVE facts such as fabric-edge link must not receive artificial observed_at stamps.
    for skey, entry in updated["stages"].items():
        if skey.startswith("fabric-edge["):
            assert entry.get("observed_at") == {}
