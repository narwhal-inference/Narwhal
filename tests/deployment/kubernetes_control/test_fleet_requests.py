"""Tests for the fleet requests served by the controller."""

from __future__ import annotations

import json

import pytest

from narwhal.deployment.kubernetes import fleet as kubernetes_fleet
from narwhal.deployment.kubernetes.graph import KUBERNETES_GRAPH
from narwhal.deployment.kubernetes.target.deployment import FLEET, KubernetesDeployment, Topology
from narwhal.deployment.pipeline.deploy_graph import EDGE, ENGINE, GROUP
from narwhal.deployment.pipeline.runner.contract import Outcome
from narwhal.runtime.kubernetes_api import POD, STATEFUL_SET

from .conftest import OWNER, add_stage, gate_log, status

NONCE = "0" * 32
STATUS = kubernetes_fleet.Request(NONCE, "status").value()


def request(api, controller, value, answers=None):
    """Annotate the fleet with a fleet request and deliver the event."""
    fleet = api.get(FLEET, "fleet")
    fleet["metadata"]["annotations"] = {kubernetes_fleet.FLEET_REQUEST: value}
    if answers is not None:
        fleet["status"] = {"fleetRequests": answers}
    api.put(FLEET, fleet, event="MODIFIED")
    controller.pump()


def answer(api):
    """Answer to the test nonce in the fleet status."""
    return next(entry for entry in status(api)["fleetRequests"] if entry["nonce"] == NONCE)


@pytest.fixture
def ran(controller, api, live_fleet):
    """Controller after one pass."""
    controller.pump()
    controller.work_once()
    return controller


def test_a_status_request_answers_with_the_router_result(ran, api, run_directory):
    add_stage(run_directory, "router-start")
    limits = add_stage(run_directory, "fleet-limits")
    (limits / "fleet.json").write_text(json.dumps({"engines": [{"iid": "n1"}]}))
    result = json.dumps({"outcome": "ok", "engines": {}}).encode()
    api.run_job = lambda job: ("Complete", gate_log({"result.json": result}))
    request(api, ran, STATUS)

    assert ran.fleet_requests.fleet_once() == 1

    found = answer(api)
    assert (found["verb"], found["outcome"]) == ("status", "ok")
    assert json.loads(found["result"])["nonce"] == NONCE


@pytest.mark.parametrize(
    ("ran_first", "named"),
    [
        pytest.param(False, "no run record", id="no-record"),
        pytest.param(True, "router-start has not passed", id="no-routers"),
    ],
)
def test_a_request_the_fleet_cannot_serve_is_refused(controller, api, live_fleet, ran_first, named):
    if ran_first:
        controller.pump()
        controller.work_once()
    request(api, controller, STATUS)

    controller.fleet_requests.fleet_once()

    assert named in answer(api)["error"]


def test_a_request_the_last_controller_left_running_is_refused(ran, api):
    drain = kubernetes_fleet.Request(NONCE, "drain", ("n1",)).value()
    request(api, ran, drain, answers=[{"nonce": NONCE, "verb": "drain"}])
    ran.fleet_answers.clear()

    ran.fleet_requests.fleet_once()

    assert "narwhal fleet status" in answer(api)["error"]


def test_an_answered_request_runs_no_job(ran, api):
    request(api, ran, STATUS, answers=[{"nonce": NONCE, "verb": "status", "error": "done"}])
    ran.fleet_answers.clear()
    api.writes.clear()

    ran.fleet_requests.fleet_once()

    assert api.writes == []


@pytest.mark.parametrize(
    ("value", "answered"),
    [
        pytest.param(json.dumps({"nonce": NONCE, "verb": "explode"}), True, id="bad-verb"),
        pytest.param("[]", False, id="no-nonce"),
    ],
)
def test_a_malformed_request_is_refused_by_its_nonce(ran, api, value, answered):
    request(api, ran, value)

    ran.fleet_requests.fleet_once()

    assert any(e["nonce"] == NONCE for e in status(api).get("fleetRequests", [])) is answered


def test_fleet_once_waits_for_a_valid_lease_and_the_request_interval(ran, api, lease, clock):
    request(api, ran, STATUS)
    lease.is_valid = False
    assert ran.fleet_requests.fleet_once() == 0

    lease.is_valid = True
    ran.fleet_requests.fleet_once()
    request(api, ran, kubernetes_fleet.Request("1" * 32, "status").value())
    assert ran.fleet_requests.fleet_once() == 1
    assert len(status(api)["fleetRequests"]) == 1


def test_a_drain_request_logs_the_action_in_the_run_directory(ran, api, run_directory):
    add_stage(run_directory, "router-start")
    result = json.dumps({"outcome": "degraded"}).encode()
    api.run_job = lambda job: ("Complete", gate_log({"result.json": result}))
    request(api, ran, kubernetes_fleet.Request(NONCE, "drain", ("n1",), 30.0).value())

    ran.fleet_requests.fleet_once()

    assert answer(api)["outcome"] == "degraded"
    [line] = (run_directory / "fleet" / "actions.jsonl").read_text().splitlines()
    assert json.loads(line)["nonce"] == NONCE


def test_a_join_request_with_an_entry_runs_the_job_and_logs_the_action(ran, api, run_directory):
    add_stage(run_directory, "router-start")
    entry = {
        "iid": "n3",
        "url": "http://n3:8000",
        "role": "decode",
        "attestation_url": "http://n3:8010/v1/attestation",
    }
    captured = []

    def run_job(job):
        captured.append(job["spec"]["template"]["spec"]["containers"][0]["command"][-1])
        result = json.dumps({"action": "join", "outcome": "ok", "engines": ["n3"]}).encode()
        return "Complete", gate_log({"result.json": result})

    api.run_job = run_job
    request(api, ran, kubernetes_fleet.Request(NONCE, "join", entry=entry).value())

    assert ran.fleet_requests.fleet_once() == 1

    found = answer(api)
    assert (found["verb"], found["outcome"]) == ("join", "ok")
    assert "n3" in captured[0]
    [line] = (run_directory / "fleet" / "actions.jsonl").read_text().splitlines()
    assert json.loads(line)["action"] == "join"


