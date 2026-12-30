"""Tests for rolling Narwhal release upgrades and router pairs on SSH hosts."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from narwhal.deployment.pipeline import run_record, supervision
from narwhal.deployment.pipeline.deploy_graph import DEPLOY_GRAPH
from narwhal.deployment.spec import fleet_spec
from narwhal.deployment.spec.role_env import write_environment
from narwhal.deployment.ssh import inputs as ssh_inputs
from narwhal.deployment.ssh import release_rollout
from narwhal.deployment.ssh import rollout as ssh_rollout
from narwhal.deployment.ssh.target import deployment as stage_run
from narwhal.fleet import actions
from narwhal.provenance import stamp

from .conftest import IMAGE, RUN_ID
from .test_commands import messages
from .test_rollout import NEXT_IMAGE, ORIG_IMAGE_ID, RollHarness, _install_harness

pytestmark = pytest.mark.timeout(20)

V1_HOST = "ghcr.io/example/narwhal-host@sha256:" + "1" * 64
V1_HAPROXY = "docker.io/library/haproxy@sha256:" + "2" * 64
V2_HOST = "ghcr.io/example/narwhal-host@sha256:" + "a" * 64
V2_HAPROXY = "docker.io/library/haproxy@sha256:" + "b" * 64
V2_HOST_ID = "sha256:" + "a" * 64
V2_HAPROXY_ID = "sha256:" + "b" * 64


def _manifest_bytes(
    version: str, *, host_ref: str, haproxy_ref: str, host_id: str, haproxy_id: str
) -> bytes:
    """Build a release manifest payload matching the monitoring image constants."""
    from narwhal.observability.stack.start import services

    def entry(ref: str, image_id: str) -> dict[str, Any]:
        digest = ref.rpartition("@")[2]
        return {
            "reference": ref,
            "digest": digest,
            "platforms": {"linux/amd64": {"manifest": digest, "image_id": image_id}},
        }

    doc = {
        "schema": "narwhal.release-manifest",
        "schema_version": 1,
        "version": version,
        "images": {
            "narwhal": entry("ghcr.io/example/narwhal@" + host_ref.rpartition("@")[2], host_id),
            "narwhal-host": entry(host_ref, host_id),
            "haproxy": entry(haproxy_ref, haproxy_id),
            "prometheus": entry(services.PROMETHEUS_IMAGE, "sha256:" + "4" * 64),
            "grafana": entry(services.GRAFANA_IMAGE, "sha256:" + "5" * 64),
            "grafana-image-renderer": entry(services.RENDERER_IMAGE, "sha256:" + "6" * 64),
        },
        "engines": {"vllm": entry(IMAGE, ORIG_IMAGE_ID)},
        "charts": {
            "narwhal": {
                "reference": f"oci://ghcr.io/example/narwhal:{version}",
                "digest": "sha256:" + "7" * 64,
            }
        },
    }
    return (json.dumps(doc, indent=2) + "\n").encode()


def _paired_fleet_yaml(
    *,
    image: str,
    version: str,
    manifest_sha: str,
    count: int = 2,
    router_url: str = "http://192.0.2.10:8000",
    standby_url: str = "http://192.0.2.11:8000",
    lb_url: str = "http://192.0.2.12:8080",
    paired: bool = True,
) -> str:
    """Render an SSH `NarwhalFleet` YAML for single-router or paired-router release tests."""
    hosts = "      - name: node-1\n        destination: deploy@host-a\n"
    pair_block = ""
    if paired:
        hosts += (
            "      - name: node-2\n        destination: deploy@host-b\n"
            "      - name: node-3\n        destination: deploy@host-c\n"
        )
        pair_block = (
            f"    standby:\n"
            f"      host: node-2\n"
            f'      url: "{standby_url}"\n'
            f"    loadBalancer:\n"
            f"      host: node-3\n"
            f'      url: "{lb_url}"\n'
            f"    lease:\n"
            f"      witnessHost: node-3\n"
        )
    nodes = "".join("      - node: node-1\n" for _ in range(count))
    return (
        f"apiVersion: narwhal-inference.com/v1alpha1\n"
        f"kind: NarwhalFleet\n"
        f"metadata:\n"
        f"  name: fleet\n"
        f"spec:\n"
        f"  engines:\n"
        f'    image: "{image}"\n'
        f"    model:\n"
        f"      name: served-model\n"
        f'      treeSha256: "{"c" * 64}"\n'
        f"    nodes:\n"
        f"{nodes}"
        f"  slo:\n"
        f'    routerOverheadS: "0.05"\n'
        f'  firstTokenMarginS: "0.1"\n'
        f"  profiling:\n"
        f"    prefillLens: [1024, 4096]\n"
        f"    decodeInputLens: [512, 4096]\n"
        f"    warmupRequests: 2\n"
        f"  calibration:\n"
        f"    inputTokens: [256, 8192]\n"
        f"    samples: 10\n"
        f'    observationTimeoutS: "20"\n'
        f"  ssh:\n"
        f"    knownHosts: ssh.known_hosts\n"
        f"    secretsFile: secrets.yaml\n"
        f"    hosts:\n"
        f"{hosts}"
        f"    router:\n"
        f"      host: node-1\n"
        f'      url: "{router_url}"\n'
        f"{pair_block}"
        f"    runDir: /home/deploy/narwhal/runs\n"
        f"    modelDir: /srv/models/served-model\n"
        f"    monitoring:\n"
        f"      fleetName: first-fleet\n"
        f"  release:\n"
        f'    version: "{version}"\n'
        f'    manifestSha256: "{manifest_sha}"\n'
    )


def _seed_ssh_run(
    tmp_path: Path,
    fleet_file: Path,
    *,
    count: int = 2,
    paired: bool = True,
) -> tuple[Path, Path, dict[str, str]]:
    """Create a passed v1.0.0 SSH run directory and return `(run_dir, v2_manifest, v1_env)`."""
    stamp()
    v1_bytes = _manifest_bytes(
        "1.0.0",
        host_ref=V1_HOST,
        haproxy_ref=V1_HAPROXY,
        host_id="sha256:" + "1" * 64,
        haproxy_id="sha256:" + "2" * 64,
    )
    v1_sha = hashlib.sha256(v1_bytes).hexdigest()
    v1_path = tmp_path / "manifest-v1.json"
    v1_path.write_bytes(v1_bytes)

    v2_bytes = _manifest_bytes(
        "1.1.0",
        host_ref=V2_HOST,
        haproxy_ref=V2_HAPROXY,
        host_id=V2_HOST_ID,
        haproxy_id=V2_HAPROXY_ID,
    )
    v2_path = tmp_path / "manifest-v2.json"
    v2_path.write_bytes(v2_bytes)

    fleet_file.write_text(
        _paired_fleet_yaml(
            image=IMAGE, version="1.0.0", manifest_sha=v1_sha, count=count, paired=paired
        )
    )
    loaded = fleet_spec.load(
        fleet_file, target="ssh", environ={}, manifest=True, release_file=v1_path, signed=False
    )
    base_env = {**fleet_spec.workstation({}), **loaded.env}
    run_dir = tmp_path / "runs" / "deploy" / "first-fleet"
    run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    salt = run_record.salt(run_dir)
    computed_inputs = {
        name: {"digest": run_record.keyed(salt, item.digest), "source": item.source}
        for name, item in ssh_inputs.inputs(base_env).items()
    }
    discover_dir = run_dir / "stages/discover/fleet/attempt-1"
    (discover_dir / "config").mkdir(mode=0o700, parents=True, exist_ok=True)
    (discover_dir / "discovery").mkdir(mode=0o700, parents=True, exist_ok=True)

    hosts_doc: dict[str, Any] = {
        "hosts": [
            {
                "id": "node-1",
                "ssh_env": "NARWHAL_NODE_1_SSH",
                "roles": [*(f"engine-{n}" for n in range(1, count + 1)), "router"],
            },
            *(
                [
                    {
                        "id": "node-2",
                        "ssh_env": "NARWHAL_STANDBY_ROUTER_SSH",
                        "roles": ["standby-router"],
                    },
                    {
                        "id": "node-3",
                        "ssh_env": "NARWHAL_LOAD_BALANCER_SSH",
                        "roles": ["load-balancer", "witness"],
                    },
                ]
                if paired
                else []
            ),
        ]
    }
    (discover_dir / "config/hosts.local.json").write_text(json.dumps(hosts_doc, indent=2) + "\n")
    write_environment(discover_dir / "config/deployment.env", {})
    for n in range(1, count + 1):
        (discover_dir / f"discovery/engine-{n}-inputs.json").write_text(
            json.dumps({"image": IMAGE}) + "\n"
        )

    host_ids = ["node-1", "node-2", "node-3"] if paired else ["node-1"]
    router_hosts = ["node-1", "node-2"] if paired else ["node-1"]

    for host_id in host_ids:
        img_dir = run_dir / f"stages/images/{host_id}/attempt-1"
        img_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        imgs = {"narwhal-host": "sha256:" + "1" * 64}
        refs = {"narwhal-host": V1_HOST}
        if paired and host_id == "node-3":
            imgs["haproxy"] = "sha256:" + "2" * 64
            refs["haproxy"] = V1_HAPROXY
        (img_dir / "images.json").write_text(
            json.dumps(
                {
                    "host": host_id,
                    "release": "1.0.0",
                    "platform": "linux/amd64",
                    "references": refs,
                    "images": imgs,
                },
                indent=2,
            )
            + "\n"
        )
        roles_dir = run_dir / f"stages/roles/{host_id}/attempt-1/roles/{host_id}"
        roles_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if host_id == "node-1":
            write_environment(
                roles_dir / ".env.router", {"NARWHAL_ROUTER_URL": "http://192.0.2.10:8000"}
            )
            for n in range(1, count + 1):
                url = f"http://192.0.2.10:{9000 + n}/v1/attestation"
                write_environment(
                    roles_dir / f".env.engine-{n}",
                    {f"NARWHAL_NODE_{n}_ATTESTATION_URL": url},
                )
        elif host_id == "node-2":
            write_environment(
                roles_dir / ".env.standby-router",
                {"NARWHAL_STANDBY_ROUTER_URL": "http://192.0.2.11:8000"},
            )
        elif host_id == "node-3":
            write_environment(roles_dir / ".env.witness", {})

    limits_dir = run_dir / "stages/fleet-limits/fleet/attempt-1"
    limits_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    fleet_doc = {
        "model": "served-model",
        "engine": {"backend": "vllm", "first_token_timeout_s": 3.0},
        "recovery": {"engine_restart_policy": "individual"},
        "serving": {"graceful_timeout_s": 30.0},
        "engines": [
            {
                "iid": f"n{n}",
                "url": f"http://192.0.2.10:{8000 + n}",
                "role": "prefill" if n == 1 else "decode",
                "attestation_url": f"http://192.0.2.10:{9000 + n}/v1/attestation",
            }
            for n in range(1, count + 1)
        ],
    }
    (limits_dir / "fleet.json").write_text(json.dumps(fleet_doc, indent=2) + "\n")

    stages: dict[str, Any] = {}
    for host_id in host_ids:
        stages[f"access[{host_id}]"] = {
            "stage": "access",
            "instance": host_id,
            "scope": "H",
            "attempt": 1,
            "directory": f"stages/access/{host_id}/attempt-1",
            "status": "passed",
            "products": {},
            "processes": [],
            "outputs": [],
            "input_digests": {},
        }
        stages[f"images[{host_id}]"] = {
            "stage": "images",
            "instance": host_id,
            "scope": "H",
            "attempt": 1,
            "directory": f"stages/images/{host_id}/attempt-1",
            "status": "passed",
            "products": {
                "host_images": {"host": host_id, "images": {"narwhal-host": "sha256:" + "1" * 64}}
            },
            "processes": [],
            "outputs": [],
            "input_digests": {},
        }
        stages[f"roles[{host_id}]"] = {
            "stage": "roles",
            "instance": host_id,
            "scope": "H",
            "attempt": 1,
            "directory": f"stages/roles/{host_id}/attempt-1",
            "status": "passed",
            "products": {"role_files": []},
            "processes": [],
            "outputs": [],
            "input_digests": {},
        }
    stages["discover"] = {
        "stage": "discover",
        "instance": "",
        "scope": "W",
        "attempt": 1,
        "directory": "stages/discover/fleet/attempt-1",
        "status": "passed",
        "products": {"topology": {}},
        "processes": [],
        "outputs": [],
        "input_digests": {},
    }
    for n in range(1, count + 1):
        role = f"engine-{n}"
        stages[f"engine-prepare[{role}]"] = {
            "stage": "engine-prepare",
            "instance": role,
            "scope": "E",
            "attempt": 1,
            "directory": f"stages/engine-prepare/{role}/attempt-1",
            "status": "passed",
            "products": {
                "launch": {
                    "host": "node-1",
                    "directory": f"runs/deploy/{RUN_ID}/launches/{role}",
                    "plan_sha256": "1" * 64,
                }
            },
            "processes": [],
            "outputs": [],
            "input_digests": {},
        }
        stages[f"engine-start[{role}]"] = {
            "stage": "engine-start",
            "instance": role,
            "scope": "E",
            "attempt": 1,
            "directory": f"stages/engine-start/{role}/attempt-1",
            "status": "passed",
            "products": {
                "engine_identity": {
                    "host": "node-1",
                    "container_id": f"eng-{n}",
                    "started_at": "2026-01-01T00:00:00Z",
                }
            },
            "processes": [
                {
                    "name": role,
                    "host": "node-1",
                    "container_id": f"eng-{n}",
                    "started_at": "2026-01-01T00:00:00Z",
                }
            ],
            "outputs": [],
            "input_digests": {},
        }
        stages[f"sidecar-start[{role}]"] = {
            "stage": "sidecar-start",
            "instance": role,
            "scope": "E",
            "attempt": 1,
            "directory": f"stages/sidecar-start/{role}/attempt-1",
            "status": "passed",
            "products": {
                "sidecar_identity": {
                    "host": "node-1",
                    "container_id": f"sid-old-{n}",
                    "started_at": "2026-01-01T00:00:00Z",
                }
            },
            "processes": [],
            "outputs": [],
            "input_digests": {},
        }
        stages[f"sidecar-verify[{role}]"] = {
            "stage": "sidecar-verify",
            "instance": role,
            "scope": "E",
            "attempt": 1,
            "directory": f"stages/sidecar-verify/{role}/attempt-1",
            "status": "passed",
            "products": {},
            "processes": [],
            "outputs": [],
            "input_digests": {},
        }
    stages["fleet-limits"] = {
        "stage": "fleet-limits",
        "instance": "",
        "scope": "W",
        "attempt": 1,
        "directory": "stages/fleet-limits/fleet/attempt-1",
        "status": "passed",
        "products": {},
        "processes": [],
        "outputs": [],
        "input_digests": {},
    }
    if paired:
        stages["witness-start"] = {
            "stage": "witness-start",
            "instance": "",
            "scope": "W",
            "attempt": 1,
            "directory": "stages/witness-start/fleet/attempt-1",
            "status": "passed",
            "products": {
                "witness_identity": {
                    "host": "node-3",
                    "container_id": "wit-old",
                    "started_at": "2026-01-01T00:00:00Z",
                }
            },
            "processes": [],
            "outputs": [],
            "input_digests": {},
        }
    for rhost in router_hosts:
        rdir = run_dir / f"stages/router-start/{rhost}/attempt-1"
        rdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        (rdir / "router.json").write_text(json.dumps({"fleet_sha256": "0" * 64}) + "\n")
        stages[f"router-start[{rhost}]"] = {
            "stage": "router-start",
            "instance": rhost,
            "scope": "R",
            "attempt": 1,
            "directory": f"stages/router-start/{rhost}/attempt-1",
            "status": "passed",
            "products": {
                "router_identity": {
                    "host": rhost,
                    "container_id": f"rtr-old-{rhost}",
                    "started_at": "2026-01-01T00:00:00Z",
                }
            },
            "processes": [
                {
                    "name": "router",
                    "host": rhost,
                    "container_id": f"rtr-old-{rhost}",
                    "started_at": "2026-01-01T00:00:00Z",
                }
            ],
            "outputs": [],
            "input_digests": {},
        }
    if paired:
        stages["load-balancer"] = {
            "stage": "load-balancer",
            "instance": "",
            "scope": "W",
            "attempt": 1,
            "directory": "stages/load-balancer/fleet/attempt-1",
            "status": "passed",
            "products": {
                "load_balancer_identity": {
                    "host": "node-3",
                    "container_id": "lb-old",
                    "started_at": "2026-01-01T00:00:00Z",
                }
            },
            "processes": [],
            "outputs": [],
            "input_digests": {},
        }

    for entry in stages.values():
        stage_name = str(entry["stage"])
        entry.setdefault("definition", DEPLOY_GRAPH.definition(stage_name))
        entry.setdefault("started_at", 1.0)
        entry.setdefault("ended_at", 2.0)
        entry.setdefault("failure", None)
        entry.setdefault("invalidation", None)
        entry.setdefault("reasons", ["seeded"])
        entry.setdefault("reused", None)
        entry.setdefault("observed_at", {})
        entry.setdefault("live_outputs", [])
        entry.setdefault("command", None)
        entry.setdefault("jobs", [])
        entry.setdefault("job_uids", {})
        entry.setdefault("stale_jobs", [])
        if entry["scope"] == "W":
            entry["scope"] = "fleet"
        elif entry["scope"] == "H":
            entry["scope"] = "host"
        elif entry["scope"] == "E":
            entry["scope"] = "engine"
        elif entry["scope"] == "R":
            entry["scope"] = "router"
    record = {
        "run_id": RUN_ID,
        "target": "ssh",
        "narwhal_version": "1.0.0",
        "revision": "rev-1",
        "graph_sha256": DEPLOY_GRAPH.digest(),
        "created_at": 1.0,
        "updated_at": 2.0,
        "lock": None,
        "stale_locks": [],
        "inputs": computed_inputs,
        "until": None,
        "stages": stages,
    }
    run_record.write(run_dir, record)
    _seed_remaining_graph_stages(run_dir, base_env, loaded.release)
    return run_dir, v2_path, base_env


def _seed_remaining_graph_stages(
    run_dir: Path,
    env: dict[str, str],
    release: Any,
) -> None:
    """Seed all remaining `DEPLOY_GRAPH` stages and real `v1` digests so `plan` holds."""
    from narwhal.deployment.capacity import cache_groups
    from narwhal.deployment.pipeline.run_record import key
    from narwhal.deployment.pipeline.runner.run import Run

    record = run_record.read(run_dir)
    salt = run_record.salt(run_dir)
    stages = record["stages"]
    cg_dir = run_dir / "stages/cache-groups/fleet/attempt-1"
    cg_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    (cg_dir / cache_groups.EVIDENCE).write_text(json.dumps({"groups": []}) + "\n")
    stages.setdefault(
        "cache-groups",
        {
            "stage": "cache-groups",
            "instance": "",
            "scope": "fleet",
            "attempt": 1,
            "directory": "stages/cache-groups/fleet/attempt-1",
            "status": "passed",
            "products": {},
            "processes": [],
            "outputs": [],
            "input_digests": {},
            "definition": DEPLOY_GRAPH.definition("cache-groups"),
            "started_at": 1.0,
            "ended_at": 2.0,
            "failure": None,
            "invalidation": None,
            "reasons": ["seeded"],
            "reused": None,
            "observed_at": {},
            "live_outputs": [],
            "command": None,
            "jobs": [],
            "job_uids": {},
            "stale_jobs": [],
        },
    )
    run_record.write(run_dir, record)

    v1_inputs = ssh_inputs.inputs(env)
    deployment = stage_run.Deployment(run_dir, env, dry=True, release=release)
    runner = deployment.runner()
    order = DEPLOY_GRAPH.order()
    dry_run = Run(runner, v1_inputs, None, order, dry=True)
    dry_run.record = record
    dry_run._key(record, salt)
    scope_names = {
        "W": "fleet",
        "H": "host",
        "E": "engine",
        "R": "router",
        "G": "group",
        "X": "edge",
    }
    for stage_name in order:
        spec = DEPLOY_GRAPH.stages[stage_name]
        try:
            instances = list(dry_run.instances_of(spec))
        except (ValueError, KeyError, OSError):
            continue
        for instance in instances:
            skey = key(stage_name, instance)
            if skey not in stages:
                rel = f"stages/{stage_name}/{instance or 'fleet'}/attempt-1"
                (run_dir / rel).mkdir(mode=0o700, parents=True, exist_ok=True)
                stages[skey] = {
                    "stage": stage_name,
                    "instance": instance,
                    "scope": scope_names.get(spec.scope, spec.scope),
                    "attempt": 1,
                    "directory": rel,
                    "status": "passed",
                    "products": {fact: {"seeded": True} for fact in spec.produces},
                    "processes": [],
                    "outputs": [],
                    "input_digests": {},
                    "definition": DEPLOY_GRAPH.definition(stage_name),
                    "started_at": 1.0,
                    "ended_at": 2.0,
                    "failure": None,
                    "invalidation": None,
                    "reasons": ["seeded"],
                    "reused": None,
                    "observed_at": {},
                    "live_outputs": [],
                    "command": None,
                    "jobs": [],
                    "job_uids": {},
                    "stale_jobs": [],
                }
            entry = stages[skey]
            for fact in spec.produces:
                if fact in (entry.get("products") or {}):
                    dry_run.values[key(fact, instance)] = entry["products"][fact]
            entry["definition"] = DEPLOY_GRAPH.definition(stage_name)
            stage_dir = run_dir / str(entry["directory"])
            if stage_dir.is_dir():
                entry["outputs"] = dry_run.outputs(stage_dir, set())
            entry["input_digests"] = release_rollout._recompute_stage_digests(
                dry_run, spec, instance, entry.get("input_digests") or {}, v1_inputs
            )
    run_record.write(run_dir, record)


class _RouterPairSim:
    """In-memory SSH release rollout simulator tracking exact sequencing across hosts."""

    def __init__(
        self,
        *,
        active_url: str = "http://192.0.2.10:8000",
        standby_url: str | None = "http://192.0.2.11:8000",
        shadowing: bool = True,
        drop_shadow_before_failover: bool = False,
    ) -> None:
        self.active_url = active_url
        self.standby_url = standby_url
        self.shadowing = shadowing
        self.drop_shadow_before_failover = drop_shadow_before_failover
        self.events: list[tuple[str, Any]] = []
        self._standby_upgraded = False
        self._status_calls = 0

    def status_doc(self) -> dict[str, Any]:
        """Return a router status document reflecting current holder and standby state."""
        self._status_calls += 1
        routers: list[dict[str, Any]] = [
            {
                "url": self.active_url,
                "answered": True,
                "ready": True,
                "reason": "",
            }
        ]
        if self.standby_url is not None:
            is_shadow = self.shadowing
            if (
                self.drop_shadow_before_failover
                and self._standby_upgraded
                and self._status_calls >= 4
            ):
                is_shadow = False
            routers.append(
                {
                    "url": self.standby_url,
                    "answered": True,
                    "ready": False,
                    "reason": actions.STANDING_BY if is_shadow else "stale handoff",
                }
            )
        return {
            "outcome": actions.OK,
            "router": self.active_url,
            "routers": routers,
            "lease": {"epoch": 3, "holder": self.active_url},
            "membership": {"engines": []},
        }

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Patch SSH rollout I/O helpers to record events into `self.events`."""
        sim = self

        class _DummyClient:
            def __enter__(self) -> _DummyClient:
                return self

            def __exit__(self, *args: Any) -> None:
                return None

        monkeypatch.setattr(ssh_rollout, "open_router_client", lambda *a, **kw: _DummyClient())

        async def fake_status(
            client: Any, fleet_engines: Any, *, timeout_s: float
        ) -> dict[str, Any]:
            return sim.status_doc()

        monkeypatch.setattr(actions, "status", fake_status)

        def fake_pull(
            deployment: Any, roll_dir: Path, ssh: Any, *, announce: Any
        ) -> dict[str, Any]:
            pulled: dict[str, Any] = {}
            for host in deployment.hosts():
                ev_dir = roll_dir / "images" / host.id
                ev_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                imgs = {"narwhal-host": V2_HOST_ID}
                refs = {"narwhal-host": V2_HOST}
                if "load-balancer" in host.roles:
                    imgs["haproxy"] = V2_HAPROXY_ID
                    refs["haproxy"] = V2_HAPROXY
                doc = {
                    "host": host.id,
                    "release": "1.1.0",
                    "platform": "linux/amd64",
                    "references": refs,
                    "images": imgs,
                }
                (ev_dir / "images.json").write_text(json.dumps(doc) + "\n")
                pulled[host.id] = {
                    "host": host.id,
                    "images": imgs,
                    "directory": ev_dir,
                    "document": doc,
                }
                sim.events.append(("pull_images", host.id))
            return pulled

        def fake_sidecars(
            deployment: Any,
            record: Any,
            stage_env: Any,
            remote_dir: Any,
            roll_dir: Path,
            attempt_id: Any,
            loaded_fleet: Any,
            pulled_by_host: Any,
            ssh: Any,
            *,
            announce: Any,
        ) -> dict[str, dict[str, Any]]:
            out: dict[str, dict[str, Any]] = {}
            for role in deployment.engines():
                sim.events.append(("roll_sidecar", role))
                vdir = roll_dir / "sidecar-verify" / role
                vdir.mkdir(mode=0o700, parents=True, exist_ok=True)
                (vdir / "verify.json").write_text('{"ok": true}\n')
                out[role] = {
                    "host": "node-1",
                    "container_id": f"sid-new-{role}",
                    "started_at": "2026-01-01T00:05:00Z",
                }
            return out

        def fake_witness(*args: Any, **kwargs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
            sim.events.append(("roll_witness", "node-3"))
            return (
                {
                    "host": "node-3",
                    "container_id": "wit-new",
                    "started_at": "2026-01-01T00:05:10Z",
                },
                {"witness_url": "http://192.0.2.12:8470", "reads": {}},
            )

        def fake_stop_router(deployment: Any, ssh: Any, host: Any, record: Any) -> None:
            sim.events.append(("stop_router", host.id))
            host_url = "http://192.0.2.10:8000" if host.id == "node-1" else "http://192.0.2.11:8000"
            if host_url == sim.active_url and sim.standby_url is not None:
                sim.active_url, sim.standby_url = sim.standby_url, host_url
                sim.shadowing = False

        def fake_start_router(
            deployment: Any,
            ssh: Any,
            host: Any,
            *,
            work_rel: str,
            **kwargs: Any,
        ) -> tuple[supervision.DockerContainer, str]:
            sim.events.append(("start_router", host.id))
            host_url = "http://192.0.2.10:8000" if host.id == "node-1" else "http://192.0.2.11:8000"
            if sim.standby_url is not None and host_url == sim.standby_url:
                sim._standby_upgraded = True
                sim.shadowing = True
            return (
                supervision.DockerContainer(
                    f"narwhal-{RUN_ID}-router",
                    f"rtr-new-{host.id}",
                    V2_HOST_ID,
                    "2026-01-01T00:05:20Z",
                    0,
                ),
                f"{work_rel}/journal.jsonl",
            )

        def fake_lb(*args: Any, **kwargs: Any) -> dict[str, Any]:
            sim.events.append(("roll_load_balancer", "node-3"))
            return {
                "host": "node-3",
                "container_id": "lb-new",
                "started_at": "2026-01-01T00:05:30Z",
            }

        monkeypatch.setattr(release_rollout, "pull_release_images", fake_pull)
        monkeypatch.setattr(release_rollout, "roll_sidecars", fake_sidecars)
        monkeypatch.setattr(release_rollout, "roll_witness", fake_witness)
        monkeypatch.setattr(release_rollout, "_stop_router_container", fake_stop_router)
        monkeypatch.setattr(release_rollout, "_start_router_container", fake_start_router)
        monkeypatch.setattr(release_rollout, "roll_load_balancer", fake_lb)
        monkeypatch.setattr(release_rollout, "DEFAULT_POLL_S", 0.001)


def test_ssh_release_roll_paired_router_sequencing_and_zero_restart_adopt(
    tmp_path: Path,
    fleet_file: Path,
    deploy: Callable[..., tuple[int, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_dir, v2_manifest, _ = _seed_ssh_run(tmp_path, fleet_file, count=2, paired=True)
    # Simulate an earlier release whose stage definitions differ from the upgraded graph.
    seeded = run_record.read(run_dir)
    for stale_stage in (
        "access[node-1]",
        "witness-start",
        "sidecar-start[engine-1]",
        "router-start[node-1]",
        "profile",
        "trial",
    ):
        seeded["stages"][stale_stage]["definition"] = "sha256:" + "0" * 64
    run_record.write(run_dir, seeded)
    v2_sha = hashlib.sha256(v2_manifest.read_bytes()).hexdigest()
    fleet_file.write_text(
        _paired_fleet_yaml(image=IMAGE, version="1.1.0", manifest_sha=v2_sha, count=2, paired=True)
    )
    sim = _RouterPairSim(
        active_url="http://192.0.2.10:8000", standby_url="http://192.0.2.11:8000", shadowing=True
    )
    sim.install(monkeypatch)

    status, result = deploy(
        "roll",
        "--fleet",
        str(fleet_file),
        "--run",
        str(run_dir),
        "--release-manifest",
        str(v2_manifest),
        "--skip-signature-check",
    )

    assert (status, result["status"]) == (0, "success"), result
    data = result["data"]
    assert data["release"] == "1.1.0"
    assert data["routers"] == ["node-2", "node-1"]
    assert data["router"] == "http://192.0.2.11:8000"
    assert data["shadowing"] == "http://192.0.2.10:8000"
    assert data["load_balancer"] == "node-3"
    assert data["sidecars"] == ["engine-1", "engine-2"]

    kinds = [ev for ev in sim.events if ev[0] != "pull_images"]
    assert kinds == [
        ("roll_sidecar", "engine-1"),
        ("roll_sidecar", "engine-2"),
        ("roll_witness", "node-3"),
        ("stop_router", "node-2"),
        ("start_router", "node-2"),
        ("stop_router", "node-1"),
        ("start_router", "node-1"),
        ("roll_load_balancer", "node-3"),
    ]

    record = run_record.read(run_dir)
    assert (
        record["stages"]["router-start[node-2]"]["products"]["router_identity"]["container_id"]
        == "rtr-new-node-2"
    )
    assert (
        record["stages"]["router-start[node-1]"]["products"]["router_identity"]["container_id"]
        == "rtr-new-node-1"
    )
    assert (
        record["stages"]["load-balancer"]["products"]["load_balancer_identity"]["container_id"]
        == "lb-new"
    )
    assert (
        record["stages"]["witness-start"]["products"]["witness_identity"]["container_id"]
        == "wit-new"
    )

    loaded_v2 = fleet_spec.load(
        fleet_file, target="ssh", environ={}, manifest=True, release_file=v2_manifest, signed=False
    )
    v2_env = {**fleet_spec.workstation({}), **loaded_v2.env}
    salt = run_record.salt(run_dir)
    v2_inputs = ssh_inputs.inputs(v2_env)
    assert record["inputs"]["release"]["digest"] == run_record.keyed(
        salt, v2_inputs["release"].digest
    )
    assert record["inputs"]["router"]["digest"] == run_record.keyed(
        salt, v2_inputs["router"].digest
    )
    from types import SimpleNamespace

    deployment = stage_run.Deployment(run_dir, v2_env, dry=True, release=loaded_v2.release)
    deployment.recorded_fabric = lambda: SimpleNamespace(edges=lambda: [])  # type: ignore[assignment]
    runner = deployment.runner()
    runner.probes = {name: (lambda _inst, val: val) for name in runner.probes}
    plan = runner.plan(v2_inputs)
    assert [(d.key, d.reasons) for d in plan.decisions if d.ran] == []


def test_ssh_release_roll_paired_when_standby_currently_holds_lease(
    tmp_path: Path,
    fleet_file: Path,
    deploy: Callable[..., tuple[int, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_dir, v2_manifest, _ = _seed_ssh_run(tmp_path, fleet_file, count=2, paired=True)
    v2_sha = hashlib.sha256(v2_manifest.read_bytes()).hexdigest()
    fleet_file.write_text(
        _paired_fleet_yaml(image=IMAGE, version="1.1.0", manifest_sha=v2_sha, count=2, paired=True)
    )
    sim = _RouterPairSim(
        active_url="http://192.0.2.11:8000", standby_url="http://192.0.2.10:8000", shadowing=True
    )
    sim.install(monkeypatch)

    status, result = deploy(
        "roll",
        "--fleet",
        str(fleet_file),
        "--run",
        str(run_dir),
        "--release-manifest",
        str(v2_manifest),
        "--skip-signature-check",
    )

    assert (status, result["status"]) == (0, "success"), result
    assert result["data"]["routers"] == ["node-1", "node-2"]
    assert result["data"]["router"] == "http://192.0.2.10:8000"
    assert result["data"]["shadowing"] == "http://192.0.2.11:8000"
    router_ops = [ev for ev in sim.events if ev[0] in ("stop_router", "start_router")]
    assert router_ops == [
        ("stop_router", "node-1"),
        ("start_router", "node-1"),
        ("stop_router", "node-2"),
        ("start_router", "node-2"),
    ]


def test_ssh_release_roll_refuses_unhealthy_peer_before_touching_hosts(
    tmp_path: Path,
    fleet_file: Path,
    deploy: Callable[..., tuple[int, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_dir, v2_manifest, _ = _seed_ssh_run(tmp_path, fleet_file, count=2, paired=True)
    v2_sha = hashlib.sha256(v2_manifest.read_bytes()).hexdigest()
    fleet_file.write_text(
        _paired_fleet_yaml(image=IMAGE, version="1.1.0", manifest_sha=v2_sha, count=2, paired=True)
    )
    sim = _RouterPairSim(
        active_url="http://192.0.2.10:8000", standby_url="http://192.0.2.11:8000", shadowing=False
    )
    sim.install(monkeypatch)

    status, result = deploy(
        "roll",
        "--fleet",
        str(fleet_file),
        "--run",
        str(run_dir),
        "--release-manifest",
        str(v2_manifest),
        "--skip-signature-check",
    )

    assert status == 1
    assert any("not healthy" in msg for msg in messages(result)), messages(result)
    assert sim.events == []


def test_ssh_release_roll_halts_before_failover_if_upgraded_standby_stops_shadowing(
    tmp_path: Path,
    fleet_file: Path,
    deploy: Callable[..., tuple[int, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_dir, v2_manifest, _ = _seed_ssh_run(tmp_path, fleet_file, count=2, paired=True)
    v2_sha = hashlib.sha256(v2_manifest.read_bytes()).hexdigest()
    fleet_file.write_text(
        _paired_fleet_yaml(image=IMAGE, version="1.1.0", manifest_sha=v2_sha, count=2, paired=True)
    )
    sim = _RouterPairSim(
        active_url="http://192.0.2.10:8000",
        standby_url="http://192.0.2.11:8000",
        shadowing=True,
        drop_shadow_before_failover=True,
    )
    sim.install(monkeypatch)

    status, result = deploy(
        "roll",
        "--fleet",
        str(fleet_file),
        "--run",
        str(run_dir),
        "--release-manifest",
        str(v2_manifest),
        "--skip-signature-check",
    )

    assert status == 1
    assert any("stopped shadowing before primary failover" in msg for msg in messages(result)), (
        messages(result)
    )
    assert ("stop_router", "node-2") in sim.events
    assert ("stop_router", "node-1") not in sim.events


def test_ssh_release_roll_single_router_requires_allow_outage_flag(
    tmp_path: Path,
    fleet_file: Path,
    deploy: Callable[..., tuple[int, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_dir, v2_manifest, _ = _seed_ssh_run(tmp_path, fleet_file, count=2, paired=False)
    v2_sha = hashlib.sha256(v2_manifest.read_bytes()).hexdigest()
    fleet_file.write_text(
        _paired_fleet_yaml(image=IMAGE, version="1.1.0", manifest_sha=v2_sha, count=2, paired=False)
    )
    sim = _RouterPairSim(active_url="http://192.0.2.10:8000", standby_url=None)
    sim.install(monkeypatch)

    status_refused, result_refused = deploy(
        "roll",
        "--fleet",
        str(fleet_file),
        "--run",
        str(run_dir),
        "--release-manifest",
        str(v2_manifest),
        "--skip-signature-check",
    )
    assert status_refused == 1
    assert any("--allow-outage" in msg for msg in messages(result_refused)), messages(
        result_refused
    )
    assert sim.events == []

    status_ok, result_ok = deploy(
        "roll",
        "--fleet",
        str(fleet_file),
        "--run",
        str(run_dir),
        "--release-manifest",
        str(v2_manifest),
        "--skip-signature-check",
        "--allow-outage",
    )
    assert (status_ok, result_ok["status"]) == (0, "success"), result_ok
    assert result_ok["data"]["routers"] == ["node-1"]
    assert ("stop_router", "node-1") in sim.events
    assert ("start_router", "node-1") in sim.events


def test_ssh_release_roll_refuses_router_url_change(
    tmp_path: Path,
    fleet_file: Path,
    deploy: Callable[..., tuple[int, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_dir, v2_manifest, _ = _seed_ssh_run(tmp_path, fleet_file, count=2, paired=True)
    v2_sha = hashlib.sha256(v2_manifest.read_bytes()).hexdigest()
    fleet_file.write_text(
        _paired_fleet_yaml(
            image=IMAGE,
            version="1.1.0",
            manifest_sha=v2_sha,
            count=2,
            paired=True,
            router_url="http://192.0.2.10:8099",
        )
    )
    sim = _RouterPairSim(active_url="http://192.0.2.10:8099", standby_url="http://192.0.2.11:8000")
    sim.install(monkeypatch)

    status, result = deploy(
        "roll",
        "--fleet",
        str(fleet_file),
        "--run",
        str(run_dir),
        "--release-manifest",
        str(v2_manifest),
        "--skip-signature-check",
    )

    assert status == 1
    assert any("router changed" in msg for msg in messages(result)), messages(result)
    assert sim.events == []


def test_ssh_combined_engine_image_and_release_roll_orchestrates_engines_then_routers(
    tmp_path: Path,
    fleet_file: Path,
    deploy: Callable[..., tuple[int, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = RollHarness(tmp_path, fleet_file, count=6)
    v2_bytes = _manifest_bytes(
        "1.1.0",
        host_ref=V2_HOST,
        haproxy_ref=V2_HAPROXY,
        host_id=V2_HOST_ID,
        haproxy_id=V2_HAPROXY_ID,
    )
    v2_manifest = tmp_path / "manifest-v2.json"
    v2_manifest.write_bytes(v2_bytes)
    v2_sha = hashlib.sha256(v2_bytes).hexdigest()

    harness.set_next_image(NEXT_IMAGE)
    updated_text = fleet_file.read_text()
    updated_text = updated_text.replace('version: "1.0.0"', 'version: "1.1.0"')
    old_sha = updated_text.split('manifestSha256: "')[1].split('"')[0]
    fleet_file.write_text(updated_text.replace(old_sha, v2_sha))

    _install_harness(monkeypatch, harness)
    order: list[str] = []
    real_exec = ssh_rollout._execute_rollout

    async def tracked_exec(*args: Any, **kwargs: Any) -> dict[str, Any]:
        order.append("engines")
        return await real_exec(*args, **kwargs)

    def fake_pull(deployment: Any, roll_dir: Path, ssh: Any, *, announce: Any) -> dict[str, Any]:
        order.append("pull_images")
        ev_dir = roll_dir / "images" / "node-1"
        ev_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        doc = {
            "host": "node-1",
            "release": "1.1.0",
            "platform": "linux/amd64",
            "references": {"narwhal-host": V2_HOST},
            "images": {"narwhal-host": V2_HOST_ID},
        }
        (ev_dir / "images.json").write_text(json.dumps(doc) + "\n")
        return {
            "node-1": {
                "host": "node-1",
                "images": doc["images"],
                "directory": ev_dir,
                "document": doc,
            }
        }

    async def fake_roll_routers(*args: Any, **kwargs: Any) -> dict[str, Any]:
        order.append("routers")
        return {
            "order": ["node-1"],
            "identities": {
                "node-1": {
                    "host": "node-1",
                    "container_id": "rtr-v2",
                    "started_at": "2026-01-01T00:05:20Z",
                }
            },
            "journals": {"node-1": "runs/j.jsonl"},
            "router": "http://192.0.2.10:8000",
            "shadowing": None,
            "lease": None,
            "steps": [{"host": "node-1", "role": "router", "outcome": "ok"}],
        }

    monkeypatch.setattr(ssh_rollout, "_execute_rollout", tracked_exec)
    monkeypatch.setattr(release_rollout, "pull_release_images", fake_pull)
    monkeypatch.setattr(release_rollout, "roll_routers", fake_roll_routers)

    status, result = deploy(
        "roll",
        "--fleet",
        str(fleet_file),
        "--run",
        str(harness.run_dir),
        "--release-manifest",
        str(v2_manifest),
        "--skip-signature-check",
        "--allow-outage",
    )

    assert (status, result["status"]) == (0, "success"), result
    assert order == ["pull_images", "engines", "routers"]
    assert result["data"]["promoted"] is True
    assert result["data"]["release"] == "1.1.0"
    assert len(result["data"]["replaced"]) == 6
    assert result["data"]["routers"] == ["node-1"]
    record = run_record.read(harness.run_dir)
    assert (
        record["stages"]["router-start[node-1]"]["products"]["router_identity"]["container_id"]
        == "rtr-v2"
    )
    assert any(s == "router-start" for s in DEPLOY_GRAPH.order())


def test_ssh_roll_refuses_allow_outage_on_paired_router_release(
    tmp_path: Path,
    fleet_file: Path,
    deploy: Callable[..., tuple[int, dict[str, Any]]],
) -> None:
    run_dir, v2_manifest, _ = _seed_ssh_run(tmp_path, fleet_file, count=2, paired=True)
    v2_sha = hashlib.sha256(v2_manifest.read_bytes()).hexdigest()
    fleet_file.write_text(
        _paired_fleet_yaml(image=IMAGE, version="1.1.0", manifest_sha=v2_sha, count=2, paired=True)
    )

    status, result = deploy(
        "roll",
        "--fleet",
        str(fleet_file),
        "--run",
        str(run_dir),
        "--release-manifest",
        str(v2_manifest),
        "--skip-signature-check",
        "--allow-outage",
    )

    assert (status, result["status"]) == (2, "invalid_input")
    assert "--allow-outage" in result["errors"][0]["message"]
