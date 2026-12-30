"""Host-side HTTP checks run inside the host image during `narwhal deploy run`."""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import http.client
import json
import os
import socket
import ssl
import statistics
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from prometheus_client.samples import Sample

from narwhal.observability.metrics import families
from narwhal.runtime.control_token import (
    headers,
    read_token,
    signature_matches,
)
from narwhal.runtime.witness import NONCE_HEADER, SIGNATURE_HEADER, answer_signature, signed_headers

DESCRIPTION = (
    "Run one HTTP check of narwhal deploy run against a router or the witness, from the host "
    "image. A command that returns files prints each one as a narwhal-file line with its name "
    "and its base64 content. A failure prints its cause on standard error after narwhal-host:."
)
DESCRIPTIONS = {
    "wait": "Wait for a URL to return HTTP 200.",
    "responses": "Return the health, readiness, state, metrics and lifecycle responses of a "
    "router. Fail when a route answers a status other than HTTP 200.",
    "status": "Print the HTTP status of a URL, or 0 when it does not respond.",
    "controls": "Print true when the router at a base URL reports controls_fleet in /ready, and "
    "false otherwise.",
    "control": "Wait until exactly one router reports controls_fleet in /ready, and print its "
    "base URL. Fail when more than one router reports it.",
    "overhead": "Measure router latency overhead before the first token and return "
    "overhead.json. The result is the median of the rounds, and overhead.json names the problem "
    "when the median exceeds --limit.",
    "witness": "Print the lease in narwhal-witness.",
    "readmit": "Request the readmission of restarted engines at a router and wait until the "
    "router serves the new process of each engine. Return readmission.json.",
    "fleet": "Run one narwhal fleet request at the routers and return result.json.",
    "builds": "Run one engine-builds action against the routers and return result.json.",
    "watch": "Stream compact router state and metrics samples as narwhal-watch lines.",
}

CAUSE = "narwhal-host: "
WATCH = "narwhal-watch "
ROUTES = (
    ("health.json", "/health"),
    ("ready.json", "/ready"),
    ("state.json", "/narwhal/state"),
    ("metrics.txt", "/metrics"),
    ("lifecycle.json", "/narwhal/lifecycle"),
)
SERVING = ("/health", "/ready")
RESTART_WAVE = "https://docs.narwhal-inference.com/operate/restart-engines/#restart-the-entire-fleet-under-whole_wave"

READMIT_SECONDS = 30.0


def _fail(message: str) -> int:
    """Print a `narwhal-host:` error line to stderr and return exit code 1."""
    print(CAUSE + message, file=sys.stderr)
    return 1


def _emit(name: str, content: bytes) -> None:
    """Write `content` to stdout as a base64-encoded `narwhal-file` line."""
    print(f"narwhal-file {name} {base64.b64encode(content).decode()}")


def trusting(ca: str) -> ssl.SSLContext:
    """Build a TLS context that trusts system root CAs and certificates in `ca`."""
    context = ssl.create_default_context()
    context.load_verify_locations(cafile=ca)
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    return context


