"""Fleet discovery, polling trackers, and snapshot builders for the terminal app."""

from __future__ import annotations

import contextlib
import itertools
import json
import math
import os
import shlex
import signal
import statistics
import subprocess
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Iterable, Mapping, Sequence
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
    "removed": "X",
}
ROLE_MARKS = {"prefill": "P", "decode": "D", "standby": "S"}
RATES = ("requests_per_second", "output_tokens_per_second")
LATENCIES = ("ttft_s", "tpot_s")
CLOSE_S = 2.0
SETTLED_SAMPLES = 4
MAX_EVENTS = 512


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
    reach: tuple[str, ...] = ()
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
        """Send an authenticated GET request, rotating past rejected fallback tokens."""
        if not self._tokens:
            raise Trouble("no token", "the fleet has no router token")
        while True:
            found = self._client.get(self._url + path, headers=headers(self._tokens[0]))
            if found.status_code != 401 or len(self._tokens) == 1:
                break
            del self._tokens[0]
        return links.checked(found)

    def fetch(self) -> Answer:
        """Fetch router state and Prometheus metrics text from the active router."""
        return self._get("/narwhal/state").json(), self._get("/metrics").text

    def close(self) -> None:
        """Close the underlying HTTP client."""
        self._client.close()


def connect(source: Source) -> Line:
    """Open a polling connection for a local or saved fleet source."""
    return RouterLine(source) if source.saved is None else links.line(source.saved)


def _trouble(error: Exception) -> tuple[str, str]:
    """Classify a connection or parsing error into a `(trouble_label, detail)` pair."""
    if isinstance(error, Trouble):
        return error.label, str(error)
    if isinstance(error, httpx.HTTPError | OSError):
        return "unreachable", str(error) or type(error).__name__
    return "unreadable", f"the router state is not usable: {error or type(error).__name__}"


