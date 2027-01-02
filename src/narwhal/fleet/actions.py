"""Router lifecycle and membership actions for `narwhal fleet`."""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..config.loading import read_engine_spec
from ..config.serialization import engine_row
from ..dev.watch import _engine_order
from ..redaction import credential_name
from .routers import STATE_PATH, NoController, RouterClient, refusal

VERBS = ("status", "drain", "readmit", "join", "remove", "reset")
IID = re.compile(r"[A-Za-z0-9._-]+")
LIFECYCLE_PATH = "/narwhal/lifecycle"
DRAIN_PATH = "/narwhal/lifecycle/drain"
READMIT_PATH = "/narwhal/lifecycle/readmit"
MEMBERSHIP_PATH = "/narwhal/engines"
BUILDS_PATH = "/narwhal/engine-builds"
PAIR_JOIN_PATH = "/narwhal/engine-builds/pair"
PROMOTE_BUILD_PATH = "/narwhal/engine-builds/promote"
READMIT_WAVE = "https://docs.narwhal-inference.com/operate/restart-engines/#readmit-the-wave"
READY_PATH = "/ready"
STANDING_BY = "shadowing"
READ_SECONDS = 10.0
POLL_SECONDS = 1.0
READMITTABLE = ("drained", "blocked")
DRAINED = ("drained", "deadline_exceeded")
OK = "ok"
DEGRADED = "degraded"
REFUSED = "refused"
FAILED = "failed"
REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class FleetError(Exception):
    """Exception raised when a router control read fails or returns unusable JSON."""

    pass


@dataclass(frozen=True)
class DrainTick:
    """Live drain polling snapshot with in-flight request count and deadline countdown."""

    engines: tuple[str, ...]
    state: str
    in_flight: int
    elapsed_s: float
    remaining_s: float | None
    deadline_s: float | None


@dataclass(frozen=True)
class StepProgress:
    """Live step state for a running `narwhal fleet` lifecycle or restart operation."""

    step: str
    target: str
    state: str
    detail: str = ""
    completed: int = 0
    total: int = 0


DrainTickCallback = Callable[[DrainTick], None]
ProgressCallback = Callable[[StepProgress], None]


def _build_drain_tick(
    lifecycle_doc: Mapping[str, Any],
    engines: Sequence[str],
    *,
    started: float,
    deadline_s: float | None,
    timeout_s: float,
    default_state: str = "draining",
) -> DrainTick:
    """Extract `in_flight` request count, elapsed seconds, and remaining deadline from lifecycle."""
    elapsed_s = max(0.0, time.monotonic() - started)
    wall_now = time.time()
    in_flight = 0
    deadlines: list[float] = []
    states: list[str] = []
    by_engine = lifecycle_doc.get("engines") or {}
    for iid in engines:
        record = by_engine.get(iid)
        if not isinstance(record, Mapping):
            continue
        resident = record.get("resident")
        if isinstance(resident, Mapping):
            in_flight += int(resident.get("prefill") or 0) + int(resident.get("decode") or 0)
        in_flight += int(record.get("pending_handoffs") or 0)
        raw_deadline = record.get("deadline_at")
        if (
            isinstance(raw_deadline, int | float)
            and not isinstance(raw_deadline, bool)
            and math.isfinite(float(raw_deadline))
        ):
            deadlines.append(float(raw_deadline))
        if record.get("state"):
            states.append(str(record["state"]))
    budget_s = float(deadline_s) if deadline_s is not None else min(timeout_s, 300.0)
    if deadlines:
        remaining = max(0.0, max(deadlines) - wall_now)
        total_deadline = (
            float(deadline_s) if deadline_s is not None else max(budget_s, elapsed_s + remaining)
        )
    else:
        total_deadline = budget_s
        remaining = max(0.0, budget_s - elapsed_s)
    active_state = states[0] if states else default_state
    if "draining" in states:
        active_state = "draining"
    return DrainTick(
        engines=tuple(engines),
        state=active_state,
        in_flight=in_flight,
        elapsed_s=round(elapsed_s, 3),
        remaining_s=round(remaining, 3),
        deadline_s=round(total_deadline, 3),
    )


def _document(response: httpx.Response) -> dict[str, Any]:
    """Parse `response` as a JSON object, or return `{}` when unavailable."""
    try:
        document = response.json()
    except ValueError:
        return {}
    return document if isinstance(document, dict) else {}


def router_error(response: httpx.Response, iid: str | None = None) -> str:
    """Extract the refusal reason and any failed engine checks from `response`."""
    document = _document(response)
    error = document.get("error")
    if isinstance(error, dict):
        return refusal(response)
    parts = [error] if isinstance(error, str) and error else []
    engines = document.get("engines")
    engine = engines.get(iid) if iid and isinstance(engines, dict) else None
    if isinstance(engine, dict):
        if engine.get("error"):
            parts.append(str(engine["error"]))
        if engine.get("checks"):
            parts.append("passed checks: " + ", ".join(map(str, engine["checks"])))
    join = document.get("join")
    if isinstance(join, dict) and join.get("failures"):
        failures = [str(item) for item in join["failures"]]
        if parts == ["; ".join(failures)]:
            parts = []
        parts.append("failed checks: " + ", ".join(failures))
    pair = document.get("pair")
    if isinstance(pair, list):
        for entry in pair:
            if isinstance(entry, dict) and entry.get("failures"):
                member = entry.get("iid") or "engine"
                parts.append(f"{member} failed checks: " + ", ".join(map(str, entry["failures"])))
    detail = document.get("detail")
    if not parts and detail is not None:
        parts.append(detail if isinstance(detail, str) else json.dumps(detail)[:500])
    return "; ".join(parts) or f"HTTP {response.status_code}"


async def _read(client: RouterClient, path: str, deadline: float) -> dict[str, Any]:
    """Fetch `path` from the primary router and return its JSON payload."""
    try:
        response = await client.read(path, deadline)
    except httpx.HTTPError as error:
        raise FleetError(f"no router answered {path}: {type(error).__name__}: {error}") from None
    if response.status_code == 503:
        raise FleetError(f"no router controls the fleet: {refusal(response)}")
    if response.status_code != 200:
        raise FleetError(f"router {client.url} answered {path} with HTTP {response.status_code}")
    document = _document(response)
    if not document:
        raise FleetError(f"router {client.url} answered {path} with no JSON object")
    return document


async def view(client: RouterClient, deadline: float) -> dict[str, Any]:
    """Fetch state, lifecycle, and membership payloads from the primary router."""
    state = await _read(client, STATE_PATH, deadline)
    lifecycle = await _read(client, LIFECYCLE_PATH, deadline)
    membership = await _read(client, MEMBERSHIP_PATH, deadline)
    return {"router": client.url, "state": state, "lifecycle": lifecycle, "membership": membership}


