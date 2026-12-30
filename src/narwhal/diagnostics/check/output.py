"""Output verification for requests split across prefill and decode engines."""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

import httpx
from rich import box
from rich.console import Console
from rich.table import Table
from rich.text import Text

from ... import command_results as results
from ...backends import load as load_backend
from ...config import EngineSpec, FleetConfig
from ...engines.engine_key import EngineKey
from ...engines.validation import can_produce
from ...observability.tools import ToolActivity
from ...profiling.calibration import verify_calibration
from ...profiling.probe.drain import router_headers
from ...profiling.probe.engine import cache_block_tokens
from ...terminal.activity_view import live_activity
from ...terminal.console import active_theme, interactive_console
from ...types import Role

REQUESTS = 300
CONCURRENCY = 4
CODE_DIGITS = 8
OUTPUT_TOKENS = 64
MIN_PROMPT_TOKENS = 256
ROUNDS = 4
REFUSAL_WAIT_S = 1.0
JOURNAL_WAIT_S = 30.0
COMPLETIONS = "/v1/completions"
FILLER = (
    "The harbor was quiet in the morning. A baker opened the shop and swept the floor. "
    "Two boats left the pier, and a train crossed the bridge behind the old mill. "
)
QUESTION = "\nQuestion: What is the secret code?\nAnswer: The secret code is"


@dataclass(frozen=True)
class Prompt:
    """Prompt token IDs and the secret code expected in the completion."""

    tokens: list[int]
    code: str


Ask = Callable[[Prompt], Awaitable[str]]