def _finite(value: Any) -> Any:
    """Replace non-finite float values in nested dicts and lists with None."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {key: _finite(one) for key, one in value.items()}
    if isinstance(value, list):
        return [_finite(one) for one in value]
    return value


def _tokens(root: Path) -> tuple[str, ...]:
    """Collect valid router control tokens from `root/router-token` and `os.environ`."""
    found = []
    path = root / "router-token"
    if path.is_file():
        found.append(path.read_text(encoding="utf-8").strip())
    found.append(os.environ.get(ROUTER_TOKEN_ENV, "").strip())
    return tuple(dict.fromkeys(t for t in found if t and token_problem(t) is None))


def _names(roots: Iterable[Path]) -> dict[Path, str]:
    """Assign a unique short display name to each local run directory."""
    names = {root: [root.name, f"{root.parent.parent.name}/{root.name}"] for root in roots}
    counted = Counter(name for both in names.values() for name in both)
    return {
        root: next((name for name in both if counted[name] == 1), str(root))
        for root, both in names.items()
    }


def source_for_local_run(root: Path, name: str | None = None) -> Source:
    """Construct a `Source` for an explicit local run directory."""
    resolved = root.expanduser().resolve()
    return _local(resolved, name or resolved.name)


def source_for_fleet_args(args: Any) -> Source:
    """Construct a `Source` matching parsed `narwhal fleet` target arguments."""
    from ..fleet import remote as remote_mod

    raw_target = getattr(args, "target", None)
    run_arg = getattr(args, "run", None)
    fleet_arg = getattr(args, "fleet", None)
    namespace_arg = getattr(args, "namespace", None)
    routers_arg = list(getattr(args, "router", None) or ())

    if routers_arg:
        first_url = str(routers_arg[0]).rstrip("/")
        tok = os.environ.get(ROUTER_TOKEN_ENV, "").strip()
        toks = (tok,) if tok and token_problem(tok) is None else ()
        reach_flags = tuple(part for r in routers_arg for part in ("--router", str(r)))
        return Source(
            first_url.split("://", 1)[-1],
            first_url,
            first_url,
            toks,
            command=f"narwhal fleet watch {' '.join(shlex.quote(p) for p in reach_flags)}",
            target="ssh",
            reach=("--target", "ssh", *reach_flags),
        )
    target = str(raw_target or "local")
    if target == "local" and (remote_loc := remote_mod.parse_remote_local(run_arg)):
        host_name, remote_dir = remote_loc
        location = f"{host_name}:{remote_dir}"
        saved = SavedFleet(target="local", host=host_name, run=remote_dir)
        command = f"ssh {shlex.quote(host_name)} narwhal dev watch --run {shlex.quote(remote_dir)}"
        return Source(
            host_name.split("@")[-1],
            location,
            "",
            (),
            command=command,
            target=host_name,
            saved=saved,
        )
    if target == "local":
        root = Path(run_arg or "runs/dev").expanduser().resolve()
        return _local(root, root.name)
    if target == "kubernetes":
        fleet_str = str(Path(fleet_arg).resolve()) if fleet_arg is not None else ""
        ns = str(namespace_arg or "narwhal")
        location = fleet_str or f"kubernetes:{ns}"
        saved = SavedFleet(
            target="kubernetes",
            fleet=fleet_str,
            namespace=ns,
            directory=str(Path(fleet_arg).resolve().parent) if fleet_arg is not None else "",
        )
        reach = (
            ("--target", "kubernetes", "--fleet", fleet_str)
            if fleet_str
            else ("--target", "kubernetes", "--namespace", ns)
        )
        return Source(
            ns,
            location,
            "",
            (),
            command=f"narwhal fleet watch --target kubernetes --namespace {shlex.quote(ns)}",
            target="kubernetes",
            reach=reach,
            saved=saved,
        )
    fleet_path = Path(fleet_arg or "narwhal-fleet.yaml").expanduser().resolve()
    saved_ssh = SavedFleet(
        target="ssh",
        fleet=str(fleet_path),
        directory=str(fleet_path.parent),
    )
    return Source(
        fleet_path.parent.name or "ssh",
        str(fleet_path),
        "",
        (),
        command=f"narwhal fleet watch --fleet {shlex.quote(str(fleet_path))}",
        target="ssh",
        reach=("--target", "ssh", "--fleet", str(fleet_path)),
        saved=saved_ssh,
    )


def _local(root: Path, name: str) -> Source:
    """Build a `Source` from the instance and template metadata in local run `root`."""
    command = f"narwhal dev watch --run {shlex.quote(str(root))}"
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
            reach=("--target", "local", "--run", str(root)),
        )
    except Exception as error:
        detail = str(error) or type(error).__name__
        return Source(name, str(root), "", (), command=command, problem=detail)


def local_sources(roots: Iterable[Path] | None = None) -> list[Source]:
    """Running local fleet sources discovered from workstation run records."""
    found = lifecycle._started_elsewhere(Path("/"), record=False) if roots is None else list(roots)
    return [_local(root, name) for root, name in _names(found).items()]


def _saved(name: str, saved: SavedFleet) -> Source:
    """Build a `Source` for a saved named fleet that is not running locally."""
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
        reach=("--fleet", name),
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
    """Estimate the median polling interval in seconds from recent sample timestamps."""
    if len(times) < SETTLED_SAMPLES:
        return INTERVAL_S
    return round(statistics.median(b - a for a, b in itertools.pairwise(times)), 2)


def _slim(sample: watch.Sample) -> watch.Sample:
    """Strip large state fields from an older rolling-window sample to bound memory."""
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
        window_s: float = watch.WINDOW_S,
    ) -> None:
        self.source = source
        self._connect, self._clock = connect, clock
        self._window_s = float(window_s)
        self._line: Line | None = None
        self._poll_lock = threading.Lock()
        self._lock = threading.Lock()
        self._closed = False
        self._window: deque[watch.Sample] = deque()
        self._frames: deque[dict[str, float | None]] = deque(maxlen=watch.TREND_FRAMES)
        self._marks: deque[dict[str, str]] = deque(maxlen=watch.TREND_FRAMES)
        self._switched: deque[float] = deque(maxlen=watch.RECENT_SWITCHES)
        self._counted: int | None = None
        self._shown: dict[str, Any] | None = None
        self._answered: float | None = None
        self._times: deque[float] = deque(maxlen=watch.TREND_FRAMES)
        self._events: deque[tuple[float, str, str, str]] = deque(maxlen=MAX_EVENTS)
        self._prev_states: dict[str, str] = {}
        self._prev_lease: tuple[str | None, int | None] | None = None
        self._configured_cache: tuple[int, tuple[str, ...]] = (-1, ())
        self._about: Mapping[str, Any] = {}
        self._problem = (source.trouble, source.problem) if source.problem else ("", "")

    @property
    def paced(self) -> bool:
        """Whether the underlying connection paces its own polling interval."""
        return self._line is not None and self._line.paced

    @property
    def tokens(self) -> tuple[str, ...]:
        """Known router control tokens from local discovery and active fleet links."""
        with self._lock:
            extra = tuple(str(one) for one in self._about.get("secrets", ()) if one)
        return tuple(dict.fromkeys((*self.source.tokens, *extra)))

    def secrets(self) -> tuple[str, ...]:
        """Known router and connection secrets for this fleet."""
        return self.tokens

    def _redactor(self) -> Redactor:
        """Build a `Redactor` seeded with the fleet's router and connection secrets."""
        return Redactor(self.tokens)

    def poll(self) -> bool:
        """Fetch one router sample, update the rolling window, and return success."""
        with self._poll_lock:
            if self._closed:
                return False
            at: float | None = None
            try:
                if self._line is None:
                    self._line = self._connect(self.source)
                state, metrics = self._line.fetch()
                with self._lock:
                    self._about = self._line.about
                at = self._clock()
                self._record(watch.parse(at, state, metrics, self.source.address))
                return True
            except Exception as error:
                label, detail = _trouble(error)
                redacted = self._redactor().text(detail)
                with self._lock:
                    self._problem = label, redacted
                    self._times.append(self._clock() if at is None else at)
                    self._frames.append({})
                    self._marks.append({})
                return False

    def close(self) -> None:
        """Close the active fleet connection if open."""
        with self._poll_lock:
            self._closed = True
            if self._line is not None:
                self._line.close()
                self._line = None

    def _configured_engines(self) -> tuple[str, ...]:
        """Configured engine IDs from a local run's `fleet.json`, cached by file mtime."""
        if self.source.saved is not None or not self.source.location:
            return ()
        root = Path(self.source.location)
        candidates = [root / "fleet.json"]
        life_path = root / "lifecycle.json"
        if life_path.is_file():
            with contextlib.suppress(OSError, ValueError, TypeError):
                life = json.loads(life_path.read_text(encoding="utf-8"))
                if isinstance(life, Mapping) and life.get("run"):
                    candidates.insert(0, Path(str(life["run"])) / "fleet.json")
        fleet_file = next((p for p in candidates if p.is_file()), None)
        if fleet_file is None:
            return ()
        try:
            mtime_ns = fleet_file.stat().st_mtime_ns
            if mtime_ns == self._configured_cache[0]:
                return self._configured_cache[1]
            parsed = json.loads(fleet_file.read_text(encoding="utf-8"))
            raw_engines = parsed.get("engines") if isinstance(parsed, Mapping) else ()
            found = tuple(
                str(item["iid"])
                for item in (raw_engines or ())
                if isinstance(item, Mapping) and item.get("iid")
            )
            self._configured_cache = (mtime_ns, found)
            return found
        except (OSError, ValueError, TypeError):
            return ()

    def has(self, engine: str) -> bool:
        """Whether `engine` belongs to the latest router membership or local `fleet.json`."""
        with self._lock:
            known = {str(e["iid"]) for e in (self._shown or {}).get("engines", ())}
        return engine in known or engine in self._configured_engines()

    def view(self, name: str, engine: str) -> list[views.Row]:
        """Styled text rows for the `explain`, `details`, `logs`, or `journal` tab."""
        secrets = self._redactor()
        try:
            if name in views.FILES and self.source.saved is not None:
                return [[(views.elsewhere(name, self.source.name, self.source.saved), "muted")]]
            if name in views.FILES:
                rows = views.FILES[name](Path(self.source.location), engine)
            else:
                with self._lock:
                    latest = self._window[-1].state if self._window else None
                    about = self._about
                if latest is None:
                    return [[("the fleet has not answered yet", "muted")]]
                if name == "details":
                    addr = str(about.get("address") or self.source.address)
                    rows = views.details(latest, self.source.target, addr, engine)
                else:
                    rows = views.explain(latest, self.source.target)
        except Exception as error:
            rows = [[(str(error) or type(error).__name__, "bad")]]
        return [[(secrets.text(text), token) for text, token in row] for row in rows]

    def set_window(self, window_s: float) -> None:
        """Update the rolling metric window in seconds and recompute the active view."""
        with self._lock:
            self._window_s = float(window_s)
            if self._window:
                latest = self._window[-1]
                self._shown = _finite(
                    watch.view(watch._baseline(self._window, latest, self._window_s), latest)
                )

    def _record(self, sample: watch.Sample) -> None:
        """Append `sample` to the rolling window and update frames, marks, and events."""
        with self._lock:
            active_window_s = self._window_s
        fresh = bool(self._window) and watch.restarted(self._window[-1], sample)
        window = deque([] if fresh else self._window)
        if window:
            window[-1] = _slim(window[-1])
        window.append(sample)
        while len(window) > 2 and sample.at - window[0].at > active_window_s:
            window.popleft()
        shown = _finite(watch.view(watch._baseline(window, sample, active_window_s), sample))
        total = shown["role_switches"]
        marks = {
            e["iid"]: ROLE_MARKS.get(e["role"] or "", "-") + STATE_MARKS.get(e["state"], "-")
            for e in shown["engines"]
        }
        with self._lock:
            if fresh:
                self._switched.clear()
                self._counted = None
                self._prev_states.clear()
                self._prev_lease = None
            switched_now = self._counted is not None and total > self._counted
            if switched_now and self._counted is not None:
                seen = min(total - self._counted, watch.RECENT_SWITCHES)
                self._switched.extend([sample.at] * seen)
                recent_flips = list(shown.get("recent_switches") or ())
                for flip in recent_flips[-seen:]:
                    before = flip.get("from")
                    detail = f"{before} to {flip['to']}" if before else f"switched to {flip['to']}"
                    self._events.append((sample.at, "role_switch", str(flip["iid"]), detail))
            ha = shown.get("ha")
            if isinstance(ha, Mapping):
                cur_lease = (
                    str(ha["role"]) if ha.get("role") is not None else None,
                    int(ha["epoch"]) if isinstance(ha.get("epoch"), int) else None,
                )
                if self._prev_lease is not None and cur_lease != self._prev_lease:
                    holder = str(ha.get("holder") or cur_lease[0] or "router")
                    epoch_note = f"epoch {cur_lease[1]}" if cur_lease[1] is not None else "takeover"
                    self._events.append((sample.at, "takeover", holder, f"lease {epoch_note}"))
                self._prev_lease = cur_lease
            for eng in shown["engines"]:
                iid, st = str(eng["iid"]), str(eng["state"])
                prev = self._prev_states.get(iid)
                if prev is not None and st != prev:
                    if st in ("ejected", "quarantined"):
                        self._events.append((sample.at, "ejection", iid, f"{st} from placement"))
                    elif st in ("draining", "cordoned"):
                        note = "cordoned to standby" if st == "cordoned" else "draining requests"
                        self._events.append((sample.at, "drain", iid, note))
                elif prev is None and st in ("ejected", "quarantined", "draining", "cordoned"):
                    kind = "ejection" if st in ("ejected", "quarantined") else "drain"
                    note = "cordoned to standby" if st == "cordoned" else st
                    self._events.append((sample.at, kind, iid, note))
            self._prev_states = {str(e["iid"]): str(e["state"]) for e in shown["engines"]}
            while self._events and sample.at - self._events[0][0] > watch.MAX_WINDOW_S:
                self._events.popleft()
            frame: dict[str, float | None] = (
                {key: shown[key]["p95"] for key in LATENCIES}
                | {f"{key}_p50": shown[key]["p50"] for key in LATENCIES}
                | {key: shown[key] for key in RATES}
                | {"switched": 1.0 if switched_now else None}
            )
            self._window, self._counted, self._shown = window, total, shown
            self._answered, self._problem = sample.at, ("", "")
            self._times.append(sample.at)
            self._frames.append(frame)
            self._marks.append(marks)

    def snapshot(self) -> dict[str, Any]:
        """Serializable fleet status, engine history, events, and latency series for the UI."""
        with self._lock:
            shown, frames, now = self._shown, list(self._frames), self._clock()
            source, marks = self.source, list(self._marks)
            (trouble, error), answered = self._problem, self._answered
            switched, times, about = list(self._switched), list(self._times), self._about
            raw_events = list(self._events)
        address = str(about.get("address") or source.address)
        base = {
            "name": source.name,
            "location": source.location,
            "address": address,
            "model": about.get("model") or source.model,
            "slots": about.get("slots") or source.slots,
            "target": source.target,
            "reach": bool(source.reach),
            "step_s": _step(times),
            "command": source.command,
            "reachable": shown is not None and not trouble,
            "waiting": shown is None and not trouble,
            "trouble": trouble,
            "error": error,
            "silent_s": None if answered is None else round(now - answered, 1),
        }
        events = [
            {
                "fleet": source.name,
                "kind": kind,
                "engine": target,
                "detail": detail,
                "age_s": max(0, round(now - at)),
            }
            for at, kind, target, detail in reversed(raw_events)
            if now - at <= watch.MAX_WINDOW_S
        ]
        if shown is None:
            return {**base, "engines": [], "routers": [], "events": events, "figures": None}
        slo = shown.get("slo") or {}
        recent = shown["recent_switches"]
        known = [round(now - at) for at in switched[-len(recent) :]] if recent else []
        ages: list[int | None] = [None] * (len(recent) - len(known)) + list(known)
        engine_list = [self._engine(engine, marks) for engine in shown["engines"]]
        present_ids = {item["id"] for item in engine_list}
        engine_list.extend(
            self._engine(
                {"iid": conf_id, "role": "-", "requests": 0, "state": "removed"},
                marks,
            )
            for conf_id in self._configured_engines()
            if conf_id not in present_ids
        )
        ha = shown.get("ha")
        primary_role = str(ha["role"]) if isinstance(ha, Mapping) and ha.get("role") else "primary"
        routers = [
            {
                "id": "router",
                "role": primary_role,
                "address": address,
                "state": trouble if trouble else "ready",
                "epoch": ha.get("epoch") if isinstance(ha, Mapping) else None,
            }
        ]
        if isinstance(ha, Mapping) and ha:
            routers.append(
                {
                    "id": "standby-router",
                    "role": "standby",
                    "address": "standby",
                    "state": "shadowing",
                    "epoch": ha.get("epoch"),
                }
            )
        return {
            **base,
            "engines": engine_list,
            "routers": routers,
            "events": events,
            "switch_frames": [idx for idx, f in enumerate(frames) if f.get("switched")],
            "figures": {
                **{
                    key: {
                        **shown[key],
                        "series": [f.get(key) for f in frames],
                        "p50_series": [f.get(f"{key}_p50") for f in frames],
                    }
                    for key in LATENCIES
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
        """Format one engine's role, request count, state, and compact history strip."""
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
    """Send `SIGTERM` to any direct `ssh` child processes spawned by this host."""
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
        window_s: float = watch.WINDOW_S,
        extra_sources: Sequence[Source] = (),
    ) -> None:
        self._discover, self._connect, self._clock = discover, connect, clock
        self._interval_s, self._discover_s = interval_s, discover_s
        self._window_s = float(window_s)
        self._extra_sources = tuple(extra_sources)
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
        """Periodically refresh discovered fleet sources until `stop` is called."""
        while not self._stop.is_set():
            self.refresh()
            self._stop.wait(self._discover_s)

    def set_window(self, window_s: float) -> None:
        """Update the rolling metric window in seconds on all active trackers."""
        with self._lock:
            self._window_s = float(window_s)
            trackers = [tracker for tracker, _ in self._trackers.values()]
        for tracker in trackers:
            tracker.set_window(window_s)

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
        for extra in self._extra_sources:
            sources.setdefault(extra.location, extra)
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
        """Create a `Tracker` and start its background polling thread when reachable."""
        tracker = Tracker(source, connect=self._connect, clock=self._clock, window_s=self._window_s)
        gone = threading.Event()
        if not source.problem:
            thread = threading.Thread(
                target=self._follow, args=(tracker, gone), name="app-poll", daemon=True
            )
            self._threads = [*(one for one in self._threads if one.is_alive()), thread]
            thread.start()
        return tracker, gone

    def _follow(self, tracker: Tracker, gone: threading.Event) -> None:
        """Poll `tracker` on schedule until `gone` is signaled, then close its line."""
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
