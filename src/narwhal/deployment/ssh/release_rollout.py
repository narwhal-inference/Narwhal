"""Rolling Narwhal release upgrades for SSH fleets, router pairs included."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import shlex
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from narwhal import __version__
from narwhal.contracts import canonical_digest
from narwhal.files import digest as file_digest
from narwhal.files import replace_private, write_private

from ...fleet import actions
from ...fleet import restart as fleet_restart
from ...fleet.routers import RouterClient
from ...runtime.control_token import ROUTER_TOKEN_ENV
from .. import balancer, engine_rollout, remote
from ..pipeline import deployment_status, run_record, supervision
from ..pipeline.commands import RemoteError, RemoteTimeout
from ..pipeline.deploy_graph import DEPLOY_GRAPH
from ..pipeline.graph import INPUT, LIVE, Stage
from ..pipeline.run_record import PASSED, key
from ..pipeline.runner.contract import Input
from ..pipeline.runner.run import Run
from ..provision import discovery, images
from ..spec import router_settings
from ..spec.hosts import ROUTER_ROLES, SSH, Host
from ..spec.inputs import node_number
from ..spec.role_env import ATTESTATION_KEY_PATH, credential_names
from . import inputs as ssh_inputs
from . import roll_adopt
from .target import deployment as stage_run
from .target import frontends as ssh_frontends
from .target import routers as ssh_routers

SINGLE_ROUTER_OUTAGE_WARNING = (
    "narwhal: deploy roll: warning: upgrading a single router stops serving requests until the "
    "router starts again."
)
DEFAULT_POLL_S = 1.0
_SSH_ERRORS = (
    remote.StepFailed,
    RemoteError,
    RemoteTimeout,
    supervision.SupervisionError,
    OSError,
    ValueError,
)
RollGateError = engine_rollout.RollGateError


@dataclasses.dataclass(frozen=True)
class RollChanges:
    """Classified fleet-file changes eligible for `narwhal deploy roll`."""

    release_changed: bool
    engine_image_changed: bool
    orig_image: str
    new_image: str


def _recorded_haproxy_image(
    directory: Path,
    record: Mapping[str, Any],
) -> str | None:
    """Return the previously recorded HAProxy image reference from `images` evidence, or None."""
    for entry in (record.get("stages") or {}).values():
        if not isinstance(entry, Mapping) or entry.get("stage") != "images":
            continue
        if entry.get("status") != PASSED:
            continue
        evidence = directory / str(entry.get("directory") or "") / images.EVIDENCE
        if not evidence.is_file():
            continue
        try:
            doc = stage_run.read_json(evidence)
        except (OSError, ValueError):
            continue
        refs = doc.get("references") or {}
        if isinstance(refs, Mapping) and isinstance(refs.get("haproxy"), str) and refs["haproxy"]:
            return str(refs["haproxy"])
        imgs = doc.get("images") or {}
        if isinstance(imgs, Mapping) and isinstance(imgs.get("haproxy"), str) and imgs["haproxy"]:
            return str(imgs["haproxy"])
    return None


def classify_changes(
    directory: Path,
    record: Mapping[str, Any],
    env: Mapping[str, str],
    discover_dir: Path,
    engine_roles: Sequence[str],
    *,
    effective_orig_image: str | None = None,
) -> RollChanges:
    """Verify only `spec.release` or `spec.engines.image` changed and return `RollChanges`."""
    secret = run_record.find_salt(directory)
    if secret is None:
        raise ValueError(f"{directory} has no run salt; run narwhal deploy run first")
    current_inputs = ssh_inputs.inputs(env)
    recorded_inputs = record.get("inputs") or {}
    other_changed = [
        name
        for name, item in current_inputs.items()
        if name not in ("discovery", "release", "trial", "container_mounts")
        and name in recorded_inputs
        and recorded_inputs[name].get("digest") != run_record.keyed(secret, item.digest)
    ]
    haproxy_changed = False
    if "router" in other_changed:
        recorded_haproxy = _recorded_haproxy_image(directory, record)
        if recorded_haproxy is not None:
            restored_router_env = {**env, "NARWHAL_HAPROXY_IMAGE": recorded_haproxy}
            restored_router = ssh_inputs.inputs(restored_router_env)["router"]
            expected_router = (recorded_inputs.get("router") or {}).get("digest")
            if (
                expected_router is not None
                and run_record.keyed(secret, restored_router.digest) == expected_router
            ):
                other_changed.remove("router")
                haproxy_changed = True
    if other_changed:
        raise RollGateError(
            "only spec.engines.image or spec.release may change for narwhal deploy roll, and "
            f"{', '.join(sorted(other_changed))} changed; run narwhal deploy run instead"
        )
    release_item = current_inputs.get("release")
    recorded_release = recorded_inputs.get("release")
    mounts_item = current_inputs.get("container_mounts")
    recorded_mounts = recorded_inputs.get("container_mounts")
    mounts_changed = bool(
        mounts_item is not None
        and isinstance(recorded_mounts, Mapping)
        and recorded_mounts.get("digest") != run_record.keyed(secret, mounts_item.digest)
    )
    release_changed = bool(
        haproxy_changed
        or mounts_changed
        or (
            release_item is not None
            and (
                not isinstance(recorded_release, Mapping)
                or recorded_release.get("digest") != run_record.keyed(secret, release_item.digest)
            )
        )
    )
    wanted_images = {
        discovery.value(env, node_number(role), "ENGINE_IMAGE") for role in engine_roles
    }
    if len(wanted_images) != 1 or any(
        k.startswith("NARWHAL_NODE_") and k.endswith("_ENGINE_IMAGE") for k in env
    ):
        raise RollGateError(
            "only spec.engines.image or spec.release may change for narwhal deploy roll; set "
            "one fleet-wide spec.engines.image"
        )
    inputs_file = discover_dir / "discovery" / f"{engine_roles[0]}-inputs.json"
    recorded_image = str(stage_run.read_json(inputs_file)["image"])
    restored_env = {**env, "NARWHAL_ENGINE_IMAGE": recorded_image}
    restored_discovery = ssh_inputs.inputs(restored_env)["discovery"]
    expected = (recorded_inputs.get("discovery") or {}).get("digest")
    if expected is not None and run_record.keyed(secret, restored_discovery.digest) != expected:
        raise RollGateError(
            "only spec.engines.image or spec.release may change for narwhal deploy roll; run "
            "narwhal deploy run to apply other engine or launch changes"
        )
    orig_image = effective_orig_image or recorded_image
    new_image = str(env["NARWHAL_ENGINE_IMAGE"])
    return RollChanges(
        release_changed=release_changed,
        engine_image_changed=new_image != orig_image,
        orig_image=orig_image,
        new_image=new_image,
    )


def router_urls(env: Mapping[str, str]) -> list[str]:
    """Return the configured SSH router base URLs in `(primary, standby)` order."""
    urls = [env["NARWHAL_ROUTER_URL"].rstrip("/")]
    if ssh_inputs.paired(env):
        urls.append(ssh_inputs.pair(env).standby_url.rstrip("/"))
    return urls


def precheck_router_pair(
    status_doc: Mapping[str, Any],
    urls: Sequence[str],
    *,
    release_changed: bool,
    allow_outage: bool,
) -> tuple[str | None, bool]:
    """Validate router-pair health or single-router outage consent before rolling."""
    if len(urls) < 2:
        if release_changed and not allow_outage:
            return (
                "upgrading a single router stops serving requests until it starts again; "
                "pass --allow-outage to accept the outage",
                False,
            )
        return None, bool(release_changed)
    ok, _holder, _shadow, detail = fleet_restart.check_router_verified(status_doc, paired=True)
    if not ok:
        return f"cannot roll while the router pair is not healthy ({detail})", False
    return None, False


def pull_release_images(
    deployment: stage_run.Deployment,
    roll_dir: Path,
    ssh: SSH,
    *,
    announce: Callable[[str], None],
) -> dict[str, dict[str, Any]]:
    """Pull the target release's images on every host without stopping running containers."""
    if deployment.release is None:
        raise RollGateError(
            "rolling to a new spec.release needs its release manifest; pass --release-manifest "
            "FILE for a pre-release or air-gapped upgrade"
        )
    pulled_by_host: dict[str, dict[str, Any]] = {}
    for host in deployment.hosts():
        wanted = images.wanted(host, deployment.env, deployment.release)
        try:
            output = ssh.run(host, "images", "pull the release images", images.pull_script(wanted))
            platform, found = images.found_images(output)
            images.check(host, platform, found, wanted)
        except _SSH_ERRORS as error:
            raise RollGateError(f"{host.id}: {error}") from None
        pulled = {name: found[name] for name in sorted(wanted)}
        evidence_dir = roll_dir / "images" / host.id
        evidence_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        evidence_doc = {
            "host": host.id,
            "release": deployment.release.version,
            "platform": platform,
            "references": {name: wanted[name].reference for name in sorted(wanted)},
            "images": pulled,
        }
        stage_run.write_json(evidence_dir / images.EVIDENCE, evidence_doc)
        announce(
            f"roll: {host.id} pulled {', '.join(pulled)} of release {deployment.release.version}"
        )
        pulled_by_host[host.id] = {
            "host": host.id,
            "images": pulled,
            "directory": evidence_dir,
            "document": evidence_doc,
        }
    return pulled_by_host