def test_a_join_request_by_engine_id_reads_fleet_limits_and_refuses_unknown_engine(
    ran, api, run_directory
):
    add_stage(run_directory, "router-start")
    limits = add_stage(run_directory, "fleet-limits")
    (limits / "fleet.json").write_text(
        json.dumps({"engines": [{"iid": "n1", "url": "http://n1:8000", "role": "prefill"}]})
    )
    request(api, ran, kubernetes_fleet.Request(NONCE, "join", ("n9",)).value())

    assert ran.fleet_requests.fleet_once() == 1

    assert "the fleet file has no engine n9" in answer(api)["error"]


def _pod_with_containers(name, *containers, container_id="containerd://c1"):
    """Pod whose containers are running and ready."""
    state = {"running": {"startedAt": "2026-01-01T00:00:00Z"}}
    statuses = [
        {
            "name": container,
            "containerID": container_id,
            "imageID": "i1",
            "ready": True,
            "state": state,
        }
        for container in containers
    ]
    return {"metadata": {"name": name}, "status": {"containerStatuses": statuses}}


def _container_identity(api, name):
    """Identity recorded for a running container of a stored pod."""
    return {
        "pod_uid": api.get(POD, name)["metadata"]["uid"],
        "container_id": "c1",
        "image_id": "i1",
        "started_at": "2026-01-01T00:00:00Z",
    }


def test_a_remove_request_logs_the_action_and_the_next_pass_keeps_the_engine_removed(
    controller, api, fleet, run_directory, monkeypatch
):
    del fleet["spec"]["until"]
    api.put(FLEET, fleet, event="ADDED")
    for name in ("engine-1", "engine-2"):
        api.put(POD, _pod_with_containers(name, "engine", "attestation"))
    router_parent = api.put(
        STATEFUL_SET, {"metadata": {"name": "routers", "ownerReferences": [OWNER]}}
    )
    router_sts_ref = {
        "kind": "StatefulSet",
        "name": "routers",
        "uid": router_parent["metadata"]["uid"],
        "controller": True,
    }
    for name in ("router-0", "router-1"):
        rpod = _pod_with_containers(name, "router")
        rpod["metadata"]["ownerReferences"] = [router_sts_ref]
        api.put(POD, rpod)

    monkeypatch.setattr(
        Topology,
        "instances",
        lambda self, scope: (
            ["engine-1", "engine-2"]
            if scope == ENGINE
            else ["group-1"]
            if scope == GROUP
            else ["gpu-a--gpu-b", "gpu-b--gpu-a"]
            if scope == EDGE
            else []
        ),
    )
    monkeypatch.setattr(
        Topology,
        "related",
        lambda self, relation, instance: (
            ["group-1"]
            if relation == "group"
            else ["gpu-a--gpu-b" if instance == "engine-1" else "gpu-b--gpu-a"]
        ),
    )
    ran_stages: list[tuple[str, str]] = []
    build_runner = KubernetesDeployment.runner

    def stubbed_runner(self):
        runner = build_runner(self)

        def make_action(stage_name):
            def run_stage(context):
                ran_stages.append((stage_name, context.instance))
                if stage_name == "fleet-limits":
                    (context.directory / "fleet.json").write_text(
                        json.dumps(
                            {
                                "engines": [
                                    {"iid": "n1", "url": "http://n1:8000", "role": "prefill"},
                                    {"iid": "n2", "url": "http://n2:8000", "role": "decode"},
                                ]
                            }
                        )
                    )
                products = {}
                for fact in KUBERNETES_GRAPH.stages[stage_name].produces:
                    if fact == "engine_identity" or fact == "sidecar_identity":
                        products[fact] = {
                            "pod": context.instance,
                            **_container_identity(api, context.instance),
                        }
                    elif fact == "router_identity":
                        products[fact] = {
                            name: _container_identity(api, name)
                            for name in ("router-0", "router-1")
                        }
                    elif fact == "link":
                        products[fact] = {"bandwidth": "fp-" + context.instance}
                    else:
                        products[fact] = {"stage": stage_name, "instance": context.instance}
                return Outcome(products)

            return run_stage

        for name, wrapped in runner.actions.items():
            wrapped.action = make_action(name)  # type: ignore[attr-defined]
        return runner

    monkeypatch.setattr(KubernetesDeployment, "runner", stubbed_runner)

    controller.pump()
    controller.work_once()
    assert status(api)["stage"] == "router-start"
    assert ("router-start", "") in ran_stages

    captured_scripts: list[str] = []

    def run_remove_job(job):
        captured_scripts.append(job["spec"]["template"]["spec"]["containers"][0]["command"][-1])
        result = json.dumps(
            {
                "action": "remove",
                "outcome": "ok",
                "engines": ["n2"],
                "changes": [
                    {
                        "action": "remove",
                        "engine": "n2",
                        "outcome": "ok",
                        "left": True,
                        "in_fleet_file": True,
                    }
                ],
            }
        ).encode()
        return "Complete", gate_log({"result.json": result})

    api.run_job = run_remove_job
    request(api, controller, kubernetes_fleet.Request(NONCE, "remove", ("n2",), 120.0).value())
    assert controller.fleet_requests.fleet_once() == 1

    found = answer(api)
    assert (found["verb"], found["outcome"]) == ("remove", "ok")
    assert '"fleet_engines"' in captured_scripts[0]
    assert '"deadline_s": 120.0' in captured_scripts[0]
    [line] = (run_directory / "fleet" / "actions.jsonl").read_text().splitlines()
    assert json.loads(line)["action"] == "remove"

    ran_stages.clear()
    api.writes.clear()
    controller.queue.add("narwhal/fleet")
    controller.work_once()

    assert ran_stages == []
    assert ("create", "Job") not in [write[:2] for write in api.writes]

    api.put(
        POD,
        _pod_with_containers("engine-2", "engine", "attestation", container_id="containerd://c2"),
    )
    controller.queue.add("narwhal/fleet")
    controller.work_once()

    assert ("engine-start", "engine-2") in ran_stages
    assert ("router-start", "") in ran_stages


