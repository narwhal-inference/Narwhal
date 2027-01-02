"""Fleet discovery, polling trackers, and snapshot builders for the terminal app."""

from __future__ import annotations

import contextlib
import itertools
import math
import os
import shlex
import signal
import statistics
import subprocess
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any

import httpx

from ..dev import lifecycle, watch
from ..fleet import names
from ..fleet.names import SavedFleet
from ..redaction import Redactor
from ..runtime.control_token import ROUTER_TOKEN_ENV, headers, token_problem
from . import links, views
from .links import Answer, Line, Trouble

INTERVAL_S = 1.0
DISCOVER_S = 5.0
STATE_MARKS = {
    "live": "L",
    "draining": "R",
    "ejected": "E",
    "quarantined": "Q",
    "cordoned": "C",
}
ROLE_MARKS = {"prefill": "P", "decode": "D"}
RATES = ("requests_per_second", "output_tokens_per_second")
LATENCIES = ("ttft_s", "tpot_s")
CLOSE_S = 2.0
SETTLED_SAMPLES = 4


@dataclass(frozen=True)
class Source:
    """Connection target, credentials, and metadata for one tracked fleet."""

    name: str
    location: str
    address: str
    tokens: tuple[str, ...] = field(repr=False)
    model: str | None = None
    slots: int | None = None
    slo: tuple[float | None, float | None] = (None, None)
    command: str = ""
    problem: str = ""
    trouble: str = "unreadable"
    target: str = "local"
    ask: tuple[str, ...] = ()
    saved: SavedFleet | None = None


class Incomplete(Exception):
    """Discovery error carrying partial fleet sources when saved fleets fail to load."""

    def __init__(self, sources: list[Source], cause: str) -> None:
        super().__init__(cause)
        self.sources = sources


class RouterLine:
    """Direct HTTP connection to a local router with token fallback."""

    about: Mapping[str, Any] = MappingProxyType({})
    paced = False

    def __init__(self, source: Source) -> None:
        self._url, self._tokens = source.address, list(source.tokens)
        self._client = httpx.Client(timeout=watch.FETCH_TIMEOUT_S, trust_env=False)

    def _get(self, path: str) -> httpx.Response:
        if not self._tokens:
            raise Trouble("no token", "the fleet has no router token")
        while True:
            found = self._client.get(self._url + path, headers=headers(self._tokens[0]))
            if found.status_code != 401 or len(self._tokens) == 1:
                break
            del self._tokens[0]
        return links.checked(found)

    def fetch(self) -> Answer:
        """Router state dictionary and Prometheus metrics text from the active router."""
        return self._get("/narwhal/state").json(), self._get("/metrics").text

    def close(self) -> None:
        """Close the underlying HTTP client."""
        self._client.close()


def connect(source: Source) -> Line:
    """Open a polling connection for a local or saved fleet source."""
    return RouterLine(source) if source.saved is None else links.line(source.saved)


def _trouble(error: Exception) -> tuple[str, str]:
    if isinstance(error, Trouble):
        return error.label, str(error)
    if isinstance(error, httpx.HTTPError | OSError):
        return "unreachable", str(error) or type(error).__name__
    return "unreadable", f"the router state is not usable: {error or type(error).__name__}"


def _finite(value: Any) -> Any:
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {key: _finite(one) for key, one in value.items()}
    if isinstance(value, list):
        return [_finite(one) for one in value]
    return value


def _tokens(root: Path) -> tuple[str, ...]:
    found = []
    path = root / "router-token"
    if path.is_file():
        found.append(path.read_text(encoding="utf-8").strip())
    found.append(os.environ.get(ROUTER_TOKEN_ENV, "").strip())
    return tuple(dict.fromkeys(t for t in found if t and token_problem(t) is None))


def _names(roots: Iterable[Path]) -> dict[Path, str]:
    names = {root: [root.name, f"{root.parent.parent.name}/{root.name}"] for root in roots}
    counted = Counter(name for both in names.values() for name in both)
    return {
        root: next((name for name in both if counted[name] == 1), str(root))
        for root, both in names.items()
    }


