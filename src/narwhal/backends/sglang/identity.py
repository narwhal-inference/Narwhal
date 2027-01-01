"""Engine identity and `/server_info` readers for SGLang."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx

from ...config import EngineContract
from ...engines.attestation import (
    HostStartReader,
    attested_launch,
    attested_option,
    string_field,
)

SERVER_INFO_PATH = "/server_info"
ATTESTED_FIELDS = frozenset(EngineContract().fields()) - {
    "connector_version",
    "cross_layers_blocks",
    "hybrid_kv_cache_manager",
    "kv_role",
    "transfer_mode",
    "enforce_handshake_compat",
    "dwdp",
}


async def server_info(
    client: httpx.AsyncClient, base: str, headers: Mapping[str, str] | None = None
) -> Any:
    """Fetch the JSON payload from `/server_info`."""
    info = await client.get(f"{base.rstrip('/')}{SERVER_INFO_PATH}", headers=headers)
    info.raise_for_status()
    return info.json()


def server_version(payload: Any) -> str:
    """Extract the engine version string from a `/server_info` payload."""
    return string_field(payload, "version", SERVER_INFO_PATH)


class SglangIdentity(HostStartReader):
    """Identity reader for an SGLang engine."""

    engine_name = "SGLang"
    contract_fields = ATTESTED_FIELDS
    sequence_flag = "--max-running-requests"
    dp_flag = "--dp-size"
    identity_needs_key = True

    async def version(
        self, client: httpx.AsyncClient, base: str, headers: Mapping[str, str] | None = None
    ) -> str:
        """Fetch the engine version from `/server_info`."""
        return server_version(await server_info(client, base, headers))

    def data_parallel_size(self, attestation: Any) -> int:
        """Return effective DP rank count from launch flags, launch metadata, or contract."""
        dp_raw = attested_option(attestation, "--dp-size")
        attn_raw = attested_option(attestation, "--attn-dp-size")
        dp = int(dp_raw) if dp_raw is not None and dp_raw.isdigit() and int(dp_raw) > 0 else 1
        attn_dp = (
            int(attn_raw)
            if attn_raw is not None and attn_raw.isdigit() and int(attn_raw) > 0
            else 1
        )
        effective = dp * attn_dp
        if effective > 1:
            return effective
        launch_dp = attested_launch(attestation).get("dp_size")
        if type(launch_dp) is int and launch_dp > 1:
            return launch_dp
        return super().data_parallel_size(attestation)

    def sequence_limit(self, attestation: Any) -> int | None:
        """Return the lower of `--max-running-requests` and the attested serving cap."""
        flag = super().sequence_limit(attestation)
        served = attested_launch(attestation).get("max_running_requests")
        if type(served) is not int or served < 1:
            return flag
        return served if flag is None else min(flag, served)

    def kv_lease(self, attestation: Any) -> int | None:
        """Return None because SGLang does not configure a KV lease."""
        return None
