"""Async SSH elastic autoscaling reconciler backed by warm-standby cordon and restore."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import httpx

from ...fleet import actions as fleet_actions
from ...fleet import autoscaling as fleet_autoscaling
from ...fleet import warm_standby as fleet_warm_standby
from ...fleet.routers import RouterClient
from ..spec import autoscaling as spec_autoscaling
from ..spec import warm_standby as spec_warm_standby


class SshAutoscaler:
    """Async SSH autoscaler driving warm-standby cordon/restore and router membership."""

    def __init__(
        self,
        *,
        run_directory: Path,
        fleet_doc: Mapping[str, Any],
        settings: spec_autoscaling.AutoscalingSettings,
        open_client: Callable[[], RouterClient],
        warm_standby_settings: spec_warm_standby.WarmStandbySettings | None = None,
        stop_engine: Callable[[str, str], tuple[str, str | None]] | None = None,
        verify_cache: Callable[[fleet_warm_standby.CordonedEngine], Mapping[str, Any]]
        | None = None,
        start_engine: Callable[[fleet_warm_standby.CordonedEngine, bool], str] | None = None,
        fleet_file: Path | None = None,
        release_file: Path | None = None,
        signed: bool = True,
        tree_sha256: str = "",
        env: Mapping[str, str] | None = None,
        clock: Callable[[], float] = time.time,
        scale_timeout_s: float = 300.0,
        poll_s: float = 0.5,
    ) -> None:
        self.run_directory = run_directory
        self.fleet_doc = dict(fleet_doc)
        self.settings = settings
        self.open_client = open_client
        self.warm_standby = warm_standby_settings
        self.fleet_file = fleet_file
        self.release_file = release_file
        self.signed = signed
        self.tree_sha256 = tree_sha256
        self.env = dict(env or {})
        self.clock = clock
        self.scale_timeout_s = scale_timeout_s
        self.poll_s = poll_s
        self._stop_engine = stop_engine
        self._verify_cache = verify_cache
        self._start_engine = start_engine
        self.store = fleet_autoscaling.AutoscalingStore(run_directory)
        self.cordon_store = fleet_warm_standby.CordonStore(run_directory)

    @property
    def mode(self) -> str:
        """Return `"warmStandby"` when host-RAM warm standby is enabled, else `"ssh"`."""
        return (
            "warmStandby" if self.warm_standby is not None and self.warm_standby.enabled else "ssh"
        )

    async def _resolve_primary(self) -> tuple[str, RouterClient] | None:
        """Locate the router currently holding the lease and return `(holder, client)`."""
        client = self.open_client()
        try:
            async with client:
                deadline = time.monotonic() + min(self.scale_timeout_s, fleet_actions.READ_SECONDS)
                state = await fleet_actions._read(client, fleet_autoscaling.STATE_PATH, deadline)
                ha = state.get("ha") if isinstance(state.get("ha"), Mapping) else {}
                holder = str((ha or {}).get("holder") or client.url)
                primary_url = client.url
        except (fleet_actions.FleetError, httpx.HTTPError):
            return None
        return holder, self._client_for_url(primary_url)

    def _client_for_url(self, url: str) -> RouterClient:
        """Build a fresh `RouterClient` bound to the resolved primary URL."""
        template = self.open_client()
        if url in template.urls:
            template._current = template.urls.index(url)
        return template

    def _stop_callback(self, iid: str, role: str) -> tuple[str, str | None]:
        """Stop an SSH engine container and sidecar to release GPU HBM."""
        if self._stop_engine is not None:
            return self._stop_engine(iid, role)
        if self.fleet_file is None:
            raise ValueError("fleet_file or stop_engine callback is required for SSH autoscaling")
        return fleet_warm_standby.stop_ssh_engine_and_sidecar(
            self.run_directory,
            self.fleet_file,
            role,
            release_file=self.release_file,
            signed=self.signed,
        )

    def _verify_callback(self, cordoned: fleet_warm_standby.CordonedEngine) -> Mapping[str, Any]:
        """Verify host-RAM checkpoint `model_tree_sha256` before warm restore."""
        if self._verify_cache is not None:
            return self._verify_cache(cordoned)
        if self.mode != "warmStandby":
            return {"verified": True, "model_tree_sha256": cordoned.model_tree_sha256}
        if self.fleet_file is None:
            raise ValueError("fleet_file or verify_cache callback is required for warm restore")
        return fleet_warm_standby.verify_ssh_warm_standby_cache(
            self.run_directory,
            self.fleet_file,
            cordoned,
            release_file=self.release_file,
            signed=self.signed,
        )

    def _start_callback(self, cordoned: fleet_warm_standby.CordonedEngine, reuse_ok: bool) -> str:
        """Restart an SSH engine process reusing cached profiles when pins match."""
        if self._start_engine is not None:
            return self._start_engine(cordoned, reuse_ok)
        if self.fleet_file is None:
            raise ValueError("fleet_file or start_engine callback is required for SSH autoscaling")
        return fleet_warm_standby.start_ssh_cordoned_engine(
            self.run_directory,
            self.fleet_file,
            cordoned,
            reuse_profiles=reuse_ok,
            release_file=self.release_file,
            signed=self.signed,
        )

    def _resolve_entry(self, entry: Mapping[str, Any]) -> dict[str, Any]:
        """Expand `${NARWHAL_NODE_N_URL}` placeholders in `entry` using `self.env`."""
        return fleet_actions.resolve(entry, self.env)

    async def reconcile_once(self) -> dict[str, Any]:
        """Execute one SSH autoscaling reconciliation step honoring floors and hysteresis."""
        if not self.settings.enabled:
            return {"action": "disabled", "mode": self.mode, "outcome": fleet_actions.OK}
        state_record = self.store.load()
        if state_record.in_flight is not None:
            return await self._resume_in_flight(state_record)

        observed = await fleet_autoscaling.read_primary_view(
            self._resolve_primary, timeout_s=min(self.scale_timeout_s, fleet_actions.READ_SECONDS)
        )
        if observed is None:
            return {
                "mode": self.mode,
                "action": "no_lease_holder",
                "outcome": fleet_actions.FAILED,
                "error": "no router currently holds fleet control",
            }
        holder, view = observed
        router_state = view["state"]
        membership = view["membership"]
        generation = int(membership.get("generation") or 0)
        rows = fleet_actions.engine_rows(view)
        active_rows = [
            row
            for row in rows
            if row.get("state") == "active" and not row.get("leaving") and not row.get("draining")
        ]
        fleet_engines = list(self.fleet_doc.get("engines") or [])
        by_iid = {str(e.get("iid")): e for e in fleet_engines if e.get("iid")}
        pinned_total = sum(
            1 for row in active_rows if bool(by_iid.get(str(row["engine"]), {}).get("pin"))
        )
        pinned_prefill = sum(
            1
            for row in active_rows
            if bool(by_iid.get(str(row["engine"]), {}).get("pin")) and row.get("role") == "prefill"
        )
        pinned_decode = sum(
            1
            for row in active_rows
            if bool(by_iid.get(str(row["engine"]), {}).get("pin")) and row.get("role") == "decode"
        )
        min_prefill = int(
            router_state.get("min_prefill")
            or (self.fleet_doc.get("controller") or {}).get("min_prefill")
            or 1
        )
        min_decode = int(
            router_state.get("min_decode")
            or (self.fleet_doc.get("controller") or {}).get("min_decode")
            or 1
        )
        cordoned_map = self.cordon_store.load()
        plan, next_since = fleet_autoscaling.plan_scale_step(
            router_state,
            self.settings,
            active_total=len(active_rows),
            pinned_total=pinned_total,
            pinned_prefill=pinned_prefill,
            pinned_decode=pinned_decode,
            min_prefill=min_prefill,
            min_decode=min_decode,
            now=self.clock(),
            tracker=state_record,
            available_ceiling=len(active_rows) + len(cordoned_map),
        )
        state_record.scale_down_since = next_since
        state_record.last_generation = generation
        state_record.last_holder = holder

        if plan.action in ("hold", "stabilizing"):
            state_record.last_action = plan.action
            self.store.save(state_record)
            return {
                "mode": self.mode,
                "action": plan.action,
                "reason": plan.reason,
                "active_engines": len(active_rows),
                "desired_engines": plan.desired_total,
                "cordoned_engines": len(cordoned_map),
                "lease_holder": holder,
                "membership_generation": generation,
                "stabilization_remaining_s": plan.stabilization_remaining_s,
                "outcome": fleet_actions.OK,
                "error": None,
            }

        shape_map = fleet_autoscaling.engine_shapes(fleet_engines)
        if plan.action == "scale_in":
            victim = fleet_autoscaling.select_scale_in_victim(
                rows,
                fleet_engines,
                swing_shapes=self.settings.swing_shapes,
                shape_map=shape_map,
                min_prefill=min_prefill,
                min_decode=min_decode,
                prefer_highest_ordinal=False,
            )
            if victim is None:
                state_record.last_action = "hold"
                self.store.save(state_record)
                return {
                    "mode": self.mode,
                    "action": "hold",
                    "reason": "no_eligible_victim",
                    "active_engines": len(active_rows),
                    "desired_engines": plan.desired_total,
                    "cordoned_engines": len(cordoned_map),
                    "lease_holder": holder,
                    "membership_generation": generation,
                    "outcome": fleet_actions.OK,
                    "error": None,
                }
            iid = str(victim["iid"])
            role = fleet_warm_standby._engine_role_for(iid, fleet_engines)
            needs_flip = bool(victim.get("needs_replacement_flip", False))
            clean_victim = {k: v for k, v in victim.items() if k != "needs_replacement_flip"}
            try:
                resolved_entry = self._resolve_entry(clean_victim)
            except ValueError as exc:
                return {
                    "mode": self.mode,
                    "action": "cordon" if self.mode == "warmStandby" else "scale_in",
                    "engine": iid,
                    "active_engines": len(active_rows),
                    "desired_engines": plan.desired_total,
                    "cordoned_engines": len(cordoned_map),
                    "lease_holder": holder,
                    "membership_generation": generation,
                    "outcome": fleet_actions.REFUSED,
                    "error": str(exc),
                }
            op = fleet_autoscaling.InFlightScale(
                direction="scale_in",
                engine=iid,
                role=role,
                mode=self.mode,
                started_generation=generation,
                started_holder=holder,
                phase="draining",
                shape=shape_map.get(iid, ("", "", ""))[0],
                desired_total=plan.desired_total,
                active_before=len(active_rows),
                engine_entry=resolved_entry,
                started_at=fleet_autoscaling.utc_now(),
                replacement_flip=needs_flip,
            )
            state_record.in_flight = op
            self.store.save(state_record)
            return await self._finish_scale_in(
                op,
                state_record,
                active_before=len(active_rows),
                desired_total=plan.desired_total,
            )

        allowed = set(self.settings.swing_shapes)
        selected = next(
            (
                item
                for item in self.cordon_store.list()
                if not allowed or shape_map.get(item.iid, ("", "", ""))[0] in allowed
            ),
            None,
        )
        if selected is None:
            state_record.last_action = "hold"
            self.store.save(state_record)
            return {
                "mode": self.mode,
                "action": "hold",
                "reason": "no_cordoned_engines",
                "active_engines": len(active_rows),
                "desired_engines": plan.desired_total,
                "cordoned_engines": len(cordoned_map),
                "lease_holder": holder,
                "membership_generation": generation,
                "outcome": fleet_actions.OK,
                "error": None,
            }
        try:
            resolved_entry = self._resolve_entry(selected.engine_entry)
        except ValueError as exc:
            return {
                "mode": self.mode,
                "action": "restore" if self.mode == "warmStandby" else "scale_out",
                "engine": selected.iid,
                "active_engines": len(active_rows),
                "desired_engines": plan.desired_total,
                "cordoned_engines": len(cordoned_map),
                "lease_holder": holder,
                "membership_generation": generation,
                "outcome": fleet_actions.REFUSED,
                "error": str(exc),
            }
        op = fleet_autoscaling.InFlightScale(
            direction="scale_out",
            engine=selected.iid,
            role=selected.role,
            mode=self.mode,
            started_generation=generation,
            started_holder=holder,
            phase="starting",
            shape=shape_map.get(selected.iid, ("", "", ""))[0],
            desired_total=plan.desired_total,
            active_before=len(active_rows),
            engine_entry=resolved_entry,
            started_at=fleet_autoscaling.utc_now(),
        )
        state_record.in_flight = op
        self.store.save(state_record)
        return await self._finish_scale_out(
            op,
            selected,
            state_record,
            active_before=len(active_rows),
            desired_total=plan.desired_total,
        )

    async def _resume_in_flight(
        self, state_record: fleet_autoscaling.AutoscalingState
    ) -> dict[str, Any]:
        """Resume an in-flight SSH scale-in or scale-out after interruption or failover."""
        op = state_record.in_flight
        assert op is not None
        desired_total = op.desired_total or 0
        active_before = op.active_before or 0
        if op.direction == "scale_in":
            return await self._finish_scale_in(
                op, state_record, active_before=active_before, desired_total=desired_total
            )
        cordoned = self.cordon_store.get(op.engine) or fleet_warm_standby.CordonedEngine(
            iid=op.engine,
            role=op.role,
            node=str(op.engine_entry.get("node") or ""),
            cordoned_at=op.started_at,
            model_tree_sha256=self.tree_sha256,
            engine_entry=dict(op.engine_entry),
        )
        return await self._finish_scale_out(
            op,
            cordoned,
            state_record,
            active_before=active_before,
            desired_total=desired_total,
        )

    async def _finish_scale_in(
        self,
        op: fleet_autoscaling.InFlightScale,
        state_record: fleet_autoscaling.AutoscalingState,
        *,
        active_before: int,
        desired_total: int,
    ) -> dict[str, Any]:
        """Drain and remove `op.engine` on the primary, stop the SSH engine, and record cordon."""
        removed = await fleet_autoscaling.failover_safe_remove(
            self._resolve_primary,
            op.engine,
            started_generation=op.started_generation,
            started_holder=op.started_holder,
            timeout_s=self.scale_timeout_s,
            poll_s=self.poll_s,
            replacement_flip=op.replacement_flip,
        )
        if removed.get("outcome") != fleet_actions.OK or not removed.get("left"):
            state_record.in_flight = None
            self.store.save(state_record)
            return {
                "mode": op.mode,
                "action": "cordon" if op.mode == "warmStandby" else "scale_in",
                "engine": op.engine,
                "active_engines": active_before,
                "desired_engines": desired_total,
                "cordoned_engines": len(self.cordon_store.load()),
                "lease_holder": removed.get("holder") or op.started_holder,
                "membership_generation": int(removed.get("generation") or op.started_generation),
                "failover_detected": bool(removed.get("failover_detected")),
                "outcome": str(removed.get("outcome") or fleet_actions.FAILED),
                "error": removed.get("error"),
            }
        state_record.in_flight = fleet_autoscaling.InFlightScale(
            **{**op.to_dict(), "phase": "stopping"}
        )
        self.store.save(state_record)
        try:
            location, _reason = self._stop_callback(op.engine, op.role)
            resolved_entry = self._resolve_entry(op.engine_entry)
            profile_path = str((self.fleet_doc.get("profiles") or {}).get("path") or "")
            calibration_path = str(
                (self.fleet_doc.get("engine") or {}).get("first_token_calibration_path") or ""
            )
            self.cordon_store.record(
                fleet_warm_standby.CordonedEngine(
                    iid=op.engine,
                    role=op.role,
                    node=str(resolved_entry.get("node") or location),
                    cordoned_at=fleet_autoscaling.utc_now(),
                    model_tree_sha256=self.tree_sha256,
                    warm_standby_path=self.warm_standby.tmpfs_path if self.warm_standby else "",
                    profile_path=profile_path,
                    calibration_path=calibration_path,
                    engine_entry=resolved_entry,
                    gpu_footprint_mib=0,
                )
            )
        except (TimeoutError, RuntimeError, OSError, ValueError) as exc:
            state_record.in_flight = None
            self.store.save(state_record)
            return {
                "mode": op.mode,
                "action": "cordon" if op.mode == "warmStandby" else "scale_in",
                "engine": op.engine,
                "active_engines": int(
                    removed["active_engines"]
                    if isinstance(removed.get("active_engines"), int)
                    else max(0, active_before - 1)
                ),
                "desired_engines": desired_total,
                "cordoned_engines": len(self.cordon_store.load()),
                "lease_holder": str(removed.get("holder") or op.started_holder),
                "membership_generation": int(removed.get("generation") or op.started_generation),
                "failover_detected": bool(removed.get("failover_detected")),
                "outcome": fleet_actions.FAILED,
                "error": str(exc),
            }
        action_label = "cordon" if op.mode == "warmStandby" else "scale_in"
        state_record.in_flight = None
        state_record.scale_down_since = None
        state_record.last_action = action_label
        state_record.last_action_time = fleet_autoscaling.utc_now()
        state_record.last_generation = int(removed.get("generation") or op.started_generation)
        state_record.last_holder = str(removed.get("holder") or op.started_holder)
        self.store.save(state_record)
        active_after = (
            int(removed["active_engines"])
            if isinstance(removed.get("active_engines"), int)
            else (max(0, active_before - 1) if active_before else 0)
        )
        effective_desired = desired_total or active_after
        return {
            "mode": op.mode,
            "action": action_label,
            "engine": op.engine,
            "host": location,
            "gpu_footprint_mib": 0,
            "active_engines": active_after,
            "desired_engines": effective_desired,
            "cordoned_engines": len(self.cordon_store.load()),
            "lease_holder": state_record.last_holder,
            "membership_generation": state_record.last_generation,
            "failover_detected": bool(removed.get("failover_detected")),
            "outcome": fleet_actions.OK,
            "error": None,
        }

    async def _finish_scale_out(
        self,
        op: fleet_autoscaling.InFlightScale,
        cordoned: fleet_warm_standby.CordonedEngine,
        state_record: fleet_autoscaling.AutoscalingState,
        *,
        active_before: int,
        desired_total: int,
    ) -> dict[str, Any]:
        """Verify cache, restart the cordoned SSH engine without reprofiling, and join primary."""
        expected_tree = self.tree_sha256 or cordoned.model_tree_sha256
        try:
            join_entry = self._resolve_entry(op.engine_entry)
        except ValueError as exc:
            state_record.in_flight = None
            self.store.save(state_record)
            return {
                "mode": op.mode,
                "action": "restore" if op.mode == "warmStandby" else "scale_out",
                "engine": op.engine,
                "active_engines": active_before,
                "desired_engines": desired_total,
                "cordoned_engines": len(self.cordon_store.load()),
                "outcome": fleet_actions.REFUSED,
                "error": str(exc),
            }
        if op.phase == "starting":
            try:
                verified = self._verify_callback(cordoned)
                observed_tree = str(verified.get("model_tree_sha256") or "")
                if expected_tree and observed_tree != expected_tree:
                    raise ValueError(
                        f"warm-standby cache digest {observed_tree or 'missing'} differs from "
                        f"expected model_tree_sha256 {expected_tree}"
                    )
            except Exception as exc:
                state_record.in_flight = None
                self.store.save(state_record)
                return {
                    "mode": op.mode,
                    "action": "restore" if op.mode == "warmStandby" else "scale_out",
                    "engine": op.engine,
                    "active_engines": active_before,
                    "desired_engines": desired_total,
                    "cordoned_engines": len(self.cordon_store.load()),
                    "outcome": fleet_actions.REFUSED,
                    "error": str(exc),
                }
            reuse_ok = fleet_warm_standby.profiles_reusable(
                cordoned,
                current_tree_sha256=expected_tree or cordoned.model_tree_sha256,
            )
            try:
                self._start_callback(cordoned, reuse_ok)
            except (TimeoutError, RuntimeError, OSError, ValueError) as exc:
                state_record.in_flight = None
                self.store.save(state_record)
                return {
                    "mode": op.mode,
                    "action": "restore" if op.mode == "warmStandby" else "scale_out",
                    "engine": op.engine,
                    "active_engines": active_before,
                    "desired_engines": desired_total,
                    "cordoned_engines": len(self.cordon_store.load()),
                    "outcome": fleet_actions.FAILED,
                    "error": str(exc),
                }
            state_record.in_flight = fleet_autoscaling.InFlightScale(
                **{**op.to_dict(), "phase": "joining", "engine_entry": join_entry}
            )
            self.store.save(state_record)

        joined = await fleet_autoscaling.failover_safe_join(
            self._resolve_primary,
            join_entry,
            started_generation=op.started_generation,
            started_holder=op.started_holder,
            timeout_s=self.scale_timeout_s,
            poll_s=self.poll_s,
        )
        if joined.get("outcome") != fleet_actions.OK or not joined.get("joined"):
            state_record.in_flight = None
            self.store.save(state_record)
            return {
                "mode": op.mode,
                "action": "restore" if op.mode == "warmStandby" else "scale_out",
                "engine": op.engine,
                "active_engines": active_before,
                "desired_engines": desired_total,
                "cordoned_engines": len(self.cordon_store.load()),
                "lease_holder": joined.get("holder") or op.started_holder,
                "membership_generation": int(joined.get("generation") or op.started_generation),
                "failover_detected": bool(joined.get("failover_detected")),
                "outcome": str(joined.get("outcome") or fleet_actions.FAILED),
                "error": joined.get("error"),
            }

        self.cordon_store.remove(op.engine)
        action_label = "restore" if op.mode == "warmStandby" else "scale_out"
        state_record.in_flight = None
        state_record.scale_down_since = None
        state_record.last_action = action_label
        state_record.last_action_time = fleet_autoscaling.utc_now()
        state_record.last_generation = int(joined.get("generation") or op.started_generation)
        state_record.last_holder = str(joined.get("holder") or op.started_holder)
        self.store.save(state_record)
        active_after = (
            int(joined["active_engines"])
            if isinstance(joined.get("active_engines"), int)
            else (active_before + 1 if active_before else 1)
        )
        effective_desired = desired_total or active_after
        return {
            "mode": op.mode,
            "action": action_label,
            "engine": op.engine,
            "active_engines": active_after,
            "desired_engines": effective_desired,
            "cordoned_engines": len(self.cordon_store.load()),
            "lease_holder": state_record.last_holder,
            "membership_generation": state_record.last_generation,
            "failover_detected": bool(joined.get("failover_detected")),
            "outcome": fleet_actions.OK,
            "error": None,
        }

    async def run(
        self,
        *,
        stop: asyncio.Event | None = None,
        max_iterations: int | None = None,
        on_tick: Callable[[dict[str, Any]], None] | None = None,
        collect: bool = True,
    ) -> list[dict[str, Any]]:
        """Run the SSH autoscaling loop on `poll_interval_s` cadence until stopped."""
        results: list[dict[str, Any]] = []
        iterations = 0
        while True:
            if stop is not None and stop.is_set():
                break
            tick = await self.reconcile_once()
            if collect:
                results.append(tick)
            if on_tick is not None:
                on_tick(tick)
            iterations += 1
            if max_iterations is not None and iterations >= max_iterations:
                break
            if stop is not None:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=self.settings.poll_interval_s)
                    break
                except TimeoutError:
                    continue
            else:
                await asyncio.sleep(self.settings.poll_interval_s)
        return results


async def reconcile_ssh_autoscaling_step(
    *,
    run_directory: Path,
    fleet_doc: Mapping[str, Any],
    settings: spec_autoscaling.AutoscalingSettings,
    open_client: Callable[[], RouterClient],
    warm_standby_settings: spec_warm_standby.WarmStandbySettings | None = None,
    stop_engine: Callable[[str, str], tuple[str, str | None]] | None = None,
    verify_cache: Callable[[fleet_warm_standby.CordonedEngine], Mapping[str, Any]] | None = None,
    start_engine: Callable[[fleet_warm_standby.CordonedEngine, bool], str] | None = None,
    fleet_file: Path | None = None,
    tree_sha256: str = "",
    env: Mapping[str, str] | None = None,
    clock: Callable[[], float] = time.time,
    scale_timeout_s: float = 300.0,
    poll_s: float = 0.5,
) -> dict[str, Any]:
    """Run one SSH autoscaling reconciliation step and return its structured outcome."""
    autoscaler = SshAutoscaler(
        run_directory=run_directory,
        fleet_doc=fleet_doc,
        settings=settings,
        open_client=open_client,
        warm_standby_settings=warm_standby_settings,
        stop_engine=stop_engine,
        verify_cache=verify_cache,
        start_engine=start_engine,
        fleet_file=fleet_file,
        tree_sha256=tree_sha256,
        env=env,
        clock=clock,
        scale_timeout_s=scale_timeout_s,
        poll_s=poll_s,
    )
    return await autoscaler.reconcile_once()