def _local(root: Path, name: str) -> Source:
    command = f"narwhal dev watch --run {shlex.quote(str(root))}"
    ask = ("fleet", "ask", "--target", "local", "--run", str(root))
    try:
        config = lifecycle.read(root / "instance.json")
        context = watch.local_context(root, config)
        slo = (context.ttft_slo_s, context.tpot_slo_s)
        return Source(
            name,
            str(root),
            context.router,
            _tokens(root),
            context.model,
            context.slots,
            slo,
            command,
            ask=ask,
        )
    except Exception as error:
        detail = str(error) or type(error).__name__
        return Source(name, str(root), "", (), command=command, problem=detail)


def local_sources(roots: Iterable[Path] | None = None) -> list[Source]:
    """Running local fleet sources discovered from workstation run records."""
    found = lifecycle._started_elsewhere(Path("/"), record=False) if roots is None else list(roots)
    return [_local(root, name) for root, name in _names(found).items()]


def _saved(name: str, saved: SavedFleet) -> Source:
    if saved.target == "local" and not saved.host:
        made = _local(Path(saved.run), name)
        return replace(made, problem="the fleet is stopped", trouble="stopped")
    if saved.host:
        command = f"ssh {shlex.quote(saved.host)} narwhal dev watch --run {shlex.quote(saved.run)}"
        return Source(name, saved.location, "", (), command=command, target=saved.host, saved=saved)
    return Source(
        name,
        saved.location,
        "",
        (),
        command=f"narwhal fleet watch --fleet {name}",
        target=saved.target,
        ask=("fleet", "ask", "--fleet", name),
        saved=saved,
    )


def every_source(
    local: Callable[[], list[Source]] = local_sources,
    load: Callable[[], dict[str, SavedFleet]] = names.load,
) -> list[Source]:
    """Combined list of running local fleets and saved named fleets."""
    sources = {source.location: source for source in local()}
    try:
        known = load()
    except (OSError, ValueError) as error:
        raise Incomplete(list(sources.values()), str(error)) from None
    named: set[str] = set()
    for name, saved in known.items():
        if saved.location in named:
            continue
        named.add(saved.location)
        running = sources.get(saved.location)
        sources[saved.location] = replace(running, name=name) if running else _saved(name, saved)
    return list(sources.values())


def _step(times: list[float]) -> float:
    if len(times) < SETTLED_SAMPLES:
        return INTERVAL_S
    return round(statistics.median(b - a for a, b in itertools.pairwise(times)), 2)


def _slim(sample: watch.Sample) -> watch.Sample:
    kept: dict[str, Any] = {
        k: sample.state[k] for k in ("journal_run", "started_at") if k in sample.state
    }
    return replace(sample, state=kept)


