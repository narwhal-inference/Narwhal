from __future__ import annotations

import os
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from ..dev import lifecycle, watch
from ..redaction import Redactor
from ..runtime.control_token import ROUTER_TOKEN_ENV, token_problem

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
SERIES = ("requests_per_second", "output_tokens_per_second")
FETCH_ERRORS = (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, AttributeError)


@dataclass(frozen=True)
class Source:
    name: str
    location: str
    address: str
    tokens: tuple[str, ...]
    model: str | None = None
    slots: int | None = None
    slo: tuple[float | None, float | None] = (None, None)


def _fetch(source: Source) -> tuple[dict[str, Any], str]:
    for at, token in enumerate(source.tokens, 1):
        try:
            return watch.http_fetch(source.address, token)
        except httpx.HTTPStatusError as error:
            if error.response.status_code != 401 or at == len(source.tokens):
                raise
    raise ValueError("the fleet has no router token")


def _tokens(root: Path) -> tuple[str, ...]:
    found = []
    path = root / "router-token"
    if path.is_file():
        found.append(path.read_text(encoding="utf-8").strip())
    found.append(os.environ.get(ROUTER_TOKEN_ENV, "").strip())
    return tuple(dict.fromkeys(t for t in found if t and token_problem(t) is None))


def _names(roots: Iterable[Path]) -> dict[Path, str]:
    listed = list(roots)
    counted = Counter(root.name for root in listed)
    return {
        root: root.name if counted[root.name] == 1 else f"{root.parent.parent.name}/{root.name}"
        for root in listed
    }


def local_sources(roots: Iterable[Path] | None = None) -> list[Source]:
    found = lifecycle._started_elsewhere(Path("/"), record=False) if roots is None else list(roots)
    sources = []
    for root, name in _names(found).items():
        try:
            config = lifecycle.instance(root)
            context = watch.local_context(root, config)
            tokens = _tokens(root)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        sources.append(
            Source(
                name,
                str(root),
                context.router,
                tokens,
                context.model,
                context.slots,
                (context.ttft_slo_s, context.tpot_slo_s),
            )
        )
    return sources


class Tracker:
    def __init__(
        self,
        source: Source,
        *,
        fetch: Callable[[Source], tuple[dict[str, Any], str]] = _fetch,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.source = source
        self._fetch, self._clock = fetch, clock
        self._lock = threading.Lock()
        self._window: deque[watch.Sample] = deque()
        self._frames: deque[dict[str, Any] | None] = deque(maxlen=watch.TREND_FRAMES)
        self._marks: deque[dict[str, str]] = deque(maxlen=watch.TREND_FRAMES)
        self._switched: deque[float] = deque(maxlen=watch.RECENT_SWITCHES)
        self._counted: int | None = None
        self._shown: dict[str, Any] | None = None
        self._answered: float | None = None
        self._error = ""

    def poll(self) -> None:
        at = self._clock()
        try:
            state, metrics = self._fetch(self.source)
            sample = watch.parse(at, state, metrics, self.source.address)
            with self._lock:
                self._record(sample)
        except FETCH_ERRORS as error:
            with self._lock:
                self._error = Redactor().text(str(error) or type(error).__name__)
                self._frames.append(None)
                self._marks.append({})

    def _record(self, sample: watch.Sample) -> None:
        if self._window and watch.restarted(self._window[-1], sample):
            self._window.clear()
            self._switched.clear()
            self._counted = None
        self._window.append(sample)
        while len(self._window) > 2 and sample.at - self._window[0].at > watch.WINDOW_S:
            self._window.popleft()
        shown = watch.view(watch._baseline(self._window, sample, watch.WINDOW_S), sample)
        total = shown["role_switches"]
        if self._counted is not None and total > self._counted:
            self._switched.extend([sample.at] * min(total - self._counted, watch.RECENT_SWITCHES))
        self._counted = total
        self._shown, self._answered, self._error = shown, sample.at, ""
        self._frames.append(shown)
        self._marks.append(
            {
                e["iid"]: ROLE_MARKS.get(e["role"] or "", "-") + STATE_MARKS.get(e["state"], "-")
                for e in shown["engines"]
            }
        )

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            shown, frames, now = self._shown, list(self._frames), self._clock()
            source, error, marks = self.source, self._error, list(self._marks)
            answered, switched = self._answered, list(self._switched)
        base = {
            "name": source.name,
            "location": source.location,
            "address": source.address,
            "model": source.model,
            "slots": source.slots,
            "reachable": shown is not None and not error,
            "waiting": shown is None and not error,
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
            "engines": [self._engine(engine, shown, marks) for engine in shown["engines"]],
            "figures": {
                **{
                    key: {**shown[key], "series": [f and f[key]["p95"] for f in frames]}
                    for key in ("ttft_s", "tpot_s")
                },
                **{
                    key: {"value": shown[key], "series": [f and f[key] for f in frames]}
                    for key in SERIES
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
            "recent": [
                {"engine": flip["iid"], "to": flip["to"], "age_s": age}
                for flip, age in zip(recent, ages, strict=True)
            ][::-1],
            "controller": watch.decision_text(shown["controller"]),
            "window_s": shown["window_s"],
        }

    @staticmethod
    def _engine(
        engine: dict[str, Any], shown: dict[str, Any], marks: list[dict[str, str]]
    ) -> dict[str, Any]:
        seen = [frame.get(engine["iid"], "  ") for frame in marks]
        detail = shown["engine_detail"].get(engine["iid"]) or {}
        return {
            "id": engine["iid"],
            "role": engine["role"] or "-",
            "requests": engine["requests"],
            "state": engine["state"],
            "load": detail.get("load"),
            "cached": detail.get("cached_entries"),
            "roles": "".join(mark[0] for mark in seen),
            "states": "".join(mark[1] for mark in seen),
        }


class Board:
    def __init__(
        self,
        discover: Callable[[], list[Source]] = local_sources,
        *,
        fetch: Callable[[Source], tuple[dict[str, Any], str]] = _fetch,
        interval_s: float = INTERVAL_S,
        discover_s: float = DISCOVER_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._discover, self._fetch, self._clock = discover, fetch, clock
        self._interval_s, self._discover_s = interval_s, discover_s
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._trackers: dict[str, tuple[Tracker, threading.Event]] = {}
        self.found = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._find, name="app-discover", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            for _, gone in self._trackers.values():
                gone.set()

    def _find(self) -> None:
        while not self._stop.is_set():
            self.refresh()
            self._stop.wait(self._discover_s)

    def refresh(self) -> None:
        sources = {source.location: source for source in self._discover()}
        with self._lock:
            for location in [k for k in self._trackers if k not in sources]:
                self._trackers.pop(location)[1].set()
            for location, source in sources.items():
                held = self._trackers.get(location)
                if held is not None and held[0].source == source:
                    continue
                if held is not None:
                    held[1].set()
                tracker, gone = (
                    Tracker(source, fetch=self._fetch, clock=self._clock),
                    threading.Event(),
                )
                self._trackers[location] = (tracker, gone)
                threading.Thread(
                    target=self._follow, args=(tracker, gone), name="app-poll", daemon=True
                ).start()
        self.found.set()

    def _follow(self, tracker: Tracker, gone: threading.Event) -> None:
        while not gone.is_set():
            tracker.poll()
            gone.wait(self._interval_s)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            trackers = [tracker for tracker, _ in self._trackers.values()]
        fleets = sorted(
            (tracker.snapshot() for tracker in trackers),
            key=lambda fleet: watch._engine_order(fleet["name"]),
        )
        return {"type": "state", "searched": self.found.is_set(), "fleets": fleets}
