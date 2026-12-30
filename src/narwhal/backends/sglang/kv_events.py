"""Msgpack KV cache event decoder for SGLang."""

from __future__ import annotations

from collections.abc import Hashable
from typing import Any

from ...engines.kv_events import MsgpackKvEvents, StoredBlocks, block_hashes


class SglangKvEvents(MsgpackKvEvents):
    """Decoder for SGLang msgpack KV cache event batches."""

    min_block_tokens = 64
    batch_shape = "[timestamp, events, dp_rank]"

    def stored_tokens(self, tokens: Any) -> list[int]:
        """Extract integer token IDs from flat lists or EAGLE bigram token pairs."""
        if not isinstance(tokens, list):
            raise ValueError("stored-block token IDs must be integers")
        if all(type(t) is int for t in tokens):
            return tokens
        out: list[int] = []
        previous_next: int | None = None
        for pair in tokens:
            if (
                not isinstance(pair, list | tuple)
                or len(pair) != 2
                or type(pair[0]) is not int
                or type(pair[1]) is not int
            ):
                raise ValueError("stored-block token IDs must be integers or integer bigrams")
            if previous_next is not None and pair[0] != previous_next:
                raise ValueError("stored-block token IDs bigrams must be contiguous")
            out.append(pair[0])
            previous_next = pair[1]
        return out

    def stored(
        self, item: dict[str, Any], parent: Hashable | None, tokens: list[int]
    ) -> StoredBlocks:
        """Build a `StoredBlocks` event from a decoded SGLang event payload."""
        adapter = item.get("lora_id")
        if adapter is not None and not isinstance(adapter, str | int):
            raise ValueError("LoRA ID must be a string or an integer")
        hashes = block_hashes(item["block_hashes"])
        salt = item.get("cache_salt")
        if salt is not None and not isinstance(salt, str):
            raise ValueError("cache salt must be a string")
        named = () if adapter is None else (str(adapter),)
        extras = tuple(
            named + ((salt,) if salt is not None and index == 0 and parent is None else ())
            for index in range(len(hashes))
        )
        pool = item.get("pool")
        return StoredBlocks(
            hashes,
            parent,
            tuple(tokens),
            int(item["block_size"]),
            None if adapter is None else str(adapter),
            extras if any(extras) else None,
            medium=item.get("medium"),
            pool=pool if isinstance(pool, str) and pool else None,
        )