def test_a_wave_drain_request_passes_wave_to_the_router_job_and_logs_the_action(
    ran, api, run_directory
):
    add_stage(run_directory, "router-start")
    captured = []

    def run_job(job):
        captured.append(job["spec"]["template"]["spec"]["containers"][0]["command"][-1])
        result = json.dumps(
            {"action": "drain", "wave": True, "outcome": "ok", "engines": ["n1", "n2"]}
        ).encode()
        return "Complete", gate_log({"result.json": result})

    api.run_job = run_job
    request(
        api,
        ran,
        kubernetes_fleet.Request(NONCE, "drain", deadline_s=600.0, wave=True).value(),
    )

    assert ran.fleet_requests.fleet_once() == 1

    found = answer(api)
    assert (found["verb"], found["outcome"]) == ("drain", "ok")
    assert '"wave": true' in captured[0]
    assert '"deadline_s": 600.0' in captured[0]
    [line] = (run_directory / "fleet" / "actions.jsonl").read_text().splitlines()
    logged = json.loads(line)
    assert (logged["action"], logged["wave"]) == ("drain", True)


@pytest.mark.parametrize("refusal_kind", ["whole-wave", "cuda-ipc"])
def test_a_restart_request_refuses_whole_wave_and_cuda_ipc_before_draining(
    ran, api, run_directory, refusal_kind
):
    add_stage(run_directory, "router-start")
    limits = add_stage(run_directory, "fleet-limits")
    policy = "whole_wave" if refusal_kind == "whole-wave" else "individual"
    (limits / "fleet.json").write_text(
        json.dumps(
            {
                "engines": [
                    {"iid": "n1", "url": "http://n1:8000", "role": "prefill"},
                    {"iid": "n2", "url": "http://n2:8000", "role": "decode"},
                ],
                "recovery": {"engine_restart_policy": policy},
            }
        )
    )
    if refusal_kind == "cuda-ipc":
        checked = add_stage(run_directory, "engine-check", "engine-2")
        (checked / "checked.json").write_text(json.dumps({"peer_release": False}))
    api.put(POD, _pod_with_containers("engine-2", "engine", "attestation"))
    jobs_ran = []
    api.run_job = lambda job: (jobs_ran.append(job), ("Complete", gate_log({})))[1]
    request(api, ran, kubernetes_fleet.Request(NONCE, "restart", ("n2",), 60.0).value())

    assert ran.fleet_requests.fleet_once() == 1

    found = answer(api)
    assert (found["verb"], found["outcome"]) == ("restart", "refused")
    doc = json.loads(found["result"])
    assert doc["outcome"] == "refused"
    assert "narwhal fleet drain --wave" in doc["error"]
    assert jobs_ran == []
    assert api.get(POD, "engine-2") is not None


def test_a_restart_request_drains_deletes_pod_reconciles_and_reports_readmission(
    controller, api, fleet, run_directory, monkeypatch
):
    del fleet["spec"]["until"]
    api.put(FLEET, fleet, event="ADDED")
    parent = api.put(STATEFUL_SET, {"metadata": {"name": "engines", "ownerReferences": [OWNER]}})
    sts_ref = {
        "kind": "StatefulSet",
        "name": "engines",
        "uid": parent["metadata"]["uid"],
        "controller": True,
    }
    for name in ("engine-1", "engine-2"):
        pod = _pod_with_containers(name, "engine", "attestation")
        pod["metadata"]["ownerReferences"] = [sts_ref]
        api.put(POD, pod)
    router_parent = api.put(
        STATEFUL_SET, {"metadata": {"name": "routers", "ownerReferences": [OWNER]}}
    )
    router_sts_ref = {
        "kind": "StatefulSet",
        "name": "routers",
        "uid": router_parent["metadata"]["uid"],
        "controller": True,
    }
    for name in ("router-0", "router-1"):
        rpod = _pod_with_containers(name, "router")
        rpod["metadata"]["ownerReferences"] = [router_sts_ref]
        api.put(POD, rpod)

    monkeypatch.setattr(
        Topology,
        "instances",
        lambda self, scope: (
            ["engine-1", "engine-2"]
            if scope == ENGINE
            else ["group-1"]
            if scope == GROUP
            else ["gpu-a--gpu-b", "gpu-b--gpu-a"]
            if scope == EDGE
            else []
        ),
    )
    monkeypatch.setattr(
        Topology,
        "related",
        lambda self, relation, instance: (
            ["group-1"]
            if relation == "group"
            else ["gpu-a--gpu-b" if instance == "engine-1" else "gpu-b--gpu-a"]
        ),
    )
    ran_stages: list[tuple[str, str]] = []
    build_runner = KubernetesDeployment.runner

    def stubbed_runner(self):
        runner = build_runner(self)

        def make_action(stage_name):
            def run_stage(context):
                ran_stages.append((stage_name, context.instance))
                if stage_name == "fleet-limits":
                    (context.directory / "fleet.json").write_text(
                        json.dumps(
                            {
                                "engines": [
                                    {"iid": "n1", "url": "http://n1:8000", "role": "prefill"},
                                    {"iid": "n2", "url": "http://n2:8000", "role": "decode"},
                                ],
                                "recovery": {"engine_restart_policy": "individual"},
                            }
                        )
                    )
                products = {}
                for fact in KUBERNETES_GRAPH.stages[stage_name].produces:
                    if fact in ("engine_identity", "sidecar_identity"):
                        products[fact] = {
                            "pod": context.instance,
                            **_container_identity(api, context.instance),
                        }
                    elif fact == "router_identity":
                        products[fact] = {
                            name: _container_identity(api, name)
                            for name in ("router-0", "router-1")
                        }
                    elif fact == "link":
                        products[fact] = {"bandwidth": "fp-" + context.instance}
                    else:
                        products[fact] = {"stage": stage_name, "instance": context.instance}
                return Outcome(products)

            return run_stage

        for name, wrapped in runner.actions.items():
            wrapped.action = make_action(name)  # type: ignore[attr-defined]
        return runner

    monkeypatch.setattr(KubernetesDeployment, "runner", stubbed_runner)

    controller.pump()
    controller.work_once()
    assert status(api)["stage"] == "router-start"

    delete_pod = api.delete

    def delete_and_recreate(kind, name, **kwargs):
        existed = delete_pod(kind, name, **kwargs)
        if kind == POD and name == "engine-2":
            replacement = _pod_with_containers(
                "engine-2", "engine", "attestation", container_id="containerd://c2"
            )
            replacement["metadata"]["ownerReferences"] = [sts_ref]
            api.put(POD, replacement)
        return existed

    monkeypatch.setattr(api, "delete", delete_and_recreate)
    ran_stages.clear()

    def run_router_job(job):
        script = job["spec"]["template"]["spec"]["containers"][0]["command"][-1]
        if '"verb": "status"' in script:
            payload = {
                "action": "status",
                "router": "http://router-0:8000",
                "outcome": "ok",
                "membership": {
                    "generation": 1,
                    "engines": [
                        {"engine": "n1", "state": "active", "accepts_new": True},
                        {"engine": "n2", "state": "active", "accepts_new": True},
                    ],
                },
            }
        else:
            payload = {
                "action": "drain",
                "router": "http://router-0:8000",
                "outcome": "ok",
                "changes": [{"action": "drain", "engine": "n2", "outcome": "ok"}],
            }
        return "Complete", gate_log({"result.json": json.dumps(payload).encode()})

    api.run_job = run_router_job
    request(api, controller, kubernetes_fleet.Request(NONCE, "restart", ("n2",), 120.0).value())

    assert controller.fleet_requests.fleet_once() == 1

    found = answer(api)
    assert (found["verb"], found["outcome"]) == ("restart", "ok")
    doc = json.loads(found["result"])
    assert [step["step"] for step in doc["steps"]] == ["drain", "stop", "start", "readmit"]
    assert ("engine-start", "engine-2") in ran_stages
    assert ("router-start", "") in ran_stages
    [line] = (run_directory / "fleet" / "actions.jsonl").read_text().splitlines()
    assert json.loads(line)["action"] == "restart"


