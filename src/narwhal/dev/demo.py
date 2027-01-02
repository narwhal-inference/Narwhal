"""Two-phase load generator for `narwhal dev demo` that triggers engine role switches."""

from __future__ import annotations

import asyncio
import contextlib
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

import httpx

from . import ask, lifecycle, watch

PHASE_SECONDS = 30.0
CONCURRENCY = 8
REPLY_TOKENS = 200
PROMPT_TOKENS = 2
SETTLE_S = 4.0
RETRY_PAUSE_S = 0.2
LONG_PROMPT = "Summarize these notes in one word. " + " ".join(
    [
        "The quarterly report covers revenue, costs, hiring, product launches and regional "
        "performance across every market."
    ]
    * 30
)


def _estimate_prompt_tokens(prompt: str | None) -> int:
    """Estimate the input token count of `prompt` or the built-in short prompt pool."""
    if prompt is not None:
        return max(1, round(len(prompt) / 4))
    mean_chars = sum(len(item) for item in ask.PROMPTS) / max(1, len(ask.PROMPTS))
    return max(1, round(mean_chars / 4))


@dataclass
class Phase:
    """One demo load phase and its request counts."""

    name: str
    max_tokens: int
    prompt: str | None
    requests: int = 0
    failed: int = 0
    started: float | None = None
    elapsed_s: float = 0.0
    answers: list[ask.Answer] = field(default_factory=list)


