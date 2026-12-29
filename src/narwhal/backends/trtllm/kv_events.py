"""KV cache event decoder stub for TensorRT-LLM."""

from __future__ import annotations

from ...engines.kv_events import CacheEvent, KvEventDecoder


class NoKvEvents(KvEventDecoder):
    """Stub decoder for engines that do not publish KV cache events."""

    def decode_batch(self, payload: bytes) -> list[CacheEvent | None]:
        """Raise ValueError because TensorRT-LLM does not publish KV cache events."""
        raise ValueError("TensorRT-LLM publishes no cache-event stream")
