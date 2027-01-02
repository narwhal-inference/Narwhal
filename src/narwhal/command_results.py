"""JSON command-result envelope with status, data, artifacts, and redacted errors."""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

import httpx

from .contracts import COMMAND_RESULT, CONTRACTS, versioned
from .redaction import Redactor
from .terminal.console import (
    COLOR_CHOICES,
    THEME_CHOICES,
    ColorMode,
    ThemeMode,
    reset_color_mode,
    reset_theme_explicit,
    reset_theme_mode,
    set_color_mode,
    set_theme_explicit,
    set_theme_mode,
)

EXIT_CODES = {
    "success": 0,
    "failed_gate": 1,
    "invalid_input": 2,
    "degraded": 3,
    "error": 4,
    "interrupted": 130,
}
STATUS_BY_EXIT = {code: name for name, code in EXIT_CODES.items()}
EXIT_SEVERITY = {
    0: 0,
    3: 1,
    1: 2,
    2: 3,
    4: 4,
    130: 5,
}


def status_for_exit(code: int) -> str:
    """Return the result status string corresponding to `code`."""
    return STATUS_BY_EXIT.get(code, "error" if code else "success")


def most_severe_exit(codes: Iterable[int]) -> int:
    """Return the highest-severity Narwhal exit code from `codes`, or `0` when empty."""
    best = 0
    best_rank = -1
    for code in codes:
        rank = EXIT_SEVERITY.get(code, 4 if code else 0)
        if rank > best_rank:
            best_rank = rank
            best = code
    return best


@dataclass
class _Result:
    """Mutable result state for the active command."""

    command: str
    operation: str
    status: str | None = None
    data: dict[str, Any] = field(default_factory=dict)
    artifacts: dict[Path, tuple[str, tuple[int, int] | None]] = field(default_factory=dict)
    errors: list[dict[str, Any]] = field(default_factory=list)
    secrets: set[str] = field(default_factory=set)


_active: ContextVar[_Result | None] = ContextVar("command_result", default=None)


@dataclass
class SubresultCapture:
    """Captured payload, status, exit code, and errors for one sub-operation."""

    operation: str
    status: str = "success"
    exit_code: int = 0
    data: dict[str, Any] = field(default_factory=dict)
    errors: list[dict[str, Any]] = field(default_factory=list)

    def finalize(self, code: int, active_status: str | None) -> None:
        """Finalize `status` and `exit_code` from a callback return code or recorded status."""
        if active_status is not None and active_status in EXIT_CODES:
            self.status = active_status
            self.exit_code = code if code else EXIT_CODES[active_status]
            if self.status != "success" and self.exit_code == 0:
                self.exit_code = EXIT_CODES[self.status]
        else:
            self.exit_code = code
            self.status = status_for_exit(code)


@contextmanager
def capture_subresult(
    operation: str,
    *,
    command: str = "narwhal",
) -> Iterator[tuple[SubresultCapture, _Result]]:
    """Isolate `set_data`, `set_status`, and `record_error` for one sub-operation in JSON mode."""
    parent = _active.get()
    capture = SubresultCapture(operation=operation)
    child = _Result(command, operation)
    if parent is None:
        yield capture, child
        return
    token = _active.set(child)
    try:
        yield capture, child
    finally:
        _active.reset(token)
        parent.secrets |= child.secrets
        for artifact_path, entry in child.artifacts.items():
            parent.artifacts.setdefault(artifact_path, entry)


def json_mode() -> bool:
    """Return True when the active command emits a JSON result document."""
    return _active.get() is not None


def add_format(parser: argparse.ArgumentParser) -> None:
    """Add the `--format` option for text or JSON output."""
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="output format. json writes one result document to stdout and sends other output "
        "to stderr (default: %(default)s)",
    )


def add_color(parser: argparse.ArgumentParser) -> None:
    """Add the `--color` option for terminal color output."""
    parser.add_argument(
        "--color",
        choices=COLOR_CHOICES,
        default="auto",
        help="terminal color mode (default: %(default)s)",
    )


