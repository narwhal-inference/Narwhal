"""Node subprocess host, pipe protocol, and terminal handoff for `narwhal`."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import queue
import shlex
import signal
import subprocess
import sys
import termios
import threading
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any, TextIO

from .. import __version__
from ..fleet import names
from ..redaction import Redactor
from ..terminal.console import color_mode, theme_mode
from ..terminal.help_formatter import _SENTENCE_SPLIT
from . import areas, look, node
from .actions import ACTIONS, FLEET_TARGET, ROUTER_TARGETS, Runner
from .fleets import Board
from .tools import Toolbox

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
INTERRUPTED = 128 + signal.SIGINT
STOP_S = 10
CLOSE_S = 2


def summaries() -> dict[str, str]:
    """First-sentence help text for every registered `narwhal` subcommand."""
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
    """Sanitized child environment variables and pipe descriptors for Node."""
    return {
        **{name: source[name] for name in PASSED_ON if name in source},
        "NODE_ENV": "production",
        "NARWHAL_APP_IN": str(reads),
        "NARWHAL_APP_OUT": str(writes),
    }


def _command(argv: areas.Argv) -> list[str]:
    chosen = (("--theme", theme_mode()), ("--color", color_mode()))
    look_flags = [part for flag, mode in chosen if mode != "auto" for part in (flag, mode)]
    return [sys.executable, "-P", "-m", "narwhal.command", *look_flags, *argv]


@contextlib.contextmanager
def _signals() -> Iterator[None]:
    def leave(number: int, _frame: object) -> None:
        raise SystemExit(128 + number)

    held = {number: signal.signal(number, leave) for number in (signal.SIGTERM, signal.SIGHUP)}
    try:
        yield
    finally:
        for number, handler in held.items():
            signal.signal(number, handler)


def usable() -> bool:
    """Whether `stdin` and `stdout` are an interactive terminal with the UI bundle."""
    return (
        sys.stdin.isatty()
        and sys.stdout.isatty()
        and os.environ.get("TERM", "dumb") != "dumb"
        and UI.is_file()
    )


class Host:
    """Supervisor bridging the Ink Node process, fleet `Board`, and CLI subprocesses."""

    def __init__(self, binary: Path, board: Board, *, tools: Toolbox | None = None) -> None:
        self._binary, self._board = binary, board
        self._lock = threading.Lock()
        self._views: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._asked: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._out: TextIO | None = None
        self._ready = False
        self._started = threading.Event()
        self._runner = Runner(_command)
        self._tools = tools if tools is not None else Toolbox()

    def _send_areas(self) -> None:
        try:
            raw = subprocess.check_output(
                [
                    sys.executable,
                    "-P",
                    "-c",
                    "import json; from narwhal.app.host import summaries; "
                    "print(json.dumps(summaries()))",
                ],
                text=True,
                timeout=STOP_S,
            )
            found = json.loads(raw)
        except (OSError, subprocess.SubprocessError, ValueError):
            found = summaries()
        described = areas.describe(found)
        self._started.wait()
        self._send({"type": "areas", "areas": described})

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

    @staticmethod
    def _hello() -> dict[str, Any]:
        return {
            "type": "hello",
            "protocol": PROTOCOL,
            "version": __version__,
            "look": look.describe(),
        }

    @staticmethod
    def _call_process(argv: list[str], *, env: Mapping[str, str] | None = None) -> int:
        interrupted = threading.Event()
        before = signal.signal(signal.SIGINT, lambda *_: interrupted.set())
        try:
            process = subprocess.Popen(argv, env=None if env is None else dict(env))
            try:
                status = process.wait()
            finally:
                if process.poll() is None:
                    process.terminate()
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        process.wait(STOP_S)
        finally:
            signal.signal(signal.SIGINT, before)
        return INTERRUPTED if interrupted.is_set() else status

    @classmethod
    def _call(cls, argv: areas.Argv) -> int:
        return cls._call_process(_command(argv))

    def _commands(self, name: str, fleet: object) -> tuple[areas.Argv, ...]:
        if name != "ask":
            return areas.RUNS.get(name, ())
        tracker = self._board.tracker(str(fleet))
        if tracker is None or not tracker.source.reach:
            return ()
        return (("fleet", "ask", *tracker.source.reach),)

    def _run(self, name: str, fleet: object = None) -> None:
        status = 0
        for argv in self._commands(name, fleet):
            print(f"$ narwhal {shlex.join(argv)}\n", flush=True)
            status = self._call(argv)
            if status:
                break
        with contextlib.suppress(EOFError, KeyboardInterrupt):
            input("\nPress Enter to return to Narwhal ")
        self._board.refresh()
        self._send({"type": "ran", "name": name, "status": status})
        self._send(self._board.snapshot())

    def _handle(self, message: dict[str, Any]) -> None:
        kind = message.get("type")
        if kind == "ready":
            self._ready = True
            self._send(self._hello())
            self._send(self._board.snapshot())
            self._started.set()
        elif kind == "run":
            self._run(str(message.get("name")), message.get("fleet"))
        elif kind == "view":
            self._views.put(message)
        elif kind == "save":
            self._save(str(message.get("name")), str(message.get("location")))
        elif kind == "act":
            self._act(
                str(message.get("action") or ""),
                str(message.get("fleet") or ""),
                str(message.get("engine") or ""),
                entry=str(message.get("entry") or ""),
                allow_outage=bool(message.get("allow_outage", False)),
            )
        elif kind == "tool":
            raw_params = message.get("params")
            params: Mapping[str, Any] = raw_params if isinstance(raw_params, Mapping) else {}
            self._tool(str(message.get("tool") or ""), params, str(message.get("fleet") or ""))
        elif kind == "shell":
            raw_params = message.get("params")
            params = raw_params if isinstance(raw_params, Mapping) else {}
            self._shell(params, str(message.get("fleet") or ""))

    def _valid_target(self, tracker: Any, action: str, target: str, entry: str) -> bool:
        if target.startswith("-") or entry.startswith("-"):
            return False
        if action in ("reset", "autoscale"):
            return target in ("", FLEET_TARGET)
        if action in ("drain", "restore") and target == FLEET_TARGET:
            return True
        if action == "join":
            return bool(entry or target)
        if target in ROUTER_TARGETS:
            return action == "restart"
        return bool(target) and bool(tracker.has(target))

    def _act(
        self,
        action: str,
        fleet: str,
        engine: str,
        *,
        entry: str = "",
        allow_outage: bool = False,
    ) -> None:
        shown_target = entry or ("fleet" if engine in ("", FLEET_TARGET) else engine)
        answer = {"type": "acted", "action": action, "fleet": fleet, "engine": shown_target}
        tracker = self._board.tracker(fleet)
        if action not in ACTIONS or tracker is None or not tracker.source.reach:
            self._send({**answer, "summary": "", "error": "this fleet cannot be changed from here"})
        elif not self._valid_target(tracker, action, engine, entry):
            self._send({**answer, "summary": "", "error": f"{engine} is no longer in this fleet"})
        elif self._runner.busy:
            self._send({**answer, "summary": "", "error": f"{self._runner.title} is still running"})
        else:
            secrets = Redactor(tracker.source.tokens)

            def finished(summary: str, error: str = "") -> None:
                with contextlib.suppress(Exception):
                    tracker.poll()
                self._send(self._board.snapshot())
                self._send(
                    {
                        **answer,
                        "summary": secrets.text(summary),
                        "error": secrets.text(error),
                    }
                )

            try:
                self._runner.start(
                    action,
                    engine,
                    tracker.source.reach,
                    finished,
                    entry=entry,
                    allow_outage=allow_outage,
                )
            except (OSError, ValueError) as exc:
                self._send(
                    {
                        **answer,
                        "summary": "",
                        "error": secrets.text(str(exc) or type(exc).__name__),
                    }
                )

    def _secrets_for(self, fleet: str) -> tuple[str, ...]:
        tracker = self._board.tracker(fleet) if fleet else None
        return tracker.source.tokens if tracker is not None else ()

    def _tool(self, tool: str, params: Mapping[str, Any], fleet: str) -> None:
        secrets = self._secrets_for(fleet)

        def job() -> None:
            result = self._tools.execute(tool, params, secrets=secrets)
            self._send(result)

        threading.Thread(target=job, name="app-tool", daemon=True).start()

    def _shell(self, params: Mapping[str, Any], fleet: str) -> None:
        secrets = Redactor(self._secrets_for(fleet))
        cleanup: Callable[[], None] | None = None
        label = "deploy shell"
        error = ""
        status = 1
        try:
            argv, client_env, cleanup, label = self._tools.prepare_shell(params)
            status = self._call_process(argv, env=client_env)
        except Exception as exc:
            error = secrets.text(str(exc) or type(exc).__name__)
        finally:
            if cleanup is not None:
                with contextlib.suppress(OSError):
                    cleanup()
        self._board.refresh()
        summary = f"Closed host shell ({label})" if status == 0 and not error else ""
        shell_err = error or (f"{label} exited with status {status}" if status else "")
        self._send(
            {
                "type": "tool_result",
                "tool": "shell",
                "ok": status == 0 and not shell_err,
                "summary": summary,
                "error": shell_err,
                "rows": [
                    [(summary or shell_err, "ok" if status == 0 and not shell_err else "bad")]
                ],
                "data": {"status": status, "label": label},
                "tunnels": self._tools.list_tunnels(),
            }
        )
        self._send({"type": "ran", "name": label, "status": 0 if not shell_err else status})
        self._send(self._board.snapshot())

    def _save(self, name: str, location: str) -> None:
        answer = {"type": "saved", "name": name, "location": "", "error": ""}
        try:
            answer["location"] = names.add(name, location or None).location
        except (OSError, ValueError) as error:
            answer["error"] = str(error)
        else:
            self._board.refresh()
            self._send(self._board.snapshot())
        self._send(answer)

    def _read_views(self) -> None:
        while (message := self._views.get()) is not None:
            while not self._views.empty():
                if (message := self._views.get()) is None:
                    return
            asked = {key: str(message.get(key) or "") for key in ("fleet", "engine", "name")}
            tracker = self._board.tracker(asked["fleet"])
            rows = tracker.view(asked["name"], asked["engine"]) if tracker is not None else []
            self._send({"type": "view", **asked, "rows": rows})

    def _serve(self) -> None:
        while True:
            try:
                message = self._asked.get(timeout=PUSH_S)
                if message is None:
                    return
                self._handle(message)
            except queue.Empty:
                if self._ready:
                    self._send(self._board.snapshot())
            except KeyboardInterrupt:
                continue

    def run(self) -> int | None:
        """Spawn the Ink UI subprocess, serve protocol messages, and return its status."""
        reads, down = os.pipe()
        up, writes = os.pipe()
        saved = termios.tcgetattr(sys.stdin)
        try:
            child = subprocess.Popen(
                [str(self._binary), *node.HEAP, str(UI)],
                pass_fds=(reads, writes),
                env=environment(os.environ, reads, writes),
            )
        except OSError:
            for end in (down, up):
                os.close(end)
            return None
        finally:
            os.close(reads)
            os.close(writes)
        for name, job in (("app-areas", self._send_areas), ("app-views", self._read_views)):
            threading.Thread(target=job, name=name, daemon=True).start()
        self._board.start()
        self._out = os.fdopen(down, "w", encoding="utf-8")
        threading.Thread(
            target=self._listen, args=(os.fdopen(up, encoding="utf-8"),), daemon=True
        ).start()
        with _signals():
            try:
                self._serve()
                status = child.wait()
            finally:
                self._tools.close_all()
                self._board.stop()
                self._started.set()
                self._views.put(None)
                with contextlib.suppress(OSError):
                    self._out.close()
                try:
                    child.wait(CLOSE_S)
                except subprocess.TimeoutExpired:
                    child.terminate()
                    try:
                        child.wait(CLOSE_S)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()
                if child.returncode:
                    with contextlib.suppress(OSError, termios.error):
                        sys.stdout.write(RESTORE if self._ready else "")
                        sys.stdout.flush()
                        termios.tcsetattr(sys.stdin, termios.TCSADRAIN, saved)
        if not self._ready:
            return None
        self._runner.finish()
        if status:
            print(f"narwhal: the app stopped (exit {status})", file=sys.stderr)
            return 1
        return 0


def open_app(
    *,
    find: Callable[[], Path | None] = node.find,
    start: Callable[[Path], int | None] | None = None,
) -> int | None:
    """Launch the terminal app when usable and Node is available, or return None."""
    if not usable():
        return None
    binary = find()
    if binary is None:
        return None
    return (start or (lambda path: Host(path, Board()).run()))(binary)


def offer(*, ask: Callable[[str], str] = input, install: Callable[[], bool] = node.install) -> bool:
    """Prompt to install the packaged Node runtime and return whether it succeeded."""
    if not usable():
        return False
    print(f"\nThe Narwhal app needs Node.js {node.OLDEST} or later, a download of about 60 MB.")
    with contextlib.suppress(EOFError, KeyboardInterrupt):
        if ask("Install it now? [y/N] ").strip().lower() in ("y", "yes") and install():
            return True
    print(f"To install it later, run {node.INSTALL}")
    return False
