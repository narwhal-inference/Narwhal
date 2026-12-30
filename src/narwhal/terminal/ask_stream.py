"""Frameless reasoning stream renderer, Rich Markdown formatting, and multi-turn chat REPL."""

from __future__ import annotations

import contextlib
import sys
import textwrap
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar, TextIO

from rich import box
from rich.cells import cell_len
from rich.console import Console, ConsoleOptions, Group, RenderableType, RenderResult
from rich.live import Live
from rich.markdown import BlockQuote, HorizontalRule, ListItem, Markdown, MarkdownElement
from rich.segment import Segment
from rich.table import Table
from rich.text import Text

from .console import NO_COLOR_THEME, NarwhalTheme, active_theme, chip, render_console, split_pills
from .keys import RESIZE_KEY, KeyReader, PosixKeyReader, RawTerminal, paste_text

CTRL_C = "\x03"
CTRL_D = "\x04"
CTRL_O = "\x0f"
_EOF_KEY = "EOF"
THINK_CORNER = "⎿"
GUTTER_BAR = "│"


@dataclass
class TurnRecord:
    """Captured reasoning trace and reply text from one completed prompt turn."""

    reasoning: str = ""
    reasoning_seconds: float = 0.0
    reasoning_tokens: int = 0
    reply: str = ""
    expanded: bool = False


def repl_available(
    *,
    stdin: Any = None,
    stdout: Any = None,
    json_mode: bool = False,
) -> bool:
    """Return True when interactive multi-turn chat can run on `stdin` and `stdout`."""
    if json_mode:
        return False
    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if stdout is None else stdout
    return bool(
        getattr(in_stream, "isatty", lambda: False)()
        and getattr(out_stream, "isatty", lambda: False)()
    )


def format_cache_share(prefix_cache: Mapping[str, Any] | None) -> str | None:
    """Format prefix-cache hit tokens and percentage for footer or split display."""
    if not isinstance(prefix_cache, Mapping):
        return None
    cached = prefix_cache.get("cached_tokens")
    prompt = prefix_cache.get("prompt_tokens")
    if not (isinstance(cached, int) and not isinstance(cached, bool)):
        return None
    if not (isinstance(prompt, int) and not isinstance(prompt, bool)):
        return None
    raw_rate = prefix_cache.get("hit_rate")
    if isinstance(raw_rate, int | float) and not isinstance(raw_rate, bool):
        rate = float(raw_rate)
    else:
        rate = (cached / prompt) if prompt > 0 else 0.0
    pct = f"{round(rate * 100, 1):g}%"
    return f"{cached}/{prompt} ({pct})"


def format_reasoning_header(
    seconds: float,
    tokens: int,
    *,
    active: bool,
    expanded: bool,
    interactive: bool = True,
    ascii_only: bool = False,
    theme: NarwhalTheme | None = None,
) -> Text:
    """Format the frameless `⎿` reasoning status line with duration and token count."""
    resolved = active_theme() if theme is None else theme
    muted = resolved.no_color
    corner = "|_" if ascii_only else THINK_CORNER
    ellipsis = "..." if ascii_only else "…"
    dot = "*" if ascii_only else "·"
    unit = "token" if tokens == 1 else "tokens"
    duration = f"{max(0.0, seconds):.1f} s"
    verb = f"Thinking{ellipsis} {duration}" if active else f"Thought for {duration}"
    parts: list[tuple[str, str] | str] = [
        (f"{corner} ", "" if muted else resolved.info),
        (f"{verb} ({tokens} {unit})", "" if muted else resolved.muted),
    ]
    if interactive:
        action = "collapse" if expanded else "expand"
        parts.extend(
            [
                (f" {dot} ", "" if muted else resolved.muted),
                ("Ctrl+O", "" if muted else resolved.keycap),
                (f" to {action}", "" if muted else resolved.muted),
            ]
        )
    return Text.assemble(*parts)


def render_reasoning_block(
    reasoning: str,
    seconds: float,
    tokens: int,
    *,
    active: bool,
    expanded: bool,
    interactive: bool = True,
    width: int = 80,
    ascii_only: bool = False,
    theme: NarwhalTheme | None = None,
) -> RenderableType:
    """Render the collapsed or expanded `⎿` reasoning block with a left-gutter `│` bar."""
    resolved = active_theme() if theme is None else theme
    header = format_reasoning_header(
        seconds,
        tokens,
        active=active,
        expanded=expanded,
        interactive=interactive,
        ascii_only=ascii_only,
        theme=resolved,
    )
    if not expanded or not reasoning:
        return header
    muted = resolved.no_color
    bar = "|" if ascii_only else GUTTER_BAR
    wrap_width = max(20, width - 4)
    gutter_style = "" if muted else resolved.rule
    text_style = "" if muted else resolved.muted
    lines: list[RenderableType] = [header]
    raw_lines = reasoning.splitlines() or [""]
    for raw_line in raw_lines:
        wrapped = (
            textwrap.wrap(
                raw_line,
                width=wrap_width,
                replace_whitespace=False,
                drop_whitespace=False,
            )
            if raw_line
            else [""]
        )
        lines.extend(
            Text.assemble((f"  {bar} ", gutter_style), (segment, text_style))
            for segment in (wrapped or [""])
        )
    return Group(*lines)


