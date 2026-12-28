"""Per-engine block-LRU prefix cache and resident KV capacity accounting."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from ..types import Request


@dataclass(slots=True)
class _ActiveHold:
    """Pinned blocks and non-block tail tokens held by one active request on an engine."""

    blocks: tuple[int, ...]
    tail_tokens: int


@dataclass(slots=True)
class _EngineCache:
    """Block-LRU state and active KV accounting of one virtual engine."""

    kv_capacity_tokens: int
    unpinned: OrderedDict[int, None] = field(default_factory=OrderedDict)
    pins: dict[int, int] = field(default_factory=dict)
    holds: dict[str, _ActiveHold] = field(default_factory=dict)
    tail_tokens: int = 0
    generated_tokens: int = 0
    evictions: int = 0


class SimulatedPrefixCache:
    """Per-engine block-LRU prefix residency tracker with active KV pressure eviction."""

    def __init__(
        self,
        block_size: int,
        kv_capacity_tokens: int | Mapping[str, int] | None = None,
        engines: Iterable[str] = (),
    ) -> None:
        if isinstance(block_size, bool) or not isinstance(block_size, int) or block_size < 1:
            raise ValueError("block_size must be a positive integer")
        self.block_size = block_size
        self._engines: dict[str, _EngineCache] = {}
        if isinstance(kv_capacity_tokens, Mapping):
            for iid, capacity in kv_capacity_tokens.items():
                self.add_engine(iid, capacity)
        elif kv_capacity_tokens is not None:
            for iid in engines:
                self.add_engine(iid, kv_capacity_tokens)

    def add_engine(self, iid: str, kv_capacity_tokens: int) -> None:
        """Register or reset an engine with its total KV token capacity."""
        if not iid:
            raise ValueError("engine iid must be nonempty")
        if (
            isinstance(kv_capacity_tokens, bool)
            or not isinstance(kv_capacity_tokens, int)
            or kv_capacity_tokens < 1
        ):
            raise ValueError("kv_capacity_tokens must be a positive integer")
        self._engines[iid] = _EngineCache(kv_capacity_tokens=kv_capacity_tokens)

    def kv_capacity_tokens(self, iid: str) -> int:
        """Total KV token capacity configured for an engine."""
        return self._engine(iid).kv_capacity_tokens

    def active_tokens(self, iid: str) -> int:
        """Active resident KV tokens held by in-flight prefill and decode work on an engine."""
        state = self._engine(iid)
        return len(state.pins) * self.block_size + state.tail_tokens + state.generated_tokens

    def free_capacity_tokens(self, iid: str) -> int:
        """Free KV token capacity available for unpinned cached prefix blocks on an engine."""
        state = self._engine(iid)
        active = len(state.pins) * self.block_size + state.tail_tokens + state.generated_tokens
        return max(0, state.kv_capacity_tokens - active)

    def unpinned_blocks(self, iid: str) -> tuple[int, ...]:
        """Unpinned cached block IDs on an engine ordered from least to most recently used."""
        return tuple(self._engine(iid).unpinned)

    def pinned_blocks(self, iid: str) -> tuple[int, ...]:
        """Pinned block IDs currently held by active requests on an engine."""
        return tuple(self._engine(iid).pins)

    def cached_blocks(self, iid: str) -> tuple[int, ...]:
        """All resident prefix block IDs on an engine, unpinned LRU first followed by pinned."""
        state = self._engine(iid)
        return (*state.unpinned, *state.pins)

    def cached_tokens(self, iid: str) -> int:
        """Total tokens represented by pinned and unpinned prefix blocks on an engine."""
        state = self._engine(iid)
        return (len(state.unpinned) + len(state.pins)) * self.block_size

    def evictions(self, iid: str | None = None) -> int:
        """Number of evicted unpinned blocks on one engine or across all engines."""
        if iid is not None:
            return self._engine(iid).evictions
        return sum(state.evictions for state in self._engines.values())

    def matched_prefix_tokens(
        self,
        iid: str,
        hash_ids: Sequence[int],
        input_tokens: int | None = None,
    ) -> int:
        """Contiguous leading prefix tokens matched on an engine, leaving >= 1 suffix token."""
        if not hash_ids:
            return 0
        state = self._engines.get(iid)
        if state is None or (not state.unpinned and not state.pins):
            return 0
        limit = len(hash_ids)
        if input_tokens is not None:
            if input_tokens <= 1:
                return 0
            limit = min(limit, (input_tokens - 1) // self.block_size)
        unpinned = state.unpinned
        pins = state.pins
        matched = 0
        for index in range(limit):
            block_id = hash_ids[index]
            if block_id in unpinned or block_id in pins:
                matched += 1
            else:
                break
        return matched * self.block_size

    def update_request(
        self,
        request: Request,
        hash_ids: Sequence[int],
        engines: Iterable[str] | None = None,
    ) -> dict[str, int]:
        """Populate `Request.cached_tokens` with contiguous prefix hits across engines."""
        targets = self._engines.keys() if engines is None else engines
        cached: dict[str, int] = {}
        if hash_ids and request.input_len > 1:
            for iid in targets:
                tokens = self.matched_prefix_tokens(iid, hash_ids, request.input_len)
                if tokens > 0:
                    cached[iid] = tokens
        request.cached_tokens = cached
        return cached

    def acquire(
        self,
        iid: str,
        rid: str,
        hash_ids: Sequence[int],
        active_tokens: int,
    ) -> int:
        """Pin prompt blocks on an engine, evict excess LRU blocks, and return hit tokens."""
        if active_tokens < 0:
            raise ValueError("active_tokens must be nonnegative")
        state = self._engine(iid)
        if rid in state.holds:
            self.release(iid, rid)
        matched = self.matched_prefix_tokens(iid, hash_ids, active_tokens)
        full_count = min(len(hash_ids), active_tokens // self.block_size)
        blocks = tuple(dict.fromkeys(hash_ids[:full_count]))
        for block_id in blocks:
            state.unpinned.pop(block_id, None)
            state.pins[block_id] = state.pins.get(block_id, 0) + 1
        tail = max(0, active_tokens - len(blocks) * self.block_size)
        state.holds[rid] = _ActiveHold(blocks=blocks, tail_tokens=tail)
        state.tail_tokens += tail
        self._evict_overflow(state)
        return matched

    def update_request_tokens(self, iid: str, rid: str, active_tokens: int) -> int:
        """Update active tokens of an acquired request and return evicted block count."""
        if active_tokens < 0:
            raise ValueError("active_tokens must be nonnegative")
        state = self._engine(iid)
        hold = state.holds.get(rid)
        if hold is None:
            raise KeyError(f"request {rid!r} is not active on engine {iid!r}")
        new_tail = max(0, active_tokens - len(hold.blocks) * self.block_size)
        state.tail_tokens += new_tail - hold.tail_tokens
        hold.tail_tokens = new_tail
        return self._evict_overflow(state)

    def set_generated_tokens(self, iid: str, generated_tokens: int) -> int:
        """Set total generated decode tokens on an engine in O(1) and return evicted block count."""
        if generated_tokens < 0:
            raise ValueError("generated_tokens must be nonnegative")
        state = self._engine(iid)
        state.generated_tokens = generated_tokens
        return self._evict_overflow(state)

    def release(self, iid: str, rid: str) -> int:
        """Release an active request, moving unpinned blocks to MRU and evicting overflow."""
        state = self._engine(iid)
        hold = state.holds.pop(rid, None)
        if hold is None:
            return 0
        state.tail_tokens = max(0, state.tail_tokens - hold.tail_tokens)
        for block_id in hold.blocks:
            remaining = state.pins.get(block_id, 0) - 1
            if remaining <= 0:
                state.pins.pop(block_id, None)
                state.unpinned.pop(block_id, None)
                state.unpinned[block_id] = None
            else:
                state.pins[block_id] = remaining
        return self._evict_overflow(state)

    def clear(self, iid: str | None = None) -> None:
        """Drop all unpinned cached blocks on one engine or across the fleet."""
        targets = (self._engine(iid),) if iid is not None else tuple(self._engines.values())
        for state in targets:
            state.unpinned.clear()

    def _engine(self, iid: str) -> _EngineCache:
        try:
            return self._engines[iid]
        except KeyError:
            raise KeyError(f"unknown engine {iid!r} in prefix cache") from None

    def _evict_overflow(self, state: _EngineCache) -> int:
        active = len(state.pins) * self.block_size + state.tail_tokens + state.generated_tokens
        free_tokens = max(0, state.kv_capacity_tokens - active)
        max_unpinned = free_tokens // self.block_size
        evicted = 0
        while len(state.unpinned) > max_unpinned:
            state.unpinned.popitem(last=False)
            evicted += 1
        state.evictions += evicted
        return evicted
