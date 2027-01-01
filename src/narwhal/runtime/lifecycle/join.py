"""Validation and admission of new engines into fleet membership."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import httpx

from ...config import EngineSpec
from ...engines.attestation import normalize_url
from ...engines.builds import NEXT
from ...engines.wire import LocalFailure
from ...profiling.calibration import next_build_problem
from ...profiling.generation import AttestationMismatch, read_generation
from ...profiling.membership import check_engine_set
from ...types import Role, RoleModel
from ..standby import controls_fleet
from .readmission import validate_readmission
from .records import ValidationOutcome

if TYPE_CHECKING:
    from ...serving.router.membership import Membership
    from ...serving.router.routing import NarwhalRouter

log = logging.getLogger("narwhal.lifecycle")


@dataclass
class JoinOutcome:
    """Join attempt result with membership generation, passed checks, and errors."""

    iid: str
    joined: bool
    generation: int
    refused: str = ""
    checks: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)

    @property
    def error(self) -> str:
        """Combined refusal reason or validation failure message."""
        return self.refused or "; ".join(self.failures)


IID = re.compile(r"[A-Za-z0-9._-]+")


def spec_problem(spec: EngineSpec) -> str:
    """Validate an engine spec's ID and URLs and return any error message."""
    if not IID.fullmatch(spec.iid):
        return "iid must be nonempty and hold only letters, digits, '.', '_' and '-'"
    for name, url, schemes in (
        ("url", spec.url, ("http",)),
        ("attestation_url", spec.attestation_url, ("http", "https")),
    ):
        parts = urlsplit(url)
        if (url or name == "url") and (parts.scheme not in schemes or not parts.hostname):
            return f"{name} must be an {' or '.join(schemes)} URL with a host"
    return ""


def _same(first: str, second: str) -> bool:
    """Return True when two normalized URLs match ignoring trailing slashes."""
    return normalize_url(first).rstrip("/") == normalize_url(second).rstrip("/")


def join_refusal(router: NarwhalRouter, spec: EngineSpec) -> str:
    """Return a refusal reason if `spec` cannot join membership, or `""`."""
    cfg = router.cfg
    if problem := spec_problem(spec):
        return problem
    if cfg.engine_restart_policy == "whole_wave":
        return "engine_restart_policy whole_wave changes engines only as one managed wave"
    if cfg.engine_contract is None or cfg.contract_missing():
        return "joining an engine requires a complete engine_contract"
    if spec.iid in router.membership:
        return f"engine {spec.iid} is already a member"
    if any(_same(member.url, spec.url) for member in router.membership):
        return f"another member already serves {spec.url}"
    if spec.shared_device is not None:
        return "an engine in a shared-device group cannot join"
    if not spec.attestation_url:
        return "attestation_url is not configured"
    if any(_same(member.attestation_url, spec.attestation_url) for member in router.membership):
        return f"another member already attests at {spec.attestation_url}"
    if router.role_switch.model is RoleModel.FIXED and not spec.pin:
        return "engines with fixed roles must set pin"
    held = sorted(iid for iid, rec in router.lifecycle.records.items() if rec.state != "active")
    if held:
        return f"lifecycle action active for {', '.join(held)}"
    return ""


def pair_refusal(router: NarwhalRouter, specs: tuple[EngineSpec, EngineSpec]) -> str:
    """Return a refusal reason if two engines cannot join as a staged-build pair."""
    builds = router.builds
    if builds.next is None:
        return "a pair join needs an accepted next build"
    first, second = specs
    if first.iid == second.iid:
        return "a pair join names two different engines"
    if _same(first.url, second.url):
        return f"both engines of the pair serve {first.url}"
    if first.attestation_url and _same(first.attestation_url, second.attestation_url):
        return f"both engines of the pair attest at {first.attestation_url}"
    if {first.role, second.role} != {Role.PREFILL, Role.DECODE}:
        return "a pair join needs one prefill engine and one decode engine"
    for spec in specs:
        if spec.iid not in builds.bound:
            return f"engine {spec.iid} is not bound to the next build"
        if refusal := join_refusal(router, spec):
            return f"{spec.iid}: {refusal}"
    upgraded = [*builds.running(router.membership.specs, NEXT), *specs]
    return next_build_problem(router.cfg, builds.next, upgraded)


def _refusal(router: NarwhalRouter, specs: tuple[EngineSpec, ...]) -> str:
    if len(specs) == 2:
        return pair_refusal(router, (specs[0], specs[1]))
    return join_refusal(router, specs[0])


