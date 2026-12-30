"""Adoption of a promoted SSH engine rollout into the deployment run record."""

from __future__ import annotations

import contextlib
import json
import shutil
import tempfile
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from narwhal import __version__
from narwhal.contracts import canonical_digest
from narwhal.files import digest as file_digest
from narwhal.files import replace_private, write_private

from ...profiling import store as profile_store
from ..capacity import cache_groups
from ..pipeline import run_record
from ..pipeline.deploy_graph import DEPLOY_GRAPH, ENGINE, HOST, ROUTER
from ..pipeline.graph import INPUT, LIVE, Stage
from ..pipeline.run_record import PASSED, key
from ..pipeline.runner.contract import Input
from ..pipeline.runner.run import Run
from ..provision import images
from ..spec.inputs import node_number
from . import rollout as ssh_rollout
from .target import deployment as stage_run

_DISCOVERY_INPUT = "discovery"


def _copy_file_private(source: Path, destination: Path) -> None:
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    replace_private(destination, source.read_bytes())


def _copy_tree_private(source: Path, destination: Path) -> None:
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    for item in sorted(source.rglob("*")):
        rel = item.relative_to(source)
        target = destination / rel
        if item.is_dir():
            target.mkdir(mode=0o700, parents=True, exist_ok=True)
        elif item.is_file():
            _copy_file_private(item, target)


def _next_attempt_dir(directory: Path, entry: Mapping[str, Any]) -> tuple[int, str, Path]:
    stage = str(entry["stage"])
    instance = str(entry["instance"])
    parts = (stage, instance) if instance else (stage,)
    base = Path("stages", *parts)
    existing = [
        int(path.name.removeprefix("attempt-"))
        for path in (directory / base).glob("attempt-*")
        if path.name.removeprefix("attempt-").isdecimal()
    ]
    attempt = max(int(entry.get("attempt", 0)), max(existing, default=0)) + 1
    relative = base / f"attempt-{attempt}"
    target = directory / relative
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    return attempt, str(relative), target


def _advance_entry(
    entry: dict[str, Any],
    attempt: int,
    relative: str,
    *,
    products: Mapping[str, Any] | None = None,
    processes: list[dict[str, Any]] | None = None,
    now: float,
) -> None:
    entry["attempt"] = attempt
    entry["directory"] = relative
    entry["status"] = PASSED
    entry["failure"] = None
    entry["invalidation"] = None
    entry["started_at"] = now
    entry["ended_at"] = now
    entry["reasons"] = ["adopted promoted engine rollout"]
    entry["reused"] = None
    if products is not None:
        entry["products"] = json.loads(json.dumps(dict(products)))
    if processes is not None:
        entry["processes"] = json.loads(json.dumps(processes))


def _load_promoted(directory: Path) -> dict[str, Any] | None:
    marker = directory / "roll" / ssh_rollout.PROMOTED_FILE
    if not marker.is_file() or not (directory / run_record.RECORD).is_file():
        return None
    try:
        promoted = stage_run.read_json(marker)
    except (OSError, ValueError):
        return None
    if not isinstance(promoted, dict):
        return None
    for required in ("discovery_input", "candidate", "engines", "contract", "limits_dir"):
        if not isinstance(promoted.get(required), Mapping):
            if required == "limits_dir" and isinstance(promoted.get(required), str):
                continue
            return None
    disc = promoted["discovery_input"]
    if not isinstance(disc.get("digest"), str) or not isinstance(disc.get("source"), str):
        return None
    return promoted


def _recorded_roles(record: Mapping[str, Any], scope: str) -> list[str]:
    found = {
        str(entry["instance"])
        for entry in (record.get("stages") or {}).values()
        if isinstance(entry, Mapping)
        and entry.get("scope") == scope
        and entry.get("status") == PASSED
        and entry.get("instance")
    }
    if scope == ENGINE:
        return sorted(found, key=node_number)
    return sorted(found)


