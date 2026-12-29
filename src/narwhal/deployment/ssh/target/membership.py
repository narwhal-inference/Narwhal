"""Incremental SSH fleet membership adoption across profile, calibrate, and router-start."""

from __future__ import annotations

import copy
import json
import math
import re
import shlex
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from narwhal.files import digest as file_digest
from narwhal.files import replace_private, write_private

from ....fleet import record as fleet_record
from ....profiling.model import evidence_matches
from ....profiling.store import METHOD_VERSION, ProfileStore, measured_evidence
from ... import remote
from ...launch_engine.backend import launcher, transfer_measurement
from ...launch_engine.evidence import CheckFailed
from ...pipeline import run_record, supervision, target_stages
from ...pipeline.deploy_graph import DEPLOY_GRAPH, ENGINE, ROUTER
from ...pipeline.run_record import PASSED
from ...pipeline.run_record import key as run_key
from ...pipeline.runner.context import StageContext
from ...pipeline.runner.contract import Decision, Input, Outcome
from ...spec import router_settings
from ...spec.hosts import Host
from ...spec.inputs import Settings, node_number, settings
from ..inputs import pair, paired
from . import deployment as ssh_target

if TYPE_CHECKING:
    from .deployment import Deployment

DEFAULT_DRAIN_DEADLINE_S = 300
FLEET_ACTION_TIMEOUT_S = 330.0
READMIT_TIMEOUT_S = 120
_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_ROUTER_RESTART_INPUTS = (
    "slo",
    "router",
    "router_hosts",
    "container_mounts",
    "release",
    "deadline_margin",
)
_STRIPPED_FLEET_PATHS = (
    ("profiles", "path"),
    ("engine", "first_token_calibration_path"),
    ("recovery", "state_path"),
)
_LIVE_PREFLIGHT_SCRIPT = """
import asyncio
import hashlib
import json
import sys
from pathlib import Path

from narwhal.config import FleetConfig
from narwhal.diagnostics.check.profiles import gate_slo
from narwhal.diagnostics.check.report import Report
from narwhal.profiling.membership import check_engine_set

fleet_path = Path(sys.argv[1])
out_path = Path(sys.argv[2])
cfg = FleetConfig.load(fleet_path)
evidence = asyncio.run(check_engine_set(cfg, cfg.engines))
report = Report()
for problem in evidence.problems:
    report.fail(problem)
if evidence.profiles is not None and not report.failed:
    gate_slo(cfg, evidence.profiles, report, evidence.calibration)
if report.failed:
    for problem in report.failed:
        print(f"FAIL: {problem}", file=sys.stderr)
    raise SystemExit(1)
out_path.parent.mkdir(parents=True, exist_ok=True)
document = {
    "mode": "adopted_membership",
    "fleet_sha256": hashlib.sha256(fleet_path.read_bytes()).hexdigest(),
    "engines": [spec.iid for spec in cfg.engines],
    "calibration_status": evidence.calibration.status,
}
out_path.write_text(json.dumps(document, indent=2) + "\\n")
""".strip()
_COPIED_WARMUP_SCRIPT = """
import asyncio
import sys
from pathlib import Path

import httpx

from narwhal.backends import load as load_backend
from narwhal.config import FleetConfig
from narwhal.engines.attestation import attested_launches
from narwhal.engines.engine_key import EngineKey
from narwhal.engines.role_switch import current_roles, restore_roles
from narwhal.profiling.probe.engine import (
    completion_body,
    engine_context_limit,
    make_prompt,
)
from narwhal.types import Role


async def _warm() -> None:
    cfg = FleetConfig.load(Path(sys.argv[1]))
    requests = max(int(sys.argv[2]), 2)
    input_target = max(int(sys.argv[3]), 1)
    wanted = set(sys.argv[4:])
    targets = [spec for spec in cfg.engines if spec.iid in wanted]
    if not targets:
        return
    backend = load_backend(cfg.backend)
    dialect = backend.dialect
    switcher = backend.role_switcher(cfg.connector)
    kv = backend.connector(cfg.connector)
    if kv.concurrent and dialect.peerless_fields() is None:
        return
    key = EngineKey(cfg)
    launches = await attested_launches(targets, timeout_s=cfg.health_timeout_s)
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(300.0, connect=10.0),
        headers=key.headers,
        event_hooks=key.hooks(),
    ) as client:
        url_launches = {spec.url: launches.get(spec.iid) for spec in targets}
        saved = (
            await current_roles(switcher, client, url_launches)
            if switcher.engine_held
            else {}
        )
        try:
            for spec in targets:
                limit = await engine_context_limit(
                    client,
                    spec.url,
                    cfg.model,
                    dialect,
                    timeout_s=30.0,
                    launch=launches.get(spec.iid),
                )
                phases = (
                    ((Role.PREFILL, 1), (Role.DECODE, 32))
                    if switcher.engine_held
                    else ((spec.role, 32),)
                )
                for role, out_tokens in phases:
                    if switcher.engine_held:
                        await switcher.switch(
                            client, spec.url, role, launches.get(spec.iid)
                        )
                    target_in = max(1, min(input_target, limit - out_tokens - 1))
                    prompt, _ = await make_prompt(
                        client,
                        spec.url,
                        cfg.model,
                        target_in,
                        dialect,
                        timeout_s=30.0,
                        prefix="narwhal warm-up ",
                        max_input_tokens=target_in if dialect.tokenize_path is not None else None,
                    )
                    for _ in range(requests):
                        extras = dialect.cold_probe_extras()
                        if kv.concurrent:
                            extras.update(dialect.peerless_fields() or {})
                        resp = await client.post(
                            f"{spec.url}/v1/completions",
                            json=completion_body(cfg.model, prompt, out_tokens, dialect, extras),
                        )
                        if resp.status_code != 200:
                            raise RuntimeError(
                                f"warm-up failed on {spec.iid} ({resp.status_code}): "
                                f"{resp.text[:200]}"
                            )
        finally:
            if saved:
                await restore_roles(switcher, client, saved)


asyncio.run(_warm())
""".strip()


def _iid_sort_key(iid: str) -> tuple[int, int | str]:
    suffix = iid.removeprefix("n")
    if iid.startswith("n") and suffix.isdecimal():
        return (0, int(suffix))
    return (1, iid)


def _role_iid(role: str) -> str:
    return f"n{node_number(role)}"


def resolve_urls(entry: Mapping[str, Any], env: Mapping[str, str]) -> dict[str, Any]:
    """Return a copy of `entry` with `${VAR}` URL references expanded from `env`."""
    resolved = dict(entry)
    for field in ("url", "attestation_url"):
        raw = resolved.get(field)
        if not isinstance(raw, str) or not raw:
            continue
        resolved[field] = _REFERENCE.sub(lambda match: env.get(match[1], match[0]), raw)
    return resolved


def resolved_url_map(fleet: Mapping[str, Any], env: Mapping[str, str]) -> dict[str, dict[str, str]]:
    """Expand `url` and `attestation_url` for every engine in `fleet`."""
    found: dict[str, dict[str, str]] = {}
    for raw in fleet.get("engines", []):
        if not isinstance(raw, Mapping) or "iid" not in raw:
            continue
        entry = resolve_urls(raw, env)
        found[str(entry["iid"])] = {
            "url": str(entry.get("url", "")),
            "attestation_url": str(entry.get("attestation_url", "")),
        }
    return found


def _drop_path(document: dict[str, Any], path: tuple[str, ...]) -> None:
    cursor: Any = document
    for part in path[:-1]:
        cursor = cursor.get(part) if isinstance(cursor, dict) else None
    if isinstance(cursor, dict):
        cursor.pop(path[-1], None)


def _comparable_fleet(
    fleet: Mapping[str, Any],
    *,
    strip_timeout: bool,
    strip_derived_slo: bool = False,
) -> dict[str, Any]:
    cleaned: dict[str, Any] = copy.deepcopy(dict(fleet))
    cleaned.pop("engines", None)
    for path in _STRIPPED_FLEET_PATHS:
        _drop_path(cleaned, path)
    if strip_timeout:
        _drop_path(cleaned, ("engine", "first_token_timeout_s"))
    if strip_derived_slo:
        cleaned.pop("slo", None)
    for section in ("profiles", "engine", "recovery"):
        if cleaned.get(section) == {}:
            cleaned.pop(section, None)
    return cleaned


