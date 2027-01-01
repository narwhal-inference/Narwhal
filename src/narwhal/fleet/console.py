"""Single-panel tabbed terminal console for `narwhal fleet console` over a shared session."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import math
import os
import subprocess
import sys
import textwrap
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

import httpx
from rich import box
from rich.cells import cell_len
from rich.console import (
    Console,
    ConsoleOptions,
    Group,
    OverflowMethod,
    RenderableType,
    RenderResult,
)
from rich.live import Live
from rich.measure import Measurement
from rich.panel import Panel
from rich.progress_bar import ProgressBar
from rich.table import Table
from rich.text import Text

from .. import command_results as results
from ..cli_support import failure, positive_seconds
from ..deployment import logs as deploy_logs
from ..deployment.kubernetes.objects import HAPROXY, HAPROXY_PORT, ROUTER_PODS
from ..dev import ask as dev_ask
from ..dev import watch as dev_watch
from ..logo import SMALL, art
from ..observability import journal_cli
from ..redaction import Redactor
from ..runtime.control_token import ROUTER_TOKEN_ENV, headers, read_token
from ..terminal.ask_stream import (
    TurnRecord,
    format_cache_share,
    render_reasoning_block,
)
from ..terminal.console import (
    DARK_THEME,
    NO_COLOR_THEME,
    NarwhalTheme,
    active_theme,
    chip,
    no_color_active,
    split_pills,
)
from ..terminal.keys import (
    RESIZE_KEY,
    KeyReader,
    PosixKeyReader,
    RawTerminal,
    paste_text,
)
from . import ask as fleet_ask
from . import cli as fleet_cli
from . import explain as fleet_explain
from .routers import RouterClient
from .watch import READ_SECONDS, Reader, enrich_state_with_run_stores

DESCRIPTION = (
    "Open a single-panel tabbed operator console (Watch, Explain, Logs, Journal, and Ask) "
    "over one shared fleet connection."
)
TABS: tuple[tuple[str, str], ...] = (
    ("1", "Watch"),
    ("2", "Explain"),
    ("3", "Logs"),
    ("4", "Journal"),
    ("5", "Ask"),
)
KEY_POLL_S = 0.1
DEFAULT_TAIL = 50
DEFAULT_MAX_TOKENS = 128
MAX_BUFFER_CHARS = 4096
CTRL_C = "\x03"
CTRL_O = "\x0f"


def sanitize_paste(raw: str) -> str:
    """Normalize pasted newlines or tabs to spaces and strip terminal control bytes."""
    chars: list[str] = []
    for ch in raw.replace("\r\n", "\n"):
        code = ord(ch)
        if ch in ("\r", "\n", "\t"):
            chars.append(" ")
        elif code >= 0x20 and not (0x7F <= code <= 0x9F):
            chars.append(ch)
    return "".join(chars)


@dataclass
class InlineEditor:
    """Single-line `cell_len`-aware editable buffer with cursor movement and history."""

    text: str = ""
    cursor: int = 0
    history: list[str] = field(default_factory=list)
    _history_idx: int = 0
    _draft: str = ""

    def clear(self) -> None:
        """Reset buffer text, cursor offset, and history pointer."""
        self.text = ""
        self.cursor = 0
        self._history_idx = len(self.history)
        self._draft = ""

    def set_text(self, value: str) -> None:
        """Replace buffer contents with `value` and place the cursor at the end."""
        self.text = value[:MAX_BUFFER_CHARS]
        self.cursor = len(self.text)

    def insert(self, fragment: str) -> None:
        """Insert sanitized `fragment` at the current cursor position."""
        clean = sanitize_paste(fragment)
        if not clean or len(self.text) >= MAX_BUFFER_CHARS:
            return
        allowed = clean[: MAX_BUFFER_CHARS - len(self.text)]
        self.text = self.text[: self.cursor] + allowed + self.text[self.cursor :]
        self.cursor += len(allowed)

    def record_submission(self, submitted: str) -> None:
        """Append `submitted` to history and reset the active buffer."""
        if submitted and (not self.history or self.history[-1] != submitted):
            self.history.append(submitted)
        self.clear()

    def handle_key(self, key: str, *, allow_history: bool = False) -> None:
        """Apply one editing or cursor navigation key token to the buffer."""
        pasted = paste_text(key)
        if pasted is not None:
            self.insert(pasted)
            return
        if key in ("LEFT", "\x02"):
            self.cursor = max(0, self.cursor - 1)
            return
        if key in ("RIGHT", "\x06"):
            self.cursor = min(len(self.text), self.cursor + 1)
            return
        if key in ("HOME", "\x01"):
            self.cursor = 0
            return
        if key in ("END", "\x05"):
            self.cursor = len(self.text)
            return
        if key == "BACKSPACE":
            if self.cursor > 0:
                self.text = self.text[: self.cursor - 1] + self.text[self.cursor :]
                self.cursor -= 1
            return
        if key in ("DELETE", "\x04"):
            if self.cursor < len(self.text):
                self.text = self.text[: self.cursor] + self.text[self.cursor + 1 :]
            return
        if key == "\x15":
            self.text = self.text[self.cursor :]
            self.cursor = 0
            return
        if key == "\x0b":
            self.text = self.text[: self.cursor]
            return
        if key == "\x17":
            if self.cursor > 0:
                before = self.text[: self.cursor]
                after = self.text[self.cursor :]
                idx = len(before)
                while idx > 0 and before[idx - 1].isspace():
                    idx -= 1
                while idx > 0 and not before[idx - 1].isspace():
                    idx -= 1
                self.text = before[:idx] + after
                self.cursor = idx
            return
        if allow_history and key == "UP":
            if self._history_idx > 0:
                if self._history_idx == len(self.history):
                    self._draft = self.text
                self._history_idx -= 1
                self.set_text(self.history[self._history_idx])
            return
        if allow_history and key == "DOWN":
            if self._history_idx < len(self.history):
                self._history_idx += 1
                if self._history_idx == len(self.history):
                    self.set_text(self._draft)
                else:
                    self.set_text(self.history[self._history_idx])
            return
        if len(key) == 1 and ord(key) >= 0x20 and not (0x7F <= ord(key) <= 0x9F):
            self.insert(key)

    def render_line(
        self,
        *,
        prefix: str,
        prefix_style: str,
        placeholder: str,
        max_cells: int,
        theme: NarwhalTheme,
        muted: bool,
        ascii_only: bool,
        active: bool = True,
    ) -> Text:
        """Render a single-line `cell_len`-bounded view of the buffer and cursor."""
        caret = "_" if ascii_only else "▏"
        line = Text(no_wrap=True, overflow="crop")
        line.append(prefix, style="" if muted else prefix_style)
        budget = max(8, max_cells - cell_len(prefix) - 2)
        if not self.text:
            if active:
                line.append(caret, style="" if muted else theme.info)
            if placeholder:
                line.append(placeholder, style="" if muted else theme.muted)
            return line

        cur = max(0, min(self.cursor, len(self.text)))
        start = cur
        end = cur
        used = cell_len(self.text[cur]) if cur < len(self.text) else 1
        while start > 0 or end < len(self.text):
            grew = False
            if start > 0:
                ch_w = max(1, cell_len(self.text[start - 1]))
                if used + ch_w <= budget:
                    start -= 1
                    used += ch_w
                    grew = True
            if end < len(self.text):
                ch_w = max(1, cell_len(self.text[end]))
                if used + ch_w <= budget:
                    end += 1
                    used += ch_w
                    grew = True
            if not grew:
                break

        before = self.text[start:cur]
        text_st = "" if muted else theme.strong
        if start > 0:
            line.append("…" if not ascii_only else "<", style="" if muted else theme.muted)
        if before:
            line.append(before, style=text_st)
        if active:
            if cur < end:
                cur_ch = self.text[cur]
                after = self.text[cur + 1 : end]
                if muted:
                    line.append(caret)
                    line.append(cur_ch)
                else:
                    line.append(cur_ch, style=f"reverse {theme.info}".strip())
                if after:
                    line.append(after, style=text_st)
            else:
                line.append(caret, style="" if muted else theme.info)
        else:
            rest = self.text[cur:end]
            if rest:
                line.append(rest, style=text_st)
        if end < len(self.text):
            line.append("…" if not ascii_only else ">", style="" if muted else theme.muted)
        return line


class _HairlineRule:
    """Borderless horizontal rule spanning `options.max_width` with zero corner glyphs."""

    def __init__(self, *, style: str = "", ascii_only: bool = False) -> None:
        """Store rule style and ASCII fallback mode."""
        self.style = style
        self.ascii_only = ascii_only

    def __rich_measure__(self, console: Console, options: ConsoleOptions) -> Measurement:
        """Report flexible horizontal width from 4 cells up to `options.max_width`."""
        _ = console
        return Measurement(min(4, options.max_width), options.max_width)

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        """Render a single line of `─` or `-` across `options.max_width`."""
        width = max(1, options.max_width)
        glyph = "-" if (self.ascii_only or console.options.ascii_only) else "─"
        yield Text(glyph * width, style="" if console.no_color else self.style, no_wrap=True)


@dataclass
class AskExchange:
    """Completed or in-flight prompt exchange rendered inside Tab 5 (`Ask`)."""

    prompt: str
    turn: TurnRecord = field(default_factory=TurnRecord)
    result: dict[str, Any] | None = None
    error: str | None = None
    active: bool = False


@dataclass
class ConsoleSession:
    """Shared connection callbacks reused across Watch, Explain, Logs, Journal, and Ask."""

    target: str
    router: Callable[[], str]
    fetch_watch: Callable[[], tuple[dict[str, Any], str]]
    fetch_logs: Callable[[int], tuple[list[deploy_logs.LogLine], str | None]]
    fetch_journal: Callable[[int], dict[str, Any]]
    send_ask: Callable[
        [
            list[dict[str, str]],
            int,
            Callable[[str], None] | None,
            Callable[[str], None] | None,
        ],
        dict[str, Any],
    ]
    model: str | None = None
    instance: Path | None = None
    slots: int | None = None
    interval: float = 1.0
    ttft_slo_s: float | None = None
    tpot_slo_s: float | None = None
    sample_clock: Callable[[], float | None] | None = None


def add_console_parser(
    subparsers: Any,
    *,
    parser_cls: type[argparse.ArgumentParser] | None = None,
) -> argparse.ArgumentParser:
    """Register the `narwhal fleet console` subparser on `subparsers`."""
    saved_cls = getattr(subparsers, "_parser_class", None)
    if parser_cls is not None and saved_cls is not None:
        subparsers._parser_class = parser_cls
    try:
        verb: argparse.ArgumentParser = subparsers.add_parser(
            "console",
            help=DESCRIPTION.removesuffix("."),
            description=DESCRIPTION,
        )
    finally:
        if parser_cls is not None and saved_cls is not None:
            subparsers._parser_class = saved_cls
    results.add_format(verb)
    verb.add_argument(
        "--target",
        choices=("ssh", "kubernetes", "local"),
        default=None,
        help="deployment target: ssh, kubernetes, or local (default: workspace target or ssh)",
    )
    verb.add_argument(
        "--fleet",
        type=Path,
        metavar="FILE",
        help="fleet manifest for narwhal deploy "
        "(default: narwhal-fleet.yaml without --router, --namespace, or --run)",
    )
    verb.add_argument(
        "--run",
        type=Path,
        help="deploy run directory with the loaded fleet manifest and action log",
    )
    verb.add_argument(
        "--router",
        type=fleet_cli._router,
        action="append",
        default=[],
        metavar="URL",
        help="direct router base URL on SSH hosts, overriding fleet-file routers",
    )
    verb.add_argument(
        "--namespace",
        metavar="NAME",
        help="Kubernetes namespace for --target kubernetes",
    )
    verb.add_argument(
        "--interval",
        type=positive_seconds,
        default=1.0,
        metavar="SECONDS",
        help="seconds between live refreshes (default: %(default)s)",
    )
    verb.add_argument(
        "--tail",
        type=int,
        default=DEFAULT_TAIL,
        metavar="N",
        help="number of trailing log or journal rows to display (default: %(default)s)",
    )
    verb.add_argument(
        "--max-tokens",
        type=int,
        default=DEFAULT_MAX_TOKENS,
        metavar="N",
        help="maximum output tokens per Ask prompt (default: %(default)s)",
    )
    verb.add_argument(
        "--timeout",
        type=positive_seconds,
        default=None,
        metavar="SECONDS",
        help=f"seconds allowed for each router request (default: {fleet_cli.TIMEOUT_SECONDS:g})",
    )
    return verb


def _load_env_from_fleet(args: argparse.Namespace, env: Mapping[str, str]) -> dict[str, str]:
    """Load deployment variables from `--fleet` using `env`, or return `{}` when unset."""
    from ..deployment.spec import fleet_spec
    from ..deployment.spec.inputs import InputError

    if args.fleet is None:
        return {}
    try:
        return fleet_spec.load(args.fleet, target=args.target, environ=env).env
    except InputError as error:
        problems = [fleet_spec.terms(problem) for problem in error.problems]
        raise ValueError(f"{args.fleet}: " + "; ".join(problems)) from None


def _resolve_control_token(
    args: argparse.Namespace,
    loaded: Mapping[str, str],
    env: Mapping[str, str],
) -> str:
    """Resolve the router control token from loaded fleet secrets or `env`."""
    token = loaded.get(ROUTER_TOKEN_ENV) if args.fleet is not None else None
    if token is None:
        token = env.get(ROUTER_TOKEN_ENV, "")
    return read_token({ROUTER_TOKEN_ENV: token})


def read_local_journal_snapshot(directory: Path | None, tail: int) -> dict[str, Any]:
    """Read a journal summary and tail rows from `directory` when `journal.jsonl` is accessible."""
    if directory is not None:
        try:
            jpath = journal_cli.resolve_journal(None, directory)
            summary = journal_cli.summarize(jpath)
            rows, _ = journal_cli.tail_journal(jpath, limit=tail, follow=False)
            return {
                "mode": "file",
                "summary": summary,
                "rows": rows,
                "note": None,
            }
        except (FileNotFoundError, OSError, ValueError):
            pass
    return {
        "mode": "fallback",
        "summary": None,
        "rows": [],
        "note": (
            f"No journal.jsonl under {directory}. Showing live router telemetry."
            if directory is not None
            else "Remote request journal is not mounted locally. Showing live router telemetry."
        ),
    }


@contextlib.contextmanager
def open_console_session(
    args: argparse.Namespace,
    environ: Mapping[str, str] | None = None,
) -> Iterator[ConsoleSession]:
    """Open one persistent local, SSH, or Kubernetes connection shared across all five tabs."""
    from ..deployment.kubernetes import cli as kubernetes_cli
    from ..deployment.spec import fleet_spec

    env: Mapping[str, str] = os.environ if environ is None else environ
    raw_tail = getattr(args, "tail", None)
    tail = DEFAULT_TAIL if raw_tail is None else int(raw_tail)
    raw_max_tokens = getattr(args, "max_tokens", None)
    max_tokens = DEFAULT_MAX_TOKENS if raw_max_tokens is None else int(raw_max_tokens)
    interval = float(getattr(args, "interval", 1.0) or 1.0)
    if tail < 1:
        raise ValueError("--tail must be at least 1")
    if max_tokens < 1:
        raise ValueError("--max-tokens must be positive")

    args.action = "console"
    fleet_cli._check(args)
    timeout = float(getattr(args, "timeout", None) or fleet_cli.TIMEOUT_SECONDS)

    if args.target == "local":
        config, token, _ = fleet_cli._local_state(args.run)
        root = args.run.resolve()
        router_url = str(config["router_url"]).rstrip("/")
        ctx = dev_watch.local_context(root, config, interval)
        extra_secrets = deploy_logs.local_secrets(root)
        redactor = deploy_logs.build_redactor(env, extra_secrets=extra_secrets)
        with httpx.Client(
            timeout=dev_watch.FETCH_TIMEOUT_S,
            trust_env=False,
            headers=headers(token),
        ) as http_client:

            def fetch_local_watch() -> tuple[dict[str, Any], str]:
                st_resp = http_client.get(router_url + "/narwhal/state")
                st_resp.raise_for_status()
                m_resp = http_client.get(router_url + "/metrics")
                m_resp.raise_for_status()
                payload = st_resp.json()
                if not isinstance(payload, dict):
                    raise ValueError(
                        f"router {router_url} returned a non-object /narwhal/state response"
                    )
                return payload, m_resp.text

            def fetch_local_logs(limit: int) -> tuple[list[deploy_logs.LogLine], str | None]:
                lines = deploy_logs.read_local_logs(
                    root,
                    redactor,
                    targets=("all",),
                    tail=limit,
                    follow=False,
                )
                return lines, None

            def send_local_ask(
                messages: list[dict[str, str]],
                limit_tokens: int,
                on_text: Callable[[str], None] | None,
                on_reasoning: Callable[[str], None] | None,
            ) -> dict[str, Any]:
                kw: dict[str, Any] = {"messages": messages}
                if on_reasoning is not None:
                    kw["on_reasoning"] = on_reasoning
                return dev_ask.run(root, max_tokens=limit_tokens, on_text=on_text, **kw)

            yield ConsoleSession(
                target="local",
                router=lambda: router_url,
                fetch_watch=fetch_local_watch,
                fetch_logs=fetch_local_logs,
                fetch_journal=lambda limit: read_local_journal_snapshot(root, limit),
                send_ask=send_local_ask,
                model=ctx.model,
                instance=root,
                slots=ctx.slots,
                interval=interval,
                ttft_slo_s=ctx.ttft_slo_s,
                tpot_slo_s=ctx.tpot_slo_s,
            )
        return

    directory = None if args.run is None else args.run.resolve()
    if args.target == "kubernetes":
        session, namespace, loaded = fleet_cli._kubernetes_session(args)
        ns = str(namespace or fleet_cli._explain_namespace(args))
        merged_k8s = {**env, **loaded}
        redactor = deploy_logs.build_redactor(merged_k8s)
        api_map = fleet_ask.api_headers_from(merged_k8s)
        control_k8s: dict[str, str] | None = None
        with contextlib.suppress(ValueError):
            control_k8s = headers(_resolve_control_token(args, loaded, env))
        if control_k8s is None:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                k8s_tok = fleet_explain.read_k8s_router_token(ns, environ=merged_k8s)
                if k8s_tok:
                    control_k8s = {fleet_ask.CONTROL_HEADER: k8s_tok}

        with contextlib.ExitStack() as stack:
            k8s_reader = stack.enter_context(
                kubernetes_cli.KubernetesWatchReader(
                    session,
                    interval_s=interval,
                    once=False,
                    timeout_s=timeout,
                )
            )
            shared_forward_url: list[str | None] = [None]
            cached_k8s_model: list[str | None] = [loaded.get("NARWHAL_ENGINE_MODEL_NAME")]

            def ensure_k8s_forward() -> str:
                if shared_forward_url[0] is not None:
                    return shared_forward_url[0]
                last_err: Exception | None = None
                for target in (f"svc/{HAPROXY}", *ROUTER_PODS):
                    try:
                        url = stack.enter_context(
                            fleet_explain.kubernetes_port_forward(ns, target, HAPROXY_PORT)
                        )
                        shared_forward_url[0] = url
                        return url
                    except (OSError, TimeoutError) as exc:
                        last_err = exc
                raise RuntimeError(f"cannot port-forward to router in namespace {ns}: {last_err}")

            def fetch_k8s_logs(limit: int) -> tuple[list[deploy_logs.LogLine], str | None]:
                lines = deploy_logs.read_kubernetes_logs(
                    ns,
                    redactor,
                    targets=("all",),
                    tail=limit,
                    follow=False,
                    environ=merged_k8s,
                )
                return lines, None

            def send_k8s_ask(
                messages: list[dict[str, str]],
                limit_tokens: int,
                on_text: Callable[[str], None] | None,
                on_reasoning: Callable[[str], None] | None,
            ) -> dict[str, Any]:
                url = ensure_k8s_forward()
                kw: dict[str, Any] = {
                    "messages": messages,
                    "max_tokens": limit_tokens,
                    "model": cached_k8s_model[0],
                    "timeout_s": timeout,
                    "api_headers": api_map,
                    "control_headers": control_k8s,
                    "on_text": on_text,
                    "require_ready": True,
                }
                if on_reasoning is not None:
                    kw["on_reasoning"] = on_reasoning
                res = asyncio.run(fleet_ask.ask_remote([url], **kw))
                if isinstance(res.get("model"), str) and res["model"]:
                    cached_k8s_model[0] = str(res["model"])
                return res

            yield ConsoleSession(
                target="kubernetes",
                router=lambda: k8s_reader.url,
                fetch_watch=lambda: k8s_reader.fetch(k8s_reader.url),
                fetch_logs=fetch_k8s_logs,
                fetch_journal=lambda limit: read_local_journal_snapshot(directory, limit),
                send_ask=send_k8s_ask,
                model=loaded.get("NARWHAL_ENGINE_MODEL_NAME"),
                instance=directory or args.fleet,
                interval=interval,
                sample_clock=lambda: k8s_reader.sample_at,
            )
        return

    loaded = _load_env_from_fleet(args, env)
    token = _resolve_control_token(args, loaded, env)
    urls = fleet_cli._urls(args, loaded)
    merged_ssh = {**env, **loaded}
    redactor = deploy_logs.build_redactor(merged_ssh)
    api_map = fleet_ask.api_headers_from(merged_ssh)
    control_map = headers(token)
    cached_ssh_model: list[str | None] = [loaded.get("NARWHAL_ENGINE_MODEL_NAME")]

    with contextlib.ExitStack() as stack:
        sockets: Mapping[str, Path] | None = None
        check_fn: Callable[[], None] | None = None
        if not args.router:
            forward_env = {**fleet_spec.workstation(env), **loaded}
            reach = stack.enter_context(
                fleet_cli.forwarded(forward_env, fleet_cli._logs(directory))
            )
            sockets, check_fn = reach.sockets, reach.check
        client = RouterClient(
            urls,
            timeout_s=READ_SECONDS,
            headers=control_map,
            sockets=sockets,
            one_fleet=bool(args.router),
        )
        reader = stack.enter_context(Reader(client, check=check_fn))

        def fetch_ssh_logs(limit: int) -> tuple[list[deploy_logs.LogLine], str | None]:
            if directory is None:
                return ([], "Pass --run DIR to stream remote container logs over SSH.")
            entries = deploy_logs.resolve_ssh_entries(directory, merged_ssh, targets=("all",))
            if not entries:
                lines = deploy_logs.read_local_logs(
                    directory,
                    redactor,
                    targets=("all",),
                    tail=limit,
                    follow=False,
                )
                return lines, None
            lines = deploy_logs.read_ssh_container_logs(
                entries,
                redactor,
                known_hosts=loaded.get("NARWHAL_SSH_KNOWN_HOSTS"),
                jump=loaded.get("NARWHAL_SSH_JUMP"),
                tail=limit,
                follow=False,
            )
            return lines, None

        def send_ssh_ask(
            messages: list[dict[str, str]],
            limit_tokens: int,
            on_text: Callable[[str], None] | None,
            on_reasoning: Callable[[str], None] | None,
        ) -> dict[str, Any]:
            kw: dict[str, Any] = {"messages": messages}
            if sockets is not None:
                kw["sockets"] = sockets
            if on_reasoning is not None:
                kw["on_reasoning"] = on_reasoning
            res = asyncio.run(
                fleet_ask.ask_remote(
                    urls,
                    max_tokens=limit_tokens,
                    model=cached_ssh_model[0],
                    timeout_s=timeout,
                    api_headers=api_map,
                    control_headers=control_map,
                    on_text=on_text,
                    **kw,
                )
            )
            if isinstance(res.get("model"), str) and res["model"]:
                cached_ssh_model[0] = str(res["model"])
            return res

        def fetch_ssh_watch() -> tuple[dict[str, Any], str]:
            state, metrics = reader.fetch(reader.url)
            return enrich_state_with_run_stores(state, directory), metrics

        yield ConsoleSession(
            target="ssh",
            router=lambda: reader.url,
            fetch_watch=fetch_ssh_watch,
            fetch_logs=fetch_ssh_logs,
            fetch_journal=lambda limit: read_local_journal_snapshot(directory, limit),
            send_ask=send_ssh_ask,
            model=loaded.get("NARWHAL_ENGINE_MODEL_NAME"),
            instance=directory or args.fleet,
            interval=interval,
        )


def _fmt_latency(value: float | None) -> str:
    """Format a latency in seconds as compact milliseconds or seconds, or `'-'`."""
    if value is None or not math.isfinite(value):
        return "-"
    return f"{value * 1000:.0f}ms" if value < 1 else f"{value:.2f}s"


def _fmt_rate(value: float | None) -> str:
    """Format a throughput rate to one decimal place with thousands separators, or `'-'`."""
    if value is None or not math.isfinite(value):
        return "-"
    return f"{value:,.1f}"


def _fmt_pct_ratio(value: Any) -> str:
    """Format a `[0, 1]` ratio as a percentage string, or `'-'`."""
    if isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value):
        return f"{float(value) * 100:.1f}%"
    return "-"


class FleetConsole:
    """Interactive single-panel tabbed TUI controller over one `ConsoleSession`."""

    def __init__(
        self,
        session: ConsoleSession,
        *,
        tail: int = DEFAULT_TAIL,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        console: Console | None = None,
        out: TextIO | None = None,
        stdin: TextIO | None = None,
        keys: KeyReader | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        theme: NarwhalTheme | None = None,
        no_color: bool | None = None,
    ) -> None:
        """Initialize tab state, rolling watch window, log/journal caches, and Ask composer."""
        self.session = session
        self.tail = max(1, tail)
        self.max_tokens = max(1, max_tokens)
        self._out = sys.stdout if out is None else out
        self._stdin = sys.stdin if stdin is None else stdin
        self._keys = keys
        self._clock = clock
        self._sleep = sleep
        self._explicit_theme = theme
        self._explicit_no_color = no_color
        muted = (
            bool(no_color)
            if no_color is not None
            else (theme.no_color if theme is not None else no_color_active())
        )
        self.console = (
            Console(
                file=self._out,
                force_terminal=True,
                highlight=False,
                markup=False,
                no_color=muted,
                color_system=None if muted else "auto",
            )
            if console is None
            else console
        )

        self.active_tab = 0
        self.window_index = dev_watch.WINDOW_CHOICES.index(dev_watch.WINDOW_S)
        self.selected_engine_id: str | None = None
        self.filter_query = ""
        self.palette_active = False
        self.palette_editor = InlineEditor()
        self.status_notice: str | None = None
        self._typeahead: deque[str] = deque()

        self._samples: deque[dev_watch.Sample] = deque()
        self._history: deque[dict[str, Any]] = deque(maxlen=dev_watch.TREND_FRAMES - 1)
        self.shown: dict[str, Any] = {
            "status": "observed",
            "engines": [],
            "engine_detail": {},
            "ttft_s": {"p50": None, "p95": None},
            "tpot_s": {"p50": None, "p95": None},
            "slo": None,
            "requests_per_second": None,
            "output_tokens_per_second": None,
            "served": 0,
            "failed": 0,
            "unserved": 0,
            "slo_attainment": None,
            "ha": None,
            "role_switches": 0,
            "recent_switches": [],
            "controller": None,
            "controller_detail": None,
            "window_s": None,
        }
        self.latest_state: dict[str, Any] = {}
        self.current_router = session.router() or "-"
        self.watch_error: str | None = None
        self._prev_roles: dict[str, str | None] = {}
        self._switched: set[str] = set()
        self._switch_stamps: deque[float] = deque(maxlen=dev_watch.RECENT_SWITCHES)
        self._counted_switches: int | None = None
        self._switch_ages: list[float | None] = []

        self.logs: list[deploy_logs.LogLine] = []
        self.logs_note: str | None = None
        self.logs_loaded = False
        self.log_scroll = 0

        self.journal_data: dict[str, Any] | None = None
        self.journal_loaded = False
        self.journal_scroll = 0

        self.ask_composing = False
        self.ask_editor = InlineEditor()
        self.ask_chat_history: list[dict[str, str]] = []
        self.ask_exchanges: list[AskExchange] = []
        self.ask_reasoning_expanded = False

        self._redactor = Redactor()
        self._should_quit = False
        self._live: Live | None = None

    def _resolved_theme(
        self,
        *,
        render_console_obj: Console | None = None,
    ) -> tuple[NarwhalTheme, bool]:
        """Resolve `(palette, muted)` for the active or target rendering `Console`."""
        target_console = self.console if render_console_obj is None else render_console_obj
        muted = (
            bool(self._explicit_no_color)
            if self._explicit_no_color is not None
            else bool(
                target_console.no_color
                or (self._explicit_theme.no_color if self._explicit_theme is not None else False)
                or no_color_active()
            )
        )
        if muted:
            return NO_COLOR_THEME, True
        base = active_theme() if self._explicit_theme is None else self._explicit_theme
        palette = DARK_THEME if base.no_color else base
        return palette, False

    def _watch_context(self) -> dev_watch.Context:
        """Build the `dev_watch.Context` matching the active router and SLO targets."""
        return dev_watch.Context(
            instance=self.session.instance,
            router=self.current_router,
            model=self.session.model,
            slots=self.session.slots,
            interval=self.session.interval,
            ttft_slo_s=self.session.ttft_slo_s,
            tpot_slo_s=self.session.tpot_slo_s,
        )

    def _filtered_engines(self) -> list[dict[str, Any]]:
        """Return observed engines matching `self.filter_query`."""
        engines = list(self.shown.get("engines") or [])
        return dev_watch._filter_engines(engines, self.filter_query)

    def _sync_selected_engine(self) -> dict[str, Any] | None:
        """Ensure `selected_engine_id` points to a valid engine and return its summary dict."""
        engines = self._filtered_engines() or list(self.shown.get("engines") or [])
        if not engines:
            return None
        if self.selected_engine_id is not None:
            for item in engines:
                if item.get("iid") == self.selected_engine_id:
                    return item
        self.selected_engine_id = str(engines[0]["iid"])
        return engines[0]

    def _move_selected_engine(self, delta: int) -> None:
        """Advance or retreat the selected-engine cursor by `delta` rows."""
        engines = self._filtered_engines() or list(self.shown.get("engines") or [])
        if not engines:
            return
        ids = [str(item["iid"]) for item in engines]
        current_idx = ids.index(self.selected_engine_id) if self.selected_engine_id in ids else 0
        next_idx = max(0, min(len(ids) - 1, current_idx + delta))
        self.selected_engine_id = ids[next_idx]

    def poll_watch(self) -> None:
        """Fetch one state and metrics sample over the shared session and update Watch state."""
        active_window_s = dev_watch.WINDOW_CHOICES[self.window_index]
        try:
            at = self._clock()
            state, metrics = self.session.fetch_watch()
            if self.session.sample_clock is not None:
                scraped = self.session.sample_clock()
                if scraped is not None:
                    at = float(scraped)
            router = self.session.router() or self.current_router
            sample = dev_watch.parse(at, state, metrics, router)
            self.current_router = router
            self.latest_state = state
            self.watch_error = None
            if self._samples and dev_watch.restarted(self._samples[-1], sample):
                self._samples.clear()
                self._history.clear()
                self._switch_stamps.clear()
                self._counted_switches = None
            self._samples.append(sample)
            while (
                len(self._samples) > 2 and sample.at - self._samples[0].at > dev_watch.MAX_WINDOW_S
            ):
                self._samples.popleft()
            if self.shown.get("engines"):
                self._history.append(self.shown)
            baseline = dev_watch._baseline(self._samples, sample, active_window_s)
            self.shown = dev_watch.view(baseline, sample)
            now_roles = {eng["iid"]: eng["role"] for eng in self.shown["engines"]}
            self._switched = {
                iid for iid, role in now_roles.items() if self._prev_roles.get(iid, role) != role
            }
            self._prev_roles = now_roles
            total_sw = int(self.shown.get("role_switches") or 0)
            if self._counted_switches is not None and total_sw > self._counted_switches:
                self._switch_stamps.extend(
                    [sample.at] * min(total_sw - self._counted_switches, dev_watch.RECENT_SWITCHES)
                )
            self._counted_switches = total_sw
            recent_n = len(self.shown.get("recent_switches") or [])
            known = (
                [sample.at - stamp for stamp in list(self._switch_stamps)[-recent_n:]]
                if recent_n
                else []
            )
            self._switch_ages = [None] * (recent_n - len(known)) + list(known)
            self._sync_selected_engine()
        except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            self.watch_error = self._redactor.text(str(exc))

    def _recompute_window(self) -> None:
        """Recompute `self.shown` when the active time window changes without fetching."""
        if not self._samples:
            return
        active_window_s = dev_watch.WINDOW_CHOICES[self.window_index]
        latest = self._samples[-1]
        self.shown = dev_watch.view(
            dev_watch._baseline(self._samples, latest, active_window_s),
            latest,
        )

    def refresh_logs(self) -> None:
        """Load or refresh redacted log lines for Tab 3 (`Logs`)."""
        try:
            lines, note = self.session.fetch_logs(self.tail)
            self.logs = list(lines)
            self.logs_note = note
            self.logs_loaded = True
            self.log_scroll = max(0, len(self.logs) - 1)
        except (OSError, RuntimeError, ValueError) as exc:
            self.logs = []
            self.logs_note = self._redactor.text(f"Logs unavailable: {exc}")
            self.logs_loaded = True
            self.log_scroll = 0

    def refresh_journal(self) -> None:
        """Load or refresh request journal summary and tail rows for Tab 4 (`Journal`)."""
        try:
            self.journal_data = self.session.fetch_journal(self.tail)
            self.journal_loaded = True
            rows = (self.journal_data or {}).get("rows") or []
            self.journal_scroll = max(0, len(rows) - 1)
        except (OSError, RuntimeError, ValueError) as exc:
            self.journal_data = {
                "mode": "fallback",
                "summary": None,
                "rows": [],
                "note": self._redactor.text(f"Journal unavailable: {exc}"),
            }
            self.journal_loaded = True
            self.journal_scroll = 0

    def _switch_tab(self, index: int) -> None:
        """Activate tab `index` (`0`..`4`) and lazily populate Logs or Journal on first visit."""
        self.active_tab = index % len(TABS)
        self.status_notice = None
        if self.active_tab != 4:
            self.ask_composing = False
        if self.active_tab == 2 and not self.logs_loaded:
            self.refresh_logs()
        elif self.active_tab == 3 and not self.journal_loaded:
            self.refresh_journal()

    def _poll_key(self, reader: KeyReader, timeout_s: float) -> tuple[str | None, bool]:
        """Return buffered typeahead or read one keystroke from `reader`, checking `reader.eof`."""
        if self._typeahead:
            return self._typeahead.popleft(), False
        if getattr(reader, "eof", False):
            return None, True
        try:
            token = reader.read_key(timeout_s)
        except KeyboardInterrupt:
            return CTRL_C, False
        if getattr(reader, "eof", False):
            return None, True
        return token, False

    def _execute_palette(self, raw_input: str) -> bool:
        """Execute a `/` palette command or apply a substring filter, returning True on quit."""
        cleaned = raw_input.strip()
        if not cleaned:
            self.filter_query = ""
            self.status_notice = None
            return False
        normalized = cleaned.lstrip("/").strip()
        head, _, rest = normalized.partition(" ")
        cmd = head.lower()
        arg = rest.strip()

        tab_map = {
            "watch": 0,
            "1": 0,
            "explain": 1,
            "2": 1,
            "logs": 2,
            "log": 2,
            "3": 2,
            "journal": 3,
            "4": 3,
            "ask": 4,
            "5": 4,
        }
        if cmd in ("quit", "exit", "q") and not arg:
            return True
        if cmd in tab_map and not arg:
            self._switch_tab(tab_map[cmd])
            return False
        if cmd == "clear" and not arg:
            self.filter_query = ""
            self.status_notice = None
            return False
        if cmd == "window":
            if not arg:
                self.window_index = (self.window_index + 1) % len(dev_watch.WINDOW_CHOICES)
            else:
                labels = {
                    dev_watch._window_label(sec): idx
                    for idx, sec in enumerate(dev_watch.WINDOW_CHOICES)
                }
                if arg.lower() in labels:
                    self.window_index = labels[arg.lower()]
                else:
                    self.status_notice = "Window choices: 10s, 30s, 5m"
                    return False
            self._recompute_window()
            return False
        if cmd == "engine":
            if not arg:
                self.status_notice = "Usage: /engine <id>"
                return False
            all_engines = list(self.shown.get("engines") or [])
            needle = arg.lower()
            exact = next(
                (e for e in all_engines if str(e.get("iid") or "").lower() == needle),
                None,
            )
            partial = exact or next(
                (e for e in all_engines if needle in str(e.get("iid") or "").lower()),
                None,
            )
            if partial is not None:
                self.selected_engine_id = str(partial["iid"])
                self.status_notice = f"Selected engine {self.selected_engine_id}"
            else:
                self.status_notice = f"No engine matches '{arg}'"
            return False
        if cmd == "filter":
            self.filter_query = arg
            self._sync_selected_engine()
            return False

        self.filter_query = normalized
        self._sync_selected_engine()
        return False

    def _submit_ask_prompt(self, prompt_text: str, reader: KeyReader | None) -> None:
        """Send `prompt_text` over the shared session and stream reasoning + reply into Tab 5."""
        messages = [*self.ask_chat_history, {"role": "user", "content": prompt_text}]
        exchange = AskExchange(
            prompt=prompt_text,
            turn=TurnRecord(expanded=self.ask_reasoning_expanded),
            active=True,
        )
        self.ask_exchanges.append(exchange)
        reasoning_parts: list[str] = []
        reply_parts: list[str] = []
        reasoning_started: float | None = None
        reasoning_ended: float | None = None
        content_started = False

        stop_stream_poll = False

        def poll_stream_keys() -> None:
            nonlocal stop_stream_poll
            if reader is None or self._should_quit or stop_stream_poll:
                return
            while True:
                key, is_eof = self._poll_key(reader, 0.0)
                if is_eof:
                    self._should_quit = True
                    return
                if key is None:
                    return
                if key == RESIZE_KEY:
                    dev_watch._refresh_console_size(self.console, self._out)
                    continue
                if key == CTRL_C:
                    raise KeyboardInterrupt
                if key == CTRL_O:
                    self.ask_reasoning_expanded = not self.ask_reasoning_expanded
                    exchange.turn.expanded = self.ask_reasoning_expanded
                    continue
                self._typeahead.append(key)
                stop_stream_poll = True
                return

        def refresh_live() -> None:
            if self._live is not None:
                self._live.update(self.render_frame(), refresh=True)

        def on_reasoning(piece: str) -> None:
            nonlocal reasoning_started, reasoning_ended
            if not piece:
                return
            now = self._clock()
            if reasoning_started is None:
                reasoning_started = now
            reasoning_ended = now
            reasoning_parts.append(piece)
            exchange.turn.reasoning = "".join(reasoning_parts)
            exchange.turn.reasoning_tokens += 1
            exchange.turn.reasoning_seconds = max(0.0, now - reasoning_started)
            poll_stream_keys()
            refresh_live()

        def on_text(piece: str) -> None:
            nonlocal content_started, reasoning_ended
            if not piece:
                return
            now = self._clock()
            if not content_started:
                content_started = True
                if reasoning_started is not None:
                    reasoning_ended = now
            reply_parts.append(piece)
            exchange.turn.reply = "".join(reply_parts)
            if reasoning_started is not None and reasoning_ended is not None:
                exchange.turn.reasoning_seconds = max(0.0, reasoning_ended - reasoning_started)
            poll_stream_keys()
            refresh_live()

        try:
            result = self.session.send_ask(messages, self.max_tokens, on_text, on_reasoning)
        except KeyboardInterrupt:
            exchange.active = False
            exchange.error = "Interrupted."
            return
        except Exception as exc:
            exchange.active = False
            exchange.error = self._redactor.text(str(exc))
            return

        exchange.active = False
        exchange.result = result
        if not exchange.turn.reply and isinstance(result.get("reply"), str):
            exchange.turn.reply = str(result["reply"])
        if not exchange.turn.reasoning and isinstance(result.get("reasoning"), str):
            exchange.turn.reasoning = str(result["reasoning"])
        rep_tok = result.get("reasoning_tokens")
        if isinstance(rep_tok, int) and not isinstance(rep_tok, bool) and rep_tok > 0:
            exchange.turn.reasoning_tokens = rep_tok
        elif exchange.turn.reasoning and exchange.turn.reasoning_tokens == 0:
            exchange.turn.reasoning_tokens = max(1, len(exchange.turn.reasoning.split()))
        rep_sec = result.get("reasoning_seconds")
        if isinstance(rep_sec, int | float) and not isinstance(rep_sec, bool) and rep_sec > 0:
            exchange.turn.reasoning_seconds = float(rep_sec)
        self.ask_chat_history.append({"role": "user", "content": prompt_text})
        self.ask_chat_history.append({"role": "assistant", "content": exchange.turn.reply})

    def handle_key(self, key: str, reader: KeyReader | None = None) -> bool:
        """Process one keystroke in the active input mode and return True to quit."""
        if key == CTRL_C:
            return True
        if key == RESIZE_KEY:
            dev_watch._refresh_console_size(self.console, self._out)
            return False

        if self.palette_active:
            if key == "ESC":
                self.palette_active = False
                self.palette_editor.clear()
                return False
            if key == "ENTER":
                submitted = self.palette_editor.text
                self.palette_active = False
                self.palette_editor.record_submission(submitted.strip())
                return self._execute_palette(submitted)
            if key == "BACKSPACE" and not self.palette_editor.text:
                self.palette_active = False
                return False
            self.palette_editor.handle_key(key, allow_history=True)
            return False

        if self.active_tab == 4 and self.ask_composing:
            if key == "ESC":
                self.ask_composing = False
                return False
            if key == CTRL_O:
                self.ask_reasoning_expanded = not self.ask_reasoning_expanded
                if self.ask_exchanges:
                    self.ask_exchanges[-1].turn.expanded = self.ask_reasoning_expanded
                return False
            if key == "ENTER":
                prompt_raw = self.ask_editor.text.strip()
                if not prompt_raw:
                    self.ask_composing = False
                    self.ask_editor.clear()
                    return False
                self.ask_editor.record_submission(prompt_raw)
                if prompt_raw in ("/clear",):
                    self.ask_chat_history.clear()
                    self.ask_exchanges.clear()
                    return False
                if prompt_raw in ("/quit", "/exit"):
                    return True
                self._submit_ask_prompt(prompt_raw, reader)
                return self._should_quit
            self.ask_editor.handle_key(key, allow_history=True)
            return False

        if key == "q":
            return True
        if key == "/":
            self.palette_active = True
            self.palette_editor.clear()
            return False
        if key in ("1", "2", "3", "4", "5"):
            self._switch_tab(int(key) - 1)
            return False
        if key == "TAB":
            self._switch_tab(self.active_tab + 1)
            return False
        if key == "BACKTAB":
            self._switch_tab(self.active_tab - 1)
            return False
        if key == "ESC":
            if self.filter_query:
                self.filter_query = ""
                self._sync_selected_engine()
            self.status_notice = None
            return False
        if key == "w":
            self.window_index = (self.window_index + 1) % len(dev_watch.WINDOW_CHOICES)
            self._recompute_window()
            return False
        if key == "r":
            self.poll_watch()
            if self.active_tab == 2:
                self.refresh_logs()
            elif self.active_tab == 3:
                self.refresh_journal()
            return False
        if key == "[":
            self._move_selected_engine(-1)
            return False
        if key == "]":
            self._move_selected_engine(1)
            return False
        if key == CTRL_O and self.ask_exchanges:
            self.ask_reasoning_expanded = not self.ask_reasoning_expanded
            self.ask_exchanges[-1].turn.expanded = self.ask_reasoning_expanded
            return False

        if self.active_tab == 4 and key in ("ENTER", "i"):
            self.ask_composing = True
            return False

        if self.active_tab == 2:
            if key == "UP":
                self.log_scroll = max(0, self.log_scroll - 1)
            elif key == "DOWN":
                self.log_scroll = min(max(0, len(self.logs) - 1), self.log_scroll + 1)
            elif key == "PAGE_UP":
                self.log_scroll = max(0, self.log_scroll - 10)
            elif key == "PAGE_DOWN":
                self.log_scroll = min(max(0, len(self.logs) - 1), self.log_scroll + 10)
            elif key == "HOME":
                self.log_scroll = 0
            elif key == "END":
                self.log_scroll = max(0, len(self.logs) - 1)
            return False

        if self.active_tab == 3:
            rows = (self.journal_data or {}).get("rows") or []
            if key == "UP":
                self.journal_scroll = max(0, self.journal_scroll - 1)
            elif key == "DOWN":
                self.journal_scroll = min(max(0, len(rows) - 1), self.journal_scroll + 1)
            elif key == "HOME":
                self.journal_scroll = 0
            elif key == "END":
                self.journal_scroll = max(0, len(rows) - 1)
            return False

        if key == "UP":
            self._move_selected_engine(-1)
        elif key == "DOWN":
            self._move_selected_engine(1)
        elif key == "HOME":
            self._move_selected_engine(-10_000)
        elif key == "END":
            self._move_selected_engine(10_000)
        return False

    def _build_header_and_tabs(
        self,
        *,
        palette: NarwhalTheme,
        muted: bool,
        ascii_only: bool,
        with_emblem: bool,
    ) -> RenderableType:
        """Render the fleet summary header, `split_pills`, and 5-tab navigation strip."""
        all_engines: list[dict[str, Any]] = list(self.shown.get("engines") or [])
        prefill_n = sum(1 for e in all_engines if e.get("role") == "prefill")
        decode_n = sum(1 for e in all_engines if e.get("role") == "decode")
        cordoned_n = sum(1 for e in all_engines if e.get("state") == "cordoned")
        pills = split_pills(prefill_n, decode_n, no_color=muted, theme=palette)
        win_label = dev_watch._window_label(dev_watch.WINDOW_CHOICES[self.window_index])

        summary = Text(no_wrap=True, overflow="crop" if ascii_only else "ellipsis")
        if not with_emblem:
            summary.append("Narwhal  ", style="" if muted else palette.brand)
        if self.session.model:
            summary.append(f"{self.session.model}  ", style="" if muted else palette.strong)
        summary.append(self.current_router, style="" if muted else palette.info)
        summary.append(f" ({self.session.target})  ", style="" if muted else palette.muted)
        summary.append_text(pills)
        if cordoned_n > 0:
            summary.append(" ")
            summary.append_text(
                dev_watch.cordoned_badge(
                    cordoned_n, no_color=muted, ascii_only=ascii_only, theme=palette
                )
            )
        summary.append(f"  win {win_label}", style="" if muted else palette.muted)
        if self.filter_query:
            summary.append(f"  filter:{self.filter_query}", style="" if muted else palette.warn)
        if self.watch_error:
            summary.append(f"  ! {self.watch_error}", style="" if muted else palette.bad)

        tabs_line = Text(no_wrap=True, overflow="crop")
        for idx, (num, label) in enumerate(TABS):
            if idx > 0:
                tabs_line.append("  ")
            tab_text = f"{num} {label}"
            if idx == self.active_tab:
                if muted:
                    tabs_line.append(f"[{tab_text}]")
                else:
                    tabs_line.append(f" {tab_text} ", style=palette.prefill_pill)
            elif muted:
                tabs_line.append(tab_text)
            else:
                tabs_line.append(num, style=palette.keycap)
                tabs_line.append(f" {label}", style=palette.muted)
        if self.status_notice:
            tabs_line.append(f"   {self.status_notice}", style="" if muted else palette.info)

        if not with_emblem:
            return Group(summary, tabs_line)
        grid = Table.grid(padding=(0, 2))
        grid.add_column(no_wrap=True)
        grid.add_column(vertical="middle")
        emblem_txt = art(SMALL)
        if muted:
            emblem_txt = Text(emblem_txt.plain, no_wrap=True)
        grid.add_row(
            emblem_txt,
            Group(Text("Narwhal", style="" if muted else palette.brand), summary, tabs_line),
        )
        return grid

    def _build_watch_body(
        self,
        *,
        palette: NarwhalTheme,
        muted: bool,
        ascii_only: bool,
        body_budget: int,
    ) -> RenderableType:
        """Render Tab 1 (`Watch`) with aligned role history and SLO sparklines and zero boxes."""
        all_engines: list[dict[str, Any]] = list(self.shown.get("engines") or [])
        filtered = self._filtered_engines()
        selected = self._sync_selected_engine()
        selected_id = None if selected is None else str(selected["iid"])

        frames = [*self._history, self.shown]
        ctx = self._watch_context()
        ttft_slo, tpot_slo = dev_watch._resolve_frame_slo(frames, ctx)
        scale = max([ctx.slots or 1, *(int(eng.get("requests") or 0) for eng in all_engines), 1])

        role_styles = {
            "prefill": "" if muted else palette.prefill,
            "decode": "" if muted else palette.decode,
        }
        state_styles = {
            "live": "" if muted else palette.ok,
            "draining": "" if muted else palette.warn,
            "cordoned": "" if muted else palette.info,
            "ejected": "" if muted else palette.bad,
            "quarantined": "" if muted else palette.bad,
        }

        autoscaling_info = self.shown.get("autoscaling")
        has_autoscaling = isinstance(autoscaling_info, Mapping)
        max_engine_rows = max(1, body_budget - (11 if has_autoscaling else 10))
        sel_idx = 0
        if selected_id is not None:
            for idx, item in enumerate(filtered):
                if item.get("iid") == selected_id:
                    sel_idx = idx
                    break
        visible_n = min(len(filtered), max_engine_rows) if filtered else 0
        start_idx = max(0, min(sel_idx - visible_n // 2, max(0, len(filtered) - visible_n)))
        visible_slice = filtered[start_idx : start_idx + visible_n]

        eng_tbl = Table(box=box.SIMPLE_HEAD, show_edge=False, pad_edge=False, expand=True)
        for col_name in ("engine", "role", "requests", "state"):
            eng_tbl.add_column(col_name, no_wrap=True)
        eng_tbl.add_column(
            dev_watch.HistoryHeading(self.session.interval, no_color=muted),
            ratio=1,
            no_wrap=True,
        )

        cursor_glyph = ">" if (ascii_only or muted) else "▸"
        empty_hist = ("─", "") if not ascii_only else ("-", "")
        if not muted:
            empty_hist = (empty_hist[0], palette.rule)

        if not visible_slice:
            msg = (
                f"no engines match '{self.filter_query}'"
                if self.filter_query
                else "no engines reported"
            )
            eng_tbl.add_row(
                Text(msg, style="" if muted else palette.muted),
                "-",
                "-",
                "-",
                Text(""),
            )
        for eng in visible_slice:
            iid = str(eng["iid"])
            is_sel = iid == selected_id
            marker = f"{cursor_glyph} " if is_sel else "  "
            id_cell = Text.assemble(
                (marker, "" if muted else palette.info),
                (iid, "" if muted else (palette.strong if is_sel else "")),
            )
            est = str(eng.get("state") or "live")
            is_cordoned = est == "cordoned"
            cordon_glyph = "~" if (ascii_only or muted) else "◇"
            if is_cordoned:
                role_cell = (
                    Text("[~standby]")
                    if muted
                    else Text(f"{cordon_glyph} standby", style=palette.info)
                )
                warm_label = "0 (warm RAM)" if eng.get("warm_standby", True) else "0 (stopped)"
                load_cell: Any = Text(warm_label, style="" if muted else palette.muted)
                state_cell = (
                    Text("[~cordoned]")
                    if muted
                    else Text(f"{cordon_glyph} cordoned", style=palette.info)
                )
            else:
                role = str(eng.get("role") or "-")
                if muted:
                    role_label = f"[{role}]" if role in dev_watch.ROLE_STYLES else role
                    role_cell = Text(role_label)
                else:
                    r_st = role_styles.get(role, palette.muted)
                    if iid in self._switched:
                        r_st = f"bold reverse {r_st}".strip()
                    role_cell = Text(role, style=r_st)

                reqs = int(eng.get("requests") or 0)
                load_grid = Table.grid(padding=(0, 1))
                bar_color = role_styles.get(role, "white")
                bar_widget: Any = (
                    dev_watch._no_color_load_bar(reqs, scale, width=10)
                    if muted
                    else ProgressBar(
                        total=scale,
                        completed=reqs,
                        width=10,
                        complete_style=bar_color,
                        finished_style=bar_color,
                    )
                )
                load_grid.add_row(bar_widget, Text(str(reqs), justify="right"))
                load_cell = load_grid
                state_cell = Text(est, style=state_styles.get(est, ""))

            frame_roles: list[str | None] = []
            frame_states: list[str | None] = []
            for frm in frames:
                found_e = next(
                    (e for e in (frm.get("engines") or ()) if e.get("iid") == iid),
                    None,
                )
                frame_roles.append(None if found_e is None else found_e.get("role"))
                frame_states.append(None if found_e is None else found_e.get("state"))

            eng_tbl.add_row(
                id_cell,
                role_cell,
                load_cell,
                state_cell,
                dev_watch.Tail(
                    dev_watch.history_cells(
                        frame_roles,
                        states=frame_states,
                        no_color=muted,
                        ascii_only=ascii_only,
                        theme=palette,
                    ),
                    empty_hist,
                ),
            )

        figures = Table(box=box.SIMPLE_HEAD, show_edge=False, pad_edge=False, expand=True)
        figures.add_column("", no_wrap=True)
        figures.add_column("median", justify="right", no_wrap=True)
        figures.add_column("95th percentile", justify="right", no_wrap=True)
        figures.add_column("trend", ratio=1, no_wrap=True)

        empty_spark = (
            (".", "" if muted else palette.rule)
            if ascii_only
            else ("·", "")
            if muted
            else ("▁", palette.rule)
        )
        for label, key, slo_target in (
            ("time to first token", "ttft_s", ttft_slo),
            ("time per output token", "tpot_s", tpot_slo),
        ):
            p50_v = self.shown[key]["p50"]
            p95_v = self.shown[key]["p95"]
            series = [
                frm[key].get("p95") if frm[key].get("p95") is not None else frm[key].get("p50")
                for frm in frames
            ]
            figures.add_row(
                label,
                Text(
                    _fmt_latency(p50_v),
                    style=dev_watch._slo_style(p50_v, slo_target, palette) if not muted else "",
                ),
                Text(
                    _fmt_latency(p95_v),
                    style=dev_watch._slo_style(p95_v, slo_target, palette) if not muted else "",
                ),
                dev_watch.Tail(
                    dev_watch.sparkline_cells(
                        series,
                        slo=slo_target,
                        theme=palette,
                        no_color=muted,
                        ascii_only=ascii_only,
                    ),
                    empty_spark,
                ),
            )

        prefill_cnt = sum(1 for e in all_engines if e.get("role") == "prefill")
        decode_cnt = sum(1 for e in all_engines if e.get("role") == "decode")
        rps_st = palette.prefill if prefill_cnt > 0 else palette.info
        tps_st = palette.decode if decode_cnt > 0 else palette.info
        for label, key, base_st in (
            ("requests per second", "requests_per_second", rps_st),
            ("output tokens per second", "output_tokens_per_second", tps_st),
        ):
            figures.add_row(
                label,
                _fmt_rate(self.shown.get(key)),
                "",
                dev_watch.Tail(
                    dev_watch.sparkline_cells(
                        [frm.get(key) for frm in frames],
                        base_style=base_st,
                        theme=palette,
                        no_color=muted,
                        ascii_only=ascii_only,
                    ),
                    empty_spark,
                ),
            )

        ok_st = "" if muted else f"bold {palette.ok}"
        bad_st = (
            "" if muted else (f"bold {palette.bad}" if self.shown["failed"] else palette.strong)
        )
        warn_st = (
            "" if muted else (f"bold {palette.warn}" if self.shown["unserved"] else palette.strong)
        )
        totals_parts: list[Any] = [
            "served ",
            (f"{self.shown['served']:,}", ok_st),
            "   failed ",
            (f"{self.shown['failed']:,}", bad_st),
            "   refused, rejected or expired ",
            (f"{self.shown['unserved']:,}", warn_st),
        ]
        slo_att = self.shown.get("slo_attainment")
        if isinstance(slo_att, int | float):
            totals_parts.extend(["   SLO ", (f"{slo_att * 100:.1f}%", ok_st)])
        ha = self.shown.get("ha")
        if isinstance(ha, Mapping) and ha.get("epoch") is not None:
            totals_parts.extend(
                ["   lease ", (f"epoch {ha['epoch']}", "" if muted else palette.muted)]
            )
        totals = Text.assemble(
            *totals_parts,
            no_wrap=True,
            overflow="crop" if ascii_only else "ellipsis",
        )

        switches = dev_watch.SwitchLine(
            int(self.shown.get("role_switches") or 0),
            list(self.shown.get("recent_switches") or []),
            self._switch_ages,
            palette=palette,
            no_color=muted,
        )

        blocks: list[RenderableType] = []
        if len(visible_slice) < len(filtered):
            blocks.append(
                Text(
                    f"engines {start_idx + 1}-{start_idx + len(visible_slice)} of {len(filtered)}",
                    style="" if muted else palette.muted,
                    no_wrap=True,
                )
            )
        blocks.extend([eng_tbl, figures, totals, switches])
        if has_autoscaling and isinstance(autoscaling_info, Mapping):
            blocks.append(
                dev_watch.autoscaling_line(
                    autoscaling_info,
                    palette=palette,
                    muted=muted,
                    ascii_only=ascii_only,
                )
            )
        return Group(*blocks)

    def _build_explain_body(
        self,
        *,
        palette: NarwhalTheme,
        muted: bool,
        ascii_only: bool,
        body_budget: int = 24,
    ) -> RenderableType:
        """Render Tab 2 (`Explain`) using borderless `SIMPLE_HEAD` tables without inner Panels."""
        run_label = None if self.session.instance is None else str(self.session.instance)
        doc = fleet_explain.build_explanation(
            self.latest_state,
            router=self.current_router,
            target=self.session.target,
            run=run_label,
        )
        split = doc["split"]
        floors = doc["floors"]
        ha = doc["ha"]
        compact = body_budget <= 18
        arrow = "->" if ascii_only else "→"
        summary_parts: list[Any] = [
            (f"Split {split['prefill']}P:{split['decode']}D", "" if muted else palette.strong),
            (
                f"   floors P>={floors['min_prefill']} D>={floors['min_decode']}"
                f"   lease epoch {ha['epoch']} ({ha['role'] or '-'})",
                "" if muted else palette.muted,
            ),
        ]
        flips = doc.get("recent_flips") or []
        if compact and flips:
            joined_flips = ", ".join(
                f"{f.get('iid') or '-'} {arrow} {f.get('to') or '-'}" for f in flips
            )
            summary_parts.append((f"   flips: {joined_flips}", "" if muted else palette.muted))
        overflow_mode: OverflowMethod = "crop" if ascii_only else "ellipsis"
        summary = Text.assemble(*summary_parts, no_wrap=True, overflow=overflow_mode)
        sections: list[RenderableType] = [summary]
        autoscaling_info = self.shown.get("autoscaling")
        if isinstance(autoscaling_info, Mapping):
            sections.append(
                dev_watch.autoscaling_line(
                    autoscaling_info,
                    palette=palette,
                    muted=muted,
                    ascii_only=ascii_only,
                )
            )

        sep = " | " if ascii_only else " · "
        scoring = doc.get("scoring")
        if not isinstance(scoring, Mapping):
            sections.append(
                Text("No controller decision recorded yet.", style="" if muted else palette.muted)
            )
        else:
            decision_tbl = Table(box=box.SIMPLE_HEAD, show_edge=False, pad_edge=False, expand=True)
            decision_tbl.add_column("Split Decision", no_wrap=True)
            decision_tbl.add_column(
                "Value", no_wrap=compact, overflow=overflow_mode if compact else "fold"
            )
            result_label = str(scoring.get("result") or "unknown").upper()
            result_color = (
                "green" if scoring.get("applied") else "yellow" if result_label == "HELD" else "red"
            )
            reason_suffix = (
                f"{sep}{scoring['reason']}" if (compact and scoring.get("reason")) else ""
            )
            res_cell = Text(*chip(result_label, result_color, no_color=muted))
            if reason_suffix:
                res_cell.append(reason_suffix)
            decision_tbl.add_row("Result", res_cell)
            decision_tbl.add_row(
                "Split change",
                f"{scoring.get('current_split') or '-'} {arrow} "
                f"{scoring.get('candidate_split') or '-'} (by {scoring.get('by') or '-'})",
            )
            if scoring.get("reason") and not compact:
                decision_tbl.add_row("Reason", str(scoring["reason"]))
            ttft_row = (
                f"{fleet_explain._fmt_s(scoring.get('projected_ttft_s'))} {arrow} "
                f"{fleet_explain._fmt_s(scoring.get('candidate_projected_ttft_s'))} "
                f"(delta {fleet_explain._fmt_s(scoring.get('projected_ttft_improvement_s'))})"
            )
            dec_row = (
                f"{fleet_explain._fmt_pct(scoring.get('current_decode_ratio'))} {arrow} "
                f"{fleet_explain._fmt_pct(scoring.get('candidate_decode_ratio'))}"
            )
            if compact:
                decision_tbl.add_row("TTFT / Decode", f"TTFT {ttft_row}{sep}decode {dec_row}")
            else:
                decision_tbl.add_row("Projected TTFT", ttft_row)
                decision_tbl.add_row("Decode ratio", dec_row)
            sections.append(decision_tbl)

        ev = doc["evidence"]
        guards = doc["guards"]
        gate_tbl = Table(box=box.SIMPLE_HEAD, show_edge=False, pad_edge=False, expand=True)
        gate_tbl.add_column("Admission & Guard Gate", no_wrap=True)
        gate_tbl.add_column("State", no_wrap=True, overflow=overflow_mode)
        gate_tbl.add_row("Demand evidence", fleet_explain._fmt_demand_evidence(ev, rich=True))
        if compact:
            summary_gates = "  ".join(
                f"{short}={fleet_explain._fmt_guard(guards.get(full))}"
                for short, full in (
                    ("decode", "decode_capacity_safe"),
                    ("floors", "role_floors_safe"),
                    ("source", "source_pressure_safe"),
                )
            )
            gate_tbl.add_row("Safety guards", summary_gates)
            gate_tbl.add_row(
                "Gate / flip",
                f"blocked={guards.get('evidence_blocked_gate') or 'none'}  "
                f"inflight={fleet_explain._fmt_flip_inflight(guards.get('flip_inflight'))}",
            )
        else:
            for key in ("decode_capacity_safe", "role_floors_safe", "source_pressure_safe"):
                verdict = fleet_explain._fmt_guard(guards.get(key))
                st = (
                    ""
                    if muted
                    else (
                        palette.ok
                        if verdict == "pass"
                        else palette.bad
                        if verdict == "blocked"
                        else palette.muted
                    )
                )
                gate_tbl.add_row(key, Text(verdict, style=st))
            gate_tbl.add_row(
                "evidence_blocked_gate", str(guards.get("evidence_blocked_gate") or "none")
            )
            gate_tbl.add_row(
                "flip_inflight", fleet_explain._fmt_flip_inflight(guards.get("flip_inflight"))
            )
        sections.append(gate_tbl)

        if flips and not compact:
            joined = ", ".join(f"{f.get('iid') or '-'} {arrow} {f.get('to') or '-'}" for f in flips)
            sections.append(
                Text.assemble(
                    ("Recent flips  ", "" if muted else palette.muted),
                    (joined, ""),
                    no_wrap=True,
                    overflow=overflow_mode,
                )
            )
        return Group(*sections)

    def _build_logs_body(
        self,
        *,
        palette: NarwhalTheme,
        muted: bool,
        ascii_only: bool = False,
        body_budget: int,
    ) -> RenderableType:
        """Render Tab 3 (`Logs`) with redacted log lines and `UP`/`DOWN` viewport scrolling."""
        needle = self.filter_query.strip().lower()
        matching = [
            line
            for line in self.logs
            if not needle
            or needle in line.source.lower()
            or needle in line.role.lower()
            or needle in line.text.lower()
        ]
        max_rows = max(1, body_budget - 1)
        if not matching:
            note = self.logs_note or (
                f"No log lines match '{self.filter_query}'."
                if needle
                else "No log lines available yet (press r to refresh)."
            )
            return Text(
                sanitize_paste(self._redactor.text(note)), style="" if muted else palette.muted
            )

        end_idx = max(1, min(len(matching), self.log_scroll + 1))
        start_idx = max(0, end_idx - max_rows)
        visible = matching[start_idx:end_idx]
        overflow_mode: OverflowMethod = "crop" if ascii_only else "ellipsis"
        hint_suffix = "| Up/Down scroll | r refresh" if ascii_only else "· ↑/↓ scroll · r refresh"
        header = Text(
            f"Redacted logs ({start_idx + 1}-{end_idx} of {len(matching)} {hint_suffix})",
            style="" if muted else palette.muted,
            no_wrap=True,
            overflow=overflow_mode,
        )
        rows: list[RenderableType] = [header]
        for entry in visible:
            safe_entry = deploy_logs.LogLine(
                source=sanitize_paste(self._redactor.text(entry.source)),
                role=entry.role,
                timestamp=entry.timestamp,
                text=sanitize_paste(self._redactor.text(entry.text)),
            )
            formatted = deploy_logs.format_line(safe_entry, no_color=muted)
            formatted.no_wrap = True
            formatted.overflow = overflow_mode
            rows.append(formatted)
        return Group(*rows)

    def _build_journal_body(
        self,
        *,
        palette: NarwhalTheme,
        muted: bool,
        ascii_only: bool = False,
        body_budget: int,
    ) -> RenderableType:
        """Render Tab 4 (`Journal`) from `journal.jsonl` or router telemetry fallback."""
        overflow_mode: OverflowMethod = "crop" if ascii_only else "ellipsis"
        data = self.journal_data or read_local_journal_snapshot(self.session.instance, self.tail)
        sections: list[RenderableType] = []

        if data.get("mode") == "file" and isinstance(data.get("summary"), Mapping):
            summary = data["summary"]
            slo = summary["slo"]
            cache = summary["prefix_cache"]
            head = Text(
                f"Journal {self._redactor.text(str(summary['journal']))}  "
                f"requests {summary['requests']}  "
                f"SLO {_fmt_pct_ratio(slo.get('overall_attainment'))}  "
                f"cache {_fmt_pct_ratio(cache.get('hit_rate'))}",
                style="" if muted else palette.strong,
                no_wrap=True,
                overflow=overflow_mode,
            )
            sections.append(head)

            stats = Table(box=box.SIMPLE_HEAD, show_edge=False, pad_edge=False, expand=True)
            stats.add_column("Metric", no_wrap=True)
            stats.add_column("p50", justify="right", no_wrap=True)
            stats.add_column("p95", justify="right", no_wrap=True)
            stats.add_column("p99", justify="right", no_wrap=True)
            for label, key in (("TTFT", "ttft_s"), ("TPOT", "tpot_s")):
                stats.add_row(
                    label,
                    journal_cli._fmt_ms(summary[key]["p50"]),
                    journal_cli._fmt_ms(summary[key]["p95"]),
                    journal_cli._fmt_ms(summary[key]["p99"]),
                )
            sections.append(stats)

            raw_rows: list[Mapping[str, Any]] = list(data.get("rows") or [])
            needle = self.filter_query.strip().lower()
            if needle:
                raw_rows = [
                    row
                    for row in raw_rows
                    if needle in str(row.get("terminal") or "").lower()
                    or needle in str(row.get("prefill_iid") or "").lower()
                    or needle in str(row.get("decode_iid") or "").lower()
                    or needle in str(row.get("rid") or "").lower()
                ]
            avail = max(1, body_budget - 7)
            if raw_rows:
                end_idx = max(1, min(len(raw_rows), self.journal_scroll + 1))
                start_idx = max(0, end_idx - avail)
                for row in raw_rows[start_idx:end_idx]:
                    tail_txt = journal_cli._format_tail_row(row, no_color=muted)
                    tail_txt.no_wrap = True
                    tail_txt.overflow = overflow_mode
                    sections.append(tail_txt)
            else:
                sections.append(
                    Text("No matching request rows.", style="" if muted else palette.muted)
                )
            return Group(*sections)

        note = str(
            data.get("note")
            or "Remote request journal is not mounted locally; showing live router telemetry."
        )
        sections.append(Text(self._redactor.text(note), style="" if muted else palette.warn))
        fb_tbl = Table(box=box.SIMPLE_HEAD, show_edge=False, pad_edge=False, expand=True)
        fb_tbl.add_column("Router Request Summary", no_wrap=True)
        fb_tbl.add_column("Observed", no_wrap=True)
        fb_tbl.add_row("Served requests", f"{self.shown.get('served', 0):,}")
        fb_tbl.add_row("Failed requests", f"{self.shown.get('failed', 0):,}")
        fb_tbl.add_row("Refused / rejected / expired", f"{self.shown.get('unserved', 0):,}")
        fb_tbl.add_row("SLO attainment", _fmt_pct_ratio(self.shown.get("slo_attainment")))
        fb_tbl.add_row(
            "TTFT (median / p95)",
            f"{_fmt_latency(self.shown['ttft_s']['p50'])} / "
            f"{_fmt_latency(self.shown['ttft_s']['p95'])}",
        )
        fb_tbl.add_row(
            "TPOT (median / p95)",
            f"{_fmt_latency(self.shown['tpot_s']['p50'])} / "
            f"{_fmt_latency(self.shown['tpot_s']['p95'])}",
        )
        sections.append(fb_tbl)
        return Group(*sections)

    def _build_ask_body(
        self,
        *,
        palette: NarwhalTheme,
        muted: bool,
        ascii_only: bool,
        inner_width: int,
        body_budget: int,
    ) -> RenderableType:
        """Render Tab 5 (`Ask`) inline composer, `⎿` reasoning, reply, and `P -> D` attribution."""
        arrow = "->" if ascii_only else "→"
        dot = "*" if ascii_only else "·"
        transcript_budget = max(2, body_budget - 2)
        rendered_lines: list[RenderableType] = []

        if not self.ask_exchanges:
            rendered_lines.append(
                Text(
                    "Press Enter or i to compose a prompt over the shared fleet connection.",
                    style="" if muted else palette.muted,
                )
            )
        else:
            wrap_w = max(24, inner_width - 2)
            for exch in self.ask_exchanges[-4:]:
                rendered_lines.append(
                    Text.assemble(
                        ("> ", "" if muted else palette.keycap),
                        (self._redactor.text(exch.prompt), "" if muted else palette.strong),
                    )
                )
                if exch.turn.reasoning or exch.turn.reasoning_tokens > 0:
                    rendered_lines.append(
                        render_reasoning_block(
                            self._redactor.text(exch.turn.reasoning),
                            exch.turn.reasoning_seconds,
                            exch.turn.reasoning_tokens,
                            active=exch.active and not bool(exch.turn.reply),
                            expanded=exch.turn.expanded,
                            interactive=True,
                            width=wrap_w,
                            ascii_only=ascii_only,
                            theme=palette,
                        )
                    )
                if exch.turn.reply:
                    safe_reply = self._redactor.text(exch.turn.reply)
                    for para in safe_reply.splitlines() or [""]:
                        wrapped = textwrap.wrap(para, width=wrap_w) if para else [""]
                        rendered_lines.extend(Text(seg) for seg in wrapped)
                if exch.error:
                    rendered_lines.append(
                        Text(f"Error: {exch.error}", style="" if muted else palette.bad)
                    )
                if isinstance(exch.result, Mapping):
                    engs = exch.result.get("engines")
                    eng_map = engs if isinstance(engs, Mapping) else {}
                    prefill = str(eng_map.get("prefill") or "-")
                    decode = str(eng_map.get("decode") or "-")
                    attr_parts: list[Any] = [
                        ("  prefill ", "" if muted else palette.muted),
                        (prefill, "" if muted else palette.prefill),
                        (f" {arrow} decode ", "" if muted else palette.muted),
                        (decode, "" if muted else palette.decode),
                    ]
                    ttft_v = exch.result.get("ttft_s")
                    if isinstance(ttft_v, int | float) and not isinstance(ttft_v, bool):
                        attr_parts.extend(
                            [
                                (f"  {dot}  ttft ", "" if muted else palette.muted),
                                (_fmt_latency(float(ttft_v)), ""),
                            ]
                        )
                    tps_v = exch.result.get("tokens_per_second")
                    if isinstance(tps_v, int | float) and not isinstance(tps_v, bool):
                        attr_parts.extend(
                            [
                                (f"  {dot}  ", "" if muted else palette.muted),
                                (f"{float(tps_v):.1f} tok/s", ""),
                            ]
                        )
                    cache_txt = format_cache_share(exch.result.get("prefix_cache"))
                    if cache_txt is not None:
                        attr_parts.extend(
                            [
                                (f"  {dot}  cache ", "" if muted else palette.muted),
                                (cache_txt, "" if muted else palette.strong),
                            ]
                        )
                    rendered_lines.append(
                        Text.assemble(
                            *attr_parts,
                            no_wrap=True,
                            overflow="crop" if ascii_only else "ellipsis",
                        )
                    )

        visible_transcript = rendered_lines[-transcript_budget:]
        prompt_prefix = "ask> " if self.ask_composing else "ask (Enter/i)> "
        placeholder = (
            "Type prompt and press Enter (Esc to leave composer)"
            if self.ask_composing
            else "Press Enter or i to type a prompt"
        )
        composer = self.ask_editor.render_line(
            prefix=prompt_prefix,
            prefix_style=palette.keycap,
            placeholder=placeholder,
            max_cells=inner_width,
            theme=palette,
            muted=muted,
            ascii_only=ascii_only,
            active=self.ask_composing,
        )
        return Group(*visible_transcript, composer)

    def _build_footer(
        self,
        *,
        palette: NarwhalTheme,
        muted: bool,
        ascii_only: bool,
    ) -> Group:
        """Render the borderless 2-line selected-engine detail and hotkey footer."""
        dot = "*" if ascii_only else "·"
        cursor_glyph = ">" if (ascii_only or muted) else "▸"
        selected = self._sync_selected_engine()

        line1 = Text(no_wrap=True, overflow="crop" if ascii_only else "ellipsis")
        if selected is None:
            line1.append("Engine: none reported", style="" if muted else palette.muted)
            line1.append(
                f"  {dot}  router {self.current_router}", style="" if muted else palette.muted
            )
        else:
            iid = str(selected["iid"])
            role = str(selected.get("role") or "-")
            state = str(selected.get("state") or "live")
            details = (self.shown.get("engine_detail") or {}).get(iid) or {}
            p_req = int(details.get("prefill_requests") or 0)
            d_req = int(details.get("decode_requests") or 0)
            load_val = details.get("load")
            cached = details.get("cached_entries")
            load_txt = f"{float(load_val):.2f}" if isinstance(load_val, int | float) else "-"
            cache_txt = "-" if cached is None else str(cached)
            role_label = f"[{role}]" if (muted and role in dev_watch.ROLE_STYLES) else role
            role_st = (
                ""
                if muted
                else (
                    palette.prefill
                    if role == "prefill"
                    else palette.decode
                    if role == "decode"
                    else palette.muted
                )
            )
            state_st = (
                ""
                if muted
                else (
                    palette.ok
                    if state == "live"
                    else palette.warn
                    if state == "draining"
                    else palette.bad
                )
            )
            line1.append(f"{cursor_glyph} {iid}  ", style="" if muted else palette.strong)
            line1.append(role_label, style=role_st)
            line1.append(f"  {dot}  ", style="" if muted else palette.muted)
            line1.append(state, style=state_st)
            line1.append(
                f"  {dot}  in-flight {p_req}P/{d_req}D"
                f"  {dot}  load {load_txt}"
                f"  {dot}  cache {cache_txt}"
                f"  {dot}  {self.current_router}",
                style="" if muted else palette.muted,
            )

        if self.palette_active:
            hint_text = (
                "Enter execute (/watch /explain /logs /journal /ask /engine <id> /window /quit "
                "or filter)  Esc close"
            )
        elif self.active_tab == 4 and self.ask_composing:
            hint_text = "Enter send prompt  Esc navigation  Ctrl+O reasoning  Up/Down history"
        elif self.active_tab == 4:
            hint_text = (
                "1-5/Tab views  Enter/i compose  Up/Down engine  / palette  "
                "Ctrl+O reasoning  q quit"
            )
        elif self.active_tab in (2, 3):
            hint_text = "1-5/Tab views  Up/Down scroll  [/] engine  r refresh  / palette  q quit"
        else:
            win_label = dev_watch._window_label(dev_watch.WINDOW_CHOICES[self.window_index])
            hint_text = (
                f"1-5/Tab views  Up/Down select engine  w win {win_label}  "
                f"r refresh  / palette  q quit"
            )
        line2 = Text(hint_text, style="" if muted else palette.muted, no_wrap=True, overflow="crop")
        return Group(line1, line2)

    def _compose_panel_parts(
        self,
        *,
        target_console: Console,
        eff_width: int,
        eff_height: int,
    ) -> tuple[Group, str]:
        """Assemble the inner `Group` and border style fitted to `eff_width` and `eff_height`."""
        palette, muted = self._resolved_theme(render_console_obj=target_console)
        ascii_only = bool(target_console.options.ascii_only)
        inner_width = max(24, eff_width - 4)
        with_emblem = eff_width >= 80 and eff_height >= 30 and not ascii_only

        header_rows = 3 if with_emblem else 2
        palette_rows = 1 if self.palette_active else 0
        fixed_rows = 2 + header_rows + 1 + palette_rows + 1 + 2
        body_budget = max(4, eff_height - fixed_rows)

        header_block = self._build_header_and_tabs(
            palette=palette,
            muted=muted,
            ascii_only=ascii_only,
            with_emblem=with_emblem,
        )
        rule_style = "" if muted else palette.rule

        if self.active_tab == 0:
            tab_body = self._build_watch_body(
                palette=palette,
                muted=muted,
                ascii_only=ascii_only,
                body_budget=body_budget,
            )
        elif self.active_tab == 1:
            tab_body = self._build_explain_body(
                palette=palette,
                muted=muted,
                ascii_only=ascii_only,
                body_budget=body_budget,
            )
        elif self.active_tab == 2:
            tab_body = self._build_logs_body(
                palette=palette,
                muted=muted,
                ascii_only=ascii_only,
                body_budget=body_budget,
            )
        elif self.active_tab == 3:
            tab_body = self._build_journal_body(
                palette=palette,
                muted=muted,
                ascii_only=ascii_only,
                body_budget=body_budget,
            )
        else:
            tab_body = self._build_ask_body(
                palette=palette,
                muted=muted,
                ascii_only=ascii_only,
                inner_width=inner_width,
                body_budget=body_budget,
            )

        items: list[RenderableType] = [
            header_block,
            _HairlineRule(style=rule_style, ascii_only=ascii_only),
            tab_body,
        ]
        if self.palette_active:
            arrow = ">" if (ascii_only or muted) else "▸"
            items.append(
                self.palette_editor.render_line(
                    prefix=f"{arrow} /",
                    prefix_style=palette.warn,
                    placeholder="watch | explain | logs | journal | ask | engine <id> | filter",
                    max_cells=inner_width,
                    theme=palette,
                    muted=muted,
                    ascii_only=ascii_only,
                    active=True,
                )
            )
        items.append(_HairlineRule(style=rule_style, ascii_only=ascii_only))
        items.append(self._build_footer(palette=palette, muted=muted, ascii_only=ascii_only))

        border_st = "" if muted else palette.border
        return Group(*items), border_st

    def render_frame(
        self,
        *,
        width: int | None = None,
        height: int | None = None,
    ) -> Panel:
        """Compose the single outer `Panel` for the active tab with zero nested boxes."""
        return _ConsolePanel(self, width=width, height=height)

    def run(self, *, max_frames: int | None = None) -> int:
        """Run the full-screen tabbed console loop until quit or stdin/KeyReader EOF."""
        interactive_tty = self._keys is not None or (
            getattr(self._stdin, "isatty", lambda: False)()
            and getattr(self._out, "isatty", lambda: False)()
        )
        raw_ctx: contextlib.AbstractContextManager[Any] = (
            RawTerminal(self._stdin)
            if (interactive_tty and self._keys is None)
            else contextlib.nullcontext()
        )
        reader: KeyReader | None = (
            self._keys
            if self._keys is not None
            else (PosixKeyReader(self._stdin) if interactive_tty else None)
        )
        frames_drawn = 0
        with raw_ctx, Live(console=self.console, screen=True, auto_refresh=False) as live:
            self._live = live
            try:
                while max_frames is None or frames_drawn < max_frames:
                    self.poll_watch()
                    live.update(self.render_frame(), refresh=True)
                    frames_drawn += 1
                    if max_frames is not None and frames_drawn >= max_frames:
                        break
                    if reader is None:
                        self._sleep(self.session.interval)
                        continue
                    if self._keys is not None:
                        while True:
                            token, is_eof = self._poll_key(reader, 0.0)
                            if is_eof:
                                self._should_quit = True
                                break
                            if token is None:
                                break
                            if self.handle_key(token, reader) or self._should_quit:
                                self._should_quit = True
                                break
                            live.update(self.render_frame(), refresh=True)
                            if not (self.palette_active or self.ask_composing):
                                break
                        if self._should_quit:
                            break
                    else:
                        remaining = self.session.interval
                        while remaining > 0:
                            slice_s = min(KEY_POLL_S, remaining)
                            t0 = time.monotonic()
                            token, is_eof = self._poll_key(reader, slice_s)
                            if is_eof:
                                self._should_quit = True
                                break
                            elapsed = max(0.001, time.monotonic() - t0)
                            if token is not None:
                                if self.handle_key(token, reader) or self._should_quit:
                                    self._should_quit = True
                                    break
                                live.update(self.render_frame(), refresh=True)
                            remaining -= elapsed
                        if self._should_quit:
                            break
            except KeyboardInterrupt:
                return 130
            finally:
                self._live = None
        return 0


class _ConsolePanel(Panel):
    """Adaptive single-outer-border `Panel` that honors the rendering `Console`'s mode and size."""

    def __init__(
        self,
        owner: FleetConsole,
        *,
        width: int | None = None,
        height: int | None = None,
    ) -> None:
        """Bind the panel to `owner` and compose an initial renderable snapshot."""
        self._owner = owner
        self._width = width
        self._height = height
        body, border_st = owner._compose_panel_parts(
            target_console=owner.console,
            eff_width=width or owner.console.width or 80,
            eff_height=height or owner.console.height or 24,
        )
        super().__init__(body, title="narwhal fleet console", border_style=border_st)

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        """Recompose inner tab content for `console.no_color` and `options` dimensions."""
        eff_width = self._width or options.max_width or console.width or 80
        eff_height = self._height or options.max_height or console.size.height or 24
        body, border_st = self._owner._compose_panel_parts(
            target_console=console,
            eff_width=eff_width,
            eff_height=eff_height,
        )
        self.renderable = body
        self.border_style = border_st
        yield from super().__rich_console__(console, options)


