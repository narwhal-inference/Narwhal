"""Watch lease queue, streaming `router-check` Jobs, and `status.watch` updates."""

from __future__ import annotations

import contextlib
import json
import math
import threading
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from narwhal.runtime.kubernetes_api import (
    POD,
    Conflict,
    KubernetesError,
    LogTooLarge,
    NotFound,
)

from ... import host_http
from ...pipeline import run_record
from ...pipeline.runner.contract import check_directory
from ...spec.inputs import InputError
from .. import fleet as kubernetes_fleet
from .. import jobs as kubernetes_jobs
from .. import objects as kubernetes_objects
from ..fleet import WATCH_REQUEST
from ..objects import GateJob, Owner, controlled
from ..target import deployment as kubernetes_target
from ..target import gate_runs
from ..target.deployment import FLEET
from . import controller as controller_module
from . import fleets, log, passes, runs

if TYPE_CHECKING:
    from .controller import Controller


def _nonce_of(value: object) -> str:
    """Extract the request nonce from watch annotation JSON, or return `""`."""
    try:
        found = json.loads(str(value))
    except ValueError:
        return ""
    if not isinstance(found, dict):
        return ""
    nonce = found.get("nonce")
    if not isinstance(nonce, str) or not kubernetes_fleet.NONCE.fullmatch(nonce):
        return ""
    return nonce


@dataclass
class _ActiveWatch:
    """Running watch Job tracked while a fleet watch lease remains active."""

    object_key: str
    fleet: dict[str, Any]
    nonce: str
    interval_s: float
    samples_limit: int | None
    expires_at: float
    job_name: str
    job_uid: str
    job_started_at: float
    job_duration_s: float
    next_seq: int = 1
    last_written: tuple[str, str] = ("", "")