def _container_for_host(
    deployment: stage_run.Deployment,
    pulled_by_host: Mapping[str, Mapping[str, Any]],
    remote_dir: str,
    host: Host,
    **options: Any,
) -> remote.Container:
    if host.id in pulled_by_host:
        return deployment.container(
            Path(pulled_by_host[host.id]["directory"]), remote_dir, host, **options
        )
    return deployment.live_container(host, **options)


def _start_supervised(
    deployment: stage_run.Deployment,
    ssh: SSH,
    host: Host,
    *,
    stage: str,
    run_id: str,
    remote_dir: str,
    work_rel: str,
    name: str,
    argv: Sequence[str],
    environment: Mapping[str, str],
    secret_names: set[str],
    container: remote.Container,
    checks: Sequence[tuple[str, int]],
    stop_timeout_s: int = supervision.STOP_GRACE_SECONDS,
    launch_rel: str = "",
) -> supervision.DockerContainer:
    """Start one supervised container in the target host image and verify its health checks."""
    units = deployment.supervised.supervisor(ssh, host, stage, run_id)
    home = deployment.supervised.home(ssh, host, stage)
    root = f"{home}/{remote_dir}"
    work = f"{root}/{work_rel}"
    credential_root = f"{root}/{remote.CREDENTIAL_ROOT}"
    hidden = remote.hidden_directories(root, run_id)
    ssh.run(
        host,
        stage,
        f"create {name} directory",
        f"(umask 077 && mkdir -p {shlex.join([work, *hidden])})",
    )
    environment_file = f"{work}/{name}.env"
    credential_directory = f"{credential_root}/{name}"
    credentials = {k: v for k, v in environment.items() if k in secret_names}
    command = remote.supervised_argv(
        container,
        units.name(name),
        run_id,
        tuple(part.replace("{root}", root) for part in argv),
        home,
        environment_file,
        stop_timeout_s,
        hidden,
        credential_directory,
        [k for k, v in credentials.items() if v],
        (f"{root}/{launch_rel}",) if launch_rel else (),
    )
    spec = supervision.ProcessSpec(
        name,
        command,
        Path(root),
        Path(f"{work}/{name}.log"),
        {k: v for k, v in environment.items() if k not in secret_names},
        stop_timeout_s,
        credentials,
    )
    started = units.start(
        spec,
        environment_file=environment_file,
        credential_directory=credential_directory,
    )
    shell = remote.ImageShell(ssh, lambda _h: container)
    try:
        for url, seconds in checks:
            deployment.supervised.wait(shell, host, stage, url, seconds, remote_dir)
    except BaseException as error:
        with contextlib.suppress(supervision.SupervisionError, OSError, ValueError):
            units.halt(name)
        error.add_note(f"{name} output on {host.id}: docker logs {units.name(name)}")
        raise
    return started


