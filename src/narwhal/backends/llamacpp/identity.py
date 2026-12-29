"""Engine identity and `/props` readers for llama.cpp."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx

from ...engines.attestation import HostStartReader, read_string

PROPS_PATH = "/props"


def context_tokens(props: Any) -> int | None:
    """Extract the positive context token limit from `/props`, or return None."""
    settings = props.get("default_generation_settings") if isinstance(props, dict) else None
    limit = settings.get("n_ctx") if isinstance(settings, dict) else None
    return limit if type(limit) is int and limit > 0 else None


def slot_count(props: Any) -> int | None:
    """Extract the positive slot count from `/props`, or return None."""
    slots = props.get("total_slots") if isinstance(props, dict) else None
    return slots if type(slots) is int and slots > 0 else None


class LlamacppIdentity(HostStartReader):
    """Identity reader for a llama.cpp engine."""

    engine_name = "llama.cpp"
    contract_fields = frozenset()
    sequence_flag = "--parallel"
    identity_needs_key = True

    async def version(
        self, client: httpx.AsyncClient, base: str, headers: Mapping[str, str] | None = None
    ) -> str:
        """Fetch the `build_info` string from `/props`."""
        return await read_string(client, base, PROPS_PATH, "build_info", headers)

    def kv_lease(self, attestation: Any) -> int | None:
        """Return None because llama.cpp does not configure a KV lease."""
        return None