def _artifacts_present(
    directory: Path,
    promoted: Mapping[str, Any],
    engine_roles: list[str],
    record: Mapping[str, Any],
) -> bool:
    candidate = promoted["candidate"]
    for field in ("config_dir", "discovery_dir", "roles_dir"):
        rel = candidate.get(field)
        if not isinstance(rel, str) or not (directory / rel).is_dir():
            return False
    limits_dir = directory / str(promoted["limits_dir"])
    for name in ("fleet.json", "profiles.json", "profiles.samples.json"):
        if not (limits_dir / name).is_file():
            return False
    if not (limits_dir / "first-token-calibration.json").is_file():
        return False
    engines_meta = promoted["engines"]
    stages = record.get("stages") or {}
    for role in engine_roles:
        meta = engines_meta.get(role)
        if not isinstance(meta, Mapping):
            return False
        local_rel = meta.get("local_dir")
        if not isinstance(local_rel, str):
            return False
        local_dir = directory / local_rel
        required_files = (
            local_dir / "prepare" / "launch.json",
            local_dir / "start" / "container-start.json",
            local_dir / "attest" / "attestation" / "engine-attestation.json",
        )
        if not all(path.is_file() for path in required_files):
            return False
        if not isinstance(meta.get("engine_identity"), Mapping):
            return False
        if not isinstance(meta.get("attestation_products"), Mapping):
            return False
        if (
            key("cache-capture", role) in stages
            and not (local_dir / "cache" / "cache-layout.json").is_file()
        ):
            return False
    return True


def _observed_live_facts(
    deployment: stage_run.Deployment,
    record: Mapping[str, Any],
    engine_roles: list[str],
    router_hosts: list[str],
    engines_meta: Mapping[str, Any],
) -> set[tuple[str, str]]:
    """Probe recorded engine, sidecar, and router identities and return matching `(stage, fact)`."""
    probes = deployment.runner().probes
    stages = record.get("stages") or {}
    observed: set[tuple[str, str]] = set()
    for role in engine_roles:
        meta = engines_meta[role]
        if probes["engine_identity"](role, meta["engine_identity"]) is not None:
            observed.add((key("engine-start", role), "engine_identity"))
        sidecar = meta.get("sidecar_identity")
        if sidecar is not None and probes["sidecar_identity"](role, sidecar) is not None:
            observed.add((key("sidecar-start", role), "sidecar_identity"))
    for router_host in router_hosts:
        entry = stages.get(key("router-start", router_host))
        recorded_router = (entry or {}).get("products", {}).get("router_identity")
        if (
            recorded_router is not None
            and probes["router_identity"](router_host, recorded_router) is not None
        ):
            observed.add((key("router-start", router_host), "router_identity"))
    return observed


def _recompute_digests(
    run: Run,
    spec: Stage,
    instance: str,
    previous_digests: Mapping[str, str],
    discovery_input: Input,
) -> dict[str, str]:
    updated: dict[str, str] = {}
    for fact, rerun in run.graph.reruns_of(spec.name):
        if fact.kind == INPUT:
            if fact.name == _DISCOVERY_INPUT:
                updated[fact.name] = run.keyed_digest(
                    discovery_input.digest_for(spec.scope, instance)
                )
            elif fact.name in previous_digests:
                updated[fact.name] = previous_digests[fact.name]
            else:
                recorded_input = (run.record.get("inputs") or {}).get(fact.name)
                if isinstance(recorded_input, Mapping) and isinstance(
                    recorded_input.get("digest"), str
                ):
                    updated[fact.name] = recorded_input["digest"]
            continue
        sources = run.freshness._sources(fact, rerun, spec, instance)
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


