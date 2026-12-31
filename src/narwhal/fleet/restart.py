"""Engine and router restart workflows and pre-restart safety checks."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import re
import shlex
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .. import command_results as results
from ..backends import DEFAULT_BACKEND
from ..deployment.launch_engine.backend import launcher
from ..deployment.launch_engine.plan import ipc_cache_off
from ..deployment.pipeline import run_record
from ..deployment.spec import deploy_init, fleet_spec, release_manifest
from . import actions
from .routers import RouterClient

VERIFY_SECONDS = 30.0
ROUTER_ROLES = ("router", "standby-router")
ROUTER_ROLE_PODS = {"router": "router-0", "standby-router": "router-1"}
OUTAGE_WARNING = (
    "narwhal: fleet restart: warning: restarting a single router stops serving requests until "
    "the router starts again."
)


def _read_json(path: Path) -> Any:
    """Parse `path` as UTF-8 JSON, or return None on read or parse failure."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def engine_role(
    iid: str, fleet_engines: Sequence[Mapping[str, Any]]
) -> tuple[str, dict[str, Any]] | None:
    """Resolve the `engine-<n>` role name and config entry for `iid`, or return None."""
    configured = [str(entry.get("iid")) for entry in fleet_engines]
    if iid not in configured:
        return None
    index = configured.index(iid)
    match = re.fullmatch(r"n([1-9][0-9]*)", iid)
    node = int(match[1]) if match else index + 1
    return f"engine-{node}", dict(fleet_engines[index])


def _recorded_host(stages: Mapping[str, Any], role: str) -> str:
    """Look up the recorded SSH host ID for engine `role`, or return `""`."""
    for stage_name, product_key in (
        ("engine-start", "engine_identity"),
        ("engine-prepare", "launch"),
    ):
        entry = stages.get(run_record.key(stage_name, role))
        if not isinstance(entry, Mapping):
            continue
        processes = entry.get("processes") or []
        if processes and isinstance(processes[0], Mapping) and processes[0].get("host"):
            return str(processes[0]["host"])
        product = (entry.get("products") or {}).get(product_key)
        if isinstance(product, Mapping):
            if product.get("host"):
                return str(product["host"])
            if product.get("node"):
                return str(product["node"])
    return ""


def _ipc_message(iid: str, host_id: str) -> str:
    """Format the whole-wave restart refusal message for CUDA IPC peers."""
    where = f" on {host_id}" if host_id else ""
    return (
        f"{iid} shares KV over CUDA IPC{where}, so peers keep a stopped engine's GPU memory "
        "mapped; restart the fleet as one wave with narwhal fleet drain --wave"
    )


def _peer_memory_message(iid: str, problem: str) -> str:
    """Format the whole-wave restart refusal message for colocated peer memory."""
    detail = problem.split(";", 1)[0].strip()
    return f"{iid}: {detail}; restart the fleet as one wave with narwhal fleet drain --wave"


def _read_env_file(path: Path) -> dict[str, str]:
    """Parse `KEY=VALUE` assignments from an environment file, or return `{}`."""
    values: dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.startswith("#"):
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip()
    except OSError:
        return {}
    return values


def _colocated_launch_refusal(
    directory: Path, stages: Mapping[str, Any], iid: str, role: str
) -> tuple[bool, str]:
    """Check launch records for a colocated peer-memory restriction on rolling `iid`."""
    candidates: list[Path] = []
    discover_entry = stages.get("discover")
    if isinstance(discover_entry, Mapping) and discover_entry.get("directory"):
        candidates.append(directory / str(discover_entry["directory"]) / "package")
    for name, entry in stages.items():
        if name.startswith("roles[") and isinstance(entry, Mapping) and entry.get("directory"):
            candidates.append(directory / str(entry["directory"]) / "roles")
            break
    for root in candidates:
        if not root.is_dir():
            continue
        for host_dir in sorted(root.iterdir()):
            if not host_dir.is_dir():
                continue
            launch_path = host_dir / f"engine-launch.{role}.json"
            if not launch_path.is_file():
                continue
            record = _read_json(launch_path)
            if not isinstance(record, Mapping):
                continue
            siblings = list(host_dir.glob("engine-launch.engine-*.json"))
            colocated = len(siblings) > 1 or record.get("shared_device") is not None
            if not colocated:
                return True, ""
            runtime = record.get("runtime") or {}
            backend_name = str(runtime.get("backend") or DEFAULT_BACKEND)
            try:
                engine_launcher = launcher(backend_name)
            except ValueError:
                merged_env = {
                    **(runtime.get("environment") or {}),
                    **(record.get("environment") or {}),
                }
                gpu_tls = (record.get("transfer") or {}).get("gpu_tls")
                if gpu_tls == "cuda" and not ipc_cache_off(merged_env.get("UCX_CUDA_IPC_CACHE")):
                    return True, _ipc_message(iid, host_dir.name)
                return True, ""
            if problem := engine_launcher.colocated_roll_problem(host_dir.name, record):
                return True, _peer_memory_message(iid, problem)
            return True, ""
    return False, ""


