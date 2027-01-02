"""Reconnecting SSH and Kubernetes router links for saved fleets in the app."""

from __future__ import annotations

import contextlib
import os
import re
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import httpx

from ..dev import watch
from ..fleet.names import SavedFleet
from ..fleet.remote import RemoteRun
from ..runtime.control_token import headers

RETRY_S = 5.0
CLUSTER_INTERVAL_S = 2.0
CLUSTER_ANSWER_S = 30.0
Answer = tuple[dict[str, Any], str]


class Trouble(Exception):
    """Labeled connection or router failure surfaced in a fleet status row."""

    def __init__(self, label: str, detail: str) -> None:
        super().__init__(detail)
        self.label = label


class Line(Protocol):
    """Protocol for a fleet connection returning router state and Prometheus metrics."""

    @property
    def about(self) -> Mapping[str, Any]:
        """Connection metadata including router address, model, slots, and secrets."""
        ...

    @property
    def paced(self) -> bool:
        """Whether `fetch` blocks for its own polling interval."""
        ...

    def fetch(self) -> Answer:
        """Router state dictionary and Prometheus metrics text."""
        ...

    def close(self) -> None:
        """Release sockets, child processes, and HTTP transports."""
        ...


@dataclass(frozen=True)
class Connection:
    """Opened reader callback and metadata yielded by a target context manager."""

    read: Callable[[], Answer]
    about: Mapping[str, Any] = field(default_factory=dict)
    paced: bool = False


def checked(found: httpx.Response) -> httpx.Response:
    """Validated HTTP response, raising `Trouble` on auth or status failures."""
    if found.status_code in (401, 403):
        raise Trouble("token refused", "the router refused the control token")
    if not found.is_success:
        raise Trouble("router error", f"the router answered HTTP {found.status_code}")
    return found


def _said(error: Exception) -> str:
    return re.sub(r"; inspect \S+", "", str(error)) or type(error).__name__