def add_theme(parser: argparse.ArgumentParser) -> None:
    """Add the `--theme` option for terminal palette selection."""
    parser.add_argument(
        "--theme",
        choices=THEME_CHOICES,
        default="auto",
        help="terminal color theme (default: %(default)s)",
    )


def color_arguments(argv: list[str]) -> tuple[list[str], ColorMode]:
    """Strip valid `--color` flags from `argv` and return the remaining args and color mode."""
    stripped: list[str] = []
    selected: ColorMode = "auto"
    index = 0
    while index < len(argv):
        value = argv[index]
        if value == "--":
            stripped.extend(argv[index:])
            break
        if value.startswith("--color="):
            choice = value.partition("=")[2]
            if choice in COLOR_CHOICES:
                selected = choice  # type: ignore[assignment]
                index += 1
                continue
        elif value == "--color" and index + 1 < len(argv) and argv[index + 1] in COLOR_CHOICES:
            selected = argv[index + 1]  # type: ignore[assignment]
            index += 2
            continue
        stripped.append(value)
        index += 1
    return stripped, selected


def _extract_theme(argv: list[str]) -> tuple[list[str], ThemeMode, bool]:
    """Strip valid `--theme` flags from `argv` and report whether one was explicitly set."""
    stripped: list[str] = []
    selected: ThemeMode = "auto"
    explicit = False
    index = 0
    while index < len(argv):
        value = argv[index]
        if value == "--":
            stripped.extend(argv[index:])
            break
        if value.startswith("--theme="):
            choice = value.partition("=")[2]
            if choice in THEME_CHOICES:
                selected = choice  # type: ignore[assignment]
                explicit = True
                index += 1
                continue
        elif value == "--theme" and index + 1 < len(argv) and argv[index + 1] in THEME_CHOICES:
            selected = argv[index + 1]  # type: ignore[assignment]
            explicit = True
            index += 2
            continue
        stripped.append(value)
        index += 1
    return stripped, selected, explicit


def theme_arguments(argv: list[str]) -> tuple[list[str], ThemeMode]:
    """Strip valid `--theme` flags from `argv` and return the remaining args and theme mode."""
    stripped, selected, _ = _extract_theme(argv)
    return stripped, selected


def protect_environment(name: str) -> None:
    """Mark an environment variable's value for redaction in the active result."""
    if (result := _active.get()) is not None and name and (value := os.environ.get(name)):
        result.secrets.add(value)


def protect_value(value: str | None) -> None:
    """Mark a secret string for redaction in the active result."""
    if (result := _active.get()) is not None and value:
        result.secrets.add(value)


def set_operation(operation: str) -> None:
    """Set the operation name on the active result."""
    if (result := _active.get()) is not None:
        result.operation = operation


def set_data(data: Mapping[str, Any]) -> None:
    """Merge key-value fields into the active result payload."""
    if (result := _active.get()) is not None:
        result.data.update(data)


def set_status(status: str) -> None:
    """Set the status code on the active result."""
    if status not in EXIT_CODES:
        raise ValueError(f"unknown command status {status!r}")
    if (result := _active.get()) is not None:
        result.status = status


def _signature(path: Path) -> tuple[int, int] | None:
    """Return a file's `(mtime_ns, size)` tuple, or None if `path` is missing or unreadable."""
    try:
        stat = path.stat()
        return stat.st_mtime_ns, stat.st_size
    except OSError:
        return None


def add_artifact(kind: str, path: str | Path) -> None:
    """Record a file path as an artifact on the active result."""
    if (result := _active.get()) is not None:
        resolved = Path(path).expanduser().absolute()
        result.artifacts.setdefault(resolved, (kind, _signature(resolved)))


def record_error(
    code: str,
    message: str,
    *,
    stage: str | None = None,
    engine: str | None = None,
    field: str | None = None,
    context: Mapping[str, Any] | None = None,
) -> None:
    """Append a structured error entry to the active result."""
    if (result := _active.get()) is not None:
        row: dict[str, Any] = {"code": code, "message": message, "command": result.command}
        row.update(
            {
                key: value
                for key, value in (("stage", stage), ("engine", engine), ("field", field))
                if value is not None
            }
        )
        if context:
            row["context"] = dict(context)
        result.errors.append(row)