def cuda_ipc_refusal(
    directory: Path,
    iid: str,
    role: str,
    engine_entry: Mapping[str, Any] | None = None,
) -> str:
    """Return a refusal reason when colocated peers keep `iid`'s CUDA IPC memory mapped."""
    record = run_record.read(directory)
    stages = record.get("stages") or {}
    host_id = _recorded_host(stages, role)
    check_entry = stages.get(run_record.key("engine-check", role))
    peer_release: bool | None = None
    if isinstance(check_entry, Mapping) and check_entry.get("directory"):
        checked = _read_json(directory / str(check_entry["directory"]) / "checked.json")
        if isinstance(checked, Mapping) and isinstance(checked.get("peer_release"), bool):
            peer_release = checked["peer_release"]
    if peer_release is False:
        return _ipc_message(iid, host_id)
    if peer_release is True:
        return ""
    if (engine_entry or {}).get("shared_device") is not None:
        return _ipc_message(iid, host_id)
    found_launch, launch_problem = _colocated_launch_refusal(directory, stages, iid, role)
    if found_launch:
        return launch_problem
    prep_entry = stages.get(run_record.key("engine-prepare", role))
    if isinstance(prep_entry, Mapping) and prep_entry.get("directory"):
        prep_dir = directory / str(prep_entry["directory"])
        for rel, env_rel in (
            ("launch.json", "container.env"),
            ("launch/launch.json", "launch/container.env"),
        ):
            plan = _read_json(prep_dir / rel)
            if isinstance(plan, Mapping) and plan.get("cuda_ipc_peers") is True:
                env_map = _read_env_file(prep_dir / env_rel)
                if not ipc_cache_off(env_map.get("UCX_CUDA_IPC_CACHE")):
                    return _ipc_message(iid, host_id)
    return ""


def precheck_run(
    directory: Path,
    iid: str,
    env: Mapping[str, str] | None = None,
) -> tuple[str, str, bool]:
    """Check single-engine restart safety for `iid` and return role, refusal, and wave flag."""
    found = run_record.read(directory)
    limits_entry = (found.get("stages") or {}).get("fleet-limits")
    if not isinstance(limits_entry, Mapping) or limits_entry.get("status") != run_record.PASSED:
        raise ValueError(
            f"{directory} records no fleet file the routers loaded; run narwhal deploy run "
            f"--run {directory}"
        )
    fleet_doc = _read_json(directory / str(limits_entry["directory"]) / "fleet.json")
    if not isinstance(fleet_doc, Mapping) or not isinstance(fleet_doc.get("engines"), list):
        raise ValueError(f"{directory} has an unreadable fleet.json")
    fleet_engines = fleet_doc["engines"]
    mapped = engine_role(iid, fleet_engines)
    if mapped is None:
        known = ", ".join(str(item.get("iid")) for item in fleet_engines) or "none"
        return "", f"the fleet file has no engine {iid}; its engines are {known}", False
    role, engine_entry = mapped
    values = env or {}
    policy = (
        (fleet_doc.get("recovery") or {}).get("engine_restart_policy")
        or (fleet_doc.get("engine") or {}).get("restart_policy")
        or values.get("NARWHAL_ENGINE_RESTART_POLICY")
    )
    if policy == "whole_wave":
        return (
            role,
            "recovery.engine_restart_policy is whole_wave; restart the fleet as one wave with "
            "narwhal fleet drain --wave",
            True,
        )
    if ipc_problem := cuda_ipc_refusal(directory, iid, role, engine_entry):
        return role, ipc_problem, True
    return role, "", False


def format_step(step: Mapping[str, Any]) -> list[str]:
    """Format terminal output lines for one step of `narwhal fleet restart`."""
    where = ""
    if step.get("router"):
        where = f" at {step['router']}"
    elif step.get("host"):
        where = f" on {step['host']}"
    elif step.get("pod"):
        where = f" ({step['pod']})"
    target = step.get("engine") or step.get("role") or "target"
    line = f"restart {target} {step['step']}{where}: {step['outcome']}"
    if step.get("reason"):
        line += f" ({step['reason']})"
    if step.get("error"):
        line += f": {step['error']}"
    lines = [line]
    if step.get("continue_with"):
        lines.append(f"  Continue with: {step['continue_with']}")
    return lines


def build_document(
    iid: str,
    steps: Sequence[Mapping[str, Any]],
    *,
    outcome: str,
    router: str | None = None,
    error: str | None = None,
    continue_with: str | None = None,
) -> dict[str, Any]:
    """Build the result document for an engine restart from its recorded steps."""
    copied = [dict(step) for step in steps]
    cleaned = [{k: v for k, v in step.items() if k != "printed"} for step in copied]
    found_router = router or next(
        (str(step["router"]) for step in reversed(cleaned) if step.get("router")), None
    )
    return {
        "action": "restart",
        "engines": [iid],
        "router": found_router,
        "outcome": outcome,
        "steps": copied,
        "changes": [{"action": "restart", **step} for step in cleaned],
        "continue_with": continue_with,
        "error": error,
    }