def _can_produce(entry: Mapping[str, Any]) -> bool:
    return not (bool(entry.get("pin")) and entry.get("role") == "decode")


def _can_consume(entry: Mapping[str, Any]) -> bool:
    return not (bool(entry.get("pin")) and entry.get("role") == "prefill")


def can_adopt_fleet_change(
    before_fleet: Mapping[str, Any],
    new_fleet: Mapping[str, Any],
    *,
    margin_unchanged: bool = True,
    slo_unchanged: bool = True,
    fits_active_slo: bool = True,
    new_candidate: float | None = None,
    before_urls: Mapping[str, Mapping[str, str]] | None = None,
    new_urls: Mapping[str, Mapping[str, str]] | None = None,
) -> bool:
    """Return True when a running router can adopt `new_fleet` from `before_fleet` live."""
    if not slo_unchanged or not fits_active_slo:
        return False
    for doc in (before_fleet, new_fleet):
        recovery = doc.get("recovery")
        if isinstance(recovery, Mapping) and recovery.get("engine_restart_policy") == "whole_wave":
            return False
    before_by_id = {
        str(entry["iid"]): entry
        for entry in before_fleet.get("engines", [])
        if isinstance(entry, Mapping) and "iid" in entry
    }
    new_by_id = {
        str(entry["iid"]): entry
        for entry in new_fleet.get("engines", [])
        if isinstance(entry, Mapping) and "iid" in entry
    }
    if any(
        entry.get("shared_device") is not None
        for entry in (*before_by_id.values(), *new_by_id.values())
    ):
        return False
    kept = sorted(set(before_by_id) & set(new_by_id), key=_iid_sort_key)
    added = sorted(set(new_by_id) - set(before_by_id), key=_iid_sort_key)
    if len(kept) < 2 or len(new_by_id) < 2:
        return False
    for iid in kept:
        earlier, current = before_by_id[iid], new_by_id[iid]
        if bool(earlier.get("pin")) != bool(current.get("pin")):
            return False
        if earlier.get("pin") and earlier.get("role") != current.get("role"):
            return False
        if before_urls is not None and new_urls is not None:
            if before_urls.get(iid) != new_urls.get(iid):
                return False
        elif earlier.get("url") != current.get("url") or earlier.get(
            "attestation_url"
        ) != current.get("attestation_url"):
            return False
    if added and any(bool(new_by_id[iid].get("pin")) for iid in kept):
        if (
            any(_can_consume(new_by_id[iid]) for iid in added)
            and sum(1 for iid in kept if _can_produce(new_by_id[iid])) < 2
        ):
            return False
        if (
            any(_can_produce(new_by_id[iid]) for iid in added)
            and sum(1 for iid in kept if _can_consume(new_by_id[iid])) < 2
        ):
            return False
    before_timeout = (before_fleet.get("engine") or {}).get("first_token_timeout_s")
    strip_timeout = bool(
        margin_unchanged
        and isinstance(before_timeout, (int, float))
        and (
            new_candidate is None
            or (math.isfinite(new_candidate) and float(before_timeout) > float(new_candidate))
        )
    )
    before_slo = before_fleet.get("slo")
    new_slo = new_fleet.get("slo")
    strip_derived_slo = bool(
        strip_timeout
        and isinstance(before_slo, Mapping)
        and isinstance(new_slo, Mapping)
        and before_slo.get("origin") == "derived"
        and new_slo.get("origin") == "derived"
        and before_slo.get("router_overhead_s") == new_slo.get("router_overhead_s")
    )
    return _comparable_fleet(
        before_fleet,
        strip_timeout=strip_timeout,
        strip_derived_slo=strip_derived_slo,
    ) == _comparable_fleet(
        new_fleet,
        strip_timeout=strip_timeout,
        strip_derived_slo=strip_derived_slo,
    )


def find_limits_dir_for_sha(run_directory: Path, fleet_sha256: str) -> Path | None:
    """Find the latest `fleet-limits` attempt directory matching `fleet_sha256`."""
    limits_root = run_directory / "stages" / "fleet-limits"
    if not limits_root.is_dir():
        return None
    attempts = sorted(
        (
            (int(path.name.removeprefix("attempt-")), path)
            for path in limits_root.glob("attempt-*")
            if path.name.removeprefix("attempt-").isdecimal()
        ),
        reverse=True,
    )
    for _, directory in attempts:
        candidate = directory / "fleet.json"
        if candidate.is_file() and file_digest(candidate) == fleet_sha256:
            return directory
    return None


def active_limits_dir(run_directory: Path, before: Mapping[str, Any]) -> Path | None:
    """Return the local `fleet-limits` attempt directory mounted by the running router."""
    rel = before.get("active_limits_rel")
    if isinstance(rel, str) and rel:
        directory = run_directory / rel
        if (directory / "fleet.json").is_file():
            return directory
    sha = before.get("fleet_sha256")
    if isinstance(sha, str) and sha:
        return find_limits_dir_for_sha(run_directory, sha)
    return None


def adopted_limits_dir(run_directory: Path, before: Mapping[str, Any]) -> Path | None:
    """Return the local `fleet-limits` attempt directory for the router's adopted fleet."""
    rel = before.get("adopted_limits_rel")
    if isinstance(rel, str) and rel:
        directory = run_directory / rel
        if (directory / "fleet.json").is_file():
            return directory
    sha = before.get("fleet_sha256")
    if isinstance(sha, str) and sha:
        found = find_limits_dir_for_sha(run_directory, sha)
        if found is not None:
            return found
    return active_limits_dir(run_directory, before)


def active_router_fleet(active_dir: Path, adopted_dir: Path) -> dict[str, Any]:
    """Build the effective fleet document active on a router across sequential adoptions."""
    merged = copy.deepcopy(ssh_target.read_json(active_dir / "fleet.json"))
    adopted = ssh_target.read_json(adopted_dir / "fleet.json")
    if isinstance(adopted, Mapping) and "engines" in adopted:
        merged["engines"] = copy.deepcopy(adopted["engines"])
    return merged


