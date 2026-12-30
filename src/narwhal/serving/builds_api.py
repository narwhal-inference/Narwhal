"""HTTP routes for engine build contracts and next-build pair joins."""

from __future__ import annotations

import asyncio
import errno
import json
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response

from narwhal.files import replace_private

from ..config import EngineSpec
from ..engines.attestation import read_contract
from ..profiling import calibration as calibration_module
from ..profiling.store import ProfileStore, measured_evidence
from ..runtime import state as handoff_state
from ..runtime.lifecycle.builds import (
    accept_build,
    builds_document,
    engines_problem,
    promote_build,
    withdraw_build,
)
from ..runtime.lifecycle.join import JoinOutcome, join_pair
from ..runtime.lifecycle.records import LifecycleError
from ..runtime.standby import controls_fleet
from .engines_api import candidate_spec, membership_document
from .schemas import (
    EngineBuildEvidenceIn,
    EngineBuildIn,
    EngineBuildsOut,
    EnginePairIn,
    EngineSpecIn,
    MembershipOut,
)

if TYPE_CHECKING:
    from .router.routing import NarwhalRouter

NOT_CONTROLLING = "this router does not control the fleet"


def _reply(router: NarwhalRouter, status_code: int, error: str = "") -> Response:
    return JSONResponse(status_code=status_code, content=builds_document(router, error=error))


def _pair_reply(
    router: NarwhalRouter,
    status_code: int,
    error: str = "",
    pair: list[JoinOutcome] | None = None,
) -> Response:
    return JSONResponse(
        status_code=status_code, content=membership_document(router, error=error, pair=pair)
    )


def _pair_entry(entry: EngineSpecIn, role: str) -> EngineSpec | str:
    """Validate one engine entry for a pair join, or return an error message."""
    raw = entry.model_dump(exclude_unset=True)
    if raw.get("role", role) != role:
        return f"{role}.role is {raw['role']}; leave it unset or set it to {role}"
    return candidate_spec({**raw, "role": role}, role)


def _samples_path(profiles_path: Path) -> Path:
    """Return the companion `.samples.json` path for `profiles_path`."""
    return profiles_path.with_suffix(".samples.json")


def _validate_calibration_payload(doc: dict[str, Any]) -> None:
    """Validate calibration document schema, version, and build entries."""
    if doc.get("schema") != calibration_module.SCHEMA or doc.get("schema_version") != 1:
        raise ValueError("calibration has an unknown schema or version")
    if doc.get("status") != "complete":
        raise ValueError("calibration status must be complete")
    builds = doc.get(calibration_module.BUILDS)
    if builds is not None:
        if not isinstance(builds, dict):
            raise ValueError("calibration builds must be a JSON object")
        for fp, entry in builds.items():
            if not isinstance(entry, dict):
                raise ValueError(f"calibration builds.{fp} must be a JSON object")
            if entry.get("schema") != calibration_module.SCHEMA or entry.get("schema_version") != 1:
                raise ValueError(f"calibration builds.{fp} has an unknown schema or version")
            if entry.get("status") != "complete":
                raise ValueError(f"calibration builds.{fp} status must be complete")


def _prepare_evidence_payload(
    profiles: dict[str, Any],
    profiles_samples: dict[str, Any],
    calibration: dict[str, Any] | None,
) -> tuple[bytes, bytes, bytes | None, ProfileStore]:
    """Serialize and validate uploaded build evidence before writing files."""
    profiles_bytes = (json.dumps(profiles, indent=2, allow_nan=False) + "\n").encode()
    samples_bytes = (json.dumps(profiles_samples, indent=2, allow_nan=False) + "\n").encode()
    cal_bytes = (
        (json.dumps(calibration, indent=2, allow_nan=False) + "\n").encode()
        if calibration is not None
        else None
    )
    if calibration is not None:
        _validate_calibration_payload(calibration)
    with tempfile.TemporaryDirectory(prefix="narwhal-evidence-") as temp:
        tmp_profiles = Path(temp) / "profiles.json"
        tmp_samples = _samples_path(tmp_profiles)
        tmp_profiles.write_bytes(profiles_bytes)
        tmp_samples.write_bytes(samples_bytes)
        loaded = ProfileStore(tmp_profiles)
        _, problems = measured_evidence(tmp_samples)
        if problems:
            raise ValueError("; ".join(str(problem) for problem in problems))
    return profiles_bytes, samples_bytes, cal_bytes, loaded


def _write_evidence_files(
    router: NarwhalRouter,
    profiles_bytes: bytes,
    samples_bytes: bytes,
    cal_bytes: bytes | None,
) -> Path:
    """Write validated build evidence to disk, falling back to the router state dir if read-only."""
    cfg = router.cfg
    target_profiles = cfg.profiles_path
    target_cal = cfg.first_token_calibration_path
    if target_profiles is not None:
        try:
            replace_private(target_profiles, profiles_bytes)
            replace_private(_samples_path(target_profiles), samples_bytes)
            if cal_bytes is not None and target_cal is not None:
                replace_private(target_cal, cal_bytes)
            return target_profiles
        except OSError as exc:
            if exc.errno not in (errno.EROFS, errno.EACCES, errno.EPERM):
                raise
    base = (
        cfg.state_path.parent if cfg.state_path is not None else Path(tempfile.gettempdir())
    ) / "engine-build-evidence"
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    written_profiles = base / "profiles.json"
    replace_private(written_profiles, profiles_bytes)
    replace_private(_samples_path(written_profiles), samples_bytes)
    cfg.profiles_path = written_profiles
    if cal_bytes is not None:
        written_cal = base / "first-token-calibration.json"
        replace_private(written_cal, cal_bytes)
        cfg.first_token_calibration_path = written_cal
    elif target_cal is not None and target_cal.is_file():
        written_cal = base / "first-token-calibration.json"
        replace_private(written_cal, target_cal.read_bytes())
        cfg.first_token_calibration_path = written_cal
    return written_profiles