def build_router_document(
    role: str,
    steps: Sequence[Mapping[str, Any]],
    *,
    outcome: str,
    router: str | None = None,
    shadowing: str | None = None,
    lease: Mapping[str, Any] | None = None,
    routers: Sequence[Mapping[str, Any]] | None = None,
    error: str | None = None,
    continue_with: str | None = None,
) -> dict[str, Any]:
    """Build the result document for a router restart with lease and peer status."""
    copied = [dict(step) for step in steps]
    cleaned = [{k: v for k, v in step.items() if k != "printed"} for step in copied]
    found_router = router or next(
        (str(step["router"]) for step in reversed(cleaned) if step.get("router")), None
    )
    return {
        "action": "restart",
        "role": role,
        "engines": [],
        "router": found_router,
        "shadowing": shadowing,
        "lease": dict(lease) if isinstance(lease, Mapping) else None,
        "routers": [dict(row) for row in routers] if routers is not None else None,
        "outcome": outcome,
        "steps": copied,
        "changes": [{"action": "restart", **step} for step in cleaned],
        "continue_with": continue_with,
        "error": error,
    }


def precheck_router_status(
    role: str,
    status_doc: Mapping[str, Any],
    urls: Sequence[str],
    *,
    allow_outage: bool = False,
) -> tuple[str | None, bool]:
    """Check whether `role` is safe to stop and whether to warn about a single-router outage."""
    if role not in ROUTER_ROLES:
        return f"role must be router or standby-router, not {role!r}", False
    if len(urls) < 2:
        if role == "standby-router":
            return "the fleet has no standby-router; it runs a single router", False
        if not allow_outage:
            return (
                "restarting a single router stops serving requests until it starts again; "
                "pass --allow-outage to accept the outage",
                False,
            )
        return None, True
    target_url = urls[0] if role == "router" else urls[1]
    other_role = "standby-router" if role == "router" else "router"
    other_url = urls[1] if role == "router" else urls[0]
    rows_by_url = {
        str(row["url"]): row
        for row in (status_doc.get("routers") or [])
        if isinstance(row, Mapping) and "url" in row
    }
    other_row = rows_by_url.get(other_url)
    holder_url = status_doc.get("router")
    if other_url == holder_url and other_row is not None and bool(other_row.get("ready")):
        return None, False
    if target_url == holder_url and other_row is not None and actions._standing_by(other_row):
        return None, False
    detail = (
        str(other_row.get("reason") or "not ready")
        if isinstance(other_row, Mapping)
        else "no answer"
    )
    return (
        f"cannot restart {role} while {other_role} at {other_url} is not ready ({detail})",
        False,
    )


def check_router_verified(
    status_doc: Mapping[str, Any], *, paired: bool
) -> tuple[bool, str | None, str | None, str | None]:
    """Check whether a ready primary holds the lease and any paired standby shadows it."""
    holder_url = status_doc.get("router")
    routers = [
        row
        for row in (status_doc.get("routers") or [])
        if isinstance(row, Mapping) and "url" in row
    ]
    holder_row = next((row for row in routers if row.get("url") == holder_url), None)
    if not holder_url or holder_row is None or not holder_row.get("ready"):
        reason = (
            str(holder_row.get("reason") or "not ready")
            if holder_row is not None
            else str(status_doc.get("error") or "no router holds the lease")
        )
        return False, str(holder_url) if holder_url else None, None, reason
    lease = status_doc.get("lease") if isinstance(status_doc.get("lease"), Mapping) else {}
    epoch = lease.get("epoch") if isinstance(lease, Mapping) else None
    epoch_part = f"lease epoch {epoch}" if epoch is not None else ""
    if not paired:
        return True, str(holder_url), None, epoch_part or None
    others = [row for row in routers if row.get("url") != holder_url]
    shadow = next((row for row in others if actions._standing_by(row)), None)
    if shadow is None:
        detail = ", ".join(
            f"{row['url']} is {row.get('reason') or 'not shadowing'}" for row in others
        )
        return (
            False,
            str(holder_url),
            None,
            f"no router shadows {holder_url}" + (f" ({detail})" if detail else ""),
        )
    shadow_url = str(shadow["url"])
    parts = [part for part in (epoch_part, f"{shadow_url} shadowing") if part]
    return True, str(holder_url), shadow_url, ", ".join(parts)


def _ssh_scope(fleet_file: Path | None, directory: Path | None) -> str:
    """Format `--fleet` and `--run` CLI flags for follow-up SSH recovery commands."""
    parts: list[str] = []
    if fleet_file is not None and (
        directory is not None or fleet_file != Path(deploy_init.FLEET_FILE)
    ):
        parts.append(f"--fleet {shlex.quote(str(fleet_file))}")
    if directory is not None:
        parts.append(f"--run {shlex.quote(str(directory))}")
    return (" " + " ".join(parts)) if parts else ""