def prompt_lengths(block: int, longest: int) -> tuple[int, ...]:
    """Choose prompt lengths straddling a KV block boundary and filling the calibrated limit."""
    # Pick a block-size multiple, which SGLang can report as a single token.
    boundary = -(-MIN_PROMPT_TOKENS // block) * block
    # First-token calibration reserves two output tokens beyond its longest prompt.
    return boundary - 1, boundary, boundary + 1, longest + 2 - OUTPUT_TOKENS


class PromptMaker:
    """Generator for exact-length prompts with a code at a random position."""

    def __init__(self, tokenize: Callable[..., Awaitable[list[int]]]) -> None:
        self.tokenize = tokenize
        self.start: list[int] = []
        self.filler: list[int] = []
        self.question: list[int] = []

    async def make(self, length: int) -> Prompt:
        """Build an exact-length prompt with a random secret code inserted."""
        if not self.filler:
            self.filler = await self.tokenize(FILLER)
            self.question = await self.tokenize(QUESTION)
            special = await self.tokenize(FILLER, special=True)
            if special[-len(self.filler) :] == self.filler:
                self.start = special[: -len(self.filler)]
        code = "".join(secrets.choice("0123456789") for _ in range(CODE_DIGITS))
        sentence = await self.tokenize(f"\nThe secret code is {code}.\n")
        room = length - len(self.start) - len(sentence) - len(self.question)
        if room < 0:
            raise ValueError(f"a prompt of {length} tokens is too short for a code")
        filler = (self.filler * (room // len(self.filler) + 1))[:room]
        at = secrets.randbelow(room + 1)
        tokens = [*self.start, *filler[:at], *sentence, *filler[at:], *self.question]
        return Prompt(tokens, code)


def has_code(text: str, code: str) -> bool:
    """Return True when `text` contains `code` after stripping whitespace, commas, and hyphens."""
    return code in re.sub(r"[\s,-]", "", text)


def split(row: dict[str, Any]) -> bool:
    """Return True when a request completed on its first attempt across two distinct engines."""
    pair = row.get("prefill_iid"), row.get("decode_iid")
    return None not in pair and pair[0] != pair[1] and row.get("attempts") == 1


def journal_rows(journal: Path, wanted: set[str]) -> dict[str, dict[str, Any]]:
    """Read matching rows from the active and rotated request journals, keyed by `client_rid`."""
    rows = {}
    for path in (journal.with_name(journal.name + ".1"), journal):
        if not path.exists():
            continue
        for line in path.read_text(errors="replace").splitlines():
            if '"client_rid"' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("client_rid") in wanted:
                rows[row["client_rid"]] = row
    return rows


async def await_rows(journal: Path, wanted: set[str]) -> dict[str, dict[str, Any]]:
    """Poll the request journal until all `wanted` IDs appear or the timeout expires."""
    deadline = time.monotonic() + JOURNAL_WAIT_S
    while len(rows := journal_rows(journal, wanted)) < len(wanted):
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(0.5)
    return rows


@dataclass(frozen=True)
class PhaseRow:
    """Recorded summary row for one phase of `narwhal check output`."""

    phase: str
    status: str
    verified: str
    detail: str


def render_output_summary(
    console: Console,
    *,
    lengths: tuple[int, ...],
    rows: list[PhaseRow],
    passed: bool,
) -> None:
    """Print a frameless `box.SIMPLE_HEAD` summary table for `narwhal check output`."""
    theme = active_theme()
    ascii_only = console.options.ascii_only
    ok_mark = "+" if ascii_only else "✓"
    fail_mark = "x" if ascii_only else "✗"
    sep = "  |  " if ascii_only else "  ·  "
    head_mark = ok_mark if passed else fail_mark
    head_style = theme.ok if passed else theme.bad
    verdict = "passed" if passed else "failed"
    token_list = ", ".join(map(str, lengths))
    console.print(
        Text.assemble(
            (f"{head_mark} ", head_style),
            ("Output check ", theme.strong),
            (verdict, head_style),
            (f"{sep}prompt tokens: {token_list}" if token_list else "", theme.muted),
        )
    )
    table = Table(box=box.SIMPLE_HEAD, pad_edge=False)
    table.add_column("Phase", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    table.add_column("Verified", justify="right", no_wrap=True)
    table.add_column("Detail")
    for item in rows:
        is_ok = item.status == "ok"
        mark = ok_mark if is_ok else fail_mark
        style = theme.ok if is_ok else theme.bad
        table.add_row(
            item.phase,
            Text(f"{mark} {item.status}", style=style),
            item.verified,
            Text(item.detail, style=theme.muted if is_ok else theme.bad),
        )
    console.print(table)


class OutputCheck:
    """End-to-end completion check comparing single-engine and router-split responses."""

    def __init__(
        self,
        cfg: FleetConfig,
        router_url: str,
        journal: Path,
        requests: int = REQUESTS,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        activity: ToolActivity | None = None,
    ) -> None:
        self.cfg = cfg
        self.router_url = router_url.rstrip("/")
        self.journal = journal
        self.requests = requests
        self.transport = transport
        self.activity = activity if activity is not None else ToolActivity("check-output")
        self.backend = load_backend(cfg.backend)
        self.prompts = PromptMaker(self.tokenize)
        self.engine: EngineSpec = cfg.engines[0]
        self._summary_rows: list[PhaseRow] = []
        self._quiet = False

    @property
    def summary_rows(self) -> list[PhaseRow]:
        """Recorded phase summary rows from the latest output check run."""
        return list(self._summary_rows)

    async def run(self) -> int:
        """Run the output check and return its exit status."""
        if not self.journal.is_file():
            raise ValueError(f"{self.journal} is not a journal file")
        console = interactive_console(json=results.json_mode())
        self._quiet = console is not None
        self._summary_rows = []
        engine_ids = [spec.iid for spec in self.cfg.engines]
        self.activity.set_engines_order(engine_ids)
        self.activity.use(engine_ids)
        self.activity.plan(self.requests * 2)
        self.activity.record_gate("lengths", "running", detail="probing KV block size")
        self.activity.record_gate("baseline", "pending")
        self.activity.record_gate("router split", "pending")
        lengths: tuple[int, ...] = ()
        with live_activity(self.activity, title="narwhal check output", console=console):
            key = EngineKey(self.cfg, transport=self.transport)
            async with (
                key.client(
                    timeout=self.cfg.request_timeout_s, transport=self.transport
                ) as self.engines,
                httpx.AsyncClient(
                    timeout=self.cfg.request_timeout_s, transport=self.transport
                ) as self.router,
            ):
                self.engine = await self.prefill_engine()
                lengths = await self.lengths(key)
                self.activity.record_gate(
                    "lengths", "ok", detail=", ".join(map(str, lengths)) + " tokens"
                )
                if not self._quiet:
                    print(f"output: prompts of {', '.join(map(str, lengths))} tokens")
                status = await self.compare(lengths)
        if console is not None:
            render_output_summary(
                console,
                lengths=lengths,
                rows=self._summary_rows,
                passed=status == 0,
            )
        return status

    async def compare(self, lengths: tuple[int, ...]) -> int:
        """Send coded prompts to one engine and through the router, and report missing codes."""
        baseline_done = 0

        def on_baseline_step() -> None:
            nonlocal baseline_done
            baseline_done += 1
            self.activity.advance(1)
            self.activity.record_gate(
                "baseline",
                "running",
                detail=f"{self.engine.iid} alone: {baseline_done}/{self.requests} prompts",
            )

        self.activity.record_gate(
            "baseline", "running", detail=f"generating {self.requests} coded prompts"
        )
        alone = await self.missing(
            await self.make(lengths, self.requests),
            self.ask_engine,
            on_step=on_baseline_step,
        )
        if alone:
            if self.engine.iid not in await self.prefill_engines():
                raise ValueError(f"{self.engine.iid} left the prefill role, so run the check again")
            self.activity.record_gate("baseline", "fail")
            passed_alone = self.requests - len(alone)
            problem = (
                f"invalid run: {len(alone)} of {self.requests} prompts to {self.engine.iid} alone "
                f"did not return their code ({alone[0]})"
            )
            self._summary_rows.append(
                PhaseRow(
                    f"Single engine ({self.engine.iid})",
                    "fail",
                    f"{passed_alone}/{self.requests}",
                    problem,
                )
            )
            return self.failed("output_check_invalid", problem)
        self.activity.record_gate("baseline", "ok")
        self._summary_rows.append(
            PhaseRow(
                f"Single engine ({self.engine.iid})",
                "ok",
                f"{self.requests}/{self.requests}",
                "all baseline prompts returned their codes",
            )
        )
        if not self._quiet:
            print(
                f"  ok    {self.engine.iid} alone returned {self.requests} of {self.requests} codes"
            )
        self.activity.record_gate(
            "router split", "running", detail=f"0/{self.requests} split requests verified"
        )
        counted = 0
        split_pairs: set[str] = set()
        for round_idx in range(ROUNDS):
            needed = self.requests - counted
            prompts = await self.make(lengths, needed)
            served: set[str] = set()
            round_done = 0

            def on_router_step(
                round_num: int = round_idx + 1,
                round_total: int = len(prompts),
            ) -> None:
                nonlocal round_done
                round_done += 1
                self.activity.record_gate(
                    "router split",
                    "running",
                    detail=f"round {round_num}: {round_done}/{round_total} prompts sent",
                )

            if wrong := await self.missing(
                prompts,
                partial(self.ask_router, served=served),
                on_step=on_router_step,
            ):
                self.activity.record_gate("router split", "fail")
                problem = (
                    f"{len(wrong)} of {len(prompts)} prompts through the router did not return "
                    f"their code ({wrong[0]})"
                )
                self._summary_rows.append(
                    PhaseRow(
                        "Router split requests",
                        "fail",
                        f"{counted}/{self.requests}",
                        problem,
                    )
                )
                return self.failed("output_check_failed", problem)
            rows = await await_rows(self.journal, served)
            if unknown := len(served) - len(rows):
                self.activity.record_gate("router split", "fail")
                problem = f"{self.journal} has no row for {unknown} requests"
                self._summary_rows.append(
                    PhaseRow(
                        "Router split requests",
                        "fail",
                        f"{counted}/{self.requests}",
                        problem,
                    )
                )
                return self.failed("output_check_failed", problem)
            newly_split = 0
            for row in rows.values():
                if split(row):
                    newly_split += 1
                    prefill_iid = str(row["prefill_iid"])
                    decode_iid = str(row["decode_iid"])
                    split_pairs.add(f"{prefill_iid}->{decode_iid}")
                    self.activity.record_pair(prefill_iid, decode_iid, "ok")
            advance_by = max(0, min(self.requests, counted + newly_split) - counted)
            if advance_by:
                self.activity.advance(advance_by)
            counted += newly_split
            self.activity.record_gate(
                "router split",
                "running",
                detail=f"{min(counted, self.requests)}/{self.requests} split requests verified",
            )
            if counted >= self.requests:
                self.activity.record_gate("router split", "ok")
                pairs_note = (
                    f"pairs: {', '.join(sorted(split_pairs))}"
                    if split_pairs
                    else "split across prefill and decode engines"
                )
                self._summary_rows.append(
                    PhaseRow(
                        "Router split requests",
                        "ok",
                        f"{counted}/{counted}",
                        pairs_note,
                    )
                )
                if not self._quiet:
                    print(f"  ok    {counted} of {counted} split requests returned their codes")
                results.set_data({"requests": counted, "prompt_tokens": list(lengths)})
                return 0
        self.activity.record_gate("router split", "fail")
        problem = f"only {counted} of {self.requests} requests used two engines without a retry"
        self._summary_rows.append(
            PhaseRow(
                "Router split requests",
                "fail",
                f"{counted}/{self.requests}",
                problem,
            )
        )
        return self.failed("output_check_failed", problem)

    async def make(self, lengths: tuple[int, ...], count: int) -> list[Prompt]:
        """Generate `count` prompts cycling through `lengths`."""
        return [await self.prompts.make(lengths[n % len(lengths)]) for n in range(count)]

    def failed(self, code: str, problem: str) -> int:
        """Record an output-check failure and return exit status 1."""
        if not self._quiet:
            print(f"  FAIL  {problem}")
        results.record_error(code, problem, stage="output")
        return 1

    async def prefill_engines(self) -> list[str]:
        """Return non-ejected engine IDs currently in the prefill pool."""
        url = f"{self.router_url}/narwhal/state"
        response = await self.router.get(url, headers=router_headers())
        response.raise_for_status()
        try:
            state = response.json()
            held, ejected = state["pools"][Role.PREFILL.value], state["ejected"]
        except (ValueError, LookupError, TypeError) as error:
            raise ValueError(f"{url} didn't return engine pools") from error
        return [iid for iid in held if iid not in ejected]

    async def prefill_engine(self) -> EngineSpec:
        """Return the first configured prefill-capable engine active in the prefill pool."""
        held = await self.prefill_engines()
        for spec in self.cfg.engines:
            if spec.iid in held and can_produce(spec):
                return spec
        raise ValueError("none of the prefill engines in the fleet file are in service")

    async def lengths(self, key: EngineKey) -> tuple[int, ...]:
        """Compute test prompt lengths from the engine's KV block size and fleet calibration."""
        block = await cache_block_tokens(self.engines, self.engine.url, self.backend.metrics)
        if block is None:
            raise ValueError(f"{self.engine.iid} didn't report a KV block size")
        calibration = await verify_calibration(self.cfg, key=key, transport=self.transport)
        if calibration.longest_input_tokens is None:
            problems = "; ".join(calibration.problems) or calibration.status
            raise ValueError(f"the output check requires a first-token calibration: {problems}")
        return prompt_lengths(block, calibration.longest_input_tokens)

    async def tokenize(self, text: str, *, special: bool = False) -> list[int]:
        """Tokenize `text` on the selected engine, with optional special prompt tokens."""
        dialect = self.backend.dialect
        body = {"prompt": text, "add_special_tokens": special}
        response = await self.engines.post(
            f"{self.engine.url}{dialect.tokenize_path}",
            json=dialect.tokenize_request(self.cfg.model, body),
        )
        if response.status_code != 200:
            raise ValueError(
                f"{self.engine.iid} did not tokenize a prompt: "
                f"HTTP {response.status_code}: {response.text[:300]}"
            )
        payload = response.json()
        found = dialect.tokenize_token_ids(payload) if isinstance(payload, dict) else None
        if found is None:
            raise ValueError(f"{self.engine.iid} didn't return token IDs")
        return found

    async def missing(
        self,
        prompts: Iterable[Prompt],
        ask: Ask,
        *,
        on_step: Callable[[], None] | None = None,
    ) -> list[str]:
        """Run `ask` across `prompts` and return failure descriptions for missing codes."""
        slots = asyncio.Semaphore(CONCURRENCY)

        async def one(prompt: Prompt) -> str | None:
            try:
                async with slots:
                    try:
                        text = await ask(prompt)
                    except (httpx.HTTPError, ValueError) as error:
                        return f"{len(prompt.tokens)} tokens: {type(error).__name__}: {error}"
                if has_code(text, prompt.code):
                    return None
                return f"{len(prompt.tokens)} tokens: expected {prompt.code}, received {text!r}"
            finally:
                if on_step is not None:
                    on_step()

        answers = await asyncio.gather(*(one(prompt) for prompt in prompts))
        return [answer for answer in answers if answer is not None]

    async def ask_engine(self, prompt: Prompt) -> str:
        """Run `prompt` directly on the selected engine without KV transfer."""
        dialect = self.backend.dialect
        url = self.engine.url + COMPLETIONS
        alone = dialect.peerless_fields()
        if alone is None:
            body = {**self.body(prompt.tokens, OUTPUT_TOKENS), **dialect.cold_probe_extras()}
            return output_text(await self.engines.post(url, json=body))
        # SGLang prefill engines return one token per request.
        tokens = list(prompt.tokens)
        text = ""
        while len(tokens) < len(prompt.tokens) + OUTPUT_TOKENS and not has_code(text, prompt.code):
            body = {**self.body(tokens, 1), **alone, **dialect.token_id_fields()}
            response = await self.engines.post(url, json=body)
            text += output_text(response)
            if not (written := response.json()["choices"][0].get("token_ids")):
                raise ValueError(f"{self.engine.iid} didn't return token IDs")
            tokens += written
        return text

    async def ask_router(self, prompt: Prompt, served: set[str]) -> str:
        """Send `prompt` through the router and retry HTTP 429 or 503 until the deadline."""
        body = self.body(prompt.tokens, OUTPUT_TOKENS)
        deadline = time.monotonic() + self.cfg.request_timeout_s
        while True:
            rid = f"output-check-{uuid.uuid4().hex}"
            response = await self.router.post(
                self.router_url + COMPLETIONS, json=body, headers={"x-request-id": rid}
            )
            if response.status_code not in (429, 503) or time.monotonic() >= deadline:
                break
            await asyncio.sleep(REFUSAL_WAIT_S)
        text = output_text(response)
        served.add(rid)
        return text

    def body(self, tokens: list[int], output: int) -> dict[str, Any]:
        """Build a greedy-sampling completion request payload."""
        return {
            "model": self.cfg.model,
            "prompt": tokens,
            "max_tokens": output,
            "temperature": 0.0,
            "add_special_tokens": False,
        }


def output_text(response: httpx.Response) -> str:
    """Extract the generated text from a `/v1/completions` response."""
    if response.status_code != 200:
        raise ValueError(f"HTTP {response.status_code}: {response.text[:300]}")
    try:
        text = response.json()["choices"][0]["text"]
    except (ValueError, LookupError, TypeError):
        text = None
    if not isinstance(text, str):
        raise ValueError(f"no completion text in {response.text[:300]}")
    return text
