"""HTTP dialect for the vLLM server."""

from __future__ import annotations

from typing import Any

from ...engines.dialect import EngineDialect


class VllmDialect(EngineDialect):
    """HTTP routes, request fields, and response parsers for vLLM."""

    name = "vllm"
    cache_reset_path = "/reset_prefix_cache"
    reserved_fields = (
        "vllm_xargs.kv_cache_report_mode",
        "vllm_xargs.kv_transfer_params",
        "vllm_xargs.ec_transfer_params",
    )
    tokenize_passthrough = (
        "tools",
        "chat_template",
        "chat_template_kwargs",
        "continue_final_message",
        "add_generation_prompt",
        "add_special_tokens",
    )
    kv_reserved_blocks = 1
    media_types = ("image",)

    def request_id(self, rid: str) -> tuple[dict[str, str], dict[str, Any]]:
        """Return the headers and body fields that attach `rid` to an engine request."""
        return {"x-request-id": rid}, {}

    def refused_request(self, endpoint: str, body: dict[str, Any]) -> tuple[str, str] | None:
        """Return an error and field name when a chat request disables `include_reasoning`."""
        if endpoint == "/v1/chat/completions" and body.get("include_reasoning", True) is not True:
            return "include_reasoning must be true", "include_reasoning"
        return None

    def token_id_fields(self) -> dict[str, Any]:
        """Return request body fields that stream token IDs on every generated token."""
        return {"return_token_ids": True, "stream_interval": 1}