class _AsciiListItem(ListItem):
    """Markdown bullet list item that substitutes `-` when `options.ascii_only` is active."""

    def render_bullet(self, console: Console, options: ConsoleOptions) -> RenderResult:
        """Render one list bullet using `-` on ASCII consoles or `•` on UTF-8 consoles."""
        if not options.ascii_only:
            yield from super().render_bullet(console, options)
            return
        render_options = options.update(width=max(1, options.max_width - 3))
        lines = console.render_lines(self.elements, render_options, style=self.style)
        bullet_style = console.get_style("markdown.item.bullet", default="none")
        bullet = Segment(" - ", bullet_style)
        padding = Segment("   ", bullet_style)
        new_line = Segment("\n")
        for idx, line in enumerate(lines):
            yield bullet if idx == 0 else padding
            yield from line
            yield new_line


class _AsciiHorizontalRule(HorizontalRule):
    """Markdown horizontal rule that uses `-` when `options.ascii_only` is active."""

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        """Render a horizontal rule across `options.max_width`."""
        if not options.ascii_only:
            yield from super().__rich_console__(console, options)
            return
        style = console.get_style("markdown.hr", default="none")
        yield Text("-" * max(1, options.max_width), style=style)


class _AsciiBlockQuote(BlockQuote):
    """Markdown blockquote that uses `|` gutter markers when `options.ascii_only` is active."""

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        """Render an indented blockquote using `| ` on ASCII consoles."""
        if not options.ascii_only:
            yield from super().__rich_console__(console, options)
            return
        blockquote_style = console.get_style("markdown.block_quote", default="none")
        child_options = options.update(width=max(1, options.max_width - 2))
        lines = console.render_lines(self.elements, child_options, style=self.style)
        quote_prefix = Segment("| ", blockquote_style)
        new_line = Segment("\n")
        for line in lines:
            yield quote_prefix
            yield from line
            yield new_line


class _AdaptiveMarkdown(Markdown):
    """Frameless Rich `Markdown` renderable that degrades bullets and rules to pure ASCII."""

    elements: ClassVar[dict[str, type[MarkdownElement]]] = {
        **Markdown.elements,
        "list_item_open": _AsciiListItem,
        "hr": _AsciiHorizontalRule,
        "blockquote_open": _AsciiBlockQuote,
    }


def render_markdown_reply(text: str, *, theme: NarwhalTheme | None = None) -> Markdown:
    """Build a frameless Rich `Markdown` renderable with adaptive syntax-highlighting theme."""
    resolved = active_theme() if theme is None else theme
    code_theme = "friendly" if resolved.kind == "light" else "monokai"
    return _AdaptiveMarkdown(text, code_theme=code_theme, justify="left")


def _console_theme(console: Console) -> NarwhalTheme:
    """Resolve the active `NarwhalTheme`, honoring `console.no_color`."""
    return NO_COLOR_THEME if console.no_color else active_theme()


def _key_exhausted(reader: KeyReader) -> bool:
    """Return True when `reader` has reached end-of-stream."""
    return bool(getattr(reader, "eof", False))


def _sanitize_paste(pasted: str) -> str:
    """Normalize pasted newlines or tabs to spaces and strip terminal control bytes."""
    chars: list[str] = []
    for ch in pasted.replace("\r\n", "\n"):
        code = ord(ch)
        if ch in ("\r", "\n", "\t"):
            chars.append(" ")
        elif code >= 0x20 and not (0x7F <= code <= 0x9F):
            chars.append(ch)
    return "".join(chars)