class Watches:
    """Manager for fleet watch lease requests and their `router-check` Jobs."""

    def __init__(self, controller: Controller) -> None:
        self.controller = controller
        self._watch_pending: dict[str, dict[str, Any]] = {}
        self._watch_seen: dict[str, str] = {}
        self._watch_wake = threading.Event()
        self._active: dict[str, _ActiveWatch] = {}
        self._forgotten: list[tuple[str, str]] = []

    def forget(self, uid: str) -> None:
        """Queue any active watch Job for deletion on the watch worker thread."""
        wake = False
        with self.controller.lock:
            active = self._active.pop(uid, None)
            if active is not None:
                self._forgotten.append((active.job_name, active.job_uid))
                wake = True
        if wake:
            self._watch_wake.set()

    def take_watch(self, object_key: str, fleet: Mapping[str, Any], *, deleted: bool) -> None:
        """Enqueue a changed fleet watch request annotation for the watch worker."""
        uid = fleets.uid(fleet)
        wake = False
        with self.controller.lock:
            if deleted:
                self._watch_pending.pop(object_key, None)
                self._watch_seen.pop(object_key, None)
                active = self._active.get(uid)
                if active is not None:
                    wake = True
            else:
                active = self._active.get(uid)
                if active is not None:
                    active.fleet = dict(fleet)
                annotations = (fleet.get("metadata") or {}).get("annotations") or {}
                value = annotations.get(WATCH_REQUEST)
                if not isinstance(value, str) or self._watch_seen.get(object_key) == value:
                    return
                self._watch_seen[object_key] = value
                self._watch_pending[object_key] = dict(fleet)
                wake = True
        if wake:
            self._watch_wake.set()

    def watch_once(self) -> int:
        """Process pending watch requests, poll active watch Jobs, and return the batch count."""
        if not self.controller.lease.valid():
            return 0
        with self.controller.lock:
            forgotten, self._forgotten = self._forgotten, []
            pending, self._watch_pending = self._watch_pending, {}
            self._watch_wake.clear()
        for job_name, job_uid in forgotten:
            self._delete_watch_job(job_name, job_uid)
        for object_key, fleet in pending.items():
            try:
                self._handle_request(object_key, fleet)
            except Exception:
                log.log.exception("watch request of %s failed", object_key)
        with self.controller.lock:
            uids = list(self._active)
        for uid in uids:
            try:
                self._follow_active(uid)
            except Exception:
                log.log.exception("watch Job of %s not followed", uid)
        return len(pending)

    def _handle_request(self, object_key: str, fleet: Mapping[str, Any]) -> bool:
        """Validate a watch request, renew or start its Job, and return True when handled."""
        uid = fleets.uid(fleet)
        value = ((fleet.get("metadata") or {}).get("annotations") or {}).get(WATCH_REQUEST)
        try:
            request = kubernetes_fleet.WatchRequest.parse(value)
        except ValueError as exc:
            log.log.warning("watch request refused: %s", exc)
            nonce = _nonce_of(value)
            if nonce:
                self._write_watch(
                    fleet, kubernetes_fleet.watch_refused(nonce, passes.message(str(exc)))
                )
                return True
            return False

        if request.ttl_s <= 0:
            self._stop_active(uid, fleet=fleet)
            self._write_watch(fleet, kubernetes_fleet.watch_answer(request.nonce, ()))
            return True

        status = fleet.get("status") if isinstance(fleet.get("status"), dict) else {}
        with self.controller.status_lock:
            existing = list(
                self.controller.watch_records.get(uid, (status or {}).get("watch") or [])
            )
        with self.controller.lock:
            active = self._active.get(uid)
        if active is None and any(entry.get("nonce") == request.nonce for entry in existing):
            return False

        if fleets.spec(fleet).get("stopped"):
            self._stop_active(uid, fleet=fleet)
            self._write_watch(
                fleet, kubernetes_fleet.watch_refused(request.nonce, "the fleet is stopped")
            )
            return True

        directory = runs.run_directory(self.controller.state, self.controller.namespace, uid)
        try:
            if not (directory / run_record.RECORD).is_file():
                raise ValueError("the controller has written no run record for the fleet yet")
            check_directory(directory)
            deployment = self.controller.reconciler.deployment(
                directory, self.controller.env(fleet)
            )
            deployment.recorded("router-start")
        except (InputError, KubernetesError, OSError, ValueError, LookupError) as exc:
            self._stop_active(uid, fleet=fleet)
            message = "; ".join(exc.problems) if isinstance(exc, InputError) else str(exc)
            self._write_watch(
                fleet, kubernetes_fleet.watch_refused(request.nonce, passes.message(message))
            )
            return True

        now = self.controller.monotonic()
        if (
            active is not None
            and active.samples_limit is None
            and request.samples is None
            and active.interval_s == request.interval_s
            and now
            < active.job_started_at + active.job_duration_s - max(5.0, request.interval_s * 2)
        ):
            with self.controller.lock:
                active.nonce = request.nonce
                active.expires_at = now + request.ttl_s
                active.fleet = dict(fleet)
            return True

        next_seq = active.next_seq if active is not None and request.samples is None else 1
        self._stop_active(uid, fleet=fleet)
        return self._start_watch_job(
            object_key,
            fleet,
            deployment,
            request,
            start_seq=next_seq,
        )

    def _start_watch_job(
        self,
        object_key: str,
        fleet: Mapping[str, Any],
        deployment: kubernetes_target.KubernetesDeployment,
        request: kubernetes_fleet.WatchRequest,
        *,
        start_seq: int = 1,
    ) -> bool:
        """Create a `router-check` watch Job and record it as active."""
        uid = fleets.uid(fleet)
        if request.samples is not None:
            duration_s = max(30.0, request.samples * request.interval_s + 30.0)
        else:
            duration_s = min(
                kubernetes_fleet.WATCH_JOB_SECONDS,
                max(15.0, kubernetes_fleet.WATCH_MAX_JOB_SAMPLES * request.interval_s),
            )
        seed_nonce = f"{request.nonce}-{uuid.uuid4().hex[:8]}"
        name = kubernetes_objects.job_name("router-check", uid, "watch", seed_nonce, 0, 0)
        command = [
            "python",
            "-m",
            "narwhal.deployment.host_http",
            "watch",
            "--interval",
            f"{request.interval_s:g}",
            "--duration",
            f"{duration_s:g}",
            *(["--samples", str(request.samples)] if request.samples is not None else []),
            *(["--start-seq", str(start_seq)] if start_seq > 1 else []),
            *deployment.routers.router_urls(),
        ]
        deadline_seconds = max(60, math.ceil(duration_s) + 60)
        try:
            gate_job = GateJob(
                name=name,
                kind="router-check",
                command=command,
                deadline_seconds=deadline_seconds,
                keep="",
            )
            document = kubernetes_jobs.stamp(
                kubernetes_objects.job(deployment.fleet(), gate_job), None
            )
            created = self.controller.writer.create(kubernetes_target.JOB, document)
        except Conflict:
            message = f"watch Job {name} already exists; retry"
            self._write_watch(
                fleet, kubernetes_fleet.watch_refused(request.nonce, message, job=name)
            )
            return True
        except (KubernetesError, ValueError) as exc:
            message = f"watch Job {name} was not created: {exc}"
            self._write_watch(
                fleet,
                kubernetes_fleet.watch_refused(request.nonce, passes.message(message), job=name),
            )
            return True

        now = self.controller.monotonic()
        job_uid = str((created.get("metadata") or {}).get("uid") or "")
        active = _ActiveWatch(
            object_key=object_key,
            fleet=dict(fleet),
            nonce=request.nonce,
            interval_s=request.interval_s,
            samples_limit=request.samples,
            expires_at=now + request.ttl_s,
            job_name=name,
            job_uid=job_uid,
            job_started_at=now,
            job_duration_s=duration_s,
            next_seq=start_seq,
        )
        with self.controller.lock:
            self._active[uid] = active
        return True

    def _follow_active(self, uid: str) -> None:
        """Poll one active watch Job, publish new samples, and rotate finished Jobs."""
        with self.controller.lock:
            active = self._active.get(uid)
        if active is None:
            return
        cached = self.controller.informer.get(active.object_key)
        if cached is not None and fleets.uid(cached) == uid:
            active.fleet = dict(cached)
        elif cached is None and self.controller.informer.synced:
            self.forget(uid)
            return

        now = self.controller.monotonic()
        if now >= active.expires_at:
            self._stop_active(uid)
            return

        samples, finished, error = self._read_watch_job(active.job_name, active.job_uid)
        if samples:
            active.next_seq = max(active.next_seq, int(samples[-1]["seq"]) + 1)
            entry = kubernetes_fleet.watch_answer(active.nonce, samples, job=active.job_name)
            key = (active.nonce, entry.get("result") or entry.get("error") or "")
            if key != active.last_written:
                self._write_watch(active.fleet, entry)
                active.last_written = key

        if error is not None and not samples:
            self._stop_active(uid)
            self._write_watch(
                active.fleet,
                kubernetes_fleet.watch_refused(
                    active.nonce, passes.message(error), job=active.job_name
                ),
            )
            return

        if finished:
            if active.samples_limit is not None or now >= active.expires_at:
                self._stop_active(uid)
                return
            directory = runs.run_directory(self.controller.state, self.controller.namespace, uid)
            try:
                check_directory(directory)
                deployment = self.controller.reconciler.deployment(
                    directory, self.controller.env(active.fleet)
                )
                deployment.recorded("router-start")
            except (InputError, KubernetesError, OSError, ValueError, LookupError) as exc:
                self._stop_active(uid)
                message = "; ".join(exc.problems) if isinstance(exc, InputError) else str(exc)
                self._write_watch(
                    active.fleet,
                    kubernetes_fleet.watch_refused(active.nonce, passes.message(message)),
                )
                return
            remaining_ttl = max(1.0, active.expires_at - now)
            renewed = kubernetes_fleet.WatchRequest(
                active.nonce,
                interval_s=active.interval_s,
                ttl_s=min(remaining_ttl, kubernetes_fleet.WATCH_MAX_TTL_SECONDS),
                samples=None,
            )
            self._delete_watch_job(active.job_name, active.job_uid)
            self._start_watch_job(
                active.object_key,
                active.fleet,
                deployment,
                renewed,
                start_seq=active.next_seq,
            )

    def _read_watch_job(self, name: str, uid: str) -> tuple[list[dict[str, Any]], bool, str | None]:
        """Read `(samples, finished, error)` from the pod log of watch Job `name`."""
        pods = [
            pod
            for pod in self.controller.client.list(
                POD, labels={gate_runs.JOB_NAME_LABEL: name}
            ).items
            if any(
                reference.get("kind") == "Job"
                and reference.get("uid") == uid
                and reference.get("controller") is True
                for reference in (pod.get("metadata") or {}).get("ownerReferences") or []
            )
        ]
        if len(pods) > 1:
            names = ", ".join(sorted(pod["metadata"]["name"] for pod in pods))
            return [], True, f"more than one pod belongs to watch Job {name}: {names}"

        samples: list[dict[str, Any]] = []
        pod_finished = False
        pod_failed: str | None = None
        for pod in pods:
            pod_name = pod["metadata"]["name"]
            phase = (pod.get("status") or {}).get("phase")
            if phase in ("Running", "Succeeded", "Failed"):
                try:
                    raw = self.controller.client.log(
                        pod_name,
                        container=kubernetes_objects.GATE,
                        limit_bytes=kubernetes_fleet.WATCH_LOG_BYTES,
                    )
                    samples = _parse_watch_lines(raw.decode(errors="replace"))
                except LogTooLarge:
                    limit = kubernetes_fleet.WATCH_LOG_BYTES
                    return samples, True, f"watch Job {name} logged more than {limit} bytes"
                except KubernetesError:
                    if phase in ("Succeeded", "Failed"):
                        return [], True, f"watch Job {name}'s pod {pod_name} log could not be read"
            if phase == "Succeeded":
                pod_finished = True
            elif phase == "Failed":
                pod_finished = True
                pod_failed = f"watch Job {name}'s pod {pod_name} failed"
            elif cause := kubernetes_jobs.never_runs(pod, scheduled=False):
                return samples, True, f"watch Job {name}: {cause}"

        job = self.controller.client.get(kubernetes_target.JOB, name)
        if job is None or (job.get("metadata") or {}).get("uid") != uid:
            return samples, True, None if samples else f"watch Job {name} is gone"
        conditions = (job.get("status") or {}).get("conditions") or []
        if any(c.get("type") == "Complete" and c.get("status") == "True" for c in conditions):
            pod_finished = True
        if any(c.get("type") == "Failed" and c.get("status") == "True" for c in conditions):
            pod_finished = True
            pod_failed = pod_failed or f"watch Job {name} failed"
        return samples, pod_finished, pod_failed

    def _stop_active(self, uid: str, *, fleet: Mapping[str, Any] | None = None) -> None:
        """Stop the active watch for `uid` and delete any owned watch Jobs."""
        with self.controller.lock:
            active = self._active.pop(uid, None)
        if active is not None:
            self._delete_watch_job(active.job_name, active.job_uid)
        if fleet is not None:
            owner = Owner.of(fleet)
            status = fleet.get("status") if isinstance(fleet.get("status"), dict) else {}
            with self.controller.status_lock:
                records = list(
                    self.controller.watch_records.get(uid, (status or {}).get("watch") or [])
                )
            for entry in records:
                old_job = entry.get("job")
                if not isinstance(old_job, str) or not old_job:
                    continue
                found = self.controller.client.get(kubernetes_target.JOB, old_job)
                if found is not None and controlled(owner, found):
                    old_uid = str((found.get("metadata") or {}).get("uid") or "")
                    self._delete_watch_job(old_job, old_uid)

    def _delete_watch_job(self, name: str, uid: str) -> None:
        """Delete watch Job `name` in the background, preconditioned on `uid` when set."""
        if not name:
            return
        with contextlib.suppress(NotFound, Conflict, KubernetesError):
            if uid:
                self.controller.writer.delete(
                    kubernetes_target.JOB,
                    name,
                    propagation=kubernetes_objects.BACKGROUND,
                    uid=uid,
                )
            else:
                self.controller.writer.delete(
                    kubernetes_target.JOB,
                    name,
                    propagation=kubernetes_objects.BACKGROUND,
                )

    def _write_watch(self, fleet: Mapping[str, Any], answer: dict[str, Any]) -> None:
        """Patch a watch answer entry into `status.watch` on the fleet."""
        uid = fleets.uid(fleet)
        with self.controller.status_lock:
            status = fleet.get("status") if isinstance(fleet.get("status"), dict) else {}
            others = [
                dict(entry)
                for entry in self.controller.watch_records.get(
                    uid, (status or {}).get("watch") or []
                )
                if entry.get("nonce") != answer["nonce"]
            ]
            self.controller.watch_records[uid] = kubernetes_fleet.kept_watches([*others, answer])
            operations: list[dict[str, Any]] = [
                {"op": "test", "path": "/metadata/uid", "value": uid}
            ]
            if self.controller.written.get(uid) or status:
                operations.append(
                    {
                        "op": "add",
                        "path": "/status/watch",
                        "value": self.controller.watch_records[uid],
                    }
                )
            else:
                operations.append(
                    {
                        "op": "add",
                        "path": "/status",
                        "value": {"watch": self.controller.watch_records[uid]},
                    }
                )
            try:
                written = self.controller.writer.patch(
                    FLEET, fleet["metadata"]["name"], operations, status=True
                )
            except NotFound:
                return
            except (KubernetesError, ValueError) as exc:
                log.log.warning("watch status not written: %s", exc)
                self.controller.written[uid] = None
                return
            self.controller.written[uid] = dict(written.get("status") or {})

    def watch_work(self, stop: threading.Event) -> None:
        """Run the watch request and log-polling loop until `stop` is set."""
        while not stop.is_set():
            with self.controller.lock:
                wait_s = min(
                    (
                        max(0.2, min(active.interval_s * 0.5, 0.5))
                        for active in self._active.values()
                    ),
                    default=controller_module.WORK_WAIT_SECONDS,
                )
            self._watch_wake.wait(wait_s)
            try:
                self.watch_once()
            except Exception:
                log.log.exception("controller watch worker failed")
                time.sleep(controller_module.RETRY_SECONDS)


def _parse_watch_lines(text: str) -> list[dict[str, Any]]:
    """Parse watch sample dictionaries from `narwhal-watch` lines in pod log `text`."""
    found: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.startswith(host_http.WATCH):
            continue
        with contextlib.suppress(ValueError):
            parsed = json.loads(line[len(host_http.WATCH) :])
            if (
                isinstance(parsed, dict)
                and not isinstance(parsed.get("seq"), bool)
                and isinstance(parsed.get("seq"), int)
            ):
                found.append(parsed)
    return found
