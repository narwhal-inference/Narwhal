"""Backend-specific HTTP paths, request fields, and response formats."""

from __future__ import annotations

import secrets
from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import Any, ClassVar

from .prefix import non_negative_ints


class EngineDialect(ABC):
    """HTTP endpoint paths, request parameters, and response parsers for an engine backend."""

    name: ClassVar[str]
    health_path: ClassVar[str] = "/health"
    tokenize_path: ClassVar[str | None] = "/tokenize"
    render_path: ClassVar[str | None] = None
    tokenize_messages: ClassVar[bool] = True
    context_limit_path: ClassVar[str | None] = None
    context_limit_flag: ClassVar[str | None] = None
    cache_reset_path: ClassVar[str | None] = None
    prefill_incompatible: ClassVar[tuple[str, ...]] = (
        "stream_options",
        "min_tokens",
        "n",
        "best_of",
        "max_completion_tokens",
    )
    token_ids: ClassVar[bool] = True
    one_token_chunks: ClassVar[bool] = False
    reports_output_tokens: ClassVar[bool] = False
    empty_token_chunks: ClassVar[bool] = False
    role_chunk_with_output: ClassVar[bool] = False
    keepalive_expiry_s: ClassVar[float] = 4.0
    engine_output_fields: ClassVar[tuple[str, ...]] = ("token_ids", "prompt_token_ids")
    choice_fields: ClassVar[tuple[str, ...]] = ()
    reserved_fields: ClassVar[tuple[str, ...]] = ()
    tokenize_passthrough: ClassVar[tuple[str, ...]] = ()
    decode_reserved_tokens: ClassVar[int] = 0
    kv_reserved_blocks: ClassVar[int] = 0
    render_passthrough: ClassVar[tuple[str, ...]] = ()
    # Render fields verified to tokenize identically to completions on this backend.
    cacheable_render_fields: ClassVar[tuple[str, ...]] = ()
    # Chat media types tested with Narwhal on this backend.
    media_types: ClassVar[tuple[str, ...]] = ()
    transfer_report_headers: ClassVar[Mapping[str, str]] = {}

    @abstractmethod
    def request_id(self, rid: str) -> tuple[dict[str, str], dict[str, Any]]:
        """Return the HTTP headers and body fields that propagate a request ID to the engine."""
        ...

    @abstractmethod
    def token_id_fields(self) -> dict[str, Any]:
        """Return request body fields that ask the engine to emit token IDs."""
        ...

    def leg_transfer_seconds(self, payloads: list[dict[str, Any]]) -> float | None:
        """Extract KV transfer duration in seconds from leg response payloads, if reported."""
        return None

    def stream_refused_fields(self, endpoint: str) -> tuple[str, ...]:
        """Return request body fields that the backend rejects on streaming endpoints."""
        return ()

    def refused_request(self, endpoint: str, body: dict[str, Any]) -> tuple[str, str] | None:
        """Return the error message and parameter if the request cannot be split, or None."""
        return None

    def silent_tools(self, endpoint: str, body: dict[str, Any]) -> bool:
        """Return True when the engine may generate a tool call without intermediate output."""
        return False

    def counts_by_usage(self, endpoint: str) -> bool:
        """Return True when output tokens must be counted from the final usage frame."""
        return False

    def streams_token_ids(self, endpoint: str) -> bool:
        """Return True when the engine streams token IDs on the given endpoint."""
        return self.token_ids

    def render_fields_cacheable(
        self, body: dict[str, Any], *, architecture: str = ""
    ) -> tuple[str, ...]:
        """Return render fields that this backend tokenizes identically to completions."""
        return self.cacheable_render_fields

    def tokenize_request(self, model: str | None, body: dict[str, Any]) -> dict[str, Any]:
        """Build a tokenize request payload from a completion or chat request body."""
        payload: dict[str, Any] = {"model": model}
        if "messages" in body:
            payload["messages"] = body["messages"]
            for field_name in self.tokenize_passthrough:
                if field_name in body:
                    payload[field_name] = body[field_name]
        else:
            payload["prompt"] = body.get("prompt", "")
            if "add_special_tokens" in body:
                payload["add_special_tokens"] = body["add_special_tokens"]
            if (
                "truncate_prompt_tokens" in self.tokenize_passthrough
                and "truncate_prompt_tokens" in body
            ):
                payload["truncate_prompt_tokens"] = body["truncate_prompt_tokens"]
        return payload

    def render_request(self, model: str | None, body: dict[str, Any]) -> dict[str, Any]:
        """Build a request payload that renders chat messages into a prompt string."""
        payload: dict[str, Any] = {"model": model, "messages": body["messages"]}
        for field_name in self.render_passthrough:
            if field_name in body:
                payload[field_name] = body[field_name]
        return payload

    def render_response(self, payload: dict[str, Any]) -> str | None:
        """Extract the rendered prompt string from a render endpoint response."""
        prompt = payload.get("prompt")
        return prompt if isinstance(prompt, str) else None

    def rendered_tokenize_request(
        self, model: str | None, prompt: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Build a tokenize request payload for an already-rendered prompt."""
        return {"model": model, "prompt": prompt, "add_special_tokens": False}

    def tokenize_response(self, payload: dict[str, Any]) -> int | None:
        """Extract a non-negative token count from a tokenize response."""
        value = payload.get("count") if isinstance(payload, dict) else None
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            return None
        try:
            count = int(value)
        except ValueError:
            return None
        return count if count >= 0 else None

    def context_limit(self, payload: dict[str, Any], model: str) -> int | None:
        """Extract the positive model context length from an engine metadata response."""
        limit = payload.get("max_model_len")
        return limit if type(limit) is int and limit > 0 else None

    def tokenize_token_ids(self, payload: dict[str, Any]) -> list[int] | None:
        """Extract token IDs from a tokenize response when their length matches the token count."""
        tokens = payload.get("tokens")
        if (
            not isinstance(tokens, list)
            or not non_negative_ints(tokens)
            or self.tokenize_response(payload) != len(tokens)
        ):
            return None
        return tokens

    def stream_output_tokens(self, payload: dict[str, Any]) -> int | None:
        """Extract the output token count reported in a stream frame, if present."""
        return None

    @staticmethod
    def usage_output_tokens(payload: dict[str, Any]) -> int | None:
        """Extract `completion_tokens` from a response usage object."""
        usage = payload.get("usage")
        count = usage.get("completion_tokens") if isinstance(usage, dict) else None
        return count if type(count) is int and count >= 0 else None

    def decode_probe_extras(self, tokens: int) -> dict[str, Any]:
        """Return request fields that force an inference probe to generate an exact token count."""
        return {"min_tokens": tokens, "ignore_eos": True}

    def peerless_fields(self) -> dict[str, Any] | None:
        """Return request fields that run an engine standalone without a KV handoff peer."""
        return None

    def backfill_cache_fields(self, body: dict[str, Any]) -> dict[str, Any]:
        """Return backend cache-isolation fields attached to background `P2` requests."""
        return {}

    def cache_reset_params(self, wait_s: float) -> dict[str, Any]:
        """Return query parameters for a prefix-cache reset request."""
        return {}

    def cold_probe_extras(self) -> dict[str, Any]:
        """Return request fields that bypass the prefix cache during a cold probe."""
        return {"cache_salt": secrets.token_urlsafe(32)}
