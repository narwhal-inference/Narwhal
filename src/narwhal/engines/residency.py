"""In-memory index of resident KV cache blocks built from engine cache events."""

from __future__ import annotations

import math
import threading
from collections import Counter, deque
from collections.abc import (
    Callable,
    Collection,
    Hashable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field
from typing import Any, cast

from .kv_events import (
    GPU_MEDIUM,
    HOST_MEDIUMS,
    CacheCleared,
    CacheEvent,
    RemovedBlocks,
    StoredBlocks,
    is_gpu_medium,
    is_host_medium,
    matched_identities,
    stored_identities,
)

MAX_RESIDENT_BLOCKS = 1_000_000
MAX_HOST_RESIDENT_BLOCKS = 1_000_000
MAX_TRACKED_PAGES = 4_000_000
# Each retained block identity costs about 50 bytes in the sidecar. A router that falls behind
# this change window resynchronizes from a full snapshot.
MAX_RETAINED_CHANGES = 1_000
MAX_RETAINED_CHANGE_BLOCKS = 100_000
FULL_KINDS = frozenset({None, "full_attention", "mla_attention", "sink_full_attention"})
DRAFT_KINDS = frozenset(
    {
        "mtp",
        "mtp_attention",
        "draft",
        "draft_attention",
        "draft_full_attention",
        "draft_mla_attention",
        "speculative",
        "eagle",
        "eagle3",
    }
)
WINDOW_KINDS = frozenset({"sliding_window", "sliding_window_mla", "draft_sliding_window"})
BOUNDARY_KINDS = frozenset({"mamba"})


def _typed(value: Any, kinds: type | tuple[type, ...], name: str, optional: bool = False) -> Any:
    if (value is None and optional) or (isinstance(value, kinds) and type(value) is not bool):
        return value
    raise ValueError(f"saved {name} has the wrong type")


def _records(value: Any, width: int, name: str) -> list[list[Any]]:
    if not isinstance(value, list) or not all(
        isinstance(item, list) and len(item) == width for item in value
    ):
        raise ValueError(f"saved {name} must be a list of {width}-item lists")
    return value


def _shared(shared: dict[Any, Any], value: Any) -> Any:
    return shared.setdefault(value, value)


def _count(value: Any, name: str) -> int:
    if _typed(value, int, name) < 1:
        raise ValueError(f"saved {name} must be positive")
    return int(value)


class Records:
    """Lazy list view over snapshotted dictionary keys and values for serialization."""

    def __init__(self, entries: dict[Any, Any], build: Callable[[Any, Any], list[Any]]) -> None:
        # Two reference lists use roughly one-third the memory of a shallow dict copy.
        self._keys = list(entries)
        self._values = list(entries.values())
        self._build = build

    def __len__(self) -> int:
        return len(self._keys)

    def __iter__(self) -> Iterator[list[Any]]:
        return map(self._build, self._keys, self._values)


def _plain(value: Any) -> Any:
    if isinstance(value, Records):
        return list(value)
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return value


@dataclass
class _Group:
    kind: str | None
    window: int | None = None
    block_size: int | None = None
    pool: str | None = None
    blocks: dict[Hashable, list[Any]] = field(default_factory=dict)
    names: Counter[bytes] = field(default_factory=Counter)

    def add(self, block_hash: Hashable, identity: bytes | None) -> None:
        entry = self.blocks.setdefault(block_hash, [identity, 0])
        if entry[0] is None and identity is not None:
            entry[0] = identity
            self.names[identity] += entry[1]
        entry[1] += 1
        if entry[0] is not None:
            self.names[entry[0]] += 1

    def discard(self, block_hash: Hashable) -> None:
        entry = self.blocks.get(block_hash)
        if entry is None:
            return
        entry[1] -= 1
        if entry[1] == 0:
            del self.blocks[block_hash]
        if entry[0] is not None:
            self.names[entry[0]] -= 1
            if self.names[entry[0]] == 0:
                del self.names[entry[0]]


@dataclass(slots=True)
class _Page:
    parent: Hashable | None
    tokens: tuple[int, ...]
    offset: int
    run_parent: Hashable | None
    extras: tuple[object, ...] | None
    copies: int = 1


def _page_record(key: Hashable, page: _Page) -> list[Any]:
    extras = None if page.extras is None else list(page.extras)
    return [key, page.parent, list(page.tokens), page.offset, page.run_parent, extras, page.copies]


class PageRuns:
    """Accumulator that coalesces sub-block cache pages into minimum-token runs."""

    def __init__(self, min_tokens: int, *, mediums: Collection[str | None] | None = None) -> None:
        self.min_tokens = min_tokens
        self._mediums = frozenset((None, GPU_MEDIUM) if mediums is None else mediums)
        self._pages: dict[Hashable, _Page] = {}

    def __len__(self) -> int:
        return len(self._pages)

    def clear(self) -> None:
        """Clear all tracked cache pages."""
        self._pages.clear()

    def records(self) -> Records:
        """Snapshot tracked pages as lazy serialization records for `restore`."""
        return Records(self._pages, _page_record)

    def restore(self, saved: Any, shared: dict[Any, Any] | None = None) -> None:
        """Replace tracked pages with saved records."""
        # `shared` interns decoded hashes so restored tables share one object per unique hash.
        shared = {} if shared is None else shared
        pages: dict[Hashable, _Page] = {}
        for key, parent, tokens, offset, run_parent, extras, copies in _records(saved, 7, "pages"):
            if not isinstance(tokens, list) or not all(type(t) is int for t in tokens):
                raise ValueError("saved page tokens must be integers")
            pages[_shared(shared, _typed(key, (bytes, int), "page hash"))] = _Page(
                _shared(shared, _typed(parent, (bytes, int), "page parent", optional=True)),
                tuple(tokens),
                _typed(offset, int, "page offset"),
                _shared(shared, _typed(run_parent, (bytes, int), "run parent", optional=True)),
                None if extras is None else tuple(_typed(extras, list, "page extras")),
                _count(copies, "page copies"),
            )
        self._pages = pages

    def coarsen(self, events: Sequence[CacheEvent]) -> list[CacheEvent]:
        """Coalesce sub-block page events into whole-run cache events."""
        out: list[CacheEvent] = []
        for event in events:
            if isinstance(event, CacheCleared):
                self._pages.clear()
                out.append(event)
            elif isinstance(event, StoredBlocks):
                out += self._store(event)
            else:
                out += self._remove(event)
        return out

    def _store(self, event: StoredBlocks) -> list[CacheEvent]:
        size = event.block_size
        if not event.complete or size >= self.min_tokens or event.medium not in self._mediums:
            return [event]
        pages = -(-self.min_tokens // size)
        if event.parent_hash is None:
            offset, run_parent = 0, None
        elif (parent := self._pages.get(event.parent_hash)) is not None:
            offset = parent.offset % pages
            run_parent = event.parent_hash if parent.offset == pages else parent.run_parent
        else:
            return []
        out: list[CacheEvent] = []
        previous = event.parent_hash
        for index, block_hash in enumerate(event.block_hashes):
            offset += 1
            page = self._pages.get(block_hash)
            if page is None:
                extras = None if event.extra_keys is None else event.extra_keys[index]
                tokens = event.token_ids[index * size : (index + 1) * size]
                self._pages[block_hash] = page = _Page(previous, tokens, offset, run_parent, extras)
            else:
                page.copies += 1
            previous = block_hash
            if offset < pages:
                continue
            run = self._run(block_hash, pages)
            if run is not None:
                tokens, extras = run
                out.append(
                    StoredBlocks(
                        (block_hash,),
                        run_parent,
                        tokens,
                        pages * size,
                        event.adapter,
                        None if extras is None else (extras,),
                        event.group,
                        event.kind,
                        event.medium,
                        event.sliding_window,
                        event.pool,
                    )
                )
            offset, run_parent = 0, block_hash
        return out

    def _run(
        self, last: Hashable, pages: int
    ) -> tuple[tuple[int, ...], tuple[object, ...] | None] | None:
        chunks: list[tuple[int, ...]] = []
        current: Hashable | None = last
        extras: tuple[object, ...] | None = None
        for _ in range(pages):
            page = self._pages.get(current) if current is not None else None
            if page is None:
                return None
            chunks.append(page.tokens)
            current, extras = page.parent, page.extras
        return tuple(t for chunk in reversed(chunks) for t in chunk), extras

    def _remove(self, event: RemovedBlocks) -> list[CacheEvent]:
        if event.medium not in self._mediums:
            return [event]
        ends: list[Hashable] = []
        for block_hash in event.block_hashes:
            page = self._pages.get(block_hash)
            if page is None:
                # Pages of at least min_tokens bypass buffering and are stored directly as blocks.
                ends.append(block_hash)
                continue
            page.copies -= 1
            if page.copies == 0:
                del self._pages[block_hash]
            if page.offset == -(-self.min_tokens // len(page.tokens)):
                ends.append(block_hash)
        return [RemovedBlocks(tuple(ends), event.group, event.medium, event.pool)] if ends else []


def _block_record(block_hash: Hashable, entry: list[Any]) -> list[Any]:
    return [block_hash, *entry]


def _named_record(block_hash: Hashable, identity: bytes) -> list[Any]:
    return [block_hash, identity]


@dataclass(frozen=True)
class ResidencyChanges:
    """Incremental KV residency deltas after a given event sequence number."""

    sequence: int
    block_size: int | None
    reason: str
    changes: list[dict[str, Any]]
    host_known: bool = False
    host_block_size: int | None = None
    host_reason: str = ""
    host_pool: str | None = None


class ResidencyIndex:
    """Thread-safe index of resident prefix blocks and bounded incremental change history."""

    def __init__(
        self,
        model: str,
        tokenizer: str,
        *,
        max_blocks: int = MAX_RESIDENT_BLOCKS,
        max_gpu_blocks: int | None = None,
        max_host_blocks: int = MAX_HOST_RESIDENT_BLOCKS,
        max_changes: int = MAX_RETAINED_CHANGES,
        max_change_blocks: int = MAX_RETAINED_CHANGE_BLOCKS,
        min_block_tokens: int | None = None,
        max_pages: int = MAX_TRACKED_PAGES,
        max_host_pages: int | None = None,
        host_pool: str | None = None,
    ) -> None:
        self.model = model
        self.tokenizer = tokenizer
        gpu_limit = max_blocks if max_gpu_blocks is None else max_gpu_blocks
        self.max_blocks = gpu_limit
        self.max_gpu_blocks = gpu_limit
        self.max_host_blocks = max_host_blocks
        self._runs = None if min_block_tokens is None else PageRuns(min_block_tokens)
        self._host_runs = (
            None if min_block_tokens is None else PageRuns(min_block_tokens, mediums=HOST_MEDIUMS)
        )
        self.max_pages = max_pages
        self.max_host_pages = max_pages if max_host_pages is None else max_host_pages
        self.host_pool = host_pool
        self._lock = threading.Lock()
        self._groups: dict[int | None, _Group] = {}
        self._named: dict[Hashable, bytes] = {}
        self._host_groups: dict[int | None, _Group] = {}
        self._changes: deque[dict[str, Any]] = deque()
        self.max_changes = max_changes
        self.max_change_blocks = max_change_blocks
        self._change_blocks = 0
        self._touched: dict[int | None, dict[bytes, bool]] = {}
        self._host_touched: dict[int | None, dict[bytes, bool]] = {}
        self.known = False
        self.reason = "no cache events observed"
        self.host_known = False
        self.host_reason = "no cache events observed"
        self.sequence: int | None = None
        self.block_size: int | None = None
        self.host_block_size: int | None = None
        self.current = True

    def set_current(self, current: bool) -> None:
        """Record whether the index is synchronized with the live cache-event stream."""
        with self._lock:
            self.current = current

    def apply(self, sequence: int, events: Sequence[CacheEvent | None] | None) -> None:
        """Apply a batch of cache events at the given sequence number."""
        with self._lock:
            if self.sequence is not None and sequence <= self.sequence:
                return
            if self.sequence is None and sequence != 0:
                self._lose(f"history before sequence {sequence} is unavailable")
            elif self.sequence is not None and sequence != self.sequence + 1:
                self._lose(f"sequence gap after {self.sequence}")
            elif self.sequence is None:
                self.known = True
                self.reason = "complete event history"
                self.host_known = True
                self.host_reason = "complete event history"
            elif self.sequence == -1 and self.known:
                self.reason = "complete event history"
                if self.host_known:
                    self.host_reason = "complete event history"
            self.sequence = sequence
            if events is None or any(event is None for event in events):
                self._lose(f"unreadable cache event in sequence {sequence}")
                return
            host_cleared = False
            host_page_overflow = False
            if self._runs is not None:
                events = self._runs.coarsen(cast(Sequence[CacheEvent], events))
                if len(self._runs) > self.max_pages:
                    self._lose(f"index tracks more than {self.max_pages} cache pages")
                    return
            if self._host_runs is not None:
                if self.host_known:
                    events = self._host_runs.coarsen(cast(Sequence[CacheEvent], events))
                else:
                    clear_positions = [
                        i for i, e in enumerate(events) if isinstance(e, CacheCleared)
                    ]
                    if clear_positions:
                        cut = clear_positions[-1] + 1
                        self._host_runs.clear()
                        events = [
                            *cast(Sequence[CacheEvent], events[:cut]),
                            *self._host_runs.coarsen(cast(Sequence[CacheEvent], events[cut:])),
                        ]
                if len(self._host_runs) > self.max_host_pages:
                    host_page_overflow = True
                    self._lose_host(
                        f"host index tracks more than {self.max_host_pages} cache pages"
                    )
                    host_cleared = True
            cleared = False
            self._touched = {}
            self._host_touched = {}
            deferred_gpu: list[StoredBlocks] = []
            deferred_host: list[StoredBlocks] = []
            for event in events:
                if isinstance(event, StoredBlocks) and not event.complete:
                    if is_gpu_medium(event.medium):
                        deferred_gpu.append(event)
                    elif is_host_medium(event.medium):
                        deferred_host.append(event)
                    continue
                if not isinstance(event, StoredBlocks):
                    for partial in deferred_gpu if self.known else ():
                        self._store(partial)
                    deferred_gpu.clear()
                    for partial in deferred_host if self.known and self.host_known else ():
                        if not self._store_host(partial):
                            host_cleared = True
                    deferred_host.clear()
                if isinstance(event, CacheCleared):
                    self._reset("cache reset")
                    if host_page_overflow:
                        self._lose_host(
                            f"host index tracks more than {self.max_host_pages} cache pages"
                        )
                    cleared = True
                    host_cleared = True
                    self._touched = {}
                    self._host_touched = {}
                elif self.known and isinstance(event, StoredBlocks):
                    if is_gpu_medium(event.medium):
                        self._store(event)
                    elif (
                        is_host_medium(event.medium)
                        and self.host_known
                        and not self._store_host(event)
                    ):
                        host_cleared = True
                elif self.known and isinstance(event, RemovedBlocks):
                    if is_gpu_medium(event.medium):
                        self._remove(event)
                    elif is_host_medium(event.medium) and self.host_known:
                        self._remove_host(event)
            for partial in deferred_gpu if self.known else ():
                self._store(partial)
            for partial in deferred_host if self.known and self.host_known else ():
                if not self._store_host(partial):
                    host_cleared = True
            if (
                self.known
                and sum(len(g.blocks) for g in self._groups.values()) > self.max_gpu_blocks
            ):
                self._lose(f"index exceeds {self.max_gpu_blocks} resident blocks")
            if (
                self.known
                and self.host_known
                and sum(len(g.blocks) for g in self._host_groups.values()) > self.max_host_blocks
            ):
                self._lose_host(f"host index exceeds {self.max_host_blocks} resident blocks")
                host_cleared = True
            if self.known:
                self._record(sequence, cleared, host_cleared)

    def _record_tier(
        self,
        touched_map: dict[int | None, dict[bytes, bool]],
        groups_map: dict[int | None, _Group],
        *,
        include_pool: bool = False,
    ) -> tuple[dict[str, dict[str, Any]], int]:
        groups: dict[str, dict[str, Any]] = {}
        size = 0
        for key, touched in touched_map.items():
            group = groups_map.get(key)
            names = group.names if group is not None else Counter()
            stored = [i for i, before in touched.items() if not before and names[i] > 0]
            removed = [i for i, before in touched.items() if before and names[i] == 0]
            size += len(stored) + len(removed)
            entry: dict[str, Any] = {
                "kind": None if group is None else group.kind,
                "sliding_window": None if group is None else group.window,
                "block_size": None if group is None else group.block_size,
                "stored": stored,
                "removed": removed,
            }
            if include_pool:
                entry["pool"] = None if group is None else group.pool
            groups[str(key)] = entry
        return groups, size

    def _record(self, sequence: int, cleared: bool, host_cleared: bool = False) -> None:
        groups, gpu_size = self._record_tier(self._touched, self._groups)
        host_groups, host_size = self._record_tier(
            self._host_touched, self._host_groups, include_pool=True
        )
        size = gpu_size + host_size
        self._touched = {}
        self._host_touched = {}
        self._changes.append(
            {
                "sequence": sequence,
                "cleared": cleared,
                "groups": groups,
                "host_cleared": host_cleared,
                "host_groups": host_groups,
                "size": size,
            }
        )
        self._change_blocks += size
        while len(self._changes) > 1 and (
            len(self._changes) > self.max_changes or self._change_blocks > self.max_change_blocks
        ):
            self._change_blocks -= self._changes.popleft()["size"]

    def mark_empty(self) -> None:
        """Initialize the index as known and empty when the engine has not published any events."""
        with self._lock:
            if self.sequence is None:
                self._reset("no cache events published")
                self.sequence = -1

    def contents(self) -> dict[str, Any] | None:
        """Snapshot the index tables as `Records` views for streaming serialization, or None."""
        # Call only from the event thread and consume the Records before the next apply() call.
        # The lock protects only the shallow key/value list copies.
        with self._lock:
            if not self.known or self.sequence is None:
                return None
            return {
                "model": self.model,
                "tokenizer": self.tokenizer,
                "sequence": self.sequence,
                "block_size": self.block_size,
                "groups": [
                    [key, g.kind, g.window, Records(g.blocks, _block_record), g.block_size]
                    for key, g in self._groups.items()
                ],
                "named": Records(self._named, _named_record),
                "pages": None if self._runs is None else self._runs.records(),
                "host_known": self.host_known,
                "host_reason": self.host_reason,
                "host_block_size": self.host_block_size,
                "host_pool": self.host_pool,
                "host_groups": [
                    [
                        key,
                        g.kind,
                        g.window,
                        Records(g.blocks, _block_record),
                        g.block_size,
                        g.pool,
                    ]
                    for key, g in self._host_groups.items()
                ],
                "host_pages": None if self._host_runs is None else self._host_runs.records(),
            }

    def state(self) -> dict[str, Any] | None:
        """Export the current index state as plain lists and dicts for `restore`, or None."""
        contents = self.contents()
        return None if contents is None else _plain(contents)

    def _restore_groups(
        self,
        raw_groups: Any,
        default_block_size: int | None,
        shared: dict[Any, Any],
        *,
        allow_pool: bool = False,
    ) -> dict[int | None, _Group]:
        widths = (4, 5, 6) if allow_pool else (4, 5)
        if not isinstance(raw_groups, list) or not all(
            isinstance(item, list) and len(item) in widths for item in raw_groups
        ):
            label = "4- to 6-item" if allow_pool else "4- or 5-item"
            raise ValueError(f"saved groups must be a list of {label} lists")
        groups: dict[int | None, _Group] = {}
        for row in raw_groups:
            key, kind, window, blocks = row[:4]
            group_size = row[4] if len(row) >= 5 else default_block_size
            pool = row[5] if len(row) == 6 else None
            if group_size is not None:
                _count(group_size, "group block size")
            group = _Group(
                _typed(kind, str, "group kind", optional=True),
                _typed(window, int, "sliding window", optional=True),
                group_size,
                _typed(pool, str, "group pool", optional=True),
            )
            for block_hash, identity, copies in _records(blocks, 3, "blocks"):
                identity = _shared(shared, _typed(identity, bytes, "identity", optional=True))
                group.blocks[_shared(shared, _typed(block_hash, (bytes, int), "block hash"))] = [
                    identity,
                    _count(copies, "block copies"),
                ]
                if identity is not None:
                    group.names[identity] += copies
            groups[_typed(key, int, "group", optional=True)] = group
        return groups

    def restore(self, state: Any) -> None:
        """Populate an empty index from saved `state` data before any events arrive."""
        if not isinstance(state, dict):
            raise ValueError("saved index must be a map")
        if (state.get("model"), state.get("tokenizer")) != (self.model, self.tokenizer):
            raise ValueError("saved index belongs to another model or engine contract")
        if (state.get("pages") is None) != (self._runs is None):
            raise ValueError("saved index belongs to another backend")
        sequence = _typed(state.get("sequence"), int, "sequence")
        if sequence < -1:
            raise ValueError("saved sequence must be -1 or more")
        block_size = state.get("block_size")
        if block_size is not None:
            _count(block_size, "block size")
        # Unpacking allocates a new object per hash occurrence. Intern hashes to save memory.
        shared: dict[Any, Any] = {}
        groups = self._restore_groups(state.get("groups"), block_size, shared)
        if sum(len(group.blocks) for group in groups.values()) > self.max_gpu_blocks:
            raise ValueError(f"saved index has more than {self.max_gpu_blocks} resident blocks")
        named = {
            _shared(shared, _typed(block_hash, (bytes, int), "block hash")): _shared(
                shared, _typed(identity, bytes, "identity")
            )
            for block_hash, identity in _records(state.get("named"), 2, "names")
        }
        has_host = "host_groups" in state
        host_block_size = state.get("host_block_size") if has_host else None
        if host_block_size is not None:
            _count(host_block_size, "host block size")
        host_groups: dict[int | None, _Group] = (
            self._restore_groups(state["host_groups"], host_block_size, shared, allow_pool=True)
            if has_host
            else {}
        )
        if sum(len(group.blocks) for group in host_groups.values()) > self.max_host_blocks:
            raise ValueError(
                f"saved host index has more than {self.max_host_blocks} resident blocks"
            )
        raw_host_known = state.get("host_known", True) if has_host else True
        if not isinstance(raw_host_known, bool):
            raise ValueError("saved host_known must be a boolean")
        host_known = raw_host_known
        host_reason = (
            _typed(state.get("host_reason"), str, "host reason")
            if has_host and state.get("host_reason") is not None
            else f"restored at sequence {sequence}"
        )
        saved_pool = (
            _typed(state.get("host_pool"), str, "host pool", optional=True)
            if has_host
            else self.host_pool
        )
        restored_runs: PageRuns | None = None
        if self._runs is not None:
            restored_runs = PageRuns(self._runs.min_tokens, mediums=self._runs._mediums)
            restored_runs.restore(state["pages"], shared)
            if len(restored_runs) > self.max_pages:
                raise ValueError(f"saved index tracks more than {self.max_pages} cache pages")
        restored_host_runs: PageRuns | None = None
        if self._host_runs is not None:
            restored_host_runs = PageRuns(
                self._host_runs.min_tokens, mediums=self._host_runs._mediums
            )
            if has_host and state.get("host_pages") is not None:
                restored_host_runs.restore(state["host_pages"], shared)
                if len(restored_host_runs) > self.max_host_pages:
                    raise ValueError(
                        f"saved host index tracks more than {self.max_host_pages} cache pages"
                    )
        with self._lock:
            if self.sequence is not None:
                raise ValueError("the index has applied cache events")
            self._runs = restored_runs
            self._host_runs = restored_host_runs
            self._groups, self._named = groups, named
            self._host_groups = host_groups
            self.sequence, self.block_size = sequence, block_size
            self.host_block_size = host_block_size
            self.host_known = host_known
            self.host_reason = host_reason
            if self.host_pool is None:
                self.host_pool = saved_pool
            self.known = True
            self.reason = f"restored at sequence {sequence}"

    def lose(self, reason: str) -> None:
        """Invalidate the index until a full cache reset arrives."""
        with self._lock:
            self._lose(reason)

    def _lose(self, reason: str) -> None:
        self._clear()
        if self._runs is not None:
            self._runs.clear()
        if self._host_runs is not None:
            self._host_runs.clear()
        self.known = False
        self.reason = f"{reason}; waiting for a cache reset"
        self.host_known = False
        self.host_reason = self.reason

    def _lose_host(self, reason: str) -> None:
        self._host_groups.clear()
        self._host_touched = {}
        self.host_block_size = None
        if self._host_runs is not None:
            self._host_runs.clear()
        self.host_known = False
        self.host_reason = f"{reason}; waiting for a cache reset"

    def _reset(self, reason: str) -> None:
        self._clear()
        self.known = True
        self.reason = reason
        self.host_known = True
        self.host_reason = reason

    def _clear(self) -> None:
        self._groups.clear()
        self._named.clear()
        self._host_groups.clear()
        self._changes.clear()
        self._change_blocks = 0
        self.host_block_size = None

    def _touch(
        self,
        touched_map: dict[int | None, dict[bytes, bool]],
        key: int | None,
        group: _Group,
        identity: bytes | None,
    ) -> None:
        touched = touched_map.setdefault(key, {})
        if identity is not None and identity not in touched:
            touched[identity] = group.names[identity] > 0

    def _named_for_size(
        self,
        block_hash: Hashable,
        block_size: int,
        preferred: _Group,
        *,
        include_host: bool = False,
        gpu_preferred: _Group | None = None,
    ) -> bytes | None:
        if (entry := preferred.blocks.get(block_hash)) is not None and entry[0] is not None:
            return entry[0]
        if include_host:
            for other in self._host_groups.values():
                if (
                    other is not preferred
                    and (other.block_size or self.host_block_size) == block_size
                    and (entry := other.blocks.get(block_hash)) is not None
                    and entry[0] is not None
                ):
                    return entry[0]
            if (
                gpu_preferred is not None
                and (gpu_preferred.block_size or self.block_size) == block_size
                and (entry := gpu_preferred.blocks.get(block_hash)) is not None
                and entry[0] is not None
            ):
                return entry[0]
        for other in self._groups.values():
            if (
                other is not preferred
                and other is not gpu_preferred
                and (other.block_size or self.block_size) == block_size
                and (entry := other.blocks.get(block_hash)) is not None
                and entry[0] is not None
            ):
                return entry[0]
        return None

    def _store(self, event: StoredBlocks) -> None:
        if not is_gpu_medium(event.medium):
            return
        group = self._groups.get(event.group)
        if group is None:
            group = _Group(event.kind, event.sliding_window, event.block_size)
            self._groups[event.group] = group
        elif group.block_size is None:
            group.block_size = event.block_size
        elif event.block_size != group.block_size:
            self._lose(
                f"cache group {event.group} reports block size {event.block_size}, "
                f"expected {group.block_size}"
            )
            return
        sizes = [g.block_size for g in self._groups.values() if g.block_size is not None]
        self.block_size = min(sizes) if sizes else None
        self._touched.setdefault(event.group, {})
        if event.complete:
            parent = (
                None
                if event.parent_hash is None
                else self._named_for_size(
                    event.parent_hash, event.block_size, group, include_host=self.host_known
                )
            )
            identities: Sequence[bytes | None] | None = stored_identities(
                event, self.model, self.tokenizer, parent
            )
            if identities is None:
                identities = [None] * len(event.block_hashes)
        else:
            same_size: dict[Hashable, bytes] = {}
            for block_hash in event.block_hashes:
                if (
                    identity := self._named_for_size(
                        block_hash, event.block_size, group, include_host=self.host_known
                    )
                ) is not None:
                    same_size[block_hash] = identity
            identities = matched_identities(event, same_size)
        for block_hash, identity in zip(event.block_hashes, identities, strict=True):
            self._touch(self._touched, event.group, group, identity)
            group.add(block_hash, identity)
            if identity is not None:
                self._named[block_hash] = identity

    def _store_host(self, event: StoredBlocks) -> bool:
        if not is_host_medium(event.medium):
            return True
        pool = event.pool if event.pool is not None else self.host_pool
        group = self._host_groups.get(event.group)
        if group is None:
            group = _Group(event.kind, event.sliding_window, event.block_size, pool)
            self._host_groups[event.group] = group
        elif group.block_size is None:
            group.block_size = event.block_size
        elif event.block_size != group.block_size:
            self._lose_host(
                f"host cache group {event.group} reports block size {event.block_size}, "
                f"expected {group.block_size}"
            )
            return False
        if group.pool != pool:
            self._lose_host(
                f"host cache group {event.group} reports pool {pool!r}, expected {group.pool!r}"
            )
            return False
        sizes = [g.block_size for g in self._host_groups.values() if g.block_size is not None]
        self.host_block_size = min(sizes) if sizes else None
        self._host_touched.setdefault(event.group, {})
        if event.complete:
            parent = (
                None
                if event.parent_hash is None
                else self._named_for_size(
                    event.parent_hash,
                    event.block_size,
                    group,
                    include_host=True,
                    gpu_preferred=self._groups.get(event.group),
                )
            )
            identities: Sequence[bytes | None] | None = stored_identities(
                event, self.model, self.tokenizer, parent
            )
            if identities is None:
                identities = [None] * len(event.block_hashes)
        else:
            same_size: dict[Hashable, bytes] = {}
            gpu_preferred = self._groups.get(event.group)
            for block_hash in event.block_hashes:
                if (
                    identity := self._named_for_size(
                        block_hash,
                        event.block_size,
                        group,
                        include_host=True,
                        gpu_preferred=gpu_preferred,
                    )
                ) is not None:
                    same_size[block_hash] = identity
            identities = matched_identities(event, same_size)
        for block_hash, identity in zip(event.block_hashes, identities, strict=True):
            self._touch(self._host_touched, event.group, group, identity)
            group.add(block_hash, identity)
        return True

    def _remove(self, event: RemovedBlocks) -> None:
        if not is_gpu_medium(event.medium):
            return
        self._remove_from_tier(event, self._groups, self._named, self._touched)

    def _remove_host(self, event: RemovedBlocks) -> None:
        if not is_host_medium(event.medium):
            return
        self._remove_from_tier(event, self._host_groups, None, self._host_touched)

    def _remove_from_tier(
        self,
        event: RemovedBlocks,
        groups_map: dict[int | None, _Group],
        named_map: dict[Hashable, bytes] | None,
        touched_map: dict[int | None, dict[bytes, bool]],
    ) -> None:
        groups = (
            list(groups_map.items())
            if event.group is None
            else [(event.group, groups_map[event.group])]
            if event.group in groups_map
            else []
        )
        for block_hash in event.block_hashes:
            for key, group in groups:
                if block_hash in group.blocks:
                    self._touch(touched_map, key, group, group.blocks[block_hash][0])
                    group.discard(block_hash)
            if named_map is not None:
                survivor = next(
                    (
                        entry[0]
                        for g in groups_map.values()
                        if (entry := g.blocks.get(block_hash)) is not None and entry[0] is not None
                    ),
                    None,
                )
                if survivor is None:
                    named_map.pop(block_hash, None)
                else:
                    named_map[block_hash] = survivor

    def snapshot(self) -> dict[str, Any]:
        """Return resident block identities per cache group with the latest sequence number."""
        with self._lock:
            groups = []
            host_groups = []
            if self.known:
                for key, group in sorted(self._groups.items(), key=lambda item: str(item[0])):
                    groups.append(
                        {
                            "group": key,
                            "kind": group.kind,
                            "sliding_window": group.window,
                            "block_size": group.block_size,
                            "identities": [i.hex() for i in group.names],
                            "unnamed": sum(
                                1 for entry in group.blocks.values() if entry[0] is None
                            ),
                        }
                    )
                if self.host_known:
                    for key, group in sorted(
                        self._host_groups.items(), key=lambda item: str(item[0])
                    ):
                        host_groups.append(
                            {
                                "group": key,
                                "kind": group.kind,
                                "sliding_window": group.window,
                                "block_size": group.block_size,
                                "pool": group.pool,
                                "identities": [i.hex() for i in group.names],
                                "unnamed": sum(
                                    1 for entry in group.blocks.values() if entry[0] is None
                                ),
                            }
                        )
            if not self.current and self.known:
                return {
                    "known": False,
                    "reason": "replaying buffered history",
                    "sequence": self.sequence,
                    "block_size": self.block_size,
                    "groups": [],
                    "host_known": False,
                    "host_reason": "replaying buffered history",
                    "host_block_size": self.host_block_size,
                    "host_pool": self.host_pool,
                    "host_groups": [],
                }
            return {
                "known": self.known,
                "reason": self.reason,
                "sequence": self.sequence,
                "block_size": self.block_size,
                "groups": groups,
                "host_known": self.known and self.host_known,
                "host_reason": self.host_reason if self.known else self.reason,
                "host_block_size": self.host_block_size,
                "host_pool": self.host_pool,
                "host_groups": host_groups,
            }

    def changes_after(self, sequence: int) -> ResidencyChanges | None:
        """Return incremental block changes after `sequence`, or None if the caller must resync."""
        with self._lock:
            if not self.known or not self.current or self.sequence is None:
                return None
            if sequence > self.sequence:
                return None
            if sequence == self.sequence:
                return ResidencyChanges(
                    self.sequence,
                    self.block_size,
                    self.reason,
                    [],
                    host_known=self.host_known,
                    host_block_size=self.host_block_size,
                    host_reason=self.host_reason,
                    host_pool=self.host_pool,
                )
            retained = list(self._changes)
            if not retained or retained[0]["sequence"] > sequence + 1:
                return None
            changes = [
                {
                    "sequence": c["sequence"],
                    "cleared": c["cleared"],
                    "groups": {
                        key: {
                            **delta,
                            "stored": [i.hex() for i in delta["stored"]],
                            "removed": [i.hex() for i in delta["removed"]],
                        }
                        for key, delta in c["groups"].items()
                    },
                    "host_cleared": c["host_cleared"],
                    "host_groups": {
                        key: {
                            **delta,
                            "stored": [i.hex() for i in delta["stored"]],
                            "removed": [i.hex() for i in delta["removed"]],
                        }
                        for key, delta in c["host_groups"].items()
                    },
                }
                for c in retained
                if c["sequence"] > sequence
            ]
            return ResidencyChanges(
                self.sequence,
                self.block_size,
                self.reason,
                changes,
                host_known=self.host_known,
                host_block_size=self.host_block_size,
                host_reason=self.host_reason,
                host_pool=self.host_pool,
            )

    def cached_prefix_blocks(self, identities: Sequence[bytes]) -> int:
        """Count leading prefix blocks currently resident across all cache groups."""
        with self._lock:
            if not self.known or not self.current:
                return 0
            groups = [(g.kind, g.window, set(g.names)) for g in self._groups.values()]
            block_size = self.block_size
        return cached_prefix_blocks(groups, identities, block_size)

    def cached_prefix_tokens(self, identities_by_size: dict[int, list[bytes]]) -> int:
        """Count leading prefix tokens resident across all cache groups with per-group sizes."""
        with self._lock:
            if not self.known or not self.current:
                return 0
            groups = [
                (g.kind, g.window, g.block_size or self.block_size, set(g.names))
                for g in self._groups.values()
            ]
        return cached_prefix_tokens(groups, identities_by_size)

    def cached_prefix_tiers(self, identities_by_size: dict[int, list[bytes]]) -> tuple[int, int]:
        """Count leading GPU-resident and additional host-resident prefix tokens."""
        with self._lock:
            if not self.known or not self.current:
                return 0, 0
            gpu_map = {
                str(key): (g.kind, g.window, g.block_size or self.block_size, set(g.names))
                for key, g in self._groups.items()
            }
            host_map = (
                {
                    str(key): (
                        g.kind,
                        g.window,
                        g.block_size or self.host_block_size,
                        set(g.names),
                    )
                    for key, g in self._host_groups.items()
                }
                if self.host_known and self._host_groups
                else {}
            )
        gpu_tokens = cached_prefix_tokens(gpu_map.values(), identities_by_size)
        if not host_map:
            return gpu_tokens, 0
        total_tokens = tiered_cached_prefix_tokens(gpu_map, host_map, identities_by_size)
        return gpu_tokens, max(0, total_tokens - gpu_tokens)


@dataclass
class _MergedGroup:
    kind: str | None
    window: int | None = None
    block_size: int | None = None
    pool: str | None = None
    names: Counter[bytes] = field(default_factory=Counter)


class DpResidencyIndex:
    """Thread-safe merged KV residency index across multiple data-parallel rank streams."""

    def __init__(
        self,
        model: str,
        tokenizer: str,
        *,
        dp_size: int,
        max_blocks: int = MAX_RESIDENT_BLOCKS,
        max_gpu_blocks: int | None = None,
        max_host_blocks: int = MAX_HOST_RESIDENT_BLOCKS,
        max_changes: int = MAX_RETAINED_CHANGES,
        max_change_blocks: int = MAX_RETAINED_CHANGE_BLOCKS,
        min_block_tokens: int | None = None,
        max_pages: int = MAX_TRACKED_PAGES,
        max_host_pages: int | None = None,
        host_pool: str | None = None,
    ) -> None:
        if dp_size < 1:
            raise ValueError(f"dp_size must be at least 1, got {dp_size}")
        self.model = model
        self.tokenizer = tokenizer
        self.dp_size = dp_size
        self._rank_kwargs: dict[str, Any] = {
            "max_blocks": max_blocks,
            "max_gpu_blocks": max_gpu_blocks,
            "max_host_blocks": max_host_blocks,
            "max_changes": 2,
            "max_change_blocks": max_change_blocks,
            "min_block_tokens": min_block_tokens,
            "max_pages": max_pages,
            "max_host_pages": max_host_pages,
            "host_pool": host_pool,
        }
        self._ranks = [
            ResidencyIndex(model, tokenizer, **self._rank_kwargs) for _ in range(dp_size)
        ]
        self._lock = threading.Lock()
        self._merged_gpu: dict[int | None, _MergedGroup] = {}
        self._merged_host: dict[int | None, _MergedGroup] = {}
        self._changes: deque[dict[str, Any]] = deque()
        self.max_changes = max_changes
        self.max_change_blocks = max_change_blocks
        self._change_blocks = 0
        self.host_pool = host_pool
        self.sequence: int | None = None
        self.block_size: int | None = None
        self.host_block_size: int | None = None
        self.current = True

    @property
    def known(self) -> bool:
        """Whether every data-parallel rank currently has a known cache history."""
        return all(rank.known for rank in self._ranks)

    @property
    def host_known(self) -> bool:
        """Whether every data-parallel rank currently has a known host cache history."""
        return all(rank.known and rank.host_known for rank in self._ranks)

    @property
    def reason(self) -> str:
        """Current status reason across all data-parallel ranks."""
        for rank in self._ranks:
            if not rank.known:
                return rank.reason
        return self._ranks[0].reason

    @property
    def host_reason(self) -> str:
        """Current host-tier status reason across all data-parallel ranks."""
        for rank in self._ranks:
            if not rank.known:
                return rank.reason
            if not rank.host_known:
                return rank.host_reason
        return self._ranks[0].host_reason

    def rank_sequence(self, dp_rank: int) -> int | None:
        """Return the last applied sequence number for one data-parallel rank."""
        self._check_rank(dp_rank)
        with self._lock:
            return self._ranks[dp_rank].sequence

    def _check_rank(self, dp_rank: int) -> None:
        if not 0 <= dp_rank < self.dp_size:
            raise ValueError(f"dp_rank must be in 0..{self.dp_size - 1}, got {dp_rank}")

    def set_current(self, current: bool) -> None:
        """Record whether the merged index is synchronized with all live rank streams."""
        with self._lock:
            self.current = current
            for rank in self._ranks:
                rank.set_current(current)

    def mark_empty(self, dp_rank: int | None = None) -> None:
        """Initialize one or all data-parallel ranks as known and empty."""
        if dp_rank is not None:
            self._check_rank(dp_rank)
        with self._lock:
            was_known = self.known
            targets = self._ranks if dp_rank is None else (self._ranks[dp_rank],)
            for rank in targets:
                rank.mark_empty()
            if self.known:
                if self.sequence is None:
                    self.sequence = -1
                if not was_known:
                    self._rebuild_merged()

    def lose(self, reason: str, dp_rank: int | None = None) -> None:
        """Invalidate one or all data-parallel ranks until a full cache reset arrives."""
        if dp_rank is not None:
            self._check_rank(dp_rank)
        with self._lock:
            targets = self._ranks if dp_rank is None else (self._ranks[dp_rank],)
            for rank in targets:
                rank.lose(reason)
            self._clear_merged()

    def apply(
        self,
        sequence: int,
        events: Sequence[CacheEvent | None] | None,
        *,
        dp_rank: int = 0,
    ) -> None:
        """Apply a batch of cache events for `dp_rank` at the given rank sequence number."""
        self.apply_rank(dp_rank, sequence, events)

    def apply_rank(
        self, dp_rank: int, sequence: int, events: Sequence[CacheEvent | None] | None
    ) -> None:
        """Apply a batch of cache events for one data-parallel rank and update merged state."""
        self._check_rank(dp_rank)
        with self._lock:
            rank = self._ranks[dp_rank]
            if rank.sequence is not None and sequence <= rank.sequence:
                return
            was_known = self.known
            was_host_known = self.host_known
            needs_diff = was_known and (
                events is None
                or any(event is None or isinstance(event, CacheCleared) for event in events)
                or (rank.sequence is None and sequence != 0)
                or (rank.sequence is not None and sequence != rank.sequence + 1)
            )
            before_gpu: dict[int | None, set[bytes]] = (
                {key: set(group.names) for key, group in rank._groups.items()} if needs_diff else {}
            )
            before_host: dict[int | None, set[bytes]] = (
                {key: set(group.names) for key, group in rank._host_groups.items()}
                if needs_diff or was_host_known
                else {}
            )
            rank.apply(sequence, events)
            self.sequence = 0 if self.sequence is None else self.sequence + 1
            if not self.known:
                self._clear_merged()
                return
            if not was_known:
                self._rebuild_merged()
                return
            gpu_deltas = self._merge_tier_update(
                rank,
                rank._groups,
                self._merged_gpu,
                before_gpu if needs_diff else None,
                tier_key="groups",
                cleared_key="cleared",
                include_pool=False,
            )
            host_cleared = False
            host_deltas: dict[str, dict[str, Any]] = {}
            if not self.host_known:
                if was_host_known:
                    self._merged_host.clear()
                    self.host_block_size = None
                    host_cleared = True
            elif not was_host_known:
                self._rebuild_host_merged()
                host_cleared = True
            else:
                host_deltas = self._merge_tier_update(
                    rank,
                    rank._host_groups,
                    self._merged_host,
                    before_host,
                    tier_key="host_groups",
                    cleared_key="host_cleared",
                    include_pool=True,
                )
            self._refresh_block_sizes()
            size = sum(len(d["stored"]) + len(d["removed"]) for d in gpu_deltas.values()) + sum(
                len(d["stored"]) + len(d["removed"]) for d in host_deltas.values()
            )
            self._changes.append(
                {
                    "sequence": self.sequence,
                    "cleared": False,
                    "groups": gpu_deltas,
                    "host_cleared": host_cleared,
                    "host_groups": host_deltas,
                    "size": size,
                }
            )
            self._change_blocks += size
            while len(self._changes) > 1 and (
                len(self._changes) > self.max_changes
                or self._change_blocks > self.max_change_blocks
            ):
                self._change_blocks -= self._changes.popleft()["size"]

    def _merge_tier_update(
        self,
        rank: ResidencyIndex,
        rank_groups: dict[int | None, _Group],
        merged_groups: dict[int | None, _MergedGroup],
        before_by_group: dict[int | None, set[bytes]] | None,
        *,
        tier_key: str,
        cleared_key: str,
        include_pool: bool,
    ) -> dict[str, dict[str, Any]]:
        last_change = rank._changes[-1] if rank._changes else None
        use_diff = before_by_group is not None and (last_change is None or last_change[cleared_key])
        deltas: dict[str, dict[str, Any]] = {}
        if use_diff and before_by_group is not None:
            keys = set(before_by_group) | set(rank_groups)
            for key in keys:
                prev = before_by_group.get(key, set())
                group = rank_groups.get(key)
                curr = set(group.names) if group is not None else set()
                rank_stored = curr - prev
                rank_removed = prev - curr
                if not rank_stored and not rank_removed:
                    continue
                self._apply_group_delta(
                    key, group, merged_groups, rank_stored, rank_removed, deltas, include_pool
                )
            return deltas
        if last_change is None:
            return deltas
        for raw_key, change in last_change[tier_key].items():
            key = None if raw_key == "None" else int(raw_key)
            group = rank_groups.get(key)
            self._apply_group_delta(
                key,
                group,
                merged_groups,
                change["stored"],
                change["removed"],
                deltas,
                include_pool,
            )
        return deltas

    def _apply_group_delta(
        self,
        key: int | None,
        group: _Group | None,
        merged_groups: dict[int | None, _MergedGroup],
        rank_stored: Iterable[bytes],
        rank_removed: Iterable[bytes],
        deltas: dict[str, dict[str, Any]],
        include_pool: bool,
    ) -> None:
        merged = merged_groups.get(key)
        if merged is None and group is not None:
            merged = _MergedGroup(group.kind, group.window, group.block_size, group.pool)
            merged_groups[key] = merged
        elif merged is not None and group is not None:
            if merged.kind is None:
                merged.kind = group.kind
            if merged.window is None:
                merged.window = group.window
            if merged.block_size is None:
                merged.block_size = group.block_size
            if merged.pool is None:
                merged.pool = group.pool
        if merged is None:
            return
        stored: list[bytes] = []
        removed: list[bytes] = []
        for identity in rank_stored:
            if merged.names[identity] == 0:
                stored.append(identity)
            merged.names[identity] += 1
        for identity in rank_removed:
            if merged.names[identity] > 0:
                merged.names[identity] -= 1
                if merged.names[identity] == 0:
                    del merged.names[identity]
                    removed.append(identity)
        if stored or removed:
            entry: dict[str, Any] = {
                "kind": merged.kind,
                "sliding_window": merged.window,
                "block_size": merged.block_size,
                "stored": stored,
                "removed": removed,
            }
            if include_pool:
                entry["pool"] = merged.pool
            deltas[str(key)] = entry

    def _clear_merged(self) -> None:
        self._merged_gpu.clear()
        self._merged_host.clear()
        self._changes.clear()
        self._change_blocks = 0
        self.block_size = None
        self.host_block_size = None

    def _rebuild_merged(self) -> None:
        self._merged_gpu.clear()
        self._changes.clear()
        self._change_blocks = 0
        for rank in self._ranks:
            for key, group in rank._groups.items():
                merged = self._merged_gpu.get(key)
                if merged is None:
                    merged = _MergedGroup(group.kind, group.window, group.block_size)
                    self._merged_gpu[key] = merged
                elif merged.block_size is None:
                    merged.block_size = group.block_size
                for identity in group.names:
                    merged.names[identity] += 1
        self._rebuild_host_merged()
        self._refresh_block_sizes()

    def _rebuild_host_merged(self) -> None:
        self._merged_host.clear()
        if not self.host_known:
            self.host_block_size = None
            return
        for rank in self._ranks:
            for key, group in rank._host_groups.items():
                merged = self._merged_host.get(key)
                if merged is None:
                    merged = _MergedGroup(group.kind, group.window, group.block_size, group.pool)
                    self._merged_host[key] = merged
                elif merged.block_size is None:
                    merged.block_size = group.block_size
                for identity in group.names:
                    merged.names[identity] += 1

    def _refresh_block_sizes(self) -> None:
        gpu_sizes = [g.block_size for g in self._merged_gpu.values() if g.block_size is not None]
        self.block_size = min(gpu_sizes) if gpu_sizes else None
        host_sizes = [g.block_size for g in self._merged_host.values() if g.block_size is not None]
        self.host_block_size = min(host_sizes) if host_sizes else None

    def _unnamed_count(self, key: int | None, *, host: bool) -> int:
        total = 0
        for rank in self._ranks:
            groups = rank._host_groups if host else rank._groups
            group = groups.get(key)
            if group is not None:
                total += sum(1 for entry in group.blocks.values() if entry[0] is None)
        return total

    def contents(self) -> dict[str, Any] | None:
        """Snapshot all per-rank index tables for streaming persistence, or None."""
        with self._lock:
            if not self.known or self.sequence is None:
                return None
            ranks = [rank.contents() for rank in self._ranks]
            if any(item is None for item in ranks):
                return None
            return {
                "model": self.model,
                "tokenizer": self.tokenizer,
                "dp_size": self.dp_size,
                "sequence": self.sequence,
                "ranks": ranks,
            }

    def state(self) -> dict[str, Any] | None:
        """Export the merged per-rank index state as plain lists and dicts, or None."""
        contents = self.contents()
        return None if contents is None else _plain(contents)

    def restore(self, state: Any) -> None:
        """Populate an empty multi-DP index from saved per-rank `state` data."""
        if not isinstance(state, dict):
            raise ValueError("saved index must be a map")
        if (state.get("model"), state.get("tokenizer")) != (self.model, self.tokenizer):
            raise ValueError("saved index belongs to another model or engine contract")
        if state.get("dp_size") != self.dp_size:
            raise ValueError("saved index belongs to another data-parallel size")
        sequence = _typed(state.get("sequence"), int, "sequence")
        if sequence < -1:
            raise ValueError("saved sequence must be -1 or more")
        raw_ranks = state.get("ranks")
        if not isinstance(raw_ranks, list) or len(raw_ranks) != self.dp_size:
            raise ValueError(f"saved index must contain {self.dp_size} data-parallel rank states")
        restored = [
            ResidencyIndex(self.model, self.tokenizer, **self._rank_kwargs)
            for _ in range(self.dp_size)
        ]
        for rank, saved_rank in zip(restored, raw_ranks, strict=True):
            rank.restore(saved_rank)
        with self._lock:
            if self.sequence is not None or any(rank.sequence is not None for rank in self._ranks):
                raise ValueError("the index has applied cache events")
            self._ranks = restored
            self.sequence = sequence
            if self.host_pool is None:
                for rank in self._ranks:
                    if rank.host_pool is not None:
                        self.host_pool = rank.host_pool
                        break
            self._rebuild_merged()

    def snapshot(self) -> dict[str, Any]:
        """Return merged resident block identities across all data-parallel ranks."""
        with self._lock:
            known = self.known
            host_known = self.host_known
            if not self.current and known:
                return {
                    "known": False,
                    "reason": "replaying buffered history",
                    "sequence": self.sequence,
                    "block_size": self.block_size,
                    "groups": [],
                    "host_known": False,
                    "host_reason": "replaying buffered history",
                    "host_block_size": self.host_block_size,
                    "host_pool": self.host_pool,
                    "host_groups": [],
                }
            groups = []
            host_groups = []
            if known:
                for key, group in sorted(self._merged_gpu.items(), key=lambda item: str(item[0])):
                    groups.append(
                        {
                            "group": key,
                            "kind": group.kind,
                            "sliding_window": group.window,
                            "block_size": group.block_size,
                            "identities": [i.hex() for i in group.names],
                            "unnamed": self._unnamed_count(key, host=False),
                        }
                    )
                if host_known:
                    for key, group in sorted(
                        self._merged_host.items(), key=lambda item: str(item[0])
                    ):
                        host_groups.append(
                            {
                                "group": key,
                                "kind": group.kind,
                                "sliding_window": group.window,
                                "block_size": group.block_size,
                                "pool": group.pool,
                                "identities": [i.hex() for i in group.names],
                                "unnamed": self._unnamed_count(key, host=True),
                            }
                        )
            return {
                "known": known,
                "reason": self.reason,
                "sequence": self.sequence,
                "block_size": self.block_size,
                "groups": groups,
                "host_known": host_known,
                "host_reason": self.host_reason if known else self.reason,
                "host_block_size": self.host_block_size,
                "host_pool": self.host_pool,
                "host_groups": host_groups,
            }

    def changes_after(self, sequence: int) -> ResidencyChanges | None:
        """Return merged incremental block changes after `sequence`, or None to force resync."""
        with self._lock:
            if not self.known or not self.current or self.sequence is None:
                return None
            if sequence > self.sequence:
                return None
            if sequence == self.sequence:
                return ResidencyChanges(
                    self.sequence,
                    self.block_size,
                    self.reason,
                    [],
                    host_known=self.host_known,
                    host_block_size=self.host_block_size,
                    host_reason=self.host_reason,
                    host_pool=self.host_pool,
                )
            retained = list(self._changes)
            if not retained or retained[0]["sequence"] > sequence + 1:
                return None
            changes = [
                {
                    "sequence": c["sequence"],
                    "cleared": c["cleared"],
                    "groups": {
                        key: {
                            **delta,
                            "stored": [i.hex() for i in delta["stored"]],
                            "removed": [i.hex() for i in delta["removed"]],
                        }
                        for key, delta in c["groups"].items()
                    },
                    "host_cleared": c["host_cleared"],
                    "host_groups": {
                        key: {
                            **delta,
                            "stored": [i.hex() for i in delta["stored"]],
                            "removed": [i.hex() for i in delta["removed"]],
                        }
                        for key, delta in c["host_groups"].items()
                    },
                }
                for c in retained
                if c["sequence"] > sequence
            ]
            return ResidencyChanges(
                self.sequence,
                self.block_size,
                self.reason,
                changes,
                host_known=self.host_known,
                host_block_size=self.host_block_size,
                host_reason=self.host_reason,
                host_pool=self.host_pool,
            )

    def cached_prefix_blocks(self, identities: Sequence[bytes]) -> int:
        """Count leading prefix blocks resident across the merged cache groups."""
        with self._lock:
            if not self.known or not self.current:
                return 0
            groups = [(g.kind, g.window, set(g.names)) for g in self._merged_gpu.values()]
            block_size = self.block_size
        return cached_prefix_blocks(groups, identities, block_size)

    def cached_prefix_tokens(self, identities_by_size: dict[int, list[bytes]]) -> int:
        """Count leading prefix tokens resident across the merged cache groups."""
        with self._lock:
            if not self.known or not self.current:
                return 0
            groups = [
                (g.kind, g.window, g.block_size or self.block_size, set(g.names))
                for g in self._merged_gpu.values()
            ]
        return cached_prefix_tokens(groups, identities_by_size)

    def cached_prefix_tiers(self, identities_by_size: dict[int, list[bytes]]) -> tuple[int, int]:
        """Count leading GPU-resident and additional host-resident prefix tokens."""
        with self._lock:
            if not self.known or not self.current:
                return 0, 0
            gpu_map = {
                str(key): (g.kind, g.window, g.block_size or self.block_size, set(g.names))
                for key, g in self._merged_gpu.items()
            }
            host_map = (
                {
                    str(key): (
                        g.kind,
                        g.window,
                        g.block_size or self.host_block_size,
                        set(g.names),
                    )
                    for key, g in self._merged_host.items()
                }
                if self.host_known and self._merged_host
                else {}
            )
        gpu_tokens = cached_prefix_tokens(gpu_map.values(), identities_by_size)
        if not host_map:
            return gpu_tokens, 0
        total_tokens = tiered_cached_prefix_tokens(gpu_map, host_map, identities_by_size)
        return gpu_tokens, max(0, total_tokens - gpu_tokens)


def merge_tier_groups(
    gpu_groups: Mapping[str, tuple[str | None, int | None, int | None, Collection[bytes]]],
    host_groups: Mapping[str, tuple[str | None, int | None, int | None, Collection[bytes]]],
) -> list[tuple[str | None, int | None, int | None, set[bytes]]]:
    """Combine GPU and host cache groups per key so tiered prefixes can span both mediums."""
    merged: list[tuple[str | None, int | None, int | None, set[bytes]]] = []
    for key in set(gpu_groups) | set(host_groups):
        gpu = gpu_groups.get(key)
        host = host_groups.get(key)
        if gpu is None:
            if host is not None:
                kind, window, block_size, blocks = host
                merged.append((kind, window, block_size, set(blocks)))
        elif host is None:
            kind, window, block_size, blocks = gpu
            merged.append((kind, window, block_size, set(blocks)))
        else:
            g_kind, g_window, g_size, g_blocks = gpu
            h_kind, h_window, h_size, h_blocks = host
            if (g_size and h_size and g_size != h_size) or (
                g_kind is not None and h_kind is not None and g_kind != h_kind
            ):
                if not g_blocks and h_blocks:
                    merged.append((h_kind, h_window, h_size, set(h_blocks)))
                else:
                    merged.append((g_kind, g_window, g_size, set(g_blocks)))
            else:
                merged.append(
                    (
                        g_kind if g_kind is not None else h_kind,
                        g_window if g_window is not None else h_window,
                        g_size or h_size,
                        set(g_blocks) | set(h_blocks),
                    )
                )
    return merged


def _span_distinct_tier_tokens(
    gpu: tuple[str | None, int | None, int | None, Collection[bytes]],
    host: tuple[str | None, int | None, int | None, Collection[bytes]],
    identities_by_size: dict[int, list[bytes]],
) -> int:
    g_kind, _, g_size, g_blocks = gpu
    h_kind, _, h_size, h_blocks = host
    full_kinds = FULL_KINDS | DRAFT_KINDS
    g_tokens = cached_prefix_tokens([gpu], identities_by_size)
    h_tokens = cached_prefix_tokens([host], identities_by_size)
    if (
        g_kind not in full_kinds
        or h_kind not in full_kinds
        or not g_size
        or not h_size
        or g_size not in identities_by_size
        or h_size not in identities_by_size
    ):
        return max(g_tokens, h_tokens)
    g_ids = identities_by_size[g_size]
    h_ids = identities_by_size[h_size]
    pos = 0
    while True:
        next_pos = pos
        if pos % g_size == 0:
            gi = pos // g_size
            if gi < len(g_ids) and g_ids[gi] in g_blocks:
                next_pos = max(next_pos, pos + g_size)
        if pos % h_size == 0:
            hi = pos // h_size
            if hi < len(h_ids) and h_ids[hi] in h_blocks:
                next_pos = max(next_pos, pos + h_size)
        if next_pos == pos:
            break
        pos = next_pos
    return max(g_tokens, h_tokens, pos)


def tiered_cached_prefix_tokens(
    gpu_groups: Mapping[str, tuple[str | None, int | None, int | None, Collection[bytes]]],
    host_groups: Mapping[str, tuple[str | None, int | None, int | None, Collection[bytes]]],
    identities_by_size: dict[int, list[bytes]],
) -> int:
    """Count leading prefix tokens resident across GPU and host cache tiers."""
    keys = set(gpu_groups) | set(host_groups)
    if not keys:
        return 0
    split_keys = [
        key
        for key in keys
        if (gpu := gpu_groups.get(key)) is not None
        and (host := host_groups.get(key)) is not None
        and gpu[2]
        and host[2]
        and gpu[2] != host[2]
        and gpu[3]
        and host[3]
    ]
    if not split_keys:
        return cached_prefix_tokens(merge_tier_groups(gpu_groups, host_groups), identities_by_size)
    same_keys = keys - set(split_keys)
    limits: list[int] = []
    if same_keys:
        same_gpu = {k: gpu_groups[k] for k in same_keys if k in gpu_groups}
        same_host = {k: host_groups[k] for k in same_keys if k in host_groups}
        limits.append(
            cached_prefix_tokens(merge_tier_groups(same_gpu, same_host), identities_by_size)
        )
    limits.extend(
        _span_distinct_tier_tokens(gpu_groups[key], host_groups[key], identities_by_size)
        for key in split_keys
    )
    return min(limits) if limits else 0


def cached_prefix_blocks(
    groups: Iterable[tuple[str | None, int | None, Collection[bytes | None]]],
    identities: Sequence[bytes],
    block_size: int | None,
) -> int:
    """Count the leading prefix blocks that every cache group can serve."""
    groups = list(groups)
    full_kinds = FULL_KINDS | DRAFT_KINDS
    if not groups or any(
        kind not in full_kinds | WINDOW_KINDS | BOUNDARY_KINDS
        or (kind in WINDOW_KINDS and (not window or not block_size))
        for kind, window, _ in groups
    ):
        return 0
    full = [blocks for kind, _, blocks in groups if kind in full_kinds]
    windows = [
        (blocks, -(-(window - 1) // block_size))
        for kind, window, blocks in groups
        if kind in WINDOW_KINDS and window and block_size
    ]
    boundary = [blocks for kind, _, blocks in groups if kind in BOUNDARY_KINDS]
    limit = len(identities)
    for blocks in full:
        count = 0
        while count < limit and identities[count] in blocks:
            count += 1
        limit = count
    if not windows:
        for count in range(limit, 0, -1):
            if all(identities[count - 1] in blocks for blocks in boundary):
                return count
        return 0
    runs = [0] * len(windows)
    best = 0
    for count, identity in enumerate(identities[:limit], start=1):
        for index, (blocks, _) in enumerate(windows):
            runs[index] = runs[index] + 1 if identity in blocks else 0
        if all(identity in blocks for blocks in boundary) and all(
            run >= min(count, needed) for run, (_, needed) in zip(runs, windows, strict=True)
        ):
            best = count
    return best


def cached_prefix_tokens(
    groups: Iterable[tuple[str | None, int | None, int | None, Collection[bytes | None]]],
    identities_by_size: dict[int, list[bytes]],
) -> int:
    """Count leading prefix tokens that every cache group can serve at its own block size."""
    resolved = list(groups)
    full_kinds = FULL_KINDS | DRAFT_KINDS
    if not resolved:
        return 0
    distinct_sizes: set[int] = set()
    for kind, window, block_size, _ in resolved:
        if (
            kind not in full_kinds | WINDOW_KINDS | BOUNDARY_KINDS
            or not block_size
            or block_size < 1
            or block_size not in identities_by_size
            or (kind in WINDOW_KINDS and (not window or window < 1))
        ):
            return 0
        distinct_sizes.add(block_size)
    if len(distinct_sizes) == 1:
        size = next(iter(distinct_sizes))
        blocks = cached_prefix_blocks(
            [(kind, window, entries) for kind, window, _, entries in resolved],
            identities_by_size[size],
            size,
        )
        return blocks * size
    step = math.lcm(*distinct_sizes)
    limit = min(len(identities_by_size[size]) * size for size in distinct_sizes)
    for kind, _, block_size, entries in resolved:
        if kind not in full_kinds or block_size is None:
            continue
        ids = identities_by_size[block_size]
        max_blocks = min(len(ids), limit // block_size)
        count = 0
        while count < max_blocks and ids[count] in entries:
            count += 1
        limit = min(limit, count * block_size)
    limit = (limit // step) * step
    if limit <= 0:
        return 0
    windows = [
        (entries, block_size, -(-(window - 1) // block_size))
        for kind, window, block_size, entries in resolved
        if kind in WINDOW_KINDS and window and block_size
    ]
    boundary = [
        (entries, block_size)
        for kind, _, block_size, entries in resolved
        if kind in BOUNDARY_KINDS and block_size
    ]
    if not windows and not boundary:
        return limit
    for tokens in range(limit, 0, -step):
        if any(identities_by_size[bs][tokens // bs - 1] not in entries for entries, bs in boundary):
            continue
        ok = True
        for entries, bs, needed in windows:
            end = tokens // bs
            start = max(0, end - needed)
            ids = identities_by_size[bs]
            if any(ids[idx] not in entries for idx in range(start, end)):
                ok = False
                break
        if ok:
            return tokens
    return 0