class Load:
    """Demo load that sends long replies and then long prompts at a fixed concurrency."""

    def __init__(
        self,
        url: str,
        model: str,
        extra: dict[str, Any],
        seconds: float,
        concurrency: int,
        transport: Any = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Initialize the two-phase load generator against `url`."""
        self.url, self.model, self.extra = url, model, extra
        self.seconds, self.concurrency = seconds, concurrency
        self.transport, self.clock = transport, clock
        self.phases = [
            Phase("long replies", REPLY_TOKENS, None),
            Phase("long prompts", PROMPT_TOKENS, LONG_PROMPT),
        ]
        self.current: Phase | None = None
        self.cancelled = threading.Event()
        self.done = threading.Event()
        self.ended: float | None = None
        self.error: BaseException | None = None
        self._running: tuple[asyncio.AbstractEventLoop, asyncio.Task[Any]] | None = None

    def note(self) -> str | None:
        """Format the current phase progress line for the live view."""
        phase = self.current
        if phase is None or phase.started is None:
            return "load finished" if self.done.is_set() else None
        left = max(0.0, self.seconds - (self.clock() - phase.started))
        number = self.phases.index(phase) + 1
        return (
            f"phase {number} of {len(self.phases)}: {phase.name}, {left:.0f} s left, "
            f"{self.concurrency} in flight"
        )

    def progress(self) -> dict[str, Any] | None:
        """Build structured phase progress and token-shape metadata for the live watch panel."""
        phase = self.current
        if phase is None or phase.started is None:
            if not self.done.is_set():
                return None
            return {
                "phase": len(self.phases),
                "total_phases": len(self.phases),
                "name": "load finished",
                "elapsed_s": self.seconds,
                "duration_s": self.seconds,
                "prompt_tokens": None,
                "output_tokens": None,
                "concurrency": self.concurrency,
                "requests_per_s": None,
                "done": True,
            }
        raw_elapsed = max(0.0, self.clock() - phase.started)
        elapsed = min(self.seconds, raw_elapsed)
        number = self.phases.index(phase) + 1
        rate = phase.requests / raw_elapsed if raw_elapsed >= 0.25 and phase.requests > 0 else None
        return {
            "phase": number,
            "total_phases": len(self.phases),
            "name": phase.name,
            "elapsed_s": elapsed,
            "duration_s": self.seconds,
            "prompt_tokens": _estimate_prompt_tokens(phase.prompt),
            "output_tokens": phase.max_tokens,
            "concurrency": self.concurrency,
            "requests_per_s": rate,
            "done": False,
        }

    def cancel(self) -> None:
        """Stop the load before its phases end."""
        self.cancelled.set()
        if (running := self._running) is not None:
            loop, task = running
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(task.cancel)

    def settled(self) -> bool:
        """Return True when the settle window has elapsed after the load ended."""
        return self.ended is not None and self.clock() - self.ended >= SETTLE_S

    async def _phase(self, phase: Phase) -> None:
        """Send requests for `phase` until its deadline expires or cancellation."""
        if (task := asyncio.current_task()) is not None:
            self._running = (asyncio.get_running_loop(), task)
        phase.started = self.clock()
        self.current = phase
        deadline = phase.started + self.seconds
        async with httpx.AsyncClient(
            timeout=ask.REQUEST_TIMEOUT_S,
            trust_env=False,
            transport=self.transport,
            limits=httpx.Limits(max_connections=self.concurrency),
        ) as client:

            async def worker(slot: int) -> None:
                """Drive sequential requests for one concurrency slot until `deadline`."""
                sent = slot
                while self.clock() < deadline and not self.cancelled.is_set():
                    text = phase.prompt or ask.PROMPTS[sent % len(ask.PROMPTS)]
                    sent += self.concurrency
                    body = ask._body(self.model, text, phase.max_tokens, self.extra)
                    answer = await ask.ask(client, self.url, body)
                    phase.requests += 1
                    phase.answers.append(answer)
                    if not answer.ok:
                        phase.failed += 1
                        await asyncio.sleep(RETRY_PAUSE_S)

            try:
                await asyncio.gather(*(worker(slot) for slot in range(self.concurrency)))
            finally:
                phase.elapsed_s = max(0.0, self.clock() - phase.started)

    def run(self) -> None:
        """Run every phase in turn and record when the load ends."""
        try:
            for phase in self.phases:
                if self.cancelled.is_set():
                    break
                asyncio.run(self._phase(phase))
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self.error = exc
        finally:
            self.current = None
            self.ended = self.clock()
            self.done.set()


def run(
    root: Path,
    *,
    seconds: float = PHASE_SECONDS,
    concurrency: int = CONCURRENCY,
    interval: float = 1.0,
    fetch: watch.Fetch | None = None,
    transport: Any = None,
    out: TextIO | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict:
    """Drive demo traffic under the live view and return request and role-switch counts."""
    if not seconds > 0 or concurrency < 1:
        raise ValueError("--phase-seconds and --concurrency must be positive")
    config = lifecycle.instance(root)
    state = lifecycle._read_state(root) if (root / "lifecycle.json").exists() else {}
    if state.get("phase") not in ask.PHASES:
        raise ValueError(
            f"dev demo requires a launched instance; this one is {state.get('phase', 'stopped')}"
        )
    url = config["router_url"]
    model = lifecycle.read(Path(state["run"]) / "fleet.json")["model"]
    extra = lifecycle.read(root / "template.json").get("request", {})
    fetch = fetch or watch.local_fetch(root)
    out = out or sys.stdout
    load = Load(url, model, extra, seconds, concurrency, transport, clock)
    sender = threading.Thread(target=load.run, name="dev-demo-load", daemon=True)
    sender.start()
    interrupted = False
    if out.isatty():
        watch._live(
            url,
            watch._context(root, config, interval),
            interval,
            None,
            fetch,
            out,
            clock,
            sleep,
            stop=load.settled,
            note=load.note,
            workload=load.progress,
        )
        interrupted = not load.done.is_set()
    try:
        while sender.is_alive():
            sender.join(0.2)
    except KeyboardInterrupt:
        interrupted = True
    if interrupted:
        load.cancel()
        sender.join()
    if load.error is not None:
        raise load.error
    final = watch.view(None, watch.parse(clock(), *fetch(url)))
    roles = [engine["role"] for engine in final["engines"]]
    return {
        "status": "interrupted" if interrupted else "completed",
        "concurrency": concurrency,
        "phase_seconds": seconds,
        "phases": [
            {"name": phase.name, "requests": phase.requests, "failed": phase.failed}
            for phase in load.phases
        ],
        "requests": sum(phase.requests for phase in load.phases),
        "failed": sum(phase.failed for phase in load.phases),
        "role_switches": final["role_switches"],
        "split": {"prefill": roles.count("prefill"), "decode": roles.count("decode")},
    }