def kubernetes_command(subcommand: str, namespace: str | None = None) -> str:
    """Format a `narwhal` CLI command scoped to a Kubernetes namespace."""
    ns = f" --namespace {shlex.quote(namespace)}" if namespace else ""
    return f"narwhal {subcommand} --target kubernetes{ns}"


async def drain_for_restart(
    client: RouterClient,
    iid: str,
    *,
    deadline_s: float | None,
    timeout_s: float,
    on_drain_tick: actions.DrainTickCallback | None = None,
) -> tuple[str, str | None, str | None, str | None]:
    """Check live router policy and drain one engine until it reaches `drained`."""
    read = time.monotonic() + min(timeout_s, actions.READ_SECONDS)
    before = await actions._try_view(client, read)
    if before is not None:
        lifecycle = before["lifecycle"]
        if lifecycle.get("engine_restart_policy") == "whole_wave":
            return (
                actions.REFUSED,
                str(before["router"]),
                "recovery.engine_restart_policy is whole_wave; restart the fleet as one wave "
                "with narwhal fleet drain --wave",
                None,
            )
        if (lifecycle.get("wave") or {}).get("active"):
            return (
                actions.REFUSED,
                str(before["router"]),
                "a whole-wave restart is active; finish it with narwhal fleet drain --wave",
                None,
            )
        rows = actions.engine_rows(before)
        row = next((item for item in rows if item["engine"] == iid), None)
        if row is None:
            known = ", ".join(item["engine"] for item in rows) or "none"
            return (
                actions.REFUSED,
                str(before["router"]),
                f"unknown engine {iid}; the fleet's engines are {known}",
                None,
            )
    drained = await actions.drain(
        client,
        [iid],
        restart=True,
        deadline_s=deadline_s,
        wait=True,
        timeout_s=timeout_s,
        on_drain_tick=on_drain_tick,
    )
    router = drained.get("router")
    change = (drained.get("changes") or [{}])[0]
    if drained["outcome"] == actions.OK:
        return actions.OK, router, None, change.get("reason")
    cause = str(change.get("error") or drained.get("error") or "drain failed")
    if drained["outcome"] == actions.REFUSED or "whole_wave" in cause or "whole-wave" in cause:
        return actions.REFUSED, router, cause, None
    return actions.FAILED, router, cause, None


async def verify_in_placement(
    client: RouterClient,
    iid: str,
    *,
    timeout_s: float,
    poll_s: float | None = None,
) -> tuple[str, str | None, str | None]:
    """Poll the primary router until the engine reaches `active` state with `accepts_new`."""
    interval_s = actions.POLL_SECONDS if poll_s is None else poll_s
    limit_s = min(timeout_s, VERIFY_SECONDS)
    end = time.monotonic() + limit_s
    last_router: str | None = None
    last_error = f"{iid} did not return to placement"
    while True:
        step_end = min(end, time.monotonic() + actions.READ_SECONDS)
        found = await actions._try_view(client, step_end)
        if found is not None:
            last_router = str(found["router"])
            row = next((item for item in actions.engine_rows(found) if item["engine"] == iid), None)
            if row is not None and row["state"] == "active" and row["accepts_new"]:
                return actions.OK, last_router, None
            if row is not None and row["state"] == "blocked":
                detail = f": {row['error']}" if row.get("error") else ""
                return actions.FAILED, last_router, f"{iid} is blocked after restart{detail}"
            if row is None:
                last_error = f"{iid} is not in router membership"
            else:
                placed = "in placement" if row["accepts_new"] else "out of placement"
                last_error = f"{iid} is {row['state']} ({placed})"
        if time.monotonic() >= end:
            return actions.FAILED, last_router, last_error
        await asyncio.sleep(min(interval_s, max(end - time.monotonic(), 0.0)))


def _load_ssh_deployment(
    directory: Path,
    fleet_file: Path,
    *,
    release_file: Path | None = None,
    signed: bool = False,
) -> Any:
    """Load the SSH `Deployment` for `directory` and `fleet_file`."""
    from ..deployment.ssh.target import deployment as stage_run

    pinned = release_manifest.pin(fleet_spec.read_document(fleet_file)) is not None
    loaded = None
    if release_file is not None:
        loaded = fleet_spec.load(
            fleet_file,
            target="ssh",
            environ=os.environ,
            manifest=True,
            release_file=release_file,
            signed=signed,
        )
    elif pinned:
        env_manifest = os.environ.get("NARWHAL_RELEASE_MANIFEST")
        if env_manifest:
            loaded = fleet_spec.load(
                fleet_file,
                target="ssh",
                environ=os.environ,
                manifest=True,
                release_file=Path(env_manifest),
                signed=False,
            )
        else:
            beside = fleet_file.parent / release_manifest.FILE_NAME
            candidates: list[Path | None] = [beside, None] if beside.is_file() else [None]
            for candidate in candidates:
                try:
                    loaded = fleet_spec.load(
                        fleet_file,
                        target="ssh",
                        environ=os.environ,
                        manifest=True,
                        release_file=candidate,
                        signed=False,
                    )
                    break
                except ValueError:
                    continue
    if loaded is None:
        loaded = fleet_spec.load(fleet_file, target="ssh", environ=os.environ)
    env = {**fleet_spec.workstation(os.environ), **loaded.env}
    return stage_run.Deployment(directory, env, release=loaded.release)


