"""Connection-level engine process verification before sending API credentials."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from functools import partial
from typing import Any

import httpx

from .wire import local_failure

Trace = Callable[[str, dict[str, Any]], Awaitable[None]]
ProcessRead = Callable[[str], Awaitable[float]]
CONNECTED = "connection.connect_tcp.complete"
DEFAULT_PORTS = {"http": 80, "https": 443}


def on_connect(check: Callable[[], Awaitable[None]]) -> Trace:
    """Build an httpx trace callback that runs `check` on TCP connect and closes on failure."""

    async def trace(event: str, info: dict[str, Any]) -> None:
        if event != CONNECTED:
            return
        try:
            await check()
        except BaseException:
            await info["return_value"].aclose()
            raise

    return trace


def connection_hooks(
    check: Callable[[], Awaitable[None]],
) -> dict[str, list[Callable[[httpx.Request], Awaitable[None]]]]:
    """Build httpx request event hooks that run `check` on each new TCP connection."""
    trace = on_connect(check)

    async def hook(request: httpx.Request) -> None:
        request.extensions["trace"] = trace

    return {"request": [hook]}


async def check_process(url: str, trust: EngineTrust, process_start: ProcessRead) -> None:
    """Verify that the live engine process start matches the trusted start for `url`."""
    try:
        live = await process_start(url)
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError) as exc:
        # Wrap local resource errors in ConnectError with __cause__ preserved so callers classify
        # them as router-local faults. Re-raise other OS errors directly.
        if isinstance(exc, OSError) and not local_failure(exc):
            raise
        detail = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
        raise httpx.ConnectError(
            f"{url}: engine identity unreadable, so the connection carries no credential: {detail}"
        ) from exc
    trusted = trust.start(url)
    if trusted is None or live != trusted:
        raise httpx.ConnectError(
            f"{url}: engine process started at {live}, not the {trust.held} one, so the "
            "connection carries no credential"
        )


def endpoint(url: str) -> str:
    """Strip any trailing slash from an engine base URL."""
    return url.rstrip("/")


class EngineTrust:
    """Registry of trusted process start times for engines authorized to receive the API key."""

    held = "attested"

    def __init__(self, *, attested: bool, configured: Iterable[str] = ()) -> None:
        self.attested = attested
        self._starts: dict[str, float | None] = {}
        for url in configured:
            self.configure(url)

    def configure(self, url: str) -> None:
        """Trust a configured engine when the fleet runs without attestation."""
        if not self.attested:
            self._starts[endpoint(url)] = None

    def allows(self, url: str) -> bool:
        """Return True when `url` is currently trusted to receive the engine API key."""
        return endpoint(url) in self._starts

    def start(self, url: str) -> float | None:
        """Return the trusted process start time for `url`, or None."""
        return self._starts.get(endpoint(url))

    def grant(self, url: str, process_start: float) -> None:
        """Record `process_start` as the trusted process start time for `url`."""
        self._starts[endpoint(url)] = process_start

    def revoke(self, url: str) -> None:
        """Revoke API key trust for `url` when attestation is enabled."""
        if self.attested:
            self._starts.pop(endpoint(url), None)

    def observe(self, url: str, process_start: float) -> bool:
        """Revoke trust if an attested engine restarted, and return True if still trusted."""
        key = endpoint(url)
        if self.attested and key in self._starts and self._starts[key] != process_start:
            del self._starts[key]
        return key in self._starts

    def forget(self, url: str) -> None:
        """Remove `url` from the trust registry."""
        self._starts.pop(endpoint(url), None)


def _place(url: httpx.URL) -> tuple[str, str, int | None, str]:
    port = url.port or DEFAULT_PORTS.get(url.scheme)
    return url.scheme, url.host, port, url.path.rstrip("/")


class FirstStartTrust(EngineTrust):
    """Trust policy that pins each configured engine to its first observed process start."""

    held = "first checked"

    def __init__(self, urls: Iterable[str], process_start: ProcessRead) -> None:
        super().__init__(attested=True)
        self._engines = {endpoint(url): _place(httpx.URL(url)) for url in urls}
        self._read = process_start

    def allows(self, url: str) -> bool:
        """Return True when `url` matches a configured engine endpoint."""
        return endpoint(url) in self._engines

    def revoke(self, url: str) -> None:
        """Ignore revocation so each engine remains pinned to its first observed process start."""
        pass

    async def process_start(self, url: str) -> float:
        """Read the live process start for `url` and pin the first observed value."""
        live = await self._read(url)
        self._starts.setdefault(endpoint(url), live)
        return live

    def engine(self, url: httpx.URL) -> str | None:
        """Match a request URL to its configured engine base URL, or return None."""
        scheme, host, port, path = _place(url)
        for base, (b_scheme, b_host, b_port, b_path) in self._engines.items():
            if (scheme, host, port) == (b_scheme, b_host, b_port) and (
                path == b_path or path.startswith(b_path + "/")
            ):
                return base
        return None

    def check(self, request: httpx.Request) -> None:
        """Attach a connection-time process check to a request for a configured engine."""
        base = self.engine(request.url)
        if base is None:
            return
        check = on_connect(partial(check_process, base, self, self.process_start))
        previous: Trace | None = request.extensions.get("trace")

        async def trace(event: str, info: dict[str, Any]) -> None:
            if previous is not None:
                await previous(event, info)
            await check(event, info)

        request.extensions = {**request.extensions, "trace": trace}

    def hooks(self) -> dict[str, list[Callable[[httpx.Request], Awaitable[None]]]]:
        """Build httpx request event hooks that attach process verification to each request."""

        async def hook(request: httpx.Request) -> None:
            self.check(request)

        return {"request": [hook]}

    def transport(self, inner: httpx.AsyncBaseTransport) -> httpx.AsyncBaseTransport:
        """Wrap `inner` in a transport that attaches process verification to each request."""
        return _CheckedTransport(inner, self)


class _CheckedTransport(httpx.AsyncBaseTransport):
    def __init__(self, inner: httpx.AsyncBaseTransport, trust: FirstStartTrust) -> None:
        self.inner = inner
        self.trust = trust

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.trust.check(request)
        return await self.inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self.inner.aclose()
