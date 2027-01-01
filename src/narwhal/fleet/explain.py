"""Split scoring, demand evidence, guards, and role-flip rendering for `narwhal fleet explain`."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import shutil
import socket
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, TextIO

import httpx
from rich import box
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from ..deployment import credential_files
from ..deployment.kubernetes.objects import HAPROXY_PORT, ROUTER, ROUTER_PODS, ROUTER_PORT
from ..redaction import Redactor
from ..runtime.control_token import ROUTER_TOKEN_ENV, headers
from ..terminal.console import chip, interactive_console
from .routers import STATE_PATH, NoController, RouterClient, refusal

K8S_READY_WAIT_S = 10.0
_K8S_EXEC_STATE_SCRIPT = (
    "import json, os, pathlib, sys, urllib.error, urllib.request\n"
    "host = os.environ.get('NARWHAL_POD_IP') or '127.0.0.1'\n"
    "if ':' in host and not host.startswith('['):\n"
    "    host = f'[{host}]'\n"
    "p = pathlib.Path(sys.argv[1])\n"
    "tok = p.read_text(encoding='utf-8').strip() if p.is_file() "
    "else os.environ.get('NARWHAL_ROUTER_TOKEN', '').strip()\n"
    "req = urllib.request.Request("
    "f'http://{host}:{sys.argv[2]}/narwhal/state', "
    "headers={'Authorization': f'Bearer {tok}'} if tok else {})\n"
    "try:\n"
    "    with urllib.request.urlopen(req, timeout=float(sys.argv[3])) as r:\n"
    "        print(json.dumps({'status': r.status, 'body': json.loads(r.read().decode())}))\n"
    "except urllib.error.HTTPError as e:\n"
    "    print(json.dumps({'status': e.code, "
    "'body': e.read().decode('utf-8', errors='replace')}))\n"
)


def _split_text(prefill: Any, decode: Any) -> str | None:
    """Format prefill and decode counts as `<P>P:<D>D`, or return None."""
    if prefill is None or decode is None:
        return None
    return f"{prefill}P:{decode}D"


def _free_port() -> int:
    """Allocate and return an unused loopback TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_port(port: int, timeout_s: float = K8S_READY_WAIT_S) -> None:
    """Wait until `127.0.0.1:<port>` accepts TCP connections."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.2)
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.1)
    raise TimeoutError(f"port-forward on 127.0.0.1:{port} did not become ready")


def read_k8s_router_token(
    namespace: str,
    *,
    kubectl: str = "kubectl",
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    environ: Mapping[str, str] = os.environ,
) -> str:
    """Read the router control token from `environ` or a Kubernetes Secret in `namespace`."""
    env_token = environ.get(ROUTER_TOKEN_ENV, "").strip()
    if env_token:
        return env_token
    proc = run_cmd(
        [kubectl, "-n", namespace, "get", "secret", "-o", "json"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0:
        return ""
    try:
        items = json.loads(proc.stdout).get("items") or []
    except (ValueError, AttributeError):
        return ""
    ordered = sorted(
        (item for item in items if isinstance(item, dict)),
        key=lambda item: (item.get("metadata") or {}).get("name") != "narwhal-router-token",
    )
    for item in ordered:
        data = item.get("data")
        if not isinstance(data, dict):
            continue
        for key in ("token", "router-token", ROUTER_TOKEN_ENV):
            raw = data.get(key)
            if isinstance(raw, str) and raw:
                try:
                    return base64.b64decode(raw).decode("utf-8").strip()
                except (ValueError, UnicodeDecodeError):
                    continue
    return ""


@contextlib.contextmanager
def kubernetes_port_forward(
    namespace: str,
    pod: str,
    remote_port: int = HAPROXY_PORT,
    *,
    kubectl: str = "kubectl",
    popen: Callable[..., subprocess.Popen[str]] = subprocess.Popen,
) -> Iterator[str]:
    """Open a temporary `kubectl` port-forward to a pod or service and yield its local URL."""
    local_port = _free_port()
    target = pod if "/" in pod else f"pod/{pod}"
    proc = popen(
        [kubectl, "-n", namespace, "port-forward", target, f"{local_port}:{remote_port}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_port(local_port)
        yield f"http://127.0.0.1:{local_port}"
    finally:
        proc.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=3)
        if proc.poll() is None:
            proc.kill()


async def fetch_state(
    urls: Sequence[str],
    token: str,
    timeout_s: float,
    *,
    sockets: Mapping[str, Path] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    one_fleet: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Fetch `/narwhal/state` from the primary router and return its URL and payload."""
    async with RouterClient(
        urls,
        timeout_s=timeout_s,
        headers=headers(token),
        sockets=sockets,
        transport=transport,
        one_fleet=one_fleet,
    ) as client:
        response = await client.read(STATE_PATH, time.monotonic() + timeout_s)
        if response.status_code == 503:
            raise NoController(f"no router controls the fleet: {refusal(response)}")
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError(f"router {client.url} answered {STATE_PATH} with no JSON object")
        return client.url, payload


