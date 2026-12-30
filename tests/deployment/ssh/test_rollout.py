"""Tests for rolling engine upgrades on SSH hosts (`narwhal deploy roll`)."""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import json
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest

from narwhal.config import SLO, EngineContract, EngineSpec, FleetConfig
from narwhal.deployment.pipeline import run_record
from narwhal.deployment.pipeline.deploy_graph import DEPLOY_GRAPH
from narwhal.deployment.spec import fleet_spec
from narwhal.deployment.spec.role_env import write_environment
from narwhal.deployment.ssh import inputs as ssh_inputs
from narwhal.engines.attestation import (
    AttestationDocument,
    EngineIdentity,
    make_attestation,
    sign_attestation,
)
from narwhal.engines.stream import parse_event
from narwhal.fleet import record as action_record
from narwhal.fleet.routers import RouterClient
from narwhal.profiling.calibration import write_build_evidence
from narwhal.profiling.generation import binding_digest
from narwhal.profiling.model import Profile
from narwhal.profiling.store import ProfileStore
from narwhal.provenance import stamp
from narwhal.runtime.control_token import headers
from narwhal.serving.app import create_app
from narwhal.serving.router.routing import NarwhalRouter
from narwhal.types import Role

from ...conftest import ATTESTATION_KEY, CONTRACT, fleet_calibration
from .conftest import ENGINE_KEY, HEALTHY, IMAGE, ROUTER_TOKEN, RUN_ID
from .test_commands import CONFIG, GPU_READ, PAIR, PLATFORM, READS, RELEASE, A, messages

pytestmark = pytest.mark.timeout(20)


@pytest.fixture(autouse=True)
def _warm_provenance() -> None:
    stamp()


NEXT_IMAGE = "ghcr.io/example/engine@sha256:" + "9" * 64
NEXT_IMAGE_ID = "sha256:" + "9" * 64
ORIG_IMAGE_ID = "sha256:" + "3" * 64
STARTED = 1_700_000_000.5
RESTARTED = 1_700_000_100.5
DECODE_FIT = {
    "decode_min_requests": 1,
    "decode_max_requests": 64,
    "decode_min_kv_tokens": 1,
    "decode_max_kv_tokens": 65536,
    "decode_fit_mape": 0.04,
    "decode_cv_mape": 0.05,
}


def _sidecar_url(node: int) -> str:
    return f"http://192.0.2.10:{9000 + node}/v1/attestation"


def _engine_url(node: int) -> str:
    return f"http://192.0.2.10:{8000 + node}"


@functools.lru_cache(maxsize=64)
def _attestation(built: EngineContract, start_s: float) -> dict[str, Any]:
    doc = AttestationDocument(built, dict.fromkeys(built.fields(), "launch"), {"args": []})
    return make_attestation(doc, EngineIdentity(built.engine_version, start_s))


@functools.lru_cache(maxsize=64)
def _generation_digest(built: EngineContract, start_s: float = STARTED) -> str:
    return binding_digest(_attestation(built, start_s))


def _calibration_doc(
    cfg: FleetConfig,
    built: EngineContract,
    engines: Sequence[EngineSpec],
    starts: Mapping[str, float],
    *,
    candidate_deadline_s: float | None = None,
) -> dict[str, Any]:
    iids = [spec.iid for spec in engines]
    generations = {iid: _generation_digest(built, starts[iid]) for iid in iids}
    doc = fleet_calibration(
        dataclasses.replace(cfg, engines=list(engines)),
        dict(starts),
        generations,
        samples=10,
    )
    doc["contract_fingerprint"] = built.fingerprint()
    if candidate_deadline_s is not None:
        doc["candidate_deadline_s"] = candidate_deadline_s
        for group in doc["groups"]:
            group["candidate_deadline_s"] = candidate_deadline_s
    return doc


def _write_profiles(path: Path, builds: Mapping[str, tuple[EngineContract, float]]) -> None:
    store = ProfileStore(path, load=False)
    for iid, (built, start_s) in sorted(builds.items()):
        store.put(
            Profile(
                iid,
                1e-7,
                1e-4,
                0.02,
                1e-4,
                0.01,
                generation_digest=_generation_digest(built, start_s),
                **DECODE_FIT,
            )
        )
    path.with_suffix(".samples.json").write_text(json.dumps({"engines": {}}) + "\n")


class RollHarness:
    """In-process NarwhalRouter, fake engines and host driver for `narwhal deploy roll` tests."""

    def __init__(
        self,
        tmp_path: Path,
        fleet_file: Path,
        *,
        count: int = 4,
        pin: bool = False,
        prefill_nodes: Collection[int] = (1,),
        engine_held: bool = False,
        restart_policy: str = "individual",
    ) -> None:
        self.tmp_path = tmp_path
        self.fleet_file = fleet_file
        self.count = count
        self.pin = pin
        self.prefill_nodes = set(prefill_nodes)
        self.engine_held = engine_held
        self.current_contract = dataclasses.replace(CONTRACT, image_digest=ORIG_IMAGE_ID)
        self.next_contract = dataclasses.replace(
            self.current_contract, engine_version="0.2.0", image_digest=NEXT_IMAGE_ID
        )
        self._write_fleet_yaml(IMAGE)
        loaded = fleet_spec.load(
            self.fleet_file,
            target="ssh",
            environ={},
            manifest=False,
            release_file=tmp_path / "manifest.json",
            signed=False,
        )
        self.base_env = {**fleet_spec.workstation({}), **loaded.env}
        self.run_dir = tmp_path / "runs" / "deploy" / "first-fleet"
        self._write_recorded_run(restart_policy=restart_policy)

        self.live_builds: dict[str, EngineContract] = {
            f"n{n}": self.current_contract for n in range(1, count + 1)
        }
        self.starts: dict[str, float] = {f"n{n}": STARTED for n in range(1, count + 1)}
        self.stopped: set[str] = set()
        self.broken_handoffs: set[tuple[str, str]] = set()
        self.fail_precheck: str | None = None
        self.fail_relaunch: dict[str, str] = {}
        self.fail_copy_profile: set[str] = set()
        self.contract_overrides: dict[str, EngineContract] = {}
        self.next_candidate_deadline_s: float | None = None
        self.events: list[tuple[str, Any]] = []
        self.serving_snapshots: list[tuple[str, list[tuple[str, str, str]]]] = []

        self._start_router(restart_policy=restart_policy)

    def _write_fleet_yaml(self, image: str, extra_launch: Sequence[tuple[str, str]] = ()) -> None:
        nodes = "".join("      - node: node-1\n" for _ in range(1, self.count + 1))
        launch_block = ""
        if extra_launch:
            entries = "".join(
                f"      - name: {k}\n        value: {json.dumps(str(v))}\n" for k, v in extra_launch
            )
            launch_block = f"    launch:\n{entries}"
        manifest_sha = (self.tmp_path / "fleet.yaml").read_text().split('manifestSha256: "')[1]
        manifest_sha = manifest_sha.split('"')[0]
        self.fleet_file.write_text(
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
            f"{launch_block}"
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
            f"      - name: node-1\n"
            f"        destination: deploy@host-a\n"
            f"    router:\n"
            f'      url: "http://192.0.2.10:8000"\n'
            f"    runDir: /home/deploy/narwhal/runs\n"
            f"    modelDir: /srv/models/served-model\n"
            f"    monitoring:\n"
            f"      fleetName: first-fleet\n"
            f"  release:\n"
            f'    version: "1.0.0"\n'
            f'    manifestSha256: "{manifest_sha}"\n'
        )

    def set_next_image(
        self, image: str = NEXT_IMAGE, extra_launch: Sequence[tuple[str, str]] = ()
    ) -> None:
        """Update the fleet YAML to the candidate image (and optional launch overrides)."""
        self._write_fleet_yaml(image, extra_launch=extra_launch)

    def _write_recorded_run(self, *, restart_policy: str) -> None:
        self.run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        computed_inputs = {
            name: {"digest": item.digest, "source": item.source}
            for name, item in ssh_inputs.inputs(self.base_env).items()
        }
        discover_dir = self.run_dir / "stages/discover/fleet/attempt-1"
        (discover_dir / "config").mkdir(mode=0o700, parents=True, exist_ok=True)
        (discover_dir / "discovery").mkdir(mode=0o700, parents=True, exist_ok=True)
        roles = [*(f"engine-{n}" for n in range(1, self.count + 1)), "router"]
        (discover_dir / "config/hosts.local.json").write_text(
            json.dumps(
                {
                    "hosts": [
                        {
                            "id": "node-1",
                            "ssh_env": "NARWHAL_NODE_1_SSH",
                            "password_env": None,
                            "roles": roles,
                        }
                    ]
                }
            )
        )
        derived_env: dict[str, str] = {}
        for n in range(1, self.count + 1):
            derived_env[f"NARWHAL_NODE_{n}_IP"] = "192.0.2.10"
            derived_env[f"NARWHAL_NODE_{n}_URL"] = _engine_url(n)
            derived_env[f"NARWHAL_NODE_{n}_ATTESTATION_URL"] = _sidecar_url(n)
            derived_env[f"NARWHAL_NODE_{n}_ENGINE_IMAGE"] = ORIG_IMAGE_ID
        write_environment(discover_dir / "config/deployment.env", derived_env)
        engines_json = [
            {
                "iid": f"n{n}",
                "url": f"${{NARWHAL_NODE_{n}_URL}}",
                "attestation_url": f"${{NARWHAL_NODE_{n}_ATTESTATION_URL}}",
                "role": "prefill" if n in self.prefill_nodes else "decode",
                **({"pin": True} if self.pin else {}),
            }
            for n in range(1, self.count + 1)
        ]
        base_fleet = {
            "schema": "narwhal.fleet",
            "schema_version": 2,
            "model": "served-model",
            "engines": engines_json,
            "slo": {"ttft_s": 10.0, "tpot_s": 0.125},
            "profiles": {"path": "profiles.json"},
            "recovery": {"engine_restart_policy": restart_policy},
            "engine": {
                "attestation_key_path": "runs/deployment/attestation.key",
                "engine_api_key_env": "NARWHAL_ENGINE_KEY",
            },
        }
        (discover_dir / "config/fleet.json").write_text(json.dumps(base_fleet, indent=2) + "\n")
        (discover_dir / "config/engine-launch.local.json").write_text(
            json.dumps({"schema": "narwhal.engine-launch", "schema_version": 1, "engines": {}})
        )
        for n in range(1, self.count + 1):
            role = f"engine-{n}"
            (discover_dir / f"discovery/{role}-inputs.json").write_text(
                json.dumps({"image": IMAGE, "model_dir": "/srv/models/served-model"})
            )
            (discover_dir / f"discovery/{role}.json").write_text(
                json.dumps({"image_id": ORIG_IMAGE_ID, "model_tree_sha256": "c" * 64})
            )

        images_dir = self.run_dir / "stages/images/node-1/attempt-1"
        images_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        (images_dir / "images.json").write_text(
            json.dumps({"images": {"narwhal-host": "sha256:" + "4" * 64}})
        )

        roles_dir = self.run_dir / "stages/roles/node-1/attempt-1/roles/node-1"
        roles_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_environment(
            roles_dir / ".env.router",
            {"NARWHAL_ROUTER_TOKEN": ROUTER_TOKEN, **derived_env},
        )
        for n in range(1, self.count + 1):
            write_environment(
                roles_dir / f".env.engine-{n}",
                {"NARWHAL_ENGINE_KEY": ENGINE_KEY},
            )

        self.limits_dir = self.run_dir / "stages/fleet-limits/fleet/attempt-1"
        self.limits_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        limits_fleet = {
            **base_fleet,
            "engine_contract": self.current_contract.fields(),
            "profiles": {"path": str(self.limits_dir / "profiles.json")},
            "engine": {
                **base_fleet["engine"],
                "first_token_timeout_s": 5.0,
                "first_token_calibration_path": str(
                    self.limits_dir / "first-token-calibration.json"
                ),
            },
        }
        (self.limits_dir / "fleet.json").write_text(json.dumps(limits_fleet, indent=2) + "\n")

        router_dir = self.run_dir / "stages/router-start/node-1/attempt-1"
        router_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

        def stage_entry(
            stage: str,
            instance: str = "",
            scope: str = "fleet",
            products: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            return {
                "stage": stage,
                "scope": scope,
                "instance": instance,
                "status": "passed",
                "attempt": 1,
                "directory": f"stages/{stage}/{instance or 'fleet'}/attempt-1",
                "definition": DEPLOY_GRAPH.definition(stage),
                "input_digests": {
                    name: computed_inputs[name]["digest"]
                    for name in ("access", "destinations", "discovery")
                    if stage == "discover" and name in computed_inputs
                },
                "outputs": [],
                "live_outputs": [],
                "products": products or {},
                "processes": [],
                "command": None,
                "started_at": 1.0,
                "ended_at": 2.0,
                "failure": None,
                "invalidation": None,
                "jobs": [],
                "job_uids": {},
                "stale_jobs": [],
                "reasons": ["first run"],
                "observed_at": {},
                "reused": None,
            }

        entries = [
            stage_entry("discover"),
            stage_entry("images", "node-1", scope="host"),
            stage_entry("roles", "node-1", scope="host"),
            stage_entry("fleet-limits"),
            stage_entry("router-start", "node-1", scope="router"),
        ]
        for n in range(1, self.count + 1):
            role = f"engine-{n}"
            prep_dir = self.run_dir / f"stages/engine-prepare/{role}/attempt-1"
            prep_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            entries.append(
                stage_entry(
                    "engine-prepare",
                    role,
                    scope="engine",
                    products={
                        "launch": {
                            "host": "node-1",
                            "directory": (
                                f"runs/deploy/{RUN_ID}/stages/engine-prepare/{role}/attempt-1/launch"
                            ),
                            "plan_sha256": "0" * 64,
                        }
                    },
                )
            )
        run_record.write(
            self.run_dir,
            {
                "run_id": RUN_ID,
                "target": "ssh",
                "narwhal_version": "1.0.0",
                "revision": "test",
                "graph_sha256": "sha256:" + "1" * 64,
                "created_at": 1.0,
                "updated_at": 2.0,
                "lock": None,
                "stale_locks": [],
                "inputs": computed_inputs,
                "until": None,
                "stages": {run_record.key(e["stage"], e["instance"]): e for e in entries},
            },
        )

    def _start_router(self, *, restart_policy: str) -> None:
        key_path = self.tmp_path / "attestation.key"
        key_path.write_text(ATTESTATION_KEY + "\n")
        key_path.chmod(0o600)
        specs = [
            EngineSpec(
                f"n{n}",
                _engine_url(n),
                role=Role.PREFILL if n in self.prefill_nodes else Role.DECODE,
                pin=self.pin,
                attestation_url=_sidecar_url(n),
            )
            for n in range(1, self.count + 1)
        ]
        self.profiles_path = self.limits_dir / "profiles.json"
        self.calibration_path = self.limits_dir / "first-token-calibration.json"
        _write_profiles(
            self.profiles_path,
            {spec.iid: (self.current_contract, STARTED) for spec in specs},
        )
        cfg = FleetConfig(
            model="served-model",
            engines=specs,
            slo=SLO(ttft_s=10.0, tpot_s=0.125),
            profiles_path=self.profiles_path,
            first_token_calibration_path=self.calibration_path,
            first_token_timeout_s=5.0,
            engine_contract=self.current_contract,
            attestation_key_path=key_path,
            engine_restart_policy=restart_policy,
            state_path=self.limits_dir / "router-state.json",
        )
        cal_doc = _calibration_doc(cfg, self.current_contract, specs, self.starts)
        self.calibration_path.write_text(json.dumps(cal_doc, indent=2) + "\n")

        engine_transport = httpx.MockTransport(self._handle_engine)
        self.app = create_app(
            cfg,
            journal_path=self.limits_dir / "journal.jsonl",
            lifecycle_transport=engine_transport,
            control_token=ROUTER_TOKEN,
        )
        self.router: NarwhalRouter = self.app.state.router
        self._patch_router_engines(self.router)
        self.router.lifecycle.identities_ready = True
        for spec in specs:
            self.router.lifecycle.process_starts[spec.iid] = STARTED
            self.router.launches[spec.iid] = {"args": []}
        if not self.pin:
            self.router.lifecycle.open_when_ready()

    def _patch_router_engines(self, router: NarwhalRouter) -> None:
        url_to_iid = {_engine_url(n): f"n{n}" for n in range(1, self.count + 1)}

        async def healthy(url: str) -> bool:
            iid = url_to_iid[url.rstrip("/")]
            return iid not in self.stopped

        async def start_handoff(url: str, *args: Any, **kwargs: Any) -> Any:
            iid = url_to_iid[url.rstrip("/")]
            if iid in self.stopped:
                raise httpx.ConnectError(f"{iid} is stopped")

            class _FakeHandoff:
                source = iid

                async def settle(self, *, cancel: bool = False) -> None:
                    return None

                def close(self) -> None:
                    return None

            return _FakeHandoff()

        async def decode_handoff(handoff: Any, url: str, *args: Any, **kwargs: Any):
            dst = url_to_iid[url.rstrip("/")]
            if dst in self.stopped or (handoff.source, dst) in self.broken_handoffs:
                raise httpx.ConnectError(f"handoff {handoff.source}->{dst} failed")
            event = parse_event('data: {"choices": [{"text": "ok"}]}')
            assert event is not None
            yield [event]

        router.engines.healthy = healthy  # type: ignore[method-assign]
        router.engines.start_handoff = start_handoff  # type: ignore[method-assign]
        router.engines.decode_handoff = decode_handoff  # type: ignore[method-assign]

    def _handle_engine(self, request: httpx.Request) -> httpx.Response:
        port = request.url.port or 0
        node = port - 9000 if port >= 9000 else port - 8000
        iid = f"n{node}"
        if iid in self.stopped:
            raise httpx.ConnectError(f"{iid} stopped", request=request)
        built = self.live_builds[iid]
        start_s = self.starts[iid]
        if request.url.path == "/v1/attestation":
            url = str(request.url.copy_with(query=None))
            payload = sign_attestation(
                _attestation(built, start_s),
                ATTESTATION_KEY.encode(),
                request.url.params.get("nonce"),
                url,
                _engine_url(node),
            )
            return httpx.Response(200, json=payload)
        if request.url.path in ("/version", "/server_info"):
            return httpx.Response(200, json={"version": built.engine_version})
        if request.url.path == "/v1/process":
            return httpx.Response(200, json={"process_start_time_seconds": start_s})
        if request.url.path == "/metrics":
            return httpx.Response(200, text=f"process_start_time_seconds {start_s}\n")
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "served-model"}]})
        if request.url.path == "/v1/completions":
            return httpx.Response(200, json={"choices": [{"text": "ok"}]})
        return httpx.Response(200, json={"ok": True})

    def record_serving_state(self, label: str) -> None:
        """Record which engines are active and in placement on the router right now."""
        live = [
            (inst.iid, inst.role.value, self.router.builds.build(inst.iid))
            for inst in self.router.scheduler.live_instances()
        ]
        self.serving_snapshots.append((label, live))

    @contextlib.contextmanager
    def router_client(
        self,
        stage_env: Mapping[str, str],
        urls: Sequence[str],
        token: str,
        timeout_s: float,
        logs: Path,
    ) -> Iterator[RouterClient]:
        """Yield a RouterClient connected directly to the in-process FastAPI router app."""
        transport = httpx.ASGITransport(app=self.app)
        yield RouterClient(
            urls,
            timeout_s=timeout_s,
            headers=headers(token),
            transport=transport,
            retry_s=0,
        )

    def driver_factory(self, *args: Any, **kwargs: Any) -> FakeRollDriver:
        """Test host driver bound to this harness."""
        return FakeRollDriver(self)


