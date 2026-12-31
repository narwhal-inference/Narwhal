"""Controller execution and status reporting for Kubernetes fleet requests."""

from __future__ import annotations

import contextlib
import json
import shlex
import threading
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from narwhal.runtime import kubernetes_api
from narwhal.runtime.kubernetes_api import (
    POD,
    STATEFUL_SET,
    KubernetesError,
    NotFound,
)

from ....fleet import actions as fleet_actions
from ....fleet import record as fleet_record
from ....fleet import restart as fleet_restart
from ....fleet import warm_standby as fleet_warm_standby
from ...pipeline import run_record
from ...pipeline.runner.contract import Cancelled, Interrupted, check_directory
from ...remote import StepFailed
from ...spec.inputs import InputError
from .. import fleet as kubernetes_fleet
from .. import objects as kubernetes_objects
from ..fleet import FLEET_REQUEST
from ..target import deployment as kubernetes_target
from ..target.deployment import FLEET
from ..target.engines import START_SECONDS
from . import controller as controller_module
from . import fleets, log, passes, reconcile, runs

if TYPE_CHECKING:
    from .controller import Controller


def _nonce_of(value: object) -> tuple[str, str]:
    """Extract `(nonce, verb)` from request annotation JSON, or return `("", "")`."""
    try:
        found = json.loads(str(value))
    except ValueError:
        return "", ""
    if not isinstance(found, dict):
        return "", ""
    nonce, verb = found.get("nonce"), found.get("verb")
    if not isinstance(nonce, str) or not kubernetes_fleet.NONCE.fullmatch(nonce):
        return "", ""
    return nonce, verb if isinstance(verb, str) else ""


