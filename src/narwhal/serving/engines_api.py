"""HTTP routes for listing, adding, and draining fleet engines."""

from __future__ import annotations

import json
import logging
import math
from typing import TYPE_CHECKING, Any

from fastapi import Body, FastAPI, Path, Query, Request
from fastapi.responses import JSONResponse, Response

from ..config.loading import read_engine_spec
from ..config.serialization import engine_row
from ..contracts import MEMBERSHIP, versioned
from ..runtime import state as handoff_state
from ..runtime.lifecycle.join import JoinOutcome, join_engine, spec_problem
from ..runtime.lifecycle.leave import begin_leave, scale_in_engine
from ..runtime.lifecycle.records import LifecycleError
from ..runtime.standby import controls_fleet
from ..scheduling.scale_in import ScaleInPlan
from .records import NOT_CONTROLLING
from .schemas import EngineSpecIn, MembershipOut, ScaleInIn

if TYPE_CHECKING:
    from ..config import EngineSpec
    from .router.routing import NarwhalRouter

log = logging.getLogger("narwhal.app")

ENGINE_SPEC_SCHEMA = {
    key: value
    for key, value in EngineSpecIn.model_json_schema(
        ref_template="#/components/schemas/{model}"
    ).items()
    if key != "$defs"
}
SCALE_IN_BODY = Body(default_factory=ScaleInIn)


def _join_row(join: JoinOutcome) -> dict[str, Any]:
    return {
        "iid": join.iid,
        "joined": join.joined,
        "checks": list(join.checks),
        "failures": list(join.failures),
    }


def _scale_in_row(plan: ScaleInPlan) -> dict[str, Any]:
    return {
        "victim_iid": plan.victim_iid,
        "victim_role": plan.victim_role.value,
        "replacement_flip_iid": plan.replacement_flip_iid,
        "drain_horizon_s": plan.drain_horizon_s,
        "eviction_cost_blocks": plan.eviction_cost_blocks,
        "reason": plan.reason,
    }


def membership_document(
    router: NarwhalRouter,
    *,
    error: str = "",
    join: JoinOutcome | None = None,
    pair: list[JoinOutcome] | None = None,
    scale_in: ScaleInPlan | None = None,
) -> dict[str, Any]:
    """Build the versioned membership document with optional error and join outcomes."""
    membership = router.membership
    return versioned(
        MEMBERSHIP,
        {
            "generation": membership.generation,
            "engines": [engine_row(spec) for spec in membership],
            "leaving": sorted(
                iid for iid, record in router.lifecycle.records.items() if record.leaving
            ),
            "error": error,
            "join": None if join is None else _join_row(join),
            "pair": None if pair is None else [_join_row(row) for row in pair],
            "scale_in": None if scale_in is None else _scale_in_row(scale_in),
        },
    )


def _reply(
    router: NarwhalRouter,
    status_code: int,
    *,
    error: str = "",
    join: JoinOutcome | None = None,
    scale_in: ScaleInPlan | None = None,
) -> Response:
    return JSONResponse(
        status_code=status_code,
        content=membership_document(router, error=error, join=join, scale_in=scale_in),
    )


def candidate_spec(body: object, label: str = "engine") -> EngineSpec | str:
    """Parse and validate a joining engine spec from `body`, or return an error message."""
    if not isinstance(body, dict):
        return "the request body must be one engine entry object"
    if "${" in json.dumps(body):
        return "engine entries sent over HTTP cannot reference environment variables"
    try:
        spec = read_engine_spec(body, label)
    except ValueError as exc:
        return str(exc)
    return spec_problem(spec) or spec