def test_a_restart_request_fails_stop_when_pod_is_not_controlled_by_fleet(ran, api, run_directory):
    add_stage(run_directory, "router-start")
    limits = add_stage(run_directory, "fleet-limits")
    (limits / "fleet.json").write_text(
        json.dumps(
            {
                "engines": [
                    {"iid": "n1", "url": "http://n1:8000", "role": "prefill"},
                    {"iid": "n2", "url": "http://n2:8000", "role": "decode"},
                ],
                "recovery": {"engine_restart_policy": "individual"},
            }
        )
    )
    api.put(POD, _pod_with_containers("engine-2", "engine", "attestation"))
    drain_ok = json.dumps(
        {
            "action": "drain",
            "router": "http://router-0:8000",
            "outcome": "ok",
            "changes": [{"action": "drain", "engine": "n2", "outcome": "ok"}],
        }
    ).encode()
    api.run_job = lambda job: ("Complete", gate_log({"result.json": drain_ok}))
    request(api, ran, kubernetes_fleet.Request(NONCE, "restart", ("n2",), 120.0).value())

    assert ran.fleet_requests.fleet_once() == 1

    found = answer(api)
    assert (found["verb"], found["outcome"]) == ("restart", "failed")
    doc = json.loads(found["result"])
    assert doc["steps"][-1]["step"] == "stop"
    assert "kubectl delete pod engine-2" in doc["continue_with"]


def test_a_restart_request_preserves_router_pre_drain_refusal_for_active_wave(
    ran, api, run_directory
):
    add_stage(run_directory, "router-start")
    limits = add_stage(run_directory, "fleet-limits")
    (limits / "fleet.json").write_text(
        json.dumps(
            {
                "engines": [
                    {"iid": "n1", "url": "http://n1:8000", "role": "prefill"},
                    {"iid": "n2", "url": "http://n2:8000", "role": "decode"},
                ],
                "recovery": {"engine_restart_policy": "individual"},
            }
        )
    )
    drain_refused = json.dumps(
        {
            "action": "drain",
            "router": "http://router-0:8000",
            "outcome": "refused",
            "error": "lifecycle action already active for n1, n2",
            "changes": [
                {
                    "action": "drain",
                    "engine": "n2",
                    "outcome": "refused",
                    "error": "lifecycle action already active for n1, n2",
                }
            ],
        }
    ).encode()
    api.run_job = lambda job: ("Complete", gate_log({"result.json": drain_refused}))
    request(api, ran, kubernetes_fleet.Request(NONCE, "restart", ("n2",), 120.0).value())

    assert ran.fleet_requests.fleet_once() == 1

    found = answer(api)
    assert (found["verb"], found["outcome"]) == ("restart", "refused")
    doc = json.loads(found["result"])
    assert doc["outcome"] == "refused"
    assert doc["steps"][0]["step"] == "precheck"