class FakeRollDriver:
    """Host driver double that updates the harness's fake engines and real router files."""

    def __init__(self, harness: RollHarness) -> None:
        self.h = harness

    @property
    def engine_held(self) -> bool:
        """Whether the engine holds its own role."""
        return self.h.engine_held

    @property
    def first_token_timeout_s(self) -> float:
        """Configured first-token timeout of the router's fleet file."""
        return self.h.router.cfg.first_token_timeout_s

    def prepare_candidate(self, new_image: str) -> Any:
        """Inspect and precheck the candidate image before any engine drains."""
        from narwhal.deployment.ssh.rollout import CandidatePackage, RollGateError

        self.h.record_serving_state("prepare_candidate")
        self.h.events.append(("prepare_candidate", new_image))
        if self.h.fail_precheck is not None:
            raise RollGateError(self.h.fail_precheck)
        image_id = ORIG_IMAGE_ID if new_image == IMAGE else NEXT_IMAGE_ID
        return CandidatePackage(image=new_image, image_id=image_id)

    def snapshot_router_files(self) -> dict[str, bytes]:
        """Current bytes of the router profile and calibration files."""
        paths = (
            self.h.profiles_path,
            self.h.profiles_path.with_suffix(".samples.json"),
            self.h.calibration_path,
        )
        return {str(p): p.read_bytes() for p in paths}

    def restore_router_files(self, snapshot: Mapping[str, bytes]) -> None:
        """Restore the router's profile and calibration files from a snapshot."""
        self.h.events.append(("restore_router_files", sorted(Path(p).name for p in snapshot)))
        for raw, content in snapshot.items():
            Path(raw).write_bytes(content)

    def relaunch_engine(
        self,
        iid: str,
        *,
        candidate: Any,
        current_contract: EngineContract,
        expected_next: EngineContract | None,
    ) -> EngineContract:
        """Stop the old engine and start the candidate image, checking contract compatibility."""
        from narwhal.deployment.ssh.rollout import RollGateError
        from narwhal.engines.builds import build_problem

        self.h.record_serving_state(f"relaunch:{iid}")
        self.h.events.append(("relaunch", iid))
        if reason := self.h.fail_relaunch.get(iid):
            self.h.stopped.add(iid)
            raise RollGateError(reason)
        contract = self.h.contract_overrides.get(iid, self.h.next_contract)
        self.h.stopped.discard(iid)
        self.h.live_builds[iid] = contract
        self.h.starts[iid] = RESTARTED
        if problem := build_problem(
            current_contract, contract, self.h.router.cfg.attested_fields()
        ):
            raise RollGateError(f"{iid}: {problem}")
        if expected_next is not None and contract != expected_next:
            raise RollGateError(
                f"{iid} attests build {contract.fingerprint()}, "
                f"expected {expected_next.fingerprint()}"
            )
        return contract

    def rollback_engine(self, iid: str) -> None:
        """Restore an engine to the previous current-build launch and sidecar."""
        self.h.events.append(("rollback", iid))
        self.h.stopped.discard(iid)
        self.h.live_builds[iid] = self.h.current_contract
        self.h.starts[iid] = STARTED + 50.0

    def stop_engine(self, iid: str) -> None:
        """Leave a failed engine stopped outside membership when no current peer remains."""
        self.h.events.append(("stop", iid))
        self.h.stopped.add(iid)

    def profile_and_merge(
        self,
        iids: Sequence[str],
        *,
        next_contract: EngineContract,
        copy_from: str | Sequence[str] | None = None,
        paired_peer: str | None = None,
        router_url: str,
    ) -> bool:
        """Write updated measured profiles for `iids` merged with existing fleet profiles."""
        if (
            copy_from is not None
            and paired_peer is None
            and len(iids) == 1
            and iids[0] in self.h.fail_copy_profile
        ):
            self.h.events.append(("profile_copy_miss", tuple(iids), copy_from))
            return False
        tag = "profile_paired" if paired_peer is not None else "profile"
        meta = paired_peer if paired_peer is not None else copy_from
        self.h.events.append((tag, tuple(iids), meta))
        existing = ProfileStore(self.h.profiles_path)
        store = ProfileStore(self.h.profiles_path, load=False)
        for row in existing.all_profiles():
            if row.iid not in iids:
                store.put(row)
        for iid in iids:
            store.put(
                Profile(
                    iid,
                    1e-7,
                    1e-4,
                    0.02,
                    1e-4,
                    0.01,
                    generation_digest=_generation_digest(next_contract, self.h.starts[iid]),
                    **DECODE_FIT,
                )
            )
        return True

    def calibrate_pair(
        self,
        pair_iids: tuple[str, str],
        *,
        next_contract: EngineContract,
        router_url: str,
    ) -> tuple[Path, float]:
        """Write next-build calibration covering the first pair and check the deadline."""
        from narwhal.deployment.ssh.rollout import RollGateError

        self.h.events.append(("calibrate_pair", pair_iids))
        out = self.h.tmp_path / f"cal-{'-'.join(pair_iids)}.json"
        specs = [
            EngineSpec(
                iid,
                _engine_url(int(iid[1:])),
                role=Role.PREFILL if idx == 0 else Role.DECODE,
                pin=self.h.pin,
                attestation_url=_sidecar_url(int(iid[1:])),
            )
            for idx, iid in enumerate(pair_iids)
        ]
        doc = _calibration_doc(
            self.h.router.cfg,
            next_contract,
            specs,
            self.h.starts,
            candidate_deadline_s=self.h.next_candidate_deadline_s,
        )
        out.write_text(json.dumps(doc, indent=2) + "\n")
        candidate_s = float(doc["candidate_deadline_s"])
        limit_s = self.first_token_timeout_s
        if candidate_s >= limit_s:
            raise RollGateError(
                f"next build calibration candidate {candidate_s:g}s is not below "
                f"engine.first_token_timeout_s {limit_s:g}s"
            )
        write_build_evidence(self.h.calibration_path, doc)
        return out, candidate_s

    def calibrate_peer_step(
        self,
        upgraded_specs: Sequence[EngineSpec],
        *,
        base_cal: Path,
        pairs_with: str | None,
        final: bool,
        next_contract: EngineContract,
        router_url: str,
    ) -> tuple[Path, float | None]:
        """Record one incremental calibration step (with an optional drained peer)."""
        from narwhal.deployment.ssh.rollout import RollGateError

        self.h.record_serving_state(f"calibrate_step:{pairs_with or 'final'}")
        self.h.events.append(
            ("calibrate_peer_step", tuple(s.iid for s in upgraded_specs), pairs_with, final)
        )
        out = self.h.tmp_path / f"cal-step-{len(self.h.events)}.json"
        if not final:
            out.write_text('{"status": "incomplete"}\n')
            return out, None
        doc = _calibration_doc(
            self.h.router.cfg,
            next_contract,
            upgraded_specs,
            self.h.starts,
            candidate_deadline_s=self.h.next_candidate_deadline_s,
        )
        out.write_text(json.dumps(doc, indent=2) + "\n")
        candidate_s = float(doc["candidate_deadline_s"])
        limit_s = self.first_token_timeout_s
        if candidate_s >= limit_s:
            raise RollGateError(
                f"next build calibration candidate {candidate_s:g}s is not below "
                f"engine.first_token_timeout_s {limit_s:g}s"
            )
        write_build_evidence(self.h.calibration_path, doc)
        return out, candidate_s

    def prepare_peer_readmit(self, iid: str, *, target_role: str, force: bool = False) -> None:
        """Record engine-side opposite-role preparation before router readmission."""
        self.h.events.append(("prepare_peer_readmit", iid, target_role, force))

    def promote_router_files(
        self, next_contract: EngineContract, new_image: str, image_id: str
    ) -> None:
        """Promote the next build in first-token-calibration.json and fleet.json."""
        from narwhal.profiling.calibration import promote_build_evidence

        self.h.events.append(("promote_router_files", next_contract.fingerprint(), new_image))
        promote_build_evidence(self.h.calibration_path, next_contract.fingerprint())
        fleet_doc = json.loads((self.h.limits_dir / "fleet.json").read_text())
        fleet_doc["engine_contract"] = next_contract.fields()
        (self.h.limits_dir / "fleet.json").write_text(json.dumps(fleet_doc, indent=2) + "\n")
        promoted_file = self.h.run_dir / "roll" / "promoted.json"
        promoted_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        promoted_file.write_text(
            json.dumps(
                {
                    "image": new_image,
                    "image_id": image_id,
                    "contract_fingerprint": next_contract.fingerprint(),
                },
                indent=2,
            )
            + "\n"
        )


