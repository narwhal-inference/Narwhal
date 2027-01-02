"""Ask chat streaming, live cancellation, demo load, and request journal browser for the app."""

from __future__ import annotations

import asyncio
import contextlib
import os
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx

from ..deployment.kubernetes.objects import HAPROXY, HAPROXY_PORT, ROUTER_PODS
from ..deployment.spec import fleet_spec
from ..dev import demo as dev_demo
from ..dev import lifecycle
from ..fleet import ask as fleet_ask
from ..fleet import cli as fleet_cli
from ..fleet import endpoint, explain
from ..fleet.names import SavedFleet
from ..fleet.remote import RemoteRun
from ..observability import journal_cli
from ..observability.journal import journal_files
from ..redaction import Redactor
from ..runtime.control_token import headers
from ..terminal.ask_stream import format_cache_share
from .fleets import Board, Tracker

ENDPOINT_TARGET = "@endpoint"


class ChatManager:
    """Supervisor for streaming Ask chat turns, Demo load runs, and Request journal queries."""

    def __init__(
        self,
        board: Board,
        *,
        endpoint_override: Mapping[str, Any] | None = None,
    ) -> None:
        self._board = board
        self._endpoint_override = dict(endpoint_override) if endpoint_override is not None else None
        self._lock = threading.Lock()
        self._active_turn: tuple[str, asyncio.AbstractEventLoop, asyncio.Task[Any]] | None = None
        self._active_demo: dev_demo.Load | None = None
        self._demo_thread: threading.Thread | None = None

    def _board_secrets(self, tracker: Tracker | None) -> tuple[str, ...]:
        """Collect known router and connection secrets for `tracker` or all tracked fleets."""
        if tracker is not None:
            return tracker.secrets()
        snap = self._board.snapshot()
        collected: list[str] = []
        for item in snap.get("fleets") or ():
            tr = self._board.tracker(str(item.get("location") or ""))
            if tr is not None:
                collected.extend(tr.secrets())
        return tuple(dict.fromkeys(collected))

    def _resolve_endpoint_target(self) -> tuple[str, str]:
        """Resolve `(url, model)` for `@endpoint` from override or `endpoint.status()`."""
        if self._endpoint_override and self._endpoint_override.get("url"):
            url = str(self._endpoint_override["url"]).rstrip("/")
            model = str(self._endpoint_override.get("model") or "")
            return url, model
        ep_doc = endpoint.status()
        if ep_doc.get("status") not in ("running", "degraded") or not ep_doc.get("url"):
            raise ValueError(
                "multi-fleet endpoint is not running; start it in the Endpoint tab of Deploy"
            )
        url = str(ep_doc["url"]).rstrip("/")
        ep_fleets = ep_doc.get("fleets") or ()
        first_model = next(
            (str(f["model"]) for f in ep_fleets if isinstance(f, Mapping) and f.get("model")),
            "",
        )
        return url, first_model

    def close_all(self) -> None:
        """Cancel any active chat stream or demo load generator."""
        self.cancel_turn("")
        self.stop_demo()

    def cancel_turn(self, turn_id: str) -> None:
        """Cancel the currently streaming chat turn matching `turn_id` (or any active turn)."""
        with self._lock:
            active = self._active_turn
        if active is None:
            return
        cur_id, loop, task = active
        if turn_id and cur_id != turn_id:
            return
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(task.cancel)

    def start_turn(
        self,
        *,
        turn_id: str,
        fleet_key: str,
        messages: Sequence[Mapping[str, Any]],
        max_tokens: int,
        send: Callable[[dict[str, Any]], None],
    ) -> None:
        """Stream one multi-turn chat request in the background with live cancellation."""
        self.cancel_turn("")
        clean_messages = [
            {"role": str(m.get("role") or "user"), "content": str(m.get("content") or "")}
            for m in messages
            if isinstance(m, Mapping) and str(m.get("content") or "").strip()
        ]
        limit_tokens = max(1, int(max_tokens or 256))

        def worker() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            tracker = self._resolve_tracker(fleet_key)
            redactor = Redactor(self._board_secrets(tracker))
            streamed_text: list[str] = []
            streamed_reasoning: list[str] = []

            def on_text(delta: str) -> None:
                if not delta:
                    return
                safe = redactor.text(delta)
                streamed_text.append(safe)
                send({"type": "ask_chunk", "turn_id": turn_id, "kind": "text", "text": safe})

            def on_reasoning(delta: str) -> None:
                if not delta:
                    return
                safe = redactor.text(delta)
                streamed_reasoning.append(safe)
                send(
                    {
                        "type": "ask_chunk",
                        "turn_id": turn_id,
                        "kind": "reasoning",
                        "text": safe,
                    }
                )

            coro = self._ask_async(
                fleet_key=fleet_key,
                tracker=tracker,
                messages=clean_messages,
                max_tokens=limit_tokens,
                redactor=redactor,
                on_text=on_text,
                on_reasoning=on_reasoning,
            )
            task = loop.create_task(coro)
            with self._lock:
                self._active_turn = (turn_id, loop, task)
            try:
                result = loop.run_until_complete(task)
            except asyncio.CancelledError:
                send(
                    {
                        "type": "ask_done",
                        "turn_id": turn_id,
                        "cancelled": True,
                        "error": "",
                        "reply": "".join(streamed_text),
                        "reasoning": "".join(streamed_reasoning),
                        "engines": {"prefill": None, "decode": None},
                        "ttft_s": None,
                        "tokens_per_second": None,
                        "output_tokens": None,
                        "reasoning_tokens": None,
                        "reasoning_seconds": None,
                        "cache_share": None,
                        "model": None,
                        "router": "",
                    }
                )
                return
            except Exception as exc:
                send(
                    {
                        "type": "ask_done",
                        "turn_id": turn_id,
                        "cancelled": False,
                        "error": redactor.text(str(exc) or type(exc).__name__),
                        "reply": "".join(streamed_text),
                        "reasoning": "".join(streamed_reasoning),
                        "engines": {"prefill": None, "decode": None},
                        "ttft_s": None,
                        "tokens_per_second": None,
                        "output_tokens": None,
                        "reasoning_tokens": None,
                        "reasoning_seconds": None,
                        "cache_share": None,
                        "model": None,
                        "router": "",
                    }
                )
                return
            finally:
                with self._lock:
                    if self._active_turn is not None and self._active_turn[0] == turn_id:
                        self._active_turn = None
                pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for p in pending:
                    p.cancel()
                if pending:
                    with contextlib.suppress(Exception):
                        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.close()

            raw_engines = result.get("engines")
            eng_map = raw_engines if isinstance(raw_engines, Mapping) else {}
            cache_share = format_cache_share(
                result.get("prefix_cache")
                if isinstance(result.get("prefix_cache"), Mapping)
                else None
            )
            send(
                {
                    "type": "ask_done",
                    "turn_id": turn_id,
                    "cancelled": False,
                    "error": "",
                    "reply": redactor.text(str(result.get("reply") or "".join(streamed_text))),
                    "reasoning": redactor.text(
                        str(result.get("reasoning") or "".join(streamed_reasoning))
                    ),
                    "engines": {
                        "prefill": eng_map.get("prefill"),
                        "decode": eng_map.get("decode"),
                    },
                    "ttft_s": result.get("ttft_s"),
                    "tokens_per_second": result.get("tokens_per_second"),
                    "output_tokens": result.get("output_tokens"),
                    "reasoning_tokens": result.get("reasoning_tokens"),
                    "reasoning_seconds": result.get("reasoning_seconds"),
                    "cache_share": cache_share,
                    "model": result.get("model"),
                    "router": redactor.text(str(result.get("router") or "")),
                    "fleet": result.get("fleet"),
                }
            )

        threading.Thread(target=worker, name=f"app-ask-{turn_id}", daemon=True).start()

    def _resolve_tracker(self, fleet_key: str) -> Tracker | None:
        """Resolve `fleet_key` by location or saved fleet name to an active `Tracker`."""
        if not fleet_key or fleet_key == ENDPOINT_TARGET:
            return None
        direct = self._board.tracker(fleet_key)
        if direct is not None:
            return direct
        snap = self._board.snapshot()
        for item in snap.get("fleets") or ():
            if item.get("name") == fleet_key:
                return self._board.tracker(str(item["location"]))
        return None

    async def _ask_async(
        self,
        *,
        fleet_key: str,
        tracker: Tracker | None,
        messages: Sequence[Mapping[str, Any]],
        max_tokens: int,
        redactor: Redactor,
        on_text: Callable[[str], None],
        on_reasoning: Callable[[str], None],
    ) -> dict[str, Any]:
        """Stream one chat turn against a local, remote, or multi-fleet endpoint router."""
        api_map = fleet_ask.api_headers_from(os.environ)
        if fleet_key == ENDPOINT_TARGET:
            url, first_model = self._resolve_endpoint_target()
            return await fleet_ask.ask_remote(
                [url],
                messages=messages,
                max_tokens=max_tokens,
                model=first_model or None,
                api_headers=api_map,
                on_text=on_text,
                on_reasoning=on_reasoning,
            )

        if tracker is None:
            snap = self._board.snapshot()
            fleets = snap.get("fleets") or ()
            if not fleets:
                raise ValueError("no fleet is running; start or connect a fleet first")
            tracker = self._board.tracker(str(fleets[0]["location"]))
            if tracker is None:
                raise ValueError("selected fleet is no longer tracked")

        source = tracker.source
        saved = source.saved
        if saved is None or (saved.target == "local" and not saved.host):
            root = Path(source.location)
            address = source.address.rstrip("/")
            if not address and (root / "instance.json").is_file():
                address = str(lifecycle.instance(root).get("router_url") or "").rstrip("/")
            if not address:
                raise ValueError(f"fleet {source.name} is stopped")
            ctrl = headers(source.tokens[0]) if source.tokens else {}
            return await fleet_ask.ask_remote(
                [address],
                messages=messages,
                max_tokens=max_tokens,
                model=source.model,
                api_headers=api_map,
                control_headers=ctrl,
                on_text=on_text,
                on_reasoning=on_reasoning,
            )

        if saved.host:
            remote_run = RemoteRun(saved.host, saved.run)
            try:
                sock = remote_run.socket()
                url = remote_run.address.rstrip("/")
                tpl = remote_run.documents.get("template.json") or {}
                if remote_run.token:
                    redactor.secrets.add(remote_run.token)
                ctrl = headers(remote_run.token) if remote_run.token else {}
                return await fleet_ask.ask_remote(
                    [url],
                    messages=messages,
                    max_tokens=max_tokens,
                    model=(tpl.get("model") or {}).get("served_name"),
                    api_headers=api_map,
                    control_headers=ctrl,
                    sockets={url: sock},
                    on_text=on_text,
                    on_reasoning=on_reasoning,
                )
            finally:
                remote_run.close()

        if saved.target == "kubernetes":
            loaded_k8s: Mapping[str, str] = {}
            if saved.fleet:
                loaded_k8s = fleet_spec.load(
                    Path(saved.fleet), target="kubernetes", environ=os.environ
                ).env
            ns = loaded_k8s.get("NARWHAL_KUBERNETES_NAMESPACE") or saved.namespace or "narwhal"
            merged_k8s = {**os.environ, **loaded_k8s}
            k8s_api = fleet_ask.api_headers_from(merged_k8s)
            ctrl_k8s: dict[str, str] | None = None
            tok = merged_k8s.get("NARWHAL_ROUTER_TOKEN", "").strip()
            if not tok:
                with contextlib.suppress(Exception):
                    tok = explain.read_k8s_router_token(ns, environ=merged_k8s)
            if tok:
                redactor.secrets.add(tok)
                ctrl_k8s = {fleet_ask.CONTROL_HEADER: tok}
            last_err: Exception | None = None
            for target in (f"svc/{HAPROXY}", *ROUTER_PODS):
                try:
                    with explain.kubernetes_port_forward(ns, target, HAPROXY_PORT) as fwd_url:
                        return await fleet_ask.ask_remote(
                            [fwd_url],
                            messages=messages,
                            max_tokens=max_tokens,
                            model=loaded_k8s.get("NARWHAL_ENGINE_MODEL_NAME"),
                            api_headers=k8s_api,
                            control_headers=ctrl_k8s,
                            on_text=on_text,
                            on_reasoning=on_reasoning,
                            require_ready=True,
                        )
                except (OSError, TimeoutError, httpx.HTTPError) as exc:
                    last_err = exc
            raise RuntimeError(f"cannot reach router in namespace {ns}: {last_err}")

        path = Path(saved.fleet)
        base_dir = Path(saved.directory) if saved.directory else path.parent
        loaded_ssh = fleet_spec.load(path, target="ssh", environ=os.environ, base=base_dir).env
        merged_ssh = {**os.environ, **loaded_ssh}
        tok_ssh = loaded_ssh.get("NARWHAL_ROUTER_TOKEN", "").strip()
        if tok_ssh:
            redactor.secrets.add(tok_ssh)
        ctrl_ssh = headers(tok_ssh) if tok_ssh else {}
        urls = [
            loaded_ssh[name].rstrip("/") for name, _ in fleet_cli.ROUTERS if loaded_ssh.get(name)
        ]
        with tempfile.TemporaryDirectory(prefix="narwhal-ask-") as folder:
            fwd_env = {**fleet_spec.workstation(os.environ), **loaded_ssh}
            with fleet_cli.forwarded(fwd_env, Path(folder)) as reach:
                return await fleet_ask.ask_remote(
                    urls,
                    messages=messages,
                    max_tokens=max_tokens,
                    model=loaded_ssh.get("NARWHAL_ENGINE_MODEL_NAME"),
                    api_headers=fleet_ask.api_headers_from(merged_ssh),
                    control_headers=ctrl_ssh,
                    sockets=reach.sockets,
                    on_text=on_text,
                    on_reasoning=on_reasoning,
                )

    def stop_demo(self) -> None:
        """Stop an active two-phase `dev demo` load run."""
        with self._lock:
            active = self._active_demo
        if active is not None:
            active.cancel()

    def start_demo(
        self,
        *,
        fleet_key: str,
        phase_seconds: float,
        concurrency: int,
        send: Callable[[dict[str, Any]], None],
    ) -> None:
        """Run two-phase `dev demo` traffic in the background and push live progress updates."""
        self.stop_demo()
        tracker: Tracker | None = None
        extra: dict[str, Any] = {}
        if fleet_key == ENDPOINT_TARGET:
            redactor = Redactor(self._board_secrets(None))
            try:
                address, model = self._resolve_endpoint_target()
            except ValueError as exc:
                send(
                    {
                        "type": "demo_status",
                        "running": False,
                        "note": "",
                        "requests": 0,
                        "failed": 0,
                        "error": redactor.text(str(exc)),
                    }
                )
                return
            model = model or "served-model"
        else:
            tracker = self._resolve_tracker(fleet_key)
            if tracker is None:
                snap = self._board.snapshot()
                fleets = snap.get("fleets") or ()
                tracker = self._board.tracker(str(fleets[0]["location"])) if fleets else None
            redactor = Redactor(self._board_secrets(tracker))
            if tracker is None or not tracker.source.address:
                send(
                    {
                        "type": "demo_status",
                        "running": False,
                        "note": "",
                        "requests": 0,
                        "failed": 0,
                        "error": "select a running local fleet to run the two-phase demo load",
                    }
                )
                return
            source = tracker.source
            address = source.address
            root = Path(source.location)
            model = source.model or ""
            with contextlib.suppress(Exception):
                if (root / "template.json").is_file():
                    tpl = lifecycle.read(root / "template.json")
                    extra = dict(tpl.get("request") or {})
                    model = model or str((tpl.get("model") or {}).get("served_name") or "")
                if not model and (root / "lifecycle.json").is_file():
                    st = lifecycle._read_state(root)
                    model = str(lifecycle.read(Path(st["run"]) / "fleet.json").get("model") or "")
            if not model:
                model = "served-model"

        load = dev_demo.Load(
            address,
            model,
            extra,
            max(1.0, float(phase_seconds or dev_demo.PHASE_SECONDS)),
            max(1, int(concurrency or dev_demo.CONCURRENCY)),
        )
        with self._lock:
            self._active_demo = load

        def runner() -> None:
            sender = threading.Thread(target=load.run, name="app-demo-load", daemon=True)
            sender.start()
            while not load.done.wait(0.5):
                send(
                    {
                        "type": "demo_status",
                        "running": True,
                        "note": load.note() or "starting demo traffic...",
                        "requests": sum(p.requests for p in load.phases),
                        "failed": sum(p.failed for p in load.phases),
                        "error": "",
                    }
                )
            sender.join(2.0)
            err = redactor.text(str(load.error)) if load.error is not None else ""
            total_req = sum(p.requests for p in load.phases)
            total_fail = sum(p.failed for p in load.phases)
            done_note = (
                "Demo load stopped"
                if load.cancelled.is_set()
                else f"Demo completed: {total_req} requests ({total_fail} failed)"
            )
            with self._lock:
                if self._active_demo is load:
                    self._active_demo = None
            send(
                {
                    "type": "demo_status",
                    "running": False,
                    "note": done_note,
                    "requests": total_req,
                    "failed": total_fail,
                    "error": err,
                }
            )

        self._demo_thread = threading.Thread(target=runner, name="app-demo-watch", daemon=True)
        self._demo_thread.start()

    def query_journal(
        self,
        *,
        fleet_key: str,
        filter_mode: str = "recent",
        slow_ms: float | None = None,
        limit: int = 200,
        journal_override: str = "",
    ) -> dict[str, Any]:
        """Read local/rotated request journal rows or return an explicit remote-router fallback."""
        tracker = self._resolve_tracker(fleet_key)
        if tracker is None and not journal_override:
            snap = self._board.snapshot()
            fleets = snap.get("fleets") or ()
            tracker = self._board.tracker(str(fleets[0]["location"])) if fleets else None

        redactor = Redactor(self._board_secrets(tracker))
        fleet_snap = tracker.snapshot() if tracker is not None else None
        slo_map = (fleet_snap or {}).get("slo") or {}
        ttft_slo = float(slo_map.get("ttft_s") or journal_cli.DEFAULT_TTFT_S)
        tpot_slo = float(slo_map.get("tpot_s") or journal_cli.DEFAULT_TPOT_S)
        effective_slow_ms = (
            float(slow_ms) if slow_ms is not None and slow_ms > 0 else round(ttft_slo * 1000.0, 1)
        )

        journal_path: Path | None = None
        if journal_override.strip():
            candidate = Path(journal_override.strip()).expanduser()
            if journal_files(candidate):
                journal_path = candidate
            elif candidate.is_dir():
                with contextlib.suppress(FileNotFoundError):
                    journal_path = journal_cli.resolve_journal(None, candidate)
            else:
                raise FileNotFoundError(f"journal not found: {candidate}")
        elif tracker is not None:
            saved = tracker.source.saved
            if saved is not None and (saved.host or saved.target in ("ssh", "kubernetes")):
                return self._remote_journal_fallback(tracker.source.name, saved, fleet_snap)
            with contextlib.suppress(FileNotFoundError, OSError):
                journal_path = journal_cli.resolve_journal(None, Path(tracker.source.location))

        if journal_path is None and tracker is None and not journal_override.strip():
            with contextlib.suppress(FileNotFoundError, OSError):
                journal_path = journal_cli.resolve_journal(None, None)

        if journal_path is None:
            return {
                "type": "journal_result",
                "fleet": tracker.source.name if tracker is not None else "",
                "mode": "empty",
                "filter": filter_mode,
                "slow_ms": effective_slow_ms,
                "notice": "No request journal found for this fleet yet.",
                "files": [],
                "summary": None,
                "requests": [],
                "router_figures": self._extract_router_figures(fleet_snap),
            }

        files = journal_files(journal_path)
        all_rows, _, _ = journal_cli._parse_rows(files)
        summary = journal_cli.summarize(journal_path, ttft_s=ttft_slo, tpot_s=tpot_slo)
        matched = [
            row
            for row in all_rows
            if journal_cli._matches(
                row,
                slow_ms=effective_slow_ms if filter_mode == "slow" else None,
                failed=filter_mode == "failed",
                retries=filter_mode == "retried",
            )
        ]
        selected_rows = list(reversed(matched[-max(1, limit) :]))
        items = [redactor.value(self._format_request_item(row)) for row in selected_rows]
        return {
            "type": "journal_result",
            "fleet": tracker.source.name if tracker is not None else "",
            "mode": "file",
            "filter": filter_mode,
            "slow_ms": effective_slow_ms,
            "notice": "",
            "files": [redactor.text(str(f)) for f in files],
            "summary": redactor.value(summary),
            "requests": items,
            "router_figures": self._extract_router_figures(fleet_snap),
        }

    @staticmethod
    def _format_request_item(row: Mapping[str, Any]) -> dict[str, Any]:
        """Normalize one raw journal JSONL record for the `Requests` UI screen."""
        timing_keys = (
            "ttft_s",
            "tpot_s",
            "duration_s",
            "queue_s",
            "prefill_s",
            "transfer_s",
            "handoff_s",
            "decode_s",
        )
        timings = {
            key: float(row[key])
            for key in timing_keys
            if isinstance(row.get(key), int | float) and not isinstance(row.get(key), bool)
        }
        raw_failures = row.get("attempt_failures")
        fail_entries: Sequence[Any] = raw_failures if isinstance(raw_failures, list) else ()
        failures = [
            {
                "phase": str(entry.get("phase") or "unknown"),
                "iid": str(entry.get("iid") or entry.get("engine") or "-"),
                "reason": str(entry.get("reason") or entry.get("error") or "failed"),
            }
            for entry in fail_entries
            if isinstance(entry, Mapping)
        ]
        return {
            "rid": str(row.get("rid") or "-"),
            "terminal": str(row.get("terminal") or "unknown"),
            "prefill_iid": str(row.get("prefill_iid") or "-"),
            "decode_iid": str(row.get("decode_iid") or "-"),
            "prefill_role": str(row.get("prefill_role") or "prefill"),
            "single_leg": bool(row.get("single_leg", False)),
            "lending": journal_cli._is_lending(row),
            "retried": journal_cli._has_retry(row),
            "attempts": int(row.get("attempts") or (len(failures) + 1 if failures else 1)),
            "input_len": int(row.get("input_len") or 0),
            "output_len": int(row["output_len"])
            if isinstance(row.get("output_len"), int)
            else None,
            "cached_tokens": journal_cli._placed_cached_tokens(row),
            "ttft_s": timings.get("ttft_s"),
            "tpot_s": timings.get("tpot_s"),
            "duration_s": timings.get("duration_s"),
            "timings": timings,
            "attempt_failures": failures,
            "error": str(row.get("error") or ""),
        }

    @staticmethod
    def _extract_router_figures(fleet_snap: Mapping[str, Any] | None) -> dict[str, Any] | None:
        """Extract rolling router latency and throughput figures from a fleet snapshot."""
        if not isinstance(fleet_snap, Mapping):
            return None
        figs = fleet_snap.get("figures")
        fig_map: Mapping[str, Any] = figs if isinstance(figs, Mapping) else {}
        raw_ttft = fig_map.get("ttft_s")
        ttft: Mapping[str, Any] = raw_ttft if isinstance(raw_ttft, Mapping) else {}
        raw_tpot = fig_map.get("tpot_s")
        tpot: Mapping[str, Any] = raw_tpot if isinstance(raw_tpot, Mapping) else {}
        raw_rps = fig_map.get("requests_per_second")
        rps: Mapping[str, Any] = raw_rps if isinstance(raw_rps, Mapping) else {}
        raw_tps = fig_map.get("output_tokens_per_second")
        tps: Mapping[str, Any] = raw_tps if isinstance(raw_tps, Mapping) else {}
        return {
            "reachable": bool(fleet_snap.get("reachable")),
            "address": str(fleet_snap.get("address") or ""),
            "target": str(fleet_snap.get("target") or ""),
            "model": fleet_snap.get("model"),
            "served": fleet_snap.get("served", 0),
            "failed": fleet_snap.get("failed", 0),
            "unserved": fleet_snap.get("unserved", 0),
            "attainment": fleet_snap.get("attainment"),
            "switches": fleet_snap.get("switches", 0),
            "window_s": fleet_snap.get("window_s"),
            "ttft_p50": ttft.get("p50"),
            "ttft_p95": ttft.get("p95"),
            "tpot_p50": tpot.get("p50"),
            "tpot_p95": tpot.get("p95"),
            "requests_per_second": rps.get("value"),
            "output_tokens_per_second": tps.get("value"),
        }

    @classmethod
    def _remote_journal_fallback(
        cls,
        name: str,
        saved: SavedFleet,
        fleet_snap: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        """Build an explicit remote-journal notice with live router figures fallback."""
        where = (
            saved.host
            if saved.host
            else (
                f"Kubernetes namespace {saved.namespace or 'narwhal'}"
                if saved.target == "kubernetes"
                else "the remote SSH router host"
            )
        )
        notice = (
            f"The request journal for {name} is on {where}, out of direct reach from this "
            "computer. Displaying live router figures instead."
        )
        return {
            "type": "journal_result",
            "fleet": name,
            "mode": "remote",
            "filter": "recent",
            "slow_ms": 1000.0,
            "notice": notice,
            "remote_host": where,
            "files": [],
            "summary": None,
            "requests": [],
            "router_figures": cls._extract_router_figures(fleet_snap),
        }
