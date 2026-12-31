"""KV handoff contract between a prefill engine and a decode engine."""

from __future__ import annotations

import json
import math
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar, Literal, Protocol


class HandoffExpired(Exception):
    """KV handoff whose lease expired before the decode leg started."""

    ...


class HandoffStepError(Exception):
    """Failure during a staged KV handoff control call."""

    def __init__(self, status: int, detail: str, reply: str = "") -> None:
        super().__init__(f"handoff step failed ({status}): {detail[:240]}")
        self.status = status
        self.detail = detail
        self.reply = reply


class EngineCalls(Protocol):
    """HTTP control interface used by staged KV handoff connectors."""

    async def get(self, url: str, path: str, *, timeout_s: float) -> dict[str, Any]:
        """Fetch a JSON object from an engine endpoint."""
        ...

    async def post(
        self, url: str, path: str, body: dict[str, Any], *, timeout_s: float
    ) -> dict[str, Any]:
        """Post a body to an engine path and return the JSON reply."""
        ...


HandoffPhase = Literal["prefill", "decode"]


@dataclass(frozen=True)
class EngineShape:
    """Parallel layout and optional KV block size for one engine."""

    tensor_parallel: int
    block_size: int | None = None
    data_parallel: int = 1
    expert_parallel: bool = False
    dcp_size: int = 1


@dataclass(frozen=True)
class PrefillResult:
    """Handoff descriptor returned by a prefill leg."""

    connector: str
    producer_url: str
    endpoint: str
    producer_request_id: str | None
    descriptor_json: str = field(repr=False)
    exported_state: Literal["backend_owned_descriptor"] = field(
        default="backend_owned_descriptor", init=False
    )
    first_token: Literal["producer_output_discarded"] = field(
        default="producer_output_discarded", init=False
    )
    continuation: Literal["original_prompt"] = field(default="original_prompt", init=False)

    def parameters(self) -> dict[str, Any]:
        """Decode and validate the JSON handoff parameters from the descriptor."""
        params = json.loads(self.descriptor_json)
        if not isinstance(params, dict) or not params:
            raise ValueError("handoff parameters must be a nonempty object")
        return params


LegOrder = Literal["sequential", "concurrent"]


class KvHandoff(ABC):
    """KV cache transfer protocol between a prefill engine and a decode engine."""

    name: str
    contract_name: str
    leg_order: ClassVar[LegOrder]
    diagnostics_fields: ClassVar[tuple[str, ...]] = ()

    staged: ClassVar[bool] = False
    min_output_tokens: ClassVar[int] = 1

    @property
    def concurrent(self) -> bool:
        """Whether the prefill and decode legs run concurrently."""
        return self.leg_order == "concurrent"

    @abstractmethod
    def handoff_bound(self, lease_s: int) -> float:
        """Return how many seconds a handoff descriptor remains valid under a KV lease."""
        ...

    async def claim(self, calls: EngineCalls, url: str, phase: HandoffPhase) -> dict[str, Any]:
        """Claim a seat on an engine for one phase of a staged handoff."""
        return {}

    def release(self, url: str, phase: HandoffPhase, seat: Mapping[str, Any]) -> None:
        """Release a previously claimed staged-handoff seat on an engine."""
        return None

    def forget(self, url: str) -> None:
        """Clear cached handoff state for an engine URL."""
        return None

    async def export(
        self,
        calls: EngineCalls,
        url: str,
        seat: Mapping[str, Any],
        result: PrefillResult,
        *,
        timeout_s: float,
    ) -> PrefillResult:
        """Export prefilled KV state from the prefill engine and return the updated descriptor."""
        return result

    async def restore(
        self,
        calls: EngineCalls,
        url: str,
        seat: Mapping[str, Any],
        result: PrefillResult,
        *,
        timeout_s: float,
    ) -> None:
        """Load exported KV state into the decode engine."""
        return None

    def discard(self, result: PrefillResult) -> None:
        """Discard exported KV state after a handoff finishes."""
        return None

    def first_token_bound(self, limit: float | None) -> float | None:
        """Return the effective first-token timeout in seconds for the decode leg."""
        return limit

    def rendezvous(self, producer: Mapping[str, Any]) -> dict[str, Any] | None:
        """Build rendezvous parameters shared between concurrent prefill and decode legs."""
        return None

    @abstractmethod
    def prefill_body(
        self, body: dict[str, Any], rendezvous: dict[str, Any] | None
    ) -> dict[str, Any]:
        """Build the request body for the prefill leg."""
        ...

    @abstractmethod
    def decode_body(
        self,
        body: dict[str, Any],
        *,
        result: PrefillResult | None,
        rendezvous: dict[str, Any] | None,
        url: str,
        endpoint: str,
    ) -> dict[str, Any]:
        """Build the request body for the decode leg."""
        ...

    def prefill_result(
        self, payload: dict[str, Any], *, url: str, endpoint: str, request_id: str | None
    ) -> PrefillResult | None:
        """Extract the handoff descriptor from a prefill response payload."""
        return None

    def check_handoff(self, result: object, endpoint: str) -> None:
        """Validate that a prefill descriptor matches this connector and endpoint."""
        if not isinstance(result, PrefillResult):
            raise ValueError("decode requires the typed result returned by prefill")
        if result.connector != self.name or result.endpoint != endpoint:
            raise ValueError("handoff connector or endpoint does not match decode")

    def transfer_pair_problem(
        self,
        prefill: EngineShape,
        decode: EngineShape,
        *,
        kv_heads: int | None = None,
        mla: bool = False,
    ) -> str | None:
        """Return why `prefill` cannot transfer KV cache to `decode`, or None if supported."""
        if prefill.tensor_parallel < 1 or decode.tensor_parallel < 1:
            return "tensor-parallel sizes must be at least 1"
        if prefill.data_parallel < 1 or decode.data_parallel < 1:
            return "data-parallel sizes must be at least 1"
        if prefill.tensor_parallel != decode.tensor_parallel:
            smaller = min(prefill.tensor_parallel, decode.tensor_parallel)
            larger = max(prefill.tensor_parallel, decode.tensor_parallel)
            return f"{self.name} requires equal tensor-parallel sizes (got {smaller} and {larger})"
        return None


