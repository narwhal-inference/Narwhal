"""KV cache event decoder stub for llama.cpp."""

from __future__ import annotations

from ...engines.kv_events import CacheEvent, KvEventDecoder


class NoKvEvents(KvEventDecoder):
    """Stub decoder for engines that do not publish KV cache events."""

    def decode_batch(self, payload: bytes) -> list[CacheEvent | None]:
        """Raise ValueError because llama.cpp does not publish KV cache events."""
        raise ValueError("llama.cpp publishes no cache events")
