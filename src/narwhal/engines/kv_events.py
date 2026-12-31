"""Engine KV cache events and batch decoders."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Hashable
from dataclasses import dataclass
from typing import Any, ClassVar

import msgpack  # type: ignore[import-untyped]

from .prefix import CacheNamespace, block_identities

GPU_MEDIUM = "GPU"
CPU_MEDIUM = "CPU"
HOST_MEDIUMS = frozenset({CPU_MEDIUM, "CPU_PINNED", "EXTERNAL"})


def is_gpu_medium(medium: str | None) -> bool:
    """Return True when `medium` refers to GPU HBM cache blocks."""
    return medium is None or medium == GPU_MEDIUM


def is_host_medium(medium: str | None) -> bool:
    """Return True when `medium` refers to host-RAM or shared DRAM cache blocks."""
    return medium in HOST_MEDIUMS


@dataclass(frozen=True)
class StoredBlocks:
    """KV cache event for blocks stored on an engine."""

    block_hashes: tuple[Hashable, ...]
    parent_hash: Hashable | None
    token_ids: tuple[int, ...]
    block_size: int
    adapter: str | None = None
    extra_keys: tuple[tuple[object, ...] | None, ...] | None = None
    group: int | None = None
    kind: str | None = None
    medium: str | None = None
    sliding_window: int | None = None
    pool: str | None = None

    @property
    def block_count(self) -> int:
        """Number of whole cache blocks covered by `token_ids`."""
        return len(self.token_ids) // self.block_size

    @property
    def complete(self) -> bool:
        """Whether the event carries an aligned token list and one hash per whole block."""
        return (
            self.block_size > 0
            and len(self.token_ids) == self.block_count * self.block_size
            and len(self.block_hashes) == self.block_count > 0
        )


@dataclass(frozen=True)
class RemovedBlocks:
    """KV cache event for blocks removed from an engine."""

    block_hashes: tuple[Hashable, ...]
    group: int | None = None
    medium: str | None = None
    pool: str | None = None


@dataclass(frozen=True)
class CacheCleared:
    """KV cache event for a full engine cache reset."""

    ...


CacheEvent = StoredBlocks | RemovedBlocks | CacheCleared


def _block_extras(event: StoredBlocks, index: int) -> tuple[object, ...]:
    if event.extra_keys is None:
        return ()
    extras = event.extra_keys[index]
    return () if extras is None else tuple(extras)


def _cache_salt(event: StoredBlocks) -> tuple[bool, str | None]:
    if event.extra_keys is not None and len(event.extra_keys) != len(event.block_hashes):
        return False, None
    adapter = () if event.adapter is None else (event.adapter,)
    salt = None
    for index in range(len(event.block_hashes)):
        extras = _block_extras(event, index)
        if extras[: len(adapter)] != adapter:
            return False, None
        rest = extras[len(adapter) :]
        if index == 0 and event.parent_hash is None and len(rest) == 1:
            if not isinstance(rest[0], str):
                return False, None
            salt = rest[0]
        elif rest:
            return False, None
    return True, salt


def stored_identities(
    event: StoredBlocks, model: str, tokenizer: str, parent: bytes | None
) -> list[bytes] | None:
    """Compute prefix block identities for a stored event, or return None if unmappable."""
    if not event.complete or (event.parent_hash is not None and parent is None):
        return None
    supported, salt = _cache_salt(event)
    if not supported:
        return None
    namespace = CacheNamespace(model, tokenizer, event.adapter, salt)
    return block_identities(
        namespace,
        event.token_ids,
        event.block_size,
        parent=None if event.parent_hash is None else parent,
    )


def matched_identities(event: StoredBlocks, known: dict[Hashable, bytes]) -> list[bytes | None]:
    """Resolve each block hash in a stored event against known prefix identities."""
    return [known.get(block_hash) for block_hash in event.block_hashes]


def block_hashes(values: Any) -> tuple[Hashable, ...]:
    """Validate and convert a list of raw block hashes into a tuple."""
    if not isinstance(values, list) or not all(isinstance(v, bytes | int) for v in values):
        raise ValueError("block hashes must be a list of bytes or integers")
    return tuple(values)


class KvEventDecoder(ABC):
    """Decoder for KV cache event batches published by an engine backend."""

    recomputes_final_token: ClassVar[bool] = True
    min_block_tokens: ClassVar[int | None] = None

    @abstractmethod
    def decode_batch(self, payload: bytes) -> list[CacheEvent | None]:
        """Decode a raw event batch and emit None for each unsupported event type."""
        ...

    def decode_batch_with_rank(self, payload: bytes) -> tuple[list[CacheEvent | None], int | None]:
        """Decode a raw event batch and return any embedded data-parallel rank."""
        return self.decode_batch(payload), None


class MsgpackKvEvents(KvEventDecoder):
    """MessagePack decoder for engine KV cache event batches."""

    batch_shape: ClassVar[str] = "[timestamp, events, ...]"

    @abstractmethod
    def stored(
        self, item: dict[str, Any], parent: Hashable | None, tokens: list[int]
    ) -> StoredBlocks:
        """Build a StoredBlocks event from a decoded MessagePack map."""
        ...

    def removed_group(self, item: dict[str, Any]) -> int | None:
        """Extract the cache group ID from a BlockRemoved event item, if present."""
        return None

    def removed_pool(self, item: dict[str, Any]) -> str | None:
        """Extract the shared host KV pool identifier from a BlockRemoved item, if present."""
        pool = item.get("pool")
        return pool if isinstance(pool, str) and pool else None

    def stored_tokens(self, tokens: Any) -> list[int]:
        """Validate and extract prompt token IDs from a BlockStored event payload."""
        if not isinstance(tokens, list) or any(type(t) is not int for t in tokens):
            raise ValueError("stored-block token IDs must be integers")
        return tokens

    def decode_batch_with_rank(self, payload: bytes) -> tuple[list[CacheEvent | None], int | None]:
        """Unpack a MessagePack batch and return decoded cache events with any dp_rank."""
        try:
            batch = msgpack.unpackb(payload, raw=False, strict_map_key=False)
            if not isinstance(batch, list) or len(batch) < 2 or not isinstance(batch[1], list):
                raise ValueError(f"event batch must be {self.batch_shape}")
            dp_rank: int | None = None
            if len(batch) >= 3 and batch[2] is not None:
                raw_rank = batch[2]
                if type(raw_rank) is not int or raw_rank < 0:
                    raise ValueError(
                        f"event batch dp_rank must be a non-negative integer, got {raw_rank!r}"
                    )
                dp_rank = raw_rank
            return [self._event(item) for item in batch[1]], dp_rank
        except (msgpack.UnpackException, KeyError, TypeError) as exc:
            raise ValueError(f"malformed cache event batch: {exc}") from exc

    def decode_batch(self, payload: bytes) -> list[CacheEvent | None]:
        """Unpack a MessagePack batch and decode each cache event."""
        return self.decode_batch_with_rank(payload)[0]

    def _event(self, item: Any) -> CacheEvent | None:
        if not isinstance(item, dict):
            raise ValueError("cache event must be a map")
        kind = item.get("type")
        if kind == "AllBlocksCleared":
            return CacheCleared()
        if kind == "BlockRemoved":
            hashes = block_hashes(item["block_hashes"])
            return RemovedBlocks(
                hashes, self.removed_group(item), item.get("medium"), self.removed_pool(item)
            )
        if kind != "BlockStored":
            return None
        parent = item.get("parent_block_hash")
        tokens = self.stored_tokens(item["token_ids"])
        if parent is not None and not isinstance(parent, bytes | int):
            raise ValueError("parent block hash must be bytes or an integer")
        return self.stored(item, parent, tokens)