class Tracker:
    """Per-fleet poller maintaining rolling metric samples and status snapshots."""

    def __init__(
        self,
        source: Source,
        *,
        connect: Callable[[Source], Line] = connect,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.source = source
        self._connect, self._clock = connect, clock
        self._line: Line | None = None
        self._lock = threading.Lock()
        self._window: deque[watch.Sample] = deque()
        self._frames: deque[dict[str, float | None]] = deque(maxlen=watch.TREND_FRAMES)
        self._marks: deque[dict[str, str]] = deque(maxlen=watch.TREND_FRAMES)
        self._switched: deque[float] = deque(maxlen=watch.RECENT_SWITCHES)
        self._counted: int | None = None
        self._shown: dict[str, Any] | None = None
        self._answered: float | None = None
        self._times: deque[float] = deque(maxlen=watch.TREND_FRAMES)
        self._about: Mapping[str, Any] = {}
        self._problem = (source.trouble, source.problem) if source.problem else ("", "")

    @property
    def paced(self) -> bool:
        """Whether the underlying connection paces its own polling interval."""
        return self._line is not None and self._line.paced

    def _redactor(self) -> Redactor:
        return Redactor((*self.source.tokens, *self._about.get("secrets", ())))

    def poll(self) -> bool:
        """Fetch one router sample, update the rolling window, and return success."""
        at: float | None = None
        try:
            if self._line is None:
                self._line = self._connect(self.source)
            state, metrics = self._line.fetch()
            self._about = self._line.about
            at = self._clock()
            self._record(watch.parse(at, state, metrics, self.source.address))
            return True
        except Exception as error:
            label, detail = _trouble(error)
            with self._lock:
                self._problem = label, self._redactor().text(detail)
                self._times.append(self._clock() if at is None else at)
                self._frames.append({})
                self._marks.append({})
            return False

    def close(self) -> None:
        """Close the active fleet connection if open."""
        if self._line is not None:
            self._line.close()

    def view(self, name: str, engine: str) -> list[views.Row]:
        """Styled text rows for the `explain`, `logs`, or `journal` tab."""
        secrets = self._redactor()
        try:
            if name in views.FILES and self.source.saved is not None:
                return [[(views.elsewhere(name, self.source.name, self.source.saved), "muted")]]
            if name in views.FILES:
                rows = views.FILES[name](Path(self.source.location), engine)
            else:
                with self._lock:
                    latest = self._window[-1].state if self._window else None
                if latest is None:
                    return [[("the fleet has not answered yet", "muted")]]
                rows = views.explain(latest, self.source.target)
        except Exception as error:
            rows = [[(str(error) or type(error).__name__, "bad")]]
        return [[(secrets.text(text), token) for text, token in row] for row in rows]

    def _record(self, sample: watch.Sample) -> None:
        fresh = bool(self._window) and watch.restarted(self._window[-1], sample)
        window = deque([] if fresh else self._window)
        if window:
            window[-1] = _slim(window[-1])
        window.append(sample)
        while len(window) > 2 and sample.at - window[0].at > watch.WINDOW_S:
            window.popleft()
        shown = _finite(watch.view(watch._baseline(window, sample, watch.WINDOW_S), sample))
        total = shown["role_switches"]
        frame = {key: shown[key]["p95"] for key in LATENCIES} | {key: shown[key] for key in RATES}
        marks = {
            e["iid"]: ROLE_MARKS.get(e["role"] or "", "-") + STATE_MARKS.get(e["state"], "-")
            for e in shown["engines"]
        }
        with self._lock:
            if fresh:
                self._switched.clear()
                self._counted = None
            if self._counted is not None and total > self._counted:
                seen = min(total - self._counted, watch.RECENT_SWITCHES)
                self._switched.extend([sample.at] * seen)
            self._window, self._counted, self._shown = window, total, shown
            self._answered, self._problem = sample.at, ("", "")
            self._times.append(sample.at)
            self._frames.append(frame)
            self._marks.append(marks)

    def snapshot(self) -> dict[str, Any]:
        """Serializable fleet status, engine history, and latency series for the UI."""
        with self._lock:
            shown, frames, now = self._shown, list(self._frames), self._clock()
            source, marks = self.source, list(self._marks)
            (trouble, error), answered = self._problem, self._answered
            switched, times, about = list(self._switched), list(self._times), self._about
        base = {
            "name": source.name,
            "location": source.location,
            "address": about.get("address") or source.address,
            "model": about.get("model") or source.model,
            "slots": about.get("slots") or source.slots,
            "target": source.target,
            "asks": bool(source.ask),
            "step_s": _step(times),
            "command": source.command,
            "reachable": shown is not None and not trouble,
            "waiting": shown is None and not trouble,
            "trouble": trouble,
            "error": error,
            "silent_s": None if answered is None else round(now - answered, 1),
        }
        if shown is None:
            return {**base, "engines": [], "figures": None}
        slo = shown.get("slo") or {}
        recent = shown["recent_switches"]
        known = [round(now - at) for at in switched[-len(recent) :]] if recent else []
        ages: list[int | None] = [None] * (len(recent) - len(known)) + list(known)
        return {
            **base,
            "engines": [self._engine(engine, marks) for engine in shown["engines"]],
            "figures": {
                **{
                    key: {**shown[key], "series": [f.get(key) for f in frames]} for key in LATENCIES
                },
                **{
                    key: {"value": shown[key], "series": [f.get(key) for f in frames]}
                    for key in RATES
                },
            },
            "slo": {
                "ttft_s": slo.get("ttft_s") or source.slo[0],
                "tpot_s": slo.get("tpot_s") or source.slo[1],
            },
            "served": shown["served"],
            "failed": shown["failed"],
            "unserved": shown["unserved"],
            "attainment": shown["slo_attainment"],
            "switches": shown["role_switches"],
            "lease": shown["ha"] and {key: shown["ha"][key] for key in ("role", "epoch")},
            "recent": [
                {"engine": flip["iid"], "to": flip["to"], "age_s": age}
                for flip, age in zip(recent, ages, strict=True)
            ][::-1],
            "controller": watch.decision_text(shown["controller"]),
            "window_s": shown["window_s"],
        }

    @staticmethod
    def _engine(engine: dict[str, Any], marks: list[dict[str, str]]) -> dict[str, Any]:
        seen = [frame.get(engine["iid"], "  ") for frame in marks]
        return {
            "id": str(engine["iid"]),
            "role": engine["role"] or "-",
            "requests": engine["requests"] or 0,
            "state": engine["state"],
            "roles": "".join(mark[0] for mark in seen),
            "states": "".join(mark[1] for mark in seen),
        }


def _end_children() -> None:
    with contextlib.suppress(OSError, ValueError):
        found = subprocess.run(
            ["pgrep", "-x", "-P", str(os.getpid()), "ssh"],
            capture_output=True,
            text=True,
            check=False,
        )
        for pid in found.stdout.split():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(pid), signal.SIGTERM)


