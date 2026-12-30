"""Router tracking of prefix-cache blocks resident on each engine."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from ..config import EngineSpec
from ..engines.attestation import ATTESTATION_PATH, RESIDENCY_PATH
from ..engines.residency import cached_prefix_blocks, cached_prefix_tokens


@dataclass
class EngineResidency:
    """Prefix-cache block state for one engine synchronized from its sidecar."""

    iid: str
    known: bool = False
    reason: str = "not yet synchronized"
    supported: bool = True
    epoch: str | None = None
    process_start_time_seconds: float | None = None
    sequence: int | None = None
    block_size: int | None = None
    groups: dict[str, tuple[str | None, int | None, set[bytes]]] = field(default_factory=dict)
    group_block_sizes: dict[str, int] = field(default_factory=dict)
    resyncs: int = 0

    def block_sizes(self) -> set[int]:
        """Return all positive block sizes reported by this engine's cache groups."""
        if not self.known:
            return set()
        sizes = {
            size
            for key in self.groups
            if (size := self.group_block_sizes.get(key) or self.block_size) is not None and size > 0
        }
        if not sizes and self.block_size is not None and self.block_size > 0:
            sizes.add(self.block_size)
        return sizes

    def cached_prefix_blocks(self, identities: Sequence[bytes]) -> int:
        """Count leading prompt blocks currently resident in the engine cache."""
        if not self.known:
            return 0
        return cached_prefix_blocks(self.groups.values(), identities, self.block_size)

    def cached_prefix_tokens(self, identities_by_size: dict[int, list[bytes]]) -> int:
        """Count leading prompt tokens resident across all cache groups of this engine."""
        if not self.known:
            return 0
        groups = [
            (kind, window, self.group_block_sizes.get(key) or self.block_size, blocks)
            for key, (kind, window, blocks) in self.groups.items()
        ]
        return cached_prefix_tokens(groups, identities_by_size)

    def forget(self, reason: str, *, supported: bool = True) -> None:
        """Clear cached block state and mark residency unknown with the given reason."""
        self.known = False
        self.supported = supported
        self.reason = reason
        self.epoch = None
        self.sequence = None
        self.groups.clear()
        self.group_block_sizes.clear()


def _sidecar_base(spec: EngineSpec) -> str | None:
    url = spec.attestation_url
    if not url or not url.endswith(ATTESTATION_PATH):
        return None
    return url[: -len(ATTESTATION_PATH)]