def adopt_promoted_rollout(
    deployment: stage_run.Deployment,
    inputs: Mapping[str, Input],
    *,
    live_check: bool = True,
    unlink_marker: bool = True,
) -> bool:
    """Update `run.json` and stage outputs from a promoted `narwhal deploy roll`."""
    directory = deployment.directory
    promoted = _load_promoted(directory)
    if promoted is None:
        return False
    record = run_record.read(directory)
    if record.get("target") != "ssh":
        return False
    stages: dict[str, dict[str, Any]] = record.get("stages") or {}
    engine_roles = _recorded_roles(record, ENGINE)
    router_hosts = _recorded_roles(record, ROUTER)
    host_ids = _recorded_roles(record, HOST)
    if not engine_roles or not router_hosts:
        return False
    if "discover" not in stages or stages["discover"].get("status") != PASSED:
        return False
    if "fleet-limits" not in stages or stages["fleet-limits"].get("status") != PASSED:
        return False
    if not _artifacts_present(directory, promoted, engine_roles, record):
        return False
    engines_meta = promoted["engines"]
    observed_live = (
        _observed_live_facts(deployment, record, engine_roles, router_hosts, engines_meta)
        if live_check
        else set()
    )

    salt = run_record.salt(directory)
    now = time.time()
    candidate = promoted["candidate"]
    cand_config = directory / candidate["config_dir"]
    cand_discovery = directory / candidate["discovery_dir"]
    cand_roles = directory / candidate["roles_dir"]
    limits_dir = directory / str(promoted["limits_dir"])
    contract_fields = dict(promoted["contract"])

    disc_doc = promoted["discovery_input"]
    disc_input = Input(
        str(disc_doc["digest"]),
        str(disc_doc["source"]),
        {str(k): str(v) for k, v in (disc_doc.get("instances") or {}).items()},
    )
    record.setdefault("inputs", {})[_DISCOVERY_INPUT] = {
        "digest": run_record.keyed(salt, disc_input.digest),
        "source": disc_input.source,
    }

    discover_entry = stages["discover"]
    attempt, rel, dest = _next_attempt_dir(directory, discover_entry)
    _copy_tree_private(cand_config, dest / "config")
    _copy_tree_private(cand_discovery, dest / "discovery")
    _advance_entry(discover_entry, attempt, rel, now=now)

    for host_id in host_ids:
        entry = stages.get(key("roles", host_id))
        if entry is None or entry.get("status") != PASSED:
            continue
        attempt, rel, dest = _next_attempt_dir(directory, entry)
        _copy_tree_private(cand_roles, dest / images.ROLES)
        _advance_entry(entry, attempt, rel, now=now)

    for role in engine_roles:
        meta = engines_meta[role]
        local_dir = directory / meta["local_dir"]
        host_id = str(meta["host"])

        prep_entry = stages.get(key("engine-prepare", role))
        if prep_entry is not None and prep_entry.get("status") == PASSED:
            attempt, rel, dest = _next_attempt_dir(directory, prep_entry)
            _copy_file_private(local_dir / "prepare" / "launch.json", dest / "launch.json")
            launch_product = {
                "host": host_id,
                "directory": str(meta["launch_rel"]),
                "plan_sha256": str(meta["plan_sha256"]),
            }
            _advance_entry(prep_entry, attempt, rel, products={"launch": launch_product}, now=now)

        check_entry = stages.get(key("engine-check", role))
        if check_entry is not None and check_entry.get("status") == PASSED:
            checked_src = local_dir / "prepare" / "checked.json"
            if checked_src.is_file():
                attempt, rel, dest = _next_attempt_dir(directory, check_entry)
                _copy_file_private(checked_src, dest / "checked.json")
                _advance_entry(check_entry, attempt, rel, now=now)

        start_entry = stages.get(key("engine-start", role))
        if start_entry is not None and start_entry.get("status") == PASSED:
            attempt, rel, dest = _next_attempt_dir(directory, start_entry)
            _copy_file_private(
                local_dir / "start" / "container-start.json", dest / "container-start.json"
            )
            identity = dict(meta["engine_identity"])
            _advance_entry(
                start_entry,
                attempt,
                rel,
                products={"engine_identity": identity},
                processes=[{"name": role, **identity}],
                now=now,
            )

        cache_entry = stages.get(key("cache-capture", role))
        if cache_entry is not None and cache_entry.get("status") == PASSED:
            cache_src = local_dir / "cache" / "cache-layout.json"
            if cache_src.is_file() and meta.get("cache_geometry") is not None:
                attempt, rel, dest = _next_attempt_dir(directory, cache_entry)
                _copy_file_private(cache_src, dest / "cache-layout.json")
                _advance_entry(
                    cache_entry,
                    attempt,
                    rel,
                    products={"cache_geometry": meta["cache_geometry"]},
                    now=now,
                )

        attest_entry = stages.get(key("attest-capture", role))
        if attest_entry is not None and attest_entry.get("status") == PASSED:
            attempt, rel, dest = _next_attempt_dir(directory, attest_entry)
            _copy_tree_private(local_dir / "attest", dest)
            _advance_entry(
                attest_entry,
                attempt,
                rel,
                products=meta["attestation_products"],
                now=now,
            )

        sidecar_entry = stages.get(key("sidecar-start", role))
        sidecar_identity = meta.get("sidecar_identity")
        if (
            sidecar_entry is not None
            and sidecar_entry.get("status") == PASSED
            and isinstance(sidecar_identity, Mapping)
        ):
            attempt, rel, dest = _next_attempt_dir(directory, sidecar_entry)
            sid = dict(sidecar_identity)
            _advance_entry(
                sidecar_entry,
                attempt,
                rel,
                products={"sidecar_identity": sid},
                processes=[{"name": f"sidecar-{node_number(role)}", **sid}],
                now=now,
            )

        verify_entry = stages.get(key("sidecar-verify", role))
        verify_src = local_dir / "verify"
        if (
            verify_entry is not None
            and verify_entry.get("status") == PASSED
            and verify_src.is_dir()
            and any(verify_src.iterdir())
        ):
            attempt, rel, dest = _next_attempt_dir(directory, verify_entry)
            _copy_tree_private(verify_src, dest)
            _advance_entry(verify_entry, attempt, rel, now=now)

    groups_entry = stages.get("cache-groups")
    if groups_entry is not None and groups_entry.get("status") == PASSED:
        launch_cfg = directory / discover_entry["directory"] / "config" / "engine-launch.local.json"
        first_roles_entry = next(
            (
                stages[key("roles", host_id)]
                for host_id in host_ids
                if key("roles", host_id) in stages
                and stages[key("roles", host_id)].get("status") == PASSED
            ),
            None,
        )
        if launch_cfg.is_file() and first_roles_entry is not None:
            package_dir = directory / first_roles_entry["directory"] / images.ROLES
            layouts: dict[str, Path] = {}
            transfers: dict[str, Path] = {}
            for role in engine_roles:
                c_entry = stages.get(key("cache-capture", role))
                if c_entry is not None and c_entry.get("status") == PASSED:
                    c_path = directory / c_entry["directory"] / "cache-layout.json"
                    if c_path.is_file():
                        layouts[role] = c_path
                t_entry = stages.get(key("transfer-measure", role))
                if t_entry is not None and t_entry.get("status") == PASSED:
                    t_path = directory / t_entry["directory"] / "transfer" / "transfer.json"
                    if t_path.is_file():
                        host_id = str(engines_meta[role]["host"])
                        pkg_launch = package_dir / host_id / f"engine-launch.{role}.json"
                        t_attempt, t_rel, t_dest = _next_attempt_dir(directory, t_entry)
                        _copy_tree_private(directory / t_entry["directory"], t_dest)
                        t_out = t_dest / "transfer" / "transfer.json"
                        if pkg_launch.is_file():
                            t_doc = stage_run.read_json(t_out)
                            t_doc["launch_config_sha256"] = file_digest(pkg_launch)
                            replace_private(t_out, (json.dumps(t_doc, indent=2) + "\n").encode())
                        _advance_entry(t_entry, t_attempt, t_rel, now=now)
                        transfers[role] = t_out
            attempt, rel, dest = _next_attempt_dir(directory, groups_entry)
            cache_groups.derive(launch_cfg, layouts, transfers, package_dir, dest)
            _advance_entry(groups_entry, attempt, rel, now=now)

    for router_host in router_hosts:
        inv_entry = stages.get(key("fleet-inventory", router_host))
        fleet_local = cand_roles / router_host / "fleet.local.json"
        if inv_entry is not None and inv_entry.get("status") == PASSED and fleet_local.is_file():
            fleet_doc = stage_run.read_json(fleet_local)
            attempt, rel, dest = _next_attempt_dir(directory, inv_entry)
            write_private(
                dest / "inventory.json",
                (
                    json.dumps(
                        {
                            "engines": sorted(str(e["iid"]) for e in fleet_doc.get("engines", [])),
                            "model": fleet_doc.get("model"),
                            "roles": {
                                str(e["iid"]): e.get("role") for e in fleet_doc.get("engines", [])
                            },
                            "fleet_sha256": file_digest(fleet_local),
                        },
                        indent=2,
                    )
                    + "\n"
                ).encode(),
            )
            _advance_entry(inv_entry, attempt, rel, now=now)

        fin_entry = stages.get(key("finalize-fleet", router_host))
        if fin_entry is not None and fin_entry.get("status") == PASSED:
            base_fleet = (
                stage_run.read_json(fleet_local)
                if fleet_local.is_file()
                else stage_run.read_json(directory / fin_entry["directory"] / "host" / "fleet.json")
            )
            base_fleet["engine_contract"] = contract_fields
            attempt, rel, dest = _next_attempt_dir(directory, fin_entry)
            (dest / "host").mkdir(mode=0o700, parents=True, exist_ok=True)
            write_private(
                dest / "host" / "fleet.json", (json.dumps(base_fleet, indent=2) + "\n").encode()
            )
            _advance_entry(fin_entry, attempt, rel, now=now)

    profile_entry = stages.get("profile")
    profile_fleet_doc: dict[str, Any] | None = None
    if profile_entry is not None and profile_entry.get("status") == PASSED:
        prev_profile_fleet = directory / profile_entry["directory"] / "host" / "fleet.json"
        if prev_profile_fleet.is_file():
            profile_fleet_doc = stage_run.read_json(prev_profile_fleet)
        else:
            profile_fleet_doc = stage_run.read_json(limits_dir / "fleet.json")
        profile_fleet_doc["engine_contract"] = contract_fields
        attempt, rel, dest = _next_attempt_dir(directory, profile_entry)
        host_dir = dest / "host"
        host_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_private(
            host_dir / "fleet.json", (json.dumps(profile_fleet_doc, indent=2) + "\n").encode()
        )
        _copy_file_private(limits_dir / "profiles.json", host_dir / "profiles.json")
        raw_samples = stage_run.read_json(limits_dir / "profiles.samples.json")
        if isinstance(raw_samples, dict) and isinstance(raw_samples.get("sources"), list):
            profile_store.flatten_samples(
                limits_dir / "profiles.json", limits_dir / "profiles.samples.json"
            )
        _copy_file_private(limits_dir / "profiles.samples.json", host_dir / "profiles.samples.json")
        _advance_entry(profile_entry, attempt, rel, now=now)

    calibrate_entry = stages.get("calibrate")
    if calibrate_entry is not None and calibrate_entry.get("status") == PASSED:
        attempt, rel, dest = _next_attempt_dir(directory, calibrate_entry)
        host_dir = dest / "host"
        host_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        cal_fleet = (
            profile_fleet_doc
            if profile_fleet_doc is not None
            else stage_run.read_json(limits_dir / "fleet.json")
        )
        cal_fleet = dict(cal_fleet)
        cal_fleet["engine_contract"] = contract_fields
        write_private(host_dir / "fleet.json", (json.dumps(cal_fleet, indent=2) + "\n").encode())
        _copy_file_private(
            limits_dir / "first-token-calibration.json",
            host_dir / "first-token-calibration.json",
        )
        _advance_entry(calibrate_entry, attempt, rel, now=now)

    for router_host in router_hosts:
        router_entry = stages.get(key("router-start", router_host))
        if router_entry is None or router_entry.get("status") != PASSED:
            continue
        router_json = directory / router_entry["directory"] / "router.json"
        if router_json.is_file():
            router_doc = stage_run.read_json(router_json)
            router_doc["fleet_sha256"] = file_digest(limits_dir / "fleet.json")
            router_doc["engines"] = {
                role: dict(engines_meta[role]["engine_identity"]) for role in engine_roles
            }
            replace_private(router_json, (json.dumps(router_doc, indent=2) + "\n").encode())

    runner = deployment.runner()
    dry_run = Run(runner, inputs, None, DEPLOY_GRAPH.order(), dry=True)
    dry_run.record = record
    dry_run._key(record, salt)

    order = DEPLOY_GRAPH.order()
    discover_idx = order.index("discover")
    for stage_idx, stage_name in enumerate(order):
        spec = DEPLOY_GRAPH.stages[stage_name]
        try:
            instances = dry_run.instances_of(spec)
        except (ValueError, KeyError, OSError):
            continue
        for instance in instances:
            stage_key = key(stage_name, instance)
            entry = stages.get(stage_key)
            if entry is None or entry.get("status") != PASSED:
                continue
            for fact in spec.produces:
                if fact in (entry.get("products") or {}):
                    dry_run.values[key(fact, instance)] = entry["products"][fact]
            entry["definition"] = DEPLOY_GRAPH.definition(spec.name)
            if stage_idx < discover_idx:
                continue
            attempt_dir = directory / entry["directory"]
            live = {
                (directory / rel_live).resolve()
                for rel_live in (entry.get("live_outputs") or ())
                if isinstance(rel_live, str)
            }
            entry["outputs"] = dry_run.outputs(attempt_dir, live)
            entry["input_digests"] = _recompute_digests(
                dry_run, spec, instance, entry.get("input_digests") or {}, disc_input
            )
            if live_check:
                entry["observed_at"] = {
                    fact: runner.clock()
                    for fact in spec.produces
                    if DEPLOY_GRAPH.facts[fact].kind == LIVE and (stage_key, fact) in observed_live
                }
            else:
                entry["observed_at"] = {}

    record["narwhal_version"] = __version__
    record["revision"] = runner.revision
    record["graph_sha256"] = DEPLOY_GRAPH.digest()
    record["updated_at"] = now
    run_record.write(directory, record)
    if unlink_marker:
        (directory / "roll" / ssh_rollout.PROMOTED_FILE).unlink(missing_ok=True)
    return True


@contextlib.contextmanager
def preview_promoted_rollout(
    deployment: stage_run.Deployment,
    inputs: Mapping[str, Input],
) -> Iterator[Path]:
    """Yield a temporary run directory with a promoted rollout adopted for `deploy plan`."""
    directory = deployment.directory
    if _load_promoted(directory) is None:
        yield directory
        return
    with tempfile.TemporaryDirectory(prefix="narwhal-roll-plan-") as temp:
        preview = Path(temp) / "run"
        shutil.copytree(directory, preview, symlinks=False)
        original = deployment.directory
        deployment.directory = preview
        try:
            adopt_promoted_rollout(deployment, inputs, live_check=False, unlink_marker=False)
            yield preview
        finally:
            deployment.directory = original
