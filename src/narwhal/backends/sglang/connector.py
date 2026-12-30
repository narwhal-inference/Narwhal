"""Bootstrap-room KV handoff connector for SGLang engines."""

from __future__ import annotations

import secrets
from collections.abc import Mapping
from typing import Any, ClassVar

from ...engines.connector import EngineShape, PrefillResult, RendezvousConnector

BOOTSTRAP_FIELDS = ("bootstrap_host", "bootstrap_port", "bootstrap_room")
FAKE_BOOTSTRAP_HOST = "2.2.2.2"


class SglangRendezvous(RendezvousConnector):
    """Rendezvous KV handoff where prefill and decode join the producer's bootstrap room."""

    diagnostics_fields: ClassVar[tuple[str, ...]] = BOOTSTRAP_FIELDS
    decode_wait_s: ClassVar[float] = 30.0

    def handoff_bound(self, lease_s: int) -> float:
        """Return how long a handoff remains usable under `lease_s`, in seconds."""
        return float(lease_s)

    def rendezvous(self, producer: Mapping[str, Any]) -> dict[str, Any]:
        """Build bootstrap rendezvous fields for `producer` with a fresh 63-bit room ID."""
        bootstrap = producer.get("bootstrap")
        fields: dict[str, Any] = dict(bootstrap) if isinstance(bootstrap, Mapping) else {}
        fields["bootstrap_room"] = secrets.randbits(63)
        return fields

    def prefill_body(
        self, body: dict[str, Any], rendezvous: dict[str, Any] | None
    ) -> dict[str, Any]:
        """Attach bootstrap rendezvous fields to the prefill request body."""
        return {**body, **(rendezvous or {})}

    def decode_body(
        self,
        body: dict[str, Any],
        *,
        result: PrefillResult | None = None,
        rendezvous: dict[str, Any] | None,
        url: str = "",
        endpoint: str = "",
    ) -> dict[str, Any]:
        """Attach bootstrap rendezvous fields and normalize token limits on the decode body."""
        return {**_lengths(body), **(rendezvous or {}), "stream": True}


def _lengths(body: dict[str, Any]) -> dict[str, Any]:
    if "max_completion_tokens" not in body:
        return dict(body)
    leg = dict(body)
    limit = leg.pop("max_completion_tokens")
    if limit:
        leg["max_tokens"] = limit
    return leg


class MooncakeConnector(SglangRendezvous):
    """SGLang rendezvous connector backed by the Mooncake transfer engine."""

    name = "mooncake"
    contract_name = "mooncake"

    def transfer_pair_problem(
        self,
        prefill: EngineShape,
        decode: EngineShape,
        *,
        kv_heads: int | None = None,
    ) -> str | None:
        """Return why `prefill` cannot transfer KV cache to `decode` over Mooncake, or None."""
        prefill_tp, decode_tp = prefill.tensor_parallel, decode.tensor_parallel
        if prefill_tp < 1 or decode_tp < 1:
            return "tensor-parallel sizes must be at least 1"
        if prefill_tp == decode_tp:
            return None
        smaller, larger = min(prefill_tp, decode_tp), max(prefill_tp, decode_tp)
        if larger % smaller != 0:
            return (
                f"SGLang Mooncake requires one tensor-parallel size to divide the other "
                f"(got {smaller} and {larger})"
            )
        return None
