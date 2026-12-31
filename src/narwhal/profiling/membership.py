"""Profile and calibration checks for a proposed engine set."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

import httpx

from ..config import EngineSpec, FleetConfig
from ..engines.builds import EngineBuilds
from .calibration import CalibrationCheck, verify_calibration
from .generation import bound_profiles, generation_problem, nominal_problem, read_generation
from .store import ProfileStore


def engine_set_problem(
    store: ProfileStore,
    engines: Collection[str],
    noun: str,
    *,
    exact: bool = True,
    allow_homogeneous_reuse: bool = False,
    joining_iids: Collection[str] = (),
) -> str | None:
    """Describe missing or stale profiles for `engines`, or return None when covered."""
    missing, extra = store.engine_set_diff(engines)
    if not exact:
        extra = []
    if allow_homogeneous_reuse and missing and store.is_homogeneous():
        if joining_iids:
            exempt = set(joining_iids)
            missing = [iid for iid in missing if iid not in exempt]
        else:
            missing = []
    if not missing and not extra:
        return None
    configured = noun == "configured"
    outside = "unconfigured engines" if configured else f"engines outside the {noun} set"
    fleet = "the fleet" if configured else f"the {noun} fleet"
    detail = []
    if missing:
        detail.append(f"no profile for {', '.join(missing)}")
    if extra:
        detail.append(f"stale profiles for {outside}: {', '.join(extra)}")
    required = f"exactly the {noun} engine set" if exact else f"every engine in the {noun} set"
    return (
        "; ".join(detail) + f": run `narwhal-profile` against {fleet} first. Placement requires "
        f"a profile for {required}."
    )


async def generation_problems(
    cfg: FleetConfig,
    store: ProfileStore,
    engines: Sequence[EngineSpec],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    builds: EngineBuilds | None = None,
    allow_homogeneous_reuse: bool = False,
    joining_iids: Collection[str] = (),
    attested_digests: Mapping[str, str] | None = None,
) -> list[str]:
    """Check stored profile generations against live `engines` and return any mismatches."""
    problems: list[str] = []
    joining = set(joining_iids)
    reusable = (
        allow_homogeneous_reuse and cfg.engine_contract is not None and store.is_homogeneous()
    )
    for spec in engines:
        missing_profile = not store.profiles_for_engine(spec.iid)
        unbound_clone = spec.iid in store.unbound_cloned_ids
        if (
            reusable
            and spec.shared_device is None
            and (not joining or spec.iid in joining)
            and (missing_profile or unbound_clone)
        ):
            digest = attested_digests.get(spec.iid) if attested_digests is not None else None
            if not digest:
                try:
                    generation = await read_generation(
                        cfg,
                        spec,
                        transport=transport,
                        alternate=None if builds is None else builds.alternate(spec.iid),
                    )
                except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
                    problems.append(
                        f"{spec.iid} profile generation unreadable: {exc}. "
                        "Restart its attestation sidecar if it returns HTTP 503"
                    )
                    continue
                digest = generation.digest
            if unbound_clone and not missing_profile:
                store.rebind_cloned(spec.iid, digest)
            else:
                store.clone_homogeneous(spec.iid, generation=digest)
            continue
        if cfg.engine_contract is not None and (problem := nominal_problem(store, spec.iid)):
            problems.append(problem)
            continue
        profiles = bound_profiles(store, spec.iid)
        if not profiles:
            continue
        try:
            generation = await read_generation(
                cfg,
                spec,
                transport=transport,
                alternate=None if builds is None else builds.alternate(spec.iid),
            )
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
            problems.append(
                f"{spec.iid} profile generation unreadable: {exc}. "
                "Restart its attestation sidecar if it returns HTTP 503"
            )
            continue
        for profile in profiles:
            problem = generation_problem(spec.iid, profile.generation_digest, generation.digest)
            if problem and problem not in problems:
                problems.append(problem)
    return problems


@dataclass(frozen=True)
class EngineSetEvidence:
    """Loaded profile store, calibration verdict, and validation problems for an engine set."""

    profiles: ProfileStore | None
    calibration: CalibrationCheck
    problems: tuple[str, ...]


async def check_engine_set(
    cfg: FleetConfig,
    engines: Sequence[EngineSpec],
    *,
    live: Collection[str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    builds: EngineBuilds | None = None,
    allow_homogeneous_reuse: bool = False,
    joining_iids: Collection[str] = (),
    attested_digests: Mapping[str, str] | None = None,
) -> EngineSetEvidence:
    """Validate profiles, generations, and calibration for a proposed `engines` set."""
    ids = [spec.iid for spec in engines]
    try:
        store = ProfileStore(cfg.profiles_path)
    except (OSError, ValueError) as exc:
        return EngineSetEvidence(
            None,
            CalibrationCheck("uncalibrated"),
            (f"profile store {cfg.profiles_path} is unreadable: {exc}",),
        )
    problems: list[str] = []
    reusable = (
        allow_homogeneous_reuse and cfg.engine_contract is not None and store.is_homogeneous()
    )
    if problem := engine_set_problem(
        store,
        ids,
        "proposed",
        exact=False,
        allow_homogeneous_reuse=reusable,
        joining_iids=joining_iids,
    ):
        problems.append(problem)
    checked = [spec for spec in engines if live is None or spec.iid in live]
    problems.extend(
        await generation_problems(
            cfg,
            store,
            checked,
            transport=transport,
            builds=builds,
            allow_homogeneous_reuse=reusable,
            joining_iids=joining_iids,
            attested_digests=attested_digests,
        )
    )
    if reusable:
        checked_ids = {spec.iid for spec in checked}
        joining = set(joining_iids)
        for spec in engines:
            if (
                spec.iid not in checked_ids
                and spec.shared_device is None
                and (not joining or spec.iid in joining)
                and not store.profiles_for_engine(spec.iid)
            ):
                digest = attested_digests.get(spec.iid, "") if attested_digests is not None else ""
                store.clone_homogeneous(spec.iid, generation=digest)
    incremental = tuple(sorted(set(joining_iids) | store.cloned_ids)) if reusable else ()
    try:
        calibration = await verify_calibration(
            cfg,
            engines=engines,
            live=live,
            transport=transport,
            builds=builds,
            incremental_join_iids=incremental,
        )
    except Exception as exc:
        calibration = CalibrationCheck(
            "rejected", problems=(f"calibration check failed: {type(exc).__name__}: {exc}",)
        )
    if calibration.status == "rejected":
        problems.extend(calibration.problems)
    return EngineSetEvidence(store, calibration, tuple(problems))
