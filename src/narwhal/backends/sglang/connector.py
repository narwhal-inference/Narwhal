"""Bootstrap-room KV handoff connector for SGLang engines."""

from __future__ import annotations

import itertools
import secrets
import threading
from collections.abc import Mapping
from typing import Any, ClassVar

from ...engines.connector import EngineShape, PrefillResult, RendezvousConnector

BOOTSTRAP_FIELDS = ("bootstrap_host", "bootstrap_port", "bootstrap_room")
FAKE_BOOTSTRAP_HOST = "2.2.2.2"


class SglangRendezvous(RendezvousConnector):
    """Rendezvous KV handoff where prefill and decode join the producer's bootstrap room."""

    diagnostics_fields: ClassVar[tuple[str, ...]] = BOOTSTRAP_FIELDS
    decode_wait_s: ClassVar[float] = 30.0

    def __init__(self) -> None:
        self._dp_counter = itertools.count()
        self._dp_lock = threading.Lock()

    @staticmethod
    def _producer_dp_size(producer: Mapping[str, Any]) -> int:
        raw = producer.get("dp_size")
        if type(raw) is int and raw > 1:
            return raw
        args = producer.get("args")
        if isinstance(args, list):
            dp = 1
            attn_dp = 1
            for index, arg in enumerate(args):
                if not isinstance(arg, str):
                    continue
                flag, equals, value = arg.partition("=")
                if flag not in ("--dp-size", "--attn-dp-size"):
                    continue
                if not equals:
                    value = args[index + 1] if index + 1 < len(args) else ""
                if isinstance(value, str) and value.isdigit() and int(value) > 0:
                    if flag == "--dp-size":
                        dp = int(value)
                    else:
                        attn_dp = int(value)
            effective = dp * attn_dp
            if effective > 1:
                return effective
        return 1

    def handoff_bound(self, lease_s: int) -> float:
        """Return how long a handoff remains usable under `lease_s`, in seconds."""
        return float(lease_s)

    def rendezvous(self, producer: Mapping[str, Any]) -> dict[str, Any]:
        """Build bootstrap rendezvous fields for `producer` balanced across its DP ranks."""
        bootstrap = producer.get("bootstrap")
        fields: dict[str, Any] = dict(bootstrap) if isinstance(bootstrap, Mapping) else {}
        dp_size = self._producer_dp_size(producer)
        if dp_size > 1:
            with self._dp_lock:
                rank = next(self._dp_counter) % dp_size
            count = ((1 << 63) - rank + dp_size - 1) // dp_size
            fields["bootstrap_room"] = secrets.randbelow(count) * dp_size + rank
        else:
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
        mla: bool = False,
    ) -> str | None:
        """Return why `prefill` cannot transfer KV cache to `decode` over Mooncake, or None."""
        prefill_tp, decode_tp = prefill.tensor_parallel, decode.tensor_parallel
        if prefill_tp < 1 or decode_tp < 1:
            return "tensor-parallel sizes must be at least 1"
        if prefill.data_parallel < 1 or decode.data_parallel < 1:
            return "data-parallel sizes must be at least 1"
        if prefill.dcp_size != 1 or decode.dcp_size != 1:
            return "SGLang Mooncake does not support decode context parallelism (dcp_size)"
        if (
            prefill.block_size is not None
            and decode.block_size is not None
            and prefill.block_size != decode.block_size
        ):
            return (
                f"SGLang Mooncake requires equal page sizes "
                f"(got {prefill.block_size} and {decode.block_size})"
            )
        if prefill_tp == decode_tp:
            return None
        smaller, larger = min(prefill_tp, decode_tp), max(prefill_tp, decode_tp)
        if larger % smaller != 0:
            return (
                f"SGLang Mooncake requires one tensor-parallel size to divide the other "
                f"(got {smaller} and {larger})"
            )
        if not mla and kv_heads is not None and kv_heads > 0:
            if larger > kv_heads:
                return (
                    f"SGLang Mooncake requires the larger tensor-parallel size ({larger}) to be "
                    f"at most the model's {kv_heads} KV heads"
                )
            if kv_heads % larger != 0:
                return (
                    f"SGLang Mooncake requires the model's {kv_heads} KV heads to be divisible by "
                    f"{larger}"
                )
        return None
