"""Tests for adding and removing fleet-file engines on SSH hosts without a fleet restart."""

from __future__ import annotations

import base64
import json
import shlex
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from narwhal.config import EngineContract
from narwhal.deployment.capacity import cache_groups
from narwhal.deployment.pipeline import run_record, supervision
from narwhal.deployment.pipeline.runner.contract import Outcome, StageFailed
from narwhal.deployment.provision import images
from narwhal.deployment.spec.hosts import Host
from narwhal.deployment.spec.release_manifest import Manifest
from narwhal.deployment.spec.role_env import write_environment
from narwhal.deployment.ssh import commands as ssh_commands
from narwhal.deployment.ssh import inputs as ssh_inputs
from narwhal.deployment.ssh.target import deployment as ssh_target

from .conftest import ENGINE_KEY, IMAGE, ROUTER_TOKEN

pytestmark = pytest.mark.timeout(30)

NEXT_IMAGE = "ghcr.io/example/engine@sha256:" + "9" * 64
HOST_IMAGE_ID = "sha256:" + "4" * 64
ENGINE_IMAGE_ID = "sha256:" + "3" * 64
NEXT_IMAGE_ID = "sha256:" + "8" * 64


def _contract(image_id: str = ENGINE_IMAGE_ID) -> EngineContract:
    return EngineContract(
        engine_version="0.11.0",
        image_digest=image_id,
        transfer_version="0.6.0",
        connector_version=1,
        model_architecture="TestForCausalLM",
        model_dtype="bfloat16",
        kv_heads=8,
        head_size=128,
        hidden_layers=32,
        attention_backend="FLASH_ATTN",
        kv_cache_dtype="auto",
        cross_layers_blocks=False,
        hybrid_kv_cache_manager=False,
        connector="NixlConnector",
        kv_role="kv_both",
        transfer_mode="heterogeneous",
        speculative_config="none",
        enforce_handshake_compat=True,
    )


def _node_env(
    base_env: Mapping[str, str],
    count: int,
    *,
    image: str = IMAGE,
    multi_host: bool = False,
) -> dict[str, str]:
    values = dict(base_env)
    values["NARWHAL_ENGINE_IMAGE"] = image
    values["NARWHAL_TTFT_S"] = "5.0"
    values["NARWHAL_TPOT_S"] = "0.1"
    active_hosts = count if multi_host else 1
    host_names = {
        f"deploy@host-{chr(ord('a') + i)}": f"node-{i + 1}" for i in range(max(active_hosts, 1))
    }
    if not multi_host:
        host_names = {f"deploy@host-{chr(ord('a') + i)}": f"node-{i + 1}" for i in range(6)}
    values["NARWHAL_SSH_HOST_NAMES"] = json.dumps(host_names)
    for key_name in [k for k in values if k.startswith("NARWHAL_NODE_")]:
        del values[key_name]
    for n in range(1, count + 1):
        host_letter = chr(ord("a") + (n - 1)) if multi_host else "a"
        values[f"NARWHAL_NODE_{n}_SSH"] = f"deploy@host-{host_letter}"
        values[f"NARWHAL_NODE_{n}_GPU_IDS"] = "0" if multi_host else str(n - 1)
        values[f"NARWHAL_NODE_{n}_ENGINE_PORT"] = str(8000 + n)
        values[f"NARWHAL_NODE_{n}_KV_SIDE_CHANNEL_PORT"] = str(5600 + n)
        values[f"NARWHAL_NODE_{n}_ATTEST_PORT"] = str(9000 + n)
        values[f"NARWHAL_NODE_{n}_UCX_TCP_PORT_RANGE"] = (
            f"{20000 + (n - 1) * 100}-{20099 + (n - 1) * 100}"
        )
    return values


def _encode_files(files: Mapping[str, bytes]) -> str:
    return "".join(
        f"narwhal-file {name} {base64.b64encode(data).decode()}\n" for name, data in files.items()
    )