class TurnStreamRenderer(contextlib.AbstractContextManager["TurnStreamRenderer"]):
    """Live frameless renderer for streamed `reasoning_content` and Rich Markdown replies."""

    def __init__(
        self,
        console: Console,
        *,
        keys: KeyReader | None = None,
        typeahead: list[str] | None = None,
        clock: Callable[[], float] = time.monotonic,
        interactive_keys: bool = True,
        initial_expanded: bool = False,
        manage_raw_terminal: bool = False,
        stdin: TextIO | None = None,
    ) -> None:
        """Initialize the turn renderer with optional key polling for `Ctrl+O` expansion."""
        self.console = console
        self._keys = keys
        self._typeahead = typeahead
        self._clock = clock
        self._interactive_keys = interactive_keys
        self.expanded = initial_expanded
        self._manage_raw = manage_raw_terminal
        self._stdin = sys.stdin if stdin is None else stdin
        self._raw_ctx: RawTerminal | None = None
        self._live: Live | None = None
        self._stop_polling = False
        self._reasoning_parts: list[str] = []
        self._text_parts: list[str] = []
        self.reasoning_tokens = 0
        self._reasoning_started: float | None = None
        self._reasoning_ended: float | None = None
        self._content_started = False
        self._theme = _console_theme(console)

    def __enter__(self) -> TurnStreamRenderer:
        """Enter optional cbreak mode and start the transient Rich `Live` display."""
        if (
            self._manage_raw
            and self._keys is None
            and getattr(self._stdin, "isatty", lambda: False)()
        ):
            self._raw_ctx = RawTerminal(self._stdin)
            self._raw_ctx.__enter__()
            self._keys = PosixKeyReader(self._stdin)
        self._live = Live(
            Text(""),
            console=self.console,
            refresh_per_second=12,
            transient=True,
            auto_refresh=False,
        )
        self._live.__enter__()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        """Stop the transient `Live` display and restore terminal attributes."""
        if self._live is not None:
            self._live.stop()
            self._live = None
        if self._raw_ctx is not None:
            self._raw_ctx.__exit__(exc_type, exc, tb)
            self._raw_ctx = None

    @property
    def reasoning(self) -> str:
        """Concatenated reasoning trace received so far."""
        return "".join(self._reasoning_parts)

    @property
    def reply(self) -> str:
        """Concatenated assistant reply text received so far."""
        return "".join(self._text_parts)

    def reasoning_duration(self) -> float:
        """Return elapsed reasoning duration in seconds."""
        if self._reasoning_started is None:
            return 0.0
        end = self._reasoning_ended if self._content_started else self._clock()
        if end is None:
            end = self._clock()
        return max(0.0, end - self._reasoning_started)

    def _poll_keys(self) -> None:
        """Poll non-blockingly for `Ctrl+O` expand/collapse or `Ctrl+C` interrupt."""
        reader = self._keys
        if reader is None or self._stop_polling:
            return
        while True:
            if _key_exhausted(reader):
                self._stop_polling = True
                return
            key = reader.read_key(timeout_s=0.0)
            if _key_exhausted(reader):
                self._stop_polling = True
                return
            if key is None:
                return
            if key == RESIZE_KEY:
                continue
            if key == CTRL_C:
                raise KeyboardInterrupt
            if key == CTRL_O:
                self.expanded = not self.expanded
                continue
            if self._typeahead is not None:
                self._typeahead.append(key)
            self._stop_polling = True
            return

    def _build_renderable(self, *, active_reasoning: bool) -> RenderableType:
        """Assemble the current reasoning block and Markdown reply for live display."""
        items: list[RenderableType] = []
        reasoning_text = self.reasoning
        if reasoning_text or self.reasoning_tokens > 0:
            items.append(
                render_reasoning_block(
                    reasoning_text,
                    self.reasoning_duration(),
                    self.reasoning_tokens,
                    active=active_reasoning,
                    expanded=self.expanded,
                    interactive=self._interactive_keys,
                    width=self.console.width or 80,
                    ascii_only=bool(self.console.options.ascii_only),
                    theme=self._theme,
                )
            )
        reply_text = self.reply
        if reply_text:
            if items:
                items.append(Text(""))
            items.append(render_markdown_reply(reply_text, theme=self._theme))
        if not items:
            return Text("")
        return items[0] if len(items) == 1 else Group(*items)

    def _refresh(self, *, active_reasoning: bool) -> None:
        """Push an updated frame to the transient Rich `Live` view."""
        if self._live is not None:
            self._live.update(
                self._build_renderable(active_reasoning=active_reasoning), refresh=True
            )

    def on_reasoning(self, piece: str) -> None:
        """Append a streamed `reasoning_content` delta and refresh the `⎿` status line."""
        if not piece:
            return
        now = self._clock()
        if self._reasoning_started is None:
            self._reasoning_started = now
        self._reasoning_ended = now
        self._reasoning_parts.append(piece)
        self.reasoning_tokens += 1
        self._poll_keys()
        self._refresh(active_reasoning=not self._content_started)

    def on_text(self, piece: str) -> None:
        """Append a streamed `content` delta and refresh the live Rich `Markdown` view."""
        if not piece:
            return
        now = self._clock()
        if not self._content_started:
            self._content_started = True
            if self._reasoning_started is not None:
                self._reasoning_ended = now
        self._text_parts.append(piece)
        self._poll_keys()
        self._refresh(active_reasoning=False)

    def finish(self, result: Mapping[str, Any] | None = None) -> TurnRecord:
        """Finalize the turn, print frameless output to scrollback, and return `TurnRecord`."""
        if self._reasoning_started is not None and not self._content_started:
            self._reasoning_ended = self._clock()
            self._content_started = True
        if self._live is not None:
            self._live.stop()
            self._live = None
        reasoning_text = self.reasoning
        reply_text = self.reply
        tokens = self.reasoning_tokens
        seconds = self.reasoning_duration()
        if isinstance(result, Mapping):
            if not reasoning_text and isinstance(result.get("reasoning"), str):
                reasoning_text = str(result["reasoning"])
            rep_tok = result.get("reasoning_tokens")
            if isinstance(rep_tok, int) and not isinstance(rep_tok, bool) and rep_tok > 0:
                tokens = rep_tok
            rep_sec = result.get("reasoning_seconds")
            if isinstance(rep_sec, int | float) and not isinstance(rep_sec, bool) and rep_sec > 0:
                seconds = float(rep_sec)
            if not reply_text and isinstance(result.get("reply"), str):
                reply_text = str(result["reply"])
        if reasoning_text and tokens == 0:
            tokens = max(1, len(reasoning_text.split()))
        items: list[RenderableType] = []
        if reasoning_text:
            items.append(
                render_reasoning_block(
                    reasoning_text,
                    seconds,
                    tokens,
                    active=False,
                    expanded=self.expanded,
                    interactive=self._interactive_keys,
                    width=self.console.width or 80,
                    ascii_only=bool(self.console.options.ascii_only),
                    theme=self._theme,
                )
            )
        if reply_text:
            if items:
                items.append(Text(""))
            items.append(render_markdown_reply(reply_text, theme=self._theme))
        if items:
            self.console.print(items[0] if len(items) == 1 else Group(*items))
        return TurnRecord(
            reasoning=reasoning_text,
            reasoning_seconds=seconds,
            reasoning_tokens=tokens,
            reply=reply_text,
            expanded=self.expanded,
        )


