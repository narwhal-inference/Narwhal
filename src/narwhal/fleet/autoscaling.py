"""Shared elastic autoscaling state store, stabilization planner, and failover-safe actions."""

from __future__ import annotations

import asyncio
import json
import math
import time
import urllib.parse
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from ..deployment.launch_engine import engine_set
from ..deployment.spec.autoscaling import AutoscalingSettings
from ..files import replace_private
from . import actions, record
from .routers import STATE_PATH, RouterClient

AUTOSCALING_STATE_SCHEMA = "narwhal.autoscaling-state"
AUTOSCALING_STATE_VERSION = 1
AUTOSCALING_STATE_FILE = "autoscaling-state.json"

PrimaryResolver = Callable[[], Awaitable[tuple[str, RouterClient] | None]]


@dataclass(frozen=True)
class InFlightScale:
    """Persisted metadata for an in-progress scale-out or scale-in operation."""

    direction: str
    engine: str
    role: str
    mode: str
    started_generation: int
    started_holder: str
    phase: str
    pod_name: str = ""
    statefulset: str = ""
    shape: str = ""
    target_replicas: int | None = None
    desired_total: int | None = None
    active_before: int | None = None
    engine_entry: dict[str, Any] = field(default_factory=dict)
    started_at: str = ""
    replacement_flip: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize this in-flight scale record to a JSON-compatible dictionary."""
        return {
            "direction": self.direction,
            "engine": self.engine,
            "role": self.role,
            "mode": self.mode,
            "started_generation": self.started_generation,
            "started_holder": self.started_holder,
            "phase": self.phase,
            "pod_name": self.pod_name,
            "statefulset": self.statefulset,
            "shape": self.shape,
            "target_replicas": self.target_replicas,
            "desired_total": self.desired_total,
            "active_before": self.active_before,
            "engine_entry": dict(self.engine_entry),
            "started_at": self.started_at,
            "replacement_flip": self.replacement_flip,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> InFlightScale:
        """Deserialize an `InFlightScale` record from a JSON mapping."""
        entry = raw.get("engine_entry")
        target_replicas = raw.get("target_replicas")
        desired_total = raw.get("desired_total")
        active_before = raw.get("active_before")
        return cls(
            direction=str(raw.get("direction") or ""),
            engine=str(raw.get("engine") or ""),
            role=str(raw.get("role") or ""),
            mode=str(raw.get("mode") or ""),
            started_generation=int(raw.get("started_generation") or 0),
            started_holder=str(raw.get("started_holder") or ""),
            phase=str(raw.get("phase") or ""),
            pod_name=str(raw.get("pod_name") or ""),
            statefulset=str(raw.get("statefulset") or ""),
            shape=str(raw.get("shape") or ""),
            target_replicas=(
                int(target_replicas)
                if isinstance(target_replicas, int) and not isinstance(target_replicas, bool)
                else None
            ),
            desired_total=(
                int(desired_total)
                if isinstance(desired_total, int) and not isinstance(desired_total, bool)
                else None
            ),
            active_before=(
                int(active_before)
                if isinstance(active_before, int) and not isinstance(active_before, bool)
                else None
            ),
            engine_entry=dict(entry) if isinstance(entry, Mapping) else {},
            started_at=str(raw.get("started_at") or ""),
            replacement_flip=bool(raw.get("replacement_flip", False)),
        )


@dataclass
class AutoscalingState:
    """Persisted hysteresis and in-flight operation state for one fleet autoscaler."""

    scale_down_since: float | None = None
    in_flight: InFlightScale | None = None
    last_action: str = "hold"
    last_action_time: str = ""
    last_generation: int = 0
    last_holder: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize this autoscaling state to a JSON-compatible dictionary."""
        return {
            "scale_down_since": self.scale_down_since,
            "in_flight": self.in_flight.to_dict() if self.in_flight is not None else None,
            "last_action": self.last_action,
            "last_action_time": self.last_action_time,
            "last_generation": self.last_generation,
            "last_holder": self.last_holder,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> AutoscalingState:
        """Deserialize an `AutoscalingState` from a JSON mapping."""
        since = raw.get("scale_down_since")
        in_flight_raw = raw.get("in_flight")
        return cls(
            scale_down_since=(
                float(since)
                if isinstance(since, int | float) and not isinstance(since, bool)
                else None
            ),
            in_flight=(
                InFlightScale.from_dict(in_flight_raw)
                if isinstance(in_flight_raw, Mapping)
                else None
            ),
            last_action=str(raw.get("last_action") or "hold"),
            last_action_time=str(raw.get("last_action_time") or ""),
            last_generation=int(raw.get("last_generation") or 0),
            last_holder=str(raw.get("last_holder") or ""),
        )


class AutoscalingStore:
    """Owner-only JSON state store persisting autoscaling stabilization and in-flight ops."""

    def __init__(self, run_directory: Path) -> None:
        self.run_directory = run_directory
        self.path = run_directory / record.DIRECTORY / AUTOSCALING_STATE_FILE

    def load(self) -> AutoscalingState:
        """Load persisted autoscaling state, or return fresh defaults when absent."""
        if not self.path.is_file():
            return AutoscalingState()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return AutoscalingState()
        if not isinstance(raw, Mapping):
            return AutoscalingState()
        state = raw.get("state")
        if not isinstance(state, Mapping):
            return AutoscalingState()
        return AutoscalingState.from_dict(state)

    def save(self, state: AutoscalingState) -> Path:
        """Persist `state` atomically to the private autoscaling state file."""
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        document = {
            "schema": AUTOSCALING_STATE_SCHEMA,
            "schema_version": AUTOSCALING_STATE_VERSION,
            "state": state.to_dict(),
        }
        replace_private(self.path, json.dumps(document, indent=2, sort_keys=True) + "\n")
        return self.path


@dataclass(frozen=True)
class ScalePlan:
    """Computed scaling decision for one autoscaling reconciliation cycle."""

    action: str
    active_total: int
    desired_total: int
    floor: int
    ceiling: int
    delta: int
    reason: str
    stabilization_remaining_s: float = 0.0


def utc_now() -> str:
    """Return the current UTC timestamp formatted in ISO 8601 seconds."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def desired_engine_count(
    state: Mapping[str, Any],
    settings: AutoscalingSettings,
    *,
    active_total: int,
    pinned_total: int,
) -> int:
    """Derive unclamped desired active engine count from router `/narwhal/state` metrics."""
    snap = state.get("autoscaling")
    if isinstance(snap, Mapping):
        raw_desired = snap.get("desired_total")
        if (
            snap.get("enabled")
            and isinstance(raw_desired, int)
            and not isinstance(raw_desired, bool)
            and raw_desired > 0
        ):
            return raw_desired
        work = snap.get("p01_aggregate_work")
        if (
            isinstance(work, int | float)
            and not isinstance(work, bool)
            and math.isfinite(float(work))
            and float(work) > 0.0
        ):
            swing_work = max(0.0, float(work) - pinned_total * settings.target_utilization)
            return pinned_total + math.ceil(swing_work / settings.target_utilization - 1e-9)
    load = state.get("load")
    if isinstance(load, Mapping) and load:
        pools = state.get("pools")
        total_load = 0.0
        has_value = False
        for pool_name, raw_val in load.items():
            if not (
                isinstance(raw_val, int | float)
                and not isinstance(raw_val, bool)
                and math.isfinite(float(raw_val))
            ):
                continue
            has_value = True
            weight = 1
            if (
                isinstance(pools, Mapping)
                and isinstance(pools.get(pool_name), Sequence)
                and not isinstance(pools.get(pool_name), str | bytes)
            ):
                weight = len(pools[pool_name])
            total_load += max(0.0, float(raw_val)) * weight
        if has_value:
            return math.ceil(total_load / settings.target_utilization - 1e-9)
    return active_total


def plan_scale_step(
    state: Mapping[str, Any],
    settings: AutoscalingSettings,
    *,
    active_total: int,
    pinned_total: int,
    min_prefill: int,
    min_decode: int,
    now: float,
    tracker: AutoscalingState,
    available_ceiling: int | None = None,
    pinned_prefill: int = 0,
    pinned_decode: int = 0,
) -> tuple[ScalePlan, float | None]:
    """Compute a clamped scaling decision honoring role floors and stabilization hysteresis."""
    floor = max(
        2,
        settings.min_engines,
        min_prefill + min_decode,
        pinned_total,
        pinned_decode + min_prefill,
        pinned_prefill + min_decode,
    )
    max_bound = settings.max_engines
    if available_ceiling is not None:
        max_bound = min(max_bound, max(floor, available_ceiling))
    ceiling = max(floor, max_bound)
    raw_desired = desired_engine_count(
        state, settings, active_total=active_total, pinned_total=pinned_total
    )
    desired_total = max(floor, min(ceiling, raw_desired))

    if active_total < floor:
        return (
            ScalePlan(
                action="scale_out",
                active_total=active_total,
                desired_total=desired_total,
                floor=floor,
                ceiling=ceiling,
                delta=desired_total - active_total,
                reason="below_min_engines",
            ),
            None,
        )
    if desired_total > active_total:
        return (
            ScalePlan(
                action="scale_out",
                active_total=active_total,
                desired_total=desired_total,
                floor=floor,
                ceiling=ceiling,
                delta=desired_total - active_total,
                reason="demand_above_target",
            ),
            None,
        )
    if desired_total < active_total:
        since = tracker.scale_down_since
        if since is None:
            if settings.scale_down_stabilization_s <= 0.0:
                return (
                    ScalePlan(
                        action="scale_in",
                        active_total=active_total,
                        desired_total=desired_total,
                        floor=floor,
                        ceiling=ceiling,
                        delta=desired_total - active_total,
                        reason="demand_below_target",
                    ),
                    now,
                )
            return (
                ScalePlan(
                    action="stabilizing",
                    active_total=active_total,
                    desired_total=desired_total,
                    floor=floor,
                    ceiling=ceiling,
                    delta=0,
                    reason="scale_down_stabilization",
                    stabilization_remaining_s=round(settings.scale_down_stabilization_s, 3),
                ),
                now,
            )
        if now < since:
            since = now
        elapsed = now - since
        if elapsed < settings.scale_down_stabilization_s:
            return (
                ScalePlan(
                    action="stabilizing",
                    active_total=active_total,
                    desired_total=desired_total,
                    floor=floor,
                    ceiling=ceiling,
                    delta=0,
                    reason="scale_down_stabilization",
                    stabilization_remaining_s=round(
                        settings.scale_down_stabilization_s - elapsed, 3
                    ),
                ),
                since,
            )
        return (
            ScalePlan(
                action="scale_in",
                active_total=active_total,
                desired_total=desired_total,
                floor=floor,
                ceiling=ceiling,
                delta=desired_total - active_total,
                reason="demand_below_target",
            ),
            since,
        )
    return (
        ScalePlan(
            action="hold",
            active_total=active_total,
            desired_total=desired_total,
            floor=floor,
            ceiling=ceiling,
            delta=0,
            reason="within_target",
        ),
        None,
    )


def engine_ordinal(iid: str) -> int:
    """Extract the numeric engine ordinal from an engine ID such as `n3`."""
    digits = "".join(ch for ch in iid if ch.isdigit())
    return int(digits) if digits else 0


def engine_shapes(
    fleet_engines: Sequence[Mapping[str, Any]],
    *,
    gpus_by_role: Mapping[str, int] | None = None,
) -> dict[str, tuple[str, str, str]]:
    """Map each engine ID to `(shape, statefulset, pod_name)` matching mixed-shape naming."""
    counts: dict[str, int] = {}
    role_to_iid: dict[str, str] = {}
    for index, entry in enumerate(fleet_engines, start=1):
        iid = str(entry.get("iid") or "")
        ordinal = engine_ordinal(iid) or index
        role = f"engine-{ordinal}"
        role_to_iid[role] = iid
        if gpus_by_role and role in gpus_by_role:
            counts[role] = int(gpus_by_role[role])
            continue
        hw = entry.get("hardware")
        if isinstance(hw, Mapping) and isinstance(hw.get("accelerators_per_engine"), int):
            counts[role] = int(hw["accelerators_per_engine"])
    if len(counts) == len(fleet_engines) and counts:
        ordered_roles = [f"engine-{n}" for n in range(1, len(counts) + 1)]
        if set(counts) == set(ordered_roles):
            pods = engine_set.engine_pods(counts)
            return {
                role_to_iid[role]: (
                    pod.group if pod.group is not None else f"gpu{pod.gpus}",
                    pod.statefulset,
                    pod.pod_name,
                )
                for role, pod in pods.items()
            }
    result: dict[str, tuple[str, str, str]] = {}
    for index, entry in enumerate(fleet_engines, start=1):
        iid = str(entry.get("iid") or "")
        ordinal = engine_ordinal(iid) or index
        role = f"engine-{ordinal}"
        hw = entry.get("hardware")
        gpus = (
            int(hw["accelerators_per_engine"])
            if isinstance(hw, Mapping) and isinstance(hw.get("accelerators_per_engine"), int)
            else 1
        )
        result[iid] = (f"gpu{gpus}", engine_set.STATEFULSET, role)
    return result


def select_scale_in_victim(
    member_rows: Sequence[Mapping[str, Any]],
    fleet_engines: Sequence[Mapping[str, Any]],
    *,
    swing_shapes: Sequence[str],
    shape_map: Mapping[str, tuple[str, str, str]],
    min_prefill: int,
    min_decode: int,
    prefer_highest_ordinal: bool = False,
    allowed_iids: Collection[str] | None = None,
) -> dict[str, Any] | None:
    """Select one active unpinned engine to drain while keeping `min_prefill` and `min_decode`."""
    active_rows = [
        row
        for row in member_rows
        if row.get("state") == "active" and not row.get("leaving") and not row.get("draining")
    ]
    if len(active_rows) - 1 < min_prefill + min_decode:
        return None
    by_iid = {str(entry.get("iid")): dict(entry) for entry in fleet_engines if entry.get("iid")}
    allowed_shapes = set(swing_shapes)
    allowed_ids = set(allowed_iids) if allowed_iids is not None else None
    prefill_count = sum(1 for row in active_rows if row.get("role") == "prefill")
    decode_count = sum(1 for row in active_rows if row.get("role") == "decode")
    unpinned_prefill = sum(
        1
        for row in active_rows
        if row.get("role") == "prefill" and not by_iid.get(str(row["engine"]), {}).get("pin")
    )
    unpinned_decode = sum(
        1
        for row in active_rows
        if row.get("role") == "decode" and not by_iid.get(str(row["engine"]), {}).get("pin")
    )

    candidates: list[tuple[Mapping[str, Any], dict[str, Any], str, bool]] = []
    for row in active_rows:
        iid = str(row["engine"])
        if allowed_ids is not None and iid not in allowed_ids:
            continue
        entry = by_iid.get(iid, {"iid": iid, "role": row.get("role", "decode")})
        if entry.get("pin"):
            continue
        shape = shape_map.get(iid, ("", "", ""))[0]
        if allowed_shapes and shape not in allowed_shapes:
            continue
        role = str(row.get("role") or "decode")
        if role == "prefill":
            surplus = prefill_count > min_prefill
            other_can_takeover = unpinned_decode > 0 and decode_count > min_decode
        elif role == "decode":
            surplus = decode_count > min_decode
            other_can_takeover = unpinned_prefill > 0 and prefill_count > min_prefill
        else:
            surplus = True
            other_can_takeover = False
        if not surplus and not other_can_takeover:
            continue
        candidates.append((row, entry, shape, surplus))
    if not candidates:
        return None

    if prefer_highest_ordinal:
        candidates.sort(
            key=lambda item: (0 if item[3] else 1, -engine_ordinal(str(item[0]["engine"])))
        )
        chosen_row, chosen_entry, _, surplus = candidates[0]
        return {
            **chosen_entry,
            "iid": str(chosen_row["engine"]),
            "role": chosen_row.get("role"),
            "needs_replacement_flip": not surplus,
        }

    def rank(item: tuple[Mapping[str, Any], dict[str, Any], str, bool]) -> tuple[int, int]:
        row, _, _, surplus = item
        role = str(row.get("role") or "decode")
        if role == "prefill" and surplus:
            tier = 0
        elif role == "decode" and surplus:
            tier = 1
        else:
            tier = 2
        return (tier, -engine_ordinal(str(row["engine"])))

    candidates.sort(key=rank)
    chosen_row, chosen_entry, _, surplus = candidates[0]
    return {
        **chosen_entry,
        "iid": str(chosen_row["engine"]),
        "role": chosen_row.get("role"),
        "needs_replacement_flip": not surplus,
    }


SCALE_IN_PATH = f"{actions.MEMBERSHIP_PATH}/scale-in"


async def failover_safe_remove(
    open_primary: PrimaryResolver,
    iid: str,
    *,
    started_generation: int,
    started_holder: str,
    deadline_s: float | None = 300.0,
    timeout_s: float = 300.0,
    poll_s: float = 0.5,
    replacement_flip: bool = False,
) -> dict[str, Any]:
    """Drain and remove `iid` on the Lease-holding primary, resuming cleanly across failover."""
    started = time.monotonic()
    end = started + timeout_s
    last_error = f"no router holds the lease while removing {iid}"
    failover_detected = False
    while True:
        resolved = await open_primary()
        if resolved is None:
            if time.monotonic() >= end:
                return {
                    "outcome": actions.FAILED,
                    "engine": iid,
                    "left": False,
                    "failover_detected": failover_detected,
                    "error": last_error,
                }
            await asyncio.sleep(min(poll_s, max(0.0, end - time.monotonic())))
            continue
        holder, client = resolved
        if started_holder and holder != started_holder:
            failover_detected = True
        try:
            async with client:
                step_deadline = min(end, time.monotonic() + actions.READ_SECONDS)
                membership = await actions._read(client, actions.MEMBERSHIP_PATH, step_deadline)
                lifecycle = await actions._read(client, actions.LIFECYCLE_PATH, step_deadline)
                generation = int(membership.get("generation") or 0)
                if generation < started_generation:
                    last_error = (
                        f"router {holder} reports membership generation {generation}, "
                        f"below preserved generation {started_generation}"
                    )
                elif actions._left_membership(membership, iid):
                    active_count = len(membership.get("engines") or [])
                    return {
                        "outcome": actions.OK,
                        "engine": iid,
                        "left": True,
                        "router": client.url,
                        "holder": holder,
                        "generation": generation,
                        "active_engines": active_count,
                        "failover_detected": failover_detected,
                        "error": None,
                    }
                else:
                    record = (lifecycle.get("engines") or {}).get(iid) or {}
                    state = str(record.get("state") or "")
                    leaving = set(membership.get("leaving") or [])
                    if state == "blocked":
                        return {
                            "outcome": actions.REFUSED,
                            "engine": iid,
                            "left": False,
                            "router": client.url,
                            "holder": holder,
                            "generation": generation,
                            "failover_detected": failover_detected,
                            "error": str(record.get("error") or f"{iid} blocked while leaving"),
                        }
                    if state == "deadline_exceeded":
                        return {
                            "outcome": actions.DEGRADED,
                            "engine": iid,
                            "left": False,
                            "router": client.url,
                            "holder": holder,
                            "generation": generation,
                            "failover_detected": failover_detected,
                            "error": str(record.get("error") or f"{iid} passed its drain deadline"),
                        }
                    if iid not in leaving and state != "draining":
                        if replacement_flip:
                            payload: dict[str, Any] = {"engine": iid}
                            if deadline_s is not None:
                                payload["deadline_s"] = deadline_s
                            response = await client.act(
                                "POST",
                                SCALE_IN_PATH,
                                step_deadline,
                                json=payload,
                                timeout=max(1.0, end - time.monotonic()),
                            )
                        else:
                            path = f"{actions.MEMBERSHIP_PATH}/{urllib.parse.quote(iid, safe='')}"
                            if deadline_s is not None:
                                path = f"{path}?deadline_s={deadline_s:g}"
                            response = await client.act(
                                "DELETE",
                                path,
                                step_deadline,
                                timeout=max(1.0, end - time.monotonic()),
                            )
                        body = actions._document(response)
                        if response.status_code == 404 or (
                            response.status_code == 200 and actions._left_membership(body, iid)
                        ):
                            remaining_engines = body.get("engines")
                            active_count = (
                                len(remaining_engines)
                                if isinstance(remaining_engines, list)
                                else max(0, len(membership.get("engines") or []) - 1)
                            )
                            scale_in_meta = body.get("scale_in")
                            flipped = (
                                scale_in_meta.get("replacement_flip_iid")
                                if isinstance(scale_in_meta, Mapping)
                                else None
                            )
                            return {
                                "outcome": actions.OK,
                                "engine": iid,
                                "left": True,
                                "router": client.url,
                                "holder": holder,
                                "generation": int(body.get("generation") or generation),
                                "active_engines": active_count,
                                "failover_detected": failover_detected,
                                **({"replacement_flip_iid": flipped} if flipped else {}),
                                "error": None,
                            }
                        if response.status_code == 202:
                            last_error = f"{iid} draining on {holder}"
                        elif response.status_code == 503:
                            last_error = f"router {holder} fenced during remove of {iid}"
                        else:
                            return {
                                "outcome": actions.REFUSED,
                                "engine": iid,
                                "left": False,
                                "router": client.url,
                                "holder": holder,
                                "generation": generation,
                                "failover_detected": failover_detected,
                                "error": actions.router_error(response, iid),
                            }
                    else:
                        last_error = f"{iid} draining on {holder}"
        except (actions.FleetError, httpx.HTTPError) as exc:
            last_error = f"router {holder} unreachable during remove of {iid}: {exc}"
        if time.monotonic() >= end:
            return {
                "outcome": actions.FAILED,
                "engine": iid,
                "left": False,
                "failover_detected": failover_detected,
                "error": last_error,
            }
        await asyncio.sleep(min(poll_s, max(0.0, end - time.monotonic())))


async def failover_safe_join(
    open_primary: PrimaryResolver,
    entry: Mapping[str, Any],
    *,
    started_generation: int,
    started_holder: str,
    timeout_s: float = 300.0,
    poll_s: float = 0.5,
) -> dict[str, Any]:
    """Join or readmit `entry` on the Lease-holding primary, resuming cleanly across failover."""
    iid = str(entry["iid"])
    started = time.monotonic()
    end = started + timeout_s
    last_error = f"no router holds the lease while joining {iid}"
    failover_detected = False
    while True:
        resolved = await open_primary()
        if resolved is None:
            if time.monotonic() >= end:
                return {
                    "outcome": actions.FAILED,
                    "engine": iid,
                    "joined": False,
                    "failover_detected": failover_detected,
                    "error": last_error,
                }
            await asyncio.sleep(min(poll_s, max(0.0, end - time.monotonic())))
            continue
        holder, client = resolved
        if started_holder and holder != started_holder:
            failover_detected = True
        try:
            async with client:
                step_deadline = min(end, time.monotonic() + actions.READ_SECONDS)
                membership = await actions._read(client, actions.MEMBERSHIP_PATH, step_deadline)
                lifecycle = await actions._read(client, actions.LIFECYCLE_PATH, step_deadline)
                generation = int(membership.get("generation") or 0)
                if generation < started_generation:
                    last_error = (
                        f"router {holder} reports membership generation {generation}, "
                        f"below preserved generation {started_generation}"
                    )
                else:
                    members = {
                        str(item.get("iid"))
                        for item in (membership.get("engines") or [])
                        if isinstance(item, Mapping)
                    }
                    record = (lifecycle.get("engines") or {}).get(iid) or {}
                    state = str(record.get("state") or "")
                    if iid in members:
                        if state == "active" and record.get("accepts_new", True):
                            return {
                                "outcome": actions.OK,
                                "engine": iid,
                                "joined": True,
                                "router": client.url,
                                "holder": holder,
                                "generation": generation,
                                "active_engines": len(members),
                                "failover_detected": failover_detected,
                                "error": None,
                            }
                        if state in actions.READMITTABLE:
                            resp = await client.act(
                                "POST",
                                actions.READMIT_PATH,
                                step_deadline,
                                json={"engines": [iid]},
                                timeout=max(1.0, end - time.monotonic()),
                            )
                            if resp.status_code in (200, 202):
                                last_error = f"waiting for readmitted {iid} on {holder}"
                            elif resp.status_code == 503:
                                last_error = f"router {holder} fenced during readmit of {iid}"
                            else:
                                return {
                                    "outcome": actions.REFUSED,
                                    "engine": iid,
                                    "joined": False,
                                    "router": client.url,
                                    "holder": holder,
                                    "generation": generation,
                                    "failover_detected": failover_detected,
                                    "error": actions.router_error(resp, iid),
                                }
                        else:
                            last_error = f"{iid} state is {state or 'pending'} on {holder}"
                    else:
                        resp = await client.act(
                            "POST",
                            actions.MEMBERSHIP_PATH,
                            step_deadline,
                            json=dict(entry),
                            timeout=max(1.0, end - time.monotonic()),
                        )
                        body = actions._document(resp)
                        if resp.status_code == 200:
                            body_engines = body.get("engines")
                            active_count = (
                                len(body_engines)
                                if isinstance(body_engines, list)
                                else len(members) + (0 if iid in members else 1)
                            )
                            return {
                                "outcome": actions.OK,
                                "engine": iid,
                                "joined": True,
                                "router": client.url,
                                "holder": holder,
                                "generation": int(body.get("generation") or generation),
                                "active_engines": active_count,
                                "failover_detected": failover_detected,
                                "error": None,
                            }
                        if resp.status_code == 503:
                            last_error = f"router {holder} fenced during join of {iid}"
                        else:
                            return {
                                "outcome": actions.REFUSED,
                                "engine": iid,
                                "joined": False,
                                "router": client.url,
                                "holder": holder,
                                "generation": generation,
                                "failover_detected": failover_detected,
                                "error": actions.router_error(resp, iid),
                            }
        except (actions.FleetError, httpx.HTTPError) as exc:
            last_error = f"router {holder} unreachable during join of {iid}: {exc}"
        if time.monotonic() >= end:
            return {
                "outcome": actions.FAILED,
                "engine": iid,
                "joined": False,
                "failover_detected": failover_detected,
                "error": last_error,
            }
        await asyncio.sleep(min(poll_s, max(0.0, end - time.monotonic())))


async def read_primary_view(
    open_primary: PrimaryResolver, *, timeout_s: float = actions.READ_SECONDS
) -> tuple[str, dict[str, Any]] | None:
    """Read `/narwhal/state`, `/narwhal/lifecycle`, and `/narwhal/engines` from the primary."""
    resolved = await open_primary()
    if resolved is None:
        return None
    holder, client = resolved
    async with client:
        deadline = time.monotonic() + timeout_s
        state = await actions._read(client, STATE_PATH, deadline)
        lifecycle = await actions._read(client, actions.LIFECYCLE_PATH, deadline)
        membership = await actions._read(client, actions.MEMBERSHIP_PATH, deadline)
        return holder, {
            "router": client.url,
            "state": state,
            "lifecycle": lifecycle,
            "membership": membership,
        }