def test_a_restart_request_waits_for_terminating_pod_and_concurrent_worker(
    controller, api, fleet, run_directory, monkeypatch
):
    import threading

    from narwhal.deployment.kubernetes.target.engines import Engines

    stop = threading.Event()
    waiter = threading.Event()

    del fleet["spec"]["until"]
    api.put(FLEET, fleet, event="ADDED")
    parent = api.put(STATEFUL_SET, {"metadata": {"name": "engines", "ownerReferences": [OWNER]}})
    sts_ref = {
        "kind": "StatefulSet",
        "name": "engines",
        "uid": parent["metadata"]["uid"],
        "controller": True,
    }
    for name in ("engine-1", "engine-2"):
        pod = _pod_with_containers(name, "engine", "attestation")
        pod["metadata"]["ownerReferences"] = [sts_ref]
        api.put(POD, pod)
    for name in ("router-0", "router-1"):
        api.put(POD, _pod_with_containers(name, "router"))

    monkeypatch.setattr(
        Topology,
        "instances",
        lambda self, scope: (
            ["engine-1", "engine-2"]
            if scope == ENGINE
            else ["group-1"]
            if scope == GROUP
            else ["gpu-a--gpu-b", "gpu-b--gpu-a"]
            if scope == EDGE
            else []
        ),
    )
    monkeypatch.setattr(
        Topology,
        "related",
        lambda self, relation, instance: (
            ["group-1"]
            if relation == "group"
            else ["gpu-a--gpu-b" if instance == "engine-1" else "gpu-b--gpu-a"]
        ),
    )
    ran_stages: list[tuple[str, str]] = []
    build_runner = KubernetesDeployment.runner

    def stubbed_runner(self):
        runner = build_runner(self)

        def make_action(stage_name):
            def run_stage(context):
                if stage_name == "engine-start":
                    waiter.wait(0.02)
                ran_stages.append((stage_name, context.instance))
                if stage_name == "fleet-limits":
                    (context.directory / "fleet.json").write_text(
                        json.dumps(
                            {
                                "engines": [
                                    {"iid": "n1", "url": "http://n1:8000", "role": "prefill"},
                                    {"iid": "n2", "url": "http://n2:8000", "role": "decode"},
                                ],
                                "recovery": {"engine_restart_policy": "individual"},
                            }
                        )
                    )
                products = {}
                for fact in KUBERNETES_GRAPH.stages[stage_name].produces:
                    if fact in ("engine_identity", "sidecar_identity"):
                        products[fact] = {
                            "pod": context.instance,
                            **_container_identity(api, context.instance),
                        }
                    elif fact == "router_identity":
                        products[fact] = {
                            name: _container_identity(api, name)
                            for name in ("router-0", "router-1")
                        }
                    elif fact == "link":
                        products[fact] = {"bandwidth": "fp-" + context.instance}
                    else:
                        products[fact] = {"stage": stage_name, "instance": context.instance}
                return Outcome(products)

            return run_stage

        for name, wrapped in runner.actions.items():
            wrapped.action = make_action(name)  # type: ignore[attr-defined]
        return runner

    monkeypatch.setattr(KubernetesDeployment, "runner", stubbed_runner)
    orig_deployment = controller.reconciler.deployment

    def fast_deployment(directory, env):
        dep = orig_deployment(directory, env)
        dep.sleep = lambda s: waiter.wait(0.005)
        return dep

    monkeypatch.setattr(controller.reconciler, "deployment", fast_deployment)
    controller.pump()
    controller.work_once()

    deployment = controller.reconciler.deployment(run_directory, controller.env(fleet))
    old_pod = api.get(POD, "engine-2")
    terminating = {
        **old_pod,
        "metadata": {**old_pod["metadata"], "deletionTimestamp": "2026-01-01T00:00:01Z"},
    }
    api.put(POD, terminating)
    recorded = {"pod": "engine-2", **_container_identity(api, "engine-2")}
    engines_target = Engines(deployment)
    assert engines_target.engine_running("engine-2", recorded) is None
    assert engines_target.sidecar_running("engine-2", recorded) is None
    api.put(POD, old_pod)

    get_after_delete = 0
    orig_delete = api.delete
    orig_get = api.get
    deleted_flag = False

    def delayed_delete(kind, name, **kwargs):
        nonlocal deleted_flag
        if kind == POD and name == "engine-2":
            deleted_flag = True
            cur = orig_get(POD, "engine-2")
            cur["metadata"]["deletionTimestamp"] = "2026-01-01T00:00:01Z"
            api.put(POD, cur)
            return True
        return orig_delete(kind, name, **kwargs)

    def delayed_get(kind, name):
        nonlocal get_after_delete
        if deleted_flag and kind == POD and name == "engine-2":
            get_after_delete += 1
            if get_after_delete >= 2:
                orig_delete(POD, "engine-2")
                replacement = _pod_with_containers(
                    "engine-2", "engine", "attestation", container_id="containerd://c2"
                )
                replacement["metadata"]["ownerReferences"] = [sts_ref]
                api.put(POD, replacement)
        return orig_get(kind, name)

    monkeypatch.setattr(api, "delete", delayed_delete)
    monkeypatch.setattr(api, "get", delayed_get)
    ran_stages.clear()

    captured_scripts: list[str] = []

    def run_router_job(job):
        script = job["spec"]["template"]["spec"]["containers"][0]["command"][-1]
        captured_scripts.append(script)
        if '"verb": "status"' in script:
            payload = {
                "action": "status",
                "router": "http://router-0:8000",
                "outcome": "ok",
                "membership": {
                    "generation": 1,
                    "engines": [
                        {"engine": "n1", "state": "active", "accepts_new": True},
                        {"engine": "n2", "state": "active", "accepts_new": True},
                    ],
                },
            }
        else:
            payload = {
                "action": "drain",
                "router": "http://router-0:8000",
                "outcome": "ok",
                "changes": [{"action": "drain", "engine": "n2", "outcome": "ok"}],
            }
        return "Complete", gate_log({"result.json": json.dumps(payload).encode()})

    from narwhal.deployment.kubernetes.controller import controller as controller_module

    monkeypatch.setattr(controller_module, "WORK_WAIT_SECONDS", 0.02)
    api.run_job = run_router_job
    worker = threading.Thread(target=controller._work, args=(stop,), daemon=True)
    worker.start()
    try:
        while controller._worker_threads == 0:
            waiter.wait(0.005)
        request(api, controller, kubernetes_fleet.Request(NONCE, "restart", ("n2",), 600.0).value())
        assert controller.fleet_requests.fleet_once() == 1
    finally:
        stop.set()
        controller.queue.add("__stop__")
        worker.join(timeout=5)

    found = answer(api)
    assert (found["verb"], found["outcome"]) == ("restart", "ok")
    assert get_after_delete >= 2
    assert ("engine-start", "engine-2") in ran_stages
    assert '"timeout_s": 660' in captured_scripts[0]