def _exec_k8s_state(
    namespace: str,
    pod: str,
    timeout_s: float,
    *,
    kubectl: str = "kubectl",
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    """Fetch `/narwhal/state` from inside a Kubernetes router pod over its pod IP."""
    token_path = f"{credential_files.MOUNT}/{ROUTER_TOKEN_ENV}"
    proc = run_cmd(
        [
            kubectl,
            "-n",
            namespace,
            "exec",
            f"pod/{pod}",
            "-c",
            ROUTER,
            "--",
            "python3",
            "-I",
            "-c",
            _K8S_EXEC_STATE_SCRIPT,
            token_path,
            str(ROUTER_PORT),
            str(min(timeout_s, 15.0)),
        ],
        capture_output=True,
        text=True,
        timeout=min(timeout_s, 20.0),
        check=False,
    )
    if proc.returncode != 0:
        detail = Redactor().text((proc.stderr or proc.stdout or f"exit {proc.returncode}").strip())
        raise RuntimeError(detail.splitlines()[-1] if detail else f"exit {proc.returncode}")
    payload = json.loads(proc.stdout)
    status = int(payload.get("status", 0))
    body = payload.get("body")
    if status == 503:
        raise NoController(f"standby ({body})")
    if status != 200 or not isinstance(body, dict):
        raise RuntimeError(f"HTTP {status}: {body}")
    return body


def fetch_kubernetes_state(
    namespace: str,
    timeout_s: float,
    *,
    kubectl: str | None = None,
    environ: Mapping[str, str] = os.environ,
    forward: Callable[[str, str, int], Any] | None = None,
    token_reader: Callable[[str], str] | None = None,
    fetcher: Callable[[Sequence[str], str, float], tuple[str, dict[str, Any]]] | None = None,
    exec_cmd: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Fetch `/narwhal/state` from the primary pod in `namespace` via exec or port-forward."""
    from ..deployment.kubernetes.target import deployment as kubernetes_target

    binary = kubectl or environ.get("NARWHAL_KUBECTL") or shutil.which("kubectl")
    if not binary:
        raise kubernetes_target.ClusterError(0, "KubectlMissing", "kubectl is not installed")
    errors: list[str] = []
    if forward is None and fetcher is None:
        runner = exec_cmd or subprocess.run
        for pod in ROUTER_PODS:
            try:
                state = _exec_k8s_state(namespace, pod, timeout_s, kubectl=binary, run_cmd=runner)
                return f"pod/{pod}", state
            except (
                NoController,
                OSError,
                TimeoutError,
                subprocess.SubprocessError,
                ValueError,
                RuntimeError,
            ) as exc:
                errors.append(f"{pod}: {exc}")
        if exec_cmd is not None:
            detail = "; ".join(errors) or "no router pod responded"
            raise kubernetes_target.ClusterError(
                0, "Unavailable", f"cannot reach router state in namespace {namespace}: {detail}"
            )
    token = (
        token_reader(namespace)
        if token_reader is not None
        else read_k8s_router_token(namespace, kubectl=binary, environ=environ)
    )
    open_forward = forward or (
        lambda ns, pod, port: kubernetes_port_forward(ns, pod, port, kubectl=binary)
    )
    call_fetch = fetcher or (lambda urls, tok, tmo: asyncio.run(fetch_state(urls, tok, tmo)))
    for pod in ROUTER_PODS:
        try:
            with open_forward(namespace, pod, HAPROXY_PORT) as url:
                _, state = call_fetch([url], token, timeout_s)
                return f"pod/{pod}", state
        except NoController as exc:
            errors.append(f"{pod}: {exc}")
        except (OSError, TimeoutError, httpx.HTTPError, ValueError) as exc:
            errors.append(f"{pod}: {exc}")
    detail = "; ".join(errors) or "no router pod responded"
    raise kubernetes_target.ClusterError(
        0, "Unavailable", f"cannot reach router state in namespace {namespace}: {detail}"
    )


def _mapping(value: Any) -> Mapping[str, Any]:
    """Return `value` when it is a mapping, or `{}` otherwise."""
    return value if isinstance(value, Mapping) else {}


def build_explanation(
    state: Mapping[str, Any],
    *,
    router: str,
    target: str,
    run: str | None = None,
) -> dict[str, Any]:
    """Extract split scoring, demand evidence, guard states, and recent flips from `state`."""
    pools = _mapping(state.get("pools"))
    prefill = len(pools.get("prefill") or ())
    decode = len(pools.get("decode") or ())
    control = _mapping(state.get("control"))
    last_raw = control.get("last_decision")
    last: Mapping[str, Any] | None = last_raw if isinstance(last_raw, Mapping) else None
    ha_raw = _mapping(state.get("ha"))
    scoring = (
        {
            "current_split": _split_text(last.get("current_prefill"), last.get("current_decode")),
            "candidate_split": _split_text(last.get("prefill"), last.get("decode")),
            "by": last.get("by"),
            "result": last.get("result"),
            "applied": last.get("applied"),
            "reason": last.get("reason"),
            "projected_ttft_s": last.get("projected_ttft_s"),
            "candidate_projected_ttft_s": last.get("candidate_projected_ttft_s"),
            "candidate_projected_ttft_ratio": last.get("candidate_projected_ttft_ratio"),
            "projected_ttft_improvement_s": last.get("projected_ttft_improvement_s"),
            "current_decode_ratio": last.get("current_decode_ratio"),
            "candidate_decode_ratio": last.get("candidate_decode_ratio"),
            "projected_decode_improvement": last.get("projected_decode_improvement"),
        }
        if last is not None
        else None
    )
    evidence = {
        "demand_evidence": state.get("demand_evidence"),
        "evidence_arrivals": None if last is None else last.get("evidence_arrivals"),
        "evidence_required_arrivals": (
            None if last is None else last.get("evidence_required_arrivals")
        ),
        "evidence_span_s": None if last is None else last.get("evidence_span_s"),
        "evidence_required_span_s": None if last is None else last.get("evidence_required_span_s"),
        "evidence_blocked_gate": None if last is None else last.get("evidence_blocked_gate"),
    }
    guards = {
        "decode_capacity_safe": None if last is None else last.get("decode_capacity_safe"),
        "role_floors_safe": None if last is None else last.get("role_floors_safe"),
        "source_pressure_safe": None if last is None else last.get("source_pressure_safe"),
        "evidence_blocked_gate": None if last is None else last.get("evidence_blocked_gate"),
        "flip_inflight": control.get("flip_inflight"),
    }
    flips_raw = state.get("flips")
    flips: Sequence[Any] = flips_raw if isinstance(flips_raw, Sequence) else ()
    recent_flips = [dict(item) for item in flips[-5:] if isinstance(item, Mapping)]
    return {
        "target": target,
        "run": run,
        "router": router,
        "ha": {
            "role": ha_raw.get("role"),
            "epoch": ha_raw.get("epoch"),
            "holder": ha_raw.get("holder"),
            "blocked": bool(ha_raw.get("blocked", False)),
        },
        "split": {"prefill": prefill, "decode": decode},
        "floors": {
            "min_prefill": state.get("min_prefill"),
            "min_decode": state.get("min_decode"),
            "below_floor": state.get("below_floor"),
            "decode_floor": state.get("decode_floor"),
        },
        "control": {
            "advisory": control.get("advisory"),
            "decisions": control.get("decisions"),
            "flips": control.get("flips"),
            "flip_reversals": control.get("flip_reversals"),
            "flips_refused": control.get("flips_refused"),
            "flip_inflight": control.get("flip_inflight"),
        },
        "scoring": scoring,
        "evidence": evidence,
        "guards": guards,
        "recent_flips": recent_flips,
    }


def _fmt_s(value: Any) -> str:
    """Format a duration in seconds or milliseconds, or return `"-"`."""
    if not isinstance(value, int | float) or isinstance(value, bool):
        return "-"
    return f"{value * 1000:.0f} ms" if value < 1 else f"{value:.2f} s"


def _fmt_pct(value: Any) -> str:
    """Format a ratio as a percentage, or return `"-"`."""
    if not isinstance(value, int | float) or isinstance(value, bool):
        return "-"
    return f"{value * 100:.1f}%"


def _fmt_guard(value: Any) -> str:
    """Format a boolean guard flag as `"pass"`, `"blocked"`, or `"-"`."""
    if value is True:
        return "pass"
    if value is False:
        return "blocked"
    return "-"


def _fmt_count_value(value: Any) -> str:
    """Format a numeric count for display, or return `"-"`."""
    if value is None or isinstance(value, bool):
        return "-"
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


def _fmt_pair(actual: Any, required: Any, *, unit: str = "") -> str:
    """Format actual and required counts as `<actual>/<required><unit>`."""
    if actual is None and required is None:
        return "-"
    return f"{_fmt_count_value(actual)}/{_fmt_count_value(required)}{unit}"


def _fmt_demand_evidence(ev: Mapping[str, Any], *, rich: bool) -> str:
    """Format arrival and span demand evidence for Rich or plain-text output."""
    arr_a, arr_r = ev.get("evidence_arrivals"), ev.get("evidence_required_arrivals")
    sp_a, sp_r = ev.get("evidence_span_s"), ev.get("evidence_required_span_s")
    if all(value is None for value in (arr_a, arr_r, sp_a, sp_r)):
        de = ev.get("demand_evidence")
        if (
            isinstance(de, Mapping)
            and isinstance(de.get("arrivals"), int | float)
            and not isinstance(de.get("arrivals"), bool)
        ):
            count = int(de["arrivals"])
            return f"arrivals {count}  span -" if rich else f"arrivals={count} span_s=-"
        return "no samples yet" if rich else "arrivals=- span_s=-"
    arr_pair = _fmt_pair(arr_a, arr_r)
    if rich:
        span_pair = _fmt_pair(sp_a, sp_r, unit="s")
        return f"arrivals {arr_pair}  span {span_pair}"
    span_pair = _fmt_pair(sp_a, sp_r)
    return f"arrivals={arr_pair} span_s={span_pair}"


def _fmt_flip_inflight(value: Any) -> str:
    """Format the in-flight role-flip indicator for display."""
    if value is None or value is False:
        return "none"
    if value is True:
        return "active"
    if isinstance(value, Mapping):
        active = [f"{key}={count}" for key, count in value.items() if count]
        return ", ".join(active) if active else "none"
    return str(value)


def render_explanation(document: Mapping[str, Any], *, file: TextIO | None = None) -> None:
    """Print an explanation snapshot as Rich tables on terminals or plain text on pipes."""
    console = interactive_console(file=file)
    if console is not None:
        _render_rich(console, document)
        return
    stream = file
    split = document["split"]
    floors = document["floors"]
    ha = document["ha"]
    lines = [
        f"narwhal fleet explain  {document['router']} ({document['target']})",
        f"Split: {split['prefill']}P:{split['decode']}D   "
        f"floors: min_prefill={floors['min_prefill']} min_decode={floors['min_decode']}   "
        f"lease epoch={ha['epoch']} role={ha['role']}",
    ]
    scoring = document.get("scoring")
    if not scoring:
        lines.append("No controller decision recorded yet.")
    else:
        lines.append(
            f"Decision: {scoring['result']} ({scoring['current_split'] or '-'} -> "
            f"{scoring['candidate_split'] or '-'}, by {scoring['by'] or '-'})"
        )
        if scoring.get("reason"):
            lines.append(f"Reason: {scoring['reason']}")
        lines.append(
            f"Projected TTFT: {_fmt_s(scoring['projected_ttft_s'])} -> "
            f"{_fmt_s(scoring['candidate_projected_ttft_s'])} "
            f"(improvement {_fmt_s(scoring['projected_ttft_improvement_s'])})"
        )
        lines.append(
            f"Decode ratio: {_fmt_pct(scoring['current_decode_ratio'])} -> "
            f"{_fmt_pct(scoring['candidate_decode_ratio'])}"
        )
    ev = document["evidence"]
    lines.append(
        f"Evidence: {_fmt_demand_evidence(ev, rich=False)} "
        f"blocked_gate={ev['evidence_blocked_gate'] or 'none'}"
    )
    guards = document["guards"]
    lines.append(
        f"Guards: decode_capacity={_fmt_guard(guards['decode_capacity_safe'])} "
        f"role_floors={_fmt_guard(guards['role_floors_safe'])} "
        f"source_pressure={_fmt_guard(guards['source_pressure_safe'])} "
        f"flip_inflight={_fmt_flip_inflight(guards['flip_inflight'])}"
    )
    flips = document.get("recent_flips") or []
    if flips:
        lines.append("Recent flips:")
        lines.extend(f"  {flip.get('iid')} -> {flip.get('to')}" for flip in flips)
    text = "\n".join(lines) + "\n"
    if stream is not None:
        stream.write(text)
    else:
        print(text, end="")


def _render_rich(console: Any, document: Mapping[str, Any]) -> None:
    """Render the explanation snapshot as Rich panels and tables."""
    muted = bool(console.no_color)
    split = document["split"]
    floors = document["floors"]
    ha = document["ha"]
    header = Text.assemble(
        (document["router"], "" if muted else "bold blue"),
        f"   {split['prefill']}P:{split['decode']}D   ",
        (
            f"floors P>={floors['min_prefill']} D>={floors['min_decode']}   "
            f"lease epoch {ha['epoch']}",
            "" if muted else "dim",
        ),
    )
    scoring = document.get("scoring")
    if not scoring:
        body: Any = Text("No controller decision recorded yet.", style="" if muted else "dim")
    else:
        table = Table(box=box.SIMPLE_HEAD, pad_edge=False, expand=True)
        table.add_column("Field", no_wrap=True)
        table.add_column("Value", overflow="fold")
        result_label = str(scoring["result"] or "unknown").upper()
        result_color = (
            "green" if scoring.get("applied") else "yellow" if result_label == "HELD" else "red"
        )
        table.add_row("Result", Text(*chip(result_label, result_color, no_color=muted)))
        table.add_row(
            "Split change",
            f"{scoring['current_split'] or '-'} -> {scoring['candidate_split'] or '-'} "
            f"(by {scoring['by'] or '-'})",
        )
        if scoring.get("reason"):
            table.add_row("Reason", str(scoring["reason"]))
        table.add_row(
            "Projected TTFT",
            f"{_fmt_s(scoring['projected_ttft_s'])} -> "
            f"{_fmt_s(scoring['candidate_projected_ttft_s'])} "
            f"(delta {_fmt_s(scoring['projected_ttft_improvement_s'])})",
        )
        table.add_row(
            "Decode ratio",
            f"{_fmt_pct(scoring['current_decode_ratio'])} -> "
            f"{_fmt_pct(scoring['candidate_decode_ratio'])}",
        )
        body = table
    ev = document["evidence"]
    guards = document["guards"]
    guard_table = Table(title="Evidence & Guards", title_justify="left", box=box.SIMPLE_HEAD)
    guard_table.add_column("Check", no_wrap=True)
    guard_table.add_column("State", no_wrap=True)
    demand_text = _fmt_demand_evidence(ev, rich=True)
    guard_table.add_row(
        "Demand evidence",
        Text(demand_text, style="dim" if (not muted and demand_text == "no samples yet") else ""),
    )
    for label, key in (
        ("decode_capacity_safe", "decode_capacity_safe"),
        ("role_floors_safe", "role_floors_safe"),
        ("source_pressure_safe", "source_pressure_safe"),
    ):
        state = _fmt_guard(guards[key])
        color = "green" if state == "pass" else "red" if state == "blocked" else "dim"
        guard_table.add_row(label, Text(state, style="" if muted else color))
    guard_table.add_row("evidence_blocked_gate", str(guards["evidence_blocked_gate"] or "none"))
    guard_table.add_row("flip_inflight", _fmt_flip_inflight(guards["flip_inflight"]))
    console.print(Panel(header, title="narwhal fleet explain", border_style="blue"))
    console.print(body)
    console.print(guard_table)
    flips = document.get("recent_flips") or []
    if flips:
        ft = Table(title="Recent Flips", title_justify="left", box=box.SIMPLE_HEAD)
        ft.add_column("Engine", no_wrap=True)
        ft.add_column("Target Role", no_wrap=True)
        for flip in flips:
            ft.add_row(str(flip.get("iid") or "-"), str(flip.get("to") or "-"))
        console.print(ft)
