"""HTTP dialect for the llama.cpp server."""

from __future__ import annotations

from typing import Any

from ...engines.dialect import EngineDialect
from .connector import SEAT_FIELD
from .identity import PROPS_PATH, context_tokens


class LlamacppDialect(EngineDialect):
    """HTTP routes, request fields, and response parsers for `llama-server`."""

    name = "llamacpp"
    render_path = "/apply-template"
    render_passthrough = ("tools", "chat_template_kwargs")
    context_limit_path = PROPS_PATH
    token_ids = False
    reports_output_tokens = True
    reserved_fields = (SEAT_FIELD, "cache_prompt", "n_predict")

    def request_id(self, rid: str) -> tuple[dict[str, str], dict[str, Any]]:
        """Return the headers and body fields that attach `rid` to an engine request."""
        return {"x-request-id": rid}, {}

    def token_id_fields(self) -> dict[str, Any]:
        """Return no body fields because llama.cpp does not stream token IDs."""
        return {}

    def tokenize_request(self, model: str | None, body: dict[str, Any]) -> dict[str, Any]:
        """Build a tokenize request body for a completion prompt."""
        return {"content": body.get("prompt", ""), "add_special": True, "parse_special": True}

    def rendered_tokenize_request(
        self, model: str | None, prompt: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Build a tokenize request body for an already-rendered prompt."""
        return {"content": prompt, "add_special": True, "parse_special": True}

    def tokenize_response(self, payload: dict[str, Any]) -> int | None:
        """Extract the token count from a tokenize response payload."""
        tokens = payload.get("tokens") if isinstance(payload, dict) else None
        return len(tokens) if isinstance(tokens, list) else None

    def context_limit(self, payload: dict[str, Any], model: str) -> int | None:
        """Extract the context token limit from a `/props` payload."""
        return context_tokens(payload)

    def stream_output_tokens(self, payload: dict[str, Any]) -> int | None:
        """Extract the generated token count from a stream chunk's `timings` block."""
        timings = payload.get("timings")
        count = timings.get("predicted_n") if isinstance(timings, dict) else None
        return count if type(count) is int and count >= 0 else None

    def decode_probe_extras(self, tokens: int) -> dict[str, Any]:
        """Return request body fields that keep a decode probe running past EOS."""
        return {"ignore_eos": True}

    def cold_probe_extras(self) -> dict[str, Any]:
        """Return extra body fields for a cold probe (unused on llama.cpp)."""
        return {}