def roll_sidecars(
    deployment: stage_run.Deployment,
    record: Mapping[str, Any],
    stage_env: Mapping[str, str],
    remote_dir: str,
    roll_dir: Path,
    attempt_id: str,
    loaded_fleet: Mapping[str, Any],
    pulled_by_host: Mapping[str, Mapping[str, Any]],
    ssh: SSH,
    *,
    announce: Callable[[str], None],
) -> dict[str, dict[str, Any]]:
    """Upgrade each engine's attestation sidecar one at a time while engines keep serving."""
    run_id = str(record["run_id"])
    _, _, roles_dir = deployment.recorded_package()
    stages = record.get("stages") or {}
    secret_names = set(credential_names(loaded_fleet))
    secret_names.add(ROUTER_TOKEN_ENV)
    if (loaded_fleet.get("engine") or {}).get("engine_api_key_env"):
        secret_names.add(str(loaded_fleet["engine"]["engine_api_key_env"]))
    rolled: dict[str, dict[str, Any]] = {}
    remote_roll = f"runs/deploy/{run_id}/roll/attempt-{attempt_id}"
    for role in deployment.engines():
        host = deployment.owner(role)
        node = node_number(role)
        name = f"sidecar-{node}"
        prep_entry = stages.get(key("engine-prepare", role))
        launch_prod = (prep_entry or {}).get("products", {}).get("launch") or {}
        launch_rel = str(launch_prod.get("directory") or "")
        if not launch_rel:
            raise RollGateError(f"{role}: missing recorded launch directory for sidecar upgrade")
        env_values = deployment.role_env(roles_dir, role)
        url = env_values.get(f"NARWHAL_NODE_{node}_ATTESTATION_URL", "")
        if not url:
            raise RollGateError(f"{role}: missing attestation URL in role environment")
        container = _container_for_host(deployment, pulled_by_host, remote_dir, host)
        announce(f"roll: upgrading {role} attestation sidecar on {host.id}")
        try:
            started = _start_supervised(
                deployment,
                ssh,
                host,
                stage="sidecar-start",
                run_id=run_id,
                remote_dir=remote_dir,
                work_rel=f"{remote_roll}/sidecars/{role}",
                name=name,
                argv=(
                    "python",
                    "-m",
                    "narwhal.deployment.attestation_contract.cli",
                    "serve",
                    "--run",
                    f"{{root}}/{launch_rel}",
                    "--key-file",
                    f"{{root}}/{ATTESTATION_KEY_PATH}",
                ),
                environment=env_values,
                secret_names=secret_names,
                container=container,
                checks=[(url, stage_run.HEALTH_SECONDS)],
                launch_rel=launch_rel,
            )
            verify_out = roll_dir / "sidecar-verify" / role
            verify_out.mkdir(mode=0o700, parents=True, exist_ok=True)
            remote.run(
                ssh,
                remote.Step(
                    host,
                    "sidecar-verify",
                    f"verify upgraded {role} sidecar",
                    remote_dir,
                    role,
                    "python -m narwhal.deployment.attestation_contract.cli verify "
                    f"--run {shlex.quote(launch_rel)}",
                    None,
                    None,
                    "",
                    container,
                ),
                verify_out,
            )
        except _SSH_ERRORS as error:
            raise RollGateError(f"{role} sidecar upgrade failed: {error}") from None
        rolled[role] = {"host": host.id, **started.record()}
    return rolled