@pytest.mark.parametrize(
    ("role", "pod_name"), [("router", "router-0"), ("standby-router", "router-1")]
)
def test_a_router_restart_request_deletes_router_pod_reconciles_and_reports_lease_and_shadowing(
    controller, api, fleet, run_directory, monkeypatch, role, pod_name
):
    del fleet["spec"]["until"]
    api.put(FLEET, fleet, event="ADDED")
    parent = api.put(STATEFUL_SET, {"metadata": {"name": "engines", "ownerReferences": [OWNER]}})
    sts_ref = {
        "kind": "StatefulSet",
        "name": "engines",
        "uid": parent["metadata"]["uid"],
        "controller": True,
    }
    for name in ("engine-1", "engine-2"):
        pod = _pod_with_containers(name, "engine", "attestation")
        pod["metadata"]["ownerReferences"] = [sts_ref]
        api.put(POD, pod)
    router_parent = api.put(
        STATEFUL_SET, {"metadata": {"name": "routers", "ownerReferences": [OWNER]}}
    )
    router_sts_ref = {
        "kind": "StatefulSet",
        "name": "routers",
        "uid": router_parent["metadata"]["uid"],
        "controller": True,
    }
    for name in ("router-0", "router-1"):
        rpod = _pod_with_containers(name, "router")
        rpod["metadata"]["ownerReferences"] = [router_sts_ref]
        api.put(POD, rpod)

    monkeypatch.setattr(
        Topology,
        "instances",
        lambda self, scope: (
            ["engine-1", "engine-2"]
            if scope == ENGINE
            else ["group-1"]
            if scope == GROUP
            else ["gpu-a--gpu-b", "gpu-b--gpu-a"]
            if scope == EDGE
            else []
        ),
    )
    monkeypatch.setattr(
        Topology,
        "related",
        lambda self, relation, instance: (
            ["group-1"]
            if relation == "group"
            else ["gpu-a--gpu-b" if instance == "engine-1" else "gpu-b--gpu-a"]
        ),
    )
    ran_stages: list[tuple[str, str]] = []
    build_runner = KubernetesDeployment.runner

    def stubbed_runner(self):
        runner = build_runner(self)

        def make_action(stage_name):
            def run_stage(context):
                ran_stages.append((stage_name, context.instance))
                if stage_name == "fleet-limits":
                    (context.directory / "fleet.json").write_text(
                        json.dumps(
                            {
                                "engines": [
                                    {"iid": "n1", "url": "http://n1:8000", "role": "prefill"},
                                    {"iid": "n2", "url": "http://n2:8000", "role": "decode"},
                                ],
                                "recovery": {"engine_restart_policy": "individual"},
                            }
                        )
                    )
                products = {}
                for fact in KUBERNETES_GRAPH.stages[stage_name].produces:
                    if fact in ("engine_identity", "sidecar_identity"):
                        products[fact] = {
                            "pod": context.instance,
                            **_container_identity(api, context.instance),
                        }
                    elif fact == "router_identity":
                        products[fact] = {
                            name: _container_identity(api, name)
                            for name in ("router-0", "router-1")
                        }
                    elif fact == "link":
                        products[fact] = {"bandwidth": "fp-" + context.instance}
                    else:
                        products[fact] = {"stage": stage_name, "instance": context.instance}
                return Outcome(products)

            return run_stage

        for name, wrapped in runner.actions.items():
            wrapped.action = make_action(name)  # type: ignore[attr-defined]
        return runner

    monkeypatch.setattr(KubernetesDeployment, "runner", stubbed_runner)
    controller.pump()
    controller.work_once()
    assert status(api)["stage"] == "router-start"

    deleted_pods: list[str] = []
    delete_pod = api.delete
    restarted = False

    def delete_and_recreate(kind, name, **kwargs):
        nonlocal restarted
        existed = delete_pod(kind, name, **kwargs)
        if kind == POD and name == pod_name:
            deleted_pods.append(name)
            restarted = True
            replacement = _pod_with_containers(name, "router", container_id="containerd://r-new")
            replacement["metadata"]["ownerReferences"] = [router_sts_ref]
            api.put(POD, replacement)
        return existed

    monkeypatch.setattr(api, "delete", delete_and_recreate)
    ran_stages.clear()

    url0 = f"http://router-0.routers.{controller.namespace}.svc.cluster.local:8000"
    url1 = f"http://router-1.routers.{controller.namespace}.svc.cluster.local:8000"

    def run_router_job(job):
        holder = url1 if (role == "router" and restarted) else url0
        standby = url0 if holder == url1 else url1
        epoch = 4 if holder == url1 else 3
        payload = {
            "action": "status",
            "router": holder,
            "outcome": "ok",
            "lease": {
                "router": holder,
                "epoch": epoch,
                "holder": "router-1" if holder == url1 else "router-0",
            },
            "routers": [
                {"url": holder, "answered": True, "ready": True, "reason": None},
                {"url": standby, "answered": True, "ready": False, "reason": "shadowing"},
            ],
            "membership": {
                "generation": 1,
                "engines": [
                    {"engine": "n1", "state": "active", "accepts_new": True},
                    {"engine": "n2", "state": "active", "accepts_new": True},
                ],
            },
        }
        return "Complete", gate_log({"result.json": json.dumps(payload).encode()})

    api.run_job = run_router_job
    request(api, controller, kubernetes_fleet.Request(NONCE, "restart", role=role).value())

    assert controller.fleet_requests.fleet_once() == 1

    found = answer(api)
    assert (found["verb"], found["outcome"]) == ("restart", "ok")
    doc = json.loads(found["result"])
    assert deleted_pods == [pod_name]
    assert ("router-start", "") in ran_stages
    assert doc["role"] == role
    assert [step["step"] for step in doc["steps"]] == ["stop", "start", "verify"]
    expected_holder = url1 if role == "router" else url0
    expected_shadow = url0 if role == "router" else url1
    assert (doc["router"], doc["shadowing"]) == (expected_holder, expected_shadow)


