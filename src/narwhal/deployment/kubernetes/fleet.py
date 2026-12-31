"""Request schema and bounded status-answer helpers for Kubernetes fleet operations."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ...config.loading import read_engine_spec
from ...config.serialization import engine_row
from ..spec.fleet_resource import identity as fleet_resource

FLEET_REQUEST = fleet_resource.FLEET_REQUEST
WATCH_REQUEST = fleet_resource.WATCH_REQUEST
VERBS = ("status", "drain", "readmit", "join", "remove", "restart", "reset", "cordon", "restore")
ACTIONS = ("drain", "readmit", "join", "remove", "restart", "reset", "cordon", "restore")
ROUTER_ROLES = ("router", "standby-router")
JOIN_RELEASE = "0.66.0"
ROUTER_RESTART_RELEASE = "0.66.0"
WAIT_RELEASE = "0.66.0"
WATCH_RELEASE = "0.66.0"
WARM_STANDBY_RELEASE = "0.68.0"
NONCE = re.compile(r"[0-9a-f]{32}")
ENGINE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
ENTRY_IID = re.compile(r"[A-Za-z0-9._-]+")
MAX_ENGINES = 256
REQUEST_MAX_BYTES = 16 * 1024
WATCH_MAX_BYTES = 1024
KEPT_ANSWERS = 4
RESULT_MAX_BYTES = 32 * 1024
ERROR_MAX_BYTES = 1024
REQUEST_INTERVAL_SECONDS = 5.0
RUNNING = "a fleet request is running; retry"
MAX_DEADLINE_SECONDS = 86400.0
DEFAULT_WAIT_TIMEOUT_SECONDS = 600.0
MAX_WAIT_TIMEOUT_SECONDS = 7 * MAX_DEADLINE_SECONDS
WATCH_TTL_SECONDS = 30.0
WATCH_MAX_TTL_SECONDS = 600.0
WATCH_MAX_INTERVAL_SECONDS = 3600.0
WATCH_MAX_SAMPLES = 10000
WATCH_JOB_SECONDS = 180.0
WATCH_MAX_JOB_SAMPLES = 240
WATCH_LOG_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True)
class Request:
    """Fleet operation request with nonce, verb, target engines, and execution options."""

    nonce: str
    verb: str
    engines: tuple[str, ...] = ()
    deadline_s: float | None = None
    entry: Mapping[str, Any] | None = None
    wave: bool = False
    role: str | None = None
    allow_outage: bool = False
    wait: bool = False
    timeout_s: float | None = None
    node: str | None = None
    group: str | None = None
    all_engines: bool = False

    def __post_init__(self) -> None:
        problems, canonical = _check_request(
            self.verb,
            self.engines,
            self.deadline_s,
            self.entry,
            self.wave,
            self.role,
            self.allow_outage,
            self.wait,
            self.timeout_s,
            self.node,
            self.group,
            self.all_engines,
        )
        if canonical is not None:
            object.__setattr__(self, "entry", canonical)
        if not NONCE.fullmatch(self.nonce):
            problems.insert(0, "nonce must be 32 lowercase hex digits")
        if not problems and len(self.value().encode()) > REQUEST_MAX_BYTES:
            problems.append(f"must be JSON of at most {REQUEST_MAX_BYTES} bytes")
        if problems:
            raise ValueError(f"{FLEET_REQUEST}: " + "; ".join(problems))

    def value(self) -> str:
        """Serialize this fleet request to compact canonical JSON."""
        payload: dict[str, Any] = {
            "nonce": self.nonce,
            "verb": self.verb,
            "engines": list(self.engines),
            "deadlineS": self.deadline_s,
        }
        if self.entry is not None:
            payload["entry"] = dict(self.entry)
        if self.wave:
            payload["wave"] = True
        if self.role is not None:
            payload["role"] = self.role
        if self.allow_outage:
            payload["allowOutage"] = True
        if self.wait:
            payload["wait"] = True
        if self.timeout_s is not None:
            payload["timeoutS"] = self.timeout_s
        if self.node is not None:
            payload["node"] = self.node
        if self.group is not None:
            payload["group"] = self.group
        if self.all_engines:
            payload["all"] = True
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)

    @classmethod
    def parse(cls, text: object) -> Request:
        """Parse and validate a `Request` from an annotation JSON string."""
        if not isinstance(text, str) or len(text.encode()) > REQUEST_MAX_BYTES:
            raise ValueError(f"{FLEET_REQUEST} must be JSON of at most {REQUEST_MAX_BYTES} bytes")
        try:
            found = json.loads(text)
        except ValueError:
            raise ValueError(f"{FLEET_REQUEST} is not JSON") from None
        if not isinstance(found, dict) or set(found) - {
            "nonce",
            "verb",
            "engines",
            "deadlineS",
            "entry",
            "wave",
            "role",
            "allowOutage",
            "wait",
            "timeoutS",
            "node",
            "group",
            "all",
        }:
            raise ValueError(
                f"{FLEET_REQUEST} holds only nonce, verb, engines, deadlineS, entry, wave, role, "
                "allowOutage, wait, timeoutS, node, group and all"
            )
        engines = found.get("engines", [])
        deadline = found.get("deadlineS")
        entry = found.get("entry")
        wave = found.get("wave", False)
        role = found.get("role")
        allow_outage = found.get("allowOutage", False)
        wait = found.get("wait", False)
        timeout = found.get("timeoutS")
        node = found.get("node")
        group = found.get("group")
        all_engines = found.get("all", False)
        if not isinstance(wave, bool):
            raise ValueError(f"{FLEET_REQUEST}: wave must be a boolean")
        if not isinstance(allow_outage, bool):
            raise ValueError(f"{FLEET_REQUEST}: allowOutage must be a boolean")
        if not isinstance(wait, bool):
            raise ValueError(f"{FLEET_REQUEST}: wait must be a boolean")
        if not isinstance(all_engines, bool):
            raise ValueError(f"{FLEET_REQUEST}: all must be a boolean")
        if (
            not isinstance(engines, list)
            or (
                deadline is not None
                and (isinstance(deadline, bool) or not isinstance(deadline, int | float))
            )
            or (entry is not None and not isinstance(entry, dict))
            or (role is not None and not isinstance(role, str))
            or (
                timeout is not None
                and (isinstance(timeout, bool) or not isinstance(timeout, int | float))
            )
            or (node is not None and not isinstance(node, str))
            or (group is not None and not isinstance(group, str))
        ):
            raise ValueError(
                f"{FLEET_REQUEST}: engines must be a list, deadlineS and timeoutS numbers of "
                "seconds, entry must be an engine entry object, and role, node and group must "
                "be strings"
            )
        return cls(
            str(found.get("nonce", "")) if isinstance(found.get("nonce"), str) else "",
            str(found.get("verb", "")),
            tuple(engines),
            None if deadline is None else float(deadline),
            entry,
            wave,
            role,
            allow_outage,
            wait,
            None if timeout is None else float(timeout),
            node,
            group,
            all_engines,
        )


@dataclass(frozen=True)
class WatchRequest:
    """Watch lease request with nonce, polling interval, lease TTL, and sample limit."""

    nonce: str
    interval_s: float = 1.0
    ttl_s: float = WATCH_TTL_SECONDS
    samples: int | None = None

    def __post_init__(self) -> None:
        problems: list[str] = []
        if not NONCE.fullmatch(self.nonce):
            problems.append("nonce must be 32 lowercase hex digits")
        if (
            isinstance(self.interval_s, bool)
            or not isinstance(self.interval_s, int | float)
            or not (
                math.isfinite(self.interval_s) and 0 < self.interval_s <= WATCH_MAX_INTERVAL_SECONDS
            )
        ):
            problems.append(
                f"intervalS must be positive seconds, at most {WATCH_MAX_INTERVAL_SECONDS:g}"
            )
        if (
            isinstance(self.ttl_s, bool)
            or not isinstance(self.ttl_s, int | float)
            or not (math.isfinite(self.ttl_s) and 0 <= self.ttl_s <= WATCH_MAX_TTL_SECONDS)
        ):
            problems.append(
                f"ttlS must be 0 or positive seconds, at most {WATCH_MAX_TTL_SECONDS:g}"
            )
        if self.samples is not None and (
            isinstance(self.samples, bool)
            or not isinstance(self.samples, int)
            or not (1 <= self.samples <= WATCH_MAX_SAMPLES)
        ):
            problems.append(f"samples must be an integer from 1 to {WATCH_MAX_SAMPLES}")
        if not problems and len(self.value().encode()) > WATCH_MAX_BYTES:
            problems.append(f"must be JSON of at most {WATCH_MAX_BYTES} bytes")
        if problems:
            raise ValueError(f"{WATCH_REQUEST}: " + "; ".join(problems))

    def value(self) -> str:
        """Serialize this watch request to compact canonical JSON."""
        payload: dict[str, Any] = {
            "nonce": self.nonce,
            "intervalS": float(self.interval_s),
            "ttlS": float(self.ttl_s),
        }
        if self.samples is not None:
            payload["samples"] = self.samples
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)

    @classmethod
    def parse(cls, text: object) -> WatchRequest:
        """Parse and validate a `WatchRequest` from an annotation JSON string."""
        if not isinstance(text, str) or len(text.encode()) > WATCH_MAX_BYTES:
            raise ValueError(f"{WATCH_REQUEST} must be JSON of at most {WATCH_MAX_BYTES} bytes")
        try:
            found = json.loads(text)
        except ValueError:
            raise ValueError(f"{WATCH_REQUEST} is not JSON") from None
        if not isinstance(found, dict) or set(found) - {"nonce", "intervalS", "ttlS", "samples"}:
            raise ValueError(f"{WATCH_REQUEST} holds only nonce, intervalS, ttlS and samples")
        interval = found.get("intervalS", 1.0)
        ttl = found.get("ttlS", WATCH_TTL_SECONDS)
        samples = found.get("samples")
        if (
            isinstance(interval, bool)
            or not isinstance(interval, int | float)
            or isinstance(ttl, bool)
            or not isinstance(ttl, int | float)
            or (samples is not None and (isinstance(samples, bool) or not isinstance(samples, int)))
        ):
            raise ValueError(
                f"{WATCH_REQUEST}: intervalS and ttlS must be numbers of seconds, and samples "
                "must be an integer"
            )
        return cls(
            str(found.get("nonce", "")) if isinstance(found.get("nonce"), str) else "",
            float(interval),
            float(ttl),
            samples,
        )


def check(
    verb: str,
    engines: Sequence[Any],
    deadline_s: float | None,
    entry: Mapping[str, Any] | None = None,
    wave: bool = False,
    role: str | None = None,
    allow_outage: bool = False,
    wait: bool = False,
    timeout_s: float | None = None,
    node: str | None = None,
    group: str | None = None,
    all_engines: bool = False,
) -> list[str]:
    """Validate fleet request arguments and return any error messages."""
    return _check_request(
        verb,
        engines,
        deadline_s,
        entry,
        wave,
        role,
        allow_outage,
        wait,
        timeout_s,
        node,
        group,
        all_engines,
    )[0]


def _check_request(
    verb: str,
    engines: Sequence[Any],
    deadline_s: float | None,
    entry: Mapping[str, Any] | None,
    wave: bool = False,
    role: str | None = None,
    allow_outage: bool = False,
    wait: bool = False,
    timeout_s: float | None = None,
    node: str | None = None,
    group: str | None = None,
    all_engines: bool = False,
) -> tuple[list[str], dict[str, Any] | None]:
    """Validate fleet request fields and return `(problems, canonical_entry)`."""
    problems = []
    canonical: dict[str, Any] | None = None
    if verb not in VERBS:
        problems.append(f"verb must be one of {', '.join(VERBS)}, not {verb!r}")
    if not isinstance(wave, bool):
        problems.append("wave must be a boolean")
    elif wave and verb != "drain":
        problems.append("wave goes with drain only")
    if not isinstance(allow_outage, bool):
        problems.append("allowOutage must be a boolean")
    elif allow_outage and (verb != "restart" or role is None):
        problems.append("allowOutage goes with restart and role only")
    if not isinstance(wait, bool):
        problems.append("wait must be a boolean")
    elif wait and verb not in ("drain", "remove"):
        problems.append("wait goes with drain or remove only")
    if role is not None:
        if not isinstance(role, str) or role not in ROUTER_ROLES:
            problems.append("role must be router or standby-router")
        if verb != "restart":
            problems.append("role goes with restart only")
        if engines:
            problems.append("restart with role does not take an engine")
        if deadline_s is not None:
            problems.append("deadlineS does not apply to restart with role")
    if verb == "drain":
        if wave and engines:
            problems.append("drain with wave names no engine")
        elif not wave and not engines:
            problems.append("drain names at least one engine or sets wave")
    elif verb == "readmit":
        if not engines:
            problems.append("readmit names at least one engine")
    elif verb == "join":
        if entry is not None and engines:
            problems.append("join takes either one engine ID or entry, not both")
        elif entry is None and len(engines) != 1:
            problems.append("join names one engine or sets entry")
    elif verb == "remove":
        if len(engines) != 1:
            problems.append("remove names one engine")
        elif (
            not isinstance(engines[0], str)
            or not ENTRY_IID.fullmatch(engines[0])
            or engines[0] in (".", "..")
        ):
            problems.append("remove engine ID must hold only letters, digits, '.', '_' and '-'")
    elif verb == "restart":
        if role is None:
            if len(engines) != 1:
                problems.append(
                    "restart names one engine or sets role"
                    if not engines
                    else "restart names one engine"
                )
            elif (
                not isinstance(engines[0], str)
                or not ENTRY_IID.fullmatch(engines[0])
                or engines[0] in (".", "..")
            ):
                problems.append(
                    "restart engine ID must hold only letters, digits, '.', '_' and '-'"
                )
    elif verb == "cordon":
        selectors = sum(bool(x) for x in (engines, node, group))
        if selectors != 1:
            problems.append("cordon names engines, node, or group")
        if all_engines:
            problems.append("all goes with restore only")
    elif verb == "restore":
        selectors = sum(bool(x) for x in (engines, node, group, all_engines))
        if selectors != 1:
            problems.append("restore names engines, node, group, or all")
    elif engines:
        problems.append(f"{verb} names no engine")
    if verb not in ("cordon", "restore"):
        if node is not None:
            problems.append("node goes with cordon or restore only")
        if group is not None:
            problems.append("group goes with cordon or restore only")
        if all_engines:
            problems.append("all goes with restore only")
    for label, selector_val in (("node", node), ("group", group)):
        if selector_val is not None and (
            not isinstance(selector_val, str) or not ENGINE.fullmatch(selector_val)
        ):
            problems.append(f"{label} must be a valid node or group name")
    if len(engines) > MAX_ENGINES or not all(
        isinstance(iid, str) and ENGINE.fullmatch(iid) for iid in engines
    ):
        problems.append(f"engines are at most {MAX_ENGINES} engine IDs")
    elif len(set(engines)) != len(engines):
        problems.append("engines names each engine once")
    if deadline_s is not None:
        if verb not in ("drain", "remove", "restart", "cordon"):
            problems.append("deadlineS goes with drain, remove, restart or cordon only")
        elif not (math.isfinite(deadline_s) and 0 < deadline_s <= MAX_DEADLINE_SECONDS):
            problems.append(f"deadlineS must be positive seconds, at most {MAX_DEADLINE_SECONDS:g}")
    if timeout_s is not None:
        if not wait:
            problems.append("timeoutS goes with wait only")
        elif not (math.isfinite(timeout_s) and 0 < timeout_s <= MAX_WAIT_TIMEOUT_SECONDS):
            problems.append(
                f"timeoutS must be positive seconds, at most {MAX_WAIT_TIMEOUT_SECONDS:g}"
            )
    if entry is not None:
        if verb != "join":
            problems.append("entry goes with join only")
        if not isinstance(entry, Mapping) or not all(isinstance(k, str) for k in entry):
            problems.append("entry must be an engine entry object")
        else:
            raw = dict(entry)
            if "${" in json.dumps({k: v for k, v in raw.items() if not k.startswith("_")}):
                problems.append("entry cannot reference environment variables")
            else:
                try:
                    spec = read_engine_spec(raw, "entry")
                except ValueError as exc:
                    problems.append(str(exc))
                else:
                    if not ENTRY_IID.fullmatch(spec.iid):
                        problems.append(
                            "entry.iid must hold only letters, digits, '.', '_' and '-'"
                        )
                    else:
                        canonical = engine_row(spec)
    return problems, canonical


def required_controller_release(
    verb: str, *, wave: bool = False, role: str | None = None, wait: bool = False
) -> str:
    """Return the minimum controller release required for a fleet request."""
    _ = wave
    if verb in ("cordon", "restore"):
        return WARM_STANDBY_RELEASE
    if wait:
        return WAIT_RELEASE
    if verb == "restart" and role is not None:
        return ROUTER_RESTART_RELEASE
    return JOIN_RELEASE


def stale_controller_error(
    verb: str,
    error: str,
    *,
    wave: bool = False,
    role: str | None = None,
    wait: bool = False,
) -> bool:
    """Return True when `error` indicates an older controller release refused `verb`."""
    if verb in ("cordon", "restore"):
        return "holds only nonce, verb, engines" in error or (
            "verb must be one of" in error and f"not {verb!r}" in error
        )
    if wait and verb in ("drain", "remove"):
        return "holds only nonce, verb, engines" in error or (
            "verb must be one of" in error and f"not {verb!r}" in error
        )
    if verb == "restart" and role is not None:
        return (
            "holds only nonce, verb, engines and deadlineS" in error
            or "holds only nonce, verb, engines, deadlineS and entry" in error
            or "holds only nonce, verb, engines, deadlineS, entry and wave" in error
            or ("verb must be one of" in error and "not 'restart'" in error)
        )
    if verb in ("join", "remove", "restart"):
        return "holds only nonce, verb, engines and deadlineS" in error or (
            "verb must be one of" in error and f"not {verb!r}" in error
        )
    if verb == "drain" and wave:
        return (
            "holds only nonce, verb, engines and deadlineS" in error
            or "holds only nonce, verb, engines, deadlineS and entry" in error
        )
    return False


def in_flight(answer: Mapping[str, Any]) -> bool:
    """Return True when `answer` has neither a result nor an error."""
    return "result" not in answer and not answer.get("error")


def kept(answers: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Trim `answers` to `KEPT_ANSWERS` and evict the oldest completed entries first."""
    found = [dict(answer) for answer in answers]
    while len(found) > KEPT_ANSWERS:
        index = next((n for n, answer in enumerate(found) if not in_flight(answer)), 0)
        found.pop(index)
    return found