def render_split_summary(
    *,
    state: Mapping[str, Any] | None,
    router: str | None = None,
    reason: str | None = None,
    last_result: Mapping[str, Any] | None = None,
    ascii_only: bool = False,
    theme: NarwhalTheme | None = None,
) -> RenderableType:
    """Format a frameless summary of the current `P:D` split and last turn's leg attribution."""
    resolved = active_theme() if theme is None else theme
    muted = resolved.no_color
    arrow = "->" if ascii_only else "→"
    dot = "*" if ascii_only else "·"
    rows: list[RenderableType] = []
    if isinstance(state, Mapping):
        pools = state.get("pools")
        pool_map = pools if isinstance(pools, Mapping) else {}
        prefill_ids = [str(x) for x in (pool_map.get("prefill") or ())]
        decode_ids = [str(x) for x in (pool_map.get("decode") or ())]
        pills = split_pills(len(prefill_ids), len(decode_ids), theme=resolved)
        prefill_list = ", ".join(prefill_ids) or "-"
        decode_list = ", ".join(decode_ids) or "-"
        head = Text()
        if router:
            head.append(f"{router}  ", style="" if muted else resolved.info)
        head.append_text(pills)
        head.append("  prefill ", style="" if muted else resolved.muted)
        head.append(prefill_list, style="" if muted else resolved.prefill)
        head.append(f"  {dot}  decode ", style="" if muted else resolved.muted)
        head.append(decode_list, style="" if muted else resolved.decode)
        rows.append(head)
    elif reason:
        rows.append(
            Text(f"Fleet split unavailable: {reason}", style="" if muted else resolved.warn)
        )
    if isinstance(last_result, Mapping):
        engines = last_result.get("engines")
        eng_map = engines if isinstance(engines, Mapping) else {}
        prefill = str(eng_map.get("prefill") or "-")
        decode = str(eng_map.get("decode") or "-")
        parts: list[tuple[str, str] | str] = [
            ("Last turn  prefill ", "" if muted else resolved.muted),
            (prefill, "" if muted else resolved.prefill),
            (f" {arrow} decode ", "" if muted else resolved.muted),
            (decode, "" if muted else resolved.decode),
        ]
        cache_text = format_cache_share(last_result.get("prefix_cache"))
        if cache_text is not None:
            parts.extend(
                [
                    (f"  {dot}  cache ", "" if muted else resolved.muted),
                    (cache_text, "" if muted else resolved.strong),
                ]
            )
        rows.append(Text.assemble(*parts))
    elif not rows:
        rows.append(Text("No turn recorded yet.", style="" if muted else resolved.muted))
    return rows[0] if len(rows) == 1 else Group(*rows)


def _fmt_duration(value: Any) -> str:
    """Format a numeric duration in milliseconds or seconds, or return `'-'`."""
    if not isinstance(value, int | float) or isinstance(value, bool):
        return "-"
    return f"{value * 1000:.0f} ms" if value < 1 else f"{value:.2f} s"


def _fmt_percent(value: Any) -> str:
    """Format a ratio as a percentage string, or return `'-'`."""
    if not isinstance(value, int | float) or isinstance(value, bool):
        return "-"
    return f"{value * 100:.1f}%"


def _fmt_guard_state(value: Any) -> str:
    """Format a boolean controller guard state as `'pass'`, `'blocked'`, or `'-'`."""
    if value is True:
        return "pass"
    if value is False:
        return "blocked"
    return "-"