def test_a_router_restart_request_refuses_when_other_router_is_not_ready(ran, api, run_directory):
    add_stage(run_directory, "router-start")
    limits = add_stage(run_directory, "fleet-limits")
    (limits / "fleet.json").write_text(json.dumps({"engines": [{"iid": "n1"}]}))
    router_parent = api.put(
        STATEFUL_SET, {"metadata": {"name": "routers", "ownerReferences": [OWNER]}}
    )
    router_sts_ref = {
        "kind": "StatefulSet",
        "name": "routers",
        "uid": router_parent["metadata"]["uid"],
        "controller": True,
    }
    for name in ("router-0", "router-1"):
        rpod = _pod_with_containers(name, "router")
        rpod["metadata"]["ownerReferences"] = [router_sts_ref]
        api.put(POD, rpod)
    url0 = f"http://router-0.routers.{ran.namespace}.svc.cluster.local:8000"
    url1 = f"http://router-1.routers.{ran.namespace}.svc.cluster.local:8000"

    def run_router_job(_job):
        payload = {
            "action": "status",
            "router": url0,
            "outcome": "degraded",
            "lease": {"router": url0, "epoch": 3, "holder": "router-0"},
            "routers": [
                {"url": url0, "answered": True, "ready": True, "reason": None},
                {"url": url1, "answered": False, "ready": False, "reason": "no answer"},
            ],
            "membership": {"generation": 1, "engines": []},
        }
        return "Complete", gate_log({"result.json": json.dumps(payload).encode()})

    api.run_job = run_router_job
    request(api, ran, kubernetes_fleet.Request(NONCE, "restart", role="router").value())

    assert ran.fleet_requests.fleet_once() == 1

    found = answer(api)
    assert (found["verb"], found["outcome"]) == ("restart", "refused")
    assert api.get(POD, "router-0") is not None
    assert api.get(POD, "router-1") is not None


def test_wait_fleet_requests_forward_wait_and_scale_timeout_and_job_deadline(
    ran, api, run_directory, clock
):
    add_stage(run_directory, "router-start")
    limits = add_stage(run_directory, "fleet-limits")
    (limits / "fleet.json").write_text(json.dumps({"engines": [{"iid": "n1"}, {"iid": "n2"}]}))
    captured_jobs: list[tuple[int, dict]] = []

    def run_job(job):
        script = job["spec"]["template"]["spec"]["containers"][0]["command"][-1]
        marker = "--request "
        part = script.split(marker, 1)[1]
        import shlex as _shlex

        req_payload = json.loads(_shlex.split(part)[0])
        captured_jobs.append((job["spec"]["activeDeadlineSeconds"], req_payload))
        result = json.dumps({"action": req_payload["verb"], "outcome": "ok"}).encode()
        return "Complete", gate_log({"result.json": result})

    api.run_job = run_job
    for index, req in enumerate(
        (
            kubernetes_fleet.Request("1" * 32, "drain", ("n1",), 1200.0, wait=True),
            kubernetes_fleet.Request("2" * 32, "drain", deadline_s=900.0, wave=True, wait=True),
            kubernetes_fleet.Request("3" * 32, "remove", ("n2",), 1500.0, wait=True),
        )
    ):
        if index:
            clock.sleep(kubernetes_fleet.REQUEST_INTERVAL_SECONDS + 1.0)
        request(api, ran, req.value())
        assert ran.fleet_requests.fleet_once() == 1

    assert len(captured_jobs) == 3
    assert captured_jobs[0][1]["wait"] is True
    assert captured_jobs[0][1]["timeout_s"] == 1320.0
    assert captured_jobs[0][0] >= 1380
    assert captured_jobs[1][1]["wave"] is True
    assert captured_jobs[1][1]["wait"] is True
    assert captured_jobs[1][1]["timeout_s"] == 1020.0
    assert captured_jobs[1][0] >= 1080
    assert captured_jobs[2][1]["verb"] == "remove"
    assert captured_jobs[2][1]["wait"] is True
    assert captured_jobs[2][1]["timeout_s"] == 1620.0
    assert captured_jobs[2][0] >= 1680


