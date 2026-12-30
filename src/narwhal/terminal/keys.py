"""Cbreak terminal context manager, SIGWINCH resize watcher, and non-blocking keystroke readers."""

from __future__ import annotations

import codecs
import contextlib
import os
import select
import signal
import sys
import termios
import threading
import time
import tty
from collections.abc import Sequence
from typing import Any, Protocol, TextIO

PASTE_PREFIX = "PASTE:"
RESIZE_KEY = "RESIZE"
_ESC_TIMEOUT_S = 0.025
_UTF8_CONT_TIMEOUT_S = 0.05
_PASTE_TIMEOUT_S = 0.05
_PASTE_MAX_DURATION_S = 1.0
_PASTE_MAX_BYTES = 65536
_CSI_MAX_BYTES = 128
_PASTE_END = b"\x1b[201~"

_SS3_KEYS: dict[int, str] = {
    ord("A"): "UP",
    ord("B"): "DOWN",
    ord("C"): "RIGHT",
    ord("D"): "LEFT",
    ord("H"): "HOME",
    ord("F"): "END",
    ord("Z"): "BACKTAB",
}

_CSI_FINAL_KEYS: dict[str, str] = {
    "A": "UP",
    "B": "DOWN",
    "C": "RIGHT",
    "D": "LEFT",
    "H": "HOME",
    "F": "END",
    "Z": "BACKTAB",
}

_CSI_TILDE_KEYS: dict[bytes, str] = {
    b"1": "HOME",
    b"3": "DELETE",
    b"4": "END",
    b"5": "PAGE_UP",
    b"6": "PAGE_DOWN",
    b"7": "HOME",
    b"8": "END",
}


def paste_text(token: str | None) -> str | None:
    """Extract the pasted string from a bracketed-paste token, or return None."""
    if token is not None and token.startswith(PASTE_PREFIX):
        return token[len(PASTE_PREFIX) :]
    return None


class _ResizePipeState:
    """Reference-counted self-pipe state that wakes `select.select` on `SIGWINCH`."""

    def __init__(self) -> None:
        """Initialize the inactive self-pipe state and synchronization lock."""
        self._lock = threading.Lock()
        self._depth = 0
        self._read_fd: int | None = None
        self._write_fd: int | None = None
        self._previous_handler: Any = None
        self._installed_signal = False

    @property
    def read_fd(self) -> int | None:
        """Active non-blocking wakeup pipe read descriptor, or None when inactive."""
        return self._read_fd

    def _on_sigwinch(self, signum: int, frame: Any) -> None:
        """Write one wakeup byte to the self-pipe and chain any previous signal handler."""
        write_fd = self._write_fd
        if write_fd is not None:
            with contextlib.suppress(OSError):
                os.write(write_fd, b"W")
        previous = self._previous_handler
        if callable(previous) and previous is not self._on_sigwinch:
            previous(signum, frame)

    def acquire(self) -> int | None:
        """Open the wakeup pipe and install the `SIGWINCH` handler on first acquisition."""
        with self._lock:
            if self._depth == 0:
                read_fd, write_fd = os.pipe()
                os.set_blocking(read_fd, False)
                os.set_blocking(write_fd, False)
                self._read_fd = read_fd
                self._write_fd = write_fd
                self._installed_signal = False
                self._previous_handler = None
                if (
                    hasattr(signal, "SIGWINCH")
                    and threading.current_thread() is threading.main_thread()
                ):
                    self._previous_handler = signal.getsignal(signal.SIGWINCH)
                    signal.signal(signal.SIGWINCH, self._on_sigwinch)
                    self._installed_signal = True
            self._depth += 1
            return self._read_fd

    def release(self) -> None:
        """Decrement the reference count and restore `SIGWINCH` when the count reaches zero."""
        with self._lock:
            if self._depth <= 0:
                return
            self._depth -= 1
            if self._depth > 0:
                return
            installed = self._installed_signal
            previous = self._previous_handler
            read_fd = self._read_fd
            write_fd = self._write_fd
            self._installed_signal = False
            self._previous_handler = None
            self._read_fd = None
            self._write_fd = None
            if (
                installed
                and hasattr(signal, "SIGWINCH")
                and threading.current_thread() is threading.main_thread()
            ):
                with contextlib.suppress(OSError, ValueError, TypeError):
                    signal.signal(signal.SIGWINCH, previous)
            for descriptor in (read_fd, write_fd):
                if descriptor is not None:
                    with contextlib.suppress(OSError):
                        os.close(descriptor)

    def drain(self) -> None:
        """Drain all pending wakeup bytes from the active self-pipe."""
        read_fd = self._read_fd
        if read_fd is None:
            return
        while True:
            try:
                if not os.read(read_fd, 64):
                    break
            except (BlockingIOError, InterruptedError, OSError):
                break


