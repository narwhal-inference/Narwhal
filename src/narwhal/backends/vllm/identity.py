"""Engine identity and Prometheus process-start readers for vLLM."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from typing import Any

import httpx

from ...engines.attestation import (
    EngineIdentity,
    EngineIdentityReader,
    attested_option,
    read_string,
)
from ...observability.metrics.families import samples, values
from .plan import nixl_config


def parse_process_start(metrics: str) -> float:
    """Parse `process_start_time_seconds` from Prometheus metrics text."""
    found = values(samples(metrics), "process_start_time_seconds")
    if not found:
        raise ValueError("/metrics has no process_start_time_seconds")
    value = found[0]
    if not math.isfinite(value) or value <= 0:
        raise ValueError("process_start_time_seconds must be positive and finite")
    return value


class VllmIdentity(EngineIdentityReader):
    """Identity reader for a vLLM engine."""

    sequence_flag = "--max-num-seqs"
    dp_flag = "--data-parallel-size"

    async def version(
        self, client: httpx.AsyncClient, base: str, headers: Mapping[str, str] | None = None
    ) -> str:
        """Fetch the engine version from `/version`."""
        return await read_string(client, base, "/version", "version", headers)

    async def read(
        self,
        client: httpx.AsyncClient,
        base: str,
        headers: Mapping[str, str] | None = None,
        *,
        process_start: float | None = None,
    ) -> EngineIdentity:
        """Fetch the version and process start timestamp of a running engine."""
        version = await self.version(client, base, headers)
        return EngineIdentity(version, await self._metrics_start(client, base, headers))

    async def process_start(self, client: httpx.AsyncClient, base: str) -> float:
        """Fetch `process_start_time_seconds` from `/metrics`."""
        return await self._metrics_start(client, base, None)

    async def _metrics_start(
        self, client: httpx.AsyncClient, base: str, headers: Mapping[str, str] | None
    ) -> float:
        response = await client.get(f"{base.rstrip('/')}/metrics", headers=headers)
        response.raise_for_status()
        return parse_process_start(response.text)

    def sequence_limit(self, attestation: Any) -> int | None:
        """Return aggregate sequence limit (`--max-num-seqs * dp_size`) from attested launch."""
        per_rank = super().sequence_limit(attestation)
        if per_rank is None:
            return None
        return per_rank * self.data_parallel_size(attestation)

    def kv_lease(self, attestation: Any) -> int | None:
        """Extract `kv_lease_duration` in seconds from the attested NIXL transfer config."""
        value = attested_option(attestation, "--kv-transfer-config")
        if value is None:
            return None
        try:
            config = json.loads(value)
        except ValueError:
            return None
        if not isinstance(config, dict):
            return None
        nixl = nixl_config(config)
        if nixl is None:
            return None
        extra = nixl.get("kv_connector_extra_config")
        lease = extra.get("kv_lease_duration") if isinstance(extra, dict) else None
        if type(lease) is not int or lease < 1:
            return None
        return lease
