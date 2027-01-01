from __future__ import annotations

import argparse
import contextlib
import json
import os
import queue
import subprocess
import sys
import termios
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, TextIO

from .. import __version__
from ..terminal.help_formatter import _SENTENCE_SPLIT
from . import areas, look, node
from .fleets import Board

PROTOCOL = 1
UI = Path(__file__).with_name("app.mjs")
PUSH_S = 1.0
PASSED_ON = (
    "TERM",
    "COLORTERM",
    "TERM_PROGRAM",
    "TERM_PROGRAM_VERSION",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMUX",
    "STY",
    "WT_SESSION",
    "INK_SCREEN_READER",
)
RESTORE = "\x1b[?1049l\x1b[?25h\x1b[?2004l\x1b[0m"


def summaries() -> dict[str, str]:
    from ..command import build_parser

    found: dict[str, str] = {}

    def walk(parser: argparse.ArgumentParser, path: tuple[str, ...]) -> None:
        for action in parser._actions:
            if not isinstance(action, argparse._SubParsersAction):
                continue
            helps = {choice.dest: choice.help or "" for choice in action._choices_actions}
            for name, child in action.choices.items():
                found[" ".join((*path, name))] = _SENTENCE_SPLIT.split(helps.get(name, ""))[0]
                walk(child, (*path, name))

    walk(build_parser(), ())
    return found


def environment(source: Mapping[str, str], reads: int, writes: int) -> dict[str, str]:
    return {
        **{name: source[name] for name in PASSED_ON if name in source},
        "NODE_ENV": "production",
        "NARWHAL_APP_IN": str(reads),
        "NARWHAL_APP_OUT": str(writes),
    }


def usable() -> bool:
    return (
        sys.stdin.isatty()
        and sys.stdout.isatty()
        and os.environ.get("TERM", "dumb") != "dumb"
        and UI.is_file()
    )


class Host:
    def __init__(self, binary: Path, board: Board) -> None:
        self._binary, self._board = binary, board
        self._lock = threading.Lock()
        self._asked: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._out: TextIO | None = None
        self._areas: list[dict[str, Any]] = []
        self._reading = threading.Thread(target=self._read_areas, daemon=True)

    def _read_areas(self) -> None:
        self._areas = areas.describe(summaries())

    def _send(self, message: dict[str, Any]) -> None:
        with self._lock, contextlib.suppress(OSError, ValueError):
            if self._out is not None:
                self._out.write(json.dumps(message, separators=(",", ":")) + "\n")
                self._out.flush()

    def _listen(self, stream: TextIO) -> None:
        with stream:
            for line in stream:
                with contextlib.suppress(ValueError):
                    message = json.loads(line)
                    if isinstance(message, dict):
                        self._asked.put(message)
        self._asked.put(None)

    def _hello(self) -> dict[str, Any]:
        self._reading.join()
        return {
            "type": "hello",
            "protocol": PROTOCOL,
            "version": __version__,
            "look": look.describe(),
            "areas": self._areas,
        }

    def _run(self, name: object) -> None:
        status = 0
        for argv in areas.RUNS.get(str(name), ()):
            print(f"$ narwhal {' '.join(argv)}\n", flush=True)
            with contextlib.suppress(KeyboardInterrupt):
                status = subprocess.run(
                    [sys.executable, "-m", "narwhal.command", *argv], check=False
                ).returncode
            if status:
                break
        with contextlib.suppress(EOFError, KeyboardInterrupt):
            input("\nPress Enter to return to Narwhal ")
        self._board.refresh()
        self._send({"type": "ran", "name": name, "status": status})
        self._send(self._board.snapshot())

    def _handle(self, message: dict[str, Any]) -> None:
        if message.get("type") == "ready":
            self._send(self._hello())
            self._send(self._board.snapshot())
        elif message.get("type") == "run":
            self._run(message.get("name"))

    def run(self) -> int:
        reads, down = os.pipe()
        up, writes = os.pipe()
        saved = termios.tcgetattr(sys.stdin)
        child = subprocess.Popen(
            [str(self._binary), *node.HEAP, str(UI)],
            pass_fds=(reads, writes),
            env=environment(os.environ, reads, writes),
        )
        os.close(reads)
        os.close(writes)
        self._reading.start()
        self._board.start()
        self._out = os.fdopen(down, "w", encoding="utf-8")
        threading.Thread(
            target=self._listen, args=(os.fdopen(up, encoding="utf-8"),), daemon=True
        ).start()
        try:
            while True:
                try:
                    message = self._asked.get(timeout=PUSH_S)
                except queue.Empty:
                    self._send(self._board.snapshot())
                    continue
                except KeyboardInterrupt:
                    continue
                if message is None:
                    break
                self._handle(message)
            status = child.wait()
        finally:
            self._board.stop()
            with contextlib.suppress(OSError):
                self._out.close()
            if child.poll() is None:
                child.terminate()
                child.wait()
            if child.returncode:
                sys.stdout.write(RESTORE)
                sys.stdout.flush()
                termios.tcsetattr(sys.stdin, termios.TCSADRAIN, saved)
        if status:
            print(f"narwhal: the app stopped (exit {status})", file=sys.stderr)
            return 1
        return 0


def open_app(
    *,
    find: Callable[[], Path | None] = node.find,
    start: Callable[[Path], int] | None = None,
) -> int | None:
    if not usable():
        return None
    binary = find()
    if binary is None:
        return None
    return (start or (lambda path: Host(path, Board()).run()))(binary)


def offer(*, ask: Callable[[str], str] = input, install: Callable[[], bool] = node.install) -> bool:
    if not usable():
        return False
    print(f"\nThe Narwhal app needs Node.js {node.OLDEST} or later, a download of about 60 MB.")
    with contextlib.suppress(EOFError, KeyboardInterrupt):
        if ask("Install it now? [y/N] ").strip().lower() in ("y", "yes") and install():
            return True
    print(f"To install it later, run {node.INSTALL}")
    return False
