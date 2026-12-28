"""Cbreak terminal context manager and non-blocking keystroke readers."""

from __future__ import annotations

import contextlib
import os
import select
import sys
import termios
import tty
from collections.abc import Sequence
from typing import Any, Protocol, TextIO


class KeyReader(Protocol):
    """Source of normalized single-keystroke events."""

    def read_key(self, timeout_s: float = 0.25) -> str | None:
        """Read one keystroke and return its normalized token, or None on timeout."""


class KeyStream:
    """Deterministic in-memory key reader for headless tests."""

    def __init__(self, keys: Sequence[str]) -> None:
        self._keys = list(keys)
        self._index = 0

    def read_key(self, timeout_s: float = 0.25) -> str | None:
        """Read the next scripted key token, or return `'q'` when no tokens remain."""
        _ = timeout_s
        if self._index >= len(self._keys):
            return "q"
        token = self._keys[self._index]
        self._index += 1
        return token


class RawTerminal(contextlib.AbstractContextManager["RawTerminal"]):
    """Context manager that puts a TTY stream into cbreak mode and restores it on exit."""

    def __init__(self, stream: TextIO | None = None) -> None:
        self._stream = sys.stdin if stream is None else stream
        self._fd: int | None = None
        self._saved: list[Any] | None = None

    def __enter__(self) -> RawTerminal:
        if hasattr(self._stream, "isatty") and self._stream.isatty():
            fd = self._stream.fileno()
            saved = termios.tcgetattr(fd)
            try:
                tty.setcbreak(fd)
            except BaseException:
                termios.tcsetattr(fd, termios.TCSADRAIN, saved)
                raise
            self._saved = saved
            self._fd = fd
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        _ = (exc_type, exc, tb)
        if self._fd is not None and self._saved is not None:
            fd, saved = self._fd, self._saved
            try:
                termios.tcsetattr(fd, termios.TCSADRAIN, saved)
            finally:
                self._fd = None
                self._saved = None


class PosixKeyReader:
    """Non-blocking POSIX key reader that decodes arrow and editing escape sequences."""

    def __init__(self, stream: TextIO | None = None) -> None:
        self._stream = sys.stdin if stream is None else stream

    def read_key(self, timeout_s: float = 0.25) -> str | None:
        """Read one cbreak keystroke and return its normalized token, or None on timeout."""
        fd = self._stream.fileno()
        ready, _, _ = select.select([fd], [], [], max(0.0, timeout_s))
        if not ready:
            return None
        ch = os.read(fd, 1).decode("utf-8", errors="ignore")
        if not ch:
            return "q"
        if ch == "\x03":
            raise KeyboardInterrupt
        if ch in ("\r", "\n"):
            return "ENTER"
        if ch in ("\x7f", "\x08"):
            return "BACKSPACE"
        if ch == "\t":
            return "TAB"
        if ch == "\x1b":
            more, _, _ = select.select([fd], [], [], 0.02)
            if not more:
                return "ESC"
            seq = os.read(fd, 2).decode("utf-8", errors="ignore")
            mapping = {
                "[A": "UP",
                "[B": "DOWN",
                "[C": "RIGHT",
                "[D": "LEFT",
            }
            return mapping.get(seq, "ESC")
        return ch