def transfer_pair_problems(
    connector: KvHandoff,
    shapes: Mapping[str, EngineShape],
    *,
    pairs: Sequence[tuple[str, str]] | None = None,
    kv_heads: int | None = None,
    mla: bool = False,
) -> list[str]:
    """Validate every permitted `(prefill, decode)` engine pair against `connector`."""
    ids = sorted(shapes)
    checked = list(pairs) if pairs is not None else [(a, b) for a in ids for b in ids if a != b]
    checked_set = set(checked)
    failures: dict[tuple[str, str], str] = {}
    for src, dst in checked:
        if src == dst or src not in shapes or dst not in shapes:
            continue
        problem = connector.transfer_pair_problem(
            shapes[src], shapes[dst], kv_heads=kv_heads, mla=mla
        )
        if problem is not None:
            failures[(src, dst)] = problem
    problems: list[str] = []
    seen_symmetric: set[tuple[frozenset[str], str]] = set()
    seen_messages: set[str] = set()
    for src, dst in checked:
        problem = failures.get((src, dst))
        if problem is None:
            continue
        if (dst, src) in checked_set and failures.get((dst, src)) == problem:
            key = (frozenset((src, dst)), problem)
            if key in seen_symmetric:
                continue
            seen_symmetric.add(key)
            first, second = sorted((src, dst))
            message = f"{first} and {second}: {problem}"
        else:
            message = f"{src} -> {dst}: {problem}"
        if message not in seen_messages:
            seen_messages.add(message)
            problems.append(message)
    return problems


class KvConnector(KvHandoff):
    """Sequential KV handoff where prefill completes before decode starts."""

    leg_order: ClassVar[LegOrder] = "sequential"

    param_key: ClassVar[str]

    @abstractmethod
    def prefill_params(self) -> dict[str, Any]:
        """Return request body fields that instruct the prefill engine to export KV state."""
        ...

    def prefill_body(
        self, body: dict[str, Any], rendezvous: dict[str, Any] | None
    ) -> dict[str, Any]:
        """Build the prefill request body with connector export parameters."""
        return {**body, **self.prefill_params()}

    @abstractmethod
    def extract(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Extract connector handoff parameters from a prefill response."""
        ...

    @abstractmethod
    def attach(self, body: dict[str, Any], params: dict[str, Any]) -> None:
        """Attach connector handoff parameters to a decode request body."""
        ...

    def prefill_result(
        self, payload: dict[str, Any], *, url: str, endpoint: str, request_id: str | None
    ) -> PrefillResult:
        """Extract and serialize the handoff descriptor from a prefill response."""
        params = self.extract(payload)
        if not params:
            raise ValueError("missing handoff parameters")
        return PrefillResult(
            self.name, url, endpoint, request_id, json.dumps(params, allow_nan=False)
        )

    def decode_body(
        self,
        body: dict[str, Any],
        *,
        result: PrefillResult | None,
        rendezvous: dict[str, Any] | None = None,
        url: str,
        endpoint: str,
    ) -> dict[str, Any]:
        """Build the streaming decode body and attach remote prefill handoff parameters."""
        leg = {**body, "stream": True}
        leg.pop(self.param_key, None)
        if result is not None:
            self.check_handoff(result, endpoint)
            params = self.extract({self.param_key: result.parameters()})
            if result.producer_url != url:
                self.attach(leg, params)
        return leg


class RendezvousConnector(KvHandoff):
    """Concurrent KV handoff that pairs prefill and decode legs via shared parameters."""

    leg_order: ClassVar[LegOrder] = "concurrent"
    decode_wait_s: ClassVar[float]

    @abstractmethod
    def rendezvous(self, producer: Mapping[str, Any]) -> dict[str, Any]:
        """Build the rendezvous parameters shared by the prefill and decode legs."""
        ...

    def first_token_bound(self, limit: float | None) -> float:
        """Cap the decode first-token timeout at the connector's decode wait limit."""
        return min(limit or math.inf, self.decode_wait_s)
