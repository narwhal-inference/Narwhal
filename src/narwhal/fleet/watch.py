"""Synchronous reader of router state and metrics for `narwhal fleet watch`."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from types import TracebackType
from typing import Any

import httpx

from . import autoscaling as fleet_autoscaling
from . import warm_standby as fleet_warm_standby
from .routers import STATE_PATH, NoController, RouterClient, refusal

METRICS_PATH = "/metrics"
READ_SECONDS = 5.0


def enrich_state_with_run_stores(
    state: Mapping[str, Any],
    run_directory: Path | None,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Attach local run-directory cordoned engines and autoscaler state to router `state`."""
    enriched = dict(state)
    if run_directory is None or not run_directory.is_dir():
        return enriched
    live_ids: set[str] = set()
    pools = enriched.get("pools")
    if isinstance(pools, Mapping):
        for members in pools.values():
            if isinstance(members, Sequence) and not isinstance(members, str | bytes):
                live_ids.update(str(member) for member in members if member)
    resident = enriched.get("resident")
    if isinstance(resident, Mapping):
        live_ids.update(str(key) for key in resident if key)
    with contextlib.suppress(OSError, ValueError):
        cordoned = [
            item
            for item in fleet_warm_standby.CordonStore(run_directory).list()
            if item.iid not in live_ids
        ]
        if cordoned and not enriched.get("cordoned"):
            enriched["cordoned"] = [
                {
                    "iid": item.iid,
                    "node": item.node,
                    "warm_standby": bool(item.warm_standby_path),
                    "warm_standby_path": item.warm_standby_path,
                    "cordoned_at": item.cordoned_at,
                    "gpu_footprint_mib": item.gpu_footprint_mib,
                }
                for item in cordoned
            ]
    with contextlib.suppress(OSError, ValueError):
        auto_state = fleet_autoscaling.AutoscalingStore(run_directory).load()
        raw_auto = enriched.get("autoscaling")
        router_enabled = isinstance(raw_auto, Mapping) and bool(raw_auto.get("enabled"))
        remaining = 0.0
        if auto_state.scale_down_since is not None:
            current_t = time.time() if now is None else now
            stab_window = (
                float(raw_auto.get("scale_down_stabilization_s") or 300.0)
                if isinstance(raw_auto, Mapping)
                else 300.0
            )
            remaining = max(0.0, stab_window - max(0.0, current_t - auto_state.scale_down_since))
        has_local = auto_state.in_flight is not None or remaining > 0.0
        if has_local or router_enabled:
            merged_auto = dict(raw_auto) if isinstance(raw_auto, Mapping) else {"enabled": True}
            if auto_state.in_flight is not None and "transition" not in merged_auto:
                merged_auto["transition"] = auto_state.in_flight.to_dict()
            if auto_state.last_holder and not merged_auto.get("lease_holder"):
                merged_auto["lease_holder"] = auto_state.last_holder
            if remaining > 0.0 and "stabilization_remaining_s" not in merged_auto:
                merged_auto["stabilization_remaining_s"] = round(remaining, 1)
            enriched["autoscaling"] = merged_auto
    return enriched


class Reader:
    """Synchronous context manager that polls state and metrics from the primary router."""

    def __init__(
        self,
        client: RouterClient,
        *,
        read_s: float | None = None,
        check: Callable[[], None] | None = None,
    ) -> None:
        self.client = client
        self.read_s = READ_SECONDS if read_s is None else read_s
        self.check = check
        self._loop = asyncio.new_event_loop()

    def __enter__(self) -> Reader:
        self._loop.run_until_complete(self.client.__aenter__())
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        try:
            self._cancel_pending()
            self._loop.run_until_complete(self.client.__aexit__(kind, error, traceback))
            self._cancel_pending()
        finally:
            self._loop.close()

    def _cancel_pending(self) -> None:
        """Cancel and drain any pending tasks on the private event loop."""
        pending = [task for task in asyncio.all_tasks(self._loop) if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            self._loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))

    @property
    def url(self) -> str:
        """URL of the router that answered last."""
        return self.client.url

    def fetch(self, url: str) -> tuple[dict[str, Any], str]:
        """Fetch `/narwhal/state` and `/metrics` from the primary router."""
        try:
            return self._loop.run_until_complete(self._read())
        except httpx.HTTPError:
            if self.check is not None:
                self.check()
            raise

    async def _read(self) -> tuple[dict[str, Any], str]:
        """Read the primary router's state JSON and Prometheus metrics text."""
        response = await self.client.read(STATE_PATH, time.monotonic() + self.read_s)
        if response.status_code == 503:
            raise NoController(f"no router controls the fleet: {refusal(response)}")
        response.raise_for_status()
        state = response.json()
        if not isinstance(state, dict):
            raise ValueError(f"router {self.url} answered {STATE_PATH} with no JSON object")
        metrics = await self.client.get(METRICS_PATH, self.read_s)
        metrics.raise_for_status()
        return state, metrics.text
