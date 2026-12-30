"""Msgpack KV cache event decoder for vLLM."""

from __future__ import annotations

from collections.abc import Hashable
from typing import Any

from ...engines.kv_events import MsgpackKvEvents, StoredBlocks, block_hashes


def _event_pool(item: dict[str, Any]) -> str | None:
    pool = item.get("pool")
    if isinstance(pool, str) and pool:
        return pool
    ownership = item.get("ownership")
    if item.get("locality") == "REMOTE" and isinstance(ownership, str) and ownership:
        return ownership
    return None


class VllmKvEvents(MsgpackKvEvents):
    """Decoder for vLLM msgpack KV cache event batches."""

    def removed_group(self, item: dict[str, Any]) -> int | None:
        """Extract the cache group index from a removed-blocks payload."""
        return item.get("group_idx")

    def removed_pool(self, item: dict[str, Any]) -> str | None:
        """Extract the shared host KV pool identifier from a removed-blocks payload."""
        return _event_pool(item)

    def stored(
        self, item: dict[str, Any], parent: Hashable | None, tokens: list[int]
    ) -> StoredBlocks:
        """Build a `StoredBlocks` event from a decoded vLLM event payload."""
        extras = item.get("extra_keys")
        if extras is not None and not isinstance(extras, list):
            raise ValueError("extra keys must be a list")
        adapter = item.get("lora_name")
        if adapter is not None and not isinstance(adapter, str):
            raise ValueError("LoRA name must be a string")
        return StoredBlocks(
            block_hashes(item["block_hashes"]),
            parent,
            tuple(tokens),
            int(item["block_size"]),
            adapter,
            None if extras is None else tuple(None if k is None else tuple(k) for k in extras),
            item.get("group_idx"),
            item.get("kv_cache_spec_kind"),
            item.get("medium"),
            item.get("kv_cache_spec_sliding_window"),
            pool=_event_pool(item),
        )