def add_engine_routes(
    app: FastAPI,
    router: NarwhalRouter,
    controlled: dict[str, Any],
    authenticated: dict[str, Any],
) -> None:
    """Add the /narwhal/engines routes to the application."""

    @app.get(
        "/narwhal/engines",
        response_model=MembershipOut,
        summary="The engine membership snapshot and its generation",
        **controlled,
    )
    async def engines() -> dict[str, Any]:
        return membership_document(router)

    @app.post(
        "/narwhal/engines",
        response_model=MembershipOut,
        summary="Validate an engine and add it to the fleet",
        dependencies=authenticated["dependencies"],
        responses={
            **authenticated["responses"],
            409: {"model": MembershipOut},
            422: {"model": MembershipOut},
            503: {"model": MembershipOut},
        },
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": ENGINE_SPEC_SCHEMA}},
            }
        },
    )
    async def join(request: Request) -> Response:
        if not controls_fleet(router):
            return _reply(router, 503, error=NOT_CONTROLLING)
        try:
            body = await request.json()
        except ValueError:
            return _reply(router, 422, error="the request body must be JSON")
        candidate = candidate_spec(body)
        if isinstance(candidate, str):
            return _reply(router, 422, error=candidate)
        async with router.lifecycle.lock:
            if not controls_fleet(router):
                return _reply(router, 503, error=NOT_CONTROLLING)
            outcome = await join_engine(router, candidate, transport=router.lifecycle_transport)
            handoff_state.persist(router)
        if outcome.joined:
            return _reply(router, 200, join=outcome)
        status = 503 if not controls_fleet(router) else 409
        return _reply(router, status, error=outcome.error, join=outcome)

    @app.post(
        "/narwhal/engines/scale-in",
        response_model=MembershipOut,
        summary="Select a low-residency engine, drain it, and remove it from the fleet",
        dependencies=authenticated["dependencies"],
        responses={
            **authenticated["responses"],
            202: {"model": MembershipOut},
            409: {"model": MembershipOut},
            503: {"model": MembershipOut},
        },
    )
    async def scale_in(action: ScaleInIn = SCALE_IN_BODY) -> Response:
        if not controls_fleet(router):
            return _reply(router, 503, error=NOT_CONTROLLING)
        if not math.isfinite(action.deadline_s) or action.deadline_s <= 0:
            router.lifecycle.membership_counts.leaves["refused"] += 1
            return _reply(router, 409, error="deadline_s must be positive")
        plan, error = await scale_in_engine(
            router,
            deadline_s=action.deadline_s,
            transport=router.lifecycle_transport,
            target_iid=action.engine,
        )
        if not controls_fleet(router):
            return _reply(
                router,
                503,
                error=error or "router control was fenced during scale-in",
                scale_in=plan,
            )
        if error:
            record = router.lifecycle.records.get(plan.victim_iid) if plan is not None else None
            status = 503 if record is not None and record.state == "blocked" else 409
            return _reply(router, status, error=error, scale_in=plan)
        if plan is None:
            return _reply(router, 409, error="no eligible engine can leave")
        if plan.victim_iid not in router.membership:
            return _reply(router, 200, scale_in=plan)
        record = router.lifecycle.records.get(plan.victim_iid)
        if record is not None and record.state == "blocked":
            return _reply(router, 503, error=record.error, scale_in=plan)
        return _reply(router, 202, scale_in=plan)

    @app.delete(
        "/narwhal/engines/{iid}",
        response_model=MembershipOut,
        summary="Drain an engine and remove it from the fleet",
        dependencies=authenticated["dependencies"],
        responses={
            **authenticated["responses"],
            202: {"model": MembershipOut},
            404: {"model": MembershipOut},
            409: {"model": MembershipOut},
            503: {"model": MembershipOut},
        },
    )
    async def leave(
        iid: str = Path(description="ID of the engine to remove"),
        deadline_s: float = Query(
            300.0,
            description=(
                "Seconds the drain may take before exceeding its deadline (must be positive)"
            ),
        ),
    ) -> Response:
        if not controls_fleet(router):
            return _reply(router, 503, error=NOT_CONTROLLING)
        if not math.isfinite(deadline_s) or deadline_s <= 0:
            router.lifecycle.membership_counts.leaves["refused"] += 1
            return _reply(router, 409, error="deadline_s must be positive")
        async with router.lifecycle.lock:
            if not controls_fleet(router):
                return _reply(router, 503, error=NOT_CONTROLLING)
            if iid not in router.membership:
                return _reply(router, 404, error=f"unknown engine: {iid}")
            try:
                record = await begin_leave(
                    router, iid, deadline_s=deadline_s, transport=router.lifecycle_transport
                )
            except LifecycleError as exc:
                return _reply(router, 409, error=str(exc))
            handoff_state.persist(router)
        if not controls_fleet(router):
            return _reply(router, 503, error="router control was fenced during the leave")
        if iid not in router.membership:
            return _reply(router, 200)
        if record.state == "blocked":
            return _reply(router, 503, error=record.error)
        return _reply(router, 202)