class _RedactedStream:
    """Line-buffered stream wrapper that redacts secrets and captures the last argument error."""

    def __init__(self, stream: TextIO, redact: Callable[[str], str]) -> None:
        """Wrap `stream` with line-buffered secret redaction and argument-error capture."""
        self.stream = stream
        self.redact = redact
        self.pending = ""
        self.argument_error = ""

    def write(self, value: str) -> int:
        """Redact each complete line and write it to the wrapped stream."""
        self.pending += value
        while "\n" in self.pending:
            line, self.pending = self.pending.split("\n", 1)
            sanitized = self.redact(line)
            if ": error: " in sanitized:
                self.argument_error = sanitized.split(": error: ", 1)[1][:8192]
            self.stream.write(sanitized + "\n")
        return len(value)

    def flush(self) -> None:
        """Redact any buffered partial line and flush the wrapped stream."""
        if self.pending:
            self.stream.write(self.redact(self.pending))
            self.pending = ""
        self.stream.flush()

    def isatty(self) -> bool:
        """Return False because the redacted wrapper is never an interactive terminal."""
        return False


@contextmanager
def _child_stdout(diagnostics: _RedactedStream) -> Iterator[None]:
    """Capture child-process stdout and stderr and replay them through `diagnostics`."""
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as capture:
        saved_stdout, saved_stderr = os.dup(1), os.dup(2)
        original_stream = diagnostics.stream
        progress = None
        try:
            try:
                if original_stream.fileno() == 2:
                    progress = os.fdopen(os.dup(saved_stderr), "w", encoding="utf-8")
                    diagnostics.stream = progress
            except (AttributeError, io.UnsupportedOperation):
                pass
            os.dup2(capture.fileno(), 1)
            os.dup2(capture.fileno(), 2)
            yield
        finally:
            diagnostics.flush()
            os.dup2(saved_stdout, 1)
            os.dup2(saved_stderr, 2)
            os.close(saved_stdout)
            os.close(saved_stderr)
            diagnostics.stream = original_stream
            if progress is not None:
                progress.close()
            capture.seek(0)
            for line in capture:
                diagnostics.write(line)
            diagnostics.flush()


def output_arguments(argv: list[str]) -> tuple[list[str], bool]:
    """Strip `--format` flags from `argv` and return the remaining args and JSON-mode flag."""
    stripped: list[str] = []
    requested = False
    index = 0
    while index < len(argv):
        value = argv[index]
        if value == "--":
            stripped.extend(argv[index:])
            break
        if value in {"--format=json", "--format=text"}:
            requested = value.endswith("json")
        elif value == "--format" and index + 1 < len(argv) and argv[index + 1] in {"text", "json"}:
            index += 1
            requested = argv[index] == "json"
        else:
            stripped.append(value)
        index += 1
    return stripped, requested


def _exception(exc: BaseException) -> tuple[str, str]:
    """Map `exc` to a `(status, error_code)` pair."""
    if isinstance(exc, KeyboardInterrupt):
        return "interrupted", "stage_cancelled" if hasattr(exc, "stage") else "interrupted"
    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)) or (
        hasattr(exc, "stage") and "timeout" in type(exc).__name__.lower()
    ):
        return "error", "stage_timeout"
    if isinstance(exc, FileNotFoundError):
        return "invalid_input", "input_missing"
    if isinstance(exc, FileExistsError):
        return "invalid_input", "output_exists"
    if isinstance(exc, PermissionError):
        return "error", "permission_denied"
    if isinstance(exc, (ValueError, KeyError, TypeError)):
        return "invalid_input", "invalid_input"
    if isinstance(exc, httpx.HTTPError):
        return "error", "engine_http_error"
    return "error", "operation_failed"