def usable_router_previous(
    deployment: Deployment,
    host_id: str,
    previous: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Return the latest passed `router-start` record with usable router state, or None."""
    if isinstance(previous, Mapping) and previous.get("status") == PASSED:
        return dict(previous)
    run_dir = getattr(deployment, "directory", None)
    if not isinstance(run_dir, Path):
        return None
    entry = previous
    if entry is None:
        record_path = run_dir / run_record.RECORD
        if not record_path.is_file():
            return None
        entry = run_record.read(run_dir)["stages"].get(run_key("router-start", host_id))
    if not isinstance(entry, Mapping):
        return None
    recorded = (entry.get("products") or {}).get("router_identity")
    if recorded is None:
        recorded = next(
            (
                proc
                for proc in entry.get("processes", ())
                if isinstance(proc, Mapping)
                and proc.get("name") == "router"
                and "container_id" in proc
            ),
            None,
        )
    if recorded is None:
        return None
    products = {**(entry.get("products") or {}), "router_identity": recorded}
    if entry.get("status") == PASSED and entry.get("directory"):
        direct = run_dir / str(entry["directory"])
        if (direct / "router.json").is_file():
            return {**entry, "products": products}
    stage_root = run_dir / "stages" / "router-start" / host_id
    if not stage_root.is_dir():
        return None
    attempts = sorted(
        (
            (int(path.name.removeprefix("attempt-")), path)
            for path in stage_root.glob("attempt-*")
            if path.name.removeprefix("attempt-").isdecimal()
        ),
        reverse=True,
    )
    for _, directory in attempts:
        if (directory / "router.json").is_file() and (directory / "overhead.json").is_file():
            return {
                **entry,
                "status": PASSED,
                "directory": str(directory.relative_to(run_dir)),
                "products": products,
            }
    return None


def router_urls(deployment: Deployment) -> tuple[str, ...]:
    """Return the deployment's router base URLs, with the primary router first."""
    primary_url = deployment.router_url(deployment.primary())
    if not paired(deployment.env):
        return (primary_url,)
    return (primary_url, pair(deployment.env).standby_url)


def find_controlling_router(
    deployment: Deployment,
    context: StageContext,
    *,
    host: Host | None = None,
    urls: Sequence[str] | None = None,
) -> str | None:
    """Return the base URL of the router holding fleet control, or None."""
    env, remote_dir, _ = deployment.package_of(context)
    probe_host = host or deployment.host(deployment.primary())
    shell = deployment.image_ssh(context, env)
    for candidate in urls or router_urls(deployment):
        answered = shell.run(
            probe_host,
            context.stage,
            "ask whether the router controls the fleet",
            ssh_target.host_http(remote_dir, "controls", candidate),
        )
        if answered == "true":
            return candidate
    return None


def _run_fleet_http(
    deployment: Deployment,
    context: StageContext,
    host: Host,
    request: Mapping[str, Any],
    bases: Sequence[str],
) -> dict[str, Any]:
    env, remote_dir, _ = deployment.package_of(context)
    role = deployment.router_role(host.id)
    payload = json.dumps(dict(request), sort_keys=True)
    script = ssh_target.host_http(
        remote_dir,
        "fleet",
        "--request",
        payload,
        *bases,
        role=role,
    )
    output = deployment.image_ssh(context, env).run(
        host,
        context.stage,
        f"run fleet {request['verb']} at the router",
        script,
    )
    files = remote.files(output)
    raw = files.get("result.json")
    if raw is None:
        raise CheckFailed(f"router fleet {request['verb']} did not return result.json")
    parsed = json.loads(raw.decode())
    if not isinstance(parsed, dict):
        raise CheckFailed(f"router fleet {request['verb']} returned an invalid document")
    return parsed


def flatten_samples_sidecar(profiles_path: Path, extra_dirs: Sequence[Path] = ()) -> None:
    """Rewrite a merged `.samples.json` sidecar into a self-contained `engines` map."""
    samples_path = profiles_path.with_suffix(".samples.json")
    if not profiles_path.is_file() or not samples_path.is_file():
        return
    raw = ssh_target.read_json(samples_path)
    if not isinstance(raw, dict) or isinstance(raw.get("engines"), dict):
        return
    sources = raw.get("sources")
    if not isinstance(sources, list):
        return
    store = ProfileStore(profiles_path)
    collected: dict[str, list[dict[str, Any]]] = {}
    search_roots = [samples_path.parent, *extra_dirs]
    for source in sources:
        if not isinstance(source, Mapping) or not isinstance(source.get("samples"), str):
            continue
        rel = Path(str(source["samples"]))
        candidates = [
            candidate
            for root in search_roots
            for candidate in ((root / rel), (root / rel.name), rel)
            if candidate.is_file()
        ]
        chosen = next(
            (
                cand
                for cand in candidates
                if not source.get("samples_sha256")
                or file_digest(cand) == source.get("samples_sha256")
            ),
            candidates[0] if candidates else None,
        )
        if chosen is None:
            continue
        evidence, problems = measured_evidence(chosen)
        if problems:
            continue
        for iid, items in evidence.items():
            collected.setdefault(iid, []).extend(items)
    engines_out: dict[str, Any] = {}
    for row in store.all_profiles():
        matched = next(
            (
                item
                for item in collected.get(row.iid, [])
                if evidence_matches(item.get("profile"), row)
            ),
            None,
        )
        if matched is None:
            return
        engines_out[row.iid] = matched
    replace_private(
        samples_path,
        json.dumps(
            {"method_version": raw.get("method_version", METHOD_VERSION), "engines": engines_out},
            indent=2,
        )
        + "\n",
    )


def _uses_whole_wave(deployment: Deployment) -> bool:
    if (
        router_settings.read(deployment.env).get("recovery", {}).get("engine_restart_policy")
        == "whole_wave"
    ):
        return True
    before = _recorded_router_before(deployment, deployment.primary())
    if before is None:
        return False
    active_dir = active_limits_dir(deployment.directory, before)
    if active_dir is None:
        return False
    before_fleet = ssh_target.read_json(active_dir / "fleet.json")
    recovery = before_fleet.get("recovery") if isinstance(before_fleet, Mapping) else None
    return isinstance(recovery, Mapping) and recovery.get("engine_restart_policy") == "whole_wave"


def _donor_copy_chain(work: str, donors: Sequence[str], iid: str) -> str:
    added_out = f"{work}/added-{iid}.json"
    added_samples = f"{work}/added-{iid}.samples.json"
    clean_cmd = f"rm -f -- {shlex.quote(added_out)} {shlex.quote(added_samples)}"
    steps = [
        shlex.join(
            [
                "narwhal-profile",
                "--fleet",
                f"{work}/copy-fleet.json",
                "--copy-from",
                donor,
                "--only",
                iid,
                "--out",
                added_out,
            ]
        )
        for donor in donors
    ]
    chained = steps[0]
    for step in steps[1:]:
        chained = f"{chained} || {{ {clean_cmd} && {step}; }}"
    return chained


def _paired_fleet_with_peer(
    fleet: Mapping[str, Any], target_iid: str, peer_iid: str
) -> dict[str, Any]:
    reordered = copy.deepcopy(dict(fleet))
    engines = [dict(e) for e in fleet.get("engines", []) if isinstance(e, Mapping)]
    target_entry = next(e for e in engines if str(e.get("iid")) == target_iid)
    peer_entry = next(e for e in engines if str(e.get("iid")) == peer_iid)
    others = [e for e in engines if str(e.get("iid")) not in {target_iid, peer_iid}]
    reordered["engines"] = [*others, target_entry, peer_entry]
    return reordered


def profile_incremental(deployment: Deployment, context: StageContext) -> bool:
    """Profile added or changed engines while reusing saved profiles when eligible."""
    previous = context.previous
    if previous is None or previous.get("status") != PASSED:
        return False
    prev_digests = previous.get("input_digests") or {}
    if any(
        prev_digests.get(name) != context.input_digest(name)
        for name in ("profiling", "profile_method")
    ):
        return False
    prev_host = deployment.directory / str(previous["directory"]) / "host"
    prev_profiles = prev_host / "profiles.json"
    prev_samples = prev_host / "profiles.samples.json"
    if not prev_profiles.is_file() or not prev_samples.is_file():
        return False
    try:
        prev_store = ProfileStore(prev_profiles)
    except (OSError, ValueError):
        return False
    evidence, problems = measured_evidence(prev_samples)
    if problems:
        return False
    if any(row.nominal or row.colocated_group is not None for row in prev_store.all_profiles()):
        return False

    current_bindings = {
        _role_iid(role): str(context.product("binding", role)) for role in deployment.engines()
    }
    reusable: list[str] = []
    missing: list[str] = []
    for iid in sorted(current_bindings, key=_iid_sort_key):
        rows = prev_store.profiles_for_engine(iid)
        if (
            len(rows) == 1
            and rows[0].generation_digest == current_bindings[iid]
            and any(evidence_matches(ev.get("profile"), rows[0]) for ev in evidence.get(iid, []))
        ):
            reusable.append(iid)
        else:
            missing.append(iid)
    if not reusable:
        return False

    values = settings(deployment.env)
    work = deployment.remote(context)
    finalized = context.outputs("finalize-fleet", deployment.primary()) / "host" / "fleet.json"
    fleet = target_stages.profile_fleet(finalized, work, deployment.env)
    draft = context.directory / "fleet.json"
    ssh_target.write_json(draft, fleet)

    base_profiles = context.directory / "base-profiles.json"
    base_samples = context.directory / "base-profiles.samples.json"
    base_store = ProfileStore(base_profiles, load=False)
    base_engines_ev: dict[str, Any] = {}
    for iid in reusable:
        row = prev_store.profiles_for_engine(iid)[0]
        base_store.put(row)
        base_engines_ev[iid] = next(
            ev for ev in evidence[iid] if evidence_matches(ev.get("profile"), row)
        )
    ssh_target.write_json(
        base_samples,
        {"method_version": METHOD_VERSION, "engines": base_engines_ev},
    )

    uploads: dict[str, Path] = {
        "fleet.json": draft,
        "base-profiles.json": base_profiles,
        "base-profiles.samples.json": base_samples,
    }
    commands: list[str] = []
    merge_inputs = [f"{work}/base-profiles.json"]

    if not missing:
        merge_args = [
            "narwhal-profile",
            "--fleet",
            f"{work}/fleet.json",
            "--merge",
            f"{work}/base-profiles.json",
            "--out",
            f"{work}/profiles.json",
        ]
        deployment.routers.router_step(
            context,
            "merge saved profiles for remaining engines",
            shlex.join(merge_args),
            uploads,
            deployment.primary(),
        )
        flatten_samples_sidecar(
            context.directory / "host" / "profiles.json",
            (context.directory, context.directory / "host"),
        )
        return True

    copy_fleet = copy.deepcopy(fleet)
    copy_fleet["profiles"]["path"] = f"{work}/base-profiles.json"
    copy_draft = context.directory / "copy-fleet.json"
    ssh_target.write_json(copy_draft, copy_fleet)
    uploads["copy-fleet.json"] = copy_draft

    env, _, _ = deployment.package_of(context)
    backend_name = env.get("NARWHAL_ENGINE_BACKEND")
    paired_sweep = transfer_measurement(launcher(backend_name)) is not None
    controlling = find_controlling_router(deployment, context)
    warm_requests = max(values.warmup_requests, 2)
    warm_tokens = min(int(x) for x in values.input_tokens.split(",") if x.strip())

    def warm_cmd(iids: Sequence[str]) -> str:
        return shlex.join(
            [
                "python",
                "-c",
                _COPIED_WARMUP_SCRIPT,
                f"{work}/fleet.json",
                str(warm_requests),
                str(warm_tokens),
                *iids,
            ]
        )

    if paired_sweep and controlling is not None:
        copy_cmds: list[str] = []
        for iid in missing:
            added_out = f"{work}/added-{iid}.json"
            added_samples = f"{work}/added-{iid}.samples.json"
            clean_cmd = f"rm -f -- {shlex.quote(added_out)} {shlex.quote(added_samples)}"
            donor_chain = _donor_copy_chain(work, reusable, iid)
            copy_cmds.append(f"{{ {donor_chain} || {clean_cmd}; }}")
            merge_inputs.append(added_out)
        merge_args = ["narwhal-profile", "--fleet", f"{work}/fleet.json"]
        for src in merge_inputs:
            merge_args += ["--merge", src]
        merge_args += ["--out", f"{work}/profiles.json"]
        all_exist = " && ".join(
            f"test -f {shlex.quote(f'{work}/added-{iid}.json')}" for iid in missing
        )
        copy_cmds.append(
            f"if {all_exist}; then {shlex.join(merge_args)} && {warm_cmd(missing)}; fi"
        )
        deployment.routers.router_step(
            context,
            "copy matching saved profiles to added engines",
            " && ".join(copy_cmds),
            uploads,
            deployment.primary(),
        )
        host_dir = context.directory / "host"
        if (host_dir / "profiles.json").is_file():
            flatten_samples_sidecar(
                host_dir / "profiles.json",
                (context.directory, host_dir),
            )
            return True
        if _uses_whole_wave(deployment):
            return False
        primary_host = deployment.host(deployment.primary())
        status_doc = _run_fleet_http(
            deployment,
            context,
            primary_host,
            {"verb": "status", "timeout_s": 30.0},
            (controlling,),
        )
        if status_doc.get("outcome") != "ok":
            return False
        member_rows = {
            str(row["engine"]): row
            for row in (status_doc.get("membership") or {}).get("engines", [])
            if isinstance(row, Mapping) and "engine" in row
        }
        active_members = [
            iid
            for iid, row in member_rows.items()
            if row.get("state") == "active" and iid in reusable
        ]
        if len(active_members) < 2 or any(iid in member_rows for iid in missing):
            return False
        still_missing = [iid for iid in missing if not (host_dir / f"added-{iid}.json").is_file()]
        copied_only = [iid for iid in missing if iid not in still_missing]
        peer_iid = sorted(
            active_members,
            key=lambda iid: (member_rows[iid].get("role") == "prefill", _iid_sort_key(iid)),
        )[0]
        sweep_uploads: dict[str, Path] = {}
        sweep_cmds: list[str] = []
        for iid in still_missing:
            paired_name = f"paired-fleet-{iid}.json"
            paired_local = context.directory / paired_name
            ssh_target.write_json(paired_local, _paired_fleet_with_peer(fleet, iid, peer_iid))
            sweep_uploads[paired_name] = paired_local
            added_out = f"{work}/added-{iid}.json"
            live_args = [
                arg
                for arg in target_stages.profile_args(
                    values,
                    f"{work}/{paired_name}",
                    "runs/deployment/profiling-limits.json",
                    backend_name,
                )
                if arg != "--no-router"
            ]
            live_args += ["--router-url", controlling, "--only", iid, "--out", added_out]
            sweep_cmds.append(shlex.join(live_args))
        sweep_cmds.append(shlex.join(merge_args))
        if copied_only:
            sweep_cmds.append(warm_cmd(copied_only))
        drained = _run_fleet_http(
            deployment,
            context,
            primary_host,
            {
                "verb": "drain",
                "engines": [peer_iid],
                "restart": False,
                "wait": True,
                "deadline_s": DEFAULT_DRAIN_DEADLINE_S,
                "timeout_s": FLEET_ACTION_TIMEOUT_S,
            },
            (controlling,),
        )
        if drained.get("outcome") != "ok":
            raise CheckFailed(
                f"could not drain {peer_iid} for live profiling: "
                f"{drained.get('error') or drained.get('outcome')}"
            )
        try:
            deployment.routers.router_step(
                context,
                f"profile added engines with drained peer {peer_iid}",
                " && ".join(sweep_cmds),
                sweep_uploads,
                deployment.primary(),
            )
        finally:
            readmitted = _run_fleet_http(
                deployment,
                context,
                primary_host,
                {
                    "verb": "readmit",
                    "engines": [peer_iid],
                    "timeout_s": float(READMIT_TIMEOUT_S),
                },
                (controlling,),
            )
            if readmitted.get("outcome") != "ok":
                raise CheckFailed(
                    f"could not readmit {peer_iid} after live profiling: "
                    f"{readmitted.get('error') or readmitted.get('outcome')}"
                )
        flatten_samples_sidecar(
            host_dir / "profiles.json",
            (context.directory, host_dir),
        )
        return True

    for iid in missing:
        added_out = f"{work}/added-{iid}.json"
        added_samples = f"{work}/added-{iid}.samples.json"
        donor_chain = _donor_copy_chain(work, reusable, iid)
        live_args = [
            arg
            for arg in target_stages.profile_args(
                values,
                f"{work}/fleet.json",
                "runs/deployment/profiling-limits.json",
                backend_name,
            )
            if arg != "--no-router"
        ]
        if controlling is not None:
            live_args += ["--router-url", controlling]
        else:
            live_args.append("--no-router")
        live_args += ["--only", iid, "--out", added_out]
        copied_flag = f"{work}/copied-{iid}.flag"
        clean_cmd = (
            f"rm -f -- {shlex.quote(added_out)} {shlex.quote(added_samples)} "
            f"{shlex.quote(copied_flag)}"
        )
        commands.append(
            f"{{ {{ {clean_cmd} && {{ {donor_chain}; }} && : > {shlex.quote(copied_flag)}; }} "
            f"|| {{ {clean_cmd} && {shlex.join(live_args)}; }}; }}"
        )
        merge_inputs.append(added_out)

    merge_args = ["narwhal-profile", "--fleet", f"{work}/fleet.json"]
    for src in merge_inputs:
        merge_args += ["--merge", src]
    merge_args += ["--out", f"{work}/profiles.json"]
    commands.append(shlex.join(merge_args))
    for iid in missing:
        copied_flag = f"{work}/copied-{iid}.flag"
        commands.append(f"if test -f {shlex.quote(copied_flag)}; then {warm_cmd([iid])}; fi")

    deployment.routers.router_step(
        context,
        "profile the added engines and merge saved profiles",
        " && ".join(commands),
        uploads,
        deployment.primary(),
    )
    flatten_samples_sidecar(
        context.directory / "host" / "profiles.json",
        (context.directory, context.directory / "host"),
    )
    return True


def _previous_calibration_base(deployment: Deployment, context: StageContext) -> Path | None:
    previous = context.previous
    if previous is None or previous.get("status") != PASSED:
        return None
    prev_digests = previous.get("input_digests") or {}
    if any(
        prev_digests.get(name) != context.input_digest(name)
        for name in ("calibration", "calibration_method")
    ):
        return None
    candidate = (
        deployment.directory / str(previous["directory"]) / "host" / "first-token-calibration.json"
    )
    return candidate if candidate.is_file() else None


def calibrate_incremental(deployment: Deployment, context: StageContext) -> bool:
    """Calibrate new engine pairs by draining one active peer at a time."""
    base_cal = _previous_calibration_base(deployment, context)
    if base_cal is None:
        return False
    values = settings(deployment.env)
    source = context.outputs("profile") / "host" / "fleet.json"
    work = deployment.remote(context)
    fleet_doc = ssh_target.read_json(source)
    entries = {str(e["iid"]): e for e in fleet_doc.get("engines", []) if isinstance(e, Mapping)}
    base_doc = ssh_target.read_json(base_cal)
    base_generations = base_doc.get("generations") if isinstance(base_doc, Mapping) else None
    current_bindings = {
        _role_iid(role): str(context.product("binding", role)) for role in deployment.engines()
    }
    kept_iids = {_role_iid(role) for role in context.held_instances("engine-start")}
    unchanged = {
        iid
        for iid, binding in current_bindings.items()
        if iid in kept_iids
        and isinstance(base_generations, Mapping)
        and base_generations.get(iid) == binding
    }
    producers = [iid for iid, entry in entries.items() if _can_produce(entry)]
    consumers = [iid for iid, entry in entries.items() if _can_consume(entry)]
    needed_pairs = [
        (src, dst)
        for src in producers
        for dst in consumers
        if src != dst and (src not in unchanged or dst not in unchanged)
    ]
    controlling = find_controlling_router(deployment, context)
    if controlling is None:
        deployment.routers.router_step(
            context,
            "calibrate the first-token deadline from the saved base",
            shlex.join(
                target_stages.calibrate_args(
                    values,
                    f"{work}/fleet.json",
                    f"{work}/first-token-calibration.json",
                    f"{work}/calibration-base.json",
                )
            ),
            {"fleet.json": source, "calibration-base.json": base_cal},
            deployment.primary(),
        )
        return True

    if not needed_pairs:
        args = [
            *target_stages.calibrate_args(
                values,
                f"{work}/fleet.json",
                f"{work}/first-token-calibration.json",
                f"{work}/calibration-base.json",
            ),
            "--router-url",
            controlling,
        ]
        deployment.routers.router_step(
            context,
            "calibrate the first-token deadline under the running router",
            shlex.join(args),
            {"fleet.json": source, "calibration-base.json": base_cal},
            deployment.primary(),
        )
        return True

    if len(unchanged) < 2 or _uses_whole_wave(deployment):
        return False

    primary_host = deployment.host(deployment.primary())
    status_doc = _run_fleet_http(
        deployment,
        context,
        primary_host,
        {"verb": "status", "timeout_s": 30.0},
        (controlling,),
    )
    if status_doc.get("outcome") != "ok":
        return False
    member_rows = {
        str(row["engine"]): row
        for row in (status_doc.get("membership") or {}).get("engines", [])
        if isinstance(row, Mapping) and "engine" in row
    }
    active_kept = [
        iid for iid, row in member_rows.items() if iid in unchanged and row.get("state") == "active"
    ]
    if len(active_kept) < 2 or any(
        row.get("state") != "active" for iid, row in member_rows.items() if iid in entries
    ):
        return False
    peers_to_drain = sorted(
        (
            iid
            for iid in entries
            if iid in member_rows and any(iid in pair_item for pair_item in needed_pairs)
        ),
        key=lambda iid: (member_rows[iid].get("role") == "prefill", _iid_sort_key(iid)),
    )
    if not peers_to_drain:
        args = [
            *target_stages.calibrate_args(
                values,
                f"{work}/fleet.json",
                f"{work}/first-token-calibration.json",
                f"{work}/calibration-base.json",
            ),
            "--router-url",
            controlling,
        ]
        deployment.routers.router_step(
            context,
            "calibrate the first-token deadline under the running router",
            shlex.join(args),
            {"fleet.json": source, "calibration-base.json": base_cal},
            deployment.primary(),
        )
        return True

    env, remote_dir, _ = deployment.package_of(context)
    raw_ssh = deployment.ssh(context, env)
    raw_ssh.run(
        primary_host,
        context.stage,
        "create the attempt directory",
        f"cd {shlex.quote(remote_dir)} && mkdir -p {shlex.quote(work)}",
    )
    for name, upload_src in (("fleet.json", source), ("calibration-base.json", base_cal)):
        remote.upload(
            raw_ssh, primary_host, context.stage, upload_src, f"{remote_dir}/{work}/{name}"
        )

    for index, peer_iid in enumerate(peers_to_drain):
        last = index == len(peers_to_drain) - 1
        in_base = (
            f"{work}/calibration-base.json"
            if index == 0
            else f"{work}/calibration-step-{index}.json"
        )
        out_step = (
            f"{work}/first-token-calibration.json"
            if last
            else f"{work}/calibration-step-{index + 1}.json"
        )
        drained = _run_fleet_http(
            deployment,
            context,
            primary_host,
            {
                "verb": "drain",
                "engines": [peer_iid],
                "restart": False,
                "wait": True,
                "deadline_s": DEFAULT_DRAIN_DEADLINE_S,
                "timeout_s": FLEET_ACTION_TIMEOUT_S,
            },
            (controlling,),
        )
        if drained.get("outcome") != "ok":
            raise CheckFailed(
                f"could not drain {peer_iid} for routed-load calibration: "
                f"{drained.get('error') or drained.get('outcome')}"
            )
        try:
            step_args = [
                *target_stages.calibrate_args(values, f"{work}/fleet.json", out_step, in_base),
                "--router-url",
                controlling,
            ]
            if not last:
                step_args += ["--pairs-with", peer_iid]
                command = f"{{ {shlex.join(step_args)} || test -s {shlex.quote(out_step)}; }}"
                local_step_name = f"calibration-step-{index + 1}.json"
                deployment.step(
                    context,
                    primary_host,
                    deployment.router_role(primary_host.id),
                    f"calibrate first-token handoffs with {peer_iid}",
                    command,
                    returns={local_step_name: out_step},
                    workdir=False,
                    env=env,
                )
                fetched = context.directory / local_step_name
                if fetched.is_file():
                    step_doc = ssh_target.read_json(fetched)
                    bad_groups = [
                        g
                        for g in step_doc.get("groups", [])
                        if g.get("failed", 0) > 0 or g.get("completed", 0) < values.samples
                    ]
                    if (
                        step_doc.get("changed_generations")
                        or step_doc.get("generation_errors")
                        or bad_groups
                    ):
                        raise CheckFailed(
                            f"first-token calibration with {peer_iid} failed; inspect {fetched}"
                        )
            else:
                deployment.routers.router_step(
                    context,
                    f"calibrate first-token handoffs with {peer_iid}",
                    shlex.join(step_args),
                    None,
                    deployment.primary(),
                )
        finally:
            readmitted = _run_fleet_http(
                deployment,
                context,
                primary_host,
                {
                    "verb": "readmit",
                    "engines": [peer_iid],
                    "timeout_s": float(READMIT_TIMEOUT_S),
                },
                (controlling,),
            )
            if readmitted.get("outcome") != "ok":
                raise CheckFailed(
                    f"could not readmit {peer_iid} after calibration: "
                    f"{readmitted.get('error') or readmitted.get('outcome')}"
                )
    return True


def _recorded_router_before(deployment: Deployment, host_id: str) -> dict[str, Any] | None:
    usable = usable_router_previous(deployment, host_id)
    if usable is None:
        return None
    router_file = deployment.directory / str(usable["directory"]) / "router.json"
    if not router_file.is_file():
        return None
    loaded = ssh_target.read_json(router_file)
    return loaded if isinstance(loaded, dict) else None


def _margin_unchanged(
    deployment: Deployment,
    context: StageContext,
    before: Mapping[str, Any],
    active_dir: Path,
) -> bool:
    recorded_margin = before.get("deadline_margin_digest")
    if isinstance(recorded_margin, str) and recorded_margin:
        return recorded_margin == context.input_digest("deadline_margin")
    active_fleet = ssh_target.read_json(active_dir / "fleet.json")
    before_timeout = (active_fleet.get("engine") or {}).get("first_token_timeout_s")
    cal_file = active_dir / "first-token-calibration.json"
    if not isinstance(before_timeout, (int, float)) or not cal_file.is_file():
        return False
    before_cand = ssh_target.read_json(cal_file).get("candidate_deadline_s")
    if not isinstance(before_cand, (int, float)):
        return False
    return round(float(before_timeout) - float(before_cand), 6) == round(
        settings(deployment.env).margin_s, 6
    )


def _slo_unchanged(
    deployment: Deployment,
    context: StageContext,
    before: Mapping[str, Any],
    before_fleet: Mapping[str, Any],
    new_fleet: Mapping[str, Any],
) -> bool:
    recorded_slo = before.get("slo_digest")
    if isinstance(recorded_slo, str) and recorded_slo:
        return recorded_slo == context.input_digest("slo")
    before_slo = before_fleet.get("slo")
    new_slo = new_fleet.get("slo")
    if before_slo == new_slo:
        return True
    return bool(
        settings(deployment.env).ttft_s is None
        and isinstance(before_slo, Mapping)
        and isinstance(new_slo, Mapping)
        and before_slo.get("origin") == "derived"
        and new_slo.get("origin") == "derived"
        and before_slo.get("router_overhead_s") == new_slo.get("router_overhead_s")
    )


def profiles_fit_active_slo(
    before_fleet: Mapping[str, Any],
    new_fleet: Mapping[str, Any],
    profiles_path: Path,
    calibration_path: Path | None = None,
) -> bool:
    """Return True when all engines in `new_fleet` meet the active router SLO and deadline."""
    before_slo = before_fleet.get("slo")
    if not isinstance(before_slo, Mapping):
        return True
    ttft_s = before_slo.get("ttft_s")
    tpot_s = before_slo.get("tpot_s")
    overhead_s = before_slo.get("router_overhead_s", 0.0)
    if (
        not isinstance(ttft_s, (int, float))
        or not isinstance(tpot_s, (int, float))
        or not isinstance(overhead_s, (int, float))
    ):
        return False
    if not profiles_path.is_file():
        return True
    try:
        store = ProfileStore(profiles_path)
    except (OSError, ValueError):
        return False
    engine_iids = [
        str(entry["iid"])
        for entry in new_fleet.get("engines", [])
        if isinstance(entry, Mapping) and "iid" in entry
    ]
    rows = []
    for iid in engine_iids:
        row = store.get(iid)
        if row is None:
            return False
        requests, tokens = row.decode_min_requests, row.decode_min_kv_tokens
        if requests is None or tokens is None:
            return False
        if row.token_interval(tokens, requests) > float(tpot_s):
            return False
        if float(ttft_s) <= row.prefill_time(1):
            return False
        rows.append(row)
    before_timeout = (before_fleet.get("engine") or {}).get("first_token_timeout_s")
    if (
        rows
        and isinstance(before_timeout, (int, float))
        and calibration_path is not None
        and calibration_path.is_file()
    ):
        cal_doc = ssh_target.read_json(calibration_path)
        lengths = cal_doc.get("input_tokens") if isinstance(cal_doc, Mapping) else None
        if (
            isinstance(lengths, list)
            and lengths
            and all(isinstance(n, int) and not isinstance(n, bool) and n > 0 for n in lengths)
        ):
            longest = max(lengths)
            slowest_prefill = max(row.prefill_time(longest) for row in rows)
            if float(before_timeout) + slowest_prefill + float(overhead_s) > float(ttft_s):
                return False
    return True


def _adopted_preflight_fleet(
    before_fleet: Mapping[str, Any], new_fleet: Mapping[str, Any]
) -> dict[str, Any]:
    merged: dict[str, Any] = copy.deepcopy(dict(before_fleet))
    merged["engines"] = copy.deepcopy(new_fleet.get("engines", []))
    new_profiles_path = (new_fleet.get("profiles") or {}).get("path")
    if isinstance(new_profiles_path, str) and new_profiles_path:
        merged.setdefault("profiles", {})["path"] = new_profiles_path
    new_cal_path = (new_fleet.get("engine") or {}).get("first_token_calibration_path")
    if isinstance(new_cal_path, str) and new_cal_path:
        merged.setdefault("engine", {})["first_token_calibration_path"] = new_cal_path
    return merged


def can_adopt_in_context(
    deployment: Deployment, context: StageContext, host_id: str | None = None
) -> bool:
    """Return True when the running router can adopt `context`'s `fleet-limits` output."""
    target_host = host_id or deployment.primary()
    before = _recorded_router_before(deployment, target_host)
    if before is None:
        return False
    active_dir = active_limits_dir(deployment.directory, before)
    adopted_dir = adopted_limits_dir(deployment.directory, before)
    if active_dir is None or adopted_dir is None:
        return False
    before_fleet = active_router_fleet(active_dir, adopted_dir)
    new_limits = context.outputs("fleet-limits")
    new_fleet = ssh_target.read_json(new_limits / "fleet.json")
    new_cal_path = new_limits / "first-token-calibration.json"
    new_candidate = None
    if new_cal_path.is_file():
        cand = ssh_target.read_json(new_cal_path).get("candidate_deadline_s")
        if isinstance(cand, (int, float)):
            new_candidate = float(cand)
    margin_unchanged = _margin_unchanged(deployment, context, before, active_dir)
    slo_unchanged = _slo_unchanged(deployment, context, before, before_fleet, new_fleet)
    fits_active_slo = profiles_fit_active_slo(
        before_fleet, new_fleet, new_limits / "profiles.json", new_cal_path
    )
    _, _, package = deployment.package_of(context)
    role_name = deployment.router_role(target_host)
    router_env = deployment.role_env(package, role_name)
    new_urls = resolved_url_map(new_fleet, router_env)
    before_urls = before.get("resolved_urls")
    return can_adopt_fleet_change(
        before_fleet,
        new_fleet,
        margin_unchanged=margin_unchanged,
        slo_unchanged=slo_unchanged,
        fits_active_slo=fits_active_slo,
        new_candidate=new_candidate,
        before_urls=before_urls if isinstance(before_urls, Mapping) else None,
        new_urls=new_urls if isinstance(before_urls, Mapping) else None,
    )


def preflight_adopted(deployment: Deployment, context: StageContext) -> bool:
    """Check profiles, calibration, and SLO targets for live membership adoption."""
    if not can_adopt_in_context(deployment, context, context.instance):
        return False
    host = deployment.host(context.instance)
    if find_controlling_router(deployment, context, host=host) is None:
        return False
    before = _recorded_router_before(deployment, context.instance)
    if before is None:
        return False
    active_dir = active_limits_dir(deployment.directory, before)
    adopted_dir = adopted_limits_dir(deployment.directory, before)
    if active_dir is None or adopted_dir is None:
        return False
    before_fleet = active_router_fleet(active_dir, adopted_dir)
    new_fleet = ssh_target.read_json(context.outputs("fleet-limits") / "fleet.json")
    staged_local = context.directory / "adopted-preflight-fleet.json"
    ssh_target.write_json(staged_local, _adopted_preflight_fleet(before_fleet, new_fleet))
    work = deployment.remote(context)
    command = shlex.join(
        [
            "python",
            "-c",
            _LIVE_PREFLIGHT_SCRIPT,
            f"{work}/adopted-preflight-fleet.json",
            f"{work}/preflight-evidence.json",
        ]
    )
    deployment.routers.router_step(
        context,
        "check profiles, calibration, and SLO targets for live membership adoption",
        command,
        {"adopted-preflight-fleet.json": staged_local},
    )
    return True


def _router_limit_targets(
    deployment: Deployment,
    context: StageContext,
    current_host: Host,
    current_before: Mapping[str, Any],
) -> list[tuple[Host, Path, Path, str]]:
    targets: list[tuple[Host, Path, Path, str]] = []
    seen: set[str] = set()
    for host_id in ssh_target.Topology(deployment).instances(ROUTER):
        if host_id in seen:
            continue
        seen.add(host_id)
        info = (
            current_before
            if host_id == current_host.id
            else _recorded_router_before(deployment, host_id)
        )
        if info is None:
            continue
        active_dir = active_limits_dir(deployment.directory, info)
        adopted_dir = adopted_limits_dir(deployment.directory, info)
        if active_dir is None or adopted_dir is None:
            continue
        rel = active_dir.relative_to(deployment.directory)
        targets.append(
            (
                deployment.host(host_id),
                active_dir,
                adopted_dir,
                f"runs/deploy/{context.run_id}/{rel}",
            )
        )
    return targets


def _sync_limit_files(
    ssh: Any,
    remote_dir: str,
    targets: Sequence[tuple[Host, Path, Path, str]],
    source_dir: Path,
    names: Sequence[str],
    stage: str,
) -> None:
    for router_host, _, _, remote_rel in targets:
        for name in names:
            local_file = source_dir / name
            if local_file.is_file():
                remote.replace(
                    ssh,
                    router_host,
                    stage,
                    local_file,
                    f"{remote_dir}/{remote_rel}/{name}",
                )


def _write_adopted_router_fleet(
    ssh: Any,
    remote_dir: str,
    targets: Sequence[tuple[Host, Path, Path, str]],
    new_fleet: Mapping[str, Any],
    router_env: Mapping[str, str],
    stage_dir: Path,
    stage: str,
) -> None:
    resolved_engines = [resolve_urls(entry, router_env) for entry in new_fleet.get("engines", [])]
    for index, (router_host, active_dir, _, remote_rel) in enumerate(targets):
        merged = copy.deepcopy(ssh_target.read_json(active_dir / "fleet.json"))
        merged["engines"] = resolved_engines
        staged = stage_dir / f"adopted-fleet-{index}.json"
        ssh_target.write_json(staged, merged)
        remote.replace(
            ssh,
            router_host,
            stage,
            staged,
            f"{remote_dir}/{remote_rel}/fleet.json",
        )


def adopt_on_router(
    deployment: Deployment,
    context: StageContext,
    host: Host,
    units: supervision.Containers,
    previous: Mapping[str, Any],
    state: Mapping[str, Any],
    url: str,
    peer: str | None = None,
) -> Outcome | None:
    """Apply engine additions and removals on a running router without restarting it."""
    earlier = deployment.directory / str(previous["directory"]) / "router.json"
    recorded = previous["products"].get("router_identity")
    if not earlier.is_file() or recorded is None:
        return None
    before = ssh_target.read_json(earlier)
    if before.get("fleet_sha256") == state["fleet_sha256"]:
        return None
    if before.get("settings") != state["settings"] or before.get("mounts") != state["mounts"]:
        return None
    active_dir = active_limits_dir(deployment.directory, before)
    adopted_dir = adopted_limits_dir(deployment.directory, before)
    if active_dir is None or adopted_dir is None:
        return None

    before_fleet = active_router_fleet(active_dir, adopted_dir)
    new_limits_dir = context.outputs("fleet-limits")
    new_fleet = ssh_target.read_json(new_limits_dir / "fleet.json")
    new_cal_path = new_limits_dir / "first-token-calibration.json"
    new_candidate = None
    if new_cal_path.is_file():
        cand = ssh_target.read_json(new_cal_path).get("candidate_deadline_s")
        if isinstance(cand, (int, float)):
            new_candidate = float(cand)
    margin_unchanged = _margin_unchanged(deployment, context, before, active_dir)
    slo_unchanged = _slo_unchanged(deployment, context, before, before_fleet, new_fleet)
    fits_active_slo = profiles_fit_active_slo(
        before_fleet, new_fleet, new_limits_dir / "profiles.json", new_cal_path
    )
    env, remote_dir, package = deployment.package_of(context)
    router_env = deployment.role_env(package, deployment.router_role(host.id))
    new_urls = resolved_url_map(new_fleet, router_env)
    before_urls = before.get("resolved_urls")
    if not can_adopt_fleet_change(
        before_fleet,
        new_fleet,
        margin_unchanged=margin_unchanged,
        slo_unchanged=slo_unchanged,
        fits_active_slo=fits_active_slo,
        new_candidate=new_candidate,
        before_urls=before_urls if isinstance(before_urls, Mapping) else None,
        new_urls=new_urls if isinstance(before_urls, Mapping) else None,
    ):
        return None

    identity = supervision.identity_from_record(recorded)
    observation = units.check(identity)  # type: ignore[arg-type]
    if observation.state != "running":
        return None

    candidates = (url, peer) if peer else (url,)
    controlling = find_controlling_router(deployment, context, host=host, urls=candidates)
    if controlling is None:
        return None

    status_doc = _run_fleet_http(
        deployment,
        context,
        host,
        {"verb": "status", "timeout_s": 30.0},
        candidates,
    )
    if status_doc.get("outcome") != "ok":
        raise CheckFailed(
            f"could not read router membership at {controlling}: "
            f"{status_doc.get('error') or status_doc.get('outcome')}"
        )
    live_members = {
        str(row["engine"])
        for row in (status_doc.get("membership") or {}).get("engines", [])
        if isinstance(row, Mapping) and "engine" in row
    }
    desired_entries = {
        str(entry["iid"]): entry
        for entry in new_fleet.get("engines", [])
        if isinstance(entry, Mapping) and "iid" in entry
    }
    desired_order = [str(entry["iid"]) for entry in new_fleet.get("engines", [])]
    to_remove = sorted(live_members - set(desired_entries), key=_iid_sort_key)
    to_join = [iid for iid in desired_order if iid not in live_members]

    raw_ssh = deployment.ssh(context, env)
    targets = _router_limit_targets(deployment, context, host, before)
    limit_names = tuple(target_stages.LIMITS_FILES[1:])

    for iid in to_remove:
        through = "" if controlling == url else f" through {urlsplit(controlling).netloc}"
        deployment.announce(f"router-start: draining and removing {iid}{through}")
        deadline_s = max(
            DEFAULT_DRAIN_DEADLINE_S, math.ceil(router_settings.drain_seconds(new_fleet))
        )
        removed = _run_fleet_http(
            deployment,
            context,
            host,
            {
                "verb": "remove",
                "engines": [iid],
                "fleet_engines": list(new_fleet.get("engines", [])),
                "deadline_s": deadline_s,
                "wait": True,
                "timeout_s": float(deadline_s + 30),
            },
            (controlling,),
        )
        fleet_record.append(
            deployment.directory,
            {"timestamp": time.time(), "source": "deploy-run", **removed},
        )
        if removed.get("outcome") != "ok":
            detail = removed.get("error") or f"remove {iid} {removed.get('outcome', 'failed')}"
            raise CheckFailed(f"router could not remove {iid}: {detail}")

    deployment.supervised.stop_removed_engines(context, raw_ssh)

    _sync_limit_files(raw_ssh, remote_dir, targets, new_limits_dir, limit_names, context.stage)
    try:
        for iid in to_join:
            resolved_entry = resolve_urls(desired_entries[iid], router_env)
            through = "" if controlling == url else f" through {urlsplit(controlling).netloc}"
            deployment.announce(f"router-start: joining {iid}{through}")
            joined = _run_fleet_http(
                deployment,
                context,
                host,
                {
                    "verb": "join",
                    "entry": resolved_entry,
                    "timeout_s": float(READMIT_TIMEOUT_S),
                },
                (controlling,),
            )
            fleet_record.append(
                deployment.directory,
                {"timestamp": time.time(), "source": "deploy-run", **joined},
            )
            if joined.get("outcome") != "ok":
                detail = joined.get("error") or f"join {iid} {joined.get('outcome', 'failed')}"
                raise CheckFailed(f"router refused to join {iid}: {detail}")
    except BaseException:
        for router_host, router_active_dir, router_adopted_dir, remote_rel in targets:
            _sync_limit_files(
                raw_ssh,
                remote_dir,
                [(router_host, router_active_dir, router_adopted_dir, remote_rel)],
                router_adopted_dir,
                limit_names,
                context.stage,
            )
        raise

    kept_before = {
        "engines": {
            role: ident
            for role, ident in (before.get("engines") or {}).items()
            if role in state["engines"]
        }
    }
    kept_state = {
        "engines": {
            role: ident
            for role, ident in state["engines"].items()
            if role in (before.get("engines") or {})
        }
    }
    restarted_iids, restarted_labels = target_stages.restarted_engines(
        deployment.directory / str(previous["directory"]), kept_before, kept_state
    )
    if restarted_iids:
        output = deployment.image_ssh(context, env).run(
            host,
            context.stage,
            "readmit restarted engines",
            ssh_target.host_http(
                remote_dir,
                "readmit",
                controlling,
                str(READMIT_TIMEOUT_S),
                *restarted_labels,
                role=deployment.router_role(host.id),
            ),
        )
        remote.write(context.directory, remote.files(output))

    _write_adopted_router_fleet(
        raw_ssh, remote_dir, targets, new_fleet, router_env, context.directory, context.stage
    )
    active_rel = str(active_dir.relative_to(deployment.directory))
    adopted_rel = str(new_limits_dir.relative_to(deployment.directory))
    ssh_target.write_json(
        context.directory / "router.json",
        {
            **before,
            **state,
            "active_limits_rel": active_rel,
            "adopted_limits_rel": adopted_rel,
            "deadline_margin_digest": context.input_digest("deadline_margin"),
            "slo_digest": context.input_digest("slo"),
            "resolved_urls": new_urls,
        },
    )
    current = observation.identity
    if current is None:
        return None
    kept = {"host": host.id, **current.record()}
    return Outcome({"router_identity": kept}, ({"name": "router", **kept},))


def router_record_extras(
    deployment: Deployment,
    context: StageContext,
    host: Host,
    fleet: Path,
    *,
    stop_removed: bool,
    ssh: Any,
) -> dict[str, Any]:
    """Stop removed engines after router startup and return active limits metadata."""
    run_dir = getattr(deployment, "directory", None)
    if not isinstance(run_dir, Path):
        return {}
    if (
        stop_removed
        and (run_dir / run_record.RECORD).is_file()
        and hasattr(deployment.supervised, "stop_removed_engines")
    ):
        deployment.supervised.stop_removed_engines(context, ssh)
    extras: dict[str, Any] = {
        "deadline_margin_digest": context.input_digest("deadline_margin"),
        "slo_digest": context.input_digest("slo"),
    }
    limits_dir = context.outputs("fleet-limits")
    if limits_dir.is_relative_to(run_dir):
        rel = str(limits_dir.relative_to(run_dir))
        extras["active_limits_rel"] = rel
        extras["adopted_limits_rel"] = rel
    try:
        _, _, package = deployment.package_of(context)
        role_name = deployment.router_role(host.id)
        env_path = package / host.id / f".env.{role_name}"
        if env_path.is_file() and fleet.is_file():
            router_env = deployment.role_env(package, role_name)
            extras["resolved_urls"] = resolved_url_map(ssh_target.read_json(fleet), router_env)
    except (OSError, ValueError, KeyError):
        pass
    return extras


def measure_adopted_router(
    deployment: Deployment,
    context: StageContext,
    host: Host,
    env: Mapping[str, str],
    remote_dir: str,
    urls: Sequence[str],
    values: Settings,
    previous: Mapping[str, Any],
) -> None:
    """Record health and state for an adopted router without re-measuring overhead."""
    controlling = find_controlling_router(deployment, context, host=host, urls=urls)
    if controlling is None:
        deployment.routers._measure(context, host, env, remote_dir, urls, values)
        return
    deployment.routers.router_responses(context, host, env, remote_dir, controlling, False)
    earlier_overhead = deployment.directory / str(previous["directory"]) / "overhead.json"
    if earlier_overhead.is_file():
        write_private(context.directory / "overhead.json", earlier_overhead.read_bytes())
    else:
        deployment.routers._overhead(context, host, env, remote_dir, controlling, values)


def planned_engines(
    directory: Path,
    deployment: Deployment,
    inputs: Mapping[str, Input],
    decisions: Sequence[Decision],
    until: str,
) -> dict[str, list[str]]:
    """Return the engine IDs that a planned run starts, joins, removes, and keeps."""
    record_path = directory / run_record.RECORD
    record = run_record.read(directory) if record_path.is_file() else {"stages": {}, "inputs": {}}
    salt = run_record.find_salt(directory) if directory.is_dir() else None
    stages = record.get("stages") or {}
    recorded_roles = {
        str(entry["instance"])
        for entry in stages.values()
        if isinstance(entry, Mapping) and entry.get("scope") == ENGINE and entry.get("instance")
    }
    current_roles = list(deployment.engines())
    current_set = set(current_roles)
    former_roles = sorted(recorded_roles - current_set, key=node_number)

    order = DEPLOY_GRAPH.order()
    reached = set(order[: order.index(until) + 1]) if until in order else set(order)
    decision_by_key = {decision.key: decision for decision in decisions}

    starts: list[str] = []
    keeps: list[str] = []
    for role in current_roles:
        iid = _role_iid(role)
        start_key = run_key("engine-start", role)
        start_decision = decision_by_key.get(start_key)
        prev_start = stages.get(start_key)
        if "engine-start" in reached and start_decision is not None and start_decision.ran:
            starts.append(iid)
        elif isinstance(prev_start, Mapping) and prev_start.get("status") == PASSED:
            keeps.append(iid)

    removes = (
        [_role_iid(role) for role in former_roles]
        if former_roles and ("router-start" in reached or "engine-inspect" in reached)
        else []
    )
    joins: list[str] = []
    if "router-start" in reached and len(keeps) >= 2:
        primary = deployment.primary()
        router_key = run_key("router-start", primary)
        usable_router = usable_router_previous(deployment, primary)
        router_before = _recorded_router_before(deployment, primary)
        router_decision = decision_by_key.get(router_key)
        gone_reason = f"router_identity[{primary}] is gone"
        router_live = usable_router is not None and (
            router_decision is None or gone_reason not in router_decision.reasons
        )
        inputs_hold = True
        recorded_inputs = record.get("inputs") or {}
        for name in _ROUTER_RESTART_INPUTS:
            if name not in inputs:
                inputs_hold = False
                break
            router_digest_key = {
                "deadline_margin": "deadline_margin_digest",
                "slo": "slo_digest",
            }.get(name)
            if (
                router_digest_key is not None
                and isinstance(router_before, Mapping)
                and isinstance(router_before.get(router_digest_key), str)
                and salt is not None
            ):
                if router_before[router_digest_key] != run_record.keyed(salt, inputs[name].digest):
                    inputs_hold = False
                    break
                continue
            if name not in recorded_inputs:
                inputs_hold = False
                break
            saved_digest = recorded_inputs[name].get("digest")
            expected = (
                run_record.keyed(salt, inputs[name].digest)
                if salt is not None and str(saved_digest).startswith("hmac-sha256:")
                else inputs[name].digest
            )
            if saved_digest != expected:
                inputs_hold = False
                break
        policy = (
            router_settings.read(deployment.env).get("recovery", {}).get("engine_restart_policy")
        )
        if router_live and inputs_hold and policy != "whole_wave":
            router_roles = (
                set((router_before.get("engines") or {}).keys())
                if isinstance(router_before, Mapping)
                and isinstance(router_before.get("engines"), Mapping)
                else recorded_roles
            )
            added_roles = [role for role in current_roles if role not in router_roles]
            joins = [
                _role_iid(role)
                for role in added_roles
                if _role_iid(role) in starts or _role_iid(role) in keeps
            ]

    return {
        "starts": starts,
        "joins": joins,
        "removes": removes,
        "keeps": keeps,
    }


def engines_note(summary: Mapping[str, Sequence[str]]) -> str:
    """Format the planned engine summary note for starts, joins, removes, and keeps."""
    parts = [
        f"{label} {', '.join(summary.get(label, ())) or 'none'}"
        for label in ("starts", "joins", "removes", "keeps")
    ]
    return "Engines: " + ", ".join(parts)
