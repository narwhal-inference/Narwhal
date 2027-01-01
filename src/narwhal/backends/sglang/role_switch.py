"""HTTP role switcher for SGLang engines via `/pd_role_switch`."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping
from typing import Any

import httpx

from ...engines.role_switch import ROLE_SWITCH_TIMEOUT_S, EngineHeldRoles, role_switch_disabled
from ...types import Role
from .identity import server_info
from .plan import ROLE_SWITCH_CONNECTORS
from .runtime import PENDING_RELEASES

SWITCH_PATH = "/pd_role_switch"
IDLE_WAIT_S = 10.0
# SGLang releases KV memory from an aborted transfer within 30 s.
RELEASE_WAIT_S = 45.0
IDLE_POLL_S = 0.2


def _schedulers(info: Any) -> list[dict[str, Any]]:
    states = info.get("internal_states") if isinstance(info, dict) else None
    if not isinstance(states, list) or not states:
        return []
    if not all(isinstance(state, dict) for state in states):
        return []
    return states


def current_role(info: Any) -> str | None:
    """Extract `disaggregation_mode` (`prefill` or `decode`) when all DP ranks agree."""
    states = _schedulers(info)
    if not states:
        return None
    modes = {state.get("disaggregation_mode") for state in states}
    if len(modes) != 1:
        return None
    mode = next(iter(modes))
    return mode if mode in (Role.PREFILL.value, Role.DECODE.value) else None


def graph_memory(info: Any, launch: Mapping[str, Any] | None) -> float | None:
    """Resolve `decode_cuda_graph_memory_gb` from `/server_info` or the launch record."""
    values = [
        float(value)
        for state in _schedulers(info)
        if isinstance(value := state.get("decode_cuda_graph_memory_gb"), int | float)
        and not isinstance(value, bool)
        and value > 0
    ]
    if values:
        return max(values)
    if launch is not None:
        fallback = launch.get("decode_cuda_graph_memory_gb")
        if isinstance(fallback, int | float) and not isinstance(fallback, bool) and fallback > 0:
            return float(fallback)
    return None


class SglangRoleSwitch(EngineHeldRoles):
    """Role switcher that transitions idle SGLang engines through `/pd_role_switch`."""

    requires_idle = True
    connectors = frozenset(ROLE_SWITCH_CONNECTORS)
    write_paths = (SWITCH_PATH,)

    async def role(self, client: httpx.AsyncClient, base: str) -> Role | None:
        """Fetch the current role reported by an SGLang engine."""
        mode = current_role(await server_info(client, base))
        return None if mode is None else Role(mode)

    async def change_role(
        self,
        client: httpx.AsyncClient,
        base: str,
        role: Role,
        launch: Mapping[str, Any] | None,
        *,
        wait_releases: bool = False,
    ) -> bool:
        """Switch an engine to `role` once idle and return True when the role changed."""
        state = await server_info(client, base)
        observed = current_role(state)
        if observed == role.value:
            return False
        if role_switch_disabled(launch):
            raise ValueError(
                f"{base} has role switching disabled (fixed in {observed or 'unknown'} role) "
                f"and cannot switch to {role.value}"
            )
        body: dict[str, Any] = {"new_role": role.value}
        if role is Role.DECODE and (memory := graph_memory(state, launch)) is not None:
            body["decode_cuda_graph_memory_gb"] = memory
        limits = client.timeout
        timeout = httpx.Timeout(
            connect=limits.connect,
            read=None if limits.read is None else max(limits.read, ROLE_SWITCH_TIMEOUT_S),
            write=limits.write,
            pool=limits.pool,
        )
        started = busy_since = time.monotonic()
        while True:
            response = await client.post(f"{base}{SWITCH_PATH}", json=body, timeout=timeout)
            now = time.monotonic()
            if wait_releases and PENDING_RELEASES in response.text:
                busy_since = now
            waited = now - started >= RELEASE_WAIT_S or now - busy_since >= IDLE_WAIT_S
            if "not idle" not in response.text or waited:
                break
            await asyncio.sleep(IDLE_POLL_S)
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict) or result.get("success") is not True:
            message = result.get("message") if isinstance(result, dict) else result
            raise ValueError(f"engine refused the switch to {role.value}: {message}")
        return True