class ResidencySubscriptions:
    """Per-engine prefix-cache residency views synchronized from engine sidecars."""

    def __init__(self, engines: Sequence[EngineSpec]) -> None:
        self.views: dict[str, EngineResidency] = {}
        self._specs: dict[str, EngineSpec] = {}
        self.sync(engines)

    def sync(self, engines: Sequence[EngineSpec]) -> None:
        """Align residency views with `engines` and reset any added or changed engine."""
        specs = {spec.iid: spec for spec in engines}
        for iid in set(self.views) - set(specs):
            del self.views[iid]
        for iid, spec in specs.items():
            previous = self._specs.get(iid)
            if iid not in self.views or (previous is not None and previous != spec):
                self.views[iid] = EngineResidency(iid)
        self._specs = specs

    def view(self, iid: str) -> EngineResidency:
        """Return the residency view for an engine."""
        return self.views[iid]

    def block_sizes(self) -> set[int]:
        """Return distinct cache block sizes across engines with known residency."""
        sizes: set[int] = set()
        for view in self.views.values():
            sizes.update(view.block_sizes())
        return sizes

    def match(
        self,
        identities_by_size: dict[int, list[bytes]],
        engines: Iterable[str] | None = None,
    ) -> tuple[dict[str, int], dict[str, int], dict[int, list[bytes]]]:
        """Match prompt block identities and return cached tokens, sequences, and prefixes."""
        views = (
            self.views.items()
            if engines is None
            else [(iid, self.views[iid]) for iid in engines if iid in self.views]
        )
        matched: dict[int, int] = {}
        cached: dict[str, int] = {}
        sequences: dict[str, int] = {}
        for iid, view in views:
            view_sizes = view.block_sizes()
            if not view.known or not view_sizes or not view_sizes.issubset(identities_by_size):
                continue
            tokens = view.cached_prefix_tokens(identities_by_size)
            if tokens > 0:
                cached[iid] = tokens
                for size in view_sizes:
                    matched[size] = max(matched.get(size, 0), tokens // size)
                if view.sequence is not None:
                    sequences[iid] = view.sequence
        return (
            cached,
            sequences,
            {size: identities_by_size[size][:n] for size, n in matched.items()},
        )

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """Build a residency summary dictionary per engine for inspection routes."""
        return {
            iid: {
                "known": view.known,
                "reason": view.reason,
                "epoch": view.epoch,
                "sequence": view.sequence,
                "block_size": view.block_size,
                "resident_blocks": {key: len(group[2]) for key, group in view.groups.items()},
                "resyncs": view.resyncs,
            }
            for iid, view in self.views.items()
        }

    async def refresh(self, client: httpx.AsyncClient) -> None:
        """Refresh every engine view from sidecar incremental events or a full snapshot."""
        await asyncio.gather(*(self._refresh_one(client, iid) for iid in self._specs))

    async def _refresh_one(self, client: httpx.AsyncClient, iid: str) -> None:
        view = self.views.get(iid)
        spec = self._specs.get(iid)
        if view is None or spec is None:
            return
        base = _sidecar_base(spec)
        if base is None:
            view.forget("engine has no attestation sidecar", supported=False)
            return
        try:
            following = view.known and view.epoch is not None and view.sequence is not None
            if following and await self._follow(client, base, view):
                return
            await self._resync(client, base, view)
        except Exception as exc:
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            detail = type(exc).__name__ if status is None else f"HTTP {status}"
            view.forget(f"residency refresh failed: {detail}")

    async def _follow(self, client: httpx.AsyncClient, base: str, view: EngineResidency) -> bool:
        """Apply incremental cache events and return True if sequence continuity held."""
        response = await client.get(
            base + RESIDENCY_PATH + "/events", params={"after": view.sequence}
        )
        if response.status_code == 410:
            return False
        response.raise_for_status()
        body = response.json()
        if body["epoch"] != view.epoch:
            return False
        view.block_size = body["block_size"]
        view.reason = body.get("reason", view.reason)
        for change in body["changes"]:
            if view.sequence is None or change["sequence"] != view.sequence + 1:
                return False
            self._apply(view, change)
        return True

    async def _resync(self, client: httpx.AsyncClient, base: str, view: EngineResidency) -> None:
        """Replace an engine view with a full residency snapshot from its sidecar."""
        response = await client.get(base + RESIDENCY_PATH)
        if response.status_code == 404:
            view.forget("engine does not publish cache events", supported=False)
            return
        response.raise_for_status()
        snapshot: dict[str, Any] = response.json()
        view.resyncs += 1
        view.supported = True
        view.epoch = snapshot["epoch"]
        view.process_start_time_seconds = snapshot["process_start_time_seconds"]
        view.sequence = snapshot["sequence"]
        view.block_size = snapshot["block_size"]
        view.known = bool(snapshot["known"])
        view.reason = snapshot["reason"]
        view.groups = {
            str(group["group"]): (
                group["kind"],
                group.get("sliding_window"),
                {bytes.fromhex(i) for i in group["identities"]},
            )
            for group in snapshot["groups"]
        }
        view.group_block_sizes = {
            str(group["group"]): int(size)
            for group in snapshot["groups"]
            if (size := group.get("block_size")) is not None
        }

    @staticmethod
    def _apply(view: EngineResidency, change: dict[str, Any]) -> None:
        view.sequence = change["sequence"]
        if change["cleared"]:
            view.groups.clear()
            view.group_block_sizes.clear()
        for key, delta in change["groups"].items():
            kind, window, blocks = view.groups.get(key, (None, None, set()))
            blocks.difference_update(bytes.fromhex(i) for i in delta["removed"])
            blocks.update(bytes.fromhex(i) for i in delta["stored"])
            view.groups[key] = (
                delta.get("kind", kind),
                delta.get("sliding_window", window),
                blocks,
            )
            size = delta.get("block_size")
            if size is not None:
                view.group_block_sizes[key] = int(size)