def _install_harness(monkeypatch: pytest.MonkeyPatch, harness: RollHarness) -> None:
    from narwhal.deployment.ssh import rollout

    monkeypatch.setattr(rollout, "open_router_client", harness.router_client)
    monkeypatch.setattr(rollout, "SSHHostDriver", harness.driver_factory)


def _assert_same_build_pair_always_serving(
    snapshots: Sequence[tuple[str, list[tuple[str, str, str]]]],
) -> None:
    for label, live in snapshots:
        by_build: dict[str, set[str]] = {}
        for _, role, build in live:
            by_build.setdefault(build, set()).add(role)
        assert any({"prefill", "decode"} <= roles for roles in by_build.values()), (
            f"no same-build (prefill, decode) pair serving at {label}: {live}"
        )


def test_roll_replaces_engines_one_at_a_time_keeping_both_roles_serving(
    tmp_path: Path,
    fleet_file: Path,
    deploy: Callable[..., tuple[int, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = RollHarness(tmp_path, fleet_file, count=6)
    harness.set_next_image(NEXT_IMAGE)
    _install_harness(monkeypatch, harness)

    status, result = deploy("roll", "--fleet", str(fleet_file), "--run", str(harness.run_dir))

    assert (status, result["status"]) == (0, "success"), result
    data = result["data"]
    assert data["promoted"] is True
    assert data["current_build"] == harness.next_contract.fingerprint()
    assert data["next_build"] is None
    assert len(data["order"]) == 6
    assert set(data["replaced"]) == {f"n{n}" for n in range(1, 7)}
    assert data["rolled_back"] == []
    assert harness.router.builds.current == harness.next_contract
    assert harness.router.builds.next is None
    assert set(harness.router.membership.ids) == {f"n{n}" for n in range(1, 7)}
    _assert_same_build_pair_always_serving(harness.serving_snapshots)
    logged = [
        json.loads(line)
        for line in action_record.path(harness.run_dir).read_text().splitlines()
        if line.strip()
    ]
    assert len(logged) == 1
    assert logged[0]["action"] == "roll"
    assert logged[0]["promoted"] is True


def test_roll_drains_and_refreshes_each_next_peer_when_engine_holds_roles(
    tmp_path: Path,
    fleet_file: Path,
    deploy: Callable[..., tuple[int, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = RollHarness(tmp_path, fleet_file, count=6, prefill_nodes=(1, 2), engine_held=True)
    harness.set_next_image(NEXT_IMAGE)
    _install_harness(monkeypatch, harness)

    status, result = deploy("roll", "--fleet", str(fleet_file), "--run", str(harness.run_dir))

    assert (status, result["status"]) == (0, "success"), result
    assert result["data"]["promoted"] is True
    assert set(result["data"]["replaced"]) == {f"n{n}" for n in range(1, 7)}
    prepared = [event for event in harness.events if event[0] == "prepare_peer_readmit"]
    assert len(prepared) == 14
    _assert_same_build_pair_always_serving(harness.serving_snapshots)


@pytest.mark.parametrize(
    ("count", "pin", "prefill_nodes"),
    [
        (6, False, (1, 2, 3, 4)),
        (6, False, (1, 2)),
        (5, True, (1, 2, 3)),
        (5, True, (1, 2)),
    ],
    ids=["6-unpinned-4p2d", "6-unpinned-2p4d", "5-pinned-3p2d", "5-pinned-2p3d"],
)
def test_roll_keeps_serving_pair_across_prefill_heavy_and_pinned_five_engine_splits(
    tmp_path: Path,
    fleet_file: Path,
    deploy: Callable[..., tuple[int, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    count: int,
    pin: bool,
    prefill_nodes: tuple[int, ...],
) -> None:
    harness = RollHarness(tmp_path, fleet_file, count=count, pin=pin, prefill_nodes=prefill_nodes)
    for n in range(1, count + 1):
        role = Role.PREFILL if n in prefill_nodes else Role.DECODE
        harness.router.monitor.instances[f"n{n}"].role = role
    harness.set_next_image(NEXT_IMAGE)
    _install_harness(monkeypatch, harness)

    status, result = deploy("roll", "--fleet", str(fleet_file), "--run", str(harness.run_dir))

    assert (status, result["status"]) == (0, "success"), result
    assert result["data"]["promoted"] is True
    _assert_same_build_pair_always_serving(harness.serving_snapshots)


@pytest.mark.parametrize(
    ("case", "expected_code", "expected_text"),
    [
        ("kubernetes_stop_after", 2, "--stop-after"),
        ("stop_after_1", 2, "--stop-after"),
        ("unrecorded_standby", 2, "router-start[node-3] has not passed"),
        ("whole_wave", 1, "whole_wave"),
        ("unchanged_image", 1, "already runs"),
        ("non_image_change", 1, "only spec.engines.image"),
        ("three_engines", 1, "at least 5"),
        ("four_engines", 1, "at least 5"),
        ("five_unpinned", 1, "at least 6 unpinned"),
        ("single_pinned_prefill", 1, "two prefill"),
        ("precheck_fails", 1, "missing connector package"),
    ],
)
def test_roll_refuses_incompatible_fleets_and_non_image_changes_before_draining(
    tmp_path: Path,
    fleet_file: Path,
    deploy: Callable[..., tuple[int, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    expected_code: int,
    expected_text: str,
) -> None:
    count = (
        3
        if case == "three_engines"
        else 4
        if case == "four_engines"
        else 5
        if case == "five_unpinned"
        else 6
    )
    pin = case == "single_pinned_prefill"
    policy = "whole_wave" if case == "whole_wave" else "individual"
    harness = RollHarness(
        tmp_path,
        fleet_file,
        count=count,
        pin=pin,
        prefill_nodes=(1,),
        restart_policy=policy,
    )
    if case == "unchanged_image":
        harness.set_next_image(IMAGE)
    elif case == "non_image_change":
        harness.set_next_image(NEXT_IMAGE, extra_launch=[("NARWHAL_KV_CACHE_DTYPE", "fp8")])
    else:
        harness.set_next_image(NEXT_IMAGE)
    if case == "unrecorded_standby":
        text = fleet_file.read_text().replace(
            "    router:\n",
            "      - name: node-3\n        destination: deploy@host-c\n    router:\n",
        )
        fleet_file.write_text(text.replace("    runDir:", PAIR + "    runDir:"))
    if case == "kubernetes_stop_after":
        text = fleet_file.read_text().replace(
            "  name: fleet\n", "  name: fleet\n  namespace: narwhal\n"
        )
        fleet_file.write_text(text)
    if case == "precheck_fails":
        harness.fail_precheck = "engine-1: runtime check failed: missing connector package"
    _install_harness(monkeypatch, harness)

    extra_args: tuple[str, ...] = ()
    if case == "kubernetes_stop_after":
        extra_args = ("--target", "kubernetes", "--stop-after", "2")
    elif case == "stop_after_1":
        extra_args = ("--stop-after", "1")

    status, result = deploy(
        "roll", "--fleet", str(fleet_file), "--run", str(harness.run_dir), *extra_args
    )

    assert status == expected_code, result
    assert any(expected_text in msg for msg in messages(result)), messages(result)
    assert not [e for e in harness.events if e[0] == "relaunch"]
    assert set(harness.router.membership.ids) == {f"n{n}" for n in range(1, count + 1)}


@pytest.mark.parametrize(
    ("failure_kind", "expected_reason"),
    [
        ("contract_geometry", "contract.kv_heads"),
        ("deadline_exceeded", "first_token_timeout_s"),
        ("pair_handoff_failed", "fabric"),
    ],
)
def test_roll_rolls_back_first_pair_when_compatibility_or_deadline_check_fails(
    tmp_path: Path,
    fleet_file: Path,
    deploy: Callable[..., tuple[int, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    failure_kind: str,
    expected_reason: str,
) -> None:
    harness = RollHarness(tmp_path, fleet_file, count=6)
    harness.set_next_image(NEXT_IMAGE)
    if failure_kind == "contract_geometry":
        bad = dataclasses.replace(
            harness.next_contract, kv_heads=harness.current_contract.kv_heads + 2
        )
        for n in range(1, 7):
            harness.contract_overrides[f"n{n}"] = bad
    elif failure_kind == "deadline_exceeded":
        harness.next_candidate_deadline_s = 6.5
    elif failure_kind == "pair_handoff_failed":
        for n1 in range(1, 7):
            for n2 in range(1, 7):
                if n1 != n2:
                    harness.broken_handoffs.add((f"n{n1}", f"n{n2}"))
    _install_harness(monkeypatch, harness)

    if failure_kind == "pair_handoff_failed":
        orig_patch = harness._patch_router_engines

        def selective_patch(router: NarwhalRouter) -> None:
            orig_patch(router)
            base_decode = router.engines.decode_handoff

            async def decode_handoff(handoff: Any, url: str, *args: Any, **kwargs: Any):
                port = httpx.URL(url).port or 0
                dst = f"n{port - 8000}"
                if harness.live_builds[dst] == harness.next_contract:
                    raise httpx.ConnectError("next build KV handoff failed")
                harness.broken_handoffs.clear()
                async for item in base_decode(handoff, url, *args, **kwargs):
                    yield item

            router.engines.decode_handoff = decode_handoff  # type: ignore[method-assign]

        selective_patch(harness.router)

    status, result = deploy("roll", "--fleet", str(fleet_file), "--run", str(harness.run_dir))

    assert (status, result["status"]) == (1, "failed_gate"), result
    assert any(expected_reason in msg for msg in messages(result)), messages(result)
    assert harness.router.builds.current == harness.current_contract
    assert harness.router.builds.next is None
    assert set(harness.router.membership.ids) == {f"n{n}" for n in range(1, 7)}
    assert all(harness.live_builds[f"n{n}"] == harness.current_contract for n in range(1, 7))
    cal = json.loads(harness.calibration_path.read_text())
    assert "builds" not in cal


def test_roll_stops_after_requested_count_and_resumes_to_promotion(
    tmp_path: Path,
    fleet_file: Path,
    deploy: Callable[..., tuple[int, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = RollHarness(tmp_path, fleet_file, count=6)
    harness.set_next_image(NEXT_IMAGE)
    _install_harness(monkeypatch, harness)

    status, first = deploy(
        "roll",
        "--fleet",
        str(fleet_file),
        "--run",
        str(harness.run_dir),
        "--stop-after",
        "2",
    )

    assert (status, first["status"]) == (0, "success"), first
    assert first["data"]["promoted"] is False
    assert len(first["data"]["replaced"]) == 2
    assert harness.router.builds.next == harness.next_contract
    assert len(harness.router.builds.on_next) == 2
    assert set(harness.router.membership.ids) == {f"n{n}" for n in range(1, 7)}

    status, second = deploy("roll", "--fleet", str(fleet_file), "--run", str(harness.run_dir))

    assert (status, second["status"]) == (0, "success"), second
    assert second["data"]["promoted"] is True
    assert set(second["data"]["replaced"]) == {f"n{n}" for n in range(1, 7)}
    assert harness.router.builds.current == harness.next_contract
    assert harness.router.builds.next is None
    _assert_same_build_pair_always_serving(harness.serving_snapshots)


def test_roll_stops_and_recovers_remaining_fleet_when_later_engine_fails(
    tmp_path: Path,
    fleet_file: Path,
    deploy: Callable[..., tuple[int, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = RollHarness(tmp_path, fleet_file, count=6)
    harness.set_next_image(NEXT_IMAGE)
    _install_harness(monkeypatch, harness)

    status, first = deploy(
        "roll",
        "--fleet",
        str(fleet_file),
        "--run",
        str(harness.run_dir),
        "--stop-after",
        "2",
    )
    assert status == 0, first
    remaining = [iid for iid in first["data"]["order"] if iid not in first["data"]["replaced"]]
    third = remaining[0]
    harness.fail_relaunch[third] = f"{third}: container health probe timed out"

    status, failed = deploy("roll", "--fleet", str(fleet_file), "--run", str(harness.run_dir))

    assert (status, failed["status"]) == (1, "failed_gate"), failed
    assert any("container health probe timed out" in msg for msg in messages(failed))
    assert set(harness.router.membership.ids) == {f"n{n}" for n in range(1, 7)}
    assert len(harness.router.builds.on_next) == 2
    _assert_same_build_pair_always_serving(
        [
            (
                "after_failed_third",
                [
                    (inst.iid, inst.role.value, harness.router.builds.build(inst.iid))
                    for inst in harness.router.scheduler.live_instances()
                ],
            )
        ]
    )

    harness.fail_relaunch.pop(third)
    last_engine = remaining[-1]
    harness.fail_relaunch[last_engine] = f"{last_engine}: image probe failed"

    status, failed_last = deploy("roll", "--fleet", str(fleet_file), "--run", str(harness.run_dir))

    assert (status, failed_last["status"]) == (1, "failed_gate"), failed_last
    assert any("image probe failed" in msg for msg in messages(failed_last))
    assert last_engine in harness.stopped
    assert set(harness.router.membership.ids) == {f"n{n}" for n in range(1, 7)} - {last_engine}
    assert len(harness.router.builds.on_next) == 5

    harness.fail_relaunch.pop(last_engine)
    status, recovered = deploy("roll", "--fleet", str(fleet_file), "--run", str(harness.run_dir))

    assert (status, recovered["status"]) == (0, "success"), recovered
    assert recovered["data"]["promoted"] is True
    assert set(harness.router.membership.ids) == {f"n{n}" for n in range(1, 7)}
    assert harness.router.builds.current == harness.next_contract
    assert harness.router.builds.next is None


def test_roll_promotes_calibration_and_allows_reverting_to_previous_image(
    tmp_path: Path,
    fleet_file: Path,
    deploy: Callable[..., tuple[int, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = RollHarness(tmp_path, fleet_file, count=5, pin=True, prefill_nodes=(1, 2, 3))
    harness.set_next_image(NEXT_IMAGE)
    _install_harness(monkeypatch, harness)

    status, forward = deploy("roll", "--fleet", str(fleet_file), "--run", str(harness.run_dir))
    assert (status, forward["status"]) == (0, "success"), forward
    assert forward["data"]["previous_image"] == IMAGE
    cal_after_forward = json.loads(harness.calibration_path.read_text())
    assert cal_after_forward["contract_fingerprint"] == harness.next_contract.fingerprint()

    promoted_contract = json.loads((harness.limits_dir / "fleet.json").read_text())[
        "engine_contract"
    ]
    harness.next_contract = harness.current_contract
    harness.current_contract = EngineContract(**promoted_contract)
    harness.set_next_image(IMAGE)
    status, reverted = deploy("roll", "--fleet", str(fleet_file), "--run", str(harness.run_dir))

    assert (status, reverted["status"]) == (0, "success"), reverted
    assert reverted["data"]["promoted"] is True
    assert reverted["data"]["previous_image"] == NEXT_IMAGE
    assert harness.router.builds.current == harness.next_contract


def test_roll_resumes_from_drained_calibration_peer_and_interrupted_phase1_leave(
    tmp_path: Path,
    fleet_file: Path,
    deploy: Callable[..., tuple[int, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from narwhal.fleet import actions

    harness = RollHarness(tmp_path, fleet_file, count=6, prefill_nodes=(1, 2), engine_held=True)
    harness.set_next_image(NEXT_IMAGE)
    _install_harness(monkeypatch, harness)

    with harness.router_client(
        {}, ["http://192.0.2.10:8000"], ROUTER_TOKEN, 5.0, tmp_path
    ) as client:
        left = asyncio.run(actions.leave_engine(client, "n1", timeout_s=5.0))
        assert left["outcome"] == "ok", left

    status, paused = deploy(
        "roll",
        "--fleet",
        str(fleet_file),
        "--run",
        str(harness.run_dir),
        "--stop-after",
        "2",
    )
    assert (status, paused["status"]) == (0, "success"), paused
    upgraded_peer = paused["data"]["replaced"][0]

    from narwhal.types import Request

    resident_req = Request("in-flight-on-peer", 16)
    harness.router.monitor.dispatched(upgraded_peer, resident_req)
    with harness.router_client(
        {}, ["http://192.0.2.10:8000"], ROUTER_TOKEN, 5.0, tmp_path
    ) as client:
        started_drain = asyncio.run(
            actions.drain(client, [upgraded_peer], deadline_s=60.0, wait=False, timeout_s=5.0)
        )
        assert started_drain["outcome"] == "ok", started_drain
        life = asyncio.run(actions.lifecycle(client, 1e12))
        assert life["engines"][upgraded_peer]["state"] == "draining"
        assert life["engines"][upgraded_peer]["old_process_start"] is not None

    orig_status = actions.status
    status_calls = 0

    async def release_resident_after_first_status(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal status_calls
        status_calls += 1
        doc = await orig_status(*args, **kwargs)
        if status_calls == 1:
            harness.router.monitor.finished(upgraded_peer, resident_req.rid)
            harness.router.lifecycle.refresh()
        return doc

    monkeypatch.setattr(actions, "status", release_resident_after_first_status)

    status, finished = deploy("roll", "--fleet", str(fleet_file), "--run", str(harness.run_dir))
    assert (status, finished["status"]) == (0, "success"), finished
    assert finished["data"]["promoted"] is True
    assert set(harness.router.membership.ids) == {f"n{n}" for n in range(1, 7)}


def test_roll_refuses_resuming_four_engine_fleet_when_peer_drain_cannot_keep_pair_serving(
    tmp_path: Path,
    fleet_file: Path,
    deploy: Callable[..., tuple[int, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = RollHarness(tmp_path, fleet_file, count=4)
    harness.set_next_image(NEXT_IMAGE)
    harness.router.builds.accept(harness.next_contract, ["n1", "n2", "n3", "n4"])
    harness.router.builds.record("n1", harness.next_contract)
    harness.router.builds.record("n2", harness.next_contract)
    harness.router.monitor.instances["n1"].role = Role.PREFILL
    harness.router.monitor.instances["n2"].role = Role.DECODE
    harness.router.monitor.instances["n3"].role = Role.PREFILL
    harness.router.monitor.instances["n4"].role = Role.DECODE
    _install_harness(monkeypatch, harness)

    status, refused = deploy("roll", "--fleet", str(fleet_file), "--run", str(harness.run_dir))

    assert (status, refused["status"]) == (1, "failed_gate"), refused
    assert any("peer calibration" in msg for msg in messages(refused)), messages(refused)


def test_ssh_host_driver_accepts_new_image_with_same_cache_layout_and_refuses_changed_layers(
    tmp_path: Path, fleet_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import base64

    from narwhal.deployment import remote
    from narwhal.deployment.attestation_contract.capture import PUBLISHED
    from narwhal.deployment.capacity import cache_groups
    from narwhal.deployment.pipeline.commands import stage_limit
    from narwhal.deployment.ssh.rollout import CandidatePackage, RollGateError, SSHHostDriver
    from narwhal.deployment.ssh.target import deployment as stage_run
    from narwhal.files import digest as file_digest

    harness = RollHarness(tmp_path, fleet_file, count=6)
    rank_layers = [{"layer": "0", "page_bytes": 2048, "kv_heads": 8}]
    recorded_geom = {"kind": cache_groups.CACHE_LAYOUT, "ranks": [{"layers": rank_layers}]}
    groups_dir = harness.run_dir / "stages/cache-groups/fleet/attempt-1"
    groups_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    (groups_dir / cache_groups.EVIDENCE).write_text(
        json.dumps({"engines": {"engine-1": {"geometry": recorded_geom}}})
    )
    record = run_record.read(harness.run_dir)
    record["stages"]["cache-groups"] = {
        **record["stages"]["discover"],
        "stage": "cache-groups",
        "directory": "stages/cache-groups/fleet/attempt-1",
        "input_digests": {},
    }

    roles_dir = tmp_path / "cand-roles"
    (roles_dir / "node-1").mkdir(mode=0o700, parents=True)
    launch_doc = {
        "accelerator": "NVIDIA B200",
        "tensor_parallel_size": 1,
        "gpu_visibility_env": "CUDA_VISIBLE_DEVICES",
        "runtime": {"backend": "vllm"},
        "transfer": {"transport": "ucx_tcp"},
    }
    launch_file = roles_dir / "node-1" / "engine-launch.engine-1.json"
    launch_file.write_text(json.dumps(launch_doc))
    (roles_dir / "node-1" / ".env.engine-1").write_text(
        "export NARWHAL_NODE_1_ATTESTATION_URL='http://192.0.2.11:9001/v1/attestation'\n"
    )
    candidate = CandidatePackage(
        image=NEXT_IMAGE,
        image_id=NEXT_IMAGE_ID,
        roles_dir=roles_dir,
        launches={"engine-1": launch_doc},
        observations={"engine-1": {"image_id": NEXT_IMAGE_ID, "model_sha256": "m" * 64}},
    )
    deployment = stage_run.Deployment(harness.run_dir, harness.base_env)
    stage_env, remote_dir, _ = deployment.recorded_package()
    loaded_fleet = stage_run.read_json(harness.limits_dir / "fleet.json")
    specs_by_id = {spec.iid: spec for spec in harness.router.cfg.engines}
    driver = SSHHostDriver(
        deployment,
        record,
        stage_env,
        remote_dir,
        tmp_path / "roll-attempt",
        "t1",
        specs_by_id,
        loaded_fleet,
    )

    active_layers: list[dict[str, Any]] = list(rank_layers)

    def emit_line(name: str, payload: dict[str, Any]) -> str:
        raw = base64.b64encode(json.dumps(payload).encode()).decode()
        return f"{remote.FILE}{name} {raw}\n"

    def fake_ssh_run(host: Any, stage: str, operation: str, script: str, **kwargs: Any) -> str:
        assert stage_limit(driver.stage_env, stage) > 0
        lines = [f"{remote.STATUS}0\n"]
        if "prepare and check" in operation:
            lines.append(emit_line("launch.json", {"image": NEXT_IMAGE_ID}))
            lines.append(emit_line("checked.json", {"ok": True}))
        elif "start and probe" in operation:
            lines.append(
                emit_line(
                    "container-start.json",
                    {"container_id": "c" * 64, "started_at": "2026-12-22T00:00:00Z"},
                )
            )
        elif "cache layout" in operation:
            lines.append(
                emit_line(
                    "cache-layout.json",
                    {
                        "schema_version": 1,
                        "sizing": cache_groups.LAYOUT_SIZING,
                        "image": NEXT_IMAGE_ID,
                        "model_config_sha256": "m" * 64,
                        "launch_config_sha256": file_digest(launch_file),
                        "plan_sha256": "p" * 64,
                        "ranks": [{"rank": 0, "layers": list(active_layers)}],
                    },
                )
            )
        elif "capture engine-1 attestation" in operation:
            from narwhal.contracts import ATTESTATION, versioned

            att = versioned(
                ATTESTATION,
                {
                    "contract": harness.next_contract.fields(),
                    "sources": dict.fromkeys(harness.next_contract.fields(), "probe"),
                },
            )
            lines.append(emit_line(PUBLISHED, {"attempt": "attempt-1"}))
            lines.append(emit_line("attestation/engine-attestation.json", att))
        return "".join(lines)

    class FakeSupervisor:
        def name(self, unit: str) -> str:
            return f"narwhal-{driver.run_id}-{unit}"

        def discard(self, unit: str) -> bool:
            return True

        def start(self, *args: Any, **kwargs: Any) -> Any:
            return None

    monkeypatch.setattr(driver.ssh, "run", fake_ssh_run)
    monkeypatch.setattr(
        deployment.supervised,
        "supervisor",
        lambda ssh, host, stage, run_id: (
            stage_limit(driver.stage_env, stage),
            FakeSupervisor(),
        )[1],
    )
    monkeypatch.setattr(deployment.supervised, "home", lambda ssh, host, stage: "/root")
    monkeypatch.setattr(
        deployment.supervised,
        "wait",
        lambda shell, host, stage, url, limit, rdir: stage_limit(driver.stage_env, stage),
    )

    reunched = driver.relaunch_engine(
        "n1",
        candidate=candidate,
        current_contract=harness.current_contract,
        expected_next=None,
    )
    assert reunched == harness.next_contract

    active_layers[:] = [{"layer": "0", "page_bytes": 4096, "kv_heads": 8}]
    with pytest.raises(RollGateError, match="cache layout geometry differs"):
        driver.relaunch_engine(
            "n1",
            candidate=candidate,
            current_contract=harness.current_contract,
            expected_next=None,
        )


def test_deploy_plan_with_changed_image_still_plans_restart_from_discover(
    tmp_path: Path,
    fleet_file: Path,
    deploy: Callable[..., tuple[int, dict[str, Any]]],
    write_record: Callable[..., Path],
    entry: Callable[..., dict[str, Any]],
    fp: Any,
    answer: Callable[..., None],
    round_trip: Callable[..., str],
    smi: Callable[..., str],
) -> None:
    harness = RollHarness(tmp_path, fleet_file, count=6)
    computed_inputs = {
        name: {"digest": item.digest, "source": item.source}
        for name, item in ssh_inputs.inputs(harness.base_env).items()
    }
    plan_run = write_record(
        {
            **entry("discover", scope="fleet"),
            "definition": DEPLOY_GRAPH.definition("discover"),
            "input_digests": {
                name: computed_inputs[name]["digest"]
                for name in ("access", "destinations", "discovery")
            },
        },
        directory=tmp_path / "plan-run",
        inputs=computed_inputs,
    )
    harness.set_next_image(NEXT_IMAGE)
    fp.register(["ssh", fp.any(), fp.regex(GPU_READ)], stdout=smi(), occurrences=READS)
    answer(round_trip(HEALTHY), destination=A)
    answer(CONFIG, destination=A)
    answer(PLATFORM, destination=A)

    status, result = deploy(
        "plan",
        "--fleet",
        str(fleet_file),
        "--run",
        str(plan_run),
        *RELEASE,
    )

    assert (status, result["status"]) == (0, "success"), result
    stages = {row["stage"]: row for row in result["data"]["stages"]}
    assert stages["discover"]["runs"] is True
    assert any("discovery" in reason for reason in stages["discover"]["reasons"])


def test_ssh_host_driver_calibrate_pair_normalizes_pool_minimums_and_checks_stage_limits(
    tmp_path: Path, fleet_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import base64

    from narwhal.deployment import remote
    from narwhal.deployment.pipeline.commands import stage_limit
    from narwhal.deployment.ssh.rollout import SSHHostDriver
    from narwhal.deployment.ssh.target import deployment as stage_run

    harness = RollHarness(tmp_path, fleet_file, count=8)
    deployment = stage_run.Deployment(harness.run_dir, harness.base_env)
    record = run_record.read(harness.run_dir)
    stage_env, remote_dir, _ = deployment.recorded_package()
    loaded_fleet = stage_run.read_json(harness.limits_dir / "fleet.json")
    loaded_fleet["controller"] = {"min_prefill": 2, "min_decode": 2, "opening_prefill": 3}
    specs_by_id = {spec.iid: spec for spec in harness.router.cfg.engines}
    driver = SSHHostDriver(
        deployment,
        record,
        stage_env,
        remote_dir,
        tmp_path / "roll-attempt",
        "t-min",
        specs_by_id,
        loaded_fleet,
    )
    uploaded: dict[str, bytes] = {}

    def fake_ssh_run(host: Any, stage: str, operation: str, script: str, **kwargs: Any) -> str:
        assert stage_limit(driver.stage_env, stage) > 0
        if payload := kwargs.get("payload"):
            uploaded[operation] = Path(payload).read_bytes()
            return ""
        pair_specs = [specs_by_id["n1"], specs_by_id["n2"]]
        cal_doc = _calibration_doc(
            harness.router.cfg, harness.next_contract, pair_specs, harness.starts
        )
        raw = base64.b64encode(json.dumps(cal_doc).encode()).decode()
        return f"{remote.STATUS}0\n{remote.FILE}calibration.json {raw}\n"

    monkeypatch.setattr(driver.ssh, "run", fake_ssh_run)

    _, candidate_s = driver.calibrate_pair(
        ("n1", "n2"),
        next_contract=harness.next_contract,
        router_url="http://192.0.2.10:8000",
    )

    assert candidate_s < driver.first_token_timeout_s
    fleet_bytes = uploaded["replace fleet.json"]
    subset_path = tmp_path / "uploaded-pair-fleet.json"
    subset_path.write_bytes(fleet_bytes)
    loaded_subset = FleetConfig.load(subset_path)
    assert [spec.iid for spec in loaded_subset.engines] == ["n1", "n2"]


def test_ssh_host_driver_profile_and_merge_copies_profile_when_target_already_in_profiles_json(
    tmp_path: Path, fleet_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shlex

    from narwhal.deployment import remote
    from narwhal.deployment.pipeline.commands import stage_limit
    from narwhal.deployment.ssh.rollout import SSHHostDriver
    from narwhal.deployment.ssh.target import deployment as stage_run
    from narwhal.profiling.probe import cli as profile_cli
    from narwhal.profiling.probe import offline as profile_offline
    from narwhal.profiling.store import measured_evidence

    harness = RollHarness(tmp_path, fleet_file, count=6, prefill_nodes=(1, 2), engine_held=True)
    sglang_contract = EngineContract(
        engine_version="0.5.10",
        image_digest=ORIG_IMAGE_ID,
        transfer_version="0.3.9",
        connector="mooncake",
        model_architecture="Qwen3ForCausalLM",
        model_dtype="bfloat16",
        kv_heads=8,
        head_size=128,
        hidden_layers=64,
        attention_backend="fa3",
        kv_cache_dtype="bfloat16",
        speculative_config="none",
        enforce_handshake_compat=None,
    )
    next_sglang = dataclasses.replace(sglang_contract, image_digest=NEXT_IMAGE_ID)
    for iid in ("n1", "n2"):
        harness.live_builds[iid] = next_sglang
        harness.starts[iid] = RESTARTED
    for iid in ("n3", "n4", "n5", "n6"):
        harness.live_builds[iid] = sglang_contract
        harness.starts[iid] = STARTED
    remote_root = tmp_path / "remote-host"
    deployment = stage_run.Deployment(harness.run_dir, harness.base_env)
    record = run_record.read(harness.run_dir)
    stage_env, remote_dir, _ = deployment.recorded_package()
    loaded_fleet = stage_run.read_json(harness.limits_dir / "fleet.json")
    loaded_fleet["engine"]["backend"] = "sglang"
    loaded_fleet["engine"]["connector"] = "mooncake"
    loaded_fleet["engine_contract"] = sglang_contract.fields()
    specs_by_id = {spec.iid: spec for spec in harness.router.cfg.engines}
    driver = SSHHostDriver(
        deployment,
        record,
        stage_env,
        remote_dir,
        tmp_path / "roll-sglang",
        "t-copy",
        specs_by_id,
        loaded_fleet,
    )
    remote_base = remote_root / remote_dir
    remote_limits = remote_base / driver.remote_limits
    remote_limits.mkdir(mode=0o700, parents=True, exist_ok=True)

    def seed_store(path: Path, entries: Mapping[str, tuple[EngineContract, float]]) -> None:
        store = ProfileStore(path, load=False)
        engines_ev: dict[str, Any] = {}
        for iid, (built, start_s) in entries.items():
            att = _attestation(built, start_s)
            prof = Profile(
                iid,
                1e-7,
                1e-4,
                0.02,
                1e-4,
                0.01,
                generation_digest=binding_digest(att),
                **DECODE_FIT,
            )
            store.put(prof)
            engines_ev[iid] = {
                "profile": dataclasses.asdict(prof),
                "generation_evidence": att,
                "prefill": [[1024, 0.05], [4096, 0.2]],
            }
        path.with_suffix(".samples.json").write_text(
            json.dumps({"method_version": 3, "engines": engines_ev}, indent=2) + "\n"
        )

    old_src = remote_limits / "seed-old.json"
    pair_src = remote_limits / "seed-pair.json"
    seed_store(old_src, {f"n{n}": (sglang_contract, STARTED) for n in range(1, 7)})
    seed_store(pair_src, {"n1": (next_sglang, RESTARTED), "n2": (next_sglang, RESTARTED)})
    merged_init = remote_limits / "profiles.json"
    assert (
        profile_offline.merge_profiles(
            [old_src, pair_src], merged_init, {f"n{n}" for n in range(1, 7)}
        )
        == 0
    )
    for item in remote_limits.iterdir():
        if item.is_file():
            (harness.limits_dir / item.name).write_bytes(item.read_bytes())

    harness.live_builds["n3"] = next_sglang
    harness.starts["n3"] = RESTARTED + 10.0

    def fake_replace(ssh: Any, host: Any, stage: str, source: Path, target: str) -> None:
        assert stage_limit(driver.stage_env, stage) > 0
        dst = remote_root / target
        dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        dst.write_bytes(source.read_bytes())

    def fake_ssh_run(host: Any, stage: str, op: str, script: str, **kwargs: Any) -> str:
        import subprocess

        assert stage_limit(driver.stage_env, stage) > 0
        script_adapted = script.replace(
            f"cd {shlex.quote(remote_dir)}", f"cd {shlex.quote(str(remote_base))}"
        )
        subprocess.run(["bash", "-euo", "pipefail", "-c", script_adapted], check=True)
        return ""

    orig_copy = profile_offline.copy_profile

    async def copy_with_transport(
        cfg: FleetConfig, source: str, target: str, output_path: Path
    ) -> int:
        return await orig_copy(
            cfg,
            source,
            target,
            output_path,
            transport=httpx.MockTransport(harness._handle_engine),
        )

    monkeypatch.setattr(remote, "replace", fake_replace)
    monkeypatch.setattr(driver.ssh, "run", fake_ssh_run)
    monkeypatch.setattr(profile_cli, "copy_profile", copy_with_transport)
    monkeypatch.setenv("NARWHAL_ENGINE_KEY", ENGINE_KEY)

    def fake_host_step(
        host: Any,
        role: str | None,
        operation: str,
        command: str,
        out_dir: Path,
        *,
        stage: str = "roll",
        returns: Mapping[str, str] | None = None,
        on_failure: str = "",
        gpus: str | None = None,
    ) -> str:
        assert stage_limit(driver.stage_env, stage) > 0
        out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        clean = command.strip()
        if clean.startswith("{") and clean.endswith("}"):
            clean = clean[1:-1].strip().rstrip(";").strip()
        parts = [part.strip() for part in clean.split("&&")]
        for part in parts:
            argv = shlex.split(part)
            if argv[0] == "narwhal-profile":
                old_cwd = Path.cwd()
                try:
                    import os

                    os.chdir(remote_base)
                    rc = profile_cli.main(argv[1:])
                finally:
                    os.chdir(old_cwd)
                assert rc == 0
            elif argv[0] == "mv":
                src_p = remote_base / argv[2]
                dst_p = remote_base / argv[3]
                src_p.replace(dst_p)
        for name, rel in (returns or {}).items():
            dst_file = out_dir / name
            dst_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            dst_file.write_bytes((remote_base / rel).read_bytes())
        return ""

    monkeypatch.setattr(driver, "_run_host_step", fake_host_step)

    driver.profile_and_merge(
        ("n3",),
        next_contract=next_sglang,
        copy_from="n1",
        router_url="http://192.0.2.10:8000",
    )

    updated = ProfileStore(harness.profiles_path)
    n3_prof = updated.get("n3")
    assert n3_prof is not None
    assert n3_prof.generation_digest == _generation_digest(next_sglang, harness.starts["n3"])
    evidence, problems = measured_evidence(harness.profiles_path.with_suffix(".samples.json"))
    assert problems == []
    assert "n3" in evidence


def test_roll_rolls_back_phase2_step_on_remote_timeout_during_peer_readmit_prep(
    tmp_path: Path,
    fleet_file: Path,
    deploy: Callable[..., tuple[int, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from narwhal.deployment.pipeline.commands import RemoteTimeout

    harness = RollHarness(tmp_path, fleet_file, count=6, prefill_nodes=(1, 2), engine_held=True)
    harness.set_next_image(NEXT_IMAGE)
    _install_harness(monkeypatch, harness)
    orig_factory = harness.driver_factory

    def timeout_driver_factory(*args: Any, **kwargs: Any) -> FakeRollDriver:
        drv = orig_factory(*args, **kwargs)

        def fail_peer_readmit(iid: str, *, target_role: str) -> None:
            raise RemoteTimeout("node-1", "roll", f"prepare {iid}", tmp_path / "t.log", 60.0)

        drv.prepare_peer_readmit = fail_peer_readmit  # type: ignore[method-assign]
        return drv

    monkeypatch.setattr("narwhal.deployment.ssh.rollout.SSHHostDriver", timeout_driver_factory)

    status, result = deploy("roll", "--fleet", str(fleet_file), "--run", str(harness.run_dir))

    assert (status, result["status"]) == (1, "failed_gate"), result
    assert set(harness.router.membership.ids) == {f"n{n}" for n in range(1, 7)}


def test_roll_skips_draining_pinned_same_role_peers_during_incremental_calibration(
    tmp_path: Path,
    fleet_file: Path,
    deploy: Callable[..., tuple[int, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = RollHarness(
        tmp_path, fleet_file, count=5, pin=True, prefill_nodes=(1, 2, 3), engine_held=True
    )
    harness.set_next_image(NEXT_IMAGE)
    _install_harness(monkeypatch, harness)

    status, result = deploy("roll", "--fleet", str(fleet_file), "--run", str(harness.run_dir))

    assert (status, result["status"]) == (0, "success"), result
    prepared = [event for event in harness.events if event[0] == "prepare_peer_readmit"]
    assert [(event[1], event[2]) for event in prepared] == [
        ("n4", "decode"),
        ("n4", "decode"),
        ("n5", "decode"),
    ]
    _assert_same_build_pair_always_serving(harness.serving_snapshots)


def test_roll_refreshes_live_roles_after_first_pair_when_controller_switched_current_roles(
    tmp_path: Path,
    fleet_file: Path,
    deploy: Callable[..., tuple[int, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = RollHarness(tmp_path, fleet_file, count=6, prefill_nodes=(1, 6))
    for n in range(1, 7):
        iid = f"n{n}"
        role = Role.PREFILL if n in (1, 6) else Role.DECODE
        harness.router.monitor.instances[iid].role = role
    harness.set_next_image(NEXT_IMAGE)
    _install_harness(monkeypatch, harness)

    orig_driver_factory = harness.driver_factory

    def switching_driver_factory(*args: Any, **kwargs: Any) -> FakeRollDriver:
        drv = orig_driver_factory(*args, **kwargs)
        orig_cal_pair = drv.calibrate_pair

        def cal_pair_with_role_move(
            pair_iids: tuple[str, str], *, next_contract: EngineContract, router_url: str
        ) -> tuple[Path, float]:
            harness.router.monitor.instances["n6"].role = Role.DECODE
            harness.router.monitor.instances["n3"].role = Role.PREFILL
            return orig_cal_pair(pair_iids, next_contract=next_contract, router_url=router_url)

        drv.calibrate_pair = cal_pair_with_role_move  # type: ignore[method-assign]
        return drv

    monkeypatch.setattr("narwhal.deployment.ssh.rollout.SSHHostDriver", switching_driver_factory)

    status, result = deploy("roll", "--fleet", str(fleet_file), "--run", str(harness.run_dir))

    assert (status, result["status"]) == (0, "success"), result
    _assert_same_build_pair_always_serving(harness.serving_snapshots)
    for label, live in harness.serving_snapshots:
        if not label.startswith("relaunch:"):
            continue
        cur_roles = [role for _, role, build in live if build == "current"]
        if len(cur_roles) >= 2:
            assert {"prefill", "decode"} <= set(cur_roles), (
                f"current lost a role while {len(cur_roles)} engines remained at {label}: {live}"
            )


@pytest.mark.parametrize(
    ("case", "launch_record", "checked_doc", "needle"),
    [
        (
            "cuda_ipc_cache_on",
            {
                "gpu_ids": ["0"],
                "transfer": {"transport": "ucx_tcp", "gpu_tls": "cuda"},
                "environment": {"CUDA_VISIBLE_DEVICES": "0,1,2,3,4,5"},
                "runtime": {"backend": "vllm", "environment": {}},
            },
            None,
            "UCX_CUDA_IPC_CACHE",
        ),
        (
            "trtllm_cuda_ipc_cache_on",
            {
                "gpu_ids": ["0"],
                "transfer": {"transport": "ucx_tcp", "gpu_tls": "cuda"},
                "environment": {"CUDA_VISIBLE_DEVICES": "0,1,2,3,4,5"},
                "runtime": {"backend": "trtllm", "environment": {"UCX_CUDA_IPC_CACHE": "y"}},
            },
            None,
            "UCX_CUDA_IPC_CACHE",
        ),
        (
            "vllm_old_ucx_checked_false",
            {
                "gpu_ids": ["0"],
                "transfer": {"transport": "ucx_tcp", "gpu_tls": "cuda"},
                "environment": {"CUDA_VISIBLE_DEVICES": "0,1,2,3,4,5"},
                "runtime": {"backend": "vllm", "environment": {"UCX_CUDA_IPC_CACHE": "n"}},
            },
            {"ucx_version": "1.21.0", "peer_release": False},
            "UCX 1.22",
        ),
        (
            "sglang_nvlink_intra",
            {
                "gpu_ids": ["0"],
                "transfer": {"transport": "ucx_tcp", "gpu_tls": "cuda"},
                "environment": {
                    "CUDA_VISIBLE_DEVICES": "0,1,2,3,4,5",
                    "MOONCAKE_PROTOCOL": "nvlink_intra",
                    "MC_INTRANODE_NVLINK": "1",
                },
                "runtime": {"backend": "sglang", "environment": {}},
            },
            None,
            "MOONCAKE_PROTOCOL",
        ),
    ],
)
def test_roll_refuses_colocated_engines_that_keep_stopped_peer_gpu_memory_before_draining(
    tmp_path: Path,
    fleet_file: Path,
    deploy: Callable[..., tuple[int, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    launch_record: dict[str, Any],
    checked_doc: dict[str, Any] | None,
    needle: str,
) -> None:
    harness = RollHarness(tmp_path, fleet_file, count=6, prefill_nodes=(1, 2))
    backend = launch_record["runtime"]["backend"]
    if backend != "vllm":
        fleet_doc = json.loads((harness.limits_dir / "fleet.json").read_text())
        fleet_doc["engine"]["backend"] = backend
        (harness.limits_dir / "fleet.json").write_text(json.dumps(fleet_doc, indent=2) + "\n")
    roles_node_dir = harness.run_dir / "stages/roles/node-1/attempt-1/roles/node-1"
    for n in range(1, 7):
        (roles_node_dir / f"engine-launch.engine-{n}.json").write_text(
            json.dumps(launch_record, indent=2) + "\n"
        )
    if checked_doc is not None:
        check_dir = harness.run_dir / "stages/engine-check/engine-1/attempt-1"
        check_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        (check_dir / "checked.json").write_text(json.dumps(checked_doc) + "\n")
        rec_path = harness.run_dir / run_record.RECORD
        rec = json.loads(rec_path.read_text())
        rec["stages"][run_record.key("engine-check", "engine-1")] = {
            **rec["stages"][run_record.key("engine-prepare", "engine-1")],
            "stage": "engine-check",
            "definition": DEPLOY_GRAPH.definition("engine-check"),
            "directory": "stages/engine-check/engine-1/attempt-1",
            "products": {},
        }
        rec_path.write_text(json.dumps(rec, indent=2) + "\n")
    harness.set_next_image(NEXT_IMAGE)
    _install_harness(monkeypatch, harness)

    status, result = deploy("roll", "--fleet", str(fleet_file), "--run", str(harness.run_dir))

    assert (status, result["status"]) == (1, "failed_gate"), (case, result)
    assert any(needle in msg for msg in messages(result)), (case, messages(result))
    assert harness.events == []


def test_roll_allows_colocated_engines_when_peer_memory_release_is_configured(
    tmp_path: Path,
    fleet_file: Path,
    deploy: Callable[..., tuple[int, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = RollHarness(tmp_path, fleet_file, count=6, prefill_nodes=(1, 2))
    roles_node_dir = harness.run_dir / "stages/roles/node-1/attempt-1/roles/node-1"
    for n in range(1, 7):
        (roles_node_dir / f"engine-launch.engine-{n}.json").write_text(
            json.dumps(
                {
                    "gpu_ids": [str(n - 1)],
                    "transfer": {"transport": "ucx_tcp", "gpu_tls": "cuda"},
                    "environment": {"CUDA_VISIBLE_DEVICES": "0,1,2,3,4,5"},
                    "runtime": {"backend": "vllm", "environment": {"UCX_CUDA_IPC_CACHE": "n"}},
                }
            )
            + "\n"
        )
    harness.set_next_image(NEXT_IMAGE)
    _install_harness(monkeypatch, harness)

    status, result = deploy("roll", "--fleet", str(fleet_file), "--run", str(harness.run_dir))

    assert (status, result["status"]) == (0, "success"), result


def test_ssh_host_driver_prepare_candidate_refuses_candidate_image_without_peer_release(
    tmp_path: Path,
    fleet_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from narwhal.deployment import remote
    from narwhal.deployment.pipeline.commands import stage_limit
    from narwhal.deployment.provision import discovery, images
    from narwhal.deployment.ssh.rollout import RollGateError, SSHHostDriver
    from narwhal.deployment.ssh.target import deployment as stage_run

    harness = RollHarness(tmp_path, fleet_file, count=6, prefill_nodes=(1, 2))
    discover_dir = harness.run_dir / "stages/discover/fleet/attempt-1"
    (discover_dir / "config/hosts.local.json").write_text(
        json.dumps(
            {
                "hosts": [
                    {
                        "id": "node-1",
                        "ssh_env": "NARWHAL_NODE_1_SSH",
                        "password_env": None,
                        "roles": ["engine-1", "router"],
                    },
                    {
                        "id": "node-2",
                        "ssh_env": "NARWHAL_NODE_2_SSH",
                        "password_env": None,
                        "roles": [f"engine-{n}" for n in range(2, 7)],
                    },
                ]
            }
        )
    )
    for n in range(1, 7):
        (discover_dir / f"discovery/engine-{n}.json").write_text(
            json.dumps(
                {
                    "image_id": ORIG_IMAGE_ID,
                    "model_sha256": "m" * 64,
                    "model_tree_sha256": "c" * 64,
                }
            )
        )
    multi_host_env = {
        "NARWHAL_SSH_HOST_NAMES": json.dumps(
            {"deploy@host-a": "node-1", "deploy@host-b": "node-2"}
        ),
        **{f"NARWHAL_NODE_{n}_SSH": "deploy@host-b" for n in range(2, 7)},
    }
    base_env = {**harness.base_env, **multi_host_env}
    deployment = stage_run.Deployment(harness.run_dir, base_env)
    record = run_record.read(harness.run_dir)
    stage_env, remote_dir, _ = deployment.recorded_package()
    stage_env = {**stage_env, **multi_host_env}
    loaded_fleet = stage_run.read_json(harness.limits_dir / "fleet.json")
    specs_by_id = {spec.iid: spec for spec in harness.router.cfg.engines}
    driver = SSHHostDriver(
        deployment,
        record,
        stage_env,
        remote_dir,
        tmp_path / "roll-precheck",
        "t-pre",
        specs_by_id,
        loaded_fleet,
    )

    monkeypatch.setattr(deployment, "live_container", lambda host, gpus=None: None)
    monkeypatch.setattr(
        driver.ssh,
        "run",
        lambda host, stage, op, script, **kw: (
            stage_limit(driver.stage_env, stage),
            f"{NEXT_IMAGE_ID}\n",
        )[1],
    )
    monkeypatch.setattr(
        remote.ImageShell,
        "run",
        lambda self, host, stage, op, cmd, **kw: (
            stage_limit(driver.stage_env, stage),
            json.dumps({"image_id": NEXT_IMAGE_ID, "model_sha256": "m" * 64}),
        )[1],
    )
    monkeypatch.setattr(
        discovery,
        "build_records",
        lambda hosts, env, obs, disc: (
            {"engines": [], "engine": {"backend": "vllm"}},
            {"engines": {f"engine-{n}": {} for n in range(1, 7)}},
            {},
            {},
        ),
    )

    def fake_write_roles(hosts: Any, env: Any, cand_roles: Path, rel: str) -> None:
        for host in hosts:
            host_dir = cand_roles / host.id
            host_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            for role in host.roles:
                if role.startswith("engine-"):
                    (host_dir / f".env.{role}").write_text("export A=1\n")
                    (host_dir / f"engine-launch.{role}.json").write_text("{}\n")
            for helper_file in ("runtime.py", "cache_capture_hook.py"):
                (host_dir / helper_file).write_text("# stub\n")

    monkeypatch.setattr(images, "write_roles", fake_write_roles)
    monkeypatch.setattr(remote, "replace", lambda *a, **kw: None)

    def fake_remote_run(ssh: Any, step: remote.Step, out_dir: Path) -> str:
        assert stage_limit(driver.stage_env, step.stage) > 0
        assert step.returns is not None
        assert "checked.json" in step.returns
        assert step.returns["checked.json"].endswith("/launch/checked.json")
        # A single-engine host (`node-1`) sets `ipc_peers = False`, so `checked.json`
        # reports `peer_release: True` even on UCX < 1.22; only colocated `node-2` exposes it.
        peer_release = step.host.id == "node-1"
        (out_dir / "checked.json").write_text(
            json.dumps({"ucx_version": "1.21.0", "peer_release": peer_release}) + "\n"
        )
        return ""

    monkeypatch.setattr(remote, "run", fake_remote_run)

    with pytest.raises(RollGateError, match=r"UCX 1\.22"):
        driver.prepare_candidate(NEXT_IMAGE)


def _install_busy_engine_held_roles(
    monkeypatch: pytest.MonkeyPatch,
    harness: RollHarness,
) -> dict[str, Role]:
    """Attach real `EngineHeldRoles` state, Mooncake session epochs, and busy decode traffic."""
    import asyncio

    from narwhal.engines.builds import NEXT
    from narwhal.engines.role_switch import EngineHeldRoles
    from narwhal.engines.validation import can_consume
    from narwhal.fleet import actions as fleet_actions
    from narwhal.runtime.transfer_refresh import refresh_consumers
    from narwhal.types import Phase, Request

    router = harness.router
    live_engine_roles: dict[str, Role] = {}
    producer_sessions: dict[str, int] = {}
    consumer_sessions: dict[str, dict[str, int]] = {}

    def record_engine_role(url: str, role: Role) -> bool:
        key = url.rstrip("/")
        if live_engine_roles.get(key) == role:
            return False
        live_engine_roles[key] = role
        if role is Role.PREFILL:
            producer_sessions[key] = producer_sessions.get(key, 0) + 1
        else:
            consumer_sessions[key] = {}
        return True

    class _FakeSglangRoles(EngineHeldRoles):
        requires_idle = True

        async def role(self, client: httpx.AsyncClient, base: str) -> Role | None:
            return live_engine_roles.get(base.rstrip("/"))

        async def change_role(
            self,
            client: httpx.AsyncClient,
            base: str,
            role: Role,
            launch: Mapping[str, Any] | None,
            *,
            wait_releases: bool = False,
        ) -> bool:
            return record_engine_role(base, role)

    switcher = _FakeSglangRoles()
    router.role_switch = switcher
    router.scheduler.availability.roles_bound = True
    router.scheduler.switch_requires_idle = True
    router.scheduler.on_flip = router._begin_switch
    router.scheduler.stale_handoff = router.stale_handoff

    async def init_roles() -> None:
        ordered = sorted(
            router.membership.specs,
            key=lambda s: router.monitor.instances[s.iid].role is not Role.PREFILL,
        )
        async with httpx.AsyncClient() as client:
            for spec in ordered:
                target = router.monitor.instances[spec.iid].role
                opposite = Role.DECODE if target is Role.PREFILL else Role.PREFILL
                live_engine_roles[spec.url.rstrip("/")] = opposite
                await switcher.switch(client, spec.url, target)

    asyncio.run(init_roles())

    url_by_iid = {f"n{n}": _engine_url(n).rstrip("/") for n in range(1, harness.count + 1)}
    iid_by_url = {url: iid for iid, url in url_by_iid.items()}
    orig_decode_handoff = router.engines.decode_handoff

    async def decode_handoff_checking_session(handoff: Any, url: str, *args: Any, **kwargs: Any):
        src_url = url_by_iid[handoff.source]
        dst_url = url.rstrip("/")
        dst_iid = iid_by_url[dst_url]
        current_epoch = producer_sessions.get(src_url, 0)
        seen = consumer_sessions.setdefault(dst_url, {}).setdefault(src_url, current_epoch)
        if seen != current_epoch:
            raise httpx.ConnectError(
                f"stale producer session {handoff.source}->{dst_iid}: {seen} != {current_epoch}"
            )
        async for batch in orig_decode_handoff(handoff, url, *args, **kwargs):
            yield batch

    router.engines.decode_handoff = decode_handoff_checking_session  # type: ignore[method-assign]

    async def tick_traffic_and_refresh() -> None:
        instances = router.monitor.instances
        live = router.scheduler.live_instances()
        next_prefills = [
            inst
            for inst in live
            if inst.role is Role.PREFILL and router.builds.build(inst.iid) == NEXT
        ]
        next_decodes = [
            inst
            for inst in live
            if inst.role is Role.DECODE and router.builds.build(inst.iid) == NEXT
        ]
        live_decode_ids = {inst.iid for inst in next_decodes}
        for iid, inst in instances.items():
            if (
                iid not in live_decode_ids
                or iid == router.transfer_refresh.held
                or iid in router.scheduler.draining
                or iid in router.scheduler.availability.switching
            ):
                inst.decode.pop("steady-next-req", None)
        for dec in next_decodes:
            fresh_producers = [
                pre for pre in next_prefills if not router.stale_handoff(pre.iid, dec.iid)
            ]
            if fresh_producers and dec.iid != router.transfer_refresh.held:
                for pre in fresh_producers:
                    src_url, dst_url = url_by_iid[pre.iid], url_by_iid[dec.iid]
                    current_epoch = producer_sessions.get(src_url, 0)
                    seen = consumer_sessions.setdefault(dst_url, {}).setdefault(
                        src_url, current_epoch
                    )
                    assert seen == current_epoch, (
                        f"router routed stale session {pre.iid}->{dec.iid}: "
                        f"{seen} != {current_epoch}"
                    )
                    router.note_handoff(pre.iid, dec.iid)
                dec.decode["steady-next-req"] = Request(
                    "steady-next-req",
                    128,
                    phase=Phase.DECODE,
                    prefill_instance=fresh_producers[0].iid,
                )
            else:
                dec.decode.pop("steady-next-req", None)
        refresh_consumers(router)
        if router.transfer_refresh.tasks:
            await asyncio.gather(*list(router.transfer_refresh.tasks))

    orig_drain = fleet_actions.drain
    orig_leave = fleet_actions.leave_engine
    orig_readmit = fleet_actions.readmit

    async def drain_with_monitor_tick(
        client: RouterClient,
        engines: list[str],
        *,
        deadline_s: float = 300.0,
        wait: bool = False,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        for iid in engines:
            router.monitor.instances[iid].decode.pop("steady-next-req", None)
        doc = await orig_drain(
            client, engines, deadline_s=deadline_s, wait=wait, timeout_s=timeout_s
        )
        await tick_traffic_and_refresh()
        return doc

    async def leave_with_monitor_tick(
        client: RouterClient,
        iid: str,
        *,
        deadline_s: float = 300.0,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        if iid in router.monitor.instances:
            router.monitor.instances[iid].decode.pop("steady-next-req", None)
        doc = await orig_leave(client, iid, deadline_s=deadline_s, timeout_s=timeout_s)
        await tick_traffic_and_refresh()
        return doc

    async def readmit_with_monitor_tick(
        client: RouterClient, engines: list[str], *, timeout_s: float = 30.0
    ) -> dict[str, Any]:
        await tick_traffic_and_refresh()
        doc = await orig_readmit(client, engines, timeout_s=timeout_s)
        await tick_traffic_and_refresh()
        return doc

    monkeypatch.setattr(fleet_actions, "drain", drain_with_monitor_tick)
    monkeypatch.setattr(fleet_actions, "leave_engine", leave_with_monitor_tick)
    monkeypatch.setattr(fleet_actions, "readmit", readmit_with_monitor_tick)
    monkeypatch.setattr("narwhal.deployment.ssh.rollout.READMIT_POLL_S", 0.01)

    orig_factory = harness.driver_factory

    def engine_held_driver_factory(*args: Any, **kwargs: Any) -> FakeRollDriver:
        drv = orig_factory(*args, **kwargs)
        orig_relaunch = drv.relaunch_engine
        orig_cal_pair = drv.calibrate_pair
        orig_cal_step = drv.calibrate_peer_step
        orig_profile = drv.profile_and_merge
        orig_prep = drv.prepare_peer_readmit

        def relaunch_as_prefill(iid: str, **kw: Any) -> EngineContract:
            contract = orig_relaunch(iid, **kw)
            live_engine_roles[url_by_iid[iid]] = Role.DECODE
            record_engine_role(url_by_iid[iid], Role.PREFILL)
            return contract

        def calibrate_initial_pair(
            pair_iids: tuple[str, str],
            *,
            next_contract: EngineContract,
            router_url: str,
        ) -> tuple[Path, float]:
            record_engine_role(url_by_iid[pair_iids[0]], Role.DECODE)
            record_engine_role(url_by_iid[pair_iids[0]], Role.PREFILL)
            record_engine_role(url_by_iid[pair_iids[1]], Role.DECODE)
            return orig_cal_pair(
                pair_iids,
                next_contract=next_contract,
                router_url=router_url,
            )

        def profile_rotating_paired_peer(
            iids: Sequence[str],
            *,
            next_contract: EngineContract,
            copy_from: str | Sequence[str] | None = None,
            paired_peer: str | None = None,
            router_url: str,
        ) -> bool:
            ok = orig_profile(
                iids,
                next_contract=next_contract,
                copy_from=copy_from,
                paired_peer=paired_peer,
                router_url=router_url,
            )
            if ok and paired_peer is not None:
                prior = live_engine_roles[url_by_iid[paired_peer]]
                other = Role.DECODE if prior is Role.PREFILL else Role.PREFILL
                record_engine_role(url_by_iid[paired_peer], other)
                record_engine_role(url_by_iid[paired_peer], prior)
            return ok

        def calibrate_flipping_unpinned_peers(
            upgraded_specs: Sequence[EngineSpec],
            *,
            base_cal: Path,
            pairs_with: str | None,
            final: bool,
            next_contract: EngineContract,
            router_url: str,
        ) -> tuple[Path, float | None]:
            spec_by_id = {s.iid: s for s in upgraded_specs}
            peer_id = pairs_with
            if peer_id is None and len(upgraded_specs) >= 2:
                # Final calibration step measures the last drained peer against the joining engine.
                drained = [s.iid for s in upgraded_specs[:-1] if s.iid in router.scheduler.draining]
                peer_id = drained[0] if drained else None
            if peer_id is not None:
                peer_spec = spec_by_id[peer_id]
                peer_url = url_by_iid[peer_id]
                if live_engine_roles.get(peer_url) is Role.PREFILL and can_consume(peer_spec):
                    # Unpinned prefill peers switch prefill -> decode -> prefill during calibration.
                    record_engine_role(peer_url, Role.DECODE)
                    record_engine_role(peer_url, Role.PREFILL)
            return orig_cal_step(
                upgraded_specs,
                base_cal=base_cal,
                pairs_with=pairs_with,
                final=final,
                next_contract=next_contract,
                router_url=router_url,
            )

        def flip_peer_role(iid: str, *, target_role: str, force: bool = False) -> None:
            orig_prep(iid, target_role=target_role, force=force)
            opposite = Role.DECODE if target_role == "prefill" else Role.PREFILL
            record_engine_role(url_by_iid[iid], opposite)

        drv.relaunch_engine = relaunch_as_prefill  # type: ignore[method-assign]
        drv.calibrate_pair = calibrate_initial_pair  # type: ignore[method-assign]
        drv.profile_and_merge = profile_rotating_paired_peer  # type: ignore[method-assign]
        drv.calibrate_peer_step = calibrate_flipping_unpinned_peers  # type: ignore[method-assign]
        drv.prepare_peer_readmit = flip_peer_role  # type: ignore[method-assign]
        return drv

    monkeypatch.setattr("narwhal.deployment.ssh.rollout.SSHHostDriver", engine_held_driver_factory)
    return live_engine_roles


@pytest.mark.parametrize(
    ("count", "pin", "prefill_nodes"),
    [
        (6, False, (1, 2)),
        (5, True, (1, 2, 3)),
    ],
    ids=["unpinned-6", "pinned-5-3p2d"],
)
def test_roll_refreshes_busy_engine_held_peers_without_stalling_sole_next_decode(
    tmp_path: Path,
    fleet_file: Path,
    deploy: Callable[..., tuple[int, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    count: int,
    pin: bool,
    prefill_nodes: tuple[int, ...],
) -> None:
    harness = RollHarness(
        tmp_path, fleet_file, count=count, pin=pin, prefill_nodes=prefill_nodes, engine_held=True
    )
    harness.set_next_image(NEXT_IMAGE)
    _install_harness(monkeypatch, harness)
    _install_busy_engine_held_roles(monkeypatch, harness)

    status, result = deploy(
        "roll",
        "--fleet",
        str(fleet_file),
        "--run",
        str(harness.run_dir),
        "--timeout",
        "2.0",
    )

    assert (status, result["status"]) == (0, "success"), result
    assert result["data"]["promoted"] is True
    prepared = [event for event in harness.events if event[0] == "prepare_peer_readmit"]
    if pin:
        assert [(e[1], e[2]) for e in prepared] == [
            ("n4", "decode"),
            ("n4", "decode"),
            ("n5", "decode"),
        ]
    else:
        assert any(e[2] == "prefill" for e in prepared)
        assert any(e[2] == "decode" for e in prepared)
    profile_events = [
        (event[1][0], event[2])
        for event in harness.events
        if event[0] == "profile" and len(event[1]) == 1
    ]
    join_roles = {
        step["engine"]: step["role"]
        for step in result["data"]["steps"]
        if step.get("phase") == "join"
    }
    first_pair = result["data"]["steps"][2]["engines"]
    pair_role = {first_pair[0]: "prefill", first_pair[1]: "decode"}
    for iid, copy_sources in profile_events:
        assert isinstance(copy_sources, tuple)
        assert copy_sources[0] in pair_role
        assert pair_role[copy_sources[0]] == join_roles[iid]
        assert set(pair_role) <= set(copy_sources)


@pytest.mark.parametrize(
    ("count", "pin", "prefill_nodes", "miss_iid"),
    [
        (6, False, (1, 2), "n5"),
        (5, True, (1, 2, 3), "n5"),
    ],
    ids=["unpinned-6-miss", "pinned-5-3p2d-miss"],
)
def test_roll_falls_back_to_drained_peer_paired_profiling_when_copy_from_kv_capacity_differs(
    tmp_path: Path,
    fleet_file: Path,
    deploy: Callable[..., tuple[int, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    count: int,
    pin: bool,
    prefill_nodes: tuple[int, ...],
    miss_iid: str,
) -> None:
    harness = RollHarness(
        tmp_path, fleet_file, count=count, pin=pin, prefill_nodes=prefill_nodes, engine_held=True
    )
    # In the 5-engine pinned case, n5 (decode) has only pinned prefill peers (n1, n2); when n5
    # falls back to live paired profiling with n1 while n4 is idle, n1 must force-refresh too.
    harness.fail_copy_profile.add(miss_iid)
    harness.set_next_image(NEXT_IMAGE)
    _install_harness(monkeypatch, harness)
    if not pin:
        _install_busy_engine_held_roles(monkeypatch, harness)

    status, result = deploy(
        "roll",
        "--fleet",
        str(fleet_file),
        "--run",
        str(harness.run_dir),
        "--timeout",
        "2.0",
    )

    assert (status, result["status"]) == (0, "success"), result
    assert result["data"]["promoted"] is True
    misses = [e for e in harness.events if e[0] == "profile_copy_miss"]
    paired = [e for e in harness.events if e[0] == "profile_paired"]
    assert [e[1] for e in misses] == [(miss_iid,)]
    assert len(paired) == 1
    assert paired[0][1] == (miss_iid,)
    paired_peer = paired[0][2]
    assert isinstance(paired_peer, str)
    if pin:
        forced = [e for e in harness.events if e[0] == "prepare_peer_readmit" and e[3] is True]
        assert forced == [("prepare_peer_readmit", paired_peer, "prefill", True)]


def test_ssh_host_driver_profile_and_merge_retries_other_copy_sources_and_falls_back_to_paired(
    tmp_path: Path,
    fleet_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shlex
    import subprocess

    from narwhal.deployment import remote
    from narwhal.deployment.pipeline.commands import stage_limit
    from narwhal.deployment.ssh.rollout import SSHHostDriver
    from narwhal.deployment.ssh.target import deployment as stage_run
    from narwhal.profiling.probe import cli as profile_cli
    from narwhal.profiling.probe import offline as profile_offline

    harness = RollHarness(tmp_path, fleet_file, count=6, prefill_nodes=(1, 2), engine_held=True)
    sglang_contract = dataclasses.replace(
        harness.current_contract,
        connector="mooncake",
        kv_role="",
        transfer_mode="",
        connector_version=0,
        cross_layers_blocks=None,
        hybrid_kv_cache_manager=None,
        enforce_handshake_compat=None,
    )
    next_sglang = dataclasses.replace(
        sglang_contract, engine_version="0.2.0", image_digest=NEXT_IMAGE_ID
    )
    fleet_doc = json.loads((harness.limits_dir / "fleet.json").read_text())
    fleet_doc["engine"]["backend"] = "sglang"
    fleet_doc["engine"]["connector"] = "mooncake"
    fleet_doc["engine_contract"] = sglang_contract.fields()
    (harness.limits_dir / "fleet.json").write_text(json.dumps(fleet_doc, indent=2) + "\n")
    roles_node = harness.run_dir / "stages/roles/node-1/attempt-1/roles/node-1"
    (roles_node / "profiling-limits.json").write_text(
        json.dumps({"engines": {f"n{n}": {"max_sequences": 64} for n in range(1, 7)}}) + "\n"
    )

    deployment = stage_run.Deployment(harness.run_dir, harness.base_env)
    record = run_record.read(harness.run_dir)
    stage_env, remote_dir, _ = deployment.recorded_package()
    loaded_fleet = stage_run.read_json(harness.limits_dir / "fleet.json")
    specs_by_id = {spec.iid: spec for spec in harness.router.cfg.engines}
    driver = SSHHostDriver(
        deployment,
        record,
        stage_env,
        remote_dir,
        tmp_path / "roll-copy-fallback",
        "t-fb",
        specs_by_id,
        loaded_fleet,
    )

    remote_root = tmp_path / "remote-fb"
    remote_base = remote_root / remote_dir
    remote_limits = remote_base / driver.remote_limits
    remote_limits.mkdir(mode=0o700, parents=True, exist_ok=True)
    kv_caps = {"n1": 777_216, "n2": 777_152, "n3": 777_216, "n4": 777_088}

    def seed_store(path: Path, entries: Mapping[str, tuple[EngineContract, float]]) -> None:
        store = ProfileStore(path, load=False)
        engines_ev: dict[str, Any] = {}
        for iid, (built, start_s) in sorted(entries.items()):
            att = _attestation(built, start_s)
            prof = Profile(
                iid,
                1e-7,
                1e-4,
                0.02,
                1e-4,
                0.01,
                generation_digest=binding_digest(att),
                kv_capacity_tokens=kv_caps.get(iid, 777_216),
                **DECODE_FIT,
            )
            store.put(prof)
            engines_ev[iid] = {
                "profile": dataclasses.asdict(prof),
                "generation_evidence": att,
                "prefill": [[1024, 0.05], [4096, 0.2]],
            }
        path.with_suffix(".samples.json").write_text(
            json.dumps({"method_version": 3, "engines": engines_ev}, indent=2) + "\n"
        )

    old_src = remote_limits / "seed-old.json"
    pair_src = remote_limits / "seed-pair.json"
    seed_store(old_src, {f"n{n}": (sglang_contract, STARTED) for n in range(1, 7)})
    seed_store(pair_src, {"n1": (next_sglang, RESTARTED), "n2": (next_sglang, RESTARTED)})
    merged_init = remote_limits / "profiles.json"
    assert (
        profile_offline.merge_profiles(
            [old_src, pair_src], merged_init, {f"n{n}" for n in range(1, 7)}
        )
        == 0
    )
    for item in remote_limits.iterdir():
        if item.is_file():
            (harness.limits_dir / item.name).write_bytes(item.read_bytes())

    for iid in ("n3", "n4"):
        harness.live_builds[iid] = next_sglang
        harness.starts[iid] = RESTARTED + 10.0

    def fake_replace(ssh: Any, host: Any, stage: str, source: Path, target: str) -> None:
        assert stage_limit(driver.stage_env, stage) > 0
        dst = remote_root / target
        dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        dst.write_bytes(source.read_bytes())

    def fake_ssh_run(host: Any, stage: str, op: str, script: str, **kwargs: Any) -> str:
        assert stage_limit(driver.stage_env, stage) > 0
        adapted = script.replace(
            f"cd {shlex.quote(remote_dir)}", f"cd {shlex.quote(str(remote_base))}"
        )
        subprocess.run(["bash", "-euo", "pipefail", "-c", adapted], check=True)
        return ""

    orig_copy = profile_offline.copy_profile

    async def copy_with_live_cap(
        cfg: FleetConfig, source: str, target: str, output_path: Path
    ) -> int:
        async def fake_kv_cap(*_a: Any, **_kw: Any) -> int:
            return kv_caps[target]

        monkeypatch.setattr(profile_offline, "kv_capacity", fake_kv_cap)
        return await orig_copy(
            cfg,
            source,
            target,
            output_path,
            transport=httpx.MockTransport(harness._handle_engine),
        )

    monkeypatch.setattr(remote, "replace", fake_replace)
    monkeypatch.setattr(driver.ssh, "run", fake_ssh_run)
    monkeypatch.setattr(profile_cli, "copy_profile", copy_with_live_cap)
    monkeypatch.setenv("NARWHAL_ENGINE_KEY", ENGINE_KEY)

    paired_fleets: list[list[str]] = []

    def exec_clause(clause: str) -> int:
        import os

        for stmt in [s.strip() for s in clause.split("&&") if s.strip()]:
            argv = shlex.split(stmt)
            if argv[0] == "rm":
                for p in argv[2:]:
                    (remote_base / p).unlink(missing_ok=True)
            elif argv[0] == "narwhal-profile":
                if "--copy-from" not in argv and "--merge" not in argv:
                    fleet_arg = argv[argv.index("--fleet") + 1]
                    only_arg = argv[argv.index("--only") + 1]
                    fdoc = json.loads((remote_base / fleet_arg).read_text())
                    paired_fleets.append([e["iid"] for e in fdoc["engines"]])
                    out_p = Path(fdoc["profiles"]["path"])
                    seed_store(
                        remote_base / out_p,
                        {only_arg: (next_sglang, harness.starts[only_arg])},
                    )
                    continue
                old_cwd = Path.cwd()
                try:
                    os.chdir(remote_base)
                    rc = profile_cli.main(argv[1:])
                except SystemExit as exc:
                    rc = int(exc.code) if isinstance(exc.code, int) else 1
                finally:
                    os.chdir(old_cwd)
                if rc != 0:
                    return rc
            elif argv[0] == "mv":
                (remote_base / argv[2]).replace(remote_base / argv[3])
        return 0

    def fake_remote_run(ssh: Any, step: remote.Step, out_dir: Path) -> str:
        assert stage_limit(driver.stage_env, step.stage) > 0
        out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        clean = step.command.strip()
        if clean.startswith("{") and clean.endswith("}"):
            clean = clean[1:-1].strip().rstrip(";").strip()
        head, tail = clean.split(") &&", 1) if ") &&" in clean else ("", clean)
        if head:
            head_inner = head.strip().removeprefix("(").strip()
            alternatives = [
                alt.strip().removeprefix("(").removesuffix(")").strip()
                for alt in head_inner.split("||")
            ]
            if not any(exec_clause(alt) == 0 for alt in alternatives):
                raise remote.StepFailed(
                    step.host.id, step.operation, 2, "narwhal-profile exited 2", out_dir / "f.log"
                )
            if exec_clause(tail) != 0:
                raise remote.StepFailed(
                    step.host.id, step.operation, 2, "narwhal-profile exited 2", out_dir / "f.log"
                )
        elif exec_clause(tail) != 0:
            raise remote.StepFailed(
                step.host.id, step.operation, 2, "narwhal-profile exited 2", out_dir / "f.log"
            )
        for name, rel in (step.returns or {}).items():
            dst_file = out_dir / name
            dst_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            dst_file.write_bytes((remote_base / rel).read_bytes())
        return ""

    monkeypatch.setattr(deployment, "live_container", lambda host, gpus=None: None)
    monkeypatch.setattr(remote, "run", fake_remote_run)

    assert (
        driver.profile_and_merge(
            ("n3",),
            next_contract=next_sglang,
            copy_from=("n2", "n1"),
            router_url="http://192.0.2.10:8000",
        )
        is True
    )
    assert ProfileStore(harness.profiles_path).get("n3").kv_capacity_tokens == 777_216

    assert (
        driver.profile_and_merge(
            ("n4",),
            next_contract=next_sglang,
            copy_from=("n2", "n1", "n3"),
            router_url="http://192.0.2.10:8000",
        )
        is False
    )
    assert (
        driver.profile_and_merge(
            ("n4",),
            next_contract=next_sglang,
            copy_from=None,
            paired_peer="n2",
            router_url="http://192.0.2.10:8000",
        )
        is True
    )
    assert paired_fleets == [["n4", "n2"]]
    assert ProfileStore(harness.profiles_path).get("n4").kv_capacity_tokens == 777_088


def test_roll_force_refreshes_pinned_prefill_peer_when_paired_profiling_raises(
    tmp_path: Path,
    fleet_file: Path,
    deploy: Callable[..., tuple[int, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from narwhal.deployment.ssh.rollout import RollGateError

    harness = RollHarness(
        tmp_path, fleet_file, count=5, pin=True, prefill_nodes=(1, 2, 3), engine_held=True
    )
    harness.fail_copy_profile.add("n5")
    harness.set_next_image(NEXT_IMAGE)
    _install_harness(monkeypatch, harness)
    orig_factory = harness.driver_factory

    def failing_paired_driver_factory(*args: Any, **kwargs: Any) -> FakeRollDriver:
        drv = orig_factory(*args, **kwargs)
        orig_profile = drv.profile_and_merge

        def fail_on_paired(
            iids: Sequence[str],
            *,
            next_contract: EngineContract,
            copy_from: str | Sequence[str] | None = None,
            paired_peer: str | None = None,
            router_url: str,
        ) -> bool:
            if paired_peer is not None:
                raise RollGateError(f"paired sweep failed on {iids[0]} with {paired_peer}")
            return orig_profile(
                iids,
                next_contract=next_contract,
                copy_from=copy_from,
                paired_peer=paired_peer,
                router_url=router_url,
            )

        drv.profile_and_merge = fail_on_paired  # type: ignore[method-assign]
        return drv

    monkeypatch.setattr(
        "narwhal.deployment.ssh.rollout.SSHHostDriver", failing_paired_driver_factory
    )

    status, result = deploy("roll", "--fleet", str(fleet_file), "--run", str(harness.run_dir))

    assert (status, result["status"]) == (1, "failed_gate"), result
    forced = [e for e in harness.events if e[0] == "prepare_peer_readmit" and e[3] is True]
    assert forced == [("prepare_peer_readmit", "n1", "prefill", True)]
    assert harness.router.lifecycle.records["n1"].state == "active"
