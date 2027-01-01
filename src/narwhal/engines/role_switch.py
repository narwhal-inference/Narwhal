"""Prefill and decode role switching across engine backends."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Mapping
from typing import Any, ClassVar

import httpx

from ..types import Role, RoleModel

ROLE_SWITCH_TIMEOUT_S = 60.0


def role_switch_disabled(launch: Mapping[str, Any] | None) -> bool:
    """Return True when attested launch metadata declares that role switching is disabled."""
    return isinstance(launch, Mapping) and launch.get("role_switch") is False


class RoleSwitcher(ABC):
    """Backend strategy for switching an engine between prefill and decode roles."""

    model: ClassVar[RoleModel]
    requires_idle: ClassVar[bool] = False
    connectors: ClassVar[frozenset[str] | None] = None
    # Engine POST paths that mutate role state. A leased router relays them through the
    # sidecar lease-epoch fence.
    write_paths: ClassVar[tuple[str, ...]] = ()

    @property
    def engine_held(self) -> bool:
        """Whether each engine holds its own role."""
        return self.model is RoleModel.ENGINE

    @abstractmethod
    async def switch(
        self,
        client: httpx.AsyncClient,
        base: str,
        role: Role,
        launch: Mapping[str, Any] | None = None,
        *,
        wait_releases: bool = False,
    ) -> None:
        """Switch an engine to `role`, optionally after it releases KV memory."""
        ...

    async def place(
        self,
        client: httpx.AsyncClient,
        producer: tuple[str, Mapping[str, Any] | None],
        consumer: tuple[str, Mapping[str, Any] | None],
    ) -> None:
        """Assign the prefill role to `producer` and the decode role to `consumer`."""
        await self.switch(client, producer[0], Role.PREFILL, producer[1])
        await self.switch(client, consumer[0], Role.DECODE, consumer[1])

    def stale_handoff(self, producer: str, consumer: str) -> bool:
        """Return True when `consumer` must refresh its role before receiving from `producer`."""
        return False

    def record_handoff(self, producer: str, consumer: str) -> None:
        """Record a successful KV handoff from `producer` to `consumer`."""
        return None

    def forget(self, base: str) -> None:
        """Clear tracked handoff generation state for an engine URL."""
        return None

    async def refresh(
        self,
        client: httpx.AsyncClient,
        base: str,
        role: Role,
        launch: Mapping[str, Any] | None = None,
        *,
        wait_releases: bool = False,
    ) -> None:
        """Reapply an engine's role so it reconnects to current prefill engines."""
        return None

    async def role(self, client: httpx.AsyncClient, base: str) -> Role | None:
        """Query the engine's current role, or return None if the backend does not expose it."""
        return None


class FixedRoles(RoleSwitcher):
    """Roles fixed at engine launch."""

    model = RoleModel.FIXED

    async def switch(
        self,
        client: httpx.AsyncClient,
        base: str,
        role: Role,
        launch: Mapping[str, Any] | None = None,
        *,
        wait_releases: bool = False,
    ) -> None:
        """Leave the engine in its launch role."""
        ...


class RouterRoleSwitch(RoleSwitcher):
    """Roles assigned by the router without engine-side role changes."""

    model = RoleModel.ROUTER

    async def switch(
        self,
        client: httpx.AsyncClient,
        base: str,
        role: Role,
        launch: Mapping[str, Any] | None = None,
        *,
        wait_releases: bool = False,
    ) -> None:
        """Leave the engine untouched because the router tracks roles locally."""
        ...