def add_build_routes(
    app: FastAPI,
    router: NarwhalRouter,
    controlled: dict[str, Any],
    authenticated: dict[str, Any],
) -> None:
    """Add the /narwhal/engine-builds routes to the application."""
    responses = {
        **authenticated["responses"],
        409: {"model": EngineBuildsOut},
        503: {"model": EngineBuildsOut},
    }
    changed = {
        "response_model": EngineBuildsOut,
        "dependencies": authenticated["dependencies"],
        "responses": responses,
    }

    async def change(action: Callable[[], None]) -> Response:
        if not controls_fleet(router):
            return _reply(router, 503, NOT_CONTROLLING)
        async with router.lifecycle.lock:
            if not controls_fleet(router):
                return _reply(router, 503, NOT_CONTROLLING)
            try:
                action()
            except LifecycleError as exc:
                return _reply(router, 409, str(exc))
            handoff_state.persist(router)
        return _reply(router, 200)

    @app.get(
        "/narwhal/engine-builds",
        response_model=EngineBuildsOut,
        summary="Accepted engine builds and the build of each member",
        **controlled,
    )
    async def builds() -> dict[str, Any]:
        return builds_document(router)

    @app.put("/narwhal/engine-builds", summary="Accept the next engine build", **changed)
    async def accept(body: EngineBuildIn) -> Response:
        try:
            contract = read_contract(body.contract, "contract")
        except ValueError as exc:
            return _reply(router, 422, str(exc))
        if problem := engines_problem(body.engines):
            return _reply(router, 422, problem)
        return await change(lambda: accept_build(router, contract, body.engines))

    @app.post(
        "/narwhal/engine-builds/promote",
        summary="Make the next engine build the current one",
        **changed,
    )
    async def promote() -> Response:
        return await change(lambda: promote_build(router))

    @app.delete("/narwhal/engine-builds", summary="Withdraw the next engine build", **changed)
    async def withdraw() -> Response:
        return await change(lambda: withdraw_build(router))

    @app.post(
        "/narwhal/engine-builds/pair",
        response_model=MembershipOut,
        summary="Validate a prefill and a decode engine of the next build and add both",
        dependencies=authenticated["dependencies"],
        responses={
            **authenticated["responses"],
            409: {"model": MembershipOut},
            503: {"model": MembershipOut},
        },
    )
    async def pair(body: EnginePairIn) -> Response:
        if not controls_fleet(router):
            return _pair_reply(router, 503, NOT_CONTROLLING)
        prefill = _pair_entry(body.prefill, "prefill")
        if isinstance(prefill, str):
            return _pair_reply(router, 422, prefill)
        decode = _pair_entry(body.decode, "decode")
        if isinstance(decode, str):
            return _pair_reply(router, 422, decode)
        async with router.lifecycle.lock:
            if not controls_fleet(router):
                return _pair_reply(router, 503, NOT_CONTROLLING)
            outcomes = await join_pair(
                router, (prefill, decode), transport=router.lifecycle_transport
            )
            handoff_state.persist(router)
        if all(outcome.joined for outcome in outcomes):
            return _pair_reply(router, 200, pair=outcomes)
        status = 503 if not controls_fleet(router) else 409
        error = "; ".join(dict.fromkeys(outcome.error for outcome in outcomes if outcome.error))
        return _pair_reply(router, status, error, outcomes)

    @app.put(
        "/narwhal/engine-builds/evidence",
        response_model=EngineBuildsOut,
        summary="Update profile and calibration evidence for engine builds",
        dependencies=authenticated["dependencies"],
        responses={
            **authenticated["responses"],
            422: {"model": EngineBuildsOut},
            503: {"model": EngineBuildsOut},
        },
    )
    async def evidence(body: EngineBuildEvidenceIn) -> Response:
        """Validate and install updated profile and calibration evidence on this router."""
        try:
            profiles_bytes, samples_bytes, cal_bytes, loaded = await asyncio.to_thread(
                _prepare_evidence_payload,
                body.profiles,
                body.profiles_samples,
                body.calibration,
            )
        except (ValueError, TypeError, OSError) as exc:
            return _reply(router, 422, str(exc))
        async with router.lifecycle.lock:
            try:
                written = await asyncio.to_thread(
                    _write_evidence_files, router, profiles_bytes, samples_bytes, cal_bytes
                )
            except OSError as exc:
                return _reply(router, 503, f"failed to store engine build evidence: {exc}")
            router.profiles.adopt(loaded)
            router.profiles.path = written
            router.checked_engines = ()
            router.checked_exact = False
        return _reply(router, 200)