def roll_witness(
    deployment: stage_run.Deployment,
    record: Mapping[str, Any],
    remote_dir: str,
    roll_dir: Path,
    attempt_id: str,
    loaded_fleet: Mapping[str, Any],
    pulled_by_host: Mapping[str, Mapping[str, Any]],
    ssh: SSH,
    *,
    announce: Callable[[str], None],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Upgrade the lease witness container while preserving its persistent lease state."""
    run_id = str(record["run_id"])
    routers = ssh_inputs.pair(deployment.env)
    host = deployment.owner("witness")
    _, _, roles_dir = deployment.recorded_package()
    container = _container_for_host(deployment, pulled_by_host, remote_dir, host)
    address = urlsplit(routers.witness_url)
    secret_names = set(credential_names(loaded_fleet))
    secret_names.add(ROUTER_TOKEN_ENV)
    remote_roll = f"runs/deploy/{run_id}/roll/attempt-{attempt_id}"
    announce(f"roll: upgrading lease witness on {host.id}")
    try:
        started = _start_supervised(
            deployment,
            ssh,
            host,
            stage="witness-start",
            run_id=run_id,
            remote_dir=remote_dir,
            work_rel=f"{remote_roll}/witness",
            name="witness",
            argv=(
                "narwhal-witness",
                "--state",
                "{root}/" + ssh_routers.WITNESS_STATE,
                "--host",
                str(address.hostname),
                "--port",
                str(address.port),
            ),
            environment=deployment.role_env(roles_dir, "witness"),
            secret_names=secret_names,
            container=container,
            checks=[(routers.witness_url + "/health", stage_run.HEALTH_SECONDS)],
        )
        evidence: dict[str, Any] = {"witness_url": routers.witness_url, "reads": {}}
        for role in ROUTER_ROLES:
            reader = deployment.owner(role)
            reader_shell = remote.ImageShell(
                ssh,
                lambda h: _container_for_host(deployment, pulled_by_host, remote_dir, h),
            )
            script = stage_run.host_http(remote_dir, "witness", routers.witness_url, role=role)
            read = reader_shell.run(reader, "witness-start", "read the witness lease", script)
            evidence["reads"][reader.id] = json.loads(read)
    except _SSH_ERRORS as error:
        raise RollGateError(f"witness upgrade failed: {error}") from None
    stage_run.write_json(roll_dir / "witness.json", evidence)
    return {"host": host.id, **started.record()}, evidence


async def _wait_router_state(
    client: RouterClient,
    *,
    paired: bool,
    timeout_s: float,
    poll_s: float = DEFAULT_POLL_S,
    expected_holder: str | None = None,
    expected_shadow: str | None = None,
    require_shadow: bool = True,
) -> tuple[dict[str, Any], str, str | None]:
    """Poll router status until the expected lease holder and optional standby are verified."""
    end = time.monotonic() + timeout_s
    last_detail = "no router holds the lease"
    while True:
        remaining = max(0.05, end - time.monotonic())
        doc = await actions.status(client, None, timeout_s=min(remaining, actions.READ_SECONDS))
        ok, holder, shadow, detail = fleet_restart.check_router_verified(
            doc, paired=paired and require_shadow
        )
        if ok and holder is not None:
            holder_ok = expected_holder is None or holder.rstrip("/") == expected_holder.rstrip("/")
            shadow_ok = (
                expected_shadow is None
                or not require_shadow
                or (shadow is not None and shadow.rstrip("/") == expected_shadow.rstrip("/"))
            )
            if holder_ok and shadow_ok:
                return doc, holder, shadow
            last_detail = (
                f"router holder is {holder}, shadowing {shadow or 'none'} "
                f"(expected holder {expected_holder or 'any'}, shadow {expected_shadow or 'any'})"
            )
        else:
            last_detail = detail or "router pair not ready"
        if time.monotonic() >= end:
            raise RollGateError(f"router pair did not reach target state: {last_detail}")
        await asyncio.sleep(min(poll_s, max(0.0, end - time.monotonic())))


def _stop_router_container(
    deployment: stage_run.Deployment,
    ssh: SSH,
    host: Host,
    record: Mapping[str, Any],
) -> None:
    """Stop and remove the running router container on `host`."""
    run_id = str(record["run_id"])
    units = deployment.supervised.supervisor(ssh, host, "router-start", run_id)
    entry = (record.get("stages") or {}).get(key("router-start", host.id))
    identity: Mapping[str, Any] | None = None
    if isinstance(entry, Mapping):
        product = (entry.get("products") or {}).get("router_identity")
        processes = entry.get("processes") or []
        if isinstance(product, Mapping) and product.get("container_id"):
            identity = product
        elif processes and isinstance(processes[0], Mapping):
            identity = processes[0]
    if identity is not None and identity.get("container_id"):
        with contextlib.suppress(supervision.IdentityMismatch):
            parsed = supervision.identity_from_record(identity)
            if isinstance(parsed, supervision.DockerContainer):
                units.stop(parsed)
    units.discard("router")


def _start_router_container(
    deployment: stage_run.Deployment,
    ssh: SSH,
    host: Host,
    *,
    record: Mapping[str, Any],
    remote_dir: str,
    remote_limits_fleet: str,
    work_rel: str,
    url: str,
    peer_url: str | None,
    witness_url: str | None,
    loaded_fleet: Mapping[str, Any],
    pulled_by_host: Mapping[str, Mapping[str, Any]],
) -> tuple[supervision.DockerContainer, str]:
    """Start one upgraded router container on `host` and wait for `/health`."""
    run_id = str(record["run_id"])
    _, _, roles_dir = deployment.recorded_package()
    role = deployment.router_role(host.id)
    address = urlsplit(url)
    journal_rel = f"{work_rel}/journal.jsonl"
    argv = [
        "narwhal-serve",
        "--fleet",
        "{root}/" + remote_limits_fleet,
        "--host",
        str(address.hostname),
        "--port",
        str(address.port),
        "--journal",
        "{root}/" + journal_rel,
        "--router-id",
        host.id,
        "--deployment-status",
        "{root}/" + deployment_status.HOST_PATH,
    ]
    if peer_url is not None and witness_url is not None:
        argv += ["--lease-url", witness_url, "--standby-of", peer_url]
    else:
        argv.append("--resume")
    stop_timeout_s = supervision.stop_timeout(router_settings.drain_seconds(loaded_fleet))
    secret_names = set(credential_names(loaded_fleet))
    secret_names.add(ROUTER_TOKEN_ENV)
    container = _container_for_host(deployment, pulled_by_host, remote_dir, host)
    started = _start_supervised(
        deployment,
        ssh,
        host,
        stage="router-start",
        run_id=run_id,
        remote_dir=remote_dir,
        work_rel=work_rel,
        name="router",
        argv=argv,
        environment=deployment.role_env(roles_dir, role),
        secret_names=secret_names,
        container=container,
        checks=[(url.rstrip("/") + "/health", stage_run.HEALTH_SECONDS)],
        stop_timeout_s=stop_timeout_s,
    )
    return started, journal_rel


async def roll_routers(
    client: RouterClient,
    deployment: stage_run.Deployment,
    record: Mapping[str, Any],
    remote_dir: str,
    roll_dir: Path,
    attempt_id: str,
    loaded_fleet: Mapping[str, Any],
    pulled_by_host: Mapping[str, Mapping[str, Any]],
    ssh: SSH,
    *,
    allow_outage: bool,
    timeout_s: float,
    poll_s: float = DEFAULT_POLL_S,
    announce: Callable[[str], None],
) -> dict[str, Any]:
    """Upgrade a router pair standby-first, or a single router when `--allow-outage` is set."""
    run_id = str(record["run_id"])
    limits_dir = deployment.recorded("fleet-limits")
    limits_rel = limits_dir.relative_to(deployment.directory).as_posix()
    remote_limits_fleet = f"runs/deploy/{run_id}/{limits_rel}/fleet.json"
    remote_roll = f"runs/deploy/{run_id}/roll/attempt-{attempt_id}"
    urls = router_urls(deployment.env)
    is_paired = len(urls) >= 2

    if not is_paired:
        if not allow_outage:
            raise RollGateError(
                "upgrading a single router stops serving requests until it starts again; "
                "pass --allow-outage to accept the outage"
            )
        print(SINGLE_ROUTER_OUTAGE_WARNING, file=sys.stderr, flush=True)
        host = deployment.host(deployment.primary())
        url = urls[0]
        announce(f"roll: upgrading single router on {host.id}")
        try:
            _stop_router_container(deployment, ssh, host, record)
            started, journal_rel = _start_router_container(
                deployment,
                ssh,
                host,
                record=record,
                remote_dir=remote_dir,
                remote_limits_fleet=remote_limits_fleet,
                work_rel=f"{remote_roll}/router/{host.id}",
                url=url,
                peer_url=None,
                witness_url=None,
                loaded_fleet=loaded_fleet,
                pulled_by_host=pulled_by_host,
            )
        except _SSH_ERRORS as error:
            raise RollGateError(f"router upgrade on {host.id} failed: {error}") from None
        doc, holder, _ = await _wait_router_state(
            client, paired=False, expected_holder=url, timeout_s=timeout_s, poll_s=poll_s
        )
        identity = {"host": host.id, **started.record()}
        return {
            "order": [host.id],
            "identities": {host.id: identity},
            "journals": {host.id: journal_rel},
            "router": holder,
            "shadowing": None,
            "lease": doc.get("lease"),
            "steps": [{"host": host.id, "role": "router", "outcome": "ok"}],
        }

    before_doc = await actions.status(client, None, timeout_s=min(timeout_s, actions.READ_SECONDS))
    refusal, _ = precheck_router_pair(
        before_doc, urls, release_changed=True, allow_outage=allow_outage
    )
    if refusal:
        raise RollGateError(refusal)

    pair_cfg = ssh_inputs.pair(deployment.env)
    primary_host = deployment.owner("router")
    standby_host = deployment.owner("standby-router")
    host_by_url = {
        deployment.router_url(primary_host.id).rstrip("/"): primary_host,
        pair_cfg.standby_url.rstrip("/"): standby_host,
    }
    active_url = str(before_doc["router"]).rstrip("/")
    if active_url not in host_by_url:
        raise RollGateError(f"active router {active_url} does not match configured pair {urls}")
    active_host = host_by_url[active_url]
    other_url = next(u for u in host_by_url if u != active_url)
    other_host = host_by_url[other_url]

    identities: dict[str, dict[str, Any]] = {}
    journals: dict[str, str] = {}
    steps: list[dict[str, Any]] = []

    announce(f"roll: upgrading standby router on {other_host.id} ({other_url})")
    try:
        _stop_router_container(deployment, ssh, other_host, record)
        started_standby, standby_journal = _start_router_container(
            deployment,
            ssh,
            other_host,
            record=record,
            remote_dir=remote_dir,
            remote_limits_fleet=remote_limits_fleet,
            work_rel=f"{remote_roll}/router/{other_host.id}",
            url=other_url,
            peer_url=active_url,
            witness_url=pair_cfg.witness_url,
            loaded_fleet=loaded_fleet,
            pulled_by_host=pulled_by_host,
        )
    except _SSH_ERRORS as error:
        raise RollGateError(f"standby router upgrade on {other_host.id} failed: {error}") from None
    identities[other_host.id] = {"host": other_host.id, **started_standby.record()}
    journals[other_host.id] = standby_journal

    await _wait_router_state(
        client,
        paired=True,
        expected_holder=active_url,
        expected_shadow=other_url,
        timeout_s=timeout_s,
        poll_s=poll_s,
    )
    steps.append({"host": other_host.id, "role": "standby", "outcome": "ok"})

    recheck = await actions.status(client, None, timeout_s=min(timeout_s, actions.READ_SECONDS))
    recheck_ok, re_holder, re_shadow, re_detail = fleet_restart.check_router_verified(
        recheck, paired=True
    )
    if (
        not recheck_ok
        or (re_holder or "").rstrip("/") != active_url
        or (re_shadow or "").rstrip("/") != other_url
    ):
        raise RollGateError(
            f"standby router {other_host.id} stopped shadowing before primary failover "
            f"({re_detail})"
        )

    announce(
        f"roll: failing over to {other_host.id} and upgrading primary router on {active_host.id}"
    )
    try:
        _stop_router_container(deployment, ssh, active_host, record)
    except _SSH_ERRORS as error:
        raise RollGateError(
            f"stopping primary router on {active_host.id} failed: {error}"
        ) from None

    await _wait_router_state(
        client,
        paired=True,
        expected_holder=other_url,
        require_shadow=False,
        timeout_s=timeout_s,
        poll_s=poll_s,
    )

    try:
        started_primary, primary_journal = _start_router_container(
            deployment,
            ssh,
            active_host,
            record=record,
            remote_dir=remote_dir,
            remote_limits_fleet=remote_limits_fleet,
            work_rel=f"{remote_roll}/router/{active_host.id}",
            url=active_url,
            peer_url=other_url,
            witness_url=pair_cfg.witness_url,
            loaded_fleet=loaded_fleet,
            pulled_by_host=pulled_by_host,
        )
    except _SSH_ERRORS as error:
        raise RollGateError(
            f"former primary router upgrade on {active_host.id} failed: {error}"
        ) from None
    identities[active_host.id] = {"host": active_host.id, **started_primary.record()}
    journals[active_host.id] = primary_journal

    final_doc, final_holder, final_shadow = await _wait_router_state(
        client,
        paired=True,
        expected_holder=other_url,
        expected_shadow=active_url,
        timeout_s=timeout_s,
        poll_s=poll_s,
    )
    steps.append({"host": active_host.id, "role": "primary", "outcome": "ok"})
    return {
        "order": [other_host.id, active_host.id],
        "identities": identities,
        "journals": journals,
        "router": final_holder,
        "shadowing": final_shadow,
        "lease": final_doc.get("lease"),
        "steps": steps,
    }


def roll_load_balancer(
    deployment: stage_run.Deployment,
    record: Mapping[str, Any],
    remote_dir: str,
    roll_dir: Path,
    attempt_id: str,
    pulled_by_host: Mapping[str, Mapping[str, Any]],
    ssh: SSH,
    *,
    announce: Callable[[str], None],
) -> dict[str, Any]:
    """Upgrade the SSH HAProxy container to the new release's image and check `/ready`."""
    run_id = str(record["run_id"])
    routers = ssh_inputs.pair(deployment.env)
    host = deployment.owner("load-balancer")
    work_rel = f"runs/deploy/{run_id}/roll/attempt-{attempt_id}/load-balancer"
    local_dir = roll_dir / "load-balancer"
    local_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    config = balancer.render(
        balancer.shipped(),
        routers.balancer_bind,
        (
            urlsplit(deployment.router_url(deployment.primary())).netloc,
            urlsplit(routers.standby_url).netloc,
        ),
        routers.balancer_tls_bind,
    )
    write_private(local_dir / "haproxy.cfg", config.encode())
    image_id = str(pulled_by_host[host.id]["images"]["haproxy"])
    image_q = shlex.quote(image_id)
    name = f"narwhal-{run_id}-load-balancer"
    mount = f'"$PWD"/{shlex.quote(work_rel)}/haproxy.cfg:{balancer.CONTAINER_CONFIG}:ro'
    options = f'--pull never --user "$(id -u):$(id -g)" --network host -v {mount}'
    trusted = f"{work_rel}/{ssh_frontends.TRUSTED_CERTIFICATES}"
    announce(f"roll: upgrading HAProxy on {host.id}")
    try:
        ssh.run(
            host,
            "load-balancer",
            "create load-balancer roll directory",
            f"cd {shlex.quote(remote_dir)} && mkdir -p {shlex.quote(work_rel)}",
        )
        remote.upload(
            ssh,
            host,
            "load-balancer",
            local_dir / "haproxy.cfg",
            f"{remote_dir}/{work_rel}/haproxy.cfg",
        )
        if routers.balancer_tls_bind:
            cert_q = shlex.quote(routers.balancer_tls_certificate)
            options += f" -v {cert_q}:{balancer.CONTAINER_CERTIFICATE}:ro"
            ssh.run(
                host,
                "load-balancer",
                "read the TLS certificate",
                f"cd {shlex.quote(remote_dir)} && "
                f"(umask 077 && awk {shlex.quote(ssh_frontends.CERTIFICATE_BLOCKS)} {cert_q} "
                f"> {shlex.quote(trusted)})",
            )
        label = f"--label {supervision.RUN_LABEL}={run_id}"
        container = _container_for_host(deployment, pulled_by_host, remote_dir, host)
        command = (
            stage_run.or_fail(
                f"docker run --rm {options} {image_q} haproxy -c -f {balancer.CONTAINER_CONFIG}",
                "HAProxy refused its rendered configuration, or Docker could not run it",
            )
            + f" && {{ docker rm --force {name} > /dev/null 2>&1 || true; }} && "
            + stage_run.or_fail(
                f"docker run --detach --name {name} {label} --restart on-failure {options} "
                f"{image_q} > /dev/null",
                "Docker could not start the HAProxy container",
            )
            + " && "
            + stage_run.or_fail(
                f"docker inspect --format '{{{{.Id}}}} {{{{.State.StartedAt}}}}' {name}",
                "Docker could not read the HAProxy container",
            )
        )
        output = remote.run(
            ssh,
            remote.Step(
                host,
                "load-balancer",
                "upgrade HAProxy",
                remote_dir,
                "load-balancer",
                command,
                None,
                None,
                f"docker logs --tail 200 {name} > {shlex.quote(work_rel)}/haproxy.log 2>&1 || true",
                container,
            ),
            local_dir,
        )
        cid, started = output.splitlines()[-1].split()
        shell = remote.ImageShell(ssh, lambda _h: container)
        deployment.supervised.wait(
            shell,
            host,
            "load-balancer",
            routers.balancer_url + "/ready",
            stage_run.READY_SECONDS,
            remote_dir,
        )
        if routers.balancer_tls_bind:
            shell.run(
                host,
                "load-balancer",
                f"wait for {routers.balancer_tls_url}/ready over TLS",
                stage_run.host_http(
                    remote_dir,
                    "wait",
                    routers.balancer_tls_url + "/ready",
                    str(ssh_frontends.TLS_SECONDS),
                    "--ca",
                    trusted,
                    *(
                        ("--connect", routers.balancer_tls_connect)
                        if routers.balancer_tls_connect
                        else ()
                    ),
                ),
            )
    except _SSH_ERRORS as error:
        raise RollGateError(f"HAProxy upgrade failed: {error}") from None
    return {"host": host.id, "container_id": cid, "started_at": started}


def _recompute_stage_digests(
    run: Run,
    spec: Stage,
    instance: str,
    previous_digests: Mapping[str, str],
    current_inputs: Mapping[str, Input],
) -> dict[str, str]:
    updated: dict[str, str] = {}
    for fact, rerun in run.graph.reruns_of(spec.name):
        if fact.kind == INPUT:
            if fact.name in current_inputs:
                updated[fact.name] = run.keyed_digest(
                    current_inputs[fact.name].digest_for(spec.scope, instance)
                )
            elif fact.name in previous_digests:
                updated[fact.name] = previous_digests[fact.name]
            continue
        try:
            sources = run.freshness._sources(fact, rerun, spec, instance)
        except (ValueError, KeyError, OSError):
            continue
        for source in sources:
            fact_key = key(fact.name, source)
            if fact_key not in run.values:
                if fact_key in previous_digests:
                    updated[fact_key] = previous_digests[fact_key]
                continue
            updated[fact_key] = canonical_digest(
                run.freshness._fact_value(fact, run.values[fact_key], spec, instance)
            )
    return updated


def adopt_release_rollout(
    deployment: stage_run.Deployment,
    env: Mapping[str, str],
    *,
    pulled_by_host: Mapping[str, Mapping[str, Any]],
    sidecar_identities: Mapping[str, Mapping[str, Any]],
    witness_identity: Mapping[str, Any] | None,
    witness_evidence: Mapping[str, Any] | None,
    router_result: Mapping[str, Any],
    lb_identity: Mapping[str, Any] | None,
    roll_dir: Path,
) -> None:
    """Record upgraded release images, sidecars, routers, and HAProxy in `run.json`."""
    directory = deployment.directory
    current_inputs = ssh_inputs.inputs(env)
    # First fold any promoted engine-image rollout from the same command into run.json.
    roll_adopt.adopt_promoted_rollout(
        deployment, current_inputs, live_check=False, unlink_marker=True
    )
    record = run_record.read(directory)
    salt = run_record.salt(directory)
    stages = record.get("stages") or {}
    now = time.time()

    for input_name in ("release", "router", "container_mounts"):
        if input_name in current_inputs:
            item = current_inputs[input_name]
            record.setdefault("inputs", {})[input_name] = {
                "digest": run_record.keyed(salt, item.digest),
                "source": item.source,
            }

    observed_live: set[tuple[str, str]] = set()
    for host_id, info in pulled_by_host.items():
        skey = key("images", host_id)
        if skey not in stages:
            continue
        attempt, rel, target = roll_adopt._next_attempt_dir(directory, stages[skey])
        replace_private(
            target / images.EVIDENCE,
            (Path(info["directory"]) / images.EVIDENCE).read_bytes(),
        )
        roll_adopt._advance_entry(
            stages[skey],
            attempt,
            rel,
            products={"host_images": {"host": host_id, "images": dict(info["images"])}},
            now=now,
        )
        observed_live.add((skey, "host_images"))

    for role, ident in sidecar_identities.items():
        skey = key("sidecar-start", role)
        if skey in stages:
            attempt, rel, _ = roll_adopt._next_attempt_dir(directory, stages[skey])
            roll_adopt._advance_entry(
                stages[skey],
                attempt,
                rel,
                products={"sidecar_identity": dict(ident)},
                processes=[{"name": f"sidecar-{node_number(role)}", **dict(ident)}],
                now=now,
            )
            observed_live.add((skey, "sidecar_identity"))
        vkey = key("sidecar-verify", role)
        if vkey in stages:
            attempt, rel, target = roll_adopt._next_attempt_dir(directory, stages[vkey])
            verify_src = roll_dir / "sidecar-verify" / role
            if verify_src.is_dir():
                roll_adopt._copy_tree_private(verify_src, target)
            roll_adopt._advance_entry(stages[vkey], attempt, rel, now=now)

    if witness_identity is not None and "witness-start" in stages:
        attempt, rel, target = roll_adopt._next_attempt_dir(directory, stages["witness-start"])
        if witness_evidence is not None:
            stage_run.write_json(target / "witness.json", dict(witness_evidence))
        roll_adopt._advance_entry(
            stages["witness-start"],
            attempt,
            rel,
            products={"witness_identity": dict(witness_identity)},
            processes=[{"name": "witness", **dict(witness_identity)}],
            now=now,
        )
        observed_live.add(("witness-start", "witness_identity"))

    limits_dir = deployment.recorded("fleet-limits")
    fleet_sha = file_digest(limits_dir / "fleet.json")
    engine_ids = {
        role: stages[key("engine-start", role)]["products"]["engine_identity"]
        for role in deployment.engines()
        if key("engine-start", role) in stages
        and "engine_identity" in (stages[key("engine-start", role)].get("products") or {})
    }
    for host_id, ident in (router_result.get("identities") or {}).items():
        skey = key("router-start", host_id)
        if skey not in stages:
            continue
        prev_dir = directory / str(stages[skey]["directory"])
        prev_doc = (
            stage_run.read_json(prev_dir / "router.json")
            if (prev_dir / "router.json").is_file()
            else {}
        )
        attempt, rel, target = roll_adopt._next_attempt_dir(directory, stages[skey])
        updated_doc = {
            **prev_doc,
            "fleet_sha256": fleet_sha,
            "engines": engine_ids,
            "mounts": remote.mount_layout(),
            "journal": (router_result.get("journals") or {}).get(
                host_id, prev_doc.get("journal", "")
            ),
        }
        stage_run.write_json(target / "router.json", updated_doc)
        roll_adopt._advance_entry(
            stages[skey],
            attempt,
            rel,
            products={"router_identity": dict(ident)},
            processes=[{"name": "router", **dict(ident)}],
            now=now,
        )
        observed_live.add((skey, "router_identity"))

    if lb_identity is not None and "load-balancer" in stages:
        attempt, rel, target = roll_adopt._next_attempt_dir(directory, stages["load-balancer"])
        lb_cfg = roll_dir / "load-balancer" / "haproxy.cfg"
        if lb_cfg.is_file():
            replace_private(target / "haproxy.cfg", lb_cfg.read_bytes())
        roll_adopt._advance_entry(
            stages["load-balancer"],
            attempt,
            rel,
            products={"load_balancer_identity": dict(lb_identity)},
            processes=[{"name": "load-balancer", **dict(lb_identity)}],
            now=now,
        )
        observed_live.add(("load-balancer", "load_balancer_identity"))

    runner = deployment.runner()
    order = DEPLOY_GRAPH.order()
    dry_run = Run(runner, current_inputs, None, order, dry=True)
    dry_run.record = record
    dry_run._key(record, salt)
    for stage_name in order:
        spec = DEPLOY_GRAPH.stages[stage_name]
        try:
            instances = list(dry_run.instances_of(spec))
        except (ValueError, KeyError, OSError):
            continue
        for instance in instances:
            skey = key(stage_name, instance)
            entry = stages.get(skey)
            if not isinstance(entry, dict) or entry.get("status") != PASSED:
                continue
            for fact in spec.produces:
                if fact in (entry.get("products") or {}):
                    dry_run.values[key(fact, instance)] = entry["products"][fact]
            entry["definition"] = DEPLOY_GRAPH.definition(spec.name)
            if stage_name == "access":
                continue
            stage_dir = directory / str(entry["directory"])
            if stage_dir.is_dir():
                live = {
                    (directory / rel_live).resolve()
                    for rel_live in (entry.get("live_outputs") or ())
                    if isinstance(rel_live, str)
                }
                entry["outputs"] = dry_run.outputs(stage_dir, live)
            entry["input_digests"] = _recompute_stage_digests(
                dry_run, spec, instance, entry.get("input_digests") or {}, current_inputs
            )
            previous_obs = dict(entry.get("observed_at") or {})
            entry["observed_at"] = {
                fact: now if (skey, fact) in observed_live else previous_obs[fact]
                for fact in spec.produces
                if DEPLOY_GRAPH.facts[fact].kind == LIVE
                and ((skey, fact) in observed_live or fact in previous_obs)
            }
    record["narwhal_version"] = __version__
    record["revision"] = runner.revision
    record["graph_sha256"] = DEPLOY_GRAPH.digest()
    record["updated_at"] = now
    run_record.write(directory, record)