class EngineHeldRoles(RoleSwitcher):
    """Roles held by each engine, with tracked producer generations per consumer."""

    model = RoleModel.ENGINE

    def __init__(self) -> None:
        self._generations: dict[str, int] = {}
        self._received: dict[str, dict[str, int]] = {}

    @abstractmethod
    async def change_role(
        self,
        client: httpx.AsyncClient,
        base: str,
        role: Role,
        launch: Mapping[str, Any] | None,
        *,
        wait_releases: bool = False,
    ) -> bool:
        """Request a role change on the engine and return True if its role changed."""
        ...

    async def switch(
        self,
        client: httpx.AsyncClient,
        base: str,
        role: Role,
        launch: Mapping[str, Any] | None = None,
        *,
        wait_releases: bool = False,
    ) -> None:
        """Switch an engine's role and increment its generation when it enters prefill."""
        base = base.rstrip("/")
        if not await self.change_role(client, base, role, launch, wait_releases=wait_releases):
            return
        self._received[base] = {}
        if role is Role.PREFILL:
            self._generations[base] = self._generations.get(base, 0) + 1

    async def place(
        self,
        client: httpx.AsyncClient,
        producer: tuple[str, Mapping[str, Any] | None],
        consumer: tuple[str, Mapping[str, Any] | None],
    ) -> None:
        """Assign prefill and decode roles, refresh `consumer` if stale, and record handoff."""
        await super().place(client, producer, consumer)
        if role_switch_disabled(consumer[1]):
            source, target = producer[0].rstrip("/"), consumer[0].rstrip("/")
            self._received.setdefault(target, {})[source] = self._generations.get(source, 0)
            return
        if self.stale_handoff(producer[0], consumer[0]):
            await self.refresh(client, consumer[0], Role.DECODE, consumer[1])
        self.record_handoff(producer[0], consumer[0])

    def stale_handoff(self, producer: str, consumer: str) -> bool:
        """Return True when `consumer` has not received from `producer`'s current generation."""
        source, target = producer.rstrip("/"), consumer.rstrip("/")
        received = self._received.get(target)
        generation = self._generations.get(source, 0)
        return received is None or received.get(source, generation) != generation

    def forget(self, base: str) -> None:
        """Clear recorded handoffs for an engine and increment its producer generation."""
        base = base.rstrip("/")
        self._received.pop(base, None)
        self._generations[base] = self._generations.get(base, 0) + 1

    def record_handoff(self, producer: str, consumer: str) -> None:
        """Record that `consumer` received KV state from `producer`'s current generation."""
        if not self.stale_handoff(producer, consumer):
            source, target = producer.rstrip("/"), consumer.rstrip("/")
            self._received[target][source] = self._generations.get(source, 0)

    async def refresh(
        self,
        client: httpx.AsyncClient,
        base: str,
        role: Role,
        launch: Mapping[str, Any] | None = None,
        *,
        wait_releases: bool = False,
    ) -> None:
        """Toggle an engine to the other role and back, optionally after it releases KV memory."""
        if role_switch_disabled(launch):
            return None
        other = Role.DECODE if role is Role.PREFILL else Role.PREFILL
        await self.switch(client, base, other, launch, wait_releases=wait_releases)
        # Clear recorded peers before switching back so an interrupted refresh retries cleanly.
        self._received.pop(base.rstrip("/"), None)
        await self.switch(client, base, role, launch, wait_releases=wait_releases)


async def current_roles(
    switcher: RoleSwitcher,
    client: httpx.AsyncClient,
    launches: Mapping[str, Mapping[str, Any] | None],
) -> dict[str, tuple[Role, Mapping[str, Any] | None]]:
    """Query each engine's current role and pair reachable roles with their launch records."""
    roles: dict[str, tuple[Role, Mapping[str, Any] | None]] = {}
    for base, launch in launches.items():
        try:
            role = await switcher.role(client, base)
        except (httpx.HTTPError, ValueError):
            continue
        if role is not None:
            roles[base] = (role, launch)
    return roles


async def restore_roles(
    switcher: RoleSwitcher,
    client: httpx.AsyncClient,
    roles: Mapping[str, tuple[Role, Mapping[str, Any] | None]],
) -> None:
    """Restore engines to saved roles, prefill engines first, and refresh stale decode engines."""
    failures: list[str] = []

    async def attempt(base: str, change: Awaitable[None]) -> bool:
        try:
            await change
        except (httpx.HTTPError, ValueError) as exc:
            failures.append(f"{base}: {type(exc).__name__}: {exc}")
            return False
        return True

    ordered = sorted(
        ((base, item) for base, item in roles.items() if not role_switch_disabled(item[1])),
        key=lambda item: item[1][0] is not Role.PREFILL,
    )
    restored = [
        (base, role, launch)
        for base, (role, launch) in ordered
        if await attempt(base, switcher.switch(client, base, role, launch))
    ]
    producers = [base for base, role, _ in restored if role is Role.PREFILL]
    for base, role, launch in restored:
        if role is Role.DECODE and any(switcher.stale_handoff(p, base) for p in producers):
            await attempt(base, switcher.refresh(client, base, role, launch))
    if failures:
        raise ValueError("; ".join(failures))