def stop_ssh_engine(
    directory: Path,
    fleet_file: Path,
    role: str,
    *,
    release_file: Path | None = None,
    signed: bool = False,
) -> tuple[str, str | None]:
    """Remove the recorded engine container on its SSH host and return `(host_id, reason)`."""
    from ..deployment.ssh.target import engines as ssh_engines

    record = run_record.read(directory)
    entry = (record.get("stages") or {}).get(run_record.key("engine-start", role))
    if not isinstance(entry, Mapping):
        raise RuntimeError(f"{directory} has no engine-start[{role}] stage record")
    processes = entry.get("processes") or []
    proc = processes[0] if processes and isinstance(processes[0], Mapping) else {}
    product = (entry.get("products") or {}).get("engine_identity") or {}
    identity = product if isinstance(product, Mapping) and product.get("container_id") else proc
    if not isinstance(identity, Mapping) or not identity.get("container_id"):
        raise RuntimeError(f"{directory} records no container_id for {role}")
    deployment = _load_ssh_deployment(
        directory, fleet_file, release_file=release_file, signed=signed
    )
    host_id = str(identity.get("host") or "")
    host = deployment.host(host_id) if host_id else deployment.owner(role)
    removed = ssh_engines.Engines.remove_container(
        deployment.live_ssh(role), host, "down", identity, role
    )
    return host.id, None if removed == "running" else "already stopped"


def _run_ssh_deploy(directory: Path, fleet_file: Path) -> Any:
    """Run the SSH deployment stages that start stopped engines or routers."""
    from ..deployment.pipeline import progress
    from ..deployment.pipeline.deploy_graph import DEPLOY_GRAPH
    from ..deployment.pipeline.runner.contract import StageFailed
    from ..deployment.ssh.target import deployment as stage_run

    deployment = _load_ssh_deployment(directory, fleet_file)
    deployment.announce = lambda _line: None
    deployment.reporter = progress.Reporter(lambda _line: None)
    order = DEPLOY_GRAPH.order()
    recorded_until = run_record.read(directory).get("until")
    until = (
        str(recorded_until)
        if isinstance(recorded_until, str) and recorded_until in DEPLOY_GRAPH.stages
        else stage_run.LAST_STAGE
    )
    if order.index(until) < order.index("router-start"):
        until = "router-start"
    inputs = stage_run.inputs(deployment.env)
    reuse_from = stage_run.newest_earlier_run(directory, deployment.env)
    try:
        deployment.runner().run(inputs, until=until, reuse_from=reuse_from)
    except StageFailed as error:
        message = (error.record.get("failure") or {}).get("message") or str(error)
        raise RuntimeError(f"{error.key} {error.record.get('status')}: {message}") from None
    return deployment


def start_ssh_engine(directory: Path, fleet_file: Path, role: str) -> str:
    """Run the SSH deployment stages that start and readmit the stopped engine."""
    deployment = _run_ssh_deploy(directory, fleet_file)
    stages = run_record.read(directory).get("stages") or {}
    return _recorded_host(stages, role) or str(deployment.owner(role).id)


def _recorded_router_host(stages: Mapping[str, Any], role: str, deployment: Any = None) -> str:
    """Resolve the SSH host ID for router `role`, or return `""` when unknown."""
    if deployment is not None:
        with contextlib.suppress(StopIteration, ValueError):
            return str(deployment.owner(role).id)
    router_hosts = [
        str(entry.get("instance") or "")
        for name, entry in stages.items()
        if name.startswith("router-start[") and isinstance(entry, Mapping) and entry.get("instance")
    ]
    return router_hosts[0] if len(router_hosts) == 1 else ""


def stop_ssh_router(directory: Path, fleet_file: Path, role: str) -> tuple[str, str | None]:
    """Stop and remove the router container for `role` on its SSH host."""
    from ..deployment.pipeline import supervision

    record = run_record.read(directory)
    stages = record.get("stages") or {}
    deployment = _load_ssh_deployment(directory, fleet_file)
    try:
        host = deployment.owner(role)
    except StopIteration:
        raise RuntimeError(f"the fleet file does not list a host for {role}") from None
    entry = stages.get(run_record.key("router-start", host.id))
    identity: Mapping[str, Any] | None = None
    if isinstance(entry, Mapping):
        product = (entry.get("products") or {}).get("router_identity")
        processes = entry.get("processes") or []
        if isinstance(product, Mapping) and product.get("container_id"):
            identity = product
        elif processes and isinstance(processes[0], Mapping):
            identity = processes[0]
    units = deployment.supervised.supervisor(
        deployment.live_ssh(role), host, "down", str(record["run_id"])
    )
    stopped = False
    if identity is not None and identity.get("container_id"):
        with contextlib.suppress(supervision.IdentityMismatch):
            parsed = supervision.identity_from_record(identity)
            if isinstance(parsed, supervision.DockerContainer):
                stopped = units.stop(parsed)
    stopped = units.discard("router") or stopped
    return host.id, None if stopped else "already stopped"


