"""Per-engine block-LRU prefix cache and resident KV capacity accounting."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from ..types import Request


@dataclass(slots=True)
class _ActiveHold:
    """Pinned blocks and trailing non-block tokens held by an active request."""

    blocks: tuple[int, ...]
    tail_tokens: int


@dataclass(slots=True)
class _EngineCache:
    """Block-LRU cache state and active KV token counts for one engine."""

    kv_capacity_tokens: int
    unpinned: dict[int, None] = field(default_factory=dict)
    pins: dict[int, int] = field(default_factory=dict)
    holds: dict[str, _ActiveHold] = field(default_factory=dict)
    tail_tokens: int = 0
    generated_tokens: int = 0
    evictions: int = 0


class SimulatedPrefixCache:
    """Per-engine block-LRU prefix cache that evicts unpinned blocks under KV pressure."""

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
        self._cached_engines: set[str] = set()
        self._sorted_cached: tuple[tuple[str, _EngineCache], ...] = ()
        self._mutation_epoch: int = 0
        self._total_evictions: int = 0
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
        old = self._engines.get(iid)
        if old is not None and old.evictions:
            self._total_evictions -= old.evictions
        self._engines[iid] = _EngineCache(kv_capacity_tokens=kv_capacity_tokens)
        if iid in self._cached_engines:
            self._cached_engines.discard(iid)
            self._rebuild_sorted_cached()
        self._mutation_epoch += 1

    def remove_engine(self, iid: str) -> None:
        """Remove an engine from the prefix cache while preserving cumulative evictions."""
        state = self._engines.pop(iid, None)
        if state is None:
            return
        if iid in self._cached_engines:
            self._cached_engines.discard(iid)
            self._rebuild_sorted_cached()
        self._mutation_epoch += 1

    def _rebuild_sorted_cached(self) -> None:
        engs = self._engines
        self._sorted_cached = tuple((k, engs[k]) for k in sorted(self._cached_engines))

    def kv_capacity_tokens(self, iid: str) -> int:
        """Return the total KV token capacity for an engine."""
        return self._engine(iid).kv_capacity_tokens

    def active_tokens(self, iid: str) -> int:
        """Return active KV tokens held by in-flight requests on an engine."""
        state = self._engine(iid)
        return len(state.pins) * self.block_size + state.tail_tokens + state.generated_tokens

    def free_capacity_tokens(self, iid: str) -> int:
        """Return KV token capacity available for unpinned prefix blocks on an engine."""
        state = self._engine(iid)
        active = len(state.pins) * self.block_size + state.tail_tokens + state.generated_tokens
        return max(0, state.kv_capacity_tokens - active)

    def unpinned_blocks(self, iid: str) -> tuple[int, ...]:
        """Return unpinned block IDs on an engine from least to most recently used."""
        return tuple(self._engine(iid).unpinned)

    def pinned_blocks(self, iid: str) -> tuple[int, ...]:
        """Return block IDs currently pinned by active requests on an engine."""
        return tuple(self._engine(iid).pins)

    def cached_blocks(self, iid: str) -> tuple[int, ...]:
        """Return resident block IDs on an engine, unpinned LRU blocks before pinned blocks."""
        state = self._engine(iid)
        return (*state.unpinned, *state.pins)

    def cached_tokens(self, iid: str) -> int:
        """Return total tokens stored in pinned and unpinned prefix blocks on an engine."""
        state = self._engine(iid)
        return (len(state.unpinned) + len(state.pins)) * self.block_size

    def evictions(self, iid: str | None = None) -> int:
        """Return the evicted block count for one engine or across all engines."""
        if iid is not None:
            return self._engine(iid).evictions
        return self._total_evictions

    def _matched_on_state(
        self,
        state: _EngineCache,
        hash_ids: Sequence[int],
        input_tokens: int | None = None,
    ) -> int:
        unpinned = state.unpinned
        pins = state.pins
        if not unpinned and not pins:
            return 0
        first = hash_ids[0]
        if first not in unpinned and first not in pins:
            return 0
        h_len = len(hash_ids)
        limit = h_len
        bsize = self.block_size
        if input_tokens is not None:
            if input_tokens <= 1:
                return 0
            max_b = (input_tokens - 1) // bsize
            if max_b <= 0:
                return 0
            if max_b < limit:
                limit = max_b
        matched = 1
        for idx in range(1, limit):
            block_id = hash_ids[idx]
            if block_id in unpinned or block_id in pins:
                matched += 1
            else:
                break
        return matched * bsize

    def matched_prefix_tokens(
        self,
        iid: str,
        hash_ids: Sequence[int],
        input_tokens: int | None = None,
    ) -> int:
        """Return matched leading prefix tokens on an engine, leaving at least 1 suffix token."""
        if not hash_ids:
            return 0
        state = self._engines.get(iid)
        if state is None:
            return 0
        return self._matched_on_state(state, hash_ids, input_tokens)

    def update_request(
        self,
        request: Request,
        hash_ids: Sequence[int],
        engines: Iterable[str] | None = None,
    ) -> dict[str, int]:
        """Populate `Request.cached_tokens` with contiguous prefix hits across engines."""
        in_len = request.input_len
        if not hash_ids or in_len <= 1:
            request.cached_tokens = {}
            return request.cached_tokens
        if engines is None:
            sorted_pairs = self._sorted_cached
            if not sorted_pairs:
                request.cached_tokens = {}
                return request.cached_tokens
            pairs: Iterable[tuple[str, _EngineCache]] = sorted_pairs
        else:
            eng_map = self._engines
            pairs = ((iid, eng_map[iid]) for iid in engines if iid in eng_map)
        cached: dict[str, int] = {}
        for iid, state in pairs:
            tokens = self._matched_on_state(state, hash_ids, in_len)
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
        *,
        known_matched: int | None = None,
    ) -> int:
        """Pin prompt blocks on an engine, evict excess LRU blocks, and return hit tokens."""
        if active_tokens < 0:
            raise ValueError("active_tokens must be nonnegative")
        state = self._engines.get(iid)
        if state is None:
            raise KeyError(f"unknown engine {iid!r} in prefix cache")
        if rid in state.holds:
            self.release(iid, rid)
            known_matched = None
        bsize = self.block_size
        if not hash_ids:
            state.holds[rid] = _ActiveHold((), active_tokens)
            state.tail_tokens += active_tokens
            if state.unpinned and (
                (len(state.unpinned) + len(state.pins)) * bsize
                + state.tail_tokens
                + state.generated_tokens
                > state.kv_capacity_tokens
            ):
                self._evict_overflow(state)
            return 0
        matched = (
            self.matched_prefix_tokens(iid, hash_ids, active_tokens)
            if known_matched is None
            else known_matched
        )
        max_blocks = active_tokens // bsize
        h_len = len(hash_ids)
        full_count = h_len if h_len <= max_blocks else max_blocks
        if full_count <= 0:
            blocks: tuple[int, ...] = ()
        else:
            sub = (
                hash_ids
                if (full_count == h_len and isinstance(hash_ids, tuple))
                else tuple(hash_ids[:full_count])
            )
            blocks = sub if len(set(sub)) == len(sub) else tuple(dict.fromkeys(sub))
        if blocks:
            unpinned = state.unpinned
            pins = state.pins
            pins_get = pins.get
            if unpinned:
                unp_pop = unpinned.pop
                for block_id in blocks:
                    cnt = pins_get(block_id)
                    if cnt is not None:
                        pins[block_id] = cnt + 1
                    else:
                        unp_pop(block_id, None)
                        pins[block_id] = 1
            else:
                for block_id in blocks:
                    cnt = pins_get(block_id)
                    pins[block_id] = 1 if cnt is None else cnt + 1
            if iid not in self._cached_engines:
                self._cached_engines.add(iid)
                self._rebuild_sorted_cached()
            self._mutation_epoch += 1
        rem_tail = active_tokens - len(blocks) * bsize
        tail = rem_tail if rem_tail > 0 else 0
        state.holds[rid] = _ActiveHold(blocks, tail)
        state.tail_tokens += tail
        if state.unpinned and (
            (len(state.unpinned) + len(state.pins)) * bsize
            + state.tail_tokens
            + state.generated_tokens
            > state.kv_capacity_tokens
        ):
            self._evict_overflow(state)
        return matched

    def update_request_tokens(self, iid: str, rid: str, active_tokens: int) -> int:
        """Update active tokens for an in-flight request and return the evicted block count."""
        if active_tokens < 0:
            raise ValueError("active_tokens must be nonnegative")
        state = self._engine(iid)
        hold = state.holds.get(rid)
        if hold is None:
            raise KeyError(f"request {rid!r} is not active on engine {iid!r}")
        bsize = self.block_size
        new_tail = max(0, active_tokens - len(hold.blocks) * bsize)
        state.tail_tokens += new_tail - hold.tail_tokens
        hold.tail_tokens = new_tail
        if state.unpinned and (
            (len(state.unpinned) + len(state.pins)) * bsize
            + state.tail_tokens
            + state.generated_tokens
            > state.kv_capacity_tokens
        ):
            return self._evict_overflow(state)
        return 0

    def set_generated_tokens(self, iid: str, generated_tokens: int) -> int:
        """Set generated decode tokens on an engine and return the evicted block count."""
        if generated_tokens < 0:
            raise ValueError("generated_tokens must be nonnegative")
        state = self._engines.get(iid)
        if state is None:
            raise KeyError(f"unknown engine {iid!r} in prefix cache")
        state.generated_tokens = generated_tokens
        if state.unpinned and (
            (len(state.unpinned) + len(state.pins)) * self.block_size
            + state.tail_tokens
            + generated_tokens
            > state.kv_capacity_tokens
        ):
            return self._evict_overflow(state)
        return 0

    def release(self, iid: str, rid: str) -> int:
        """Unpin a request's blocks to MRU, evict overflow, and return the evicted count."""
        state = self._engines.get(iid)
        if state is None:
            raise KeyError(f"unknown engine {iid!r} in prefix cache")
        hold = state.holds.pop(rid, None)
        if hold is None:
            return 0
        state.tail_tokens = max(0, state.tail_tokens - hold.tail_tokens)
        if not hold.blocks:
            return 0
        pins = state.pins
        unpinned = state.unpinned
        for block_id in hold.blocks:
            remaining = pins[block_id] - 1
            if remaining > 0:
                pins[block_id] = remaining
            else:
                del pins[block_id]
                unpinned[block_id] = None
        self._mutation_epoch += 1
        evicted = 0
        if unpinned and (
            (len(unpinned) + len(pins)) * self.block_size
            + state.tail_tokens
            + state.generated_tokens
            > state.kv_capacity_tokens
        ):
            evicted = self._evict_overflow(state)
        if not unpinned and not pins:
            if iid in self._cached_engines:
                self._cached_engines.discard(iid)
                self._rebuild_sorted_cached()
        elif iid not in self._cached_engines:
            self._cached_engines.add(iid)
            self._rebuild_sorted_cached()
        return evicted

    def clear(self, iid: str | None = None) -> None:
        """Drop all unpinned cached blocks on one engine or across the fleet."""
        if iid is not None:
            state = self._engine(iid)
            if state.unpinned:
                state.unpinned.clear()
                self._mutation_epoch += 1
            if not state.pins and iid in self._cached_engines:
                self._cached_engines.discard(iid)
                self._rebuild_sorted_cached()
            return
        changed = False
        membership_changed = False
        for engine_iid, state in self._engines.items():
            if state.unpinned:
                state.unpinned.clear()
                changed = True
            if not state.pins and engine_iid in self._cached_engines:
                self._cached_engines.discard(engine_iid)
                membership_changed = True
        if membership_changed:
            self._rebuild_sorted_cached()
        if changed:
            self._mutation_epoch += 1

    def _engine(self, iid: str) -> _EngineCache:
        try:
            return self._engines[iid]
        except KeyError:
            raise KeyError(f"unknown engine {iid!r} in prefix cache") from None

    def _evict_overflow(self, state: _EngineCache) -> int:
        unpinned = state.unpinned
        if not unpinned:
            return 0
        active = len(state.pins) * self.block_size + state.tail_tokens + state.generated_tokens
        free_tokens = max(0, state.kv_capacity_tokens - active)
        max_unpinned = free_tokens // self.block_size
        excess = len(unpinned) - max_unpinned
        if excess <= 0:
            return 0
        for _ in range(excess):
            del unpinned[next(iter(unpinned))]
        state.evictions += excess
        self._total_evictions += excess
        self._mutation_epoch += 1
        return excess