def invoke(
    command: str,
    argv: list[str] | None,
    callback: Callable[[list[str]], int],
    *,
    operation: str = "run",
    capture_child_stdout: bool = True,
) -> int:
    """Run `callback` and emit one JSON result document when `--format json` is active."""
    raw = list(sys.argv[1:] if argv is None else argv)
    without_format, requested = output_arguments(raw)
    without_color, selected_color = color_arguments(without_format)
    arguments, selected_theme, explicit_theme = _extract_theme(without_color)
    color_token = set_color_mode(selected_color)
    theme_token = set_theme_mode(selected_theme)
    explicit_token = set_theme_explicit(explicit_theme)
    if not requested:
        try:
            return callback(arguments)
        finally:
            reset_theme_explicit(explicit_token)
            reset_theme_mode(theme_token)
            reset_color_mode(color_token)
    result = _Result(command, operation)
    token = _active.set(result)
    stdout = sys.stdout
    redactor = Redactor()

    def redact(value: str) -> str:
        """Redact active result secrets from `value`."""
        return redactor.text(value, result.secrets)

    diagnostics = _RedactedStream(sys.stderr, redact)
    try:
        children = _child_stdout(diagnostics) if capture_child_stdout else nullcontext()
        with children, redirect_stdout(diagnostics), redirect_stderr(diagnostics):
            try:
                code = callback(arguments)
                if result.status is None:
                    result.status = status_for_exit(code)
                if code and not result.errors:
                    record_error(result.status, "Operation completed with " + result.status)
            except SystemExit as exc:
                result.status = "success" if exc.code in (None, 0) else "invalid_input"
                if result.status != "success":
                    message = diagnostics.argument_error or "Command arguments failed validation"
                    option = re.search(r"--[a-zA-Z][a-zA-Z0-9-]*", message)
                    record_error(
                        "invalid_arguments",
                        message,
                        stage="arguments",
                        field=option.group() if option is not None else None,
                    )
            except (
                OSError,
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
                RuntimeError,
                httpx.HTTPError,
                subprocess.SubprocessError,
                KeyboardInterrupt,
            ) as exc:
                result.status, error = _exception(exc)
                record_error(
                    error,
                    str(exc) or result.status,
                    stage=getattr(exc, "stage", result.operation),
                    context=getattr(exc, "context", None),
                )
                print(str(exc) or result.status, file=sys.stderr)
        diagnostics.flush()
        artifacts = []
        for path, (kind, before) in result.artifacts.items():
            after = _signature(path)
            state = (
                "missing"
                if after is None
                else "created"
                if before is None
                else "existing"
                if before == after
                else "updated"
            )
            artifacts.append({"kind": kind, "path": str(path), "state": state})
        exit_code = EXIT_CODES[result.status or "error"]
        payload = versioned(
            COMMAND_RESULT,
            {
                "command": command,
                "operation": result.operation,
                "status": result.status,
                "exit_code": exit_code,
                "data": result.data,
                "artifacts": artifacts,
                "errors": result.errors,
            },
        )

        schemas = {contract.schema for contract in CONTRACTS.values()}

        def identifier(key: str, value: str) -> bool:
            """Return True when `key` and `value` name a contract schema or digest field."""
            if key == "schema" and value in schemas:
                return True
            return key.endswith(("sha256", "digest", "fingerprint")) and bool(
                re.fullmatch(r"(?:sha256:)?[0-9a-fA-F]{40,128}", value)
            )

        redactor.secrets |= result.secrets
        redactor.references(result.data)
        for row in result.errors:
            redactor.references(row.get("context"))

        def clean(value: Any) -> Any:
            """Redact secrets from structured result data while preserving known digests."""
            return redactor.value(value, identifier)

        payload["data"] = clean(result.data)
        payload["artifacts"] = [{**row, "path": redact(row["path"])} for row in artifacts]
        payload["errors"] = [
            {
                **row,
                "message": redact(row["message"]),
                **({"context": clean(row["context"])} if "context" in row else {}),
            }
            for row in result.errors
        ]
        print(json.dumps(payload, sort_keys=True, allow_nan=False), file=stdout)
        return exit_code
    finally:
        _active.reset(token)
        reset_theme_explicit(explicit_token)
        reset_theme_mode(theme_token)
        reset_color_mode(color_token)