def run_console(
    args: argparse.Namespace,
    environ: Mapping[str, str] | None = None,
    *,
    keys: KeyReader | None = None,
    out: TextIO | None = None,
    stdin: TextIO | None = None,
    max_frames: int | None = None,
) -> int:
    """Validate CLI options, open one shared fleet session, and run `narwhal fleet console`."""
    from ..deployment.kubernetes import cli as kubernetes_cli
    from ..deployment.kubernetes.target import deployment as kubernetes_target

    context = "fleet console"
    results.set_operation(context)
    if results.json_mode() or getattr(args, "format", "text") == "json":
        err = ValueError("fleet console is interactive; run it without --format json")
        if results.json_mode():
            results.record_error("invalid_input", str(err), stage="console")
            results.set_status("invalid_input")
            print(f"narwhal: {context}: {err}", file=sys.stderr)
            return 2
        return failure("narwhal", context, err, 2)

    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if out is None else out
    if keys is None and max_frames is None:
        in_tty = bool(getattr(in_stream, "isatty", lambda: False)())
        out_tty = bool(getattr(out_stream, "isatty", lambda: False)())
        if not (in_tty and out_tty):
            return failure(
                "narwhal",
                context,
                ValueError("fleet console requires an interactive terminal"),
                2,
            )

    try:
        raw_tail = getattr(args, "tail", None)
        tail = DEFAULT_TAIL if raw_tail is None else int(raw_tail)
        raw_max_tokens = getattr(args, "max_tokens", None)
        max_tokens = DEFAULT_MAX_TOKENS if raw_max_tokens is None else int(raw_max_tokens)
        with open_console_session(args, environ=environ) as session:
            app = FleetConsole(
                session,
                tail=tail,
                max_tokens=max_tokens,
                keys=keys,
                out=out,
                stdin=stdin,
            )
            return app.run(max_frames=max_frames)
    except KeyboardInterrupt:
        return 130
    except fleet_cli.Unreachable as error:
        return failure("narwhal", context, error, 4)
    except kubernetes_cli.FleetRequestError as error:
        return failure("narwhal", context, error, 4)
    except kubernetes_target.ClusterError as error:
        return failure("narwhal", context, error, 4)
    except httpx.HTTPError as error:
        return failure("narwhal", context, error, 4)
    except (ValueError, KeyError, TypeError, FileNotFoundError) as error:
        return failure("narwhal", context, error, 2)
    except (OSError, RuntimeError) as error:
        return failure("narwhal", context, error, 4)
