"""In-place frameless Rich Live stepper, editable text buffer, and inline field validators."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

from rich.console import Console, Group, RenderableType
from rich.live import Live
from rich.text import Text

from .console import NarwhalTheme, active_theme
from .keys import RESIZE_KEY, KeyReader, paste_text

StepKind = Literal["choice", "text"]
Validator = Callable[[str], str | None]

_CONTROL_TOKENS = frozenset(
    {
        "UP",
        "DOWN",
        "LEFT",
        "RIGHT",
        "HOME",
        "END",
        "BACKTAB",
        "DELETE",
        "PAGE_UP",
        "PAGE_DOWN",
        "ESC",
        "ENTER",
        "BACKSPACE",
        "TAB",
        RESIZE_KEY,
    }
)
_INTEGER = re.compile(r"^[+-]?[0-9]+$")
_DECIMAL = re.compile(r"^(0|[1-9][0-9]{0,6})(\.[0-9]{1,6})?$")
_DNS_LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
_DNS_SUBDOMAIN = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$")
_HOST_TOKEN = re.compile(r"^[A-Za-z0-9._\[\]:-]+$")
_USER_TOKEN = re.compile(r"^[A-Za-z0-9._-]+$")
_MAX_BUFFER_CHARS = 4096


def _clean_paste(raw: str) -> str:
    """Normalize pasted text onto a single printable line without control characters."""
    collapsed = raw.strip("\r\n").replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    collapsed = collapsed.replace("\t", " ")
    return "".join(ch for ch in collapsed if ch.isprintable())


@dataclass
class TextBuffer:
    """Editable single-line text input buffer with cursor movement and word/line erase."""

    text: str = ""
    cursor: int = 0

    def __post_init__(self) -> None:
        """Clamp the initial cursor index within `[0, len(text)]`."""
        self.cursor = max(0, min(self.cursor, len(self.text)))

    def set_text(self, value: str) -> None:
        """Replace buffer contents with `value` and move the cursor to the end."""
        self.text = value[:_MAX_BUFFER_CHARS]
        self.cursor = len(self.text)

    def clear(self) -> None:
        """Erase the entire buffer and reset the cursor to zero."""
        self.text = ""
        self.cursor = 0

    def insert(self, fragment: str) -> bool:
        """Insert printable characters from `fragment` at the cursor and return True if changed."""
        printable = "".join(ch for ch in fragment if ch.isprintable())
        if not printable or len(self.text) >= _MAX_BUFFER_CHARS:
            return False
        allowed = printable[: _MAX_BUFFER_CHARS - len(self.text)]
        self.text = self.text[: self.cursor] + allowed + self.text[self.cursor :]
        self.cursor += len(allowed)
        return True

    def handle_key(self, key: str, *, default: str = "") -> bool:
        """Apply an editing or navigation key token and return True when state changes."""
        pasted = paste_text(key)
        if pasted is not None:
            return self.insert(_clean_paste(pasted))
        if key == "LEFT":
            if self.cursor > 0:
                self.cursor -= 1
                return True
            return False
        if key == "RIGHT":
            if self.cursor < len(self.text):
                self.cursor += 1
                return True
            return False
        if key in ("HOME", "\x01"):
            if self.cursor != 0:
                self.cursor = 0
                return True
            return False
        if key in ("END", "\x05"):
            if self.cursor != len(self.text):
                self.cursor = len(self.text)
                return True
            return False
        if key == "BACKSPACE":
            if self.cursor > 0:
                self.text = self.text[: self.cursor - 1] + self.text[self.cursor :]
                self.cursor -= 1
                return True
            return False
        if key == "DELETE":
            if self.cursor < len(self.text):
                self.text = self.text[: self.cursor] + self.text[self.cursor + 1 :]
                return True
            return False
        if key == "\x15":
            if self.text or self.cursor:
                self.clear()
                return True
            return False
        if key == "\x0b":
            if self.cursor < len(self.text):
                self.text = self.text[: self.cursor]
                return True
            return False
        if key == "\x17":
            if self.cursor > 0:
                before = self.text[: self.cursor]
                after = self.text[self.cursor :]
                trimmed = before.rstrip()
                boundary = len(trimmed)
                while boundary > 0 and not trimmed[boundary - 1].isspace():
                    boundary -= 1
                self.text = before[:boundary] + after
                self.cursor = boundary
                return True
            return False
        if key == "TAB":
            if not self.text and default:
                self.set_text(default)
                return True
            return False
        if key not in _CONTROL_TOKENS and key and all(ch.isprintable() for ch in key):
            return self.insert(key)
        return False

    def render(self, default: str, *, theme: NarwhalTheme, ascii_only: bool = False) -> Text:
        """Format the current buffer contents and cursor indicator as Rich `Text`."""
        caret = "_" if ascii_only else "▏"
        if not self.text:
            placeholder = f"{default} (default)" if default else ""
            if theme.no_color:
                return Text(placeholder)
            return Text.assemble((caret, theme.info), (placeholder, theme.muted))
        if self.cursor < len(self.text):
            before = self.text[: self.cursor]
            current = self.text[self.cursor]
            after = self.text[self.cursor + 1 :]
            if theme.no_color:
                return Text(self.text)
            cursor_style = f"reverse {theme.info}".strip()
            return Text.assemble(
                (before, theme.strong),
                (current, cursor_style),
                (after, theme.strong),
            )
        if theme.no_color:
            return Text(self.text)
        return Text.assemble((self.text, theme.strong), (caret, theme.info))


@dataclass(frozen=True)
class Step:
    """Declarative specification for one choice or text step in a frameless stepper."""

    key: str
    title: str
    kind: StepKind
    options: tuple[str, ...] = ()
    label: str = ""
    default: str = ""
    notes: tuple[str, ...] = ()
    code_preview: str = ""
    code_title: str = ""
    validator: Validator | None = None
    summary: Callable[[str], str] | None = None


@dataclass(frozen=True)
class StepperOutcome:
    """Terminal result of running a `FramelessStepper` session."""

    cancelled: bool
    values: dict[str, str]
    completed: tuple[tuple[str, str], ...] = ()
    warnings: tuple[str, ...] = ()
    renders: int = 0


def _glyphs(ascii_only: bool) -> tuple[str, str, str, str]:
    """Return `(check_mark, active_arrow, gutter_bar, fail_mark)` for the console encoding."""
    if ascii_only:
        return ("+", ">", "|", "x")
    return ("✓", "▸", "│", "✗")


class FramelessStepper:
    """Single-view in-place `Rich` `Live` stepper with `Shift+Tab` back navigation."""

    def __init__(
        self,
        console: Console,
        reader: KeyReader,
        steps_fn: Callable[[Mapping[str, str]], Sequence[Step]],
        *,
        heading: str = "narwhal deploy init",
        theme: NarwhalTheme | None = None,
        read_timeout_s: float = 0.25,
    ) -> None:
        """Initialize the frameless stepper bound to `console`, `reader`, and `steps_fn`."""
        self.console = console
        self.reader = reader
        self._steps_fn = steps_fn
        self.heading = heading
        self.theme = active_theme() if theme is None else theme
        self._read_timeout_s = read_timeout_s
        self._values: dict[str, str] = {}
        self._step_index = 0
        self._choice_index = 0
        self._buffer = TextBuffer()
        self._error = ""
        self._warnings: list[str] = []
        self._renders = 0

    @property
    def renders(self) -> int:
        """Number of live frame renders triggered during the stepper session."""
        return self._renders

    def _steps(self) -> list[Step]:
        """Evaluate the current dynamic step sequence from committed values."""
        return list(self._steps_fn(self._values))

    def _record_warnings(self, step: Step) -> None:
        """Capture any `Warning:` notes displayed on `step`."""
        for note in step.notes:
            if note.startswith("Warning:") and note not in self._warnings:
                self._warnings.append(note)

    def _enter_step(self, step: Step) -> None:
        """Reset active input state for `step` while preserving any prior choice or default."""
        self._error = ""
        self._buffer.clear()
        self._record_warnings(step)
        if step.kind == "choice" and step.options:
            prior = self._values.get(step.key)
            self._choice_index = step.options.index(prior) if prior in step.options else 0
        else:
            self._choice_index = 0

    def _summary_pairs(self, steps: Sequence[Step], upto: int) -> list[tuple[str, str]]:
        """Build `(title, formatted_value)` summary pairs for completed steps below `upto`."""
        pairs: list[tuple[str, str]] = []
        for step in steps[:upto]:
            raw = self._values.get(step.key, step.default)
            shown = step.summary(raw) if step.summary is not None else raw
            pairs.append((step.title, shown))
        return pairs

    def completed_lines(self, pairs: Sequence[tuple[str, str]]) -> list[Text]:
        """Format collapsed frameless `✓` summary lines for completed steps."""
        check, _, _, _ = _glyphs(self.console.options.ascii_only)
        theme = self.theme
        pad = max((len(title) for title, _ in pairs), default=0)
        lines: list[Text] = []
        for title, value in pairs:
            lines.append(
                Text.assemble(
                    (f"{check} ", theme.ok),
                    (f"{title:<{pad}}  ", theme.muted),
                    (value, theme.strong),
                )
            )
        return lines

    def frame(self) -> RenderableType:
        """Render the current frameless stepper view without bordered `Panel`s."""
        steps = self._steps()
        if not steps:
            return Text("")
        index = min(self._step_index, len(steps) - 1)
        active = steps[index]
        self._record_warnings(active)
        _, arrow, bar, fail = _glyphs(self.console.options.ascii_only)
        theme = self.theme
        lines: list[RenderableType] = [
            Text.assemble(
                (self.heading, theme.brand),
                (f"  step {index + 1} of {len(steps)}", theme.muted),
            )
        ]
        lines.extend(self.completed_lines(self._summary_pairs(steps, index)))
        lines.append(
            Text.assemble(
                (f"{arrow} ", theme.info),
                (active.title, theme.strong),
            )
        )
        for note in active.notes:
            note_style = theme.warn if note.startswith("Warning:") else theme.muted
            lines.append(Text.assemble((f"{bar} ", theme.rule), (note, note_style)))
        if active.code_preview:
            caption = active.code_title or "Preview:"
            lines.append(Text.assemble((f"{bar} ", theme.rule), (caption, theme.muted)))
            lines.extend(
                Text(f"  {raw_line}", style=theme.code, overflow="fold")
                for raw_line in active.code_preview.rstrip("\n").splitlines()
            )
        if active.kind == "choice":
            for opt_idx, option in enumerate(active.options):
                selected = opt_idx == self._choice_index
                prefix = f"{arrow} " if selected else "  "
                opt_style = theme.info if selected else ""
                if selected and not theme.no_color and "bold" not in opt_style:
                    opt_style = f"bold {opt_style}".strip()
                lines.append(
                    Text.assemble(
                        (f"{bar} ", theme.rule),
                        (f"{prefix}{option}", opt_style),
                    )
                )
        else:
            effective_default = self._values.get(active.key, active.default)
            rendered_input = self._buffer.render(
                effective_default,
                theme=theme,
                ascii_only=self.console.options.ascii_only,
            )
            prompt = Text.assemble((f"{bar} ", theme.rule), (f"{active.label}: ", ""))
            prompt.append_text(rendered_input)
            lines.append(prompt)
        if self._error:
            lines.append(
                Text.assemble(
                    (f"{bar} ", theme.rule),
                    (f"{fail} {self._error}", theme.bad),
                )
            )
        dot = "*" if self.console.options.ascii_only else "·"
        hints = (
            f"Enter confirm  {dot}  Esc cancel"
            if index == 0
            else f"Enter confirm  {dot}  Shift+Tab back  {dot}  Esc cancel"
        )
        lines.append(Text.assemble((f"{bar} ", theme.rule), (hints, theme.muted)))
        return Group(*lines)

    def _refresh(self, live: Live) -> None:
        """Refresh the live view once for an actual state or terminal-size change."""
        self._renders += 1
        live.refresh()

    def run(self) -> StepperOutcome:
        """Run the interactive stepper loop inside a single transient `Live` view."""
        steps = self._steps()
        if not steps:
            return StepperOutcome(cancelled=False, values={})
        self._step_index = 0
        self._enter_step(steps[0])
        live = Live(
            console=self.console,
            get_renderable=self.frame,
            auto_refresh=False,
            transient=True,
            redirect_stdout=False,
            redirect_stderr=False,
        )
        self._renders = 1
        live.start(refresh=True)
        try:
            while True:
                key = self.reader.read_key(timeout_s=self._read_timeout_s)
                if getattr(self.reader, "eof", False):
                    return StepperOutcome(
                        cancelled=True,
                        values=dict(self._values),
                        warnings=tuple(self._warnings),
                        renders=self._renders,
                    )
                if key is None:
                    continue
                if key == RESIZE_KEY:
                    self._refresh(live)
                    continue
                steps = self._steps()
                active = steps[self._step_index]
                if key in ("ESC", "\x03") or (active.kind == "choice" and key == "q"):
                    return StepperOutcome(
                        cancelled=True,
                        values=dict(self._values),
                        warnings=tuple(self._warnings),
                        renders=self._renders,
                    )
                if key == "BACKTAB":
                    if self._step_index > 0:
                        self._step_index -= 1
                        self._enter_step(steps[self._step_index])
                        self._refresh(live)
                    elif self._error:
                        self._error = ""
                        self._refresh(live)
                    continue
                if active.kind == "choice":
                    if not active.options:
                        continue
                    if key in ("UP", "LEFT", "k"):
                        self._choice_index = (self._choice_index - 1) % len(active.options)
                        self._refresh(live)
                    elif key in ("DOWN", "RIGHT", "j"):
                        self._choice_index = (self._choice_index + 1) % len(active.options)
                        self._refresh(live)
                    elif key == "HOME" and self._choice_index != 0:
                        self._choice_index = 0
                        self._refresh(live)
                    elif key == "END" and self._choice_index != len(active.options) - 1:
                        self._choice_index = len(active.options) - 1
                        self._refresh(live)
                    elif key == "ENTER":
                        self._values[active.key] = active.options[self._choice_index]
                        self._step_index += 1
                        updated = self._steps()
                        if self._step_index >= len(updated):
                            completed = tuple(self._summary_pairs(updated, len(updated)))
                            return StepperOutcome(
                                cancelled=False,
                                values=dict(self._values),
                                completed=completed,
                                warnings=tuple(self._warnings),
                                renders=self._renders,
                            )
                        self._enter_step(updated[self._step_index])
                        self._refresh(live)
                    continue
                effective_default = self._values.get(active.key, active.default)
                if key == "ENTER":
                    candidate = (
                        effective_default if self._buffer.text == "" else self._buffer.text.strip()
                    )
                    problem = active.validator(candidate) if active.validator is not None else None
                    if problem:
                        self._error = problem
                        self._refresh(live)
                        continue
                    self._error = ""
                    self._values[active.key] = candidate
                    self._step_index += 1
                    updated = self._steps()
                    if self._step_index >= len(updated):
                        completed = tuple(self._summary_pairs(updated, len(updated)))
                        return StepperOutcome(
                            cancelled=False,
                            values=dict(self._values),
                            completed=completed,
                            warnings=tuple(self._warnings),
                            renders=self._renders,
                        )
                    self._enter_step(updated[self._step_index])
                    self._refresh(live)
                    continue
                if self._buffer.handle_key(key, default=effective_default):
                    self._error = ""
                    self._refresh(live)
        finally:
            live.stop()


def validate_port(value: str) -> str | None:
    """Validate a TCP or UDP port number from 1 to 65535."""
    stripped = value.strip()
    if not _INTEGER.fullmatch(stripped):
        return "Port must be an integer from 1 to 65535."
    port = int(stripped)
    if not 1 <= port <= 65535:
        return "Port must be from 1 to 65535."
    return None


def validate_int_range(
    value: str,
    *,
    minimum: int = 1,
    maximum: int | None = None,
    label: str = "Count",
) -> str | None:
    """Validate an integer string within `[minimum, maximum]`."""
    stripped = value.strip()
    if not _INTEGER.fullmatch(stripped):
        if maximum is not None:
            return f"{label} must be an integer from {minimum} to {maximum}."
        return f"{label} must be an integer of at least {minimum}."
    parsed = int(stripped)
    if parsed < minimum or (maximum is not None and parsed > maximum):
        if maximum is not None:
            return f"{label} must be from {minimum} to {maximum}."
        return f"{label} must be at least {minimum}."
    return None


def validate_positive_float(
    value: str,
    *,
    maximum: float = 9_999_999.0,
    max_decimals: int = 6,
    label: str = "Value",
) -> str | None:
    """Validate a positive finite floating-point number for SLO budgets."""
    stripped = value.strip()
    if not stripped:
        return f"{label} is required."
    try:
        parsed = float(stripped)
    except ValueError:
        return f"{label} must be a positive number."
    if not math.isfinite(parsed) or parsed <= 0.0:
        return f"{label} must be greater than 0."
    if parsed > maximum:
        return f"{label} must be at most {maximum:g}."
    if round(parsed, max_decimals) <= 0.0:
        return f"{label} must be at least {10 ** (-max_decimals):.{max_decimals}f}."
    return None


def format_positive_decimal(value: str) -> str:
    """Format a validated positive float string as a `NarwhalFleet` decimal literal."""
    stripped = value.strip()
    if _DECIMAL.fullmatch(stripped) and float(stripped) > 0.0:
        return stripped
    parsed = float(stripped)
    formatted = f"{parsed:.6f}".rstrip("0").rstrip(".")
    return formatted or "0.000001"


def _validate_host_port(host_part: str) -> str | None:
    """Validate an SSH host token without an unprefixed `:port` suffix."""
    if not host_part or host_part.startswith("-") or not _HOST_TOKEN.fullmatch(host_part):
        return f"Invalid SSH host '{host_part}'."
    if host_part.startswith("["):
        if "]" not in host_part:
            return f"Unclosed IPv6 bracket in '{host_part}'."
        bracket_host, _, tail = host_part[1:].partition("]")
        if not bracket_host:
            return "Empty IPv6 address in host destination."
        if tail:
            if tail.startswith(":"):
                return "Use ssh://[user@][host]:port to specify a custom SSH port."
            return f"Invalid host suffix '{tail}'."
        return None
    if host_part.count(":") == 1:
        return "Use ssh://[user@]host:port to specify a custom SSH port."
    return None


def validate_host_specs(value: str) -> str | None:
    """Validate a comma-separated list of unique SSH host destinations."""
    stripped = value.strip()
    if not stripped:
        return "Enter at least one SSH host destination."
    raw_items = stripped.split(",")
    items = [item.strip() for item in raw_items]
    if not any(items) or any(not item for item in items):
        return "Enter non-empty comma-separated SSH host destinations."
    if len(items) > 64:
        return "Enter at most 64 SSH host destinations."
    for item in items:
        if len(item) > 253 or item.startswith("-"):
            return f"Invalid SSH destination '{item}'."
        if any(ch.isspace() or ord(ch) < 32 or 0x7F <= ord(ch) <= 0x9F for ch in item):
            return f"SSH destination '{item}' cannot contain spaces or control characters."
        if item.startswith("ssh://"):
            try:
                parsed = urlsplit(item)
                _ = parsed.port
            except ValueError:
                return f"SSH destination '{item}' has an invalid port (must be 1 to 65535)."
            if not parsed.hostname or parsed.path not in ("", "/"):
                return f"SSH destination '{item}' must have a valid hostname and no path."
            if "@" in parsed.netloc and not parsed.username:
                return f"SSH destination '{item}' is missing a username before '@'."
            continue
        if "://" in item or "/" in item:
            return f"SSH destination '{item}' must be user@host, host, or ssh://user@host:port."
        host_part = item
        if "@" in item:
            user, _, host_part = item.rpartition("@")
            if not user or not _USER_TOKEN.fullmatch(user):
                return f"SSH destination '{item}' has an invalid username."
        problem = _validate_host_port(host_part)
        if problem:
            return problem
    if len(set(items)) != len(items):
        return "Each SSH host destination must be unique."
    return None


def validate_dns_label(value: str, *, label: str = "Name") -> str | None:
    """Validate a Kubernetes RFC 1123 DNS label (1 to 63 lowercase alphanumeric or `-` chars)."""
    stripped = value.strip()
    if not _DNS_LABEL.fullmatch(stripped):
        return (
            f"{label} must be 1 to 63 lowercase letters, digits, or '-', "
            "starting and ending with a letter or digit."
        )
    return None


def validate_dns_subdomain(value: str, *, label: str = "Name") -> str | None:
    """Validate a Kubernetes DNS subdomain name (up to 253 lowercase characters)."""
    stripped = value.strip()
    if not stripped or len(stripped) > 253 or not _DNS_SUBDOMAIN.fullmatch(stripped):
        return (
            f"{label} must be a valid Kubernetes DNS subdomain "
            "(lowercase letters, digits, '-', '.')."
        )
    return None