class FakeSSHCluster:
    """In-memory SSH cluster double for `Deployment.runner()` stage execution."""

    def __init__(self, root: Path, manifest: Manifest) -> None:
        self.root = root
        self.manifest = manifest
        self.engine_containers: dict[str, dict[str, str]] = {}
        self.sidecar_containers: dict[str, dict[str, Any]] = {}
        self.router_containers: dict[str, dict[str, Any]] = {}
        self.router_urls_by_host: dict[str, str] = {}
        self.router_policy: str = "individual"
        self.router_engine_containers: dict[str, dict[str, str]] = {}
        self.router_membership: list[dict[str, Any]] = []
        self.controlling_router_host: str | None = None
        self.remote_files: dict[tuple[str, str], bytes] = {}
        self.ran_stages: list[str] = []
        self.profile_commands: list[str] = []
        self.calibrate_commands: list[str] = []
        self.preflight_commands: list[str] = []
        self.preflight_uploads: list[dict[str, bytes]] = []
        self.candidate_deadline_s: float = 1.2
        self.profile_overrides: dict[str, dict[str, Any]] = {}
        self.fleet_requests: list[dict[str, Any]] = []
        self.stopped_engines: list[str] = []
        self.stopped_sidecars: list[str] = []
        self.refuse_join: dict[str, str] | None = None
        self._seq = 0

    def _next_cid(self, label: str) -> str:
        self._seq += 1
        prefix = f"{label}-{self._seq}-"
        return (prefix + "f" * 64)[:64]

    def bind(self, deployment: ssh_target.Deployment, monkeypatch: pytest.MonkeyPatch) -> None:
        """Attach fake stage actions and live probes to `deployment`."""
        deployment.announce = lambda _line: None
        cluster = self

        def wrap(stage_name: str, fn: Any) -> Any:
            def action(context: Any) -> Any:
                cluster.ran_stages.append(run_record.key(stage_name, context.instance))
                return fn(deployment, context)

            return action

        orig_runner = deployment.runner

        def build_runner() -> Any:
            runner = orig_runner()
            runner.actions = {
                "access": wrap("access", self._access),
                "images": wrap("images", self._images),
                "model": wrap("model", self._model),
                "discover": wrap("discover", self._discover),
                "roles": wrap("roles", self._roles),
                "engine-inspect": wrap("engine-inspect", self._engine_inspect),
                "engine-prepare": wrap("engine-prepare", self._engine_prepare),
                "engine-check": wrap("engine-check", self._engine_check),
                "engine-start": wrap("engine-start", self._engine_start),
                "engine-probe": wrap("engine-probe", self._engine_probe),
                "cache-capture": wrap("cache-capture", self._cache_capture),
                "transfer-measure": wrap("transfer-measure", self._transfer_measure),
                "cache-groups": wrap("cache-groups", self._cache_groups),
                "fabric-budget": wrap("fabric-budget", self._fabric_budget),
                "fabric-edge": wrap("fabric-edge", self._fabric_edge),
                "fleet-inventory": wrap("fleet-inventory", self._fleet_inventory),
                "attest-capture": wrap("attest-capture", self._attest_capture),
                "sidecar-start": wrap("sidecar-start", self._sidecar_start),
                "sidecar-verify": wrap("sidecar-verify", self._sidecar_verify),
                "finalize-fleet": wrap("finalize-fleet", self._finalize_fleet),
                "profile": wrap("profile", self._profile),
                "calibrate": wrap("calibrate", self._calibrate),
                "fleet-limits": wrap("fleet-limits", self._fleet_limits),
                "preflight": wrap("preflight", self._preflight),
                "witness-start": wrap("witness-start", self._witness_start),
                "router-start": wrap("router-start", self._router_start),
                "load-balancer": wrap("load-balancer", self._load_balancer),
                "monitoring": wrap("monitoring", self._monitoring),
                "trial": wrap("trial", lambda _dep, _ctx: None),
            }
            runner.probes = {
                "staged_model": lambda _inst, rec: rec,
                "host_images": lambda _inst, rec: rec,
                "role_files": lambda _inst, rec: rec,
                "launch": lambda inst, rec: rec if inst in cluster.engine_containers else None,
                "engine_identity": lambda inst, rec: (
                    rec if cluster.engine_containers.get(inst) == rec else None
                ),
                "link": lambda _inst, rec: rec,
                "sidecar_identity": lambda inst, rec: (
                    rec if cluster.sidecar_containers.get(inst) == rec else None
                ),
                "router_identity": lambda inst, rec: (
                    rec if cluster.router_containers.get(inst) == rec else None
                ),
                "witness_identity": lambda _inst, rec: rec,
                "load_balancer_identity": lambda _inst, rec: rec,
                "monitoring_identity": lambda _inst, rec: rec,
            }
            return runner

        monkeypatch.setattr(deployment, "runner", build_runner)

    def _image_id(self, env: Mapping[str, str]) -> str:
        return NEXT_IMAGE_ID if env.get("NARWHAL_ENGINE_IMAGE") == NEXT_IMAGE else ENGINE_IMAGE_ID

    def _access(self, _deployment: ssh_target.Deployment, context: Any) -> None:
        (context.directory / "hostname.txt").write_text(f"{context.instance}\n")

    def _images(self, _deployment: ssh_target.Deployment, context: Any) -> Outcome:
        pulled = {"narwhal-host": HOST_IMAGE_ID}
        ssh_target.write_json(
            context.directory / images.EVIDENCE,
            {
                "host": context.instance,
                "release": "1.0.0",
                "platform": "linux/amd64",
                "references": {"narwhal": "ghcr.io/example/host@sha256:" + "4" * 64},
                "images": pulled,
            },
        )
        return Outcome({"host_images": {"host": context.instance, "images": pulled}})

    def _model(self, _deployment: ssh_target.Deployment, _context: Any) -> Outcome:
        return Outcome({"staged_model": {"tree_sha256": "c" * 64, "hosts": {}}})

    def _discover(self, deployment: ssh_target.Deployment, context: Any) -> Outcome:
        config = context.directory / "config"
        disc = context.directory / "discovery"
        config.mkdir(mode=0o700, exist_ok=True)
        disc.mkdir(mode=0o700, exist_ok=True)
        hosts = deployment.hosts()
        ssh_target.write_json(
            config / "hosts.local.json",
            {
                "hosts": [
                    {
                        "id": h.id,
                        "ssh_env": h.ssh_env,
                        "password_env": h.password_env,
                        "roles": list(h.roles),
                    }
                    for h in hosts
                ]
            },
        )
        image_id = self._image_id(deployment.env)
        derived: dict[str, str] = {
            "NARWHAL_TRANSFER_TRANSPORT": "ucx_tcp",
            **{
                h.ssh_env: deployment.env[h.ssh_env] for h in hosts if deployment.env.get(h.ssh_env)
            },
        }
        topo_engines = []
        fleet_engines = []
        launches: dict[str, Any] = {}
        for role in deployment.engines():
            n = int(role.split("-")[1])
            host = deployment.owner(role)
            host_num = int(host.id.split("-")[1]) if host.id.startswith("node-") else 1
            host_ip = f"192.0.2.{9 + host_num}"
            gpu = deployment.env.get(f"NARWHAL_NODE_{n}_GPU_IDS", str(n - 1))
            engine_port = deployment.env.get(f"NARWHAL_NODE_{n}_ENGINE_PORT", str(8000 + n))
            attest_port = deployment.env.get(f"NARWHAL_NODE_{n}_ATTEST_PORT", str(9000 + n))
            derived[f"NARWHAL_NODE_{n}_IP"] = host_ip
            derived[f"NARWHAL_NODE_{n}_URL"] = f"http://{host_ip}:{engine_port}"
            derived[f"NARWHAL_NODE_{n}_ATTESTATION_URL"] = (
                f"http://{host_ip}:{attest_port}/v1/attestation"
            )
            derived[f"NARWHAL_NODE_{n}_FABRIC_INTERFACE"] = "eth0"
            topo_engines.append(
                {
                    "role": role,
                    "machine": host.id,
                    "slot": n - 1,
                    "gpu_ids": gpu,
                    "fabric_interface": "eth0",
                    "transfer_transport": "ucx_tcp",
                    "engine_port": engine_port,
                    "attest_port": attest_port,
                    "kv_side_channel_port": str(5600 + n),
                    "ucx_tcp_port_range": deployment.env[f"NARWHAL_NODE_{n}_UCX_TCP_PORT_RANGE"],
                }
            )
            pinned = deployment.env.get(f"NARWHAL_NODE_{n}_PIN") == "true"
            fleet_engines.append(
                {
                    "iid": f"n{n}",
                    "url": f"${{NARWHAL_NODE_{n}_URL}}",
                    "attestation_url": f"${{NARWHAL_NODE_{n}_ATTESTATION_URL}}",
                    "role": deployment.env.get(
                        f"NARWHAL_NODE_{n}_ROLE", "prefill" if n == 1 else "decode"
                    ),
                    **({"pin": True} if pinned else {}),
                }
            )
            obs_path = disc / f"{role}.json"
            ssh_target.write_json(
                obs_path,
                {
                    "image_id": image_id,
                    "model_sha256": "d" * 64,
                    "model_tree_sha256": "c" * 64,
                    "gpus": [
                        {
                            "id": gpu,
                            "name": "NVIDIA B200",
                            "uuid": f"GPU-{n:08d}-0000-0000-0000-000000000000",
                        }
                    ],
                },
            )
            launches[role] = {
                "accelerator": "cuda",
                "tensor_parallel_size": 1,
                "gpu_visibility_env": "CUDA_VISIBLE_DEVICES",
                "gpu_ids": [gpu],
                "runtime": {"backend": deployment.env.get("NARWHAL_ENGINE_BACKEND", "vllm")},
                "transfer": {"transport": "ucx_tcp", "net_devices": "eth0"},
                "sources": {"runtime": f"discovery/{role}.json"},
            }
        write_environment(config / "deployment.env", derived)
        ssh_target.write_json(
            config / "fleet.json",
            {
                "schema": "narwhal.fleet",
                "schema_version": 2,
                "model": "served-model",
                "engines": fleet_engines,
                "slo": {"ttft_s": 10.0, "tpot_s": 0.125},
                "profiles": {"path": "profiles.json"},
                "engine": {
                    "attestation_key_path": "runs/deployment/attestation.key",
                    "engine_api_key_env": "NARWHAL_ENGINE_KEY",
                },
            },
        )
        ssh_target.write_json(
            config / "engine-launch.local.json",
            {"schema": "narwhal.engine-launch", "schema_version": 1, "engines": launches},
        )
        ssh_target.write_json(
            disc / "manifest.json",
            {"roles": deployment.engines(), "model_tree_sha256": "c" * 64},
        )
        topo_product = {"engines": topo_engines, "derived": dict(sorted(derived.items()))}
        ssh_target.write_json(disc / "topology.json", topo_product)
        return Outcome({"topology": topo_product})

    def _roles(self, deployment: ssh_target.Deployment, context: Any) -> Outcome:
        env = deployment.stage_env(context.outputs("discover"))
        roles_root = context.directory / images.ROLES
        hosts = deployment.hosts()
        for host in hosts:
            hdir = roles_root / host.id
            hdir.mkdir(mode=0o700, parents=True, exist_ok=True)
            launches = ssh_target.read_json(Path(env["NARWHAL_LAUNCH_CONFIG"]))["engines"]
            for role in host.roles:
                if role.startswith("engine-"):
                    n = int(role.split("-")[1])
                    write_environment(
                        hdir / f".env.{role}",
                        {
                            "NARWHAL_ENGINE_KEY": ENGINE_KEY,
                            "NARWHAL_ENGINE_IMAGE": env["NARWHAL_ENGINE_IMAGE"],
                            "NARWHAL_MODEL_CONFIG_SHA256": "d" * 64,
                            "NARWHAL_FABRIC_INTERFACE": "eth0",
                            f"NARWHAL_NODE_{n}_IP": "192.0.2.10",
                            f"NARWHAL_NODE_{n}_URL": env[f"NARWHAL_NODE_{n}_URL"],
                            f"NARWHAL_NODE_{n}_ATTESTATION_URL": env[
                                f"NARWHAL_NODE_{n}_ATTESTATION_URL"
                            ],
                        },
                    )
                    ssh_target.write_json(hdir / f"engine-launch.{role}.json", launches[role])
                elif role in ("router", "standby-router"):
                    router_vars = {
                        k: v
                        for k, v in env.items()
                        if k.startswith("NARWHAL_NODE_")
                        and k.endswith(("_URL", "_ATTESTATION_URL"))
                    }
                    write_environment(
                        hdir / f".env.{role}",
                        {"NARWHAL_ROUTER_TOKEN": ROUTER_TOKEN, **router_vars},
                    )
                    (hdir / "fleet.local.json").write_bytes(Path(env["NARWHAL_FLEET"]).read_bytes())
                    ssh_target.write_json(
                        hdir / "profiling-limits.json",
                        {"engines": {f"n{int(r.split('-')[1])}": 64 for r in deployment.engines()}},
                    )
        return Outcome({"role_files": {"host": context.instance, "files": [".env"]}})

    def _engine_inspect(self, _deployment: ssh_target.Deployment, context: Any) -> None:
        role = context.instance
        if role in self.engine_containers:
            self.stopped_engines.append(role)
            del self.engine_containers[role]
        if role in self.sidecar_containers:
            self.stopped_sidecars.append(role)
            del self.sidecar_containers[role]
        (context.directory / "inspected.json").write_text("{}\n")

    def _engine_prepare(self, deployment: ssh_target.Deployment, context: Any) -> Outcome:
        role = context.instance
        host = deployment.owner(role)
        launch_doc = {"role": role, "image": self._image_id(deployment.env)}
        ssh_target.write_json(context.directory / "launch.json", launch_doc)
        return Outcome(
            {
                "launch": {
                    "host": host.id,
                    "directory": f"launches/{role}/attempt-{context.attempt}/launch",
                    "plan_sha256": "p" * 64,
                }
            }
        )

    def _engine_check(self, _deployment: ssh_target.Deployment, context: Any) -> None:
        ssh_target.write_json(context.directory / "checked.json", {"ok": True})

    def _engine_start(self, deployment: ssh_target.Deployment, context: Any) -> Outcome:
        role = context.instance
        host = deployment.owner(role)
        cid = self._next_cid(role)
        identity = {"host": host.id, "container_id": cid, "started_at": f"t-{self._seq}"}
        self.engine_containers[role] = identity
        ssh_target.write_json(context.directory / "container-start.json", identity)
        return Outcome({"engine_identity": identity}, ({"name": role, **identity},))

    def _engine_probe(self, _deployment: ssh_target.Deployment, context: Any) -> None:
        ssh_target.write_json(context.directory / "probe.json", {"ok": True})

    def _cache_capture(self, deployment: ssh_target.Deployment, context: Any) -> Outcome:
        role = context.instance
        _, _, package = deployment.package_of(context)
        host = deployment.owner(role)
        launch_sha = ssh_target.file_digest(package / host.id / f"engine-launch.{role}.json")
        layout = {
            "schema_version": 1,
            "sizing": cache_groups.LAYOUT_SIZING,
            "image": self._image_id(deployment.env),
            "model_config_sha256": "d" * 64,
            "launch_config_sha256": launch_sha,
            "plan_sha256": "p" * 64,
            "ranks": [{"rank": 0, "layers": [{"layer": "0", "bytes": 1024}]}],
        }
        ssh_target.write_json(context.directory / "cache-layout.json", layout)
        return Outcome(
            {
                "cache_geometry": cache_groups.geometry_digest(
                    context.directory / "cache-layout.json"
                )
            }
        )

    def _transfer_measure(self, deployment: ssh_target.Deployment, context: Any) -> Outcome:
        role = context.instance
        _, _, package = deployment.package_of(context)
        host = deployment.owner(role)
        launch_sha = ssh_target.file_digest(package / host.id / f"engine-launch.{role}.json")
        tdir = context.directory / "transfer"
        tdir.mkdir(mode=0o700, exist_ok=True)
        (tdir / "before.prom").write_text("# before\n")
        (tdir / "after.prom").write_text("# after\n")
        transfer_doc = {
            "schema": cache_groups.TRANSFER_SCHEMA,
            "schema_version": 1,
            "image": self._image_id(deployment.env),
            "model_config_sha256": "d" * 64,
            "launch_config_sha256": launch_sha,
            "plan_sha256": "p" * 64,
            "series": "ucx",
            "prompt_tokens": 1024,
            "handoffs": 4,
            "payload_bytes_per_handoff": 1048576,
            "metrics_sha256": {
                "before.prom": ssh_target.file_digest(tdir / "before.prom"),
                "after.prom": ssh_target.file_digest(tdir / "after.prom"),
            },
        }
        ssh_target.write_json(tdir / "transfer.json", transfer_doc)
        return Outcome({"handoff_geometry": ssh_target.file_digest(tdir / "transfer.json")})

    def _cache_groups(self, deployment: ssh_target.Deployment, context: Any) -> None:
        deployment.measurement.cache_groups(context)

    def _fabric_budget(self, _deployment: ssh_target.Deployment, context: Any) -> None:
        bdir = context.directory / "budget"
        bdir.mkdir(mode=0o700, exist_ok=True)
        ssh_target.write_json(bdir / "budget.json", {"required_gbps": 1.0})

    def _fabric_edge(self, _deployment: ssh_target.Deployment, context: Any) -> Outcome:
        ssh_target.write_json(context.directory / "edge.json", {"edge": context.instance})
        return Outcome({"link": {"sample": "sha256:" + "1" * 64}})

    def _fleet_inventory(self, deployment: ssh_target.Deployment, context: Any) -> None:
        _, _, package = deployment.package_of(context)
        fleet = ssh_target.read_json(package / context.instance / "fleet.local.json")
        ssh_target.write_json(
            context.directory / "inventory.json",
            {"engines": [e["iid"] for e in fleet["engines"]]},
        )

    def _binding_for(self, env: Mapping[str, str]) -> str:
        digit = "8" if self._image_id(env) == NEXT_IMAGE_ID else "3"
        return "sha256:" + digit * 64

    def _attest_capture(self, deployment: ssh_target.Deployment, context: Any) -> Outcome:
        contract = _contract(self._image_id(deployment.env)).fields()
        binding = self._binding_for(deployment.env)
        adir = context.directory / "attestation"
        adir.mkdir(mode=0o700, exist_ok=True)
        ssh_target.write_json(
            adir / "engine-attestation.json",
            {"contract": contract, "binding": binding},
        )
        return Outcome({"binding": binding, "engine_contract": contract})

    def _sidecar_start(self, deployment: ssh_target.Deployment, context: Any) -> Outcome:
        role = context.instance
        n = int(role.split("-")[1])
        host = deployment.owner(role)
        cid = self._next_cid(f"sidecar-{n}")
        identity = {
            "host": host.id,
            "kind": supervision.DockerContainer.kind,
            "container": f"narwhal-{context.run_id}-sidecar-{n}",
            "container_id": cid,
            "image_id": HOST_IMAGE_ID,
            "started_at": f"ts-{self._seq}",
            "restarts": 0,
        }
        self.sidecar_containers[role] = identity
        return Outcome(
            {"sidecar_identity": identity},
            ({"name": f"sidecar-{n}", **identity},),
        )

    def _sidecar_verify(self, _deployment: ssh_target.Deployment, context: Any) -> None:
        ssh_target.write_json(context.directory / "verified.json", {"ok": True})

    def _finalize_fleet(self, deployment: ssh_target.Deployment, context: Any) -> None:
        _, _, package = deployment.package_of(context)
        fleet = ssh_target.read_json(package / context.instance / "fleet.local.json")
        fleet["engine_contract"] = _contract(self._image_id(deployment.env)).fields()
        hdir = context.directory / "host"
        hdir.mkdir(mode=0o700, exist_ok=True)
        ssh_target.write_json(hdir / "fleet.json", fleet)

    def _write_profiles_and_samples(self, hdir: Path, iids: Sequence[str], binding: str) -> None:
        from narwhal.profiling.model import Profile
        from narwhal.profiling.store import ProfileStore

        store = ProfileStore(hdir / "profiles.json", load=False)
        engines_ev: dict[str, Any] = {}
        for iid in iids:
            overrides = self.profile_overrides.get(iid, {})
            prof = Profile(
                iid=iid,
                ttft_a=overrides.get("ttft_a", 0.0),
                ttft_b=overrides.get("ttft_b", 0.0001),
                ttft_c=overrides.get("ttft_c", 0.01),
                tpot_slope=overrides.get("tpot_slope", 0.00001),
                tpot_intercept=overrides.get("tpot_intercept", 0.01),
                tpot_request_slope=overrides.get("tpot_request_slope", 0.0001),
                kv_capacity_tokens=65536,
                decode_min_requests=1,
                decode_max_requests=64,
                decode_min_kv_tokens=256,
                decode_max_kv_tokens=32768,
                prefill_min_tokens=256,
                prefill_max_tokens=8192,
                decode_min_output_tokens=32,
                decode_max_output_tokens=128,
                decode_fit_mape=0.01,
                decode_cv_mape=0.01,
                generation_digest=binding,
                nominal=False,
            )
            store.put(prof)
            row = next(
                r
                for r in ssh_target.read_json(hdir / "profiles.json")["profiles"]
                if r["iid"] == iid
            )
            engines_ev[iid] = {"profile": row}
        ssh_target.write_json(
            hdir / "profiles.samples.json",
            {"method_version": 3, "engines": engines_ev},
        )

    def _controlling_url(self) -> str | None:
        if not self.router_containers:
            return None
        preferred = self.controlling_router_host
        if preferred and preferred in self.router_containers:
            return self.router_urls_by_host.get(preferred)
        first_host = next(iter(self.router_containers))
        return self.router_urls_by_host.get(first_host)

    def _make_image_shell(self) -> Any:
        cluster = self

        class FakeImageShell:
            def run(self, _host: Host, _stage: str, _op: str, script: str) -> str:
                controlling_url = cluster._controlling_url()
                if "host_http controls " in script:
                    target_url = shlex.split(script)[-1].rstrip("/")
                    return (
                        "true"
                        if controlling_url is not None and target_url == controlling_url.rstrip("/")
                        else "false"
                    )
                if "host_http responses " in script:
                    return _encode_files(
                        {
                            "health.json": b'{"status":"ok"}',
                            "ready.json": b'{"ready":true}',
                            "lifecycle.json": json.dumps({"process_starts": {}}).encode(),
                            "engines.json": json.dumps(
                                {
                                    "generation": 1,
                                    "engines": cluster.router_membership,
                                    "leaving": [],
                                }
                            ).encode(),
                        }
                    )
                if "host_http overhead " in script:
                    return _encode_files(
                        {
                            "overhead.json": json.dumps(
                                {
                                    "overhead_seconds": 0.01,
                                    "rounds": [{"overhead_seconds": 0.01}],
                                }
                            ).encode()
                        }
                    )
                if "host_http readmit " in script:
                    return _encode_files({"readmission.json": b'{"readmissions":[]}'})
                if "host_http fleet " in script:
                    parts = shlex.split(script)
                    req = json.loads(parts[parts.index("--request") + 1])
                    cluster.fleet_requests.append(req)
                    verb = req["verb"]
                    router_url = controlling_url or "http://192.0.2.10:8000"
                    member_states = {
                        e["iid"]: (
                            "active"
                            if cluster.engine_containers.get(f"engine-{e['iid'][1:]}")
                            == cluster.router_engine_containers.get(f"engine-{e['iid'][1:]}")
                            else "ejected"
                        )
                        for e in cluster.router_membership
                    }
                    if verb == "status":
                        res: dict[str, Any] = {
                            "action": "status",
                            "outcome": "ok",
                            "router": router_url,
                            "membership": {
                                "generation": 1,
                                "engines": [
                                    {
                                        "engine": e["iid"],
                                        "role": e["role"],
                                        "state": member_states[e["iid"]],
                                        "accepts_new": member_states[e["iid"]] == "active",
                                    }
                                    for e in cluster.router_membership
                                ],
                            },
                        }
                    elif verb in ("drain", "readmit"):
                        if cluster.router_policy == "whole_wave" and not req.get("wave"):
                            res = {
                                "action": verb,
                                "outcome": "refused",
                                "router": router_url,
                                "error": "whole_wave policy refuses single-engine drain/readmit",
                            }
                        elif any(state != "active" for state in member_states.values()):
                            res = {
                                "action": verb,
                                "outcome": "refused",
                                "router": router_url,
                                "error": "member engines restarted and are not active",
                            }
                        else:
                            res = {
                                "action": verb,
                                "outcome": "ok",
                                "router": router_url,
                                "error": None,
                            }
                    elif verb == "join":
                        entry = req["entry"]
                        iid = entry["iid"]
                        if cluster.router_policy == "whole_wave":
                            res = {
                                "action": "join",
                                "engines": [iid],
                                "router": router_url,
                                "outcome": "refused",
                                "error": "whole_wave policy refuses join",
                            }
                        elif cluster.refuse_join and iid in cluster.refuse_join:
                            reason = cluster.refuse_join[iid]
                            res = {
                                "action": "join",
                                "engines": [iid],
                                "router": router_url,
                                "outcome": "refused",
                                "changes": [
                                    {
                                        "action": "join",
                                        "engine": iid,
                                        "router": router_url,
                                        "outcome": "refused",
                                        "error": reason,
                                    }
                                ],
                                "error": f"{iid}: {reason}",
                            }
                        else:
                            if all(e["iid"] != iid for e in cluster.router_membership):
                                cluster.router_membership.append(
                                    {"iid": iid, "role": entry.get("role", "decode")}
                                )
                            role = f"engine-{iid[1:]}"
                            if role in cluster.engine_containers:
                                cluster.router_engine_containers[role] = dict(
                                    cluster.engine_containers[role]
                                )
                            res = {
                                "action": "join",
                                "engines": [iid],
                                "router": router_url,
                                "outcome": "ok",
                                "changes": [
                                    {
                                        "action": "join",
                                        "engine": iid,
                                        "router": router_url,
                                        "outcome": "ok",
                                        "error": None,
                                    }
                                ],
                                "error": None,
                            }
                    elif verb == "remove":
                        iid = req["engines"][0]
                        assert f"engine-{iid[1:]}" in cluster.engine_containers, (
                            "removed engine container stopped before router removal completed"
                        )
                        cluster.router_membership = [
                            e for e in cluster.router_membership if e["iid"] != iid
                        ]
                        cluster.router_engine_containers.pop(f"engine-{iid[1:]}", None)
                        res = {
                            "action": "remove",
                            "engines": [iid],
                            "router": router_url,
                            "outcome": "ok",
                            "changes": [
                                {
                                    "action": "remove",
                                    "engine": iid,
                                    "router": router_url,
                                    "outcome": "ok",
                                    "left": True,
                                    "error": None,
                                }
                            ],
                            "error": None,
                        }
                    else:
                        raise AssertionError(f"unexpected fleet verb {verb}")
                    return _encode_files({"result.json": json.dumps(res).encode()})
                raise AssertionError(f"unexpected image_ssh script: {script}")

        return FakeImageShell()

    def _profile(self, deployment: ssh_target.Deployment, context: Any) -> None:
        def fake_router_step(
            ctx: Any,
            operation: str,
            command: str,
            upload: Mapping[str, Path] | None = None,
            host_id: str | None = None,
        ) -> None:
            _ = (operation, upload, host_id)
            self.profile_commands.append(command)
            hdir = ctx.directory / "host"
            hdir.mkdir(mode=0o700, exist_ok=True)
            finalized = ssh_target.read_json(
                ctx.outputs("finalize-fleet", deployment.primary()) / "host" / "fleet.json"
            )
            ssh_target.write_json(hdir / "fleet.json", finalized)
            binding = self._binding_for(deployment.env)
            self._write_profiles_and_samples(
                hdir, [e["iid"] for e in finalized["engines"]], binding
            )

        orig = deployment.routers.router_step
        deployment.routers.router_step = fake_router_step  # type: ignore[method-assign]
        orig_ssh = deployment.image_ssh
        deployment.image_ssh = lambda *_a, **_kw: self._make_image_shell()  # type: ignore[method-assign]
        try:
            deployment.measurement.profile(context)
        finally:
            deployment.routers.router_step = orig  # type: ignore[method-assign]
            deployment.image_ssh = orig_ssh  # type: ignore[method-assign]

    def _calibrate(self, deployment: ssh_target.Deployment, context: Any) -> None:
        def build_cal_doc(ctx: Any) -> tuple[dict[str, Any], dict[str, Any]]:
            profiled_fleet = ssh_target.read_json(ctx.outputs("profile") / "host" / "fleet.json")
            iids = [e["iid"] for e in profiled_fleet["engines"]]
            binding = self._binding_for(deployment.env)
            return profiled_fleet, {
                "schema": "narwhal.first-token-calibration",
                "schema_version": 1,
                "status": "complete",
                "captured_at_unix": 100.0,
                "model": "served-model",
                "contract_fingerprint": _contract(self._image_id(deployment.env)).fingerprint(),
                "engine_urls": {iid: f"http://192.0.2.10:{8000 + int(iid[1:])}" for iid in iids},
                "generations": dict.fromkeys(iids, binding),
                "process_starts": dict.fromkeys(iids, 10.0),
                "input_tokens": [256, 8192],
                "samples_per_group": 100,
                "candidate_deadline_s": self.candidate_deadline_s,
                "groups": [],
                "attempts": [],
            }

        def fake_step(
            ctx: Any,
            _host: Host,
            _role: str | None,
            _operation: str,
            command: str,
            *,
            returns: Mapping[str, str] | None = None,
            **_kw: Any,
        ) -> str:
            self.calibrate_commands.append(command)
            _, cal_doc = build_cal_doc(ctx)
            for local_name in returns or {}:
                ssh_target.write_json(ctx.directory / local_name, cal_doc)
            return ""

        def fake_router_step(
            ctx: Any,
            operation: str,
            command: str,
            upload: Mapping[str, Path] | None = None,
            host_id: str | None = None,
        ) -> None:
            _ = (operation, upload, host_id)
            self.calibrate_commands.append(command)
            hdir = ctx.directory / "host"
            hdir.mkdir(mode=0o700, exist_ok=True)
            profiled_fleet, cal_doc = build_cal_doc(ctx)
            ssh_target.write_json(hdir / "fleet.json", profiled_fleet)
            ssh_target.write_json(hdir / "first-token-calibration.json", cal_doc)

        orig = deployment.routers.router_step
        orig_dep_step = deployment.step
        orig_ssh = deployment.image_ssh
        orig_raw = deployment.ssh
        deployment.routers.router_step = fake_router_step  # type: ignore[method-assign]
        deployment.step = fake_step  # type: ignore[method-assign]
        deployment.image_ssh = lambda *_a, **_kw: self._make_image_shell()  # type: ignore[method-assign]
        deployment.ssh = lambda *_a, **_kw: SimpleNamespace(  # type: ignore[method-assign]
            run=lambda *_ra, **_rkw: ""
        )
        try:
            deployment.measurement.calibrate(context)
        finally:
            deployment.routers.router_step = orig  # type: ignore[method-assign]
            deployment.step = orig_dep_step  # type: ignore[method-assign]
            deployment.image_ssh = orig_ssh  # type: ignore[method-assign]
            deployment.ssh = orig_raw  # type: ignore[method-assign]

    def _fleet_limits(self, deployment: ssh_target.Deployment, context: Any) -> None:
        orig_ssh = deployment.ssh
        cluster = self

        class UploadSSH:
            def run(
                self, host: Host, stage: str, op: str, script: str, payload: Path | None = None
            ) -> str:
                _ = (stage, op)
                if payload is not None and "> " in script:
                    dest = shlex.split(script.rsplit("> ", 1)[1])[0]
                    cluster.remote_files[(host.id, dest)] = payload.read_bytes()
                return ""

        deployment.ssh = lambda *_a, **_kw: UploadSSH()  # type: ignore[method-assign]
        try:
            deployment.measurement.fleet_limits(context)
        finally:
            deployment.ssh = orig_ssh  # type: ignore[method-assign]

    def _preflight(self, deployment: ssh_target.Deployment, context: Any) -> None:
        def fake_router_step(
            ctx: Any,
            operation: str,
            command: str,
            upload: Mapping[str, Path] | None = None,
            host_id: str | None = None,
        ) -> None:
            _ = (operation, host_id)
            self.preflight_commands.append(command)
            self.preflight_uploads.append({k: p.read_bytes() for k, p in (upload or {}).items()})
            hdir = ctx.directory / "host"
            hdir.mkdir(mode=0o700, exist_ok=True)
            ssh_target.write_json(hdir / "preflight-evidence.json", {"ok": True})

        orig_step = deployment.routers.router_step
        orig_ssh = deployment.image_ssh
        deployment.routers.router_step = fake_router_step  # type: ignore[method-assign]
        deployment.image_ssh = lambda *_a, **_kw: self._make_image_shell()  # type: ignore[method-assign]
        try:
            deployment.routers.preflight(context)
        finally:
            deployment.routers.router_step = orig_step  # type: ignore[method-assign]
            deployment.image_ssh = orig_ssh  # type: ignore[method-assign]

    def _witness_start(self, deployment: ssh_target.Deployment, context: Any) -> Outcome:
        host = deployment.owner("witness")
        identity = {"host": host.id, "container_id": self._next_cid("witness"), "started_at": "tw"}
        return Outcome({"witness_identity": identity}, ({"name": "witness", **identity},))

    def _load_balancer(self, deployment: ssh_target.Deployment, context: Any) -> Outcome:
        host = deployment.owner("load-balancer")
        identity = {"host": host.id, "container_id": self._next_cid("lb"), "started_at": "tlb"}
        return Outcome(
            {"load_balancer_identity": identity}, ({"name": "load-balancer", **identity},)
        )

    def _monitoring(self, deployment: ssh_target.Deployment, _context: Any) -> Outcome:
        host = deployment.host(deployment.primary())
        identity = {"host": host.id, "containers": {"prometheus": "prom-1", "grafana": "graf-1"}}
        return Outcome({"monitoring_identity": identity})

    def _router_start(self, deployment: ssh_target.Deployment, context: Any) -> Outcome:
        cluster = self
        orig_sup = deployment.supervised.supervisor
        orig_start = deployment.supervised.supervise
        orig_image_ssh = deployment.image_ssh
        orig_ssh = deployment.ssh
        orig_remove_launched = deployment.teardown.remove_launched

        def make_units(ssh_client: Any, target_host: Host, *_rest: Any) -> Any:
            ssh_env = getattr(ssh_client, "env", deployment.env)

            class FakeUnits:
                def check(self, identity: Any) -> Any:
                    assert ssh_env.get(target_host.ssh_env), (
                        f"missing {target_host.ssh_env} for {target_host.id}"
                    )
                    current = cluster.router_containers.get(target_host.id)
                    if current and current["container_id"] == identity.container_id:
                        return SimpleNamespace(
                            state="running",
                            identity=SimpleNamespace(record=lambda: dict(current)),
                        )
                    return SimpleNamespace(state="missing", identity=None)

                def discard(self, name: str) -> bool:
                    assert ssh_env.get(target_host.ssh_env), (
                        f"missing {target_host.ssh_env} for {target_host.id}"
                    )
                    if name.startswith("sidecar-"):
                        role = f"engine-{name.removeprefix('sidecar-')}"
                        ident = cluster.sidecar_containers.get(role)
                        if ident and ident["host"] == target_host.id:
                            cluster.stopped_sidecars.append(role)
                            del cluster.sidecar_containers[role]
                            return True
                    if name == "router" and target_host.id in cluster.router_containers:
                        del cluster.router_containers[target_host.id]
                        return True
                    return False

                def halt(self, name: str) -> str | None:
                    if name == "router" and target_host.id in cluster.router_containers:
                        cid = str(cluster.router_containers[target_host.id]["container_id"])
                        del cluster.router_containers[target_host.id]
                        return cid
                    return None

                def remove(self, _name: str, _cid: str) -> None:
                    return None

                def stop(self, _identity: Any) -> bool:
                    return False

            return FakeUnits()

        def fake_supervise(
            ctx: Any,
            host: Host,
            name: str,
            argv: Sequence[str],
            *_rest: Any,
        ) -> Any:
            _ = argv
            cid = cluster._next_cid(name)
            rec = {
                "host": host.id,
                "kind": supervision.DockerContainer.kind,
                "container": f"narwhal-{ctx.run_id}-{name}",
                "container_id": cid,
                "image_id": HOST_IMAGE_ID,
                "started_at": f"tr-{cluster._seq}",
                "restarts": 0,
            }
            cluster.router_containers[host.id] = rec
            cluster.router_urls_by_host[host.id] = deployment.router_url(host.id)
            fleet_doc = ssh_target.read_json(ctx.outputs("fleet-limits") / "fleet.json")
            cluster.router_policy = str(
                (fleet_doc.get("recovery") or {}).get("engine_restart_policy") or "individual"
            )
            cluster.router_membership = [
                {"iid": e["iid"], "role": e.get("role", "decode")} for e in fleet_doc["engines"]
            ]
            cluster.router_engine_containers = {
                role: dict(ident) for role, ident in cluster.engine_containers.items()
            }
            return SimpleNamespace(record=lambda: {k: v for k, v in rec.items() if k != "host"})

        def make_raw_ssh(_ctx: Any, custom_env: Mapping[str, str] | None = None) -> Any:
            ssh_env = dict(custom_env if custom_env is not None else deployment.env)

            class FakeRawSSH:
                env = ssh_env

                def run(
                    self,
                    host: Host,
                    stage: str,
                    op: str,
                    script: str,
                    payload: Path | None = None,
                    **_kw: Any,
                ) -> str:
                    _ = (stage, op)
                    assert ssh_env.get(host.ssh_env), f"missing {host.ssh_env} for {host.id}"
                    if "host_http witness " in script:
                        return json.dumps(
                            {"holder": None, "expires_at": 0, "now": 100, "hold_s": 0}
                        )
                    if "cd && pwd" in script:
                        return "/home/deploy"
                    if "docker inspect --format '{{.State.Running}}'" in script:
                        for role, ident in list(cluster.engine_containers.items()):
                            if ident["container_id"] in script and ident["host"] == host.id:
                                cluster.stopped_engines.append(role)
                                del cluster.engine_containers[role]
                                return "running"
                        return "gone"
                    if payload is not None and "> " in script:
                        dest = shlex.split(script.rsplit("> ", 1)[1])[0]
                        if 'mv -f "$temporary" ' in script:
                            dest = shlex.split(script.rsplit('mv -f "$temporary" ', 1)[1])[0]
                        elif "&& mv -f --" in script:
                            dest = shlex.split(script.rsplit("&& mv -f --", 1)[1])[1]
                        cluster.remote_files[(host.id, dest)] = payload.read_bytes()
                    return ""

            return FakeRawSSH()

        deployment.supervised.supervisor = make_units  # type: ignore[method-assign]
        deployment.supervised.supervise = fake_supervise  # type: ignore[method-assign]
        deployment.image_ssh = lambda *_a, **_kw: self._make_image_shell()  # type: ignore[method-assign]
        deployment.ssh = make_raw_ssh  # type: ignore[method-assign]
        deployment.teardown.remove_launched = lambda *_a, **_kw: []  # type: ignore[method-assign]
        try:
            return deployment.routers.router_start(context)
        finally:
            deployment.supervised.supervisor = orig_sup  # type: ignore[method-assign]
            deployment.supervised.supervise = orig_start  # type: ignore[method-assign]
            deployment.image_ssh = orig_image_ssh  # type: ignore[method-assign]
            deployment.ssh = orig_ssh  # type: ignore[method-assign]
            deployment.teardown.remove_launched = orig_remove_launched  # type: ignore[method-assign]


