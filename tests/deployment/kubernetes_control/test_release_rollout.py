"""Tests for Kubernetes Narwhal release upgrades and standby-first router-pair rollouts."""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

import pytest

from narwhal.deployment.capacity import fabric
from narwhal.deployment.kubernetes import objects as kubernetes_objects
from narwhal.deployment.kubernetes.controller import reconcile
from narwhal.deployment.kubernetes.controller.controller import Controller
from narwhal.deployment.kubernetes.target.deployment import FLEET
from narwhal.deployment.launch_engine import engine_set
from narwhal.deployment.launch_engine.evidence import write_json
from narwhal.deployment.pipeline import run_record
from narwhal.fleet import actions
from narwhal.runtime.kubernetes_api import DEPLOYMENT, LEASE, POD, STATEFUL_SET

from .conftest import (
    ENGINE_IMAGE,
    NAMESPACE,
    NARWHAL_IMAGE,
    Clock,
    FakeApi,
    condition,
    gate_log,
)
from .test_engine_rollout import (
    NEXT_ENGINE_IMAGE,
    NODES_5,
    _setup_fake_five_engine,
)
from .test_reconcile import reconcile_once

NEXT_NARWHAL_IMAGE = "registry.example.com/narwhal@sha256:" + "8" * 64
NEXT_HOST_IMAGE = "registry.example.com/narwhal-host@sha256:" + "6" * 64
NEXT_HAPROXY_IMAGE = "registry.example.com/haproxy@sha256:" + "7" * 64
NODES_2 = ("gpu-a", "gpu-b")
NODES_3 = ("gpu-a", "gpu-b", "gpu-c")