_RESIZE_PIPE = _ResizePipeState()


class ResizeWatcher(contextlib.AbstractContextManager["ResizeWatcher"]):
    """Context manager that wakes `PosixKeyReader` immediately when `SIGWINCH` arrives."""

    def __init__(self) -> None:
        """Initialize an unentered `ResizeWatcher`."""
        self._active = False

    @property
    def read_fd(self) -> int | None:
        """Active wakeup pipe read file descriptor, or None when not entered."""
        return _RESIZE_PIPE.read_fd if self._active else None

    def __enter__(self) -> ResizeWatcher:
        """Install or retain the process `SIGWINCH` wakeup pipe."""
        _RESIZE_PIPE.acquire()
        self._active = True
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        """Release the `SIGWINCH` wakeup pipe and restore any prior handler."""
        _ = (exc_type, exc, tb)
        if self._active:
            self._active = False
            _RESIZE_PIPE.release()


class KeyReader(Protocol):
    """Source of normalized single-keystroke events."""

    def read_key(self, timeout_s: float = 0.25) -> str | None:
        """Read one keystroke and return its normalized token, or None on timeout."""


class KeyStream:
    """Deterministic in-memory key reader for headless tests."""

    def __init__(self, keys: Sequence[str | None]) -> None:
        """Store the scripted sequence of key tokens."""
        self._keys = list(keys)
        self._index = 0
        self._eof = False

    @property
    def eof(self) -> bool:
        """End-of-stream state after all scripted keys have been consumed."""
        return self._eof

    def read_key(self, timeout_s: float = 0.25) -> str | None:
        """Read the next scripted key token, or return `'q'` when no tokens remain."""
        _ = timeout_s
        if self._index >= len(self._keys):
            self._eof = True
            return "q"
        token = self._keys[self._index]
        self._index += 1
        return token


class RawTerminal(contextlib.AbstractContextManager["RawTerminal"]):
    """Context manager that puts a TTY stream into cbreak mode and watches `SIGWINCH`."""

    def __init__(self, stream: TextIO | None = None) -> None:
        """Bind the terminal context manager to `stream` or `sys.stdin`."""
        self._stream = sys.stdin if stream is None else stream
        self._fd: int | None = None
        self._saved: list[Any] | None = None
        self._resize_active = False

    def __enter__(self) -> RawTerminal:
        """Enter cbreak mode when `stream` is a TTY and activate `SIGWINCH` wakeup."""
        _RESIZE_PIPE.acquire()
        self._resize_active = True
        try:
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
        except BaseException:
            self._resize_active = False
            _RESIZE_PIPE.release()
            raise
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        """Restore saved `termios` attributes and release the `SIGWINCH` wakeup pipe."""
        _ = (exc_type, exc, tb)
        try:
            if self._fd is not None and self._saved is not None:
                fd, saved = self._fd, self._saved
                try:
                    termios.tcsetattr(fd, termios.TCSADRAIN, saved)
                finally:
                    self._fd = None
                    self._saved = None
        finally:
            if self._resize_active:
                self._resize_active = False
                _RESIZE_PIPE.release()