def _as_map(value: Any) -> Mapping[str, Any]:
    """Return `value` when it is a `Mapping`, or an empty dict otherwise."""
    return value if isinstance(value, Mapping) else {}


def render_frameless_explanation(
    document: Mapping[str, Any],
    *,
    theme: NarwhalTheme | None = None,
) -> RenderableType:
    """Render a frameless summary of placement and controller state without right-hand borders."""
    resolved = active_theme() if theme is None else theme
    muted = resolved.no_color
    split = _as_map(document.get("split"))
    floors = _as_map(document.get("floors"))
    ha = _as_map(document.get("ha"))
    prefill = int(split.get("prefill") or 0)
    decode = int(split.get("decode") or 0)
    header = Text()
    header.append(f"{document.get('router') or '-'}  ", style="" if muted else resolved.info)
    header.append_text(split_pills(prefill, decode, theme=resolved))
    header.append(
        f"  floors P>={floors.get('min_prefill')} D>={floors.get('min_decode')}"
        f"  lease epoch {ha.get('epoch')} ({ha.get('role') or '-'})",
        style="" if muted else resolved.muted,
    )
    sections: list[RenderableType] = [header]
    scoring = document.get("scoring")
    if not isinstance(scoring, Mapping):
        sections.append(
            Text("No controller decision recorded yet.", style="" if muted else resolved.muted)
        )
    else:
        table = Table(box=box.SIMPLE_HEAD, pad_edge=False)
        table.add_column("Field", no_wrap=True)
        table.add_column("Value", overflow="fold")
        result_label = str(scoring.get("result") or "unknown").upper()
        result_color = (
            "green" if scoring.get("applied") else "yellow" if result_label == "HELD" else "red"
        )
        table.add_row("Result", Text(*chip(result_label, result_color, no_color=muted)))
        table.add_row(
            "Split change",
            f"{scoring.get('current_split') or '-'} -> {scoring.get('candidate_split') or '-'} "
            f"(by {scoring.get('by') or '-'})",
        )
        if scoring.get("reason"):
            table.add_row("Reason", str(scoring["reason"]))
        table.add_row(
            "Projected TTFT",
            f"{_fmt_duration(scoring.get('projected_ttft_s'))} -> "
            f"{_fmt_duration(scoring.get('candidate_projected_ttft_s'))} "
            f"(delta {_fmt_duration(scoring.get('projected_ttft_improvement_s'))})",
        )
        table.add_row(
            "Decode ratio",
            f"{_fmt_percent(scoring.get('current_decode_ratio'))} -> "
            f"{_fmt_percent(scoring.get('candidate_decode_ratio'))}",
        )
        sections.append(table)
    guards = _as_map(document.get("guards"))
    guard_line = Text.assemble(
        ("Guards  ", "" if muted else resolved.muted),
        (
            f"decode_capacity={_fmt_guard_state(guards.get('decode_capacity_safe'))}  "
            f"role_floors={_fmt_guard_state(guards.get('role_floors_safe'))}  "
            f"source_pressure={_fmt_guard_state(guards.get('source_pressure_safe'))}  "
            f"blocked_gate={guards.get('evidence_blocked_gate') or 'none'}",
            "" if muted else resolved.strong,
        ),
    )
    sections.append(guard_line)
    flips = document.get("recent_flips")
    if isinstance(flips, Sequence) and flips:
        flip_items = ", ".join(
            f"{item.get('iid') or '-'} -> {item.get('to') or '-'}"
            for item in flips
            if isinstance(item, Mapping)
        )
        if flip_items:
            sections.append(
                Text.assemble(
                    ("Recent flips  ", "" if muted else resolved.muted),
                    (flip_items, ""),
                )
            )
    return Group(*sections)


TurnSender = Callable[
    [
        list[dict[str, str]],
        int,
        Callable[[str], None] | None,
        Callable[[str], None] | None,
    ],
    dict[str, Any],
]
StateFetcher = Callable[[], tuple[str | None, dict[str, Any] | None, str | None]]
ExplainBuilder = Callable[[Mapping[str, Any], str], dict[str, Any]]
FooterPrinter = Callable[[dict[str, Any], dict[str, bool]], None]


