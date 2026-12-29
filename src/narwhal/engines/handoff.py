"""Per-request KV handoff state across prefill and decode legs."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from .connector import KvHandoff, PrefillResult
from .dialect import EngineDialect

PrefillLeg = Callable[[dict[str, Any] | None], Awaitable[PrefillResult | None]]


class HandoffLegs:
    """Coordinator for one request's prefill execution, KV descriptor, and decode leg."""

    def __init__(self, kv: KvHandoff, producer: Mapping[str, Any] | None = None) -> None:
        self.kv = kv
        self.connector = kv.name
        self.rendezvous = kv.rendezvous(producer or {})
        self.result: PrefillResult | None = None
        self.prefill_seconds: float | None = None
        self.prefilled_at: float | None = None
        self.task: asyncio.Task[PrefillResult | None] | None = None
        self._closed = False

    async def start(self, leg: PrefillLeg) -> HandoffLegs:
        """Execute the prefill leg synchronously, or spawn it as a task for concurrent handoff."""
        started = time.monotonic()

        async def run() -> PrefillResult | None:
            result = await leg(self.rendezvous)
            self.result = result
            self.prefilled_at = time.monotonic()
            self.prefill_seconds = self.prefilled_at - started
            return result

        if self.kv.concurrent:
            self.task = asyncio.create_task(run())
        else:
            await run()
        return self

    def prefill_body(self, body: dict[str, Any], dialect: EngineDialect) -> dict[str, Any]:
        """Build the one-token request body for the prefill leg."""
        return prefill_leg(body, self.kv, dialect, self.rendezvous)

    def decode_body(self, body: dict[str, Any], *, url: str, endpoint: str) -> dict[str, Any]:
        """Build the streaming request body for the decode leg."""
        return self.kv.decode_body(
            body, result=self.result, rendezvous=self.rendezvous, url=url, endpoint=endpoint
        )

    def first_token_bound(self, limit: float | None) -> float | None:
        """Return the effective first-token timeout for the decode leg."""
        return self.kv.first_token_bound(limit)

    def close(self) -> None:
        """Discard exported KV state for this handoff at most once."""
        if self._closed or self.result is None:
            return
        self._closed = True
        self.kv.discard(self.result)

    def failure(self) -> BaseException | None:
        """Return the exception raised by a completed concurrent prefill task, or None."""
        task = self.task
        if task is None or not task.done() or task.cancelled():
            return None
        return task.exception()

    async def settle(self, *, cancel: bool) -> BaseException | None:
        """Await or cancel the concurrent prefill task and return any uncanceled exception."""
        task = self.task
        if task is None:
            return None
        if cancel and not task.done():
            task.cancel()
        if not task.done():
            await asyncio.wait({task})
        return None if task.cancelled() else task.exception()

    @property
    def descriptor_json(self) -> str:
        """JSON-encoded handoff descriptor or rendezvous parameters."""
        if self.result is not None:
            return self.result.descriptor_json
        return json.dumps(self.rendezvous or {}, sort_keys=True)

    @property
    def parameters(self) -> dict[str, Any]:
        """Handoff parameters from the prefill result or rendezvous state."""
        return self.result.parameters() if self.result is not None else dict(self.rendezvous or {})

    def diagnostics(self) -> dict[str, Any]:
        """Extract the connector's diagnostic fields from the handoff parameters."""
        parameters = self.parameters
        return {name: parameters.get(name) for name in self.kv.diagnostics_fields}


def prefill_leg(
    body: dict[str, Any],
    kv: KvHandoff,
    dialect: EngineDialect,
    rendezvous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a one-token, non-streaming prefill request body stripped of decode-only fields."""
    leg = kv.prefill_body({**body, "max_tokens": 1, "stream": False}, rendezvous)
    for name in dialect.prefill_incompatible:
        leg.pop(name, None)
    return leg