def test_add_engine_starts_profiles_calibrates_and_joins_only_added_engine(
    env: dict[str, str], manifest: Manifest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    cluster = FakeSSHCluster(tmp_path, manifest)

    env3 = _node_env(env, 3)
    dep3 = ssh_target.Deployment(run_dir, env3, release=manifest, concurrency=1)
    cluster.bind(dep3, monkeypatch)
    dep3.runner().run(ssh_inputs.inputs(env3), until="monitoring")

    initial_engines = {
        r: dict(cluster.engine_containers[r]) for r in ("engine-1", "engine-2", "engine-3")
    }
    initial_sidecars = {
        r: dict(cluster.sidecar_containers[r]) for r in ("engine-1", "engine-2", "engine-3")
    }
    initial_router = dict(cluster.router_containers["node-1"])
    cluster.ran_stages.clear()
    cluster.profile_commands.clear()
    cluster.calibrate_commands.clear()
    cluster.fleet_requests.clear()

    env4 = _node_env(env, 4)
    dep4_plan = ssh_target.Deployment(run_dir, env4, dry=True, release=manifest, concurrency=1)
    cluster.bind(dep4_plan, monkeypatch)
    plan_inputs = ssh_inputs.inputs(env4)
    plan_result = dep4_plan.runner().plan(plan_inputs, until="monitoring")
    plan_map = {d.key: d.ran for d in plan_result.decisions}
    for kept_role in ("engine-1", "engine-2", "engine-3"):
        assert plan_map[f"engine-inspect[{kept_role}]"] is False
        assert plan_map[f"engine-start[{kept_role}]"] is False
        assert plan_map[f"sidecar-start[{kept_role}]"] is False
    assert plan_map["engine-start[engine-4]"] is True

    engine_summary = ssh_commands.planned_engines(
        run_dir, dep4_plan, plan_inputs, plan_result.decisions, "monitoring"
    )
    assert engine_summary == {
        "starts": ["n4"],
        "joins": ["n4"],
        "removes": [],
        "keeps": ["n1", "n2", "n3"],
    }

    dep4 = ssh_target.Deployment(run_dir, env4, release=manifest, concurrency=1)
    cluster.bind(dep4, monkeypatch)
    dep4.runner().run(ssh_inputs.inputs(env4), until="monitoring")

    for kept_role in ("engine-1", "engine-2", "engine-3"):
        assert f"engine-inspect[{kept_role}]" not in cluster.ran_stages
        assert f"engine-start[{kept_role}]" not in cluster.ran_stages
        assert f"sidecar-start[{kept_role}]" not in cluster.ran_stages
        assert cluster.engine_containers[kept_role] == initial_engines[kept_role]
        assert cluster.sidecar_containers[kept_role] == initial_sidecars[kept_role]
    assert "engine-start[engine-4]" in cluster.ran_stages
    assert cluster.router_containers["node-1"] == initial_router
    assert [r["verb"] for r in cluster.fleet_requests if r["verb"] in ("join", "remove")] == [
        "join"
    ]
    assert [r["verb"] for r in cluster.fleet_requests if r["verb"] == "drain"] == [
        "drain",
        "drain",
        "drain",
    ]
    assert cluster.fleet_requests[-1]["entry"]["iid"] == "n4"
    assert cluster.fleet_requests[-1]["entry"]["url"] == "http://192.0.2.10:8004"
    assert any("--copy-from" in cmd or "--only n4" in cmd for cmd in cluster.profile_commands)
    assert any("--calibration-base" in cmd for cmd in cluster.calibrate_commands)


def test_remove_engine_leaves_membership_stops_containers_and_keeps_peers(
    env: dict[str, str], manifest: Manifest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    cluster = FakeSSHCluster(tmp_path, manifest)

    env4 = _node_env(env, 4)
    dep4 = ssh_target.Deployment(run_dir, env4, release=manifest, concurrency=1)
    cluster.bind(dep4, monkeypatch)
    dep4.runner().run(ssh_inputs.inputs(env4), until="monitoring")

    initial_engines = {
        r: dict(cluster.engine_containers[r]) for r in ("engine-1", "engine-2", "engine-3")
    }
    initial_sidecars = {
        r: dict(cluster.sidecar_containers[r]) for r in ("engine-1", "engine-2", "engine-3")
    }
    initial_router = dict(cluster.router_containers["node-1"])
    cluster.ran_stages.clear()
    cluster.fleet_requests.clear()
    cluster.stopped_engines.clear()
    cluster.stopped_sidecars.clear()

    env3 = _node_env(env, 3)
    dep3_plan = ssh_target.Deployment(run_dir, env3, dry=True, release=manifest, concurrency=1)
    cluster.bind(dep3_plan, monkeypatch)
    plan_inputs = ssh_inputs.inputs(env3)
    plan_result = dep3_plan.runner().plan(plan_inputs, until="monitoring")
    engine_summary = ssh_commands.planned_engines(
        run_dir, dep3_plan, plan_inputs, plan_result.decisions, "monitoring"
    )
    assert engine_summary == {
        "starts": [],
        "joins": [],
        "removes": ["n4"],
        "keeps": ["n1", "n2", "n3"],
    }

    dep3 = ssh_target.Deployment(run_dir, env3, release=manifest, concurrency=1)
    cluster.bind(dep3, monkeypatch)
    dep3.runner().run(ssh_inputs.inputs(env3), until="monitoring")

    assert not [s for s in cluster.ran_stages if s.startswith(("engine-inspect[", "engine-start["))]
    for kept_role in ("engine-1", "engine-2", "engine-3"):
        assert cluster.engine_containers[kept_role] == initial_engines[kept_role]
        assert cluster.sidecar_containers[kept_role] == initial_sidecars[kept_role]
    assert cluster.router_containers["node-1"] == initial_router
    assert [r["verb"] for r in cluster.fleet_requests if r["verb"] != "status"] == ["remove"]
    assert cluster.fleet_requests[-1]["engines"] == ["n4"]
    assert cluster.fleet_requests[-1]["wait"] is True
    assert cluster.stopped_engines == ["engine-4"]
    assert cluster.stopped_sidecars == ["engine-4"]
    assert "engine-4" not in cluster.engine_containers
    recorded_stages = run_record.read(run_dir)["stages"]
    assert not [k for k in recorded_stages if k.endswith("[engine-4]")]


def test_add_engine_with_image_change_reruns_all_engines_and_router(
    env: dict[str, str], manifest: Manifest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    cluster = FakeSSHCluster(tmp_path, manifest)

    env3 = _node_env(env, 3)
    dep3 = ssh_target.Deployment(run_dir, env3, release=manifest, concurrency=1)
    cluster.bind(dep3, monkeypatch)
    dep3.runner().run(ssh_inputs.inputs(env3), until="monitoring")
    initial_router = dict(cluster.router_containers["node-1"])
    cluster.ran_stages.clear()
    cluster.fleet_requests.clear()

    env4_new_image = _node_env(env, 4, image=NEXT_IMAGE)
    dep4_plan = ssh_target.Deployment(
        run_dir, env4_new_image, dry=True, release=manifest, concurrency=1
    )
    cluster.bind(dep4_plan, monkeypatch)
    plan_inputs = ssh_inputs.inputs(env4_new_image)
    plan_result = dep4_plan.runner().plan(plan_inputs, until="monitoring")
    engine_summary = ssh_commands.planned_engines(
        run_dir, dep4_plan, plan_inputs, plan_result.decisions, "monitoring"
    )
    assert engine_summary == {
        "starts": ["n1", "n2", "n3", "n4"],
        "joins": [],
        "removes": [],
        "keeps": [],
    }

    dep4 = ssh_target.Deployment(run_dir, env4_new_image, release=manifest, concurrency=1)
    cluster.bind(dep4, monkeypatch)
    dep4.runner().run(ssh_inputs.inputs(env4_new_image), until="monitoring")

    for role in ("engine-1", "engine-2", "engine-3", "engine-4"):
        assert f"engine-start[{role}]" in cluster.ran_stages
    assert cluster.router_containers["node-1"] != initial_router
    assert cluster.fleet_requests == []


def test_add_engine_with_slo_change_restarts_router_and_keeps_existing_engines(
    env: dict[str, str], manifest: Manifest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    cluster = FakeSSHCluster(tmp_path, manifest)

    env3 = _node_env(env, 3)
    dep3 = ssh_target.Deployment(run_dir, env3, release=manifest, concurrency=1)
    cluster.bind(dep3, monkeypatch)
    dep3.runner().run(ssh_inputs.inputs(env3), until="monitoring")
    initial_engines = {
        r: dict(cluster.engine_containers[r]) for r in ("engine-1", "engine-2", "engine-3")
    }
    initial_router = dict(cluster.router_containers["node-1"])
    cluster.ran_stages.clear()
    cluster.fleet_requests.clear()

    env4_new_slo = _node_env(env, 4)
    env4_new_slo["NARWHAL_TTFT_S"] = "2.5"
    dep4_plan = ssh_target.Deployment(
        run_dir, env4_new_slo, dry=True, release=manifest, concurrency=1
    )
    cluster.bind(dep4_plan, monkeypatch)
    plan_inputs = ssh_inputs.inputs(env4_new_slo)
    plan_result = dep4_plan.runner().plan(plan_inputs, until="monitoring")
    engine_summary = ssh_commands.planned_engines(
        run_dir, dep4_plan, plan_inputs, plan_result.decisions, "monitoring"
    )
    assert engine_summary == {
        "starts": ["n4"],
        "joins": [],
        "removes": [],
        "keeps": ["n1", "n2", "n3"],
    }

    dep4 = ssh_target.Deployment(run_dir, env4_new_slo, release=manifest, concurrency=1)
    cluster.bind(dep4, monkeypatch)
    dep4.runner().run(ssh_inputs.inputs(env4_new_slo), until="monitoring")

    for kept_role in ("engine-1", "engine-2", "engine-3"):
        assert f"engine-start[{kept_role}]" not in cluster.ran_stages
        assert cluster.engine_containers[kept_role] == initial_engines[kept_role]
    assert "engine-start[engine-4]" in cluster.ran_stages
    assert "fleet-limits" in cluster.ran_stages
    assert "preflight[node-1]" in cluster.ran_stages
    assert cluster.router_containers["node-1"] != initial_router
    assert [r["verb"] for r in cluster.fleet_requests if r["verb"] in ("join", "remove")] == []


def test_refused_join_stops_run_names_failed_check_and_keeps_peers_serving(
    env: dict[str, str], manifest: Manifest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    cluster = FakeSSHCluster(tmp_path, manifest)

    env3 = _node_env(env, 3)
    dep3 = ssh_target.Deployment(run_dir, env3, release=manifest, concurrency=1)
    cluster.bind(dep3, monkeypatch)
    dep3.runner().run(ssh_inputs.inputs(env3), until="monitoring")

    initial_engines = {
        r: dict(cluster.engine_containers[r]) for r in ("engine-1", "engine-2", "engine-3")
    }
    initial_router = dict(cluster.router_containers["node-1"])
    cluster.refuse_join = {"n4": "kv_handoff: n1->n4 timed out"}

    env4 = _node_env(env, 4)
    dep4 = ssh_target.Deployment(run_dir, env4, release=manifest, concurrency=1)
    cluster.bind(dep4, monkeypatch)
    with pytest.raises(StageFailed) as failed:
        dep4.runner().run(ssh_inputs.inputs(env4), until="monitoring")

    assert failed.value.key == "router-start[node-1]"
    assert "kv_handoff: n1->n4 timed out" in failed.value.record["failure"]["message"]
    for kept_role in ("engine-1", "engine-2", "engine-3"):
        assert cluster.engine_containers[kept_role] == initial_engines[kept_role]
    assert cluster.router_containers["node-1"] == initial_router


def test_deploy_plan_reports_started_joined_removed_and_kept_engines(
    fleet_file: Path,
    manifest: Manifest,
    deploy: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from narwhal.deployment.spec import fleet_spec

    run_dir = fleet_file.parent / ".narwhal/runs/first-fleet"
    run_dir.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    cluster = FakeSSHCluster(fleet_file.parent, manifest)

    nodes3_yaml = (
        "    gpusPerEngine: 1\n"
        "    nodes:\n"
        "      - node: node-1\n"
        "      - node: node-1\n"
        "      - node: node-1\n"
    )
    text = fleet_file.read_text()
    text = text.replace("      - name: node-2\n        destination: deploy@host-b\n", "")
    text = text.replace("  engines:\n", "  engines:\n" + nodes3_yaml, 1)
    fleet_file.write_text(text)

    manifest_path = fleet_file.parent / "manifest.json"
    loaded3 = fleet_spec.load(
        fleet_file,
        target="ssh",
        manifest=True,
        release_file=manifest_path,
        signed=False,
    )
    dep3 = ssh_target.Deployment(run_dir, loaded3.env, release=loaded3.release, concurrency=1)
    cluster.bind(dep3, monkeypatch)
    dep3.runner().run(ssh_inputs.inputs(loaded3.env), until="monitoring")

    fleet_file.write_text(
        fleet_file.read_text().replace(
            "      - node: node-1\n",
            "      - node: node-1\n      - node: node-1\n",
            1,
        )
    )

    monkeypatch.setattr(
        ssh_commands,
        "_host_checks",
        lambda *_a, **_kw: ssh_commands._Checked(
            {}, ssh_commands.Estimated({"verdict": "derived"}, [])
        ),
    )

    orig_deployment = ssh_commands._deployment

    def fake_deployment(args: Any, loaded_env: dict[str, str], *, dry: bool = False) -> Any:
        dep = orig_deployment(args, loaded_env, dry=dry)
        cluster.bind(dep, monkeypatch)
        return dep

    monkeypatch.setattr(ssh_commands, "_deployment", fake_deployment)

    status, result = deploy(
        "plan",
        "--fleet",
        str(fleet_file),
        "--release-manifest",
        "manifest.json",
        "--skip-signature-check",
    )

    assert (status, result["status"]) == (0, "success")
    assert result["data"]["engines"] == {
        "starts": ["n4"],
        "joins": ["n4"],
        "removes": [],
        "keeps": ["n1", "n2", "n3"],
    }
    assert any(
        "Engines:" in note
        and "starts n4" in note
        and "joins n4" in note
        and "keeps n1, n2, n3" in note
        for note in result["data"]["notes"]
    )


def test_expose_colocated_gpus_stabilizes_launch_digest_with_host_gpu_ids() -> None:
    from narwhal.deployment.provision.engine_launch import expose_colocated_gpus, selected_launch

    def build_launches(count: int) -> dict[str, dict[str, Any]]:
        doc = {
            "schema": "narwhal.engine-launch",
            "schema_version": 1,
            "engines": {
                f"engine-{n}": {
                    "accelerator": "NVIDIA B200",
                    "gpu_ids": [str(n - 1)],
                    "host_gpu_ids": ["0", "1", "2", "3"],
                    "tensor_parallel_size": 1,
                    "gpu_visibility_env": "CUDA_VISIBLE_DEVICES",
                    "accelerator_devices": ["/dev/nvidiactl", f"/dev/nvidia{n - 1}"],
                    "network_mode": "host",
                    "transfer": {"transport": "ucx_tcp", "net_devices": "eth0", "devices": []},
                    "sources": {"allocation": "a", "devices": "d", "transfer": "t"},
                    "runtime": {
                        "backend": "vllm",
                        "model_dtype": "bfloat16",
                        "kv_cache_dtype": "auto",
                        "block_size": 16,
                        "expected_packages": {"vllm": "0.11.0", "nixl": "0.6.0"},
                        "extra_args": [],
                    },
                }
                for n in range(1, count + 1)
            },
        }
        roles = [f"engine-{n}" for n in range(1, count + 1)]
        launches = {role: selected_launch(doc, role, {}) for role in roles}
        expose_colocated_gpus(launches, [roles])
        return launches

    launches3 = build_launches(3)
    launches4 = build_launches(4)
    for kept in ("engine-1", "engine-2", "engine-3"):
        assert launches3[kept] == launches4[kept]
        assert launches3[kept]["environment"]["CUDA_VISIBLE_DEVICES"].split(",")[0] == str(
            int(kept.split("-")[1]) - 1
        )
        assert set(launches3[kept]["environment"]["CUDA_VISIBLE_DEVICES"].split(",")) == {
            "0",
            "1",
            "2",
            "3",
        }


def test_calibrate_incremental_drains_and_readmits_one_peer_at_a_time(
    env: dict[str, str], manifest: Manifest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    cluster = FakeSSHCluster(tmp_path, manifest)
    env3 = _node_env(env, 3)
    dep3 = ssh_target.Deployment(run_dir, env3, release=manifest, concurrency=1)
    cluster.bind(dep3, monkeypatch)
    dep3.runner().run(ssh_inputs.inputs(env3), until="monitoring")

    cal_fleet_calls: list[dict[str, Any]] = []
    cal_commands: list[str] = []

    class LiveCalImageShell:
        def run(self, _host: Host, _stage: str, _op: str, script: str) -> str:
            if "host_http controls " in script:
                return "true"
            if "host_http fleet " in script:
                parts = shlex.split(script)
                req = json.loads(parts[parts.index("--request") + 1])
                cal_fleet_calls.append(req)
                verb = req["verb"]
                if verb == "status":
                    res = {
                        "action": "status",
                        "outcome": "ok",
                        "router": "http://192.0.2.10:8000",
                        "membership": {
                            "generation": 1,
                            "engines": [
                                {"engine": "n1", "role": "prefill", "state": "active"},
                                {"engine": "n2", "role": "decode", "state": "active"},
                                {"engine": "n3", "role": "decode", "state": "active"},
                            ],
                        },
                    }
                else:
                    res = {"action": verb, "outcome": "ok", "error": None}
                return _encode_files({"result.json": json.dumps(res).encode()})
            raise AssertionError(f"unexpected script: {script}")

    def live_calibrate(deployment: ssh_target.Deployment, context: Any) -> None:
        def build_cal_doc(ctx: Any) -> tuple[dict[str, Any], dict[str, Any]]:
            profiled_fleet = ssh_target.read_json(ctx.outputs("profile") / "host" / "fleet.json")
            iids = [e["iid"] for e in profiled_fleet["engines"]]
            binding = cluster._binding_for(deployment.env)
            return profiled_fleet, {
                "schema": "narwhal.first-token-calibration",
                "schema_version": 1,
                "status": "complete",
                "captured_at_unix": 100.0,
                "model": "served-model",
                "contract_fingerprint": _contract(cluster._image_id(deployment.env)).fingerprint(),
                "engine_urls": {iid: f"http://192.0.2.10:{8000 + int(iid[1:])}" for iid in iids},
                "generations": dict.fromkeys(iids, binding),
                "process_starts": dict.fromkeys(iids, 10.0),
                "input_tokens": [256, 8192],
                "samples_per_group": 100,
                "candidate_deadline_s": cluster.candidate_deadline_s,
                "groups": [],
                "attempts": [],
            }

        def fake_step(
            ctx: Any,
            _host: Host,
            _role: str | None,
            _operation: str,
            command: str,
            *,
            returns: Mapping[str, str] | None = None,
            **_kw: Any,
        ) -> str:
            cal_commands.append(command)
            _, cal_doc = build_cal_doc(ctx)
            for local_name in returns or {}:
                ssh_target.write_json(ctx.directory / local_name, cal_doc)
            return ""

        def fake_router_step(
            ctx: Any,
            _operation: str,
            command: str,
            upload: Mapping[str, Path] | None = None,
            host_id: str | None = None,
        ) -> None:
            _ = (upload, host_id)
            cal_commands.append(command)
            hdir = ctx.directory / "host"
            hdir.mkdir(mode=0o700, exist_ok=True)
            profiled_fleet, cal_doc = build_cal_doc(ctx)
            ssh_target.write_json(hdir / "fleet.json", profiled_fleet)
            ssh_target.write_json(hdir / "first-token-calibration.json", cal_doc)

        orig_step = deployment.routers.router_step
        orig_dep_step = deployment.step
        orig_image_ssh = deployment.image_ssh
        orig_raw_ssh = deployment.ssh
        deployment.routers.router_step = fake_router_step  # type: ignore[method-assign]
        deployment.step = fake_step  # type: ignore[method-assign]
        deployment.image_ssh = lambda *_a, **_kw: LiveCalImageShell()  # type: ignore[method-assign]
        deployment.ssh = lambda *_a, **_kw: SimpleNamespace(  # type: ignore[method-assign]
            run=lambda *_ra, **_rkw: ""
        )
        try:
            deployment.measurement.calibrate(context)
        finally:
            deployment.routers.router_step = orig_step  # type: ignore[method-assign]
            deployment.step = orig_dep_step  # type: ignore[method-assign]
            deployment.image_ssh = orig_image_ssh  # type: ignore[method-assign]
            deployment.ssh = orig_raw_ssh  # type: ignore[method-assign]

    monkeypatch.setattr(cluster, "_calibrate", live_calibrate)
    env4 = _node_env(env, 4)
    dep4 = ssh_target.Deployment(run_dir, env4, release=manifest, concurrency=1)
    cluster.bind(dep4, monkeypatch)
    dep4.runner().run(ssh_inputs.inputs(env4), until="calibrate")

    verbs = [
        (r["verb"], r.get("engines"), r.get("restart"))
        for r in cal_fleet_calls
        if r["verb"] != "status"
    ]
    assert verbs == [
        ("drain", ["n2"], False),
        ("readmit", ["n2"], None),
        ("drain", ["n3"], False),
        ("readmit", ["n3"], None),
        ("drain", ["n1"], False),
        ("readmit", ["n1"], None),
    ]
    assert len(cal_commands) == 3
    assert "--pairs-with n2" in cal_commands[0]
    assert "--pairs-with n3" in cal_commands[1]
    assert "--pairs-with" not in cal_commands[2]


def test_can_adopt_fleet_change_gates_slo_policy_shared_device_and_deadline() -> None:
    from narwhal.deployment.ssh.target.membership import can_adopt_fleet_change

    base = {
        "schema": "narwhal.fleet",
        "schema_version": 2,
        "model": "served-model",
        "engines": [
            {
                "iid": "n1",
                "url": "http://h:8001",
                "attestation_url": "http://h:9001/v1/attestation",
                "role": "prefill",
            },
            {
                "iid": "n2",
                "url": "http://h:8002",
                "attestation_url": "http://h:9002/v1/attestation",
                "role": "decode",
            },
            {
                "iid": "n3",
                "url": "http://h:8003",
                "attestation_url": "http://h:9003/v1/attestation",
                "role": "decode",
            },
        ],
        "slo": {"ttft_s": 5.0, "tpot_s": 0.1},
        "profiles": {"path": "old/profiles.json"},
        "engine": {
            "first_token_timeout_s": 2.5,
            "first_token_calibration_path": "old/cal.json",
        },
        "recovery": {"engine_restart_policy": "individual", "state_path": "old/state.json"},
    }
    added = json.loads(json.dumps(base))
    added["engines"].append(
        {
            "iid": "n4",
            "url": "http://h:8004",
            "attestation_url": "http://h:9004/v1/attestation",
            "role": "decode",
        }
    )
    added["profiles"]["path"] = "new/profiles.json"
    added["engine"]["first_token_timeout_s"] = 2.6
    added["engine"]["first_token_calibration_path"] = "new/cal.json"
    added["recovery"]["state_path"] = "new/state.json"

    assert can_adopt_fleet_change(base, added, margin_unchanged=True, new_candidate=1.8) is True
    assert can_adopt_fleet_change(base, added, margin_unchanged=True, new_candidate=2.6) is False
    assert can_adopt_fleet_change(base, added, margin_unchanged=False, new_candidate=1.8) is False

    slo_changed = json.loads(json.dumps(added))
    slo_changed["slo"]["ttft_s"] = 3.0
    assert (
        can_adopt_fleet_change(base, slo_changed, margin_unchanged=True, new_candidate=1.8) is False
    )

    wave = json.loads(json.dumps(added))
    wave["recovery"]["engine_restart_policy"] = "whole_wave"
    assert can_adopt_fleet_change(base, wave, margin_unchanged=True, new_candidate=1.8) is False


def test_remove_engine_on_departed_host_stops_containers_and_forgets_records(
    env: dict[str, str], manifest: Manifest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    cluster = FakeSSHCluster(tmp_path, manifest)

    env4 = _node_env(env, 4, multi_host=True)
    dep4 = ssh_target.Deployment(run_dir, env4, release=manifest, concurrency=1)
    cluster.bind(dep4, monkeypatch)
    dep4.runner().run(ssh_inputs.inputs(env4), until="monitoring")
    initial_router = dict(cluster.router_containers["node-1"])
    cluster.stopped_engines.clear()
    cluster.stopped_sidecars.clear()
    cluster.fleet_requests.clear()

    env3 = _node_env(env, 3, multi_host=True)
    assert "NARWHAL_NODE_4_SSH" not in env3
    assert "deploy@host-d" not in env3["NARWHAL_SSH_HOST_NAMES"]

    dep3 = ssh_target.Deployment(run_dir, env3, release=manifest, concurrency=1)
    cluster.bind(dep3, monkeypatch)
    dep3.runner().run(ssh_inputs.inputs(env3), until="monitoring")

    assert cluster.router_containers["node-1"] == initial_router
    assert [r["verb"] for r in cluster.fleet_requests if r["verb"] != "status"] == ["remove"]
    assert cluster.stopped_engines == ["engine-4"]
    assert cluster.stopped_sidecars == ["engine-4"]
    assert "engine-4" not in cluster.engine_containers
    assert "engine-4" not in cluster.sidecar_containers
    recorded_stages = run_record.read(run_dir)["stages"]
    assert not [k for k in recorded_stages if k.endswith("[engine-4]")]
    assert ssh_target.stranded(run_dir, env3) == []

    dep3_plan = ssh_target.Deployment(run_dir, env3, dry=True, release=manifest, concurrency=1)
    cluster.bind(dep3_plan, monkeypatch)
    next_inputs = ssh_inputs.inputs(env3)
    next_plan = dep3_plan.runner().plan(next_inputs, until="monitoring")
    assert ssh_commands.planned_engines(
        run_dir, dep3_plan, next_inputs, next_plan.decisions, "monitoring"
    ) == {"starts": [], "joins": [], "removes": [], "keeps": ["n1", "n2", "n3"]}


def test_add_engine_with_deadline_margin_change_restarts_router(
    env: dict[str, str], manifest: Manifest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    cluster = FakeSSHCluster(tmp_path, manifest)

    env3 = _node_env(env, 3)
    env3["NARWHAL_FIRST_TOKEN_MARGIN_S"] = "0.5"
    dep3 = ssh_target.Deployment(run_dir, env3, release=manifest, concurrency=1)
    cluster.bind(dep3, monkeypatch)
    dep3.runner().run(ssh_inputs.inputs(env3), until="monitoring")
    initial_router = dict(cluster.router_containers["node-1"])
    cluster.fleet_requests.clear()

    env4 = _node_env(env, 4)
    env4["NARWHAL_FIRST_TOKEN_MARGIN_S"] = "0.2"
    dep4_plan = ssh_target.Deployment(run_dir, env4, dry=True, release=manifest, concurrency=1)
    cluster.bind(dep4_plan, monkeypatch)
    plan_inputs = ssh_inputs.inputs(env4)
    plan_result = dep4_plan.runner().plan(plan_inputs, until="monitoring")
    assert ssh_commands.planned_engines(
        run_dir, dep4_plan, plan_inputs, plan_result.decisions, "monitoring"
    ) == {"starts": ["n4"], "joins": [], "removes": [], "keeps": ["n1", "n2", "n3"]}

    dep4 = ssh_target.Deployment(run_dir, env4, release=manifest, concurrency=1)
    cluster.bind(dep4, monkeypatch)
    dep4.runner().run(ssh_inputs.inputs(env4), until="monitoring")

    assert cluster.router_containers["node-1"] != initial_router
    assert [r["verb"] for r in cluster.fleet_requests if r["verb"] == "join"] == []


def test_sequential_live_membership_changes_preserve_adopted_state_and_rollback(
    env: dict[str, str], manifest: Manifest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    cluster = FakeSSHCluster(tmp_path, manifest)

    env2 = _node_env(env, 2)
    dep2 = ssh_target.Deployment(run_dir, env2, release=manifest, concurrency=1)
    cluster.bind(dep2, monkeypatch)
    dep2.runner().run(ssh_inputs.inputs(env2), until="monitoring")
    initial_router = dict(cluster.router_containers["node-1"])

    env3 = _node_env(env, 3)
    dep3 = ssh_target.Deployment(run_dir, env3, release=manifest, concurrency=1)
    cluster.bind(dep3, monkeypatch)
    dep3.runner().run(ssh_inputs.inputs(env3), until="monitoring")
    assert cluster.router_containers["node-1"] == initial_router

    env4 = _node_env(env, 4)
    dep4 = ssh_target.Deployment(run_dir, env4, release=manifest, concurrency=1)
    cluster.bind(dep4, monkeypatch)
    dep4.runner().run(ssh_inputs.inputs(env4), until="monitoring")
    assert cluster.router_containers["node-1"] == initial_router

    cluster.refuse_join = {"n5": "kv_handoff: n1->n5 timed out"}
    env5 = _node_env(env, 5)
    dep5 = ssh_target.Deployment(run_dir, env5, release=manifest, concurrency=1)
    cluster.bind(dep5, monkeypatch)
    with pytest.raises(StageFailed):
        dep5.runner().run(ssh_inputs.inputs(env5), until="monitoring")
    cluster.refuse_join = None

    remote_profiles = [
        json.loads(content.decode())
        for (host_id, dest), content in cluster.remote_files.items()
        if host_id == "node-1" and dest.endswith("/stages/fleet-limits/attempt-1/profiles.json")
    ]
    assert len(remote_profiles) == 1
    assert [p["iid"] for p in remote_profiles[0]["profiles"]] == ["n1", "n2", "n3", "n4"]

    env_n1_n3 = dict(env3)
    del env_n1_n3["NARWHAL_NODE_2_SSH"]
    dep_n1_n3 = ssh_target.Deployment(run_dir, env_n1_n3, release=manifest, concurrency=1)
    cluster.bind(dep_n1_n3, monkeypatch)
    cluster.fleet_requests.clear()
    dep_n1_n3.runner().run(ssh_inputs.inputs(env_n1_n3), until="monitoring")
    assert cluster.router_containers["node-1"] == initial_router
    assert [r["verb"] for r in cluster.fleet_requests if r["verb"] != "status"] == [
        "remove",
        "remove",
    ]

    env_n3_port_changed = dict(env_n1_n3)
    env_n3_port_changed["NARWHAL_NODE_3_ENGINE_PORT"] = "8099"
    dep_changed = ssh_target.Deployment(
        run_dir, env_n3_port_changed, release=manifest, concurrency=1
    )
    cluster.bind(dep_changed, monkeypatch)
    dep_changed.runner().run(ssh_inputs.inputs(env_n3_port_changed), until="monitoring")
    assert cluster.router_containers["node-1"] != initial_router


def test_add_engine_under_whole_wave_skips_single_engine_drain_and_restarts_router(
    env: dict[str, str], manifest: Manifest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from narwhal.deployment.spec import router_settings

    run_dir = tmp_path / "run"
    cluster = FakeSSHCluster(tmp_path, manifest)

    env3 = _node_env(env, 3)
    env3[router_settings.ENV] = json.dumps({"recovery": {"engine_restart_policy": "whole_wave"}})
    dep3 = ssh_target.Deployment(run_dir, env3, release=manifest, concurrency=1)
    cluster.bind(dep3, monkeypatch)
    dep3.runner().run(ssh_inputs.inputs(env3), until="monitoring")
    initial_router = dict(cluster.router_containers["node-1"])
    cluster.fleet_requests.clear()

    env4 = _node_env(env, 4)
    env4[router_settings.ENV] = json.dumps({"recovery": {"engine_restart_policy": "whole_wave"}})
    dep4 = ssh_target.Deployment(run_dir, env4, release=manifest, concurrency=1)
    cluster.bind(dep4, monkeypatch)
    dep4.runner().run(ssh_inputs.inputs(env4), until="monitoring")

    assert cluster.router_containers["node-1"] != initial_router
    assert [r["verb"] for r in cluster.fleet_requests if r["verb"] in ("drain", "join")] == []


def test_profile_incremental_tries_all_donors_and_drains_peer_for_concurrent_kv_backend(
    env: dict[str, str], manifest: Manifest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    cluster = FakeSSHCluster(tmp_path, manifest)

    env3 = _node_env(env, 3)
    env3["NARWHAL_ENGINE_BACKEND"] = "sglang"
    dep3 = ssh_target.Deployment(run_dir, env3, release=manifest, concurrency=1)
    cluster.bind(dep3, monkeypatch)
    dep3.runner().run(ssh_inputs.inputs(env3), until="monitoring")

    profile_steps: list[tuple[str, dict[str, bytes]]] = []

    def custom_profile(deployment: ssh_target.Deployment, context: Any) -> None:
        def fake_router_step(
            ctx: Any,
            _operation: str,
            command: str,
            upload: Mapping[str, Path] | None = None,
            host_id: str | None = None,
        ) -> None:
            _ = host_id
            uploaded = {k: p.read_bytes() for k, p in (upload or {}).items()}
            profile_steps.append((command, uploaded))
            hdir = ctx.directory / "host"
            hdir.mkdir(mode=0o700, exist_ok=True)
            if "--router-url" in command:
                finalized = ssh_target.read_json(
                    ctx.outputs("finalize-fleet", deployment.primary()) / "host" / "fleet.json"
                )
                ssh_target.write_json(hdir / "fleet.json", finalized)
                cluster._write_profiles_and_samples(
                    hdir,
                    [e["iid"] for e in finalized["engines"]],
                    cluster._binding_for(deployment.env),
                )

        orig = deployment.routers.router_step
        orig_ssh = deployment.image_ssh
        deployment.routers.router_step = fake_router_step  # type: ignore[method-assign]
        deployment.image_ssh = lambda *_a, **_kw: cluster._make_image_shell()  # type: ignore[method-assign]
        try:
            deployment.measurement.profile(context)
        finally:
            deployment.routers.router_step = orig  # type: ignore[method-assign]
            deployment.image_ssh = orig_ssh  # type: ignore[method-assign]

    monkeypatch.setattr(cluster, "_profile", custom_profile)
    cluster.fleet_requests.clear()

    env4 = _node_env(env, 4)
    env4["NARWHAL_ENGINE_BACKEND"] = "sglang"
    dep4 = ssh_target.Deployment(run_dir, env4, release=manifest, concurrency=1)
    cluster.bind(dep4, monkeypatch)
    dep4.runner().run(ssh_inputs.inputs(env4), until="profile")

    joined_cmds = "\n".join(cmd for cmd, _ in profile_steps)
    assert "--copy-from n1" in joined_cmds
    assert "--copy-from n2" in joined_cmds
    assert "--copy-from n3" in joined_cmds
    verbs = [(r["verb"], r.get("engines")) for r in cluster.fleet_requests if r["verb"] != "status"]
    assert verbs == [("drain", ["n2"]), ("readmit", ["n2"])]
    sweep_uploads = [u for cmd, u in profile_steps if "--router-url" in cmd and "--only n4" in cmd]
    assert sweep_uploads
    paired_doc = next(
        json.loads(raw.decode())
        for name, raw in sweep_uploads[0].items()
        if name.startswith("paired-fleet-")
    )
    iids_order = [e["iid"] for e in paired_doc["engines"]]
    n4_idx = iids_order.index("n4")
    assert iids_order[(n4_idx + 1) % len(iids_order)] == "n2"


@pytest.mark.parametrize("mode", ["retry", "revert"])
def test_retry_and_revert_after_refused_join_keep_serving_router_alive(
    env: dict[str, str],
    manifest: Manifest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    run_dir = tmp_path / "run"
    cluster = FakeSSHCluster(tmp_path, manifest)

    env3 = _node_env(env, 3)
    dep3 = ssh_target.Deployment(run_dir, env3, release=manifest, concurrency=1)
    cluster.bind(dep3, monkeypatch)
    dep3.runner().run(ssh_inputs.inputs(env3), until="monitoring")
    initial_router = dict(cluster.router_containers["node-1"])

    cluster.refuse_join = {"n4": "kv_handoff: n1->n4 timed out"}
    env4 = _node_env(env, 4)
    dep4_fail = ssh_target.Deployment(run_dir, env4, release=manifest, concurrency=1)
    cluster.bind(dep4_fail, monkeypatch)
    with pytest.raises(StageFailed):
        dep4_fail.runner().run(ssh_inputs.inputs(env4), until="monitoring")
    assert cluster.router_containers["node-1"] == initial_router

    cluster.refuse_join = None
    cluster.fleet_requests.clear()
    next_env = env4 if mode == "retry" else env3
    dep_plan = ssh_target.Deployment(run_dir, next_env, dry=True, release=manifest, concurrency=1)
    cluster.bind(dep_plan, monkeypatch)
    plan_inputs = ssh_inputs.inputs(next_env)
    plan_res = dep_plan.runner().plan(plan_inputs, until="monitoring")
    summary = ssh_commands.planned_engines(
        run_dir, dep_plan, plan_inputs, plan_res.decisions, "monitoring"
    )
    if mode == "retry":
        assert summary == {
            "starts": [],
            "joins": [],
            "removes": [],
            "keeps": ["n1", "n2", "n3", "n4"],
        } or summary["joins"] == ["n4"]

    dep_next = ssh_target.Deployment(run_dir, next_env, release=manifest, concurrency=1)
    cluster.bind(dep_next, monkeypatch)
    dep_next.runner().run(ssh_inputs.inputs(next_env), until="monitoring")

    assert cluster.router_containers["node-1"] == initial_router
    if mode == "retry":
        assert [r["verb"] for r in cluster.fleet_requests if r["verb"] != "status"] == ["join"]
    else:
        assert "engine-4" not in cluster.engine_containers


def test_paired_routers_adopt_membership_via_standby_lease_holder_and_sync_both_hosts(
    paired_env: dict[str, str], manifest: Manifest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    cluster = FakeSSHCluster(tmp_path, manifest)

    env3 = _node_env(paired_env, 3, multi_host=True)
    env3["NARWHAL_STANDBY_ROUTER_SSH"] = "deploy@host-b"
    env3["NARWHAL_STANDBY_ROUTER_URL"] = "http://192.0.2.11:8000"
    dep3 = ssh_target.Deployment(run_dir, env3, release=manifest, concurrency=1)
    cluster.bind(dep3, monkeypatch)
    dep3.runner().run(ssh_inputs.inputs(env3), until="monitoring")

    primary_router = dict(cluster.router_containers["node-1"])
    standby_router = dict(cluster.router_containers["node-2"])
    cluster.controlling_router_host = "node-2"
    cluster.fleet_requests.clear()

    env4 = _node_env(paired_env, 4, multi_host=True)
    env4["NARWHAL_STANDBY_ROUTER_SSH"] = "deploy@host-b"
    env4["NARWHAL_STANDBY_ROUTER_URL"] = "http://192.0.2.11:8000"
    dep4 = ssh_target.Deployment(run_dir, env4, release=manifest, concurrency=1)
    cluster.bind(dep4, monkeypatch)
    dep4.runner().run(ssh_inputs.inputs(env4), until="monitoring")

    assert cluster.router_containers["node-1"] == primary_router
    assert cluster.router_containers["node-2"] == standby_router
    assert [r["verb"] for r in cluster.fleet_requests if r["verb"] in ("join", "remove")] == [
        "join"
    ]
    assert [r["verb"] for r in cluster.fleet_requests if r["verb"] == "drain"] == [
        "drain",
        "drain",
        "drain",
    ]
    for router_host_id in ("node-1", "node-2"):
        adopted_fleets = [
            json.loads(raw.decode())
            for (h_id, dest), raw in cluster.remote_files.items()
            if h_id == router_host_id and dest.endswith("/fleet.json")
        ]
        assert adopted_fleets
        assert any(
            [e["iid"] for e in doc["engines"]] == ["n1", "n2", "n3", "n4"] for doc in adopted_fleets
        )


def _derived_slo_env(base_env: Mapping[str, str], count: int) -> dict[str, str]:
    values = _node_env(base_env, count)
    values.pop("NARWHAL_TTFT_S", None)
    values.pop("NARWHAL_TPOT_S", None)
    return values


def test_derived_slo_adopts_live_when_candidate_shifts_and_restarts_when_slo_violated(
    env: dict[str, str], manifest: Manifest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    cluster = FakeSSHCluster(tmp_path, manifest)

    cluster.candidate_deadline_s = 0.6465
    env3 = _derived_slo_env(env, 3)
    dep3 = ssh_target.Deployment(run_dir, env3, release=manifest, concurrency=1)
    cluster.bind(dep3, monkeypatch)
    dep3.runner().run(ssh_inputs.inputs(env3), until="monitoring")
    initial_router = dict(cluster.router_containers["node-1"])
    run1_limits = ssh_target.read_json(run_dir / "stages/fleet-limits/attempt-1/fleet.json")
    assert run1_limits["slo"]["origin"] == "derived"
    run1_ttft = run1_limits["slo"]["ttft_s"]
    run1_timeout = run1_limits["engine"]["first_token_timeout_s"]

    cluster.candidate_deadline_s = 0.6201
    cluster.fleet_requests.clear()
    cluster.preflight_uploads.clear()
    env4 = _derived_slo_env(env, 4)
    dep4 = ssh_target.Deployment(run_dir, env4, release=manifest, concurrency=1)
    cluster.bind(dep4, monkeypatch)
    dep4.runner().run(ssh_inputs.inputs(env4), until="monitoring")

    run2_limits = ssh_target.read_json(run_dir / "stages/fleet-limits/attempt-2/fleet.json")
    assert run2_limits["slo"]["origin"] == "derived"
    assert run2_limits["slo"]["ttft_s"] != run1_ttft
    assert cluster.router_containers["node-1"] == initial_router
    assert [r["verb"] for r in cluster.fleet_requests if r["verb"] in ("join", "remove")] == [
        "join"
    ]
    assert cluster.preflight_uploads[-1]
    staged_preflight = json.loads(
        cluster.preflight_uploads[-1]["adopted-preflight-fleet.json"].decode()
    )
    assert staged_preflight["slo"] == run1_limits["slo"]
    assert staged_preflight["engine"]["first_token_timeout_s"] == run1_timeout
    assert [e["iid"] for e in staged_preflight["engines"]] == ["n1", "n2", "n3", "n4"]

    cluster.candidate_deadline_s = 0.635
    cluster.fleet_requests.clear()
    dep3_back = ssh_target.Deployment(run_dir, env3, release=manifest, concurrency=1)
    cluster.bind(dep3_back, monkeypatch)
    dep3_back.runner().run(ssh_inputs.inputs(env3), until="monitoring")
    assert cluster.router_containers["node-1"] == initial_router
    assert [r["verb"] for r in cluster.fleet_requests if r["verb"] in ("join", "remove")] == [
        "remove"
    ]

    cluster.profile_overrides["n4"] = {"tpot_intercept": 0.5}
    cluster.candidate_deadline_s = 0.6201
    dep4_slow = ssh_target.Deployment(run_dir, env4, release=manifest, concurrency=1)
    cluster.bind(dep4_slow, monkeypatch)
    dep4_slow.runner().run(ssh_inputs.inputs(env4), until="monitoring")
    restarted_router = dict(cluster.router_containers["node-1"])
    assert restarted_router != initial_router

    cluster.profile_overrides.clear()
    env5_explicit_slo = _node_env(env, 5)
    dep5_explicit = ssh_target.Deployment(
        run_dir, env5_explicit_slo, release=manifest, concurrency=1
    )
    cluster.bind(dep5_explicit, monkeypatch)
    dep5_explicit.runner().run(ssh_inputs.inputs(env5_explicit_slo), until="monitoring")
    assert cluster.router_containers["node-1"] != restarted_router


@pytest.mark.parametrize("backend", ["vllm", "sglang"])
def test_profile_incremental_copy_from_warms_copied_added_engine(
    env: dict[str, str],
    manifest: Manifest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    run_dir = tmp_path / "run"
    cluster = FakeSSHCluster(tmp_path, manifest)

    env3 = _node_env(env, 3)
    env3["NARWHAL_ENGINE_BACKEND"] = backend
    dep3 = ssh_target.Deployment(run_dir, env3, release=manifest, concurrency=1)
    cluster.bind(dep3, monkeypatch)
    dep3.runner().run(ssh_inputs.inputs(env3), until="monitoring")
    cluster.profile_commands.clear()

    env4 = _node_env(env, 4)
    env4["NARWHAL_ENGINE_BACKEND"] = backend
    dep4 = ssh_target.Deployment(run_dir, env4, release=manifest, concurrency=1)
    cluster.bind(dep4, monkeypatch)
    dep4.runner().run(ssh_inputs.inputs(env4), until="profile")

    assert len(cluster.profile_commands) == 1
    cmd = cluster.profile_commands[0]
    assert "--copy-from n1" in cmd
    assert "_warm()" in cmd
    assert " n4" in cmd or "'n4'" in cmd
    for kept in ("n1", "n2", "n3"):
        warm_tail = cmd.split("_warm()", 1)[1]
        assert f" {kept}" not in warm_tail
        assert f"'{kept}'" not in warm_tail


@pytest.mark.parametrize(
    ("backend", "connector", "expected_max_tokens"),
    [
        ("vllm", "nixl", [32, 32]),
        ("sglang", "mooncake", [1, 1, 32, 32]),
    ],
)
def test_copied_warmup_script_sends_single_engine_completions_only_to_selected_iid(
    tmp_path: Path,
    backend: str,
    connector: str,
    expected_max_tokens: list[int],
) -> None:
    import os
    import subprocess
    import sys
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from narwhal.deployment.ssh.target.membership import _COPIED_WARMUP_SCRIPT

    received: list[tuple[str, str, dict[str, Any]]] = []

    def start_server(
        tag: str, initial_role: str
    ) -> tuple[ThreadingHTTPServer, int, dict[str, str]]:
        state = {"role": initial_role}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

            def do_GET(self) -> None:
                received.append((tag, self.path, {}))
                if self.path.startswith("/v1/attestation"):
                    doc: dict[str, Any] = {"launch": {"max_model_len": 4096}}
                elif self.path.startswith("/v1/models"):
                    doc = {"data": [{"id": "served-model", "max_model_len": 4096}]}
                elif self.path.startswith("/server_info"):
                    doc = {
                        "served_model_name": "served-model",
                        "context_length": 4096,
                        "max_req_input_len": 4096,
                        "internal_states": [{"disaggregation_mode": state["role"]}],
                    }
                else:
                    doc = {"status": "ok"}
                raw = json.dumps(doc).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode() or "{}")
                received.append((tag, self.path, body))
                if self.path.startswith("/tokenize"):
                    tokens = list(range(max(1, len(str(body.get("prompt", ""))) // 4)))
                    doc: dict[str, Any] = {
                        "tokens": tokens,
                        "count": len(tokens),
                        "max_model_len": 4096,
                    }
                elif self.path.startswith("/pd_role_switch"):
                    state["role"] = str(body.get("new_role", state["role"]))
                    doc = {"success": True}
                else:
                    out_n = int(body.get("max_tokens", 1))
                    doc = {
                        "choices": [{"text": "ok"}],
                        "usage": {"prompt_tokens": 16, "completion_tokens": out_n},
                    }
                raw = json.dumps(doc).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv, int(srv.server_address[1]), state

    srv_n1, port_n1, _ = start_server("n1", "prefill")
    srv_n4, port_n4, state_n4 = start_server("n4", "prefill")
    try:
        fleet_path = tmp_path / "fleet.json"
        ssh_target.write_json(
            fleet_path,
            {
                "schema": "narwhal.fleet",
                "schema_version": 2,
                "model": "served-model",
                "engines": [
                    {
                        "iid": "n1",
                        "url": f"http://127.0.0.1:{port_n1}",
                        "attestation_url": f"http://127.0.0.1:{port_n1}/v1/attestation",
                        "role": "prefill",
                    },
                    {
                        "iid": "n4",
                        "url": f"http://127.0.0.1:{port_n4}",
                        "attestation_url": f"http://127.0.0.1:{port_n4}/v1/attestation",
                        "role": "decode",
                    },
                ],
                "slo": {"ttft_s": 5.0, "tpot_s": 0.1},
                "profiles": {"path": str(tmp_path / "profiles.json")},
                "engine": {"backend": backend, "connector": connector},
            },
        )
        proc = subprocess.run(
            [sys.executable, "-c", _COPIED_WARMUP_SCRIPT, str(fleet_path), "2", "64", "n4"],
            check=False,
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONPATH": f"{Path.cwd() / 'src'}:{Path.cwd()}"},
        )
        assert proc.returncode == 0, proc.stderr
        assert [tag for tag, _, _ in received if tag == "n1"] == []
        n4_completions = [
            body for tag, path, body in received if tag == "n4" and path == "/v1/completions"
        ]
        assert [body.get("max_tokens") for body in n4_completions] == expected_max_tokens
        if backend == "sglang":
            assert all("bootstrap_room" in body for body in n4_completions)
            assert state_n4["role"] == "prefill"
    finally:
        srv_n1.shutdown()
        srv_n4.shutdown()
