"""Engine API key headers and connection-level process identity guards."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import httpx

from .attestation import fetch_spec_identity, read_process_start_of
from .trust import FirstStartTrust, ProcessRead, endpoint

if TYPE_CHECKING:
    from ..config import FleetConfig

Hooks = dict[str, list[Callable[[httpx.Request], Awaitable[None]]]]


class EngineKey:
    """Bearer credential headers paired with first-seen process verification per engine."""

    def __init__(
        self,
        cfg: FleetConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        process_start: ProcessRead | None = None,
    ) -> None:
        self.headers = cfg.engine_headers()
        specs = {endpoint(spec.url): spec for spec in cfg.engines}

        async def read(url: str) -> float:
            return await read_process_start_of(
                cfg, specs[endpoint(url)], transport=transport, identify=fetch_spec_identity
            )

        self.trust = FirstStartTrust(specs, process_start or read) if self.headers else None

    def hooks(self) -> Hooks | None:
        """Return httpx event hooks that verify engine process identity when a key is configured."""
        return None if self.trust is None else self.trust.hooks()

    def client(self, **options: Any) -> httpx.AsyncClient:
        """Build an httpx client configured with the engine API key and process identity hooks."""
        return httpx.AsyncClient(headers=self.headers, event_hooks=self.hooks(), **options)

    def transport(self, inner: httpx.AsyncBaseTransport) -> httpx.AsyncBaseTransport:
        """Wrap an httpx transport with engine process verification when a key is configured."""
        return inner if self.trust is None else self.trust.transport(inner)

    def engine_options(self) -> dict[str, Any]:
        """Return trust and process-start keyword arguments for EngineClient."""
        trust = self.trust
        return {"trust": trust, "process_start": None if trust is None else trust.process_start}
