"""Lease-based write fencing for controller API requests."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Protocol

import httpx2

from narwhal.runtime import kubernetes_api
from narwhal.runtime.kubernetes_api import (
    ApiClient,
    Kind,
)

from .. import cluster as cluster_client
from .. import objects as kubernetes_objects
from .log import log


class Leadership(Protocol):
    """Protocol for the leader election Lease held by the controller."""

    @property
    def owned(self) -> bool:
        """Lease ownership state from the last claim or renewal."""
        ...

    def valid(self) -> bool:
        """Return True when the controller holds an unexpired Lease."""
        ...

    def claim(self) -> bool:
        """Acquire the Lease when it is free, expired, or already owned."""
        ...

    def renew(self) -> bool:
        """Extend the Lease held by the controller and return True on success."""
        ...


class LeaseLost(BaseException):
    """Exception raised when a write is refused after losing the controller Lease."""

    pass


class FencedTransport(httpx2.BaseTransport):
    """HTTP transport that refuses non-GET requests after the controller Lease lapses."""

    def __init__(
        self,
        inner: httpx2.BaseTransport,
        allowed: Callable[[], bool],
        lost: Callable[[], Any],
    ) -> None:
        self._inner = inner
        self._allowed = allowed
        self._lost = lost

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        """Forward `request`, or raise `LeaseLost` on non-GET calls without a valid Lease."""
        if request.method != "GET" and not self._allowed():
            log.error("%s %s refused: the controller Lease is lost", request.method, request.url)
            self._lost()
            raise LeaseLost(f"{request.method} {request.url.path}: the controller Lease is lost")
        return self._inner.handle_request(request)

    def close(self) -> None:
        """Close the underlying HTTP transport."""
        self._inner.close()

    def __deepcopy__(self, memo: dict[int, Any]) -> FencedTransport:
        return self


def fenced_client(
    connection: kubernetes_api.Connection,
    lease: Leadership,
    *,
    timeout_s: float,
    lost: Callable[[], Any],
    transport: httpx2.BaseTransport | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> ApiClient:
    """Build an `ApiClient` that fences non-GET requests on `lease`."""
    inner = transport or httpx2.HTTPTransport(
        verify=connection.ssl_context if connection.ssl_context is not None else True,
        trust_env=False,
    )
    return ApiClient(
        connection,
        field_manager=kubernetes_objects.MANAGER,
        timeout_s=timeout_s,
        transport=FencedTransport(inner, lambda: lease.valid(), lost),
        sleep=sleep,
    )


class FencedCluster(cluster_client.ApiCluster):
    """Cluster client that reads directly and writes through a Lease-fenced client."""

    def __init__(self, client: ApiClient, writer: ApiClient) -> None:
        super().__init__(client)
        self.writer = writer

    def create(self, kind: Kind, obj: Mapping[str, Any]) -> dict[str, Any]:
        """Create an object and return the stored manifest."""
        return self.writer.create(kind, obj)

    def apply(self, kind: Kind, obj: Mapping[str, Any]) -> dict[str, Any]:
        """Create or update an object with server-side apply."""
        return self.writer.apply(kind, obj, force=True)

    def patch(
        self, kind: Kind, name: str, operations: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        """Apply JSON Patch operations to a named object."""
        return self.writer.patch(kind, name, operations)

    def delete(self, kind: Kind, name: str, *, uid: str | None = None) -> bool:
        """Delete an object in the background and return True when it existed."""
        return self.writer.delete(kind, name, propagation=kubernetes_objects.BACKGROUND, uid=uid)