def _forget_candidate(router: NarwhalRouter, spec: EngineSpec) -> None:
    """Clear router state recorded for a candidate engine whose join failed."""
    if spec.iid not in router.membership:
        for table in (router.sequence_limits, router.kv_leases, router.launches):
            table.pop(spec.iid, None)
        router.builds.forget(spec.iid)
    if not any(_same(member.url, spec.url) for member in router.membership):
        router.role_switch.forget(spec.url)
        router.engines.kv.forget(spec.url)
        router.trust.forget(spec.url)


async def _attestation_problem(
    router: NarwhalRouter, spec: EngineSpec, transport: httpx.AsyncBaseTransport | None
) -> tuple[str, str]:
    try:
        evidence = await read_generation(
            router.cfg,
            spec,
            transport=transport,
            signed=True,
            alternate=router.builds.alternate(spec.iid),
        )
    except AttestationMismatch as exc:
        return f"attestation does not match the engine contract: {exc}", ""
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return f"attestation unreadable: {type(exc).__name__}: {exc}", ""
    router.record_build(spec.iid, evidence.document, spec=spec)
    return "", evidence.digest


async def join_engine(
    router: NarwhalRouter,
    spec: EngineSpec,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> JoinOutcome:
    """Validate a candidate engine and admit it to membership if all checks pass."""
    return (await _join(router, (spec,), transport))[0]


async def join_pair(
    router: NarwhalRouter,
    specs: tuple[EngineSpec, EngineSpec],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[JoinOutcome]:
    """Validate and atomically admit a prefill engine and decode engine on the next build."""
    return await _join(router, specs, transport)


async def _join(
    router: NarwhalRouter,
    specs: tuple[EngineSpec, ...],
    transport: httpx.AsyncBaseTransport | None,
) -> list[JoinOutcome]:
    manager = router.lifecycle
    current = router.membership
    counts = manager.membership_counts.joins
    if refusal := _refusal(router, specs):
        for spec in specs:
            counts["refused"] += 1
            manager._emit(
                "join_refused", iid=spec.iid, generation=current.generation, error=refusal
            )
        return [JoinOutcome(spec.iid, False, current.generation, refused=refusal) for spec in specs]
    for spec in specs:
        manager._emit("join_started", iid=spec.iid, generation=current.generation)
    outcome = ValidationOutcome()
    joined = False
    try:
        joined = await _validate_and_join(router, specs, current, outcome, transport)
    except asyncio.CancelledError:
        for spec in specs:
            outcome.fail(spec.iid, "join cancelled")
        raise
    except Exception as exc:
        log.exception("join validation of %s failed", ", ".join(spec.iid for spec in specs))
        for spec in specs:
            outcome.fail(spec.iid, f"validation raised {type(exc).__name__}: {exc}")
    finally:
        if not joined:
            for spec in specs:
                _forget_candidate(router, spec)
                counts["refused"] += 1
                manager._emit(
                    "join_refused",
                    iid=spec.iid,
                    generation=router.membership.generation,
                    error="; ".join(_failures(spec, outcome)),
                )
    generation = router.membership.generation
    if not joined:
        return [
            JoinOutcome(
                spec.iid,
                False,
                generation,
                checks=list(outcome.checks.get(spec.iid, [])),
                failures=_failures(spec, outcome),
            )
            for spec in specs
        ]
    for spec in specs:
        counts["joined"] += 1
        assigned_role = router.monitor.instances[spec.iid].role
        manager._emit(
            "joined",
            iid=spec.iid,
            generation=generation,
            process_start=outcome.starts[spec.iid],
            role=assigned_role.value,
        )
        log.info("joined %s in generation %d as %s", spec.iid, generation, assigned_role.value)
    return [
        JoinOutcome(spec.iid, True, generation, checks=list(outcome.checks.get(spec.iid, [])))
        for spec in specs
    ]


def _failures(spec: EngineSpec, outcome: ValidationOutcome) -> list[str]:
    return list(outcome.failures.get(spec.iid, [])) or [
        "; ".join(f"{iid}: {'; '.join(items)}" for iid, items in outcome.failures.items())
    ]


async def _validate_and_join(
    router: NarwhalRouter,
    specs: tuple[EngineSpec, ...],
    current: Membership,
    outcome: ValidationOutcome,
    transport: httpx.AsyncBaseTransport | None,
) -> bool:
    attested_digests: dict[str, str] = {}
    for spec in specs:
        problem, digest = await _attestation_problem(router, spec, transport)
        if problem:
            outcome.fail(spec.iid, problem)
        elif digest:
            attested_digests[spec.iid] = digest
    if not outcome.passed:
        return False
    if len(specs) == 2:
        for spec in specs:
            if router.builds.build(spec.iid) != NEXT:
                outcome.fail(spec.iid, f"{spec.iid} runs the current build, not the next one")
        if not outcome.passed:
            return False
    proposed = current.joined(*specs)
    scheduler = router.scheduler
    live = {
        iid for iid in current.ids if iid not in scheduler.ejected and iid not in scheduler.draining
    } | {spec.iid for spec in specs}
    homogeneous_reuse = (
        len(specs) == 1
        and router.cfg.engine_contract is not None
        and specs[0].shared_device is None
        and router.builds.build(specs[0].iid) != NEXT
        and all(
            router.cfg.engine_hardware(member) == router.cfg.engine_hardware(specs[0])
            for member in current
        )
        and router.profiles.is_homogeneous()
    )
    joining_iids = (
        tuple(sorted(router.profiles.cloned_ids | {specs[0].iid})) if homogeneous_reuse else ()
    )
    seeded_digests: dict[str, str] | None = None
    if homogeneous_reuse:
        seeded_digests = {
            iid: prof.generation_digest
            for iid in router.profiles.cloned_ids
            if iid not in router.profiles.unbound_cloned_ids
            and (prof := router.profiles.get(iid)) is not None
            and prof.generation_digest
        } | attested_digests
    evidence = await check_engine_set(
        router.cfg,
        proposed.specs,
        live=live,
        transport=transport,
        builds=router.builds,
        allow_homogeneous_reuse=homogeneous_reuse,
        joining_iids=joining_iids,
        attested_digests=seeded_digests,
    )
    if evidence.problems:
        for spec in specs:
            for problem in evidence.problems:
                outcome.fail(spec.iid, problem)
        return False
    validated = await validate_readmission(
        router,
        [spec.iid for spec in specs],
        wave=False,
        transport=transport,
        candidates=specs,
        profiles=evidence.profiles,
        homogeneous_reuse=homogeneous_reuse,
    )
    outcome.checks.update(validated.checks)
    outcome.starts.update(validated.starts)
    for iid, items in validated.failures.items():
        for item in items:
            outcome.fail(iid, item)
    first = specs[0].iid
    if outcome.passed and not controls_fleet(router):
        outcome.fail(first, "router control was fenced during validation")
    if outcome.passed and router.membership is not current:
        outcome.fail(first, "membership changed during validation")
    if outcome.passed and (refusal := _refusal(router, specs)):
        outcome.fail(first, refusal)
    missing = [spec.iid for spec in specs if spec.iid not in outcome.starts]
    if not outcome.passed or missing or evidence.profiles is None:
        if outcome.passed:
            outcome.fail(first, "validation recorded no process identity")
        return False
    assigned_roles: dict[str, Role] = {}
    if len(specs) == 1:
        joining_spec = specs[0]
        if (
            router.role_switch.model is not RoleModel.FIXED
            and not joining_spec.pin
            and not joining_spec.backfill
        ):
            chosen_role, role_reason = router.controller.choose_join_role(
                joining_spec, evidence.profiles.get(joining_spec.iid)
            )
            if chosen_role is not joining_spec.role:
                if router.role_switch.model is RoleModel.ENGINE:
                    switched = await router.switch_spec_role(joining_spec, chosen_role)
                    if isinstance(switched, LocalFailure):
                        outcome.fail_local(
                            joining_spec.iid, f"post-join role switch could not run: {switched}"
                        )
                        return False
                    if switched:
                        outcome.fail(
                            joining_spec.iid,
                            f"post-join role switch to {chosen_role.value} failed: {switched}",
                        )
                        return False
                    if not controls_fleet(router):
                        outcome.fail(
                            joining_spec.iid, "router control was fenced during validation"
                        )
                        return False
                    if router.membership is not current:
                        outcome.fail(joining_spec.iid, "membership changed during validation")
                        return False
                assigned_roles[joining_spec.iid] = chosen_role
            outcome.ok(joining_spec.iid, f"join_role {chosen_role.value}: {role_reason}")
    router.profiles.adopt(evidence.profiles)
    if evidence.calibration.path is not None:
        router.first_token_calibration = evidence.calibration
    router.apply_membership(proposed, roles=assigned_roles or None)
    for spec in specs:
        router.lifecycle.process_starts[spec.iid] = outcome.starts[spec.iid]
    router.control_wakeup.set()
    return True
