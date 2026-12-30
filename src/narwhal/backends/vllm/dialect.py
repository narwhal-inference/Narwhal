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
    cacheable_render_fields = ("documents", "reasoning_effort")
    kv_reserved_blocks = 1
    media_types = ("image",)

    def render_fields_cacheable(
        self, body: dict[str, Any], *, architecture: str = ""
    ) -> tuple[str, ...]:
        """Return render fields whose `/tokenize` output matches `/v1/chat/completions`."""
        kwargs = body.get("chat_template_kwargs")
        if "messages" in body and kwargs is not None and not isinstance(kwargs, dict):
            return ()
        if architecture == "GptOssForCausalLM":
            return ("documents",)
        return self.cacheable_render_fields

    def tokenize_request(self, model: str | None, body: dict[str, Any]) -> dict[str, Any]:
        """Build a vLLM `/tokenize` payload with chat-template render fields merged."""
        payload = super().tokenize_request(model, body)
        if "messages" not in body:
            return payload
        documents = body.get("documents")
        effort = body.get("reasoning_effort")
        if documents is None and not isinstance(effort, str):
            return payload
        existing = payload.get("chat_template_kwargs")
        if existing is not None and not isinstance(existing, dict):
            return payload
        merged = dict(existing) if isinstance(existing, dict) else {}
        if documents is not None:
            merged["documents"] = documents
        if isinstance(effort, str):
            merged["reasoning_effort"] = effort
            if "enable_thinking" not in (existing or {}):
                merged["enable_thinking"] = effort != "none"
        payload["chat_template_kwargs"] = merged
        return payload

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

    def backfill_cache_fields(self, body: dict[str, Any]) -> dict[str, Any]:
        """Return a `cache_salt` isolating background `P2` prefixes from `P0` cache blocks."""
        salt = body.get("cache_salt")
        return {} if isinstance(salt, str) and salt else {"cache_salt": "narwhal-p2-backfill"}