def start_ssh_router(directory: Path, fleet_file: Path, role: str) -> str:
    """Run the SSH deployment stages that start the stopped router."""
    deployment = _run_ssh_deploy(directory, fleet_file)
    stages = run_record.read(directory).get("stages") or {}
    return _recorded_router_host(stages, role, deployment)


async def verify_router_state(
    client: RouterClient,
    *,
    paired: bool,
    timeout_s: float,
    poll_s: float | None = None,
) -> tuple[str, dict[str, Any], str | None, str | None, str | None]:
    """Poll the routers until one ready router holds the lease and any standby shadows it."""
    interval_s = actions.POLL_SECONDS if poll_s is None else poll_s
    limit_s = min(timeout_s, VERIFY_SECONDS)
    end = time.monotonic() + limit_s
    last_doc: dict[str, Any] = {}
    last_holder: str | None = None
    last_detail: str | None = "no router holds the lease"
    while True:
        remaining = max(end - time.monotonic(), 0.05)
        last_doc = await actions.status(
            client, None, timeout_s=min(remaining, actions.READ_SECONDS)
        )
        ok, holder, shadow, detail = check_router_verified(last_doc, paired=paired)
        if holder:
            last_holder = holder
        if ok:
            return actions.OK, last_doc, holder, shadow, detail
        last_detail = detail
        if time.monotonic() >= end:
            return actions.FAILED, last_doc, last_holder, None, last_detail
        await asyncio.sleep(min(interval_s, max(end - time.monotonic(), 0.0)))


def _ssh_restart_router(
    args: argparse.Namespace,
    *,
    urls: Sequence[str],
    directory: Path,
    timeout_s: float,
    open_client: Callable[[], Any],
    on_progress: actions.ProgressCallback | None = None,
    emit_plain: bool = True,
) -> dict[str, Any]:
    """Validate peer readiness, recreate the SSH router container, and verify lease recovery."""
    role = str(args.role)
    allow_outage = bool(getattr(args, "allow_outage", False))
    fleet_file = Path(args.fleet)
    scope = _ssh_scope(fleet_file, directory)
    outage_flag = " --allow-outage" if allow_outage else ""
    restart_cmd = f"narwhal fleet restart --role {shlex.quote(role)}{outage_flag}{scope}"
    deploy_cmd = f"narwhal deploy run{scope}"
    status_cmd = f"narwhal fleet status{scope}"
    steps: list[dict[str, Any]] = []

    def report(step_name: str, state: str, detail: str, completed: int) -> None:
        if on_progress is not None:
            on_progress(actions.StepProgress(step_name, role, state, detail, completed, 3))

    def emit(step: dict[str, Any], completed: int = 0) -> None:
        if not results.json_mode() and emit_plain:
            for line in format_step(step):
                print(line, flush=True)
            step["printed"] = True
        steps.append(step)
        report(
            str(step["step"]),
            str(step["outcome"]),
            str(step.get("reason") or step.get("error") or ""),
            completed,
        )

    is_paired = len(urls) >= 2

    async def read_before() -> dict[str, Any]:
        with open_client() as client_cm:
            async with client_cm as client:
                return await actions.status(
                    client, None, timeout_s=min(timeout_s, actions.READ_SECONDS)
                )

    with run_record.locked(directory):
        report("precheck", "running", "checking router readiness", 0)
        before_doc = (
            asyncio.run(read_before())
            if urls and (is_paired or allow_outage)
            else {"routers": [], "router": None}
        )
        refusal_msg, warn_outage = precheck_router_status(
            role, before_doc, urls, allow_outage=allow_outage
        )
        if refusal_msg:
            step: dict[str, Any] = {
                "step": "precheck",
                "role": role,
                "outcome": actions.REFUSED,
                "error": refusal_msg,
            }
            emit(step, 0)
            return build_router_document(
                role,
                steps,
                outcome=actions.REFUSED,
                router=before_doc.get("router"),
                routers=before_doc.get("routers"),
                error=f"restart {role} precheck: {refusal_msg}",
            )
        if warn_outage:
            print(OUTAGE_WARNING, file=sys.stderr, flush=True)

        recorded_host = _recorded_router_host(run_record.read(directory).get("stages") or {}, role)
        report("stop", "running", f"stopping {role} container", 0)
        try:
            host_id, stop_reason = stop_ssh_router(directory, fleet_file, role)
        except Exception as error:
            step = {
                "step": "stop",
                "role": role,
                **({"host": recorded_host} if recorded_host else {}),
                "outcome": actions.FAILED,
                "error": str(error),
                "continue_with": restart_cmd,
            }
            emit(step, 1)
            return build_router_document(
                role,
                steps,
                outcome=actions.FAILED,
                router=before_doc.get("router"),
                error=f"restart {role} stop: {error}; continue with: {restart_cmd}",
                continue_with=restart_cmd,
            )
        emit(
            {
                "step": "stop",
                "role": role,
                "host": host_id,
                "outcome": actions.OK,
                **({"reason": stop_reason} if stop_reason else {}),
            },
            1,
        )

    report("start", "running", f"starting {role} container", 1)
    try:
        started_host = start_ssh_router(directory, fleet_file, role)
    except Exception as error:
        step = {
            "step": "start",
            "role": role,
            "host": host_id,
            "outcome": actions.FAILED,
            "error": str(error),
            "continue_with": deploy_cmd,
        }
        emit(step, 2)
        return build_router_document(
            role,
            steps,
            outcome=actions.FAILED,
            error=f"restart {role} start: {error}; continue with: {deploy_cmd}",
            continue_with=deploy_cmd,
        )
    emit({"step": "start", "role": role, "host": started_host or host_id, "outcome": actions.OK}, 2)

    async def run_verify() -> tuple[str, dict[str, Any], str | None, str | None, str | None]:
        with open_client() as client_cm:
            async with client_cm as client:
                return await verify_router_state(client, paired=is_paired, timeout_s=timeout_s)

    report("verify", "running", "verifying lease and standby readiness", 2)
    try:
        verify_outcome, verify_doc, holder_url, shadow_url, detail = asyncio.run(run_verify())
    except Exception as error:
        verify_outcome, verify_doc, holder_url, shadow_url, detail = (
            actions.FAILED,
            {},
            None,
            None,
            str(error),
        )
    if verify_outcome != actions.OK:
        step = {
            "step": "verify",
            "role": role,
            **({"router": holder_url} if holder_url else {}),
            "outcome": actions.FAILED,
            "error": detail,
            "continue_with": status_cmd,
        }
        emit(step, 3)
        return build_router_document(
            role,
            steps,
            outcome=actions.FAILED,
            router=holder_url,
            lease=verify_doc.get("lease"),
            routers=verify_doc.get("routers"),
            error=f"restart {role} verify: {detail}; continue with: {status_cmd}",
            continue_with=status_cmd,
        )
    emit(
        {
            "step": "verify",
            "role": role,
            **({"router": holder_url} if holder_url else {}),
            "outcome": actions.OK,
            **({"reason": detail} if detail else {}),
        },
        3,
    )
    return build_router_document(
        role,
        steps,
        outcome=actions.OK,
        router=holder_url,
        shadowing=shadow_url,
        lease=verify_doc.get("lease"),
        routers=verify_doc.get("routers"),
    )