class PosixKeyReader:
    """Non-blocking POSIX key reader for UTF-8 input, CSI/SS3 keys, paste, mouse, and `SIGWINCH`."""

    def __init__(self, stream: TextIO | None = None) -> None:
        """Bind the key reader to `stream` or `sys.stdin` with an incremental UTF-8 decoder."""
        self._stream = sys.stdin if stream is None else stream
        self._buffer = bytearray()
        self._pending_eof = False
        self._eof = False
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    @property
    def eof(self) -> bool:
        """End-of-stream state after stdin reaches POSIX EOF."""
        return self._eof

    def _push_front(self, data: bytes) -> None:
        """Prepend unread `data` back onto the internal byte buffer."""
        if data:
            self._buffer[0:0] = data

    def _next_byte(self, fd: int, timeout_s: float) -> bytes | None:
        """Read one byte from the buffer or `fd`, returning `b''` on EOF or None on timeout."""
        if self._buffer:
            return bytes([self._buffer.pop(0)])
        ready, _, _ = select.select([fd], [], [], max(0.0, timeout_s))
        if not ready:
            return None
        chunk = os.read(fd, 1)
        if not chunk:
            return b""
        if len(chunk) == 1:
            return chunk
        self._buffer.extend(chunk[1:])
        return chunk[:1]

    def _decode_utf8(self, fd: int, lead: bytes) -> str:
        """Decode a non-ASCII UTF-8 sequence incrementally without emitting empty strings."""
        self._decoder.reset()
        text = self._decoder.decode(lead, final=False)
        while not text:
            nxt = self._next_byte(fd, _UTF8_CONT_TIMEOUT_S)
            if nxt is None:
                text = self._decoder.decode(b"", final=True)
                break
            if nxt == b"":
                self._pending_eof = True
                text = self._decoder.decode(b"", final=True)
                break
            if (nxt[0] & 0xC0) != 0x80:
                self._push_front(nxt)
                text = self._decoder.decode(b"", final=True)
                break
            text = self._decoder.decode(nxt, final=False)
        if len(text) > 1:
            self._push_front(text[1:].encode("utf-8"))
            return text[0]
        return text or "\ufffd"

    def _read_chunk(self, fd: int, timeout_s: float) -> bytes | None:
        """Read up to 4096 buffered or available bytes from `fd`, returning `b''` on EOF or None."""
        if self._buffer:
            chunk = bytes(self._buffer)
            self._buffer.clear()
            return chunk
        ready, _, _ = select.select([fd], [], [], max(0.0, timeout_s))
        if not ready:
            return None
        return os.read(fd, 4096)

    def _read_bracketed_paste(self, fd: int) -> str:
        """Drain a bracketed paste payload up to `ESC [ 201 ~` and return a `PASTE:` token."""
        collected = bytearray()
        window = bytearray()
        end_len = len(_PASTE_END)
        keep_tail = end_len - 1
        deadline = time.monotonic() + _PASTE_MAX_DURATION_S
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            chunk = self._read_chunk(fd, min(_PASTE_TIMEOUT_S, remaining))
            if chunk is None:
                break
            if chunk == b"":
                self._pending_eof = True
                break
            window.extend(chunk)
            end_idx = window.find(_PASTE_END)
            if end_idx != -1:
                if len(collected) < _PASTE_MAX_BYTES:
                    need = _PASTE_MAX_BYTES - len(collected)
                    collected.extend(window[: min(end_idx, need)])
                after = bytes(window[end_idx + end_len :])
                if after:
                    self._push_front(after)
                window.clear()
                break
            if len(window) > keep_tail:
                flush_len = len(window) - keep_tail
                if len(collected) < _PASTE_MAX_BYTES:
                    need = _PASTE_MAX_BYTES - len(collected)
                    collected.extend(window[: min(flush_len, need)])
                del window[:flush_len]
        if window and len(collected) < _PASTE_MAX_BYTES:
            collected.extend(window[: _PASTE_MAX_BYTES - len(collected)])
        pasted = (
            collected.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
        )
        return f"{PASTE_PREFIX}{pasted}"

    def _drain_osc(self, fd: int) -> None:
        """Drain an incoming OSC terminal sequence through BEL or string terminator."""
        prev_esc = False
        deadline = time.monotonic() + _PASTE_MAX_DURATION_S
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            chunk = self._read_chunk(fd, min(_ESC_TIMEOUT_S, remaining))
            if chunk is None:
                return
            if chunk == b"":
                self._pending_eof = True
                return
            if prev_esc and chunk.startswith(b"\\"):
                if len(chunk) > 1:
                    self._push_front(chunk[1:])
                return
            bel_idx = chunk.find(b"\x07")
            st_idx = chunk.find(b"\x1b\\")
            end_after: int | None = None
            if bel_idx != -1 and (st_idx == -1 or bel_idx < st_idx):
                end_after = bel_idx + 1
            elif st_idx != -1:
                end_after = st_idx + 2
            if end_after is not None:
                if end_after < len(chunk):
                    self._push_front(chunk[end_after:])
                return
            prev_esc = chunk.endswith(b"\x1b")

    def _decode_csi(self, fd: int) -> str | None:
        """Drain a CSI sequence and return its normalized key token, or None when ignored."""
        body = bytearray()
        final: int | None = None
        while True:
            nxt = self._next_byte(fd, _ESC_TIMEOUT_S)
            if nxt is None:
                return "ESC" if not body else None
            if nxt == b"":
                self._pending_eof = True
                return "ESC" if not body else None
            byte = nxt[0]
            if 0x20 <= byte <= 0x3F:
                if len(body) < _CSI_MAX_BYTES:
                    body.append(byte)
                continue
            if 0x40 <= byte <= 0x7E:
                final = byte
                break
            self._push_front(nxt)
            return None

        final_ch = chr(final)
        params = bytes(body)
        if not params and final_ch == "M":
            for _ in range(3):
                extra = self._next_byte(fd, _ESC_TIMEOUT_S)
                if extra == b"":
                    self._pending_eof = True
                    break
                if extra is None:
                    break
            return None
        if params.startswith((b"<", b"?", b">", b"=")):
            return None
        if final_ch in _CSI_FINAL_KEYS:
            return _CSI_FINAL_KEYS[final_ch]
        if final_ch == "~":
            primary = params.split(b";", 1)[0]
            if primary == b"200":
                return self._read_bracketed_paste(fd)
            return _CSI_TILDE_KEYS.get(primary)
        return None

    def _decode_escape(self, fd: int) -> str | None:
        """Decode an `ESC`-prefixed SS3, CSI, OSC, or bare `ESC` event."""
        nxt = self._next_byte(fd, _ESC_TIMEOUT_S)
        if nxt is None:
            return "ESC"
        if nxt == b"":
            self._pending_eof = True
            return "ESC"
        if nxt == b"\x1b":
            self._push_front(nxt)
            return "ESC"
        if nxt == b"[":
            return self._decode_csi(fd)
        if nxt == b"O":
            ss3 = self._next_byte(fd, _ESC_TIMEOUT_S)
            if ss3 is None:
                return "ESC"
            if ss3 == b"":
                self._pending_eof = True
                return "ESC"
            return _SS3_KEYS.get(ss3[0])
        if nxt == b"]":
            self._drain_osc(fd)
            return None
        return "ESC"

    def read_key(self, timeout_s: float = 0.25) -> str | None:
        """Read one cbreak keystroke or `SIGWINCH` wakeup and return its token, or None."""
        if self._pending_eof and not self._buffer:
            self._pending_eof = False
            self._eof = True
            return "q"
        fd = self._stream.fileno()
        if self._buffer:
            first = bytes([self._buffer.pop(0)])
        else:
            wake_fd = _RESIZE_PIPE.acquire()
            try:
                watched = [fd] if wake_fd is None else [fd, wake_fd]
                ready, _, _ = select.select(watched, [], [], max(0.0, timeout_s))
                if not ready:
                    return None
                if fd not in ready:
                    _RESIZE_PIPE.drain()
                    return RESIZE_KEY
                chunk = os.read(fd, 1)
            finally:
                _RESIZE_PIPE.release()
            if not chunk:
                self._eof = True
                return "q"
            first = chunk[:1]
            if len(chunk) > 1:
                self._buffer.extend(chunk[1:])

        byte = first[0]
        if byte >= 0x80:
            return self._decode_utf8(fd, first)
        ch = chr(byte)
        if ch == "\x03":
            raise KeyboardInterrupt
        if ch in ("\r", "\n"):
            return "ENTER"
        if ch in ("\x7f", "\x08"):
            return "BACKSPACE"
        if ch == "\t":
            return "TAB"
        if ch == "\x1b":
            return self._decode_escape(fd)
        return ch
