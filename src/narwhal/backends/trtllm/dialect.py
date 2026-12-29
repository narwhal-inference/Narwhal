"""HTTP dialect for the TensorRT-LLM server."""

from __future__ import annotations

import math
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, ClassVar

from ...engines.dialect import EngineDialect
from .connector import PARAMS, PROMPT_IDS


class TrtllmDialect(EngineDialect):
    """HTTP routes, request fields, and response parsers for TensorRT-LLM."""

    name = "trtllm"
    tokenize_path = "/_internal/tokenize"
    tokenize_messages = False
    context_limit_flag = "--max_seq_len"
    token_ids = False
    one_token_chunks = True
    reports_output_tokens = True
    empty_token_chunks = True
    transfer_report_headers: ClassVar[Mapping[str, str]] = MappingProxyType(
        {"X-TRTLLM-return-metrics": "1"}
    )
    choice_fields = ("avg_decoded_tokens_per_iter",)
    reserved_fields = (PARAMS, PROMPT_IDS)

    def request_id(self, rid: str) -> tuple[dict[str, str], dict[str, Any]]:
        """Return the headers and body fields that attach `rid` to an engine request."""
        return {"x-request-id": rid}, {}

    def token_id_fields(self) -> dict[str, Any]:
        """Return no body fields because TensorRT-LLM does not stream token IDs."""
        return {}

    def tokenize_request(self, model: str | None, body: dict[str, Any]) -> dict[str, Any]:
        """Build a tokenize request body for a completion prompt."""
        return {"model": model, "prompt": body.get("prompt", "")}

    def stream_output_tokens(self, payload: dict[str, Any]) -> int | None:
        """Extract the generated token count from a stream chunk's `usage` block."""
        return self.usage_output_tokens(payload)

    def counts_by_usage(self, endpoint: str) -> bool:
        """Return True because TensorRT-LLM reports output token counts only in usage chunks."""
        return True

    def refused_request(self, endpoint: str, body: dict[str, Any]) -> tuple[str, str] | None:
        """Return an error and field name when `tool_choice` selects a named function, or None."""
        if isinstance(body.get("tool_choice"), dict):
            return (
                "a named function in tool_choice is not supported on TensorRT-LLM",
                "tool_choice",
            )
        return None

    def leg_transfer_seconds(self, payloads: list[dict[str, Any]]) -> float | None:
        """Parse KV transfer duration in seconds from `Server-Timing` headers."""
        for payload in payloads:
            timing = payload.get("Server-Timing")
            if not isinstance(timing, str):
                continue
            for entry in timing.split(","):
                name, *params = (part.strip() for part in entry.split(";"))
                if not name.endswith("kv_transfer"):
                    continue
                for param in params:
                    key, _, value = param.partition("=")
                    if key.strip() != "dur":
                        continue
                    try:
                        seconds = float(value) / 1000
                    except ValueError:
                        continue
                    if seconds > 0 and math.isfinite(seconds):
                        return seconds
        return None

    def decode_probe_extras(self, tokens: int) -> dict[str, Any]:
        """Return request body fields that keep a decode probe running past EOS."""
        return {"ignore_eos": True}

    def cold_probe_extras(self) -> dict[str, Any]:
        """Return extra body fields for a cold probe (unused on TensorRT-LLM)."""
        return {}