class ChatRepl:
    """Frameless interactive multi-turn chat REPL for `narwhal dev ask` and `narwhal fleet ask`."""

    def __init__(
        self,
        *,
        send_turn: TurnSender,
        print_footer: FooterPrinter,
        fetch_state: StateFetcher | None = None,
        explain_builder: ExplainBuilder | None = None,
        max_tokens: int = 128,
        raw: bool = False,
        title: str = "narwhal ask",
        console: Console | None = None,
        keys: KeyReader | None = None,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Initialize conversation history, slash-command handlers, and terminal bindings."""
        self._send_turn = send_turn
        self._print_footer = print_footer
        self._fetch_state = fetch_state
        self._explain_builder = explain_builder
        self.max_tokens = max_tokens
        self.raw = raw
        self._title = title
        self._stdin = sys.stdin if stdin is None else stdin
        self._stdout = sys.stdout if stdout is None else stdout
        self.console = render_console(file=self._stdout) if console is None else console
        self._keys = keys
        self._clock = clock
        self._typeahead: list[str] = []
        self.system_prompt: str | None = None
        self.history: list[dict[str, str]] = []
        self._prompt_history: list[str] = []
        self.last_turn: TurnRecord | None = None
        self.last_result: dict[str, Any] | None = None

    def build_messages(self, user_prompt: str) -> list[dict[str, str]]:
        """Assemble chat `messages` with `system`, prior `content` turns, and `user_prompt`."""
        messages: list[dict[str, str]] = []
        if self.system_prompt:
            messages.append({"role": "system", "content": self.system_prompt})
        messages.extend(self.history)
        messages.append({"role": "user", "content": user_prompt})
        return messages

    def _prompt_glyph(self) -> str:
        """Return the prompt prefix glyph for the active console."""
        return "> "

    def _theme(self) -> NarwhalTheme:
        """Return the resolved `NarwhalTheme` for `self.console`."""
        return _console_theme(self.console)

    def _draw_input_line(self, buf: list[str], cursor: int) -> None:
        """Redraw the active editable prompt line and position the cursor."""
        glyph = self._prompt_glyph()
        text = "".join(buf)
        theme = self._theme()
        if not theme.no_color and not self.raw:
            prefix = (
                f"\x1b[1;96m{glyph}\x1b[0m" if theme.kind == "dark" else f"\x1b[1m{glyph}\x1b[0m"
            )
        else:
            prefix = glyph
        tail = cell_len("".join(buf[cursor:]))
        move = f"\x1b[{tail}D" if tail > 0 else ""
        self._stdout.write(f"\r{prefix}{text}\x1b[K{move}")
        self._stdout.flush()

    def _next_key(self, reader: KeyReader) -> str | None:
        """Read the next key token from typeahead or `reader`, returning `'EOF'` when exhausted."""
        if self._typeahead:
            return self._typeahead.pop(0)
        if _key_exhausted(reader):
            return _EOF_KEY
        key = reader.read_key(timeout_s=0.25)
        if _key_exhausted(reader):
            return _EOF_KEY
        return key

    def _toggle_last_reasoning(self) -> None:
        """Toggle expand/collapse on the most recent turn's reasoning trace and print it."""
        if self.last_turn is None or not self.last_turn.reasoning:
            return
        self.last_turn.expanded = not self.last_turn.expanded
        self._stdout.write("\r\x1b[K")
        self._stdout.flush()
        self.console.print(
            render_reasoning_block(
                self.last_turn.reasoning,
                self.last_turn.reasoning_seconds,
                self.last_turn.reasoning_tokens,
                active=False,
                expanded=self.last_turn.expanded,
                interactive=True,
                width=self.console.width or 80,
                ascii_only=bool(self.console.options.ascii_only),
                theme=self._theme(),
            )
        )

    def _read_line(self, reader: KeyReader) -> str | None:
        """Read one cursor-editable prompt line, or return None on `Ctrl+D` EOF."""
        buf: list[str] = []
        cursor = 0
        history_index = len(self._prompt_history)
        saved_draft = ""
        self._draw_input_line(buf, cursor)
        while True:
            key = self._next_key(reader)
            if key is None:
                continue
            if key == RESIZE_KEY:
                self._draw_input_line(buf, cursor)
                continue
            if key == CTRL_C:
                self._stdout.write("\n")
                self._stdout.flush()
                raise KeyboardInterrupt
            if key == _EOF_KEY:
                self._stdout.write("\n")
                self._stdout.flush()
                return None
            if key == CTRL_D:
                if not buf:
                    self._stdout.write("\n")
                    self._stdout.flush()
                    return None
                if cursor < len(buf):
                    del buf[cursor]
                    self._draw_input_line(buf, cursor)
                continue
            if key == CTRL_O:
                self._toggle_last_reasoning()
                self._draw_input_line(buf, cursor)
                continue
            if key == "ENTER":
                self._draw_input_line(buf, len(buf))
                self._stdout.write("\n")
                self._stdout.flush()
                return "".join(buf)
            if key == "BACKSPACE":
                if cursor > 0:
                    del buf[cursor - 1]
                    cursor -= 1
                    self._draw_input_line(buf, cursor)
                continue
            if key == "DELETE":
                if cursor < len(buf):
                    del buf[cursor]
                    self._draw_input_line(buf, cursor)
                continue
            if key in ("LEFT", "\x02"):
                if cursor > 0:
                    cursor -= 1
                    self._draw_input_line(buf, cursor)
                continue
            if key in ("RIGHT", "\x06"):
                if cursor < len(buf):
                    cursor += 1
                    self._draw_input_line(buf, cursor)
                continue
            if key in ("HOME", "\x01"):
                cursor = 0
                self._draw_input_line(buf, cursor)
                continue
            if key in ("END", "\x05"):
                cursor = len(buf)
                self._draw_input_line(buf, cursor)
                continue
            if key == "\x15":
                del buf[:cursor]
                cursor = 0
                self._draw_input_line(buf, cursor)
                continue
            if key == "\x0b":
                del buf[cursor:]
                self._draw_input_line(buf, cursor)
                continue
            if key == "\x17":
                while cursor > 0 and buf[cursor - 1].isspace():
                    del buf[cursor - 1]
                    cursor -= 1
                while cursor > 0 and not buf[cursor - 1].isspace():
                    del buf[cursor - 1]
                    cursor -= 1
                self._draw_input_line(buf, cursor)
                continue
            if key == "UP":
                if history_index > 0:
                    if history_index == len(self._prompt_history):
                        saved_draft = "".join(buf)
                    history_index -= 1
                    buf = list(self._prompt_history[history_index])
                    cursor = len(buf)
                    self._draw_input_line(buf, cursor)
                continue
            if key == "DOWN":
                if history_index < len(self._prompt_history):
                    history_index += 1
                    replacement = (
                        saved_draft
                        if history_index == len(self._prompt_history)
                        else self._prompt_history[history_index]
                    )
                    buf = list(replacement)
                    cursor = len(buf)
                    self._draw_input_line(buf, cursor)
                continue
            pasted = paste_text(key)
            if pasted is not None:
                cleaned = _sanitize_paste(pasted)
                buf[cursor:cursor] = list(cleaned)
                cursor += len(cleaned)
                self._draw_input_line(buf, cursor)
                continue
            if key in ("ESC", "TAB", "BACKTAB", "PAGE_UP", "PAGE_DOWN"):
                continue
            if len(key) == 1 and ord(key) >= 0x20:
                buf.insert(cursor, key)
                cursor += 1
                self._draw_input_line(buf, cursor)

    def _handle_slash(self, stripped: str) -> bool | None:
        """Execute a slash command and return `False` to exit, `True` when handled, or None."""
        head, _, rest = stripped.partition(" ")
        command = head.lower()
        argument = rest.strip()
        theme = self._theme()
        muted = theme.no_color
        if command in ("/exit", "/quit"):
            return False
        if command == "/clear":
            self.history.clear()
            self.last_turn = None
            note = (
                "Cleared conversation history (system prompt kept)."
                if self.system_prompt
                else "Cleared conversation history."
            )
            self.console.print(Text(note, style="" if muted else theme.muted))
            return True
        if command == "/system":
            if not argument:
                shown = self.system_prompt if self.system_prompt else "(none)"
                self.console.print(
                    Text(f"System prompt: {shown}", style="" if muted else theme.muted)
                )
            elif argument in ('""', "''", "clear", "--clear", "none", "off"):
                self.system_prompt = None
                self.console.print(
                    Text("System prompt cleared.", style="" if muted else theme.muted)
                )
            else:
                self.system_prompt = argument
                self.console.print(
                    Text(f"System prompt: {argument}", style="" if muted else theme.info)
                )
            return True
        if command == "/max-tokens":
            if not argument:
                self.console.print(
                    Text(f"max_tokens: {self.max_tokens}", style="" if muted else theme.muted)
                )
                return True
            try:
                parsed = int(argument)
            except ValueError:
                parsed = -1
            if parsed < 1:
                self.console.print(
                    Text(
                        f"max_tokens must be a positive integer (current: {self.max_tokens}).",
                        style="" if muted else theme.warn,
                    )
                )
                return True
            self.max_tokens = parsed
            self.console.print(
                Text(f"max_tokens: {self.max_tokens}", style="" if muted else theme.info)
            )
            return True
        if command == "/split":
            router_url: str | None = None
            state_doc: dict[str, Any] | None = None
            reason: str | None = None
            if self._fetch_state is not None:
                router_url, state_doc, reason = self._fetch_state()
            else:
                reason = "no router state reader configured"
            self.console.print(
                render_split_summary(
                    state=state_doc,
                    router=router_url,
                    reason=reason,
                    last_result=self.last_result,
                    ascii_only=bool(self.console.options.ascii_only),
                    theme=theme,
                )
            )
            return True
        if command == "/explain":
            if self._fetch_state is None or self._explain_builder is None:
                self.console.print(
                    Text(
                        "Controller explanation unavailable: no router control token configured.",
                        style="" if muted else theme.warn,
                    )
                )
                return True
            router_url, state_doc, reason = self._fetch_state()
            if state_doc is None:
                detail = reason or "set NARWHAL_ROUTER_TOKEN to read /narwhal/state"
                self.console.print(
                    Text(
                        f"Controller explanation unavailable: {detail}.",
                        style="" if muted else theme.warn,
                    )
                )
                return True
            explanation = self._explain_builder(state_doc, router_url or "-")
            self.console.print(render_frameless_explanation(explanation, theme=theme))
            return True
        if command == "/help":
            self.console.print(
                Text(
                    "Commands: /clear, /system [TEXT|clear], /max-tokens [N], "
                    "/split, /explain, /exit",
                    style="" if muted else theme.muted,
                )
            )
            return True
        if command.startswith("/"):
            self.console.print(
                Text(
                    f"Unknown command {head}. Commands: /clear, /system, "
                    "/max-tokens, /split, /explain, /exit.",
                    style="" if muted else theme.warn,
                )
            )
            return True
        return None

    def _run_turn(self, prompt_text: str, reader: KeyReader) -> None:
        """Send one multi-turn prompt, render its reply, and update conversation history."""
        messages = self.build_messages(prompt_text)
        theme = self._theme()
        muted = theme.no_color
        if self.raw:
            streamed = {"wrote": False, "ended_nl": False}

            def emit_raw(piece: str) -> None:
                streamed["wrote"] = True
                streamed["ended_nl"] = piece.endswith("\n")
                self._stdout.write(piece)
                self._stdout.flush()

            try:
                result = self._send_turn(messages, self.max_tokens, emit_raw, None)
            except KeyboardInterrupt:
                self._stdout.write("\nInterrupted.\n")
                self._stdout.flush()
                return
            except Exception as exc:
                self.console.print(Text(f"Error: {exc}", style="" if muted else theme.bad))
                return
            reply = str(result.get("reply") or "")
            self.history.append({"role": "user", "content": prompt_text})
            self.history.append({"role": "assistant", "content": reply})
            self.last_turn = TurnRecord(
                reasoning=str(result.get("reasoning") or ""),
                reasoning_seconds=float(result.get("reasoning_seconds") or 0.0),
                reasoning_tokens=int(result.get("reasoning_tokens") or 0),
                reply=reply,
            )
            self.last_result = result
            self._print_footer(result, streamed)
            return

        with TurnStreamRenderer(
            self.console,
            keys=reader,
            typeahead=self._typeahead,
            clock=self._clock,
            interactive_keys=True,
        ) as renderer:
            try:
                result = self._send_turn(
                    messages,
                    self.max_tokens,
                    renderer.on_text,
                    renderer.on_reasoning,
                )
            except KeyboardInterrupt:
                self.console.print(Text("Interrupted.", style="" if muted else theme.warn))
                return
            except Exception as exc:
                self.console.print(Text(f"Error: {exc}", style="" if muted else theme.bad))
                return
            turn = renderer.finish(result)
        self.history.append({"role": "user", "content": prompt_text})
        self.history.append({"role": "assistant", "content": turn.reply})
        self.last_turn = turn
        self.last_result = result
        self._print_footer(result, {"wrote": True, "ended_nl": True})

    def run(self) -> int:
        """Run the interactive chat loop until `/exit`, `/quit`, `Ctrl+D`, or `Ctrl+C`."""
        theme = self._theme()
        muted = theme.no_color
        dot = "*" if self.console.options.ascii_only else "·"
        banner = Text.assemble(
            (self._title, "" if muted else theme.brand),
            (
                f" {dot} multi-turn chat (/clear /system /max-tokens /split /explain"
                f" {dot} Ctrl+O reasoning {dot} Ctrl+D exit)",
                "" if muted else theme.muted,
            ),
        )
        self.console.print(banner)
        raw_ctx: contextlib.AbstractContextManager[Any] = (
            RawTerminal(self._stdin) if self._keys is None else contextlib.nullcontext()
        )
        with raw_ctx:
            reader: KeyReader = PosixKeyReader(self._stdin) if self._keys is None else self._keys
            while True:
                try:
                    line = self._read_line(reader)
                except KeyboardInterrupt:
                    return 130
                if line is None:
                    return 0
                stripped = line.strip()
                if not stripped:
                    continue
                self._prompt_history.append(stripped)
                if stripped.startswith("/"):
                    handled = self._handle_slash(stripped)
                    if handled is False:
                        return 0
                    if handled is True:
                        continue
                self._run_turn(stripped, reader)
                self.console.print(Text(""))


def run_chat_repl(
    *,
    send_turn: TurnSender,
    print_footer: FooterPrinter,
    fetch_state: StateFetcher | None = None,
    explain_builder: ExplainBuilder | None = None,
    max_tokens: int = 128,
    raw: bool = False,
    title: str = "narwhal ask",
    console: Console | None = None,
    keys: KeyReader | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Launch a frameless multi-turn chat REPL session and return its exit code."""
    return ChatRepl(
        send_turn=send_turn,
        print_footer=print_footer,
        fetch_state=fetch_state,
        explain_builder=explain_builder,
        max_tokens=max_tokens,
        raw=raw,
        title=title,
        console=console,
        keys=keys,
        stdin=stdin,
        stdout=stdout,
        clock=clock,
    ).run()