def test_watches_run_concurrently_with_fleet_requests_and_clean_up_on_stop_or_expiry(
    ran, api, run_directory, clock
):
    from narwhal.runtime.kubernetes_api import JOB

    from .conftest import job_pod

    add_stage(run_directory, "router-start")
    limits = add_stage(run_directory, "fleet-limits")
    (limits / "fleet.json").write_text(json.dumps({"engines": [{"iid": "n1"}]}))

    watch_nonce = "a" * 32
    sample_lines = "\n".join(
        "narwhal-watch "
        + json.dumps(
            {
                "seq": n,
                "at": 100.0 + n,
                "router": "http://router-0:8000",
                "state": {"pools": {"prefill": ["n1"]}},
                "metrics": "narwhal_served_total 5",
            }
        )
        for n in (1, 2, 3)
    )

    api.run_job = None
    ran.fleet_requests._fleet_running = "b" * 32
    try:
        fleet_obj = api.get(FLEET, "fleet")
        fleet_obj["metadata"]["annotations"] = {
            kubernetes_fleet.WATCH_REQUEST: kubernetes_fleet.WatchRequest(
                watch_nonce, interval_s=1.0, ttl_s=10.0
            ).value()
        }
        api.put(FLEET, fleet_obj, event="MODIFIED")
        ran.pump()
        assert ran.watches.watch_once() == 1
        [created_job] = [
            job
            for job in api.list(JOB).items
            if "watch" in " ".join(job["spec"]["template"]["spec"]["containers"][0]["command"])
        ]
        watch_job_name = created_job["metadata"]["name"]
        spoofed = job_pod(created_job, "Running")
        spoofed["metadata"]["name"] = f"{watch_job_name}-spoof"
        spoofed["metadata"]["ownerReferences"] = [
            {"kind": "Job", "uid": "wrong-uid", "controller": True}
        ]
        api.put(POD, spoofed)
        api.logs[f"{watch_job_name}-spoof"] = b'narwhal-watch {"seq":99,"at":1,"error":"spoof"}\n'
        ran.watches.watch_once()
        assert "watch" not in status(api)

        api.delete(POD, f"{watch_job_name}-spoof")
        running_pod = job_pod(created_job, "Running")
        running_pod["status"]["containerStatuses"] = [
            {"name": "gate", "state": {"running": {"startedAt": "2026-01-01T00:00:00Z"}}}
        ]
        api.put(POD, running_pod)
        api.logs[running_pod["metadata"]["name"]] = (sample_lines + "\n").encode()
        ran.watches.watch_once()
    finally:
        ran.fleet_requests._fleet_running = None

    watch_entries = status(api)["watch"]
    matched = next(item for item in watch_entries if item["nonce"] == watch_nonce)
    published = json.loads(matched["result"])
    assert [item["seq"] for item in published] == [2, 3]
    assert matched["job"] == watch_job_name
    assert api.get(JOB, watch_job_name) is not None

    stop_nonce = "c" * 32
    fleet_obj = api.get(FLEET, "fleet")
    fleet_obj["metadata"]["annotations"] = {
        kubernetes_fleet.WATCH_REQUEST: kubernetes_fleet.WatchRequest(
            stop_nonce, interval_s=1.0, ttl_s=0.0
        ).value()
    }
    api.put(FLEET, fleet_obj, event="MODIFIED")
    ran.pump()
    ran.watches.watch_once()
    assert api.get(JOB, watch_job_name) is None

    expiring_nonce = "d" * 32
    fleet_obj = api.get(FLEET, "fleet")
    fleet_obj["metadata"]["annotations"] = {
        kubernetes_fleet.WATCH_REQUEST: kubernetes_fleet.WatchRequest(
            expiring_nonce, interval_s=1.0, ttl_s=5.0
        ).value()
    }
    api.put(FLEET, fleet_obj, event="MODIFIED")
    ran.pump()
    ran.watches.watch_once()
    [expiring_job] = [
        job
        for job in api.list(JOB).items
        if "watch" in " ".join(job["spec"]["template"]["spec"]["containers"][0]["command"])
    ]
    clock.sleep(6.0)
    ran.watches.watch_once()
    assert api.get(JOB, expiring_job["metadata"]["name"]) is None


def test_wait_fleet_requests_respect_explicit_timeout_and_default_600s(
    ran, api, run_directory, clock
):
    add_stage(run_directory, "router-start")
    limits = add_stage(run_directory, "fleet-limits")
    (limits / "fleet.json").write_text(json.dumps({"engines": [{"iid": "n1"}, {"iid": "n2"}]}))
    captured: list[tuple[int, dict]] = []

    def run_job(job):
        import shlex as _shlex

        script = job["spec"]["template"]["spec"]["containers"][0]["command"][-1]
        req_payload = json.loads(_shlex.split(script.split("--request ", 1)[1])[0])
        captured.append((job["spec"]["activeDeadlineSeconds"], req_payload))
        result = json.dumps({"action": req_payload["verb"], "outcome": "ok"}).encode()
        return "Complete", gate_log({"result.json": result})

    api.run_job = run_job
    for index, req in enumerate(
        (
            kubernetes_fleet.Request("4" * 32, "drain", ("n1",), wait=True),
            kubernetes_fleet.Request("5" * 32, "drain", ("n1",), 300.0, wait=True, timeout_s=900.0),
            kubernetes_fleet.Request("6" * 32, "remove", ("n2",), 60.0, wait=True, timeout_s=20.0),
        )
    ):
        if index:
            clock.sleep(kubernetes_fleet.REQUEST_INTERVAL_SECONDS + 1.0)
        request(api, ran, req.value())
        assert ran.fleet_requests.fleet_once() == 1

    assert captured[0][1]["timeout_s"] == 600.0
    assert captured[0][0] >= 660
    assert captured[1][1]["timeout_s"] == 900.0
    assert captured[1][0] >= 960
    assert captured[2][1]["timeout_s"] == 20.0
    assert captured[2][0] >= 360


def test_watches_forget_defers_job_deletion_when_lease_invalid_and_skips_configmap_delete(
    ran, api, run_directory
):
    from narwhal.runtime.kubernetes_api import CONFIG_MAP, JOB

    add_stage(run_directory, "router-start")
    limits = add_stage(run_directory, "fleet-limits")
    (limits / "fleet.json").write_text(json.dumps({"engines": [{"iid": "n1"}]}))
    api.run_job = None

    fleet_obj = api.get(FLEET, "fleet")
    fleet_obj["metadata"]["annotations"] = {
        kubernetes_fleet.WATCH_REQUEST: kubernetes_fleet.WatchRequest(
            "e" * 32, interval_s=1.0, ttl_s=30.0
        ).value()
    }
    api.put(FLEET, fleet_obj, event="MODIFIED")
    ran.pump()
    assert ran.watches.watch_once() == 1
    [watch_job] = [
        job
        for job in api.list(JOB).items
        if "watch" in " ".join(job["spec"]["template"]["spec"]["containers"][0]["command"])
    ]
    job_name = watch_job["metadata"]["name"]

    delete_calls: list[tuple[object, str]] = []
    orig_delete = ran.writer.delete

    def record_delete(kind, name, **kwargs):
        delete_calls.append((kind, name))
        if not ran.lease.valid():
            raise RuntimeError("unfenced delete while lease invalid")
        return orig_delete(kind, name, **kwargs)

    ran.writer.delete = record_delete  # type: ignore[method-assign]
    ran.lease.is_valid = False
    api.put(FLEET, fleet_obj, event="DELETED")
    api.objects.pop(("narwhalfleets", "fleet"), None)
    ran.pump()
    assert delete_calls == []
    assert api.get(JOB, job_name) is not None

    ran.lease.is_valid = True
    ran.watches.watch_once()
    assert api.get(JOB, job_name) is None
    assert (JOB, job_name) in delete_calls
    assert not any(kind == CONFIG_MAP for kind, _ in delete_calls)
