"""Router tracking of prefix-cache blocks resident on each engine."""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, overload

import httpx

from ..config import EngineSpec
from ..engines.attestation import ATTESTATION_PATH, RESIDENCY_PATH
from ..engines.residency import (
    cached_prefix_blocks,
    cached_prefix_tokens,
    tiered_cached_prefix_tokens,
)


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
    host_known: bool = False
    host_reason: str = "not yet synchronized"
    host_block_size: int | None = None
    host_pool: str | None = None
    host_groups: dict[str, tuple[str | None, int | None, set[bytes]]] = field(default_factory=dict)
    host_group_block_sizes: dict[str, int] = field(default_factory=dict)
    host_group_pools: dict[str, str] = field(default_factory=dict)
    resyncs: int = 0

    def gpu_block_sizes(self) -> set[int]:
        """Return all positive block sizes reported by this engine's GPU cache groups."""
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

    def host_block_sizes(self) -> set[int]:
        """Return all positive block sizes reported by this engine's host cache groups."""
        if not self.known or not self.host_known:
            return set()
        sizes = {
            size
            for key in self.host_groups
            if (size := self.host_group_block_sizes.get(key) or self.host_block_size) is not None
            and size > 0
        }
        if not sizes and self.host_block_size is not None and self.host_block_size > 0:
            sizes.add(self.host_block_size)
        return sizes

    def block_sizes(self) -> set[int]:
        """Return all positive block sizes reported by this engine's GPU and host cache groups."""
        return self.gpu_block_sizes() | self.host_block_sizes()

    def shared_pools(self) -> set[str]:
        """Return non-empty shared host KV pool identifiers attached to this engine."""
        if not self.known or not self.host_known:
            return set()
        pools = {pool for pool in self.host_group_pools.values() if pool}
        if self.host_pool:
            pools.add(self.host_pool)
        return pools

    def cached_prefix_blocks(self, identities: Sequence[bytes]) -> int:
        """Count leading prompt blocks currently resident in the engine GPU cache."""
        if not self.known:
            return 0
        return cached_prefix_blocks(self.groups.values(), identities, self.block_size)

    def cached_prefix_tokens(self, identities_by_size: dict[int, list[bytes]]) -> int:
        """Count leading prompt tokens resident across all GPU cache groups of this engine."""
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
        self.host_known = False
        self.host_reason = reason
        self.host_block_size = None
        self.host_pool = None
        self.host_groups.clear()
        self.host_group_block_sizes.clear()
        self.host_group_pools.clear()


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

    def has_host_cache(self) -> bool:
        """Return True when any known engine view tracks host-RAM cache blocks or a shared pool."""
        return any(
            view.known and view.host_known and (view.host_groups or view.host_pool)
            for view in self.views.values()
        )

    def unbacked_gpu_blocks(self, iid: str, prefill_peers: Collection[str] | None = None) -> int:
        """Count GPU block identities unique to `iid` and not backed in a reachable pool."""
        view = self.views.get(iid)
        if view is None or not view.known or not view.groups:
            return 0
        own_gpu: set[bytes] = set()
        for _, _, blocks in view.groups.values():
            own_gpu.update(blocks)
        if not own_gpu:
            return 0
        other_prefill = {
            peer_iid: peer
            for peer_iid, peer in self.views.items()
            if peer_iid != iid
            and peer.known
            and (prefill_peers is None or peer_iid in prefill_peers)
        }
        backed: set[bytes] = set()
        for peer in other_prefill.values():
            for _, _, blocks in peer.groups.values():
                backed.update(blocks)
        shared_pools = view.shared_pools()
        reachable_pools = (
            shared_pools
            & {
                pool
                for peer in other_prefill.values()
                if peer.host_known
                for pool in peer.shared_pools()
            }
            if shared_pools
            else set()
        )
        if reachable_pools:
            for peer in self.views.values():
                if not peer.known or not peer.host_known:
                    continue
                for key, (_, _, blocks) in peer.host_groups.items():
                    pool = peer.host_group_pools.get(key) or peer.host_pool
                    if pool in reachable_pools:
                        backed.update(blocks)
        return len(own_gpu - backed)

    def unbacked_eviction_blocks(
        self, iid: str, *, surviving_peers: Collection[str] | None = None
    ) -> int:
        """Count unique GPU and local host-RAM blocks lost when `iid` leaves the fleet."""
        view = self.views.get(iid)
        if view is None or not view.known:
            return 0
        own_gpu: set[bytes] = set()
        for _, _, blocks in view.groups.values():
            own_gpu.update(blocks)
        peers = {
            peer_iid: peer
            for peer_iid, peer in self.views.items()
            if peer_iid != iid
            and peer.known
            and (surviving_peers is None or peer_iid in surviving_peers)
        }
        surviving_pools = {
            pool for peer in peers.values() if peer.host_known for pool in peer.shared_pools()
        }
        own_local_host: set[bytes] = set()
        own_shared_host: set[bytes] = set()
        if view.host_known:
            for key, (_, _, blocks) in view.host_groups.items():
                pool = view.host_group_pools.get(key) or view.host_pool
                if pool and pool in surviving_pools:
                    own_shared_host.update(blocks)
                else:
                    own_local_host.update(blocks)
        candidates = own_gpu | own_local_host
        if not candidates:
            return 0
        backed: set[bytes] = set(own_shared_host)
        for peer in peers.values():
            for _, _, blocks in peer.groups.values():
                backed.update(blocks)
            if peer.host_known:
                for _, _, blocks in peer.host_groups.values():
                    backed.update(blocks)
        return len(candidates - backed)

    def _accessible_host_groups(
        self, view: EngineResidency
    ) -> dict[str, tuple[str | None, int | None, int | None, set[bytes]]]:
        if not view.known or not view.host_known:
            return {}
        pools = view.shared_pools()
        if not view.host_groups and not pools:
            return {}
        merged: dict[str, tuple[str | None, int | None, int | None, set[bytes]]] = {
            key: (
                kind,
                window,
                view.host_group_block_sizes.get(key) or view.host_block_size,
                set(blocks),
            )
            for key, (kind, window, blocks) in view.host_groups.items()
        }
        if not pools:
            return merged
        for peer in self.views.values():
            if peer is view or not peer.known or not peer.host_known:
                continue
            for key, (kind, window, blocks) in peer.host_groups.items():
                peer_pool = peer.host_group_pools.get(key) or peer.host_pool
                if peer_pool not in pools:
                    continue
                peer_size = peer.host_group_block_sizes.get(key) or peer.host_block_size
                existing = merged.get(key)
                if existing is None:
                    merged[key] = (kind, window, peer_size, set(blocks))
                    continue
                e_kind, e_window, e_size, e_blocks = existing
                if (e_size and peer_size and e_size != peer_size) or (
                    e_kind is not None and kind is not None and e_kind != kind
                ):
                    continue
                e_blocks.update(blocks)
                merged[key] = (
                    e_kind if e_kind is not None else kind,
                    e_window if e_window is not None else window,
                    e_size or peer_size,
                    e_blocks,
                )
        return merged

    @overload
    def match(
        self,
        identities_by_size: dict[int, list[bytes]],
        engines: Iterable[str] | None = None,
        *,
        tiers: Literal[False] = False,
    ) -> tuple[dict[str, int], dict[str, int], dict[int, list[bytes]]]: ...

    @overload
    def match(
        self,
        identities_by_size: dict[int, list[bytes]],
        engines: Iterable[str] | None = None,
        *,
        tiers: Literal[True],
    ) -> tuple[dict[str, tuple[int, int]], dict[str, int], dict[int, list[bytes]]]: ...

    def match(
        self,
        identities_by_size: dict[int, list[bytes]],
        engines: Iterable[str] | None = None,
        *,
        tiers: bool = False,
    ) -> tuple[dict[str, Any], dict[str, int], dict[int, list[bytes]]]:
        """Match prompt block identities and return cached tokens, sequences, and prefixes."""
        views = (
            self.views.items()
            if engines is None
            else [(iid, self.views[iid]) for iid in engines if iid in self.views]
        )
        matched: dict[int, int] = {}
        cached: dict[str, Any] = {}
        sequences: dict[str, int] = {}
        for iid, view in views:
            if not view.known:
                continue
            gpu_sizes = view.gpu_block_sizes()
            gpu_tokens = (
                view.cached_prefix_tokens(identities_by_size)
                if gpu_sizes and gpu_sizes.issubset(identities_by_size)
                else 0
            )
            if not tiers:
                if gpu_tokens > 0:
                    cached[iid] = gpu_tokens
                    for size in gpu_sizes:
                        matched[size] = max(matched.get(size, 0), gpu_tokens // size)
                    if view.sequence is not None:
                        sequences[iid] = view.sequence
                continue
            host_map = self._accessible_host_groups(view)
            host_sizes = {size for _, _, size, _ in host_map.values() if size and size > 0}
            if view.host_known and view.host_block_size and view.host_block_size > 0:
                host_sizes.add(view.host_block_size)
            used_sizes = set(gpu_sizes)
            host_tokens = 0
            if host_map and (gpu_sizes | host_sizes).issubset(identities_by_size):
                gpu_map = {
                    key: (kind, window, view.group_block_sizes.get(key) or view.block_size, blocks)
                    for key, (kind, window, blocks) in view.groups.items()
                }
                total_tokens = tiered_cached_prefix_tokens(gpu_map, host_map, identities_by_size)
                host_tokens = max(0, total_tokens - gpu_tokens)
            if host_tokens > 0 or (view.host_known and host_sizes):
                used_sizes |= host_sizes
            total = gpu_tokens + host_tokens
            if total > 0:
                cached[iid] = (gpu_tokens, host_tokens)
                for size in used_sizes:
                    if size in identities_by_size:
                        matched[size] = max(matched.get(size, 0), total // size)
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
                "host_known": view.host_known,
                "host_reason": view.host_reason,
                "host_block_size": view.host_block_size,
                "host_pool": view.host_pool,
                "host_resident_blocks": {
                    key: len(group[2]) for key, group in view.host_groups.items()
                },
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
        if "host_known" in body:
            view.host_known = bool(body["host_known"])
        if "host_reason" in body:
            view.host_reason = str(body["host_reason"])
        if "host_block_size" in body:
            view.host_block_size = body["host_block_size"]
        if "host_pool" in body:
            view.host_pool = body["host_pool"]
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
        view.host_known = bool(snapshot.get("host_known", False))
        view.host_reason = str(
            snapshot.get("host_reason", "host cache not reported" if view.known else view.reason)
        )
        view.host_block_size = snapshot.get("host_block_size")
        view.host_pool = snapshot.get("host_pool")
        host_rows = snapshot.get("host_groups") or []
        view.host_groups = {
            str(group["group"]): (
                group["kind"],
                group.get("sliding_window"),
                {bytes.fromhex(i) for i in group["identities"]},
            )
            for group in host_rows
        }
        view.host_group_block_sizes = {
            str(group["group"]): int(size)
            for group in host_rows
            if (size := group.get("block_size")) is not None
        }
        view.host_group_pools = {
            str(group["group"]): str(pool) for group in host_rows if (pool := group.get("pool"))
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
        if change.get("host_cleared"):
            view.host_groups.clear()
            view.host_group_block_sizes.clear()
            view.host_group_pools.clear()
        for key, delta in (change.get("host_groups") or {}).items():
            kind, window, blocks = view.host_groups.get(key, (None, None, set()))
            blocks.difference_update(bytes.fromhex(i) for i in delta["removed"])
            blocks.update(bytes.fromhex(i) for i in delta["stored"])
            view.host_groups[key] = (
                delta.get("kind", kind),
                delta.get("sliding_window", window),
                blocks,
            )
            size = delta.get("block_size")
            if size is not None:
                view.host_group_block_sizes[key] = int(size)
            pool = delta.get("pool")
            if isinstance(pool, str) and pool:
                view.host_group_pools[key] = pool
