"""In-memory index of resident KV cache blocks built from engine cache events."""

from __future__ import annotations

import math
import threading
from collections import Counter, deque
from collections.abc import Callable, Collection, Hashable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any, cast

from .kv_events import (
    GPU_MEDIUM,
    CacheCleared,
    CacheEvent,
    RemovedBlocks,
    StoredBlocks,
    matched_identities,
    stored_identities,
)

MAX_RESIDENT_BLOCKS = 1_000_000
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

    def __init__(self, min_tokens: int) -> None:
        self.min_tokens = min_tokens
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
        if not event.complete or size >= self.min_tokens or event.medium not in (None, GPU_MEDIUM):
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
        if event.medium not in (None, GPU_MEDIUM):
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
        return [RemovedBlocks(tuple(ends), event.group, event.medium)] if ends else []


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


class ResidencyIndex:
    """Thread-safe index of resident prefix blocks and bounded incremental change history."""

    def __init__(
        self,
        model: str,
        tokenizer: str,
        *,
        max_blocks: int = MAX_RESIDENT_BLOCKS,
        max_changes: int = MAX_RETAINED_CHANGES,
        max_change_blocks: int = MAX_RETAINED_CHANGE_BLOCKS,
        min_block_tokens: int | None = None,
        max_pages: int = MAX_TRACKED_PAGES,
    ) -> None:
        self.model = model
        self.tokenizer = tokenizer
        self.max_blocks = max_blocks
        self._runs = None if min_block_tokens is None else PageRuns(min_block_tokens)
        self.max_pages = max_pages
        self._lock = threading.Lock()
        self._groups: dict[int | None, _Group] = {}
        self._named: dict[Hashable, bytes] = {}
        self._changes: deque[dict[str, Any]] = deque()
        self.max_changes = max_changes
        self.max_change_blocks = max_change_blocks
        self._change_blocks = 0
        self._touched: dict[int | None, dict[bytes, bool]] = {}
        self.known = False
        self.reason = "no cache events observed"
        self.sequence: int | None = None
        self.block_size: int | None = None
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
            elif self.sequence == -1 and self.known:
                self.reason = "complete event history"
            self.sequence = sequence
            if events is None or any(event is None for event in events):
                self._lose(f"unreadable cache event in sequence {sequence}")
                return
            if self._runs is not None:
                events = self._runs.coarsen(cast(Sequence[CacheEvent], events))
                if len(self._runs) > self.max_pages:
                    self._lose(f"index tracks more than {self.max_pages} cache pages")
                    return
            cleared = False
            self._touched = {}
            deferred: list[StoredBlocks] = []
            for event in events:
                if isinstance(event, StoredBlocks) and not event.complete:
                    deferred.append(event)
                    continue
                if not isinstance(event, StoredBlocks):
                    for partial in deferred if self.known else ():
                        self._store(partial)
                    deferred.clear()
                if isinstance(event, CacheCleared):
                    self._reset("cache reset")
                    cleared = True
                    self._touched = {}
                elif self.known and isinstance(event, StoredBlocks):
                    self._store(event)
                elif self.known and isinstance(event, RemovedBlocks):
                    self._remove(event)
            for partial in deferred if self.known else ():
                self._store(partial)
            if self.known and sum(len(g.blocks) for g in self._groups.values()) > self.max_blocks:
                self._lose(f"index exceeds {self.max_blocks} resident blocks")
            if self.known:
                self._record(sequence, cleared)

    def _record(self, sequence: int, cleared: bool) -> None:
        groups: dict[str, dict[str, Any]] = {}
        size = 0
        for key, touched in self._touched.items():
            group = self._groups.get(key)
            names = group.names if group is not None else Counter()
            stored = [i for i, before in touched.items() if not before and names[i] > 0]
            removed = [i for i, before in touched.items() if before and names[i] == 0]
            size += len(stored) + len(removed)
            groups[str(key)] = {
                "kind": None if group is None else group.kind,
                "sliding_window": None if group is None else group.window,
                "block_size": None if group is None else group.block_size,
                "stored": stored,
                "removed": removed,
            }
        self._touched = {}
        self._changes.append(
            {"sequence": sequence, "cleared": cleared, "groups": groups, "size": size}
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
            }

    def state(self) -> dict[str, Any] | None:
        """Export the current index state as plain lists and dicts for `restore`, or None."""
        contents = self.contents()
        return None if contents is None else _plain(contents)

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
        groups: dict[int | None, _Group] = {}
        raw_groups = state.get("groups")
        if not isinstance(raw_groups, list) or not all(
            isinstance(item, list) and len(item) in (4, 5) for item in raw_groups
        ):
            raise ValueError("saved groups must be a list of 4- or 5-item lists")
        for row in raw_groups:
            key, kind, window, blocks = row[:4]
            group_size = row[4] if len(row) == 5 else block_size
            if group_size is not None:
                _count(group_size, "group block size")
            group = _Group(
                _typed(kind, str, "group kind", optional=True),
                _typed(window, int, "sliding window", optional=True),
                group_size,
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
        if sum(len(group.blocks) for group in groups.values()) > self.max_blocks:
            raise ValueError(f"saved index has more than {self.max_blocks} resident blocks")
        named = {
            _shared(shared, _typed(block_hash, (bytes, int), "block hash")): _shared(
                shared, _typed(identity, bytes, "identity")
            )
            for block_hash, identity in _records(state.get("named"), 2, "names")
        }
        with self._lock:
            if self.sequence is not None:
                raise ValueError("the index has applied cache events")
            if self._runs is not None:
                self._runs.restore(state["pages"], shared)
                if len(self._runs) > self.max_pages:
                    self._runs.clear()
                    raise ValueError(f"saved index tracks more than {self.max_pages} cache pages")
            self._groups, self._named = groups, named
            self.sequence, self.block_size = sequence, block_size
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
        self.known = False
        self.reason = f"{reason}; waiting for a cache reset"

    def _reset(self, reason: str) -> None:
        self._clear()
        self.known = True
        self.reason = reason

    def _clear(self) -> None:
        self._groups.clear()
        self._named.clear()
        self._changes.clear()
        self._change_blocks = 0

    def _touch(self, key: int | None, group: _Group, identity: bytes | None) -> None:
        touched = self._touched.setdefault(key, {})
        if identity is not None and identity not in touched:
            touched[identity] = group.names[identity] > 0

    @staticmethod
    def _gpu(medium: str | None) -> bool:
        return medium is None or medium == GPU_MEDIUM

    def _named_for_size(
        self, block_hash: Hashable, block_size: int, preferred: _Group
    ) -> bytes | None:
        if (entry := preferred.blocks.get(block_hash)) is not None and entry[0] is not None:
            return entry[0]
        for other in self._groups.values():
            if (
                other is not preferred
                and (other.block_size or self.block_size) == block_size
                and (entry := other.blocks.get(block_hash)) is not None
                and entry[0] is not None
            ):
                return entry[0]
        return None

    def _store(self, event: StoredBlocks) -> None:
        if not self._gpu(event.medium):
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
                else self._named_for_size(event.parent_hash, event.block_size, group)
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
                    identity := self._named_for_size(block_hash, event.block_size, group)
                ) is not None:
                    same_size[block_hash] = identity
            identities = matched_identities(event, same_size)
        for block_hash, identity in zip(event.block_hashes, identities, strict=True):
            self._touch(event.group, group, identity)
            group.add(block_hash, identity)
            if identity is not None:
                self._named[block_hash] = identity

    def _remove(self, event: RemovedBlocks) -> None:
        if not self._gpu(event.medium):
            return
        groups = (
            list(self._groups.items())
            if event.group is None
            else [(event.group, self._groups[event.group])]
            if event.group in self._groups
            else []
        )
        for block_hash in event.block_hashes:
            for key, group in groups:
                if block_hash in group.blocks:
                    self._touch(key, group, group.blocks[block_hash][0])
                    group.discard(block_hash)
            survivor = next(
                (
                    entry[0]
                    for g in self._groups.values()
                    if (entry := g.blocks.get(block_hash)) is not None and entry[0] is not None
                ),
                None,
            )
            if survivor is None:
                self._named.pop(block_hash, None)
            else:
                self._named[block_hash] = survivor

    def snapshot(self) -> dict[str, Any]:
        """Return resident block identities per cache group with the latest sequence number."""
        with self._lock:
            groups = []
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
            if not self.current and self.known:
                return {
                    "known": False,
                    "reason": "replaying buffered history",
                    "sequence": self.sequence,
                    "block_size": self.block_size,
                    "groups": [],
                }
            return {
                "known": self.known,
                "reason": self.reason,
                "sequence": self.sequence,
                "block_size": self.block_size,
                "groups": groups,
            }

    def changes_after(self, sequence: int) -> ResidencyChanges | None:
        """Return incremental block changes after `sequence`, or None if the caller must resync."""
        with self._lock:
            if not self.known or not self.current or self.sequence is None:
                return None
            if sequence > self.sequence:
                return None
            if sequence == self.sequence:
                return ResidencyChanges(self.sequence, self.block_size, self.reason, [])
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
                }
                for c in retained
                if c["sequence"] > sequence
            ]
            return ResidencyChanges(self.sequence, self.block_size, self.reason, changes)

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