class Board:
    """Background supervisor discovering fleets and running one `Tracker` per fleet."""

    def __init__(
        self,
        discover: Callable[[], list[Source]] = every_source,
        *,
        connect: Callable[[Source], Line] = connect,
        interval_s: float = INTERVAL_S,
        discover_s: float = DISCOVER_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._discover, self._connect, self._clock = discover, connect, clock
        self._interval_s, self._discover_s = interval_s, discover_s
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._trackers: dict[str, tuple[Tracker, threading.Event]] = {}
        self._threads: list[threading.Thread] = []
        self._problem = ""
        self.found = threading.Event()

    def start(self) -> None:
        """Start the background fleet discovery thread."""
        threading.Thread(target=self._find, name="app-discover", daemon=True).start()

    def stop(self) -> None:
        """Stop discovery and polling threads and terminate lingering SSH children."""
        self._stop.set()
        with self._lock:
            for _, gone in self._trackers.values():
                gone.set()
            threads = list(self._threads)
        deadline = time.monotonic() + CLOSE_S
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        if any(thread.is_alive() for thread in threads):
            _end_children()

    def _find(self) -> None:
        while not self._stop.is_set():
            self.refresh()
            self._stop.wait(self._discover_s)

    def refresh(self) -> None:
        """Reconcile active fleet trackers against newly discovered fleet sources."""
        problem = ""
        try:
            listed = self._discover()
        except Incomplete as error:
            listed, problem = error.sources, str(error)
        except Exception as error:
            self._problem = str(error) or type(error).__name__
            return
        sources = {source.location: source for source in listed}
        self._problem = problem
        with self._lock:
            for location in [k for k in self._trackers if k not in sources]:
                self._trackers.pop(location)[1].set()
            for location, source in sources.items():
                held = self._trackers.get(location)
                if held is not None and held[0].source == source:
                    continue
                if held is not None:
                    held[1].set()
                self._trackers[location] = self._track(source)
        self.found.set()

    def _track(self, source: Source) -> tuple[Tracker, threading.Event]:
        tracker = Tracker(source, connect=self._connect, clock=self._clock)
        gone = threading.Event()
        if not source.problem:
            thread = threading.Thread(
                target=self._follow, args=(tracker, gone), name="app-poll", daemon=True
            )
            self._threads = [*(one for one in self._threads if one.is_alive()), thread]
            thread.start()
        return tracker, gone

    def _follow(self, tracker: Tracker, gone: threading.Event) -> None:
        with contextlib.closing(tracker):
            due = time.monotonic()
            while not gone.is_set():
                if tracker.poll() and tracker.paced:
                    continue
                due = max(due + self._interval_s, time.monotonic())
                gone.wait(due - time.monotonic())

    def tracker(self, location: str) -> Tracker | None:
        """Active `Tracker` for `location`, or None when untracked."""
        with self._lock:
            held = self._trackers.get(location)
        return held[0] if held is not None else None

    def snapshot(self) -> dict[str, Any]:
        """State message listing all tracked fleet snapshots in natural name order."""
        with self._lock:
            trackers = [tracker for tracker, _ in self._trackers.values()]
        fleets = sorted(
            (tracker.snapshot() for tracker in trackers),
            key=lambda fleet: (watch._engine_order(fleet["name"]), fleet["location"]),
        )
        return {
            "type": "state",
            "searched": self.found.is_set(),
            "error": self._problem,
            "fleets": fleets,
        }