def _request(
    url: str,
    data: bytes | None = None,
    timeout: float = 30,
    token: str | None = None,
    context: ssl.SSLContext | None = None,
    method: str | None = None,
) -> tuple[int, bytes]:
    """Send an HTTP request and return its `(status_code, body)` pair."""
    sent = {"content-type": "application/json", **(headers(token) if token else {})}
    request = urllib.request.Request(url, data=data, headers=sent, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


class _Redirected(http.client.HTTPSConnection):
    """HTTPS connection to an override address that checks TLS against the URL hostname."""

    def __init__(self, url: str, address: str, context: ssl.SSLContext) -> None:
        parts = urlsplit(url)
        super().__init__(parts.hostname or "", parts.port, timeout=2, context=context)
        target = urlsplit(f"https://{address}")
        self.address = (target.hostname or "", target.port or 443)
        self.tls = context

    def connect(self) -> None:
        """Open a TCP socket to the override address and check TLS for the URL hostname."""
        raw = socket.create_connection(self.address, self.timeout)
        self.sock = self.tls.wrap_socket(raw, server_hostname=self.host)


def _redirected_status(url: str, address: str, context: ssl.SSLContext) -> int:
    """Send a GET request to `url` via override `address` and return the HTTP status."""
    connection = _Redirected(url, address, context)
    try:
        connection.request("GET", urlsplit(url).path or "/")
        return connection.getresponse().status
    finally:
        connection.close()


def wait(url: str, seconds: float, ca: str | None = None, connect: str | None = None) -> int:
    """Poll `url` until it returns HTTP 200, with optional CA bundle and connect override."""
    context = trusting(ca) if ca else None
    deadline = time.monotonic() + seconds
    problem = ""
    while time.monotonic() < deadline:
        try:
            if connect:
                code = _redirected_status(url, connect, context or ssl.create_default_context())
            else:
                code = _request(url, timeout=2, context=context)[0]
            if code == 200:
                return 0
        except OSError as error:
            problem = f": {error}"
        time.sleep(0.5)
    return _fail(f"{url} did not answer HTTP 200 within {seconds:g} seconds{problem}")


def status(url: str) -> int:
    """Print the HTTP status code from `url`, or `0` on transport failure."""
    print(_answer(url))
    return 0


READY = "/ready"


def witness(base: str) -> int:
    """Fetch `/lease` from `narwhal-witness`, check its HMAC signature, and print the lease JSON."""
    token = read_token()
    sent = signed_headers(token, "GET", "/lease", b"")
    request = urllib.request.Request(base + "/lease", headers=sent)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            code, body, signature = response.status, response.read(), response.headers
    except urllib.error.HTTPError as error:
        code, body, signature = error.code, error.read(), error.headers
    expected = answer_signature(token, code, body, sent[NONCE_HEADER])
    if not signature_matches(signature.get(SIGNATURE_HEADER), expected):
        return _fail(
            f"{base}/lease answered HTTP {code} without the witness's signature under this "
            "host's NARWHAL_ROUTER_TOKEN; give the witness the routers' token"
        )
    if code != 200:
        return _fail(f"{base}/lease answered HTTP {code}: {body.decode(errors='replace')}")
    lease = json.loads(body)
    now = time.time()
    held = lease["epoch"] > 0
    print(
        json.dumps(
            {
                "holder": lease["holder"] if held else None,
                "epoch": lease["epoch"],
                "expires_at": now + lease["remaining_s"],
                "now": now,
                "hold_s": lease["hold_s"],
            }
        )
    )
    return 0


def _answer(url: str) -> int:
    """Fetch `url` and return its HTTP status code, or `0` on transport error."""
    try:
        return _request(url, timeout=5)[0]
    except OSError:
        return 0


def _controls(base: str) -> tuple[bool, str]:
    """Probe `/ready` on `base` and return `(controls_fleet, status_label)`."""
    try:
        code, content = _request(base + READY, timeout=5)
    except OSError:
        return False, "nothing"
    try:
        controls = json.loads(content).get("controls_fleet") is True
    except (ValueError, AttributeError):
        controls = False
    return controls, f"HTTP {code}"


def controls(base: str) -> int:
    """Print `true` when the router at `base` controls the fleet, and `false` otherwise."""
    print("true" if _controls(base)[0] else "false")
    return 0


def control(seconds: float, bases: list[str]) -> int:
    """Wait until exactly one router controls the fleet, and print its base URL."""
    deadline = time.monotonic() + seconds
    while True:
        answers = {base: _controls(base) for base in bases}
        serving = [base for base, (controlling, _) in answers.items() if controlling]
        if len(serving) == 1:
            print(serving[0])
            return 0
        if len(serving) > 1:
            return _fail(
                f"{' and '.join(serving)} all report controls_fleet in {READY}; read each "
                f"router's lease epoch and holder in {READY}"
            )
        if time.monotonic() >= deadline:
            detail = ", ".join(f"{base} answered {answer}" for base, (_, answer) in answers.items())
            return _fail(
                f"no router controls the fleet at {', '.join(bases)} after {seconds:g} seconds: "
                f"{detail}; read each router's /ready reason"
            )
        time.sleep(1)


def _metrics(base: str, token: str) -> list[Sample]:
    """Scrape and parse Prometheus metric samples from `/metrics` on `base`."""
    code, content = _request(base + "/metrics", token=token)
    if code != 200:
        raise OSError(f"GET /metrics answered HTTP {code}")
    return families.samples(content.decode())


def overhead_terms(before: list[Sample], after: list[Sample]) -> dict[str, float]:
    """Compute per-request router overhead and counter deltas between two `/metrics` scrapes."""

    def delta(name: str, **labels: str) -> float:
        return sum(families.values(after, name, labels)) - sum(
            families.values(before, name, labels)
        )

    terms = {
        "requests": delta("narwhal_ttft_seconds_count"),
        "ttft_seconds": delta("narwhal_ttft_seconds_sum"),
        "prefill_upstream_seconds": delta("narwhal_upstream_seconds_total", phase="prefill"),
        "admission_wait_seconds": delta("narwhal_queue_wait_seconds_sum", stage="admission"),
        "prefill_wait_seconds": delta("narwhal_queue_wait_seconds_sum", stage="prefill"),
    }
    own = (
        terms["ttft_seconds"]
        - terms["prefill_upstream_seconds"]
        - terms["admission_wait_seconds"]
        - terms["prefill_wait_seconds"]
    )
    reset = sorted(name for name, value in terms.items() if value < 0)
    if reset:
        raise CounterReset(f"the router's counters went back over the window: {', '.join(reset)}")
    terms["overhead_seconds"] = own / terms["requests"] if terms["requests"] else 0.0
    return terms


class CounterReset(ValueError):
    """Exception raised when router metric counters decrease during a measurement window."""

    pass


OVERHEAD_RESETS = 3


def overhead(
    base: str,
    completion: str,
    requests: int,
    concurrency: int,
    limit: float,
    *,
    rounds: int,
    warmup: int,
) -> int:
    """Measure median router latency overhead before the first token and emit `overhead.json`."""
    body = completion.encode()
    token = read_token()

    def send(_: int) -> int:
        try:
            return _request(base + "/v1/completions", body, timeout=300)[0]
        except OSError:
            return 0

    def batch(count: int) -> dict[str, int]:
        with ThreadPoolExecutor(concurrency) as pool:
            statuses = list(pool.map(send, range(count)))
        counts: dict[str, int] = {}
        for code in statuses:
            counts[str(code)] = counts.get(str(code), 0) + 1
        return counts

    result: dict[str, Any] = {
        "requests_sent": requests,
        "concurrency": concurrency,
        "rounds_planned": rounds,
        "warmup": {"requests_sent": warmup, "statuses": batch(warmup) if warmup else {}},
        "rounds": [],
        "limit_seconds": limit,
        "resets": [],
        "problem": None,
    }
    measured: list[dict[str, Any]] = result["rounds"]
    resets: list[str] = result["resets"]
    problem = None
    while len(measured) < rounds and len(resets) < OVERHEAD_RESETS:
        before = _metrics(base, token)
        counts = batch(requests)
        after = _metrics(base, token)
        try:
            terms = overhead_terms(before, after)
        except CounterReset as reset:
            resets.append(str(reset))
            continue
        if terms["requests"] < counts.get("200", 0):
            resets.append(
                f"the router counted {terms['requests']:g} first tokens for "
                f"{counts.get('200', 0)} completed requests"
            )
            continue
        measured.append({"statuses": counts, **terms})
        failed = requests - counts.get("200", 0)
        if failed:
            problem = (
                f"{failed} of {requests} measurement requests failed in round "
                f"{len(measured)}: {counts}"
            )
            break
        if not terms["requests"]:
            problem = (
                f"the router's time to first token counted no measurement request in round "
                f"{len(measured)}"
            )
            break
    if problem is None and len(resets) >= OVERHEAD_RESETS:
        problem = (
            f"the router's counters reset in {OVERHEAD_RESETS} measurement windows: "
            + "; ".join(resets)
        )
    if problem is None:
        median = statistics.median(entry["overhead_seconds"] for entry in measured)
        result["overhead_seconds"] = median
        result["requests"] = sum(entry["requests"] for entry in measured)
        if median > limit:
            each = ", ".join(f"{entry['overhead_seconds']:.4f}s" for entry in measured)
            problem = (
                f"median router overhead {median:.4f}s over {len(measured)} rounds of "
                f"{requests} requests at concurrency {concurrency} exceeds "
                f"NARWHAL_ROUTER_OVERHEAD_S {limit:g}s (rounds: {each})"
            )
    result["problem"] = problem
    _emit("overhead.json", json.dumps(result, indent=2).encode())
    return 0


def responses(base: str, completion: str | None, *, serving: bool = False) -> int:
    """Fetch router health, readiness, state, metrics, and lifecycle routes and emit files."""
    routes: list[tuple[str, str, bytes | None]] = [
        (n, p, None) for n, p in ROUTES if not serving or p in SERVING
    ]
    if completion:
        routes.append(("completion.json", "/v1/completions", completion.encode()))
    token = None if serving else read_token()
    failed = []
    for name, path, data in routes:
        status, content = _request(base + path, data, timeout=120, token=token)
        _emit(name, content)
        if status != 200:
            failed.append(f"{path} answered HTTP {status}")
    return _fail("; ".join(failed)) if failed else 0


def readmit(base: str, engines: list[str], seconds: float) -> int:
    """Readmit restarted engines at `base` and wait until each new process enters placement."""
    from narwhal.fleet import actions
    from narwhal.fleet.routers import RouterClient

    baseline: dict[str, float | None] = {}
    for item in engines:
        iid, _, start = item.partition("=")
        baseline[iid] = float(start) if start else None
    result: dict[str, Any] = {"baseline": baseline, "readmissions": []}

    def failed(message: str) -> int:
        _emit("readmission.json", json.dumps(result, indent=2).encode())
        return _fail(message)

    async def run() -> int:
        pending = list(baseline)
        waiting: dict[str, str] = {}
        deadline = time.monotonic() + seconds
        wave_sent = False
        async with RouterClient(
            [base], timeout_s=READMIT_SECONDS, headers=headers(read_token())
        ) as client:
            while True:
                try:
                    lifecycle = await actions.lifecycle(
                        client, time.monotonic() + actions.READ_SECONDS
                    )
                except actions.FleetError as error:
                    return failed(str(error))
                result.setdefault("lifecycle_before", lifecycle)
                result["lifecycle_after"] = lifecycle
                engines_now = lifecycle.get("engines", {})
                if unknown := [iid for iid in pending if iid not in engines_now]:
                    return failed(f"the router's fleet has no engine {unknown[0]}")
                members = actions.wave_members(lifecycle)
                if set(members) - set(baseline) and not any(
                    engines_now[iid].get("restart_required") for iid in members
                ):
                    held = members = []
                elif lifecycle.get("wave", {}).get("active"):
                    if wave_sent or not members:
                        return failed(
                            "the router holds a whole-wave restart; restart the engine wave as "
                            f"{RESTART_WAVE} describes"
                        )
                    held = [iid for iid in baseline if iid in members]
                else:
                    held = [
                        iid
                        for iid in pending
                        if engines_now[iid].get("state") in actions.READMITTABLE
                    ]
                if held or members:
                    document = await actions.readmit(client, held, timeout_s=READMIT_SECONDS)
                    result["readmissions"].append(document)
                    if document["outcome"] != actions.OK:
                        return failed(document["error"])
                    wave_sent = wave_sent or bool(members)
                    if time.monotonic() > deadline:
                        break
                    if not members:
                        await asyncio.sleep(1)
                    continue
                starts = lifecycle.get("process_starts", {})
                for iid in list(pending):
                    engine = engines_now[iid]
                    state = engine.get("state")
                    start = starts.get(iid)
                    replaced = baseline[iid] is None or (
                        start is not None and start != baseline[iid]
                    )
                    if state == "active" and engine.get("accepts_new") and replaced:
                        pending.remove(iid)
                        waiting.pop(iid, None)
                    elif not replaced:
                        waiting[iid] = "the router has not yet seen its restarted process"
                    else:
                        accepting = "accepting" if engine.get("accepts_new") else "out of placement"
                        waiting[iid] = f"{state}, {accepting}"
                        if engine.get("error"):
                            waiting[iid] += f": {engine['error']}"
                if not pending or time.monotonic() > deadline:
                    break
                await asyncio.sleep(1)
        if pending:
            details = "; ".join(f"{iid}: {waiting.get(iid, 'pending')}" for iid in pending)
            return failed(
                f"engines {', '.join(pending)} are not back in placement after {seconds:g} "
                f"seconds ({details}); read engines.<id> in GET /narwhal/lifecycle"
            )
        _emit("readmission.json", json.dumps(result, indent=2).encode())
        return 0

    return asyncio.run(run())


def fleet(request: dict[str, Any], bases: list[str]) -> int:
    """Run one `narwhal fleet` action against `bases` and emit `result.json`."""
    from narwhal.fleet import actions
    from narwhal.fleet.routers import RouterClient

    verb = str(request["verb"])
    token = read_token()
    timeout = float(request["timeout_s"])

    async def run() -> dict[str, Any]:
        async with RouterClient(bases, timeout_s=timeout, headers=headers(token)) as client:
            return await actions.perform(
                verb,
                client,
                engines=[str(iid) for iid in request.get("engines") or []],
                fleet_engines=request.get("fleet_engines"),
                entry=request.get("entry"),
                wave=bool(request.get("wave", False)),
                restart=bool(request.get("restart", False)),
                deadline_s=request.get("deadline_s"),
                wait=bool(request.get("wait", False)),
                timeout_s=timeout,
                env=os.environ,
            )

    _emit("result.json", json.dumps(asyncio.run(run()), sort_keys=True).encode())
    return 0


def _push_evidence(
    bases: list[str],
    evidence_dir: Path,
    *,
    timeout_s: float,
    token: str,
) -> int:
    """Upload profile and calibration files from `evidence_dir` to every router in `bases`."""
    profiles = json.loads((evidence_dir / "profiles.json").read_text())
    samples = json.loads((evidence_dir / "profiles.samples.json").read_text())
    payload: dict[str, Any] = {"profiles": profiles, "profiles_samples": samples}
    cal_path = evidence_dir / "first-token-calibration.json"
    if cal_path.is_file():
        payload["calibration"] = json.loads(cal_path.read_text())
    body = json.dumps(payload, allow_nan=False).encode()
    statuses: dict[str, int] = {}
    for base in bases:
        url = f"{base}/narwhal/engine-builds/evidence"
        try:
            code, reply = _request(url, body, timeout=timeout_s, token=token, method="PUT")
        except OSError as error:
            return _fail(f"PUT {url} failed: {error}")
        statuses[base] = code
        if code != 200:
            detail = reply.decode(errors="replace")
            with contextlib.suppress(ValueError):
                parsed = json.loads(reply)
                if isinstance(parsed, dict) and parsed.get("error"):
                    detail = str(parsed["error"])
            return _fail(f"PUT {url} returned HTTP {code}: {detail}")
    _emit(
        "result.json",
        json.dumps({"outcome": "ok", "routers": statuses}, sort_keys=True).encode(),
    )
    return 0


def builds(request: dict[str, Any], bases: list[str], evidence_dir: str | None = None) -> int:
    """Run one engine-builds action against `bases` and emit `result.json`."""
    from narwhal.fleet import actions
    from narwhal.fleet.routers import RouterClient

    verb = str(request["verb"])
    token = read_token()
    timeout_s = float(request.get("timeout_s", 60.0))

    if verb == "evidence":
        if not evidence_dir:
            return _fail("builds evidence requires --evidence-dir")
        return _push_evidence(bases, Path(evidence_dir), timeout_s=timeout_s, token=token)

    async def run() -> dict[str, Any]:
        async with RouterClient(bases, timeout_s=timeout_s, headers=headers(token)) as client:
            if verb == "status":
                status_doc = await actions.status(
                    client, request.get("fleet_engines"), timeout_s=timeout_s
                )
                if status_doc["outcome"] == actions.FAILED or not status_doc.get("router"):
                    return {"status": status_doc, "builds": None, "error": status_doc.get("error")}
                try:
                    read_end = time.monotonic() + min(timeout_s, actions.READ_SECONDS)
                    builds_doc = await actions.engine_builds(client, read_end)
                except actions.FleetError as error:
                    return {"status": status_doc, "builds": None, "error": str(error)}
                return {"status": status_doc, "builds": builds_doc, "error": None}
            if verb == "accept":
                return await actions.accept_build(
                    client, request["contract"], request["engines"], timeout_s=timeout_s
                )
            if verb == "pair":
                return await actions.join_pair(
                    client, request["prefill"], request["decode"], timeout_s=timeout_s
                )
            if verb == "promote":
                return await actions.promote_build(client, timeout_s=timeout_s)
            if verb == "withdraw":
                return await actions.withdraw_build(client, timeout_s=timeout_s)
            if verb == "leave":
                return await actions.leave_engine(
                    client,
                    str(request["engine"]),
                    deadline_s=request.get("deadline_s"),
                    wait=bool(request.get("wait", True)),
                    timeout_s=timeout_s,
                )
            if verb == "join":
                return await actions.join_engine(client, request["entry"], timeout_s=timeout_s)
            if verb == "drain":
                return await actions.drain(
                    client,
                    [str(iid) for iid in request.get("engines") or []],
                    deadline_s=request.get("deadline_s"),
                    wait=bool(request.get("wait", True)),
                    timeout_s=timeout_s,
                )
            if verb == "readmit_peer":
                iid = str(request["engine"])
                deadline = time.monotonic() + timeout_s
                last_error = ""
                while True:
                    remaining = max(1.0, deadline - time.monotonic())
                    try:
                        life = await actions.lifecycle(
                            client, time.monotonic() + min(remaining, actions.READ_SECONDS)
                        )
                    except actions.FleetError as error:
                        return {"outcome": actions.FAILED, "engine": iid, "error": str(error)}
                    rec = (life.get("engines") or {}).get(iid) or {}
                    state = str(rec.get("state") or "")
                    if state == "active" and rec.get("accepts_new"):
                        return {"outcome": actions.OK, "engine": iid, "error": None}
                    if state != "draining":
                        doc = await actions.readmit(client, [iid], timeout_s=remaining)
                        if doc["outcome"] == actions.OK:
                            try:
                                life = await actions.lifecycle(
                                    client,
                                    time.monotonic() + min(remaining, actions.READ_SECONDS),
                                )
                            except actions.FleetError as error:
                                return {
                                    "outcome": actions.FAILED,
                                    "engine": iid,
                                    "error": str(error),
                                }
                            rec = (life.get("engines") or {}).get(iid) or {}
                            if rec.get("state") == "active" and rec.get("accepts_new"):
                                return {"outcome": actions.OK, "engine": iid, "error": None}
                            last_error = f"{iid} state is {rec.get('state')}"
                        else:
                            last_error = str(doc.get("error") or "readmission refused")
                            if "refresh its transfer state" not in last_error:
                                return {
                                    "outcome": doc["outcome"],
                                    "engine": iid,
                                    "error": last_error,
                                }
                    else:
                        last_error = f"{iid} is draining"
                    if time.monotonic() >= deadline:
                        return {"outcome": actions.FAILED, "engine": iid, "error": last_error}
                    await asyncio.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
            raise ValueError(f"builds has no verb {verb!r}")

    _emit("result.json", json.dumps(asyncio.run(run()), sort_keys=True).encode())
    return 0


_DECISION_KEYS = (
    "result",
    "prefill",
    "decode",
    "current_prefill",
    "current_decode",
    "reason",
    "by",
    "projected_ttft_s",
    "candidate_projected_ttft_s",
    "current_decode_ratio",
    "candidate_decode_ratio",
    "evidence_arrivals",
    "evidence_span_s",
    "decode_capacity_safe",
    "role_floors_safe",
    "source_pressure_safe",
    "evidence_blocked_gate",
)


def _compact_watch_state(state: dict[str, Any]) -> dict[str, Any]:
    """Extract the `/narwhal/state` subset consumed by `narwhal fleet watch`."""
    from narwhal.dev.watch import RECENT_SWITCHES

    pools_raw = state.get("pools")
    pools = (
        {
            str(role): [str(iid) for iid in members]
            for role, members in pools_raw.items()
            if isinstance(members, list)
        }
        if isinstance(pools_raw, dict)
        else {}
    )
    resident_raw = state.get("resident")
    resident = (
        {
            str(iid): {
                str(phase): int(count)
                for phase, count in counts.items()
                if not isinstance(count, bool) and isinstance(count, int | float)
            }
            for iid, counts in resident_raw.items()
            if isinstance(counts, dict)
        }
        if isinstance(resident_raw, dict)
        else {}
    )
    load_raw = state.get("load")
    load = (
        {
            str(k): float(v)
            for k, v in load_raw.items()
            if not isinstance(v, bool) and isinstance(v, int | float)
        }
        if isinstance(load_raw, dict)
        else {}
    )
    residency_raw = state.get("residency")
    residency: dict[str, int] = {}
    if isinstance(residency_raw, dict):
        for iid, item in residency_raw.items():
            if isinstance(item, int) and not isinstance(item, bool):
                residency[str(iid)] = item
            elif isinstance(item, dict):
                blocks = item.get("resident_blocks")
                count = sum(blocks.values()) if isinstance(blocks, dict) else len(item)
                residency[str(iid)] = count
            elif isinstance(item, list | tuple | set):
                residency[str(iid)] = len(item)
    flips_raw = state.get("flips")
    flips = (
        [
            {"iid": item.get("iid"), "to": item.get("to")}
            for item in flips_raw[-RECENT_SWITCHES:]
            if isinstance(item, dict)
        ]
        if isinstance(flips_raw, list)
        else []
    )
    control_raw = state.get("control")
    control: dict[str, Any] = {}
    if isinstance(control_raw, dict):
        if isinstance(control_raw.get("advisory"), bool):
            control["advisory"] = control_raw["advisory"]
        for map_key in ("flips", "decisions", "flip_inflight"):
            if isinstance(control_raw.get(map_key), dict):
                control[map_key] = {
                    str(k): int(v)
                    for k, v in control_raw[map_key].items()
                    if not isinstance(v, bool) and isinstance(v, int | float)
                }
        refused = control_raw.get("flips_refused")
        if not isinstance(refused, bool) and isinstance(refused, int | float):
            control["flips_refused"] = int(refused)
        decision = control_raw.get("last_decision")
        if isinstance(decision, dict):
            control["last_decision"] = {
                key: decision[key] for key in _DECISION_KEYS if key in decision
            }
    compact: dict[str, Any] = {
        "pools": pools,
        "resident": resident,
        "ejected": [str(iid) for iid in (state.get("ejected") or [])],
        "draining": [str(iid) for iid in (state.get("draining") or [])],
        "quarantined": [str(iid) for iid in (state.get("quarantined") or [])],
        "flips": flips,
        "control": control,
    }
    if load:
        compact["load"] = load
    if residency:
        compact["residency"] = residency
    ha_raw = state.get("ha")
    if isinstance(ha_raw, dict):
        compact["ha"] = {
            key: ha_raw.get(key) for key in ("role", "epoch", "holder", "blocked") if key in ha_raw
        }
    for int_key in ("served", "slo_met", "min_prefill", "min_decode"):
        val = state.get(int_key)
        if not isinstance(val, bool) and isinstance(val, int | float):
            compact[int_key] = int(val)
    if isinstance(state.get("demand_evidence"), dict):
        compact["demand_evidence"] = dict(state["demand_evidence"])
    return compact


def _compact_watch_metrics(metrics: str) -> str:
    """Filter Prometheus exposition text to TTFT and TPOT buckets and watch counters."""
    from narwhal.dev.watch import COUNTERS

    wanted = {"narwhal_ttft_seconds_bucket", "narwhal_tpot_seconds_bucket", *COUNTERS}
    kept: list[str] = []
    for raw in metrics.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name = line.split("{", 1)[0].split(None, 1)[0]
        if name in wanted:
            kept.append(line)
    return "\n".join(kept) + ("\n" if kept else "")


def _discover_watch_router(bases: list[str]) -> tuple[str | None, str]:
    """Find the single router reporting `controls_fleet` in `/ready` across `bases`."""
    answers: dict[str, tuple[bool, str]] = {}
    for base in bases:
        try:
            code, content = _request(base + READY, timeout=5)
        except OSError:
            answers[base] = (False, "nothing")
            continue
        controls_now = False
        detail = f"HTTP {code}"
        try:
            doc = json.loads(content)
            if isinstance(doc, dict):
                controls_now = doc.get("controls_fleet") is True
                if doc.get("reason"):
                    detail = f"HTTP {code} ({doc['reason']})"
        except ValueError:
            pass
        answers[base] = (controls_now, detail)
    serving = [base for base, (controlling, _) in answers.items() if controlling]
    if len(serving) == 1:
        return serving[0], ""
    if len(serving) > 1:
        return None, f"{' and '.join(serving)} all report controls_fleet in {READY}"
    return None, ", ".join(f"{base} answered {detail}" for base, (_, detail) in answers.items())


def _read_watch_router(base: str, token: str) -> tuple[dict[str, Any] | None, str, int]:
    """Fetch compact state and filtered metrics from `base`, or return error details."""
    try:
        state_code, state_bytes = _request(base + "/narwhal/state", timeout=5, token=token)
    except OSError as exc:
        return None, str(exc), 0
    if state_code != 200:
        detail = f"/narwhal/state returned HTTP {state_code}"
        with contextlib.suppress(ValueError):
            parsed = json.loads(state_bytes)
            if isinstance(parsed, dict) and parsed.get("reason"):
                detail = str(parsed["reason"])
        return None, detail, state_code
    try:
        raw_state = json.loads(state_bytes)
    except ValueError:
        return None, f"router {base} did not return a JSON object from /narwhal/state", 502
    if not isinstance(raw_state, dict):
        return None, f"router {base} did not return a JSON object from /narwhal/state", 502
    try:
        metrics_code, metrics_bytes = _request(base + "/metrics", timeout=5, token=token)
    except OSError as exc:
        return None, str(exc), 0
    if metrics_code != 200:
        return None, f"/metrics returned HTTP {metrics_code}", metrics_code
    return (
        _compact_watch_state(raw_state),
        _compact_watch_metrics(metrics_bytes.decode(errors="replace")),
        200,
    )


def watch(
    bases: list[str],
    *,
    interval: float,
    duration: float,
    samples: int | None = None,
    start_seq: int = 1,
) -> int:
    """Stream compact watch samples from the primary router as `narwhal-watch` lines."""
    token = read_token()
    deadline = time.monotonic() + max(0.0, duration)
    current: str | None = None
    seq = max(1, start_seq)
    emitted = 0
    while True:
        started = time.monotonic()
        at = round(time.time(), 6)
        detail = ""
        if current is None:
            current, detail = _discover_watch_router(bases)
        if current is None:
            payload: dict[str, Any] = {
                "seq": seq,
                "at": at,
                "error": f"no router controls the fleet: {detail}",
            }
        else:
            state, text, code = _read_watch_router(current, token)
            if state is None and code in (0, 503):
                rediscovered, detail = _discover_watch_router(bases)
                if rediscovered is not None and rediscovered != current:
                    current = rediscovered
                    state, text, code = _read_watch_router(current, token)
                elif rediscovered is None:
                    current = None
            if state is not None and current is not None:
                payload = {
                    "seq": seq,
                    "at": at,
                    "router": current,
                    "state": state,
                    "metrics": text,
                }
            elif current is None or code == 503:
                why = detail or text
                current = None
                payload = {
                    "seq": seq,
                    "at": at,
                    "error": f"no router controls the fleet: {why}",
                }
            else:
                failed_router = current
                current = None
                payload = {
                    "seq": seq,
                    "at": at,
                    "router": failed_router,
                    "error": f"router {failed_router}: {text}",
                }
        print(
            WATCH + json.dumps(payload, sort_keys=True, separators=(",", ":")),
            flush=True,
        )
        emitted += 1
        seq += 1
        if samples is not None and emitted >= samples:
            return 0
        now = time.monotonic()
        if now >= deadline:
            return 0
        sleep_s = min(max(0.0, interval - (now - started)), max(0.0, deadline - now))
        time.sleep(sleep_s)


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser for the host HTTP check CLI."""
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name: str) -> argparse.ArgumentParser:
        return commands.add_parser(name, help=DESCRIPTIONS[name], description=DESCRIPTIONS[name])

    waiting = add("wait")
    waiting.add_argument("url", help="URL to request")
    waiting.add_argument("seconds", type=float, help="seconds to wait")
    waiting.add_argument(
        "--ca",
        help="PEM CA bundle trusted alongside system root certificates for HTTPS URLs",
    )
    waiting.add_argument(
        "--connect",
        help="override HOST:PORT for an HTTPS connection, with TLS checked against the URL "
        "hostname",
    )
    kept = add("responses")
    kept.add_argument("base", help="router base URL")
    kept.add_argument(
        "--completion",
        help="JSON completion request body sent once and emitted as completion.json",
    )
    kept.add_argument(
        "--serving", action="store_true", help="return only the /health and /ready responses"
    )
    answered = add("status")
    answered.add_argument("url", help="URL to request")
    controlled = add("controls")
    controlled.add_argument("base", help="router base URL")
    controlling = add("control")
    controlling.add_argument("seconds", type=float, help="seconds to wait")
    controlling.add_argument("bases", nargs="+", metavar="BASE", help="base URL for each router")
    measured = add("overhead")
    measured.add_argument("base", help="router base URL")
    measured.add_argument(
        "--completion", required=True, help="JSON completion request body sent in each round"
    )
    measured.add_argument("--requests", type=int, required=True, help="requests per round")
    measured.add_argument(
        "--concurrency", type=int, required=True, help="concurrent requests in flight"
    )
    measured.add_argument(
        "--limit", type=float, required=True, help="maximum median router overhead in seconds"
    )
    measured.add_argument("--rounds", type=int, required=True, help="number of measurement rounds")
    measured.add_argument(
        "--warmup", type=int, required=True, help="warmup requests sent before the first round"
    )
    witnessed = add("witness")
    witnessed.add_argument("base", help="witness base URL")
    readmitted = add("readmit")
    readmitted.add_argument("base", help="base URL for the controlling router")
    readmitted.add_argument("seconds", type=float, help="seconds to wait")
    readmitted.add_argument(
        "engines",
        nargs="*",
        metavar="IID[=START]",
        help="restarted engine ID, optionally paired with its prior process-start timestamp as "
        "IID=START",
    )
    requested = add("fleet")
    requested.add_argument("--request", required=True, help="fleet action payload in JSON")
    requested.add_argument("bases", nargs="+", metavar="BASE", help="base URL for each router")
    built = add("builds")
    built.add_argument("--request", required=True, help="engine-builds action payload in JSON")
    built.add_argument(
        "--evidence-dir",
        help="directory containing profiles.json, profiles.samples.json, and optional calibration",
    )
    built.add_argument("bases", nargs="+", metavar="BASE", help="base URL for each router")
    watched = add("watch")
    watched.add_argument("--interval", type=float, default=1.0, help="seconds between readings")
    watched.add_argument("--duration", type=float, default=60.0, help="seconds to stream readings")
    watched.add_argument(
        "--samples", type=int, default=None, help="maximum number of readings to emit"
    )
    watched.add_argument("--start-seq", type=int, default=1, help="initial sequence number")
    watched.add_argument("bases", nargs="+", metavar="BASE", help="base URL for each router")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Parse CLI arguments and run the selected host HTTP check."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "wait":
            return wait(args.url, args.seconds, args.ca, args.connect)
        if args.command == "status":
            return status(args.url)
        if args.command == "controls":
            return controls(args.base.rstrip("/"))
        if args.command == "control":
            return control(args.seconds, [base.rstrip("/") for base in args.bases])
        if args.command == "overhead":
            return overhead(
                args.base.rstrip("/"),
                args.completion,
                args.requests,
                args.concurrency,
                args.limit,
                rounds=args.rounds,
                warmup=args.warmup,
            )
        if args.command == "witness":
            return witness(args.base.rstrip("/"))
        if args.command == "responses":
            return responses(args.base.rstrip("/"), args.completion, serving=args.serving)
        if args.command == "fleet":
            return fleet(json.loads(args.request), [base.rstrip("/") for base in args.bases])
        if args.command == "builds":
            return builds(
                json.loads(args.request),
                [base.rstrip("/") for base in args.bases],
                evidence_dir=args.evidence_dir,
            )
        if args.command == "watch":
            return watch(
                [base.rstrip("/") for base in args.bases],
                interval=args.interval,
                duration=args.duration,
                samples=args.samples,
                start_seq=args.start_seq,
            )
        return readmit(args.base.rstrip("/"), args.engines, args.seconds)
    except (OSError, ValueError) as error:
        return _fail(str(error))


if __name__ == "__main__":
    raise SystemExit(main())