def answer(request: Request, document: Mapping[str, Any], job: str) -> dict[str, Any]:
    """Build a status answer entry from `request` and its Job result `document`."""
    text = json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False)
    found: dict[str, Any] = {"nonce": request.nonce, "verb": request.verb, "job": job}
    if len(text.encode()) > RESULT_MAX_BYTES:
        return {
            **found,
            "error": f"the result holds more than {RESULT_MAX_BYTES} bytes; read the action "
            "log in the fleet's run directory",
        }
    return {**found, "outcome": str(document.get("outcome")), "result": text}


def refused(nonce: str, verb: str, message: str) -> dict[str, Any]:
    """Build a status answer entry for a refused request with a truncated error."""
    found = {"nonce": nonce, "error": message[:ERROR_MAX_BYTES]}
    return {**found, "verb": verb} if verb in VERBS else found


def watch_answer(
    nonce: str, samples: Sequence[Mapping[str, Any]], job: str | None = None
) -> dict[str, Any]:
    """Build a watch status entry carrying up to the two newest samples as JSON."""
    kept_samples = [dict(sample) for sample in samples[-2:]]
    text = json.dumps(kept_samples, sort_keys=True, separators=(",", ":"), allow_nan=False)
    found: dict[str, Any] = {"nonce": nonce, **({"job": job} if job else {})}
    if len(text.encode()) > RESULT_MAX_BYTES:
        return {
            **found,
            "error": f"the watch samples hold more than {RESULT_MAX_BYTES} bytes",
        }
    return {**found, "result": text}


def watch_refused(nonce: str, message: str, job: str | None = None) -> dict[str, Any]:
    """Build a watch status entry for a failed or refused watch request."""
    return {
        "nonce": nonce,
        **({"job": job} if job else {}),
        "error": message[:ERROR_MAX_BYTES],
    }


def kept_watches(entries: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Return up to the `KEPT_ANSWERS` newest watch status entries."""
    found = [dict(entry) for entry in entries]
    return found[-KEPT_ANSWERS:]