def engine_rows(found: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Build membership rows with role, lifecycle state, and placement flags per engine."""
    state, lifecycle = found["state"], found["lifecycle"]
    membership = found["membership"]
    pools = state.get("pools") or {}
    builds = (state.get("membership") or {}).get("builds")
    leaving = set(membership.get("leaving") or [])
    rows = []
    for entry in membership.get("engines") or []:
        iid = str(entry.get("iid"))
        record = (lifecycle.get("engines") or {}).get(iid) or {}
        rows.append(
            {
                "engine": iid,
                "role": next(
                    (role for role in ("prefill", "decode") if iid in pools.get(role, [])), None
                )
                or entry.get("role"),
                "state": record.get("state", "active"),
                "accepts_new": bool(record.get("accepts_new", iid not in state.get("ejected", []))),
                "ejected": iid in (state.get("ejected") or []),
                "draining": iid in (state.get("draining") or []),
                "quarantined": iid in (state.get("quarantined") or []),
                "leaving": iid in leaving,
                "build": builds.get(iid) if isinstance(builds, dict) else None,
                "error": record.get("error") or None,
                "relaunch": bool(record.get("relaunch")),
            }
        )
    return rows


def differences(
    found: Mapping[str, Any], fleet_engines: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """Find engines whose live membership or lifecycle state differs from `fleet_engines`."""
    rows = {row["engine"]: row for row in engine_rows(found)}
    configured = [str(entry.get("iid")) for entry in fleet_engines]
    found_rows: list[dict[str, Any]] = []
    for iid in configured:
        row = rows.get(iid)
        if row is None:
            found_rows.append({"engine": iid, "difference": "not_a_member"})
        elif row["state"] != "active":
            found_rows.append(
                {
                    "engine": iid,
                    "difference": row["state"],
                    "error": row["error"],
                    **({"relaunch": True} if row["relaunch"] else {}),
                }
            )
        elif row["ejected"]:
            found_rows.append({"engine": iid, "difference": "ejected", "error": row["error"]})
        elif row["quarantined"]:
            found_rows.append({"engine": iid, "difference": "quarantined", "error": row["error"]})
    found_rows += [
        {"engine": iid, "difference": "not_in_fleet_file"} for iid in rows if iid not in configured
    ]
    return found_rows


def _lease(found: Mapping[str, Any]) -> dict[str, Any]:
    """Extract the lease router, epoch, and holder from a router view."""
    ha = found["state"].get("ha") or {}
    return {"router": found["router"], "epoch": ha.get("epoch"), "holder": ha.get("holder")}


async def status(
    client: RouterClient,
    fleet_engines: Sequence[Mapping[str, Any]] | None,
    *,
    timeout_s: float,
) -> dict[str, Any]:
    """Query router readiness, lease state, membership, and differences from the fleet file."""
    limit_s = min(timeout_s, READ_SECONDS)

    async def controlled() -> dict[str, Any] | FleetError:
        try:
            return await view(client, time.monotonic() + limit_s)
        except FleetError as error:
            return error

    answers, found = await asyncio.gather(client.each(READY_PATH, limit_s), controlled())
    routers = []
    for url, response in answers:
        body = _document(response) if response is not None else {}
        routers.append(
            {
                "url": url,
                "answered": response is not None,
                "ready": response is not None and response.status_code == 200,
                "control_ready": bool(body.get("control_ready")),
                "reason": body.get("reason") or (None if response is not None else "no answer"),
            }
        )
    document: dict[str, Any] = {"action": "status", "routers": routers}
    if isinstance(found, FleetError):
        return {**document, "router": None, "outcome": FAILED, "error": str(found)}
    rows = engine_rows(found)
    membership = found["membership"]
    document |= {
        "router": found["router"],
        "lease": _lease(found),
        "wave": wave_status(found["lifecycle"]),
        "membership": {"generation": membership.get("generation"), "engines": rows},
        "differences": None if fleet_engines is None else differences(found, fleet_engines),
    }
    raw_cordoned = found["state"].get("cordoned")
    if raw_cordoned:
        live_ids = {str(row["engine"]) for row in rows if row.get("engine")}
        cordoned_rows: list[dict[str, Any]] = []
        if isinstance(raw_cordoned, Mapping):
            for key, val in raw_cordoned.items():
                iid = str(key).strip()
                if iid and iid not in live_ids:
                    cordoned_rows.append(
                        {"iid": iid, **(dict(val) if isinstance(val, Mapping) else {})}
                    )
        elif isinstance(raw_cordoned, list | tuple):
            for entry in raw_cordoned:
                if isinstance(entry, str):
                    iid = entry.strip()
                    if iid and iid not in live_ids:
                        cordoned_rows.append({"iid": iid})
                elif isinstance(entry, Mapping):
                    iid = str(entry.get("iid") or entry.get("engine") or "").strip()
                    if iid and iid not in live_ids:
                        cordoned_rows.append({"iid": iid, **dict(entry)})
        if cordoned_rows:
            cordoned_rows.sort(key=lambda item: _engine_order(str(item.get("iid") or "")))
            document["cordoned"] = cordoned_rows
    raw_auto = found["state"].get("autoscaling")
    if isinstance(raw_auto, Mapping) and (
        raw_auto.get("enabled")
        or raw_auto.get("transition")
        or raw_auto.get("in_flight")
        or raw_auto.get("stabilization_remaining_s")
    ):
        ha_info = found["state"].get("ha") if isinstance(found["state"].get("ha"), Mapping) else {}
        document["autoscaling"] = {
            **dict(raw_auto),
            **(
                {"lease_holder": ha_info["holder"]}
                if ha_info.get("holder") and not raw_auto.get("lease_holder")
                else {}
            ),
        }
    holder = next((row for row in routers if row["url"] == found["router"]), None)
    problems = []
    if holder is not None and not holder["ready"]:
        problems.append(
            f"the lease holder {holder['url']} is not ready: {holder['reason'] or 'no reason'}"
        )
    elif document["wave"]["active"]:
        wave_id = document["wave"]["id"]
        label = f" {wave_id}" if wave_id else ""
        problems.append(f"whole-wave restart{label} is active")
    others = [row for row in routers if row is not holder]
    if holder is not None and others and not any(_standing_by(row) for row in others):
        problems.append(
            "no router stands by to take over: "
            + "; ".join(f"{row['url']} is {row['reason'] or 'not shadowing'}" for row in others)
        )
    problem = "; ".join(problems) or None
    degraded = bool(document["differences"]) or problem is not None
    return {**document, "outcome": DEGRADED if degraded else OK, "error": problem}


def _standing_by(router: Mapping[str, Any]) -> bool:
    """Return True when `router` answered `/ready` as a shadowing standby."""
    return bool(router["answered"]) and not router["ready"] and router["reason"] == STANDING_BY


def _engine_state(found: Mapping[str, Any] | None, iid: str) -> dict[str, Any] | None:
    """Return the membership row for `iid` from `found`, or None if absent."""
    if found is None:
        return None
    return next((row for row in engine_rows(found) if row["engine"] == iid), None)


async def _try_view(client: RouterClient, deadline: float) -> dict[str, Any] | None:
    """Fetch the primary router view, or return None if the read fails."""
    try:
        return await view(client, deadline)
    except FleetError:
        return None


async def _send_document(
    client: RouterClient,
    method: str,
    path: str,
    body: Mapping[str, Any],
    *,
    timeout_s: float,
    iid: str,
    members: Sequence[str] = (),
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Send one lifecycle or membership request and return its change record and response body."""
    change: dict[str, Any] = {"engine": iid, "path": path, "body": dict(body)}
    deadline = time.monotonic() + min(timeout_s, READ_SECONDS)
    try:
        response = await client.act(method, path, deadline, json=dict(body), timeout=timeout_s)
    except NoController as error:
        return (
            {**change, "outcome": FAILED, "router": None, "status": None, "error": str(error)},
            {},
        )
    except httpx.HTTPError as error:
        message = f"router {client.url} {path} failed: {type(error).__name__}: {error}"
        return (
            {**change, "outcome": FAILED, "router": client.url, "status": None, "error": message},
            {},
        )
    change |= {"router": client.url, "status": response.status_code}
    document = _document(response)
    if response.status_code in (200, 202):
        return {**change, "outcome": OK, "error": None}, document
    reasons = {member: router_error(response, member) for member in members}
    reason = "; ".join(f"{m}: {r}" for m, r in reasons.items()) or router_error(response, iid)
    router = document.get("router")
    controls = isinstance(router, dict) and router.get("controls_fleet") is True
    if response.status_code == 503 and not controls:
        reason = (
            f"router {client.url} no longer controls the fleet ({reason}); the request was "
            "sent to no other router, so run the command again"
        )
        reasons = {}
    return (
        {
            **change,
            "outcome": REFUSED,
            "error": reason,
            **({"reasons": reasons} if reasons else {}),
        },
        document,
    )


async def _send(
    client: RouterClient,
    method: str,
    path: str,
    body: Mapping[str, Any],
    *,
    timeout_s: float,
    iid: str,
    members: Sequence[str] = (),
) -> dict[str, Any]:
    """Send one lifecycle or membership request and return its change record."""
    change, _ = await _send_document(
        client, method, path, body, timeout_s=timeout_s, iid=iid, members=members
    )
    return change


def _name_members(change: dict[str, Any], found: Mapping[str, Any] | None) -> dict[str, Any]:
    """Append current fleet engine IDs to a refusal when the target engine is unknown."""
    if change["outcome"] != REFUSED or found is None:
        return change
    members = [row["engine"] for row in engine_rows(found)]
    if change["engine"] in members:
        return change
    return {**change, "error": f"{change['error']}; the fleet's engines are {', '.join(members)}"}


def _worst(outcomes: Sequence[str]) -> str:
    """Return the most severe outcome label in `outcomes`, or `ok` when empty."""
    order = (OK, DEGRADED, REFUSED, FAILED)
    return max(outcomes, key=order.index, default=OK)


async def drain(
    client: RouterClient,
    engines: Sequence[str],
    *,
    wave: bool = False,
    restart: bool = False,
    deadline_s: float | None,
    wait: bool,
    timeout_s: float,
    poll_s: float | None = None,
    on_progress: ProgressCallback | None = None,
    on_drain_tick: DrainTickCallback | None = None,
) -> dict[str, Any]:
    """Drain the named engines or the entire wave from placement."""
    if wave and engines:
        raise ValueError("drain --wave takes no engine ID")
    if not wave and not engines:
        raise ValueError("drain needs an engine ID or --wave")
    interval_s = POLL_SECONDS if poll_s is None else poll_s
    if wave:
        return await _drain_wave(
            client,
            deadline_s=deadline_s,
            wait=wait,
            timeout_s=timeout_s,
            poll_s=interval_s,
            on_progress=on_progress,
            on_drain_tick=on_drain_tick,
        )
    target_label = ", ".join(engines)
    if on_progress is not None:
        on_progress(
            StepProgress(
                "drain",
                target_label,
                "running",
                "sending drain request",
                0,
                2 if wait else 1,
            )
        )
    read = time.monotonic() + min(timeout_s, READ_SECONDS)
    before = await _try_view(client, read)
    body: dict[str, Any] = {"restart": restart}
    if deadline_s is not None:
        body["deadline_s"] = deadline_s
    if restart and before is not None and (before["lifecycle"].get("wave") or {}).get("active"):
        cause = "a whole-wave restart is active; finish it with narwhal fleet drain --wave"
        changes = [
            {
                "action": "drain",
                "engine": iid,
                "path": DRAIN_PATH,
                "body": {"engines": [iid], **body},
                "router": before["router"],
                "status": 409,
                "outcome": REFUSED,
                "error": cause,
                "before": _engine_state(before, iid),
            }
            for iid in engines
        ]
        document, _ = await _finish(client, "drain", engines, changes, timeout_s)
        return document
    changes = []
    rows = engine_rows(before) if before is not None else []
    lifecycle_engines = (before["lifecycle"].get("engines") or {}) if before is not None else {}
    blocked_wait: list[str] = []
    retry_deadline_engines: set[str] = set()
    for iid in engines:
        prior = _engine_state(before, iid)
        prior_rec = lifecycle_engines.get(iid) or {}
        others_busy = any(item["engine"] != iid and item["state"] != "active" for item in rows)
        if (
            restart
            and before is not None
            and prior is not None
            and not others_busy
            and prior["state"] == "blocked"
            and (
                prior_rec.get("old_process_start") is not None
                or not prior_rec.get("restart_required")
            )
        ):
            change: dict[str, Any] = {
                "action": "drain",
                "engine": iid,
                "path": DRAIN_PATH,
                "body": {"engines": [iid], **body},
                "router": before["router"],
                "status": 200,
                "outcome": OK,
                "error": None,
                "before": prior,
                "reason": "already blocked",
            }
            blocked_wait.append(iid)
        elif (
            restart
            and before is not None
            and prior is not None
            and not others_busy
            and (
                prior["state"] == "drained"
                or (
                    prior["state"] in ("draining", "deadline_exceeded")
                    and prior_rec.get("old_process_start") is not None
                )
            )
        ):
            change = {
                "action": "drain",
                "engine": iid,
                "path": DRAIN_PATH,
                "body": {"engines": [iid], **body},
                "router": before["router"],
                "status": 200,
                "outcome": OK,
                "error": None,
                "before": prior,
                **({"reason": "already drained"} if prior["state"] == "drained" else {}),
            }
            if prior["state"] == "deadline_exceeded":
                retry_deadline_engines.add(iid)
        else:
            change = await _send(
                client,
                "POST",
                DRAIN_PATH,
                {"engines": [iid], **body},
                timeout_s=timeout_s,
                iid=iid,
            )
            change = _name_members({"action": "drain", **change, "before": prior}, before)
        changes.append(change)
        if change["outcome"] != OK:
            break
    changes += [
        {"action": "drain", "engine": iid, "outcome": "not_sent", "error": None}
        for iid in engines[len(changes) :]
    ]
    drained = [
        c["engine"] for c in changes if c["outcome"] == OK and c["engine"] not in blocked_wait
    ]
    if wait and blocked_wait:
        if on_progress is not None:
            on_progress(
                StepProgress("wait", target_label, "running", "waiting for resident work", 1, 2)
            )
        wait_limit = min(timeout_s, deadline_s if deadline_s is not None else 300.0)
        quiesced = await _wait_quiescent(
            client,
            blocked_wait,
            wait_limit,
            interval_s,
            deadline_s=deadline_s,
            on_drain_tick=on_drain_tick,
        )
        for change in changes:
            last = quiesced.get(change["engine"])
            if last is None:
                continue
            change["waited"] = last
            if not last.get("quiescent"):
                change["outcome"] = FAILED
                change["error"] = (
                    f"{change['engine']} still has resident requests or pending handoffs "
                    f"after {wait_limit:g} s" + (f": {last['error']}" if last.get("error") else "")
                )
    if wait and drained:
        if on_progress is not None:
            on_progress(
                StepProgress("wait", target_label, "running", "draining in-flight requests", 1, 2)
            )
        retry_window = (
            min(timeout_s, deadline_s if deadline_s is not None else 300.0)
            if retry_deadline_engines
            else None
        )
        waited = await _wait_drained(
            client,
            drained,
            timeout_s,
            interval_s,
            ready_to_stop=restart,
            retry_deadline_s=retry_window,
            deadline_s=deadline_s,
            on_drain_tick=on_drain_tick,
        )
        for change in changes:
            last = waited.get(change["engine"])
            if last is None:
                continue
            change["waited"] = last
            if last["state"] == "deadline_exceeded":
                change["outcome"] = DEGRADED
                change["error"] = f"{change['engine']} passed its drain deadline: {last['error']}"
            elif last["state"] == "drained" and restart and not last.get("ready_to_stop", True):
                change["outcome"] = FAILED
                change["error"] = (
                    f"{change['engine']} was drained but not ready to stop after {timeout_s:g} s"
                )
            elif last["state"] != "drained":
                change["outcome"] = FAILED
                change["error"] = (
                    f"{change['engine']} was {last['state'] or 'unread'} after {timeout_s:g} s"
                    + (f": {last['error']}" if last["error"] else "")
                )
    document, _ = await _finish(client, "drain", engines, changes, timeout_s)
    if on_progress is not None:
        total_steps = 2 if wait else 1
        on_progress(
            StepProgress(
                "drain",
                target_label,
                str(document["outcome"]),
                "",
                total_steps,
                total_steps,
            )
        )
    return document


async def _drain_wave(
    client: RouterClient,
    *,
    deadline_s: float | None,
    wait: bool,
    timeout_s: float,
    poll_s: float,
    on_progress: ProgressCallback | None = None,
    on_drain_tick: DrainTickCallback | None = None,
) -> dict[str, Any]:
    """Drain every member engine together as one whole-wave restart."""
    if on_progress is not None:
        on_progress(
            StepProgress(
                "drain", "wave", "running", "starting whole-wave drain", 0, 2 if wait else 1
            )
        )
    read = time.monotonic() + min(timeout_s, READ_SECONDS)
    before = await _try_view(client, read)
    members = (
        sorted((row["engine"] for row in engine_rows(before)), key=_engine_order)
        if before is not None
        else []
    )
    body: dict[str, Any] = {"wave": True}
    if deadline_s is not None:
        body["deadline_s"] = deadline_s
    change, sent_doc = await _send_document(
        client,
        "POST",
        DRAIN_PATH,
        body,
        timeout_s=timeout_s,
        iid=members[0] if members else "wave",
        members=members,
    )
    reasons = change.pop("reasons", {})
    if not members and change["outcome"] == OK:
        members = wave_members(sent_doc)
    if not members:
        changes = [{"action": "drain", **change, "engine": "wave", "wave": []}]
    else:
        changes = []
        for member in members:
            record = {"action": "drain", **change, "engine": member, "wave": list(members)}
            record["before"] = _engine_state(before, member)
            if reasons:
                record["error"] = reasons.get(member)
            elif member != members[0]:
                record["error"] = None
            changes.append(record)
    if wait and all(item["outcome"] == OK for item in changes):
        if on_progress is not None:
            on_progress(StepProgress("wait", "wave", "running", "waiting for wave to drain", 1, 2))
        ready, waited = await _wait_wave(
            client,
            members,
            timeout_s,
            poll_s,
            deadline_s=deadline_s,
            on_drain_tick=on_drain_tick,
        )
        if not members:
            real = sorted((iid for iid in waited if iid != "wave"), key=_engine_order)
            if real:
                members = real
                changes = [
                    {"action": "drain", **change, "engine": member, "wave": list(members)}
                    for member in members
                ]
        degraded = any(w["state"] in ("deadline_exceeded", "blocked") for w in waited.values())
        all_drained = bool(waited) and all(w["state"] == "drained" for w in waited.values())
        for item in changes:
            last = waited.get(item["engine"])
            if last is None:
                continue
            item["waited"] = last
            if last["state"] == "deadline_exceeded":
                item["outcome"] = DEGRADED
                detail = f": {last['error']}" if last["error"] else ""
                item["error"] = f"{item['engine']} passed its drain deadline{detail}"
            elif last["state"] == "blocked":
                item["outcome"] = DEGRADED
                detail = f": {last['error']}" if last["error"] else ""
                item["error"] = f"{item['engine']} is blocked{detail}"
            elif not ready and not degraded:
                if last["state"] == "drained" and not all_drained:
                    item["outcome"] = OK
                    item["error"] = None
                    continue
                item["outcome"] = FAILED
                detail = f": {last['error']}" if last["error"] else ""
                if last["state"] == "drained":
                    item["error"] = f"the wave was not ready to stop after {timeout_s:g} s{detail}"
                else:
                    item["error"] = (
                        f"{item['engine']} was {last['state'] or 'unread'} after "
                        f"{timeout_s:g} s{detail}"
                    )
    document, _ = await _finish(client, "drain", members, changes, timeout_s)
    if on_progress is not None:
        total_steps = 2 if wait else 1
        on_progress(
            StepProgress("drain", "wave", str(document["outcome"]), "", total_steps, total_steps)
        )
    return {**document, "wave": True}


async def _wait_wave(
    client: RouterClient,
    engines: Sequence[str],
    timeout_s: float,
    poll_s: float,
    *,
    deadline_s: float | None = None,
    on_drain_tick: DrainTickCallback | None = None,
) -> tuple[bool, dict[str, dict[str, Any]]]:
    """Poll lifecycle state until the wave is ready to stop, hits a blocker, or times out."""
    started = time.monotonic()
    end = started + timeout_s
    last: dict[str, dict[str, Any]] = {}
    while True:
        reason = ""
        ready = False
        try:
            current = await _read(client, LIFECYCLE_PATH, min(end, time.monotonic() + READ_SECONDS))
        except FleetError as error:
            current, reason = {}, str(error)
        else:
            ready = bool((current.get("wave") or {}).get("ready_to_stop"))
        targets = list(engines) or wave_members(current) or ["wave"]
        if on_drain_tick is not None:
            on_drain_tick(
                _build_drain_tick(
                    current,
                    targets,
                    started=started,
                    deadline_s=deadline_s,
                    timeout_s=timeout_s,
                )
            )
        for iid in targets:
            record = (current.get("engines") or {}).get(iid) or {}
            last[iid] = {
                "state": record.get("state"),
                "ready_to_stop": bool(record.get("ready_to_stop")),
                "waited_s": round(time.monotonic() - started, 3),
                "error": record.get("error") or reason or None,
            }
        terminal = ready or any(
            last[iid]["state"] in ("deadline_exceeded", "blocked") for iid in targets
        )
        if terminal or time.monotonic() >= end:
            return ready, last
        await asyncio.sleep(min(poll_s, max(end - time.monotonic(), 0.0)))


async def _wait_quiescent(
    client: RouterClient,
    engines: Sequence[str],
    timeout_s: float,
    poll_s: float = POLL_SECONDS,
    *,
    deadline_s: float | None = None,
    on_drain_tick: DrainTickCallback | None = None,
) -> dict[str, dict[str, Any]]:
    """Poll lifecycle state until blocked engines finish active work and handoffs or time out."""
    started = time.monotonic()
    end = started + timeout_s
    last: dict[str, dict[str, Any]] = {}
    while True:
        reason = ""
        try:
            lifecycle = await _read(
                client, LIFECYCLE_PATH, min(end, time.monotonic() + READ_SECONDS)
            )
        except FleetError as error:
            lifecycle, reason = {}, str(error)
        if on_drain_tick is not None:
            on_drain_tick(
                _build_drain_tick(
                    lifecycle,
                    engines,
                    started=started,
                    deadline_s=deadline_s,
                    timeout_s=timeout_s,
                    default_state="blocked",
                )
            )
        for iid in engines:
            record = (lifecycle.get("engines") or {}).get(iid) or {}
            resident = record.get("resident") or {}
            active = int(resident.get("prefill") or 0) + int(resident.get("decode") or 0)
            pending = int(record.get("pending_handoffs") or 0)
            last[iid] = {
                "state": record.get("state"),
                "quiescent": not reason and active == 0 and pending == 0,
                "waited_s": round(time.monotonic() - started, 3),
                "error": record.get("error") or reason or None,
            }
        if all(last[iid]["quiescent"] for iid in engines) or time.monotonic() >= end:
            return last
        await asyncio.sleep(min(poll_s, max(end - time.monotonic(), 0.0)))


async def _wait_drained(
    client: RouterClient,
    engines: Sequence[str],
    timeout_s: float,
    poll_s: float = POLL_SECONDS,
    *,
    ready_to_stop: bool = False,
    retry_deadline_s: float | None = None,
    deadline_s: float | None = None,
    on_drain_tick: DrainTickCallback | None = None,
) -> dict[str, dict[str, Any]]:
    """Poll lifecycle state until `engines` finish draining, fail a deadline, or time out."""
    started = time.monotonic()
    end = started + timeout_s
    retry_end = started + retry_deadline_s if retry_deadline_s is not None else None
    last: dict[str, dict[str, Any]] = {}
    while True:
        reason = ""
        try:
            lifecycle = await _read(
                client, LIFECYCLE_PATH, min(end, time.monotonic() + READ_SECONDS)
            )
        except FleetError as error:
            lifecycle, reason = {}, str(error)
        if on_drain_tick is not None:
            on_drain_tick(
                _build_drain_tick(
                    lifecycle,
                    engines,
                    started=started,
                    deadline_s=deadline_s,
                    timeout_s=timeout_s,
                )
            )
        for iid in engines:
            record = (lifecycle.get("engines") or {}).get(iid) or {}
            last[iid] = {
                "state": record.get("state"),
                "ready_to_stop": bool(record.get("ready_to_stop", True)),
                "waited_s": round(time.monotonic() - started, 3),
                "error": record.get("error") or reason or None,
            }
        now = time.monotonic()
        allow_overdue_wait = retry_end is not None and now < retry_end
        if (
            all(
                (not allow_overdue_wait and last[iid]["state"] == "deadline_exceeded")
                or last[iid]["state"] == "blocked"
                or (
                    last[iid]["state"] == "drained"
                    and (not ready_to_stop or bool(last[iid]["ready_to_stop"]))
                )
                for iid in engines
            )
            or now >= end
        ):
            return last
        await asyncio.sleep(min(poll_s, max(end - now, 0.0)))


def wave_status(lifecycle: Mapping[str, Any]) -> dict[str, Any]:
    """Extract wave restart ID, active flag, members, and stop readiness from `lifecycle`."""
    wave = lifecycle.get("wave") or {}
    active = bool(wave.get("active"))
    return {
        "id": str(wave.get("id") or "") if active else "",
        "active": active,
        "members": wave_members(lifecycle) if active else [],
        "ready_to_stop": bool(wave.get("ready_to_stop")) if active else False,
    }


def wave_members(lifecycle: Mapping[str, Any]) -> list[str]:
    """Return sorted engine IDs participating in an active whole-wave restart."""
    wave = lifecycle.get("wave") or {}
    if not wave.get("active"):
        return []
    return sorted(
        (
            iid
            for iid, engine in (lifecycle.get("engines") or {}).items()
            if engine.get("wave_id") == wave.get("id")
        ),
        key=_engine_order,
    )


async def lifecycle(client: RouterClient, deadline: float) -> dict[str, Any]:
    """Fetch `/narwhal/lifecycle` from the primary router."""
    return await _read(client, LIFECYCLE_PATH, deadline)


async def engine_builds(client: RouterClient, deadline: float) -> dict[str, Any]:
    """Fetch `/narwhal/engine-builds` from the primary router."""
    return await _read(client, BUILDS_PATH, deadline)


async def _act_document(
    client: RouterClient,
    action: str,
    method: str,
    path: str,
    body: Mapping[str, Any] | None,
    *,
    timeout_s: float,
    iid: str | None = None,
) -> dict[str, Any]:
    """Send one build or membership mutation and return its action document."""
    deadline = time.monotonic() + min(timeout_s, READ_SECONDS)
    options: dict[str, Any] = {"timeout": timeout_s}
    if body is not None:
        options["json"] = dict(body)
    try:
        response = await client.act(method, path, deadline, **options)
    except NoController as error:
        return {
            "action": action,
            "router": None,
            "status": None,
            "outcome": FAILED,
            "document": {},
            "error": str(error),
        }
    except httpx.HTTPError as error:
        message = f"router {client.url} {path} failed: {type(error).__name__}: {error}"
        return {
            "action": action,
            "router": client.url,
            "status": None,
            "outcome": FAILED,
            "document": {},
            "error": message,
        }
    document = _document(response)
    if response.status_code in (200, 202):
        return {
            "action": action,
            "router": client.url,
            "status": response.status_code,
            "outcome": OK,
            "document": document,
            "error": None,
        }
    return {
        "action": action,
        "router": client.url,
        "status": response.status_code,
        "outcome": REFUSED,
        "document": document,
        "error": router_error(response, iid),
    }


async def accept_build(
    client: RouterClient,
    contract: Mapping[str, Any],
    engines: Sequence[str],
    *,
    timeout_s: float,
) -> dict[str, Any]:
    """Register a next engine build contract for the named engines on the primary router."""
    return await _act_document(
        client,
        "accept_build",
        "PUT",
        BUILDS_PATH,
        {"contract": dict(contract), "engines": list(engines)},
        timeout_s=timeout_s,
    )


async def promote_build(client: RouterClient, *, timeout_s: float) -> dict[str, Any]:
    """Promote the accepted next engine build to the current build."""
    return await _act_document(
        client, "promote_build", "POST", PROMOTE_BUILD_PATH, None, timeout_s=timeout_s
    )


async def withdraw_build(client: RouterClient, *, timeout_s: float) -> dict[str, Any]:
    """Withdraw the accepted next engine build."""
    return await _act_document(
        client, "withdraw_build", "DELETE", BUILDS_PATH, None, timeout_s=timeout_s
    )


async def join_engine(
    client: RouterClient, entry: Mapping[str, Any], *, timeout_s: float
) -> dict[str, Any]:
    """Submit an engine entry to join membership on the primary router."""
    iid = str(entry.get("iid") or "")
    return await _act_document(
        client, "join", "POST", MEMBERSHIP_PATH, entry, timeout_s=timeout_s, iid=iid or None
    )


async def join_pair(
    client: RouterClient,
    prefill: Mapping[str, Any],
    decode: Mapping[str, Any],
    *,
    timeout_s: float,
) -> dict[str, Any]:
    """Submit the initial prefill and decode engine pair for the next build."""
    return await _act_document(
        client,
        "join_pair",
        "POST",
        PAIR_JOIN_PATH,
        {"prefill": dict(prefill), "decode": dict(decode)},
        timeout_s=timeout_s,
    )


async def leave_engine(
    client: RouterClient,
    iid: str,
    *,
    deadline_s: float | None = None,
    wait: bool = True,
    timeout_s: float,
    poll_s: float = POLL_SECONDS,
) -> dict[str, Any]:
    """Drain an engine, remove it from membership, and optionally wait until it leaves."""
    if not iid or not IID.fullmatch(iid) or iid in (".", ".."):
        raise ValueError("engine ID must hold only letters, digits, '.', '_' and '-'")
    path = f"{MEMBERSHIP_PATH}/{iid}"
    if deadline_s is not None:
        path = f"{path}?deadline_s={deadline_s:g}"
    sent = await _act_document(client, "leave", "DELETE", path, None, timeout_s=timeout_s, iid=iid)
    if sent["outcome"] != OK:
        return sent
    if not wait or sent["status"] == 200:
        members = {str(e.get("iid")) for e in (sent["document"].get("engines") or [])}
        leaving = set(sent["document"].get("leaving") or [])
        if not wait or (iid not in members and iid not in leaving):
            return sent
    started = time.monotonic()
    end = started + timeout_s
    last_error: str | None = None
    while True:
        step_end = min(end, time.monotonic() + READ_SECONDS)
        try:
            membership = await _read(client, MEMBERSHIP_PATH, step_end)
            current = await _read(client, LIFECYCLE_PATH, step_end)
        except FleetError as error:
            last_error = str(error)
        else:
            members = {str(e.get("iid")) for e in (membership.get("engines") or [])}
            leaving = set(membership.get("leaving") or [])
            if iid not in members and iid not in leaving:
                return {**sent, "status": 200, "document": membership, "error": None}
            record = (current.get("engines") or {}).get(iid) or {}
            state = record.get("state")
            if state == "blocked":
                reason = record.get("error") or f"{iid} blocked while leaving"
                return {**sent, "outcome": REFUSED, "error": str(reason)}
            if state == "deadline_exceeded":
                last_error = f"{iid} passed its drain deadline" + (
                    f": {record['error']}" if record.get("error") else ""
                )
            else:
                last_error = f"{iid} was {state or 'leaving'} after {timeout_s:g} s"
        if time.monotonic() >= end:
            return {
                **sent,
                "outcome": FAILED,
                "error": last_error or f"{iid} did not leave within {timeout_s:g} s",
            }
        await asyncio.sleep(min(poll_s, max(end - time.monotonic(), 0.0)))


def _left_membership(document: Mapping[str, Any], iid: str) -> bool:
    """Return True when `iid` is absent from both `engines` and `leaving` in `document`."""
    engines = document.get("engines")
    if not isinstance(engines, list):
        return False
    members = {str(entry.get("iid")) for entry in engines if isinstance(entry, Mapping)}
    leaving = {str(item) for item in (document.get("leaving") or [])}
    return iid not in members and iid not in leaving


async def remove(
    client: RouterClient,
    engines: Sequence[str],
    *,
    fleet_engines: Sequence[Mapping[str, Any]] | None = None,
    deadline_s: float | None = None,
    wait: bool = False,
    timeout_s: float,
    poll_s: float | None = None,
    on_progress: ProgressCallback | None = None,
    on_drain_tick: DrainTickCallback | None = None,
) -> dict[str, Any]:
    """Drain one engine and remove it from membership on the primary router."""
    if len(engines) != 1:
        raise ValueError("remove takes one engine ID")
    iid = engines[0]
    if not iid or not IID.fullmatch(iid) or iid in (".", ".."):
        raise ValueError("engine ID must hold only letters, digits, '.', '_' and '-'")
    if on_progress is not None:
        on_progress(
            StepProgress("remove", iid, "running", "removing from membership", 0, 2 if wait else 1)
        )
    interval_s = POLL_SECONDS if poll_s is None else poll_s
    configured = (
        None if fleet_engines is None else {str(entry.get("iid")) for entry in fleet_engines}
    )
    in_fleet_file = None if configured is None else (iid in configured)
    read = time.monotonic() + min(timeout_s, READ_SECONDS)
    before = await _try_view(client, read)
    path = f"{MEMBERSHIP_PATH}/{iid}"
    if deadline_s is not None:
        path = f"{path}?deadline_s={deadline_s:g}"
    change: dict[str, Any] = {
        "action": "remove",
        "engine": iid,
        "path": path,
        "before": _engine_state(before, iid),
        "left": False,
        "in_fleet_file": in_fleet_file,
    }
    deadline = time.monotonic() + min(timeout_s, READ_SECONDS)
    try:
        response = await client.act("DELETE", path, deadline, timeout=timeout_s)
    except NoController as error:
        change |= {"outcome": FAILED, "router": None, "status": None, "error": str(error)}
        document, _ = await _finish(client, "remove", [iid], [change], timeout_s)
        return document
    except httpx.HTTPError as error:
        message = f"router {client.url} {path} failed: {type(error).__name__}: {error}"
        change |= {"outcome": FAILED, "router": client.url, "status": None, "error": message}
        document, _ = await _finish(client, "remove", [iid], [change], timeout_s)
        return document
    change |= {"router": client.url, "status": response.status_code}
    body = _document(response)
    if response.status_code not in (200, 202):
        reason = router_error(response, iid)
        router = body.get("router")
        error_field = body.get("error")
        lost_control = (
            (isinstance(router, dict) and router.get("controls_fleet") is False)
            or (isinstance(error_field, dict) and error_field.get("code") == "standby")
            or reason
            in (
                "this router does not control the fleet",
                "router control was fenced during the leave",
            )
        )
        if response.status_code == 503 and lost_control:
            reason = (
                f"router {client.url} no longer controls the fleet ({reason}); the request was "
                "sent to no other router, so run the command again"
            )
        if response.status_code >= 500:
            change |= {"outcome": FAILED, "error": reason}
        else:
            change = _name_members({**change, "outcome": REFUSED, "error": reason}, before)
        document, _ = await _finish(client, "remove", [iid], [change], timeout_s)
        return document
    left = response.status_code == 200 and _left_membership(body, iid)
    change |= {"outcome": OK, "left": left, "error": None}
    if not wait:
        if not left:
            change["reason"] = "leaving"
        document, _ = await _finish(client, "remove", [iid], [change], timeout_s)
        return document
    if left:
        change["waited"] = {"state": "left", "waited_s": 0.0, "error": None}
        document, _ = await _finish(client, "remove", [iid], [change], timeout_s)
        if on_progress is not None:
            on_progress(StepProgress("remove", iid, str(document["outcome"]), "", 2, 2))
        return document
    if on_progress is not None:
        on_progress(
            StepProgress("wait", iid, "running", "waiting to drain and leave membership", 1, 2)
        )
    await _wait_removed(
        client,
        iid,
        change,
        timeout_s=timeout_s,
        poll_s=interval_s,
        deadline_s=deadline_s,
        on_drain_tick=on_drain_tick,
    )
    document, _ = await _finish(client, "remove", [iid], [change], timeout_s)
    if on_progress is not None:
        on_progress(StepProgress("remove", iid, str(document["outcome"]), "", 2, 2))
    return document


async def _wait_removed(
    client: RouterClient,
    iid: str,
    change: dict[str, Any],
    *,
    timeout_s: float,
    poll_s: float,
    deadline_s: float | None = None,
    on_drain_tick: DrainTickCallback | None = None,
) -> None:
    """Poll membership and lifecycle until the engine leaves or reaches a terminal state."""
    started = time.monotonic()
    end = started + timeout_s
    last: dict[str, Any] = {"state": "leaving", "waited_s": 0.0, "error": None}
    while True:
        step_end = min(end, time.monotonic() + READ_SECONDS)
        current: dict[str, Any] = {}
        try:
            membership = await _read(client, MEMBERSHIP_PATH, step_end)
            current = await _read(client, LIFECYCLE_PATH, step_end)
        except FleetError as error:
            last = {
                "state": None,
                "waited_s": round(time.monotonic() - started, 3),
                "error": str(error),
            }
        else:
            waited_s = round(time.monotonic() - started, 3)
            if _left_membership(membership, iid):
                change["left"] = True
                change["waited"] = {"state": "left", "waited_s": waited_s, "error": None}
                if on_drain_tick is not None:
                    on_drain_tick(
                        DrainTick(
                            engines=(iid,),
                            state="left",
                            in_flight=0,
                            elapsed_s=waited_s,
                            remaining_s=None,
                            deadline_s=deadline_s,
                        )
                    )
                return
            record = (current.get("engines") or {}).get(iid) or {}
            state = record.get("state")
            reason = record.get("error") or None
            last = {"state": state or "leaving", "waited_s": waited_s, "error": reason}
            if state == "deadline_exceeded":
                change["waited"] = last
                change["outcome"] = DEGRADED
                detail = f": {reason}" if reason else ""
                change["error"] = f"{iid} passed its drain deadline{detail}"
                return
            if state == "blocked":
                change["waited"] = last
                change["outcome"] = REFUSED
                change["error"] = str(reason or f"{iid} blocked while leaving")
                return
        if on_drain_tick is not None:
            on_drain_tick(
                _build_drain_tick(
                    current,
                    (iid,),
                    started=started,
                    deadline_s=deadline_s,
                    timeout_s=timeout_s,
                    default_state="leaving",
                )
            )
        if time.monotonic() >= end:
            change["waited"] = last
            change["outcome"] = FAILED
            detail = f": {last['error']}" if last["error"] else ""
            change["error"] = f"{iid} was {last['state'] or 'unread'} after {timeout_s:g} s{detail}"
            return
        await asyncio.sleep(min(poll_s, max(end - time.monotonic(), 0.0)))


async def _readmit_wave(
    client: RouterClient,
    members: Sequence[str],
    before: Mapping[str, Any] | None,
    timeout_s: float,
) -> list[dict[str, Any]]:
    """Readmit a whole-wave restart in one request and return one change for each member."""
    change = await _send(
        client,
        "POST",
        READMIT_PATH,
        {"wave": True, "engines": list(members)},
        timeout_s=timeout_s,
        iid=members[0],
        members=members,
    )
    reasons = change.pop("reasons", {})
    changes = []
    for member in members:
        record = {"action": "readmit", **change, "engine": member, "wave": list(members)}
        record["before"] = _engine_state(before, member)
        if reasons:
            record["error"] = reasons[member]
        elif member != members[0]:
            record["error"] = None
        changes.append(record)
    return changes


async def readmit(
    client: RouterClient,
    engines: Sequence[str],
    *,
    timeout_s: float,
    on_progress: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Readmit the named engines to placement and send any active wave as one request."""
    total = max(len(engines), 1)
    if on_progress is not None:
        on_progress(
            StepProgress(
                "readmit", ", ".join(engines), "running", "checking router state", 0, total
            )
        )
    read = time.monotonic() + min(timeout_s, READ_SECONDS)
    before = await _try_view(client, read)
    if before is not None:
        members = wave_members(before["lifecycle"])
    else:
        try:
            members = wave_members(
                await lifecycle(client, time.monotonic() + min(timeout_s, READ_SECONDS))
            )
        except FleetError:
            members = []
    changes: list[dict[str, Any]] = []
    if members:
        missing = sorted(set(members) - set(engines), key=_engine_order)
        if missing:
            error = (
                f"the router holds a whole-wave restart whose members {', '.join(missing)} "
                "this readmission does not name; readmit every member of the wave, as "
                f"{READMIT_WAVE} describes"
            )
            changes.append(
                {
                    "action": "readmit",
                    "engine": next((iid for iid in engines if iid in members), missing[0]),
                    "wave": members,
                    "outcome": REFUSED,
                    "router": None,
                    "status": None,
                    "error": error,
                }
            )
        else:
            changes += await _readmit_wave(client, members, before, timeout_s)
    if all(change["outcome"] == OK for change in changes):
        for idx, iid in enumerate([iid for iid in engines if iid not in members], len(changes) + 1):
            if on_progress is not None:
                on_progress(
                    StepProgress("readmit", iid, "running", f"readmitting {iid}", idx - 1, total)
                )
            change = await _send(
                client, "POST", READMIT_PATH, {"engines": [iid]}, timeout_s=timeout_s, iid=iid
            )
            changes.append(
                _name_members(
                    {"action": "readmit", **change, "before": _engine_state(before, iid)}, before
                )
            )
            if change["outcome"] != OK:
                break
    sent = {change["engine"] for change in changes}
    changes += [
        {"action": "readmit", "engine": iid, "outcome": "not_sent", "error": None}
        for iid in engines
        if iid not in sent
    ]
    document, _ = await _finish(client, "readmit", engines, changes, timeout_s)
    if on_progress is not None:
        on_progress(
            StepProgress("readmit", ", ".join(engines), str(document["outcome"]), "", total, total)
        )
    return document


def resolve(entry: Mapping[str, Any], env: Mapping[str, str]) -> dict[str, Any]:
    """Expand `${VARIABLE}` URL placeholders in a copy of `entry` from `env`."""
    resolved = dict(entry)
    for name in ("url", "attestation_url"):
        value = resolved.get(name)
        if not isinstance(value, str) or "${" not in value:
            continue
        match = REFERENCE.fullmatch(value)
        if match and credential_name(match[1]):
            raise ValueError(f"{name} {value} references a credential variable")
        found = env.get(match[1], "") if match else ""
        if not found.strip() or "${" in found:
            raise ValueError(f"{name} {value} does not resolve in this environment")
        resolved[name] = found
    return resolved


def validate_entry(raw: object, env: Mapping[str, str], label: str = "engine") -> dict[str, Any]:
    """Validate an engine entry, expand URL variables from `env`, and normalize its fields."""
    if not isinstance(raw, Mapping) or not all(isinstance(key, str) for key in raw):
        raise ValueError(f"{label} must be an object")
    resolved = resolve(raw, env)
    active = {key: value for key, value in resolved.items() if not key.startswith("_")}
    if "${" in json.dumps(active):
        raise ValueError(f"{label} cannot reference environment variables outside url fields")
    for name, schemes in (("url", ("http",)), ("attestation_url", ("http", "https"))):
        original = raw.get(name)
        if not isinstance(original, str) or "${" not in original:
            continue
        value = str(resolved.get(name, ""))
        try:
            parts = urlsplit(value)
            valid = parts.scheme in schemes and bool(parts.hostname) and parts.port != 0
        except ValueError:
            valid = False
        if not valid:
            starts = " or ".join(f"{scheme}://" for scheme in schemes)
            raise ValueError(
                f"{label}.{name} {original} must resolve to an {starts} URL with a host and port"
            )
    spec = read_engine_spec(dict(resolved), label)
    if not IID.fullmatch(spec.iid):
        raise ValueError(f"{label}.iid must hold only letters, digits, '.', '_' and '-'")
    return engine_row(spec)


def configured_entry(
    iid: str,
    fleet_engines: Sequence[Mapping[str, Any]],
    env: Mapping[str, str],
) -> dict[str, Any]:
    """Look up and validate the engine entry for `iid` in `fleet_engines`."""
    configured = {str(item.get("iid")): item for item in fleet_engines}
    found = configured.get(iid)
    if found is None:
        known = ", ".join(configured) or "none"
        raise ValueError(f"the fleet file has no engine {iid}; its engines are {known}")
    return validate_entry(found, env, f"engine {iid}")


def join_entry(
    *,
    engines: Sequence[str] = (),
    fleet_engines: Sequence[Mapping[str, Any]] | None = None,
    entry: Mapping[str, Any] | None = None,
    env: Mapping[str, str],
) -> dict[str, Any]:
    """Select and validate the engine entry for `join` from `entry` or `fleet_engines`."""
    if entry is not None and engines:
        raise ValueError("join takes either one engine ID or an engine entry, not both")
    if entry is not None:
        return validate_entry(entry, env)
    if len(engines) != 1:
        raise ValueError("join needs one engine ID or an engine entry")
    if fleet_engines is None:
        raise ValueError("join needs the fleet file")
    return configured_entry(engines[0], fleet_engines, env)


async def join(
    client: RouterClient,
    entry: Mapping[str, Any],
    *,
    timeout_s: float,
    env: Mapping[str, str] | None = None,
    on_progress: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Validate `entry` and add the engine to membership on the primary router."""
    body = validate_entry(entry, {} if env is None else env)
    iid = str(body["iid"])
    if on_progress is not None:
        on_progress(StepProgress("join", iid, "running", f"validating and joining {iid}", 0, 1))
    read = time.monotonic() + min(timeout_s, READ_SECONDS)
    before = await _try_view(client, read)
    change = await _send(client, "POST", MEMBERSHIP_PATH, body, timeout_s=timeout_s, iid=iid)
    changes = [{"action": "join", **change, "before": _engine_state(before, iid)}]
    document, _ = await _finish(client, "join", [iid], changes, timeout_s)
    if on_progress is not None:
        on_progress(StepProgress("join", iid, str(document["outcome"]), "", 1, 1))
    return document


async def reset(
    client: RouterClient,
    fleet_engines: Sequence[Mapping[str, Any]],
    *,
    timeout_s: float,
    env: Mapping[str, str],
    on_progress: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Readmit drained or blocked engines and join missing fleet-file engines."""
    total = max(len(fleet_engines), 1)
    if on_progress is not None:
        on_progress(
            StepProgress("reset", "fleet", "running", "reading router membership", 0, total)
        )
    read = time.monotonic() + min(timeout_s, READ_SECONDS)
    found = await view(client, read)
    rows = {row["engine"]: row for row in engine_rows(found)}
    configured = {str(entry.get("iid")): entry for entry in fleet_engines}
    members = wave_members(found["lifecycle"])
    changes: list[dict[str, Any]] = []
    whole = bool(members) and all(
        iid in rows and rows[iid]["state"] in READMITTABLE for iid in members
    )
    if whole:
        changes += await _readmit_wave(client, members, found, timeout_s)
    for iid, row in rows.items():
        if whole and iid in members:
            continue
        if iid in members:
            changes.append(
                {
                    "action": "none",
                    "engine": iid,
                    "outcome": DEGRADED,
                    "error": row["error"],
                    "reason": f"{row['state']}: a member of the held whole-wave restart, which "
                    "is readmittable once every member is drained; run reset again then",
                    "before": row,
                }
            )
        elif iid not in configured:
            changes.append(
                {
                    "action": "none",
                    "engine": iid,
                    "outcome": OK,
                    "error": None,
                    "reason": "a member the fleet file does not name; reset leaves it",
                }
            )
        elif row["state"] in READMITTABLE:
            if on_progress is not None:
                on_progress(
                    StepProgress(
                        "readmit", iid, "running", f"readmitting {iid}", len(changes), total
                    )
                )
            change = await _send(
                client, "POST", READMIT_PATH, {"engines": [iid]}, timeout_s=timeout_s, iid=iid
            )
            changes.append({"action": "readmit", **change, "before": row})
        elif row["state"] != "active" or row["ejected"]:
            held = row["state"] if row["state"] != "active" else "ejected"
            changes.append(
                {
                    "action": "none",
                    "engine": iid,
                    "outcome": DEGRADED,
                    "error": row["error"],
                    "reason": f"{held}: "
                    + (
                        "the router's own recovery readmits it, or holds it blocked for reset"
                        if held in ("ejected", "validating")
                        else "it is readmittable once drained; run reset again then"
                    ),
                    "before": row,
                }
            )
    for iid, entry in configured.items():
        if iid in rows:
            continue
        try:
            body = resolve(entry, env)
        except ValueError as error:
            changes.append(
                {"action": "join", "engine": iid, "outcome": REFUSED, "error": str(error)}
            )
            continue
        if on_progress is not None:
            on_progress(
                StepProgress("join", iid, "running", f"joining missing {iid}", len(changes), total)
            )
        change = await _send(client, "POST", MEMBERSHIP_PATH, body, timeout_s=timeout_s, iid=iid)
        changes.append({"action": "join", **change})
    document, after = await _finish(
        client, "reset", sorted(configured, key=_engine_order), changes, timeout_s
    )
    if after is not None:
        left = [
            row
            for row in differences(after, fleet_engines)
            if row["difference"] != "not_in_fleet_file"
        ]
        document["differences"] = left
        if left and document["outcome"] == OK:
            document["outcome"] = DEGRADED
    if on_progress is not None:
        on_progress(StepProgress("reset", "fleet", str(document["outcome"]), "", total, total))
    return document


async def _finish(
    client: RouterClient,
    action: str,
    engines: Sequence[str],
    changes: list[dict[str, Any]],
    timeout_s: float,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Attach post-action engine states to `changes` and build the final action document."""
    read = time.monotonic() + min(timeout_s, READ_SECONDS)
    after = await _try_view(client, read)
    for change in changes:
        change["after"] = _engine_state(after, change["engine"])
    outcomes = [c["outcome"] for c in changes if c["outcome"] != "not_sent"]
    errors = [f"{c['action']} {c['engine']}: {c['error']}" for c in changes if c.get("error")]
    acted = next((c.get("router") for c in changes if c.get("router")), None)
    document = {
        "action": action,
        "engines": list(engines),
        "router": acted or (after or {}).get("router"),
        "outcome": _worst(outcomes),
        "changes": changes,
        "error": "; ".join(errors) or None,
    }
    return document, after


async def perform(
    verb: str,
    client: RouterClient,
    *,
    engines: Sequence[str] = (),
    fleet_engines: Sequence[Mapping[str, Any]] | None = None,
    entry: Mapping[str, Any] | None = None,
    wave: bool = False,
    restart: bool = False,
    deadline_s: float | None = None,
    wait: bool = False,
    timeout_s: float,
    env: Mapping[str, str],
    on_progress: ProgressCallback | None = None,
    on_drain_tick: DrainTickCallback | None = None,
) -> dict[str, Any]:
    """Run one `narwhal fleet` verb against the primary router and return its result."""
    try:
        if verb == "status":
            return await status(client, fleet_engines, timeout_s=timeout_s)
        if verb == "drain":
            document = await drain(
                client,
                engines,
                wave=wave,
                restart=restart,
                deadline_s=deadline_s,
                wait=wait,
                timeout_s=timeout_s,
                on_progress=on_progress,
                on_drain_tick=on_drain_tick,
            )
        elif verb == "readmit":
            document = await readmit(client, engines, timeout_s=timeout_s, on_progress=on_progress)
        elif verb == "join":
            selected = join_entry(
                engines=engines, fleet_engines=fleet_engines, entry=entry, env=env
            )
            document = await join(
                client, selected, timeout_s=timeout_s, env=env, on_progress=on_progress
            )
        elif verb == "remove":
            document = await remove(
                client,
                engines,
                fleet_engines=fleet_engines,
                deadline_s=deadline_s,
                wait=wait,
                timeout_s=timeout_s,
                on_progress=on_progress,
                on_drain_tick=on_drain_tick,
            )
        elif verb == "reset":
            if fleet_engines is None:
                raise ValueError("reset needs the fleet file")
            document = await reset(
                client, fleet_engines, timeout_s=timeout_s, env=env, on_progress=on_progress
            )
        else:
            raise ValueError(f"narwhal fleet has no verb {verb!r}")
    except FleetError as error:
        return {
            "action": verb,
            "engines": list(engines),
            "router": None,
            "outcome": FAILED,
            "changes": [],
            "error": str(error),
        }
    return document
