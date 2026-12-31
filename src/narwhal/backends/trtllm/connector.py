"""Cache-transceiver KV handoff connector for TensorRT-LLM engines."""

from __future__ import annotations

import secrets
from typing import Any, ClassVar

from ...engines.connector import EngineShape, KvConnector, PrefillResult

PARAMS = "disaggregated_params"
PROMPT_IDS = "prompt_token_ids"
RECOMPUTE = "recompute"


def _ints(values: object) -> bool:
    return isinstance(values, list) and all(type(value) is int and value >= 0 for value in values)


def _power_of_two(value: int) -> bool:
    return value > 0 and (value & (value - 1)) == 0


class TransceiverConnector(KvConnector):
    """KV handoff connector between context-only prefill and generation-only decode."""

    param_key = PARAMS
    diagnostics_fields: ClassVar[tuple[str, ...]] = ("ctx_request_id",)
    min_output_tokens: ClassVar[int] = 2
    renewal_divisor: ClassVar[int] = 6

    def __init__(self, name: str, contract_name: str) -> None:
        self.name = name
        self.contract_name = contract_name

    def handoff_bound(self, lease_s: int) -> float:
        """Return how long a handoff remains usable within its lease margin, in seconds."""
        return float(lease_s - lease_s // self.renewal_divisor)

    def prefill_params(self) -> dict[str, Any]:
        """Return `disaggregated_params` fields for a `context_only` prefill request."""
        return {
            PARAMS: {
                "request_type": "context_only",
                "disagg_request_id": secrets.randbelow(2**63 - 1) + 1,
            }
        }

    def extract(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Extract and validate handoff parameters or a recompute marker from a prefill reply."""
        if not isinstance(payload, dict):
            raise ValueError("prefill response must be an object")
        choices = payload.get("choices")
        if choices is None:
            params = payload.get(PARAMS) or {}
            if not isinstance(params, dict):
                raise ValueError("handoff parameters must be an object")
            if params and params != {RECOMPUTE: True}:
                self._validate(params)
            return params
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ValueError("prefill choices must contain objects")
        exported = choices[0].get(PARAMS)
        if exported is None:
            return {}
        if not isinstance(exported, dict):
            raise ValueError("handoff parameters must be an object")
        if exported.get("ctx_request_id") is None and choices[0].get("finish_reason") == "stop":
            return {RECOMPUTE: True}
        params = {**exported, PROMPT_IDS: payload.get(PROMPT_IDS)}
        self._validate(params)
        return params

    @staticmethod
    def _validate(params: dict[str, Any]) -> None:
        if type(params.get("ctx_request_id")) is not int:
            raise ValueError("handoff requires an integer ctx_request_id")
        if not _ints(params.get("first_gen_tokens")) or not params["first_gen_tokens"]:
            raise ValueError("handoff requires the context leg's first_gen_tokens")
        if not _ints(params.get(PROMPT_IDS)) or not params[PROMPT_IDS]:
            raise ValueError("handoff requires the context leg's prompt_token_ids")
        state = params.get("encoded_opaque_state")
        if state is not None and not isinstance(state, str):
            raise ValueError("encoded_opaque_state must be a string")

    def attach(self, body: dict[str, Any], params: dict[str, Any]) -> None:
        """Attach `generation_only` handoff parameters and prompt token IDs to a decode body."""
        if params == {RECOMPUTE: True}:
            return
        self._validate(params)
        exported = {key: value for key, value in params.items() if key != PROMPT_IDS}
        body[PARAMS] = {**exported, "request_type": "generation_only"}
        if "messages" in body:
            body[PROMPT_IDS] = params[PROMPT_IDS]
        else:
            body["prompt"] = params[PROMPT_IDS]

    def decode_body(
        self,
        body: dict[str, Any],
        *,
        result: PrefillResult | None,
        rendezvous: dict[str, Any] | None = None,
        url: str,
        endpoint: str,
    ) -> dict[str, Any]:
        """Build the streaming decode body, attaching handoff fields for remote prefills."""
        leg = {**body, "stream": True}
        leg.pop(PARAMS, None)
        leg.pop(PROMPT_IDS, None)
        if result is not None:
            self.check_handoff(result, endpoint)
            if result.producer_url != url:
                self.attach(leg, self.extract({PARAMS: result.parameters()}))
        return leg

    def transfer_pair_problem(
        self,
        prefill: EngineShape,
        decode: EngineShape,
        *,
        kv_heads: int | None = None,
        mla: bool = False,
    ) -> str | None:
        """Return why `prefill` cannot send KV to `decode` via cache transceiver, or None."""
        prefill_tp, decode_tp = prefill.tensor_parallel, decode.tensor_parallel
        if prefill_tp < 1 or decode_tp < 1:
            return "tensor-parallel sizes must be at least 1"
        if prefill_tp == decode_tp:
            return None
        smaller, larger = min(prefill_tp, decode_tp), max(prefill_tp, decode_tp)
        if not (_power_of_two(prefill_tp) and _power_of_two(decode_tp)):
            return (
                f"TensorRT-LLM cache transceiver requires power-of-two tensor-parallel sizes "
                f"for mixed-size pairs (got {smaller} and {larger})"
            )
        return None