class FleetRequests:
    """Queue and worker for NarwhalFleet operation requests and status answers."""

    def __init__(self, controller: Controller) -> None:
        self.controller = controller
        self._fleet_pending: dict[str, dict[str, Any]] = {}
        self._fleet_seen: dict[str, str] = {}
        self._fleet_wake = threading.Event()
        self._fleet_last: dict[str, float] = {}
        self._fleet_running: str | None = None

    def forget(self, uid: str) -> None:
        """Clear the last request timestamp recorded for a deleted fleet UID."""
        self._fleet_last.pop(uid, None)

    def take_fleet_request(
        self, object_key: str, fleet: Mapping[str, Any], *, deleted: bool
    ) -> None:
        """Enqueue a new fleet request annotation, or refuse it when another request runs."""
        with self.controller.lock:
            if deleted:
                self._fleet_pending.pop(object_key, None)
                self._fleet_seen.pop(object_key, None)
                return
            annotations = (fleet.get("metadata") or {}).get("annotations") or {}
            value = annotations.get(FLEET_REQUEST)
            if not isinstance(value, str) or self._fleet_seen.get(object_key) == value:
                return
            self._fleet_seen[object_key] = value
            running = self._fleet_running
        if running is not None and self.controller.lease.valid():
            nonce, verb = _nonce_of(value)
            if nonce and nonce != running:
                self._fleet_answer(
                    fleet, kubernetes_fleet.refused(nonce, verb, kubernetes_fleet.RUNNING)
                )
                return
        with self.controller.lock:
            self._fleet_pending[object_key] = dict(fleet)
        self._fleet_wake.set()

    def fleet_once(self) -> int:
        """Process rate-eligible pending fleet requests and return the batch count."""
        if not self.controller.lease.valid():
            return 0
        with self.controller.lock:
            pending, self._fleet_pending = self._fleet_pending, {}
            self._fleet_wake.clear()
        for object_key, fleet in pending.items():
            uid = fleets.uid(fleet)
            last = self._fleet_last.get(uid)
            if (
                last is not None
                and self.controller.monotonic() - last < kubernetes_fleet.REQUEST_INTERVAL_SECONDS
            ):
                with self.controller.lock:
                    self._fleet_pending.setdefault(object_key, fleet)
                continue
            try:
                if self._fleet_request(fleet):
                    self._fleet_last[uid] = self.controller.monotonic()
            except Exception:
                log.log.exception("fleet request of %s failed", object_key)
        return len(pending)

    def _fleet_request(self, fleet: Mapping[str, Any]) -> bool:
        """Execute one pending fleet request and return True when an answer entered status."""
        uid = fleets.uid(fleet)
        value = ((fleet.get("metadata") or {}).get("annotations") or {}).get(FLEET_REQUEST)
        try:
            request = kubernetes_fleet.Request.parse(value)
        except ValueError as exc:
            log.log.warning("fleet request refused: %s", exc)
            nonce, verb = _nonce_of(value)
            if nonce:
                self._fleet_answer(
                    fleet,
                    kubernetes_fleet.refused(nonce, verb, passes.message(str(exc))),
                )
                return True
            return False
        status = fleet.get("status") if isinstance(fleet.get("status"), dict) else {}
        answered = self.controller.fleet_answers.get(uid, (status or {}).get("fleetRequests") or [])
        found = [entry for entry in answered if entry.get("nonce") == request.nonce]
        if found and kubernetes_fleet.in_flight(found[0]):
            message = "the controller restarted while the request ran"
            if request.verb != "status":
                message += (
                    f"; whether the router ran the {request.verb} is unknown, so check with "
                    "narwhal fleet status before you repeat it"
                )
            self._fleet_answer(
                fleet,
                kubernetes_fleet.refused(request.nonce, request.verb, passes.message(message)),
            )
            return True
        if found:
            return False
        directory = runs.run_directory(self.controller.state, self.controller.namespace, uid)
        with self.controller.lock:
            self._fleet_running = request.nonce
        try:
            try:
                if not (directory / run_record.RECORD).is_file():
                    raise ValueError("the controller has written no run record for the fleet yet")
                check_directory(directory)
                deployment = self.controller.reconciler.deployment(
                    directory, self.controller.env(fleet)
                )
                self._fleet_answer(fleet, {"nonce": request.nonce, "verb": request.verb})
                started = datetime.now(UTC).isoformat()
                if request.verb == "restart":
                    document = self._restart_request(fleet, deployment, directory, request)
                elif request.verb == "cordon":
                    document = self._cordon_request(fleet, deployment, directory, request)
                elif request.verb == "restore":
                    document = self._restore_request(fleet, deployment, directory, request)
                else:
                    document = deployment.routers.fleet_request(
                        request.nonce,
                        request.verb,
                        request.engines,
                        request.deadline_s,
                        request.entry,
                        wave=request.wave,
                        wait=request.wait,
                        timeout_s=request.timeout_s,
                    )
            except (
                InputError,
                KubernetesError,
                StepFailed,
                OSError,
                ValueError,
                LookupError,
            ) as exc:
                message = "; ".join(exc.problems) if isinstance(exc, InputError) else str(exc)
                self._fleet_answer(
                    fleet,
                    kubernetes_fleet.refused(request.nonce, request.verb, passes.message(message)),
                )
                return True
            except (Interrupted, Cancelled) as exc:
                message = f"the router-check Job was interrupted ({exc})"
                if request.verb != "status":
                    message += (
                        f"; whether the router ran the {request.verb} is unknown, so check with "
                        "narwhal fleet status before you repeat it"
                    )
                self._fleet_answer(
                    fleet,
                    kubernetes_fleet.refused(request.nonce, request.verb, passes.message(message)),
                )
                return True
            job = kubernetes_objects.job_name("router-check", uid, "fleet", request.nonce, 0, 0)
            document = {
                **document,
                "target": kubernetes_target.TARGET,
                "namespace": self.controller.namespace,
                "nonce": request.nonce,
                "at": started,
                "finished_at": datetime.now(UTC).isoformat(),
            }
            if request.verb in kubernetes_fleet.ACTIONS:
                try:
                    fleet_record.append(directory, document)
                except (OSError, ValueError) as exc:
                    log.log.warning("fleet request %s not logged: %s", request.nonce, exc)
            log.log.info(
                "fleet request %s: %s %s", request.nonce, request.verb, document.get("outcome")
            )
            self._fleet_answer(fleet, kubernetes_fleet.answer(request, document, job))
            return True
        finally:
            with self.controller.lock:
                self._fleet_running = None

    def _reconcile_after_pod_delete(
        self,
        fleet: Mapping[str, Any],
        deployment: kubernetes_target.KubernetesDeployment,
        directory: Path,
    ) -> str | None:
        """Run one reconcile pass after pod deletion and return any failure message."""
        with contextlib.suppress(FileNotFoundError):
            (directory / reconcile.STALL_FILE).unlink()
        object_key = kubernetes_api.key(fleet)
        with self.controller.lock:
            mark = self.controller._pass_seq
        self.controller.queue.add(object_key)
        deadline = self.controller.monotonic() + float(START_SECONDS)
        while True:
            with self.controller.lock:
                has_worker = self.controller._worker_threads > 0
            if not has_worker:
                self.controller.work_once(0.0)
            with self.controller.lock:
                reconciling = object_key in self.controller._reconciling
                finished = self.controller._pass_finished.get(object_key)
            if not reconciling and finished is not None and finished[0] > mark:
                finished_seq, outcome = finished
                if (directory / reconcile.STALL_FILE).is_file() or (
                    outcome is not None and outcome.stalled is not None
                ):
                    break
                if outcome is None or not outcome.retrying:
                    break
                mark = finished_seq
            if not self.controller.lease.valid() or self.controller.monotonic() >= deadline:
                return "the reconcile pass did not finish in time"
            deployment.sleep(1.0)
        stall_path = directory / reconcile.STALL_FILE
        if stall_path.is_file():
            stall = json.loads(stall_path.read_text(encoding="utf-8"))
            return str(stall.get("message") or "a reconcile stage failed")
        return None

    def _delete_controlled_pod(
        self,
        deployment: kubernetes_target.KubernetesDeployment,
        pod_name: str,
    ) -> str | None:
        """Delete a fleet-controlled pod, wait for termination, and return any stop reason."""
        cluster = deployment.cluster()
        live_pod = cluster.get(POD, pod_name)
        if live_pod is None:
            return "already stopped"
        if not deployment.controls(cluster, live_pod):
            raise ValueError(f"pod {pod_name} is not controlled by this NarwhalFleet")
        old_uid = (live_pod.get("metadata") or {}).get("uid")
        deployment.remove(cluster, POD, pod_name)
        stop_deadline = self.controller.monotonic() + 120.0
        while True:
            current_pod = cluster.get(POD, pod_name)
            if current_pod is None or (current_pod.get("metadata") or {}).get("uid") != old_uid:
                return None
            if not self.controller.lease.valid() or self.controller.monotonic() >= stop_deadline:
                raise ValueError(f"pod {pod_name} did not terminate in time")
            deployment.sleep(1.0)

    def _restart_router_request(
        self,
        fleet: Mapping[str, Any],
        deployment: kubernetes_target.KubernetesDeployment,
        directory: Path,
        request: kubernetes_fleet.Request,
    ) -> dict[str, Any]:
        """Check readiness, delete the router pod, reconcile the fleet, and check lease state."""
        role = str(request.role)
        pod_name = fleet_restart.ROUTER_ROLE_PODS[role]
        ns = self.controller.namespace
        outage_flag = " --allow-outage" if request.allow_outage else ""
        restart_cmd = fleet_restart.kubernetes_command(
            f"fleet restart --role {shlex.quote(role)}{outage_flag}", ns
        )
        deploy_status_cmd = fleet_restart.kubernetes_command("deploy status", ns)
        fleet_status_cmd = fleet_restart.kubernetes_command("fleet status", ns)

        deployment.recorded("router-start")
        urls = deployment.routers.router_urls()
        precheck_doc = deployment.routers.fleet_request(
            f"{request.nonce}-precheck", "status", (), None
        )
        refusal_message, _ = fleet_restart.precheck_router_status(
            role, precheck_doc, urls, allow_outage=request.allow_outage
        )
        if refusal_message:
            step: dict[str, Any] = {
                "step": "precheck",
                "role": role,
                "outcome": fleet_actions.REFUSED,
                "error": refusal_message,
            }
            return fleet_restart.build_router_document(
                role,
                [step],
                outcome=fleet_actions.REFUSED,
                router=precheck_doc.get("router"),
                routers=precheck_doc.get("routers"),
                error=f"restart {role} precheck: {refusal_message}",
            )

        steps: list[dict[str, Any]] = []
        try:
            stop_reason = self._delete_controlled_pod(deployment, pod_name)
        except (KubernetesError, OSError, ValueError) as exc:
            steps.append(
                {
                    "step": "stop",
                    "role": role,
                    "pod": pod_name,
                    "outcome": fleet_actions.FAILED,
                    "error": str(exc),
                    "continue_with": restart_cmd,
                }
            )
            return fleet_restart.build_router_document(
                role,
                steps,
                outcome=fleet_actions.FAILED,
                error=f"restart {role} stop: {exc}; continue with: {restart_cmd}",
                continue_with=restart_cmd,
            )
        steps.append(
            {
                "step": "stop",
                "role": role,
                "pod": pod_name,
                "outcome": fleet_actions.OK,
                **({"reason": stop_reason} if stop_reason else {}),
            }
        )

        reconcile_error = self._reconcile_after_pod_delete(fleet, deployment, directory)
        if reconcile_error is not None:
            steps.append(
                {
                    "step": "start",
                    "role": role,
                    "pod": pod_name,
                    "outcome": fleet_actions.FAILED,
                    "error": reconcile_error,
                    "continue_with": deploy_status_cmd,
                }
            )
            return fleet_restart.build_router_document(
                role,
                steps,
                outcome=fleet_actions.FAILED,
                error=(
                    f"restart {role} start: {reconcile_error}; continue with: {deploy_status_cmd}"
                ),
                continue_with=deploy_status_cmd,
            )
        steps.append({"step": "start", "role": role, "pod": pod_name, "outcome": fleet_actions.OK})

        paired = len(urls) >= 2
        verify_doc: dict[str, Any] = {}
        holder_url: str | None = None
        shadow_url: str | None = None
        detail: str | None = "no router holds the lease"
        verified = False
        verify_deadline = self.controller.monotonic() + fleet_restart.VERIFY_SECONDS
        attempt = 0
        while True:
            attempt += 1
            verify_doc = deployment.routers.fleet_request(
                f"{request.nonce}-verify-{attempt}", "status", (), None
            )
            verified, holder_url, shadow_url, detail = fleet_restart.check_router_verified(
                verify_doc, paired=paired
            )
            if verified or self.controller.monotonic() >= verify_deadline or attempt >= 5:
                break
            deployment.sleep(1.0)

        if not verified:
            steps.append(
                {
                    "step": "verify",
                    "role": role,
                    **({"router": holder_url} if holder_url else {}),
                    "outcome": fleet_actions.FAILED,
                    "error": detail,
                    "continue_with": fleet_status_cmd,
                }
            )
            return fleet_restart.build_router_document(
                role,
                steps,
                outcome=fleet_actions.FAILED,
                router=holder_url,
                lease=verify_doc.get("lease"),
                routers=verify_doc.get("routers"),
                error=f"restart {role} verify: {detail}; continue with: {fleet_status_cmd}",
                continue_with=fleet_status_cmd,
            )
        steps.append(
            {
                "step": "verify",
                "role": role,
                **({"router": holder_url} if holder_url else {}),
                "outcome": fleet_actions.OK,
                **({"reason": detail} if detail else {}),
            }
        )
        return fleet_restart.build_router_document(
            role,
            steps,
            outcome=fleet_actions.OK,
            router=holder_url,
            shadowing=shadow_url,
            lease=verify_doc.get("lease"),
            routers=verify_doc.get("routers"),
        )

    def _restart_request(
        self,
        fleet: Mapping[str, Any],
        deployment: kubernetes_target.KubernetesDeployment,
        directory: Path,
        request: kubernetes_fleet.Request,
    ) -> dict[str, Any]:
        """Restart one engine or router pod, reconcile the fleet, and check readiness."""
        if request.role is not None:
            return self._restart_router_request(fleet, deployment, directory, request)
        iid = request.engines[0]
        ns = self.controller.namespace
        wave_cmd = fleet_restart.kubernetes_command("fleet drain --wave", ns)
        restart_cmd = fleet_restart.kubernetes_command(f"fleet restart {shlex.quote(iid)}", ns)
        status_cmd = fleet_restart.kubernetes_command("deploy status", ns)
        readmit_cmd = fleet_restart.kubernetes_command(f"fleet readmit {shlex.quote(iid)}", ns)

        deployment.recorded("router-start")
        role, refusal_message, needs_wave = fleet_restart.precheck_run(
            directory, iid, deployment.env
        )
        if refusal_message:
            cont = wave_cmd if needs_wave else None
            step: dict[str, Any] = {
                "step": "precheck",
                "engine": iid,
                "outcome": fleet_actions.REFUSED,
                "error": refusal_message,
                **({"continue_with": cont} if cont else {}),
            }
            return fleet_restart.build_document(
                iid,
                [step],
                outcome=fleet_actions.REFUSED,
                error=f"restart {iid} precheck: {refusal_message}",
                continue_with=cont,
            )

        steps: list[dict[str, Any]] = []
        drain_doc = deployment.routers.fleet_request(
            f"{request.nonce}-drain", "drain", (iid,), request.deadline_s, wait=True, restart=True
        )
        router = drain_doc.get("router")
        if drain_doc.get("outcome") != fleet_actions.OK:
            changes = drain_doc.get("changes") or [{}]
            cause = str(changes[0].get("error") or drain_doc.get("error") or "drain failed")
            if (
                drain_doc.get("outcome") == fleet_actions.REFUSED
                or "whole_wave" in cause
                or "whole-wave" in cause
            ):
                cont = wave_cmd if "wave" in cause else None
                step = {
                    "step": "precheck",
                    "engine": iid,
                    **({"router": router} if router else {}),
                    "outcome": fleet_actions.REFUSED,
                    "error": cause,
                    **({"continue_with": cont} if cont else {}),
                }
                return fleet_restart.build_document(
                    iid,
                    [step],
                    outcome=fleet_actions.REFUSED,
                    router=router,
                    error=f"restart {iid} precheck: {cause}",
                    continue_with=cont,
                )
            step = {
                "step": "drain",
                "engine": iid,
                **({"router": router} if router else {}),
                "outcome": fleet_actions.FAILED,
                "error": cause,
                "continue_with": restart_cmd,
            }
            return fleet_restart.build_document(
                iid,
                [step],
                outcome=fleet_actions.FAILED,
                router=router,
                error=f"restart {iid} drain: {cause}; continue with: {restart_cmd}",
                continue_with=restart_cmd,
            )
        drain_reason = (drain_doc.get("changes") or [{}])[0].get("reason")
        steps.append(
            {
                "step": "drain",
                "engine": iid,
                **({"router": router} if router else {}),
                "outcome": fleet_actions.OK,
                **({"reason": drain_reason} if drain_reason else {}),
            }
        )

        pod_name = deployment.engine_stages.pod_name(role)
        recorded_start = (
            run_record.read(directory)
            .get("stages", {})
            .get(run_record.key("engine-start", role), {})
        )
        recorded_pod = (recorded_start.get("products") or {}).get("engine_identity", {}).get("pod")
        if isinstance(recorded_pod, str) and recorded_pod:
            pod_name = recorded_pod

        delete_cmd = f"kubectl delete pod {shlex.quote(pod_name)} --namespace {shlex.quote(ns)}"
        try:
            stop_reason = self._delete_controlled_pod(deployment, pod_name)
        except (KubernetesError, OSError, ValueError) as exc:
            steps.append(
                {
                    "step": "stop",
                    "engine": iid,
                    "pod": pod_name,
                    "outcome": fleet_actions.FAILED,
                    "error": str(exc),
                    "continue_with": delete_cmd,
                }
            )
            return fleet_restart.build_document(
                iid,
                steps,
                outcome=fleet_actions.FAILED,
                router=router,
                error=f"restart {iid} stop: {exc}; continue with: {delete_cmd}",
                continue_with=delete_cmd,
            )
        steps.append(
            {
                "step": "stop",
                "engine": iid,
                "pod": pod_name,
                "outcome": fleet_actions.OK,
                **({"reason": stop_reason} if stop_reason else {}),
            }
        )

        reconcile_error = self._reconcile_after_pod_delete(fleet, deployment, directory)
        if reconcile_error is not None:
            steps.append(
                {
                    "step": "start",
                    "engine": iid,
                    "pod": pod_name,
                    "outcome": fleet_actions.FAILED,
                    "error": reconcile_error,
                    "continue_with": status_cmd,
                }
            )
            return fleet_restart.build_document(
                iid,
                steps,
                outcome=fleet_actions.FAILED,
                router=router,
                error=f"restart {iid} start: {reconcile_error}; continue with: {status_cmd}",
                continue_with=status_cmd,
            )
        steps.append({"step": "start", "engine": iid, "pod": pod_name, "outcome": fleet_actions.OK})

        status_doc: dict[str, Any] = {}
        final_router = router
        row: Mapping[str, Any] | None = None
        for attempt in range(3):
            suffix = "verify" if attempt == 0 else f"verify-{attempt + 1}"
            status_doc = deployment.routers.fleet_request(
                f"{request.nonce}-{suffix}", "status", (), None
            )
            final_router = status_doc.get("router") or final_router
            engines = ((status_doc.get("membership") or {}).get("engines")) or []
            row = next((item for item in engines if item.get("engine") == iid), None)
            if row is not None and row.get("state") == "active" and row.get("accepts_new"):
                break
            if row is None or row.get("state") == "blocked" or attempt == 2:
                break
            deployment.sleep(2.0)
        if row is not None and row.get("state") == "active" and row.get("accepts_new"):
            steps.append(
                {
                    "step": "readmit",
                    "engine": iid,
                    **({"router": final_router} if final_router else {}),
                    "outcome": fleet_actions.OK,
                }
            )
            return fleet_restart.build_document(
                iid, steps, outcome=fleet_actions.OK, router=final_router
            )
        if row is None:
            cause = str(status_doc.get("error") or f"{iid} is not in router membership")
        else:
            placed = "in placement" if row.get("accepts_new") else "out of placement"
            detail = f": {row['error']}" if row.get("error") else ""
            cause = f"{iid} is {row.get('state')} ({placed}){detail}"
        steps.append(
            {
                "step": "readmit",
                "engine": iid,
                **({"router": final_router} if final_router else {}),
                "outcome": fleet_actions.FAILED,
                "error": cause,
                "continue_with": readmit_cmd,
            }
        )
        return fleet_restart.build_document(
            iid,
            steps,
            outcome=fleet_actions.FAILED,
            router=final_router,
            error=f"restart {iid} readmit: {cause}; continue with: {readmit_cmd}",
            continue_with=readmit_cmd,
        )

    def _cordon_request(
        self,
        fleet: Mapping[str, Any],
        deployment: kubernetes_target.KubernetesDeployment,
        directory: Path,
        request: kubernetes_fleet.Request,
    ) -> dict[str, Any]:
        """Drain selected Kubernetes engine pods to 0 GPU HBM and record cordon state."""
        _ = fleet
        deployment.recorded("router-start")
        fleet_doc = json.loads(
            (deployment.recorded("fleet-limits") / "fleet.json").read_text(encoding="utf-8")
        )
        fleet_engines = list(fleet_doc.get("engines") or [])
        targets = fleet_warm_standby.select_engines(
            fleet_engines,
            engines=request.engines,
            node=request.node,
            group=request.group,
        )
        store = fleet_warm_standby.CordonStore(directory)
        tree_sha = str(
            deployment.env.get("NARWHAL_MODEL_TREE_SHA256") or deployment.nodes.pinned_tree() or ""
        )
        profile_path = str((fleet_doc.get("profiles") or {}).get("path") or "")
        calibration_path = str(
            (fleet_doc.get("engine") or {}).get("first_token_calibration_path") or ""
        )
        engine_ids = [str(entry["iid"]) for entry in targets]
        steps: list[dict[str, Any]] = []
        cordoned_records: list[dict[str, Any]] = []
        router: str | None = None
        cluster = deployment.cluster()
        sts_members: dict[str, set[str]] = {}
        for entry in fleet_engines:
            eid = str(entry["iid"])
            erole = fleet_warm_standby._engine_role_for(eid, fleet_engines)
            sts_name = deployment.engine_stages.statefulset_name(erole)
            sts_members.setdefault(sts_name, set()).add(eid)

        target_set = set(engine_ids) | set(store.load())
        scaled_sts: set[str] = set()
        for idx, entry in enumerate(targets):
            iid = str(entry["iid"])
            role = fleet_warm_standby._engine_role_for(iid, fleet_engines, idx + 1)
            remove_doc = deployment.routers.fleet_request(
                f"{request.nonce}-cordon-{idx}",
                "remove",
                (iid,),
                request.deadline_s,
                wait=True,
            )
            router = remove_doc.get("router") or router
            change = (remove_doc.get("changes") or [{}])[0]
            if remove_doc.get("outcome") != fleet_actions.OK or not change.get("left"):
                outcome = str(remove_doc.get("outcome") or fleet_actions.FAILED)
                if outcome == fleet_actions.OK:
                    outcome = fleet_actions.FAILED
                cause = str(change.get("error") or remove_doc.get("error") or "drain failed")
                steps.append(
                    {
                        "action": "cordon",
                        "step": "drain",
                        "engine": iid,
                        **({"router": router} if router else {}),
                        "outcome": outcome,
                        "error": cause,
                    }
                )
                return fleet_warm_standby.build_document(
                    "cordon",
                    engine_ids,
                    steps,
                    outcome=outcome,
                    router=router,
                    error=f"cordon {iid} drain: {cause}",
                    extra={"cordoned": cordoned_records},
                )
            steps.append(
                {
                    "action": "cordon",
                    "step": "drain",
                    "engine": iid,
                    **({"router": router} if router else {}),
                    "outcome": fleet_actions.OK,
                    "reason": "drained and left membership with zero dropped streams",
                }
            )
            pod_name = deployment.engine_stages.pod_name(role)
            sts_name = deployment.engine_stages.statefulset_name(role)
            try:
                if (
                    sts_members.get(sts_name, set()).issubset(target_set)
                    and sts_name not in scaled_sts
                ):
                    sts = cluster.get(STATEFUL_SET, sts_name)
                    if sts is not None and deployment.controls(cluster, sts):
                        cluster.patch(
                            STATEFUL_SET,
                            sts_name,
                            [{"op": "replace", "path": "/spec/replicas", "value": 0}],
                        )
                        scaled_sts.add(sts_name)
                stop_reason = self._delete_controlled_pod(deployment, pod_name)
            except (KubernetesError, OSError, ValueError) as exc:
                steps.append(
                    {
                        "action": "cordon",
                        "step": "stop",
                        "engine": iid,
                        "pod": pod_name,
                        "outcome": fleet_actions.FAILED,
                        "error": str(exc),
                    }
                )
                return fleet_warm_standby.build_document(
                    "cordon",
                    engine_ids,
                    steps,
                    outcome=fleet_actions.FAILED,
                    router=router,
                    error=f"cordon {iid} stop: {exc}",
                    extra={"cordoned": cordoned_records},
                )
            steps.append(
                {
                    "action": "cordon",
                    "step": "stop",
                    "engine": iid,
                    "pod": pod_name,
                    "outcome": fleet_actions.OK,
                    "gpu_footprint_mib": 0,
                    **({"reason": stop_reason} if stop_reason else {"reason": "0 MiB GPU HBM"}),
                }
            )
            cordoned = fleet_warm_standby.CordonedEngine(
                iid=iid,
                role=role,
                node=str(entry.get("node") or deployment.node(role)),
                cordoned_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                model_tree_sha256=tree_sha,
                profile_path=profile_path,
                calibration_path=calibration_path,
                engine_entry=dict(entry),
                pod_name=pod_name,
                statefulset=sts_name,
                gpu_footprint_mib=0,
            )
            store.record(cordoned)
            cordoned_records.append(cordoned.to_dict())
        return fleet_warm_standby.build_document(
            "cordon",
            engine_ids,
            steps,
            outcome=fleet_actions.OK,
            router=router,
            extra={"cordoned": cordoned_records},
        )

    def _restore_engine_pod(
        self,
        fleet: Mapping[str, Any],
        deployment: kubernetes_target.KubernetesDeployment,
        directory: Path,
        cordoned: fleet_warm_standby.CordonedEngine,
        expected_tree: str,
        nonce: str,
    ) -> dict[str, Any]:
        """Start, live-verify checkpoint digest, and annotate one cordoned Kubernetes engine pod."""
        _ = (fleet, directory)
        return deployment.engine_stages.restore_pod(
            cordoned.role,
            expected_tree=expected_tree,
            nonce=nonce,
        )

    def _restore_request(
        self,
        fleet: Mapping[str, Any],
        deployment: kubernetes_target.KubernetesDeployment,
        directory: Path,
        request: kubernetes_fleet.Request,
    ) -> dict[str, Any]:
        """Re-verify digest pins, restart selected cordoned engines, and readmit to placement."""
        deployment.recorded("router-start")
        store = fleet_warm_standby.CordonStore(directory)
        selected = fleet_warm_standby.select_cordoned(
            store,
            engines=request.engines,
            node=request.node,
            group=request.group,
            all_engines=request.all_engines,
        )
        expected_tree = str(
            deployment.env.get("NARWHAL_MODEL_TREE_SHA256") or deployment.nodes.pinned_tree() or ""
        )
        engine_ids = [item.iid for item in selected]
        steps: list[dict[str, Any]] = []
        reused_profiles: dict[str, bool] = {}
        router: str | None = None
        for cordoned in selected:
            iid = cordoned.iid
            if expected_tree and cordoned.model_tree_sha256 != expected_tree:
                recorded_digest = cordoned.model_tree_sha256 or "missing"
                cause = (
                    f"cordoned checkpoint digest {recorded_digest} differs from "
                    f"pinned model_tree_sha256 {expected_tree}"
                )
                steps.append(
                    {
                        "action": "restore",
                        "step": "verify-cache",
                        "engine": iid,
                        "pod": cordoned.pod_name,
                        "outcome": fleet_actions.REFUSED,
                        "error": cause,
                    }
                )
                return fleet_warm_standby.build_document(
                    "restore",
                    engine_ids,
                    steps,
                    outcome=fleet_actions.REFUSED,
                    router=router,
                    error=f"restore {iid} verify-cache: {cause}",
                    extra={"reused_profiles": reused_profiles},
                )
            if not expected_tree and not cordoned.model_tree_sha256:
                cause = "cordoned checkpoint digest is missing and no model_tree_sha256 is pinned"
                steps.append(
                    {
                        "action": "restore",
                        "step": "verify-cache",
                        "engine": iid,
                        "pod": cordoned.pod_name,
                        "outcome": fleet_actions.REFUSED,
                        "error": cause,
                    }
                )
                return fleet_warm_standby.build_document(
                    "restore",
                    engine_ids,
                    steps,
                    outcome=fleet_actions.REFUSED,
                    router=router,
                    error=f"restore {iid} verify-cache: {cause}",
                    extra={"reused_profiles": reused_profiles},
                )
            reused_profiles[iid] = fleet_warm_standby.profiles_reusable(
                cordoned,
                current_tree_sha256=expected_tree or cordoned.model_tree_sha256,
            )

        for idx, cordoned in enumerate(selected):
            iid = cordoned.iid
            pinned_tree = expected_tree or cordoned.model_tree_sha256
            try:
                live = self._restore_engine_pod(
                    fleet,
                    deployment,
                    directory,
                    cordoned,
                    pinned_tree,
                    f"{request.nonce}-{idx}",
                )
            except ValueError as exc:
                steps.append(
                    {
                        "action": "restore",
                        "step": "verify-cache",
                        "engine": iid,
                        "pod": cordoned.pod_name,
                        "outcome": fleet_actions.REFUSED,
                        "error": str(exc),
                    }
                )
                return fleet_warm_standby.build_document(
                    "restore",
                    engine_ids,
                    steps,
                    outcome=fleet_actions.REFUSED,
                    router=router,
                    error=f"restore {iid} verify-cache: {exc}",
                    extra={"reused_profiles": reused_profiles},
                )
            except (KubernetesError, OSError, StepFailed, Interrupted, LookupError) as exc:
                steps.append(
                    {
                        "action": "restore",
                        "step": "start",
                        "engine": iid,
                        "pod": cordoned.pod_name,
                        "outcome": fleet_actions.FAILED,
                        "error": str(exc),
                    }
                )
                return fleet_warm_standby.build_document(
                    "restore",
                    engine_ids,
                    steps,
                    outcome=fleet_actions.FAILED,
                    router=router,
                    error=f"restore {iid} start: {exc}",
                    extra={"reused_profiles": reused_profiles},
                )
            observed_tree = str((live or {}).get("model_tree_sha256") or "")
            if observed_tree != pinned_tree:
                cause = (
                    f"live pod checkpoint digest {observed_tree or 'missing'} differs from "
                    f"pinned model_tree_sha256 {pinned_tree}"
                )
                steps.append(
                    {
                        "action": "restore",
                        "step": "verify-cache",
                        "engine": iid,
                        "pod": cordoned.pod_name,
                        "outcome": fleet_actions.REFUSED,
                        "error": cause,
                    }
                )
                return fleet_warm_standby.build_document(
                    "restore",
                    engine_ids,
                    steps,
                    outcome=fleet_actions.REFUSED,
                    router=router,
                    error=f"restore {iid} verify-cache: {cause}",
                    extra={"reused_profiles": reused_profiles},
                )
            steps.append(
                {
                    "action": "restore",
                    "step": "verify-cache",
                    "engine": iid,
                    "pod": cordoned.pod_name,
                    "outcome": fleet_actions.OK,
                    "reason": "live pod checkpoint verified model_tree_sha256",
                }
            )
            steps.append(
                {
                    "action": "restore",
                    "step": "start",
                    "engine": iid,
                    "pod": cordoned.pod_name,
                    "outcome": fleet_actions.OK,
                    "reason": (
                        "reused cached profile and calibration"
                        if reused_profiles[iid]
                        else "started without cached profile reuse"
                    ),
                }
            )
            join_doc = deployment.routers.fleet_request(
                f"{request.nonce}-restore-{idx}",
                "join",
                (),
                None,
                entry=cordoned.engine_entry,
            )
            router = join_doc.get("router") or router
            if join_doc.get("outcome") != fleet_actions.OK:
                outcome = str(join_doc.get("outcome") or fleet_actions.FAILED)
                cause = str(join_doc.get("error") or f"router refused readmission for {iid}")
                steps.append(
                    {
                        "action": "restore",
                        "step": "readmit",
                        "engine": iid,
                        **({"router": router} if router else {}),
                        "outcome": outcome,
                        "error": cause,
                    }
                )
                return fleet_warm_standby.build_document(
                    "restore",
                    engine_ids,
                    steps,
                    outcome=outcome,
                    router=router,
                    error=f"restore {iid} readmit: {cause}",
                    extra={"reused_profiles": reused_profiles},
                )
            store.remove(iid)
            steps.append(
                {
                    "action": "restore",
                    "step": "readmit",
                    "engine": iid,
                    **({"router": router} if router else {}),
                    "outcome": fleet_actions.OK,
                    "reason": "active in placement",
                }
            )
        return fleet_warm_standby.build_document(
            "restore",
            engine_ids,
            steps,
            outcome=fleet_actions.OK,
            router=router,
            extra={"reused_profiles": reused_profiles},
        )

    def _fleet_answer(self, fleet: Mapping[str, Any], answer: dict[str, Any]) -> None:
        """Patch a fleet request answer into `status.fleetRequests` on the fleet."""
        uid = fleets.uid(fleet)
        with self.controller.status_lock:
            status = fleet.get("status") if isinstance(fleet.get("status"), dict) else {}
            others = [
                dict(entry)
                for entry in self.controller.fleet_answers.get(
                    uid, (status or {}).get("fleetRequests") or []
                )
                if entry.get("nonce") != answer["nonce"]
            ]
            self.controller.fleet_answers[uid] = kubernetes_fleet.kept([*others, answer])
            operations: list[dict[str, Any]] = [
                {"op": "test", "path": "/metadata/uid", "value": uid}
            ]
            if self.controller.written.get(uid) or status:
                operations.append(
                    {
                        "op": "add",
                        "path": "/status/fleetRequests",
                        "value": self.controller.fleet_answers[uid],
                    }
                )
            else:
                operations.append(
                    {
                        "op": "add",
                        "path": "/status",
                        "value": {"fleetRequests": self.controller.fleet_answers[uid]},
                    }
                )
            try:
                written = self.controller.writer.patch(
                    FLEET, fleet["metadata"]["name"], operations, status=True
                )
            except NotFound:
                return
            except (KubernetesError, ValueError) as exc:
                log.log.warning("fleet request answer not written: %s", exc)
                self.controller.written[uid] = None
                return
            self.controller.written[uid] = dict(written.get("status") or {})

    def fleet_work(self, stop: threading.Event) -> None:
        """Run the fleet request worker loop until `stop` is set."""
        while not stop.is_set():
            self._fleet_wake.wait(controller_module.WORK_WAIT_SECONDS)
            try:
                self.fleet_once()
            except Exception:
                log.log.exception("controller fleet request worker failed")
                time.sleep(controller_module.RETRY_SECONDS)