class _OnDeleteRouterSim:
    """Simulated `OnDelete` router StatefulSet, Lease failover, and router status Jobs."""

    def __init__(
        self,
        api: FakeApi,
        harness: Any,
        *,
        active_pod: str = "router-0",
        shadowing: bool = True,
        drop_shadow_before_failover: bool = False,
    ) -> None:
        self.api = api
        self.harness = harness
        self.active_pod = active_pod
        self.standby_pod = "router-1" if active_pod == "router-0" else "router-0"
        self.shadowing = shadowing
        self.drop_shadow_before_failover = drop_shadow_before_failover
        self.deleted_routers: list[str] = []
        self.deleted_engines: list[str] = []
        self.status_calls = 0
        self.standby_replaced = False
        self._urls = {
            f"router-{n}": f"http://router-{n}.routers.{NAMESPACE}.svc.cluster.local:8000"
            for n in (0, 1)
        }

    def attach(self) -> None:
        """Install `OnDelete` router StatefulSet hooks and router status Job handler."""
        sim = self
        api = self.api
        real_apply = api.apply
        real_delete = api.delete
        real_job = self.harness.run_job

        def update_lease(holder_pod: str) -> None:
            api.put(
                LEASE,
                {
                    "apiVersion": "coordination.k8s.io/v1",
                    "kind": "Lease",
                    "metadata": {"name": kubernetes_objects.ROUTER_LEASE},
                    "spec": {
                        "holderIdentity": f"{holder_pod}:lease",
                        "acquireTime": "2026-01-01T23:59:59.000000Z",
                    },
                },
            )

        update_lease(self.active_pod)

        def ondelete_apply(kind: Any, obj: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
            if kind is STATEFUL_SET and obj["metadata"]["name"] == kubernetes_objects.ROUTER_SET:
                existing_pods = {
                    name: copy.deepcopy(api.get(POD, name)) for name in ("router-0", "router-1")
                }
                result = real_apply(kind, obj, **kwargs)
                if all(existing_pods.values()):
                    # Keep existing router pods on their old revision until explicitly deleted.
                    for old_pod in existing_pods.values():
                        assert old_pod is not None
                        api.put(POD, old_pod)
                    update_lease(sim.active_pod)
                return result
            return real_apply(kind, obj, **kwargs)

        def ondelete_delete(kind: Any, name: str, **kwargs: Any) -> bool:
            if kind is POD and name in ("router-0", "router-1"):
                sim.deleted_routers.append(name)
                removed = real_delete(kind, name, **kwargs)
                sts = api.get(STATEFUL_SET, kubernetes_objects.ROUTER_SET)
                assert sts is not None
                rev = sts["status"]["updateRevision"]
                ref = {
                    "apiVersion": "apps/v1",
                    "kind": "StatefulSet",
                    "name": kubernetes_objects.ROUTER_SET,
                    "uid": sts["metadata"]["uid"],
                    "controller": True,
                }
                router_image = sts["spec"]["template"]["spec"]["containers"][0]["image"]
                pod = sim.harness.make_router_pod(name, rev, ref)
                pod["status"]["containerStatuses"][0]["image"] = router_image
                pod["status"]["containerStatuses"][0]["imageID"] = router_image
                api.put(POD, pod)
                if name == sim.standby_pod:
                    sim.standby_replaced = True
                    sim.shadowing = True
                elif name == sim.active_pod:
                    sim.active_pod, sim.standby_pod = sim.standby_pod, sim.active_pod
                    update_lease(sim.active_pod)
                    sim.shadowing = True
                return removed
            if kind is POD and re.fullmatch(r"engine-[0-9]+", name):
                sim.deleted_engines.append(name)
            return real_delete(kind, name, **kwargs)

        def wrapped_job(job: dict[str, Any]) -> tuple[Any, ...]:
            labels = job["metadata"].get("labels") or {}
            kind = labels.get("narwhal-inference.com/gate", "")
            container = job["spec"]["template"]["spec"]["containers"][0]
            cmd_text = " ".join([*(container.get("command") or ()), *(container.get("args") or ())])
            if kind == "router-check" and "host_http fleet" in cmd_text:
                sim.status_calls += 1
                is_shadow = sim.shadowing
                if (
                    sim.drop_shadow_before_failover
                    and sim.standby_replaced
                    and sim.status_calls >= 3
                ):
                    is_shadow = False
                doc = {
                    "outcome": "ok",
                    "router": sim._urls[sim.active_pod],
                    "routers": [
                        {
                            "url": sim._urls[sim.active_pod],
                            "answered": True,
                            "ready": True,
                            "reason": "",
                        },
                        {
                            "url": sim._urls[sim.standby_pod],
                            "answered": True,
                            "ready": False,
                            "reason": actions.STANDING_BY if is_shadow else "stale handoff",
                        },
                    ],
                }
                return "Complete", gate_log({"result.json": json.dumps(doc).encode()})
            return real_job(job)

        api.apply = ondelete_apply  # type: ignore[method-assign]
        api.delete = ondelete_delete  # type: ignore[method-assign]
        api.run_job = wrapped_job


def _write_discover_release(
    run_directory: Path, settings: Any, *, engine_image: str = ENGINE_IMAGE
) -> None:
    """Write `config/release.json` into the seeded `discover` attempt."""
    record = run_record.read(run_directory)
    disc_dir = run_directory / record["stages"]["discover"]["directory"]
    write_json(
        disc_dir / "config" / "release.json",
        {
            "engine_image": engine_image,
            "sidecar_image": settings.values["image"],
            "fabric_image": settings.values["hostImage"],
        },
    )


@pytest.mark.timeout(30)
@pytest.mark.parametrize("active_pod", ["router-0", "router-1"])
def test_kubernetes_release_roll_two_engines_rolls_router_pair_standby_first(
    controller: Controller,
    api: FakeApi,
    settings: Any,
    run_directory: Path,
    clock: Clock,
    tmp_path: Path,
    active_pod: str,
) -> None:
    harness, fleet_doc = _setup_fake_five_engine(
        api, controller, settings, run_directory, clock, tmp_path, nodes=NODES_2
    )
    _write_discover_release(run_directory, settings)
    sim = _OnDeleteRouterSim(api, harness, active_pod=active_pod, shadowing=True)
    sim.attach()
    before_engine_uids = {
        f"engine-{i}": api.get(POD, f"engine-{i}")["metadata"]["uid"] for i in (1, 2)
    }

    settings.values["image"] = NEXT_NARWHAL_IMAGE
    settings.values["haproxyImage"] = NEXT_HAPROXY_IMAGE
    edited = copy.deepcopy(fleet_doc)
    edited["metadata"]["generation"] = 2
    api.put(FLEET, edited, event="MODIFIED")

    reconcile_once(controller)

    assert condition(api, "Ready")[:2] == ("True", "Passed"), condition(api, "Stalled")
    assert condition(api, "Stalled")[0] == "False"
    assert harness.stop_engines_deleted == []
    assert sim.deleted_engines == []
    assert {
        f"engine-{i}": api.get(POD, f"engine-{i}")["metadata"]["uid"] for i in (1, 2)
    } == before_engine_uids
    standby_first = (
        ["router-1", "router-0"] if active_pod == "router-0" else ["router-0", "router-1"]
    )
    assert sim.deleted_routers == standby_first
    for rname in ("router-0", "router-1"):
        rpod = api.get(POD, rname)
        assert rpod is not None
        assert rpod["status"]["containerStatuses"][0]["image"] == NEXT_NARWHAL_IMAGE
    haproxy = api.get(DEPLOYMENT, kubernetes_objects.HAPROXY)
    assert haproxy is not None
    assert haproxy["spec"]["template"]["spec"]["containers"][0]["image"] == NEXT_HAPROXY_IMAGE

    # Second reconciliation pass holds every stage with zero additional pod deletions.
    sim.deleted_routers.clear()
    reconcile_once(controller)
    assert condition(api, "Ready")[:2] == ("True", "Passed")
    assert sim.deleted_routers == []


@pytest.mark.timeout(30)
def test_kubernetes_router_pair_refuses_roll_on_unhealthy_peer(
    controller: Controller,
    api: FakeApi,
    settings: Any,
    run_directory: Path,
    clock: Clock,
    tmp_path: Path,
) -> None:
    harness, fleet_doc = _setup_fake_five_engine(
        api, controller, settings, run_directory, clock, tmp_path, nodes=NODES_2
    )
    _write_discover_release(run_directory, settings)
    sim = _OnDeleteRouterSim(api, harness, active_pod="router-0", shadowing=False)
    sim.attach()

    settings.values["image"] = NEXT_NARWHAL_IMAGE
    edited = copy.deepcopy(fleet_doc)
    edited["metadata"]["generation"] = 2
    api.put(FLEET, edited, event="MODIFIED")

    reconcile_once(controller)

    assert condition(api, "Stalled")[:2] == ("True", reconcile.STAGE_FAILED)
    assert "not healthy" in condition(api, "Stalled")[2]
    assert sim.deleted_routers == []
    assert harness.stop_engines_deleted == []


@pytest.mark.timeout(30)
def test_kubernetes_router_pair_halts_before_primary_failover_when_standby_stops_shadowing(
    controller: Controller,
    api: FakeApi,
    settings: Any,
    run_directory: Path,
    clock: Clock,
    tmp_path: Path,
) -> None:
    harness, fleet_doc = _setup_fake_five_engine(
        api, controller, settings, run_directory, clock, tmp_path, nodes=NODES_2
    )
    _write_discover_release(run_directory, settings)
    sim = _OnDeleteRouterSim(
        api, harness, active_pod="router-0", shadowing=True, drop_shadow_before_failover=True
    )
    sim.attach()

    settings.values["image"] = NEXT_NARWHAL_IMAGE
    edited = copy.deepcopy(fleet_doc)
    edited["metadata"]["generation"] = 2
    api.put(FLEET, edited, event="MODIFIED")

    reconcile_once(controller)

    assert condition(api, "Stalled")[:2] == ("True", reconcile.STAGE_FAILED)
    assert "stopped shadowing before failover" in condition(api, "Stalled")[2]
    assert sim.deleted_routers == ["router-1"]


@pytest.mark.timeout(30)
def test_kubernetes_release_roll_three_engines_replaces_sidecars_one_by_one_then_routers(
    controller: Controller,
    api: FakeApi,
    settings: Any,
    run_directory: Path,
    clock: Clock,
    tmp_path: Path,
) -> None:
    harness, fleet_doc = _setup_fake_five_engine(
        api, controller, settings, run_directory, clock, tmp_path, nodes=NODES_3
    )
    # Unpin the 3 engines so any single pod can leave while a prefill/decode pair keeps serving.
    record = run_record.read(run_directory)
    lim_path = run_directory / record["stages"]["fleet-limits"]["directory"] / "fleet.json"
    fleet_json = json.loads(lim_path.read_text())
    for entry in fleet_json["engines"]:
        entry["pin"] = False
    lim_path.write_text(json.dumps(fleet_json, indent=2) + "\n")
    for item in record["stages"]["fleet-limits"]["outputs"]:
        if item["path"].endswith("fleet.json"):
            from narwhal.files import digest as file_digest

            item["size"] = lim_path.stat().st_size
            item["sha256"] = file_digest(lim_path)
    run_record.write(run_directory, record)
    _write_discover_release(run_directory, settings)
    sim = _OnDeleteRouterSim(api, harness, active_pod="router-0", shadowing=True)
    sim.attach()

    settings.values["image"] = NEXT_NARWHAL_IMAGE
    edited = copy.deepcopy(fleet_doc)
    edited["metadata"]["generation"] = 2
    api.put(FLEET, edited, event="MODIFIED")

    reconcile_once(controller)

    assert condition(api, "Ready")[:2] == ("True", "Passed"), condition(api, "Stalled")
    assert condition(api, "Stalled")[0] == "False"
    assert harness.stop_engines_deleted == []
    assert set(sim.deleted_engines) == {"engine-1", "engine-2", "engine-3"}
    assert len(sim.deleted_engines) == 3
    assert sim.deleted_engines[0] != "engine-1"
    assert sim.deleted_routers == ["router-1", "router-0"]
    verbs = [verb for verb, _ in harness.events]
    assert "accept" not in verbs
    assert "promote" not in verbs
    assert "profile" not in verbs
    assert "calibrate" not in verbs
    assert verbs.count("leave") == 3
    assert verbs.count("join") == 3
    engine_sts = api.get(STATEFUL_SET, engine_set.STATEFULSET)
    assert engine_sts is not None
    sidecar_container = next(
        c
        for c in engine_sts["spec"]["template"]["spec"]["containers"]
        if c["name"] == "attestation"
    )
    assert sidecar_container["image"] == NEXT_NARWHAL_IMAGE

    # Adopted cache-groups stays consistent with the updated discover launch configs.
    adopted = run_record.read(run_directory)
    disc_dir = run_directory / adopted["stages"]["discover"]["directory"]
    groups_dir = run_directory / adopted["stages"]["cache-groups"]["directory"]
    from narwhal.deployment.spec.hosts import Host

    hosts = [Host(node, NAMESPACE, None, (f"engine-{idx}",)) for idx, node in enumerate(NODES_3, 1)]
    engines = fabric.read_engines(hosts, disc_dir / "package")
    fabric.read_groups(groups_dir / "cache-groups.json", engines)

    # Second pass is a no-op with zero engine or router restarts.
    sim.deleted_engines.clear()
    sim.deleted_routers.clear()
    reconcile_once(controller)
    assert condition(api, "Ready")[:2] == ("True", "Passed")
    assert sim.deleted_engines == []
    assert sim.deleted_routers == []


@pytest.mark.timeout(30)
def test_kubernetes_combined_release_and_engine_image_roll_five_engines(
    controller: Controller,
    api: FakeApi,
    settings: Any,
    run_directory: Path,
    clock: Clock,
    tmp_path: Path,
) -> None:
    harness, fleet_doc = _setup_fake_five_engine(
        api, controller, settings, run_directory, clock, tmp_path, nodes=NODES_5
    )
    _write_discover_release(run_directory, settings)
    sim = _OnDeleteRouterSim(api, harness, active_pod="router-0", shadowing=True)
    sim.attach()

    settings.values["image"] = NEXT_NARWHAL_IMAGE
    settings.values["haproxyImage"] = NEXT_HAPROXY_IMAGE
    edited = copy.deepcopy(fleet_doc)
    edited["spec"]["engines"]["image"] = NEXT_ENGINE_IMAGE
    edited["metadata"]["generation"] = 2
    api.put(FLEET, edited, event="MODIFIED")

    reconcile_once(controller)

    assert condition(api, "Ready")[:2] == ("True", "Passed"), condition(api, "Stalled")
    assert condition(api, "Stalled")[0] == "False"
    assert harness.stop_engines_deleted == []
    assert harness.current_contract.image_digest == NEXT_ENGINE_IMAGE.rpartition("@")[2]
    assert ("promote", harness.current_contract.fingerprint()) in harness.events
    assert sim.deleted_routers == ["router-1", "router-0"]
    assert NARWHAL_IMAGE != NEXT_NARWHAL_IMAGE
    for rname in ("router-0", "router-1"):
        assert api.get(POD, rname)["status"]["containerStatuses"][0]["image"] == NEXT_NARWHAL_IMAGE


def _unpin_fleet(run_directory: Path) -> None:
    """Clear `pin` on every engine in the recorded `fleet-limits` fleet file."""
    from narwhal.files import digest as file_digest

    record = run_record.read(run_directory)
    lim_path = run_directory / record["stages"]["fleet-limits"]["directory"] / "fleet.json"
    fleet_json = json.loads(lim_path.read_text())
    for entry in fleet_json["engines"]:
        entry["pin"] = False
    lim_path.write_text(json.dumps(fleet_json, indent=2) + "\n")
    for item in record["stages"]["fleet-limits"]["outputs"]:
        if item["path"].endswith("fleet.json"):
            item["size"] = lim_path.stat().st_size
            item["sha256"] = file_digest(lim_path)
    run_record.write(run_directory, record)


@pytest.mark.timeout(30)
def test_kubernetes_release_roll_from_pre_1187_fleet_changing_host_image(
    controller: Controller,
    api: FakeApi,
    settings: Any,
    run_directory: Path,
    clock: Clock,
    tmp_path: Path,
) -> None:
    harness, fleet_doc = _setup_fake_five_engine(
        api, controller, settings, run_directory, clock, tmp_path, nodes=NODES_2
    )
    # Remove config/release.json to simulate a fleet reconciled before #1187, and sync the
    # synthetic fixture's engine-prepare UIDs with the controller settings.
    seeded = run_record.read(run_directory)
    disc_release = (
        run_directory / seeded["stages"]["discover"]["directory"] / "config" / "release.json"
    )
    disc_release.unlink(missing_ok=True)
    seeded["stages"]["discover"]["outputs"] = [
        row
        for row in seeded["stages"]["discover"]["outputs"]
        if not row["path"].endswith("release.json")
    ]
    prep_launch = (
        run_directory
        / seeded["stages"]["engine-prepare[engine-1]"]["directory"]
        / "launch"
        / "launch.json"
    )
    prep_doc = json.loads(prep_launch.read_text())
    prep_doc["kubernetes"]["sidecar_user"] = settings.values["sidecarUser"]
    prep_doc["kubernetes"]["sidecar_group"] = settings.values["runAsGroup"]
    prep_launch.write_text(json.dumps(prep_doc, indent=2) + "\n")
    run_record.write(run_directory, seeded)
    sim = _OnDeleteRouterSim(api, harness, active_pod="router-0", shadowing=True)
    sim.attach()

    settings.values["image"] = NEXT_NARWHAL_IMAGE
    settings.values["hostImage"] = NEXT_HOST_IMAGE
    edited = copy.deepcopy(fleet_doc)
    edited["metadata"]["generation"] = 2
    api.put(FLEET, edited, event="MODIFIED")

    reconcile_once(controller)

    assert condition(api, "Ready")[:2] == ("True", "Passed"), condition(api, "Stalled")
    assert harness.stop_engines_deleted == []
    assert sim.deleted_routers == ["router-1", "router-0"]


@pytest.mark.timeout(30)
def test_kubernetes_sidecar_roll_replans_after_role_switch_between_pods(
    controller: Controller,
    api: FakeApi,
    settings: Any,
    run_directory: Path,
    clock: Clock,
    tmp_path: Path,
) -> None:
    harness, fleet_doc = _setup_fake_five_engine(
        api, controller, settings, run_directory, clock, tmp_path, nodes=NODES_3
    )
    _unpin_fleet(run_directory)
    _write_discover_release(run_directory, settings)
    sim = _OnDeleteRouterSim(api, harness, active_pod="router-0", shadowing=True)
    sim.attach()

    # After engine-2 joins as prefill, simulate the RoleController switching it back to decode.
    base_job = api.run_job
    switched = {"done": False}
    leave_live_prefills: list[int] = []

    def tracking_job(job: dict[str, Any]) -> tuple[Any, ...]:
        res = base_job(job)
        if harness.events and harness.events[-1][0] == "leave":
            left_iid = harness.events[-1][1]
            # Check remaining members still hold at least one prefill and one decode.
            remaining_roles = [
                row["role"] for iid, row in harness.members.items() if iid != left_iid
            ]
            leave_live_prefills.append(sum(r == "prefill" for r in remaining_roles))
            assert "prefill" in remaining_roles
            assert "decode" in remaining_roles
        if (
            not switched["done"]
            and harness.events
            and harness.events[-1] == ("join", ("n2", "prefill"))
        ):
            harness.members["n2"]["role"] = "decode"
            switched["done"] = True
        return res

    api.run_job = tracking_job  # type: ignore[method-assign]

    settings.values["image"] = NEXT_NARWHAL_IMAGE
    edited = copy.deepcopy(fleet_doc)
    edited["metadata"]["generation"] = 2
    api.put(FLEET, edited, event="MODIFIED")

    reconcile_once(controller)

    assert condition(api, "Ready")[:2] == ("True", "Passed"), condition(api, "Stalled")
    assert switched["done"] is True
    assert all(count >= 1 for count in leave_live_prefills)
    assert sim.deleted_engines == ["engine-2", "engine-3", "engine-1"]


@pytest.mark.timeout(30)
def test_kubernetes_sidecar_roll_resumes_after_mid_step_failure_between_leave_and_join(
    controller: Controller,
    api: FakeApi,
    settings: Any,
    run_directory: Path,
    clock: Clock,
    tmp_path: Path,
) -> None:
    harness, fleet_doc = _setup_fake_five_engine(
        api, controller, settings, run_directory, clock, tmp_path, nodes=NODES_3
    )
    _unpin_fleet(run_directory)
    _write_discover_release(run_directory, settings)
    sim = _OnDeleteRouterSim(api, harness, active_pod="router-0", shadowing=True)
    sim.attach()

    base_delete = api.delete
    failed_once = {"done": False}

    def fail_on_first_engine_delete(kind: Any, name: str, **kwargs: Any) -> bool:
        if kind is POD and name == "engine-2" and not failed_once["done"]:
            failed_once["done"] = True
            raise RuntimeError("transient pod delete interruption")
        return base_delete(kind, name, **kwargs)

    api.delete = fail_on_first_engine_delete  # type: ignore[method-assign]

    settings.values["image"] = NEXT_NARWHAL_IMAGE
    edited = copy.deepcopy(fleet_doc)
    edited["metadata"]["generation"] = 2
    api.put(FLEET, edited, event="MODIFIED")

    reconcile_once(controller)
    assert condition(api, "Ready")[:2] == ("False", "Retrying")
    assert "n2" not in harness.members

    # Next reconcile resumes relaunch + join for absent n2 without failing on membership mismatch.
    clock.sleep(60.0)
    reconcile_once(controller)

    assert condition(api, "Ready")[:2] == ("True", "Passed"), condition(api, "Stalled")
    assert set(harness.members) == {"n1", "n2", "n3"}
    assert set(sim.deleted_engines) == {"engine-1", "engine-2", "engine-3"}
    assert sim.deleted_routers == ["router-1", "router-0"]