def ssh_restart(
    args: argparse.Namespace,
    *,
    loaded: Mapping[str, str],
    directory: Path,
    timeout_s: float,
    open_client: Callable[[], Any],
    urls: Sequence[str] = (),
    on_progress: actions.ProgressCallback | None = None,
    on_drain_tick: actions.DrainTickCallback | None = None,
    emit_plain: bool = True,
) -> dict[str, Any]:
    """Restart one engine or router across SSH hosts and check readiness."""
    if getattr(args, "role", None) is not None:
        router_urls = (
            list(urls)
            or list(getattr(args, "router", None) or [])
            or [
                loaded[key].rstrip("/")
                for key in ("NARWHAL_ROUTER_URL", "NARWHAL_STANDBY_ROUTER_URL")
                if loaded.get(key)
            ]
        )
        return _ssh_restart_router(
            args,
            urls=router_urls,
            directory=directory,
            timeout_s=timeout_s,
            open_client=open_client,
            on_progress=on_progress,
            emit_plain=emit_plain,
        )
    raw_engine = getattr(args, "engine", None)
    iid = str(raw_engine if raw_engine is not None else args.engines[0])
    fleet_file = Path(args.fleet)
    scope = _ssh_scope(fleet_file, directory)
    wave_cmd = f"narwhal fleet drain --wave{scope}"
    restart_cmd = f"narwhal fleet restart {shlex.quote(iid)}{scope}"
    deploy_cmd = f"narwhal deploy run{scope}"
    readmit_cmd = f"narwhal fleet readmit {shlex.quote(iid)}{scope}"
    steps: list[dict[str, Any]] = []

    def report(step_name: str, state: str, detail: str, completed: int) -> None:
        if on_progress is not None:
            on_progress(actions.StepProgress(step_name, iid, state, detail, completed, 4))

    def emit(step: dict[str, Any], completed: int = 0) -> None:
        if not results.json_mode() and emit_plain:
            for line in format_step(step):
                print(line, flush=True)
            step["printed"] = True
        steps.append(step)
        report(
            str(step["step"]),
            str(step["outcome"]),
            str(step.get("reason") or step.get("error") or ""),
            completed,
        )

    with run_record.locked(directory):
        report("precheck", "running", "checking restart policy", 0)
        role, refusal_message, needs_wave = precheck_run(directory, iid, loaded)
        if refusal_message:
            cont = wave_cmd if needs_wave else None
            step: dict[str, Any] = {
                "step": "precheck",
                "engine": iid,
                "outcome": actions.REFUSED,
                "error": refusal_message,
                **({"continue_with": cont} if cont else {}),
            }
            emit(step, 0)
            return build_document(
                iid,
                steps,
                outcome=actions.REFUSED,
                error=f"restart {iid} precheck: {refusal_message}",
                continue_with=cont,
            )

        async def run_drain() -> tuple[str, str | None, str | None, str | None]:
            with open_client() as client_cm:
                async with client_cm as client:
                    return await drain_for_restart(
                        client,
                        iid,
                        deadline_s=getattr(args, "deadline", None),
                        timeout_s=timeout_s,
                        on_drain_tick=on_drain_tick,
                    )

        report("drain", "running", "draining in-flight requests", 0)
        drain_outcome, router, drain_error, drain_reason = asyncio.run(run_drain())
        if drain_outcome == actions.REFUSED:
            cont = wave_cmd if "wave" in (drain_error or "") else None
            step = {
                "step": "precheck",
                "engine": iid,
                **({"router": router} if router else {}),
                "outcome": actions.REFUSED,
                "error": drain_error,
                **({"continue_with": cont} if cont else {}),
            }
            emit(step, 0)
            return build_document(
                iid,
                steps,
                outcome=actions.REFUSED,
                router=router,
                error=f"restart {iid} precheck: {drain_error}",
                continue_with=cont,
            )
        if drain_outcome != actions.OK:
            step = {
                "step": "drain",
                "engine": iid,
                **({"router": router} if router else {}),
                "outcome": actions.FAILED,
                "error": drain_error,
                "continue_with": restart_cmd,
            }
            emit(step, 1)
            return build_document(
                iid,
                steps,
                outcome=actions.FAILED,
                router=router,
                error=f"restart {iid} drain: {drain_error}; continue with: {restart_cmd}",
                continue_with=restart_cmd,
            )
        emit(
            {
                "step": "drain",
                "engine": iid,
                **({"router": router} if router else {}),
                "outcome": actions.OK,
                **({"reason": drain_reason} if drain_reason else {}),
            },
            1,
        )

        recorded_host = _recorded_host(run_record.read(directory).get("stages") or {}, role)
        report("stop", "running", f"stopping {role} container", 1)
        try:
            host_id, stop_reason = stop_ssh_engine(directory, fleet_file, role)
        except Exception as error:
            step = {
                "step": "stop",
                "engine": iid,
                **({"host": recorded_host} if recorded_host else {}),
                "outcome": actions.FAILED,
                "error": str(error),
                "continue_with": restart_cmd,
            }
            emit(step, 2)
            return build_document(
                iid,
                steps,
                outcome=actions.FAILED,
                router=router,
                error=f"restart {iid} stop: {error}; continue with: {restart_cmd}",
                continue_with=restart_cmd,
            )
        emit(
            {
                "step": "stop",
                "engine": iid,
                "host": host_id,
                "outcome": actions.OK,
                **({"reason": stop_reason} if stop_reason else {}),
            },
            2,
        )

    report("start", "running", f"starting {role} container", 2)
    try:
        started_host = start_ssh_engine(directory, fleet_file, role)
    except Exception as error:
        step = {
            "step": "start",
            "engine": iid,
            "host": host_id,
            "outcome": actions.FAILED,
            "error": str(error),
            "continue_with": deploy_cmd,
        }
        emit(step, 3)
        return build_document(
            iid,
            steps,
            outcome=actions.FAILED,
            router=router,
            error=f"restart {iid} start: {error}; continue with: {deploy_cmd}",
            continue_with=deploy_cmd,
        )
    emit(
        {"step": "start", "engine": iid, "host": started_host or host_id, "outcome": actions.OK},
        3,
    )

    async def run_verify() -> tuple[str, str | None, str | None]:
        with open_client() as client_cm:
            async with client_cm as client:
                return await verify_in_placement(client, iid, timeout_s=timeout_s)

    report("readmit", "running", "verifying engine in placement", 3)
    try:
        verify_outcome, verified_router, verify_error = asyncio.run(run_verify())
    except Exception as error:
        verify_outcome, verified_router, verify_error = actions.FAILED, None, str(error)
    final_router = verified_router or router
    if verify_outcome != actions.OK:
        step = {
            "step": "readmit",
            "engine": iid,
            **({"router": final_router} if final_router else {}),
            "outcome": actions.FAILED,
            "error": verify_error,
            "continue_with": readmit_cmd,
        }
        emit(step, 4)
        return build_document(
            iid,
            steps,
            outcome=actions.FAILED,
            router=final_router,
            error=f"restart {iid} readmit: {verify_error}; continue with: {readmit_cmd}",
            continue_with=readmit_cmd,
        )
    emit(
        {
            "step": "readmit",
            "engine": iid,
            **({"router": final_router} if final_router else {}),
            "outcome": actions.OK,
        },
        4,
    )
    return build_document(iid, steps, outcome=actions.OK, router=final_router)