class Held:
    """Reconnecting wrapper around a context-managed `Connection` with retry backoff."""

    def __init__(
        self,
        connect: Callable[[], AbstractContextManager[Connection]],
        *,
        retry_s: float = RETRY_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._connect, self._retry_s, self._clock = connect, retry_s, clock
        self._stack = contextlib.ExitStack()
        self._open: Connection | None = None
        self._again = 0.0
        self._error: Exception = OSError("not connected")
        self.about: Mapping[str, Any] = {}

    @property
    def paced(self) -> bool:
        """Whether the currently open connection paces its own polling."""
        return self._open is not None and self._open.paced

    def fetch(self) -> Answer:
        """Fetch state and metrics, reopening the connection after backoff when closed."""
        if self._open is None and self._clock() < self._again:
            raise self._error
        try:
            if self._open is None:
                self._open = self._stack.enter_context(self._connect())
                self.about = self._open.about
            return self._open.read()
        except httpx.TimeoutException:
            if self._open is not None:
                raise
            self._fail(Trouble("unreachable", "the router did not answer in time"))
        except httpx.TransportError:
            place = self.about.get("address") or "its address"
            self._fail(Trouble("unreachable", f"SSH works, but no router answers at {place}"))
        except (Trouble, httpx.HTTPError, OSError) as error:
            self._fail(error)
        except (ValueError, LookupError, TypeError, AttributeError) as error:
            self._fail(error if self._open is not None else Trouble("unusable", _said(error)))
        except Exception as error:
            self._fail(Trouble("unreachable", _said(error)))
        raise self._error

    def _fail(self, error: Exception) -> None:
        self._error, self._again = error, self._clock() + self._retry_s
        self.close()

    def close(self) -> None:
        """Close the active connection context stack."""
        self._open = None
        with contextlib.suppress(Exception):
            self._stack.close()


@contextlib.contextmanager
def remote(saved: SavedFleet) -> Iterator[Connection]:
    """Context manager opening an SSH Unix-socket connection to a remote local fleet."""
    run = RemoteRun(saved.host, saved.run)
    try:
        path = run.socket()
        documents = run.documents
        if (documents.get("lifecycle.json") or {}).get("phase") in ("stopped", "failed"):
            raise Trouble("stopped", f"the fleet on {saved.host} is stopped")
        template = documents.get("template.json") or {}
        transport = httpx.HTTPTransport(uds=str(path))
        with httpx.Client(
            transport=transport, timeout=watch.FETCH_TIMEOUT_S, headers=headers(run.token)
        ) as client:

            def read() -> Answer:
                state = checked(client.get(f"{run.address}/narwhal/state"))
                return state.json(), checked(client.get(f"{run.address}/metrics")).text

            yield Connection(
                read,
                {
                    "address": run.address,
                    "model": (template.get("model") or {}).get("served_name"),
                    "slots": (template.get("runtime") or {}).get("slots"),
                    "secrets": (run.token,),
                },
            )
    finally:
        run.close()


@contextlib.contextmanager
def deployed(saved: SavedFleet) -> Iterator[Connection]:
    """Context manager opening SSH port-forwards to a deployed SSH fleet."""
    from ..deployment.spec import fleet_spec
    from ..fleet import cli as fleet_cli
    from ..fleet.routers import RouterClient
    from ..fleet.watch import READ_SECONDS, Reader, enrich_state_with_run_stores

    path = Path(saved.fleet)
    loaded = fleet_spec.load(path, target="ssh", environ=os.environ, base=Path(saved.directory)).env
    token = loaded[fleet_cli.ROUTER_TOKEN_ENV]
    urls = [loaded[name].rstrip("/") for name, _ in fleet_cli.ROUTERS if loaded.get(name)]
    with tempfile.TemporaryDirectory(prefix="narwhal-app-") as folder:
        env = {**fleet_spec.workstation(os.environ), **loaded}
        with (
            fleet_cli.forwarded(env, Path(folder)) as reach,
            Reader(
                RouterClient(
                    urls, timeout_s=READ_SECONDS, headers=headers(token), sockets=reach.sockets
                ),
                check=reach.check,
            ) as reader,
        ):
            run = _run_directory(saved)

            def read() -> Answer:
                state, metrics = reader.fetch(reader.url)
                return enrich_state_with_run_stores(state, run), metrics

            yield Connection(
                read,
                {
                    "address": urls[0],
                    "model": loaded.get("NARWHAL_ENGINE_MODEL_NAME"),
                    "secrets": (token,),
                },
            )


def _run_directory(saved: SavedFleet) -> Path | None:
    from ..fleet import names

    found = names._run_of(saved)
    return Path(found) if found else None


@contextlib.contextmanager
def cluster(saved: SavedFleet) -> Iterator[Connection]:
    """Context manager opening a Kubernetes watch reader for a cluster fleet."""
    from ..deployment.kubernetes import cli as kubernetes_cli
    from ..deployment.kubernetes import cluster as cluster_client
    from ..deployment.spec import fleet_spec

    loaded: Mapping[str, str] = {}
    if saved.fleet:
        loaded = fleet_spec.load(Path(saved.fleet), target="kubernetes", environ=os.environ).env
    namespace = loaded.get(cluster_client.NAMESPACE) or saved.namespace
    with tempfile.TemporaryDirectory(prefix="narwhal-app-") as folder:
        session = kubernetes_cli.Session(
            Path(folder),
            {**fleet_spec.workstation(os.environ), cluster_client.NAMESPACE: namespace},
            announce=lambda _: None,
            logs=Path(folder) / kubernetes_cli.KUBECTL_LOGS,
        )
        with kubernetes_cli.KubernetesWatchReader(
            session, interval_s=CLUSTER_INTERVAL_S, timeout_s=CLUSTER_ANSWER_S
        ) as reader:
            yield Connection(
                lambda: reader.fetch(reader.url),
                {"address": reader.url, "model": loaded.get("NARWHAL_ENGINE_MODEL_NAME")},
                paced=True,
            )


def line(saved: SavedFleet) -> Held:
    """Reconnecting `Held` link for a saved remote-local, SSH, or Kubernetes fleet."""
    if saved.host:
        return Held(lambda: remote(saved))
    return Held(lambda: cluster(saved) if saved.target == "kubernetes" else deployed(saved))
