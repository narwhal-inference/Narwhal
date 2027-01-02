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
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, TextIO

from .. import __version__
from ..fleet import names
from ..redaction import Redactor
from ..terminal import settings as user_settings
from ..terminal.console import active_theme, color_mode, theme_explicit, theme_mode
from ..terminal.help_formatter import _SENTENCE_SPLIT
from . import areas, look, node
from .actions import ACTIONS, FLEET_TARGET, ROUTER_TARGETS, Runner
from .chat import ChatManager
from .deploy import DeployManager, app_defaults
from .fleets import Board, Source
from .measure import JobManager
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
    """Build the Python subprocess command line for `narwhal` with active theme flags."""
    chosen = (("--theme", theme_mode()), ("--color", color_mode()))
    look_flags = [part for flag, mode in chosen if mode != "auto" for part in (flag, mode)]
    return [sys.executable, "-P", "-m", "narwhal.command", *look_flags, *argv]


@contextlib.contextmanager
def _signals() -> Iterator[None]:
    """Translate `SIGTERM` and `SIGHUP` into `SystemExit` so `finally` blocks restore TTY mode."""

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

    def __init__(
        self,
        binary: Path,
        board: Board,
        *,
        tools: Toolbox | None = None,
        initial_place: Mapping[str, Any] | None = None,
        cli_fleet: str | None = None,
        endpoint_override: Mapping[str, Any] | None = None,
    ) -> None:
        self._binary, self._board = binary, board
        self._lock = threading.Lock()
        self._views: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._asked: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._out: TextIO | None = None
        self._ready = False
        self._started = threading.Event()
        self._runner = Runner(_command)
        self._tools = tools if tools is not None else Toolbox()
        self._deploy = DeployManager(_command)
        self._chat = ChatManager(board, endpoint_override=endpoint_override)
        self._jobs = JobManager(_command)
        self._initial_place = dict(initial_place) if initial_place is not None else None
        self._cli_fleet = cli_fleet

    def _effective_settings(self) -> dict[str, Any]:
        """Compute saved and effective app settings with CLI and environment overrides."""
        return user_settings.effective(
            cli_theme=theme_mode(),
            cli_theme_explicit=theme_explicit(),
            cli_fleet=self._cli_fleet,
        )

    def _resolved_look(self, eff_theme: str) -> dict[str, Any]:
        """Build the Ink theme token dictionary for the effective theme mode."""
        mode = eff_theme if eff_theme in ("dark", "light") else None
        return look.describe(theme=active_theme(mode))  # type: ignore[arg-type]

    def _send_areas(self) -> None:
        """Send the command-area catalog message once the UI reports ready."""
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
        """Write one JSON protocol message line to the Ink UI pipe."""
        with self._lock, contextlib.suppress(OSError, ValueError):
            if self._out is not None:
                self._out.write(json.dumps(message, separators=(",", ":")) + "\n")
                self._out.flush()

    def _listen(self, stream: TextIO) -> None:
        """Read JSON request lines from the Ink UI pipe into the request queue."""
        with stream:
            for line in stream:
                with contextlib.suppress(ValueError):
                    message = json.loads(line)
                    if isinstance(message, dict):
                        self._asked.put(message)
        self._asked.put(None)

    def _hello(self) -> dict[str, Any]:
        """Build the initial `hello` handshake payload with theme, settings, and defaults."""
        redactor = Redactor()
        eff = self._effective_settings()
        eff_window = float(eff["effective"].get("window_s") or 30.0)
        self._board.set_window(eff_window)
        payload: dict[str, Any] = {
            "type": "hello",
            "protocol": PROTOCOL,
            "version": __version__,
            "look": self._resolved_look(str(eff["effective"].get("theme") or "auto")),
            "settings": redactor.value(eff),
            "defaults": redactor.value(app_defaults()),
        }
        if self._initial_place is not None:
            payload["initial"] = redactor.value(self._initial_place)
        return payload

    @staticmethod
    def _call_process(argv: list[str], *, env: Mapping[str, str] | None = None) -> int:
        """Run a foreground child process while trapping `SIGINT` for clean return."""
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
        """Invoke a `narwhal` subcommand in a foreground child process."""
        return cls._call_process(_command(argv))

    def _commands(self, name: str, fleet: object) -> tuple[areas.Argv, ...]:
        """Resolve the CLI argv sequence for a named foreground action."""
        if name != "ask":
            return areas.RUNS.get(name, ())
        tracker = self._board.tracker(str(fleet))
        if tracker is None or not tracker.source.reach:
            return ()
        return (("fleet", "ask", *tracker.source.reach),)

    def _run(self, name: str, fleet: object = None) -> None:
        """Execute a foreground CLI command while the Ink UI suspends the alternate screen."""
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
        """Dispatch one incoming JSON message from the Ink UI."""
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
        elif kind == "deploy":
            raw_params = message.get("params")
            params = raw_params if isinstance(raw_params, Mapping) else {}
            self._deploy_op(str(message.get("op") or ""), params)
        elif kind == "deploy_run":
            raw_params = message.get("params")
            params = raw_params if isinstance(raw_params, Mapping) else {}
            self._deploy_run(params)
        elif kind == "ask_send":
            raw_msgs = message.get("messages")
            msgs = raw_msgs if isinstance(raw_msgs, list) else []
            self._chat.start_turn(
                turn_id=str(message.get("turn_id") or "t1"),
                fleet_key=str(message.get("fleet") or ""),
                messages=msgs,
                max_tokens=int(message.get("max_tokens") or 256),
                send=self._send,
            )
        elif kind == "ask_cancel":
            self._chat.cancel_turn(str(message.get("turn_id") or ""))
        elif kind == "demo_start":
            self._chat.start_demo(
                fleet_key=str(message.get("fleet") or ""),
                phase_seconds=float(message.get("phase_seconds") or 30.0),
                concurrency=int(message.get("concurrency") or 8),
                send=self._send,
            )
        elif kind == "demo_stop":
            self._chat.stop_demo()
        elif kind == "journal_query":
            self._journal_query(message)
        elif kind == "job_start":
            raw_params = message.get("params")
            params = raw_params if isinstance(raw_params, Mapping) else {}
            self._job_start(str(message.get("form") or ""), params, str(message.get("fleet") or ""))
        elif kind == "job_cancel":
            self._jobs.cancel(str(message.get("id") or ""))
            self._send({"type": "job_state", "jobs": self._jobs.snapshot()})
        elif kind == "settings_save":
            raw_params = message.get("params")
            params = raw_params if isinstance(raw_params, Mapping) else {}
            self._settings_save(params)

    def _deploy_op(self, op: str, params: Mapping[str, Any]) -> None:
        """Run a background `DeployManager` operation and send its result to the UI."""
        secrets = self._secrets_for(str(params.get("fleet") or ""))

        def job() -> None:
            result = self._deploy.execute(op, params, secrets=secrets)
            if op in ("down", "fleets_add", "fleets_forget", "endpoint_up", "endpoint_down"):
                self._board.refresh()
                self._send(self._board.snapshot())
            self._send(result)

        threading.Thread(target=job, name="app-deploy-op", daemon=True).start()

    def _deploy_run(self, params: Mapping[str, Any]) -> None:
        """Start an asynchronous staged `deploy run` job and stream progress updates."""
        secrets = self._secrets_for(str(params.get("fleet") or params.get("run") or ""))

        def on_done(progress_msg: dict[str, Any]) -> None:
            self._board.refresh()
            self._send(self._board.snapshot())
            self._send(progress_msg)

        self._deploy.start_run(params, secrets=secrets, on_progress=self._send, on_done=on_done)

    def _journal_query(self, message: dict[str, Any]) -> None:
        """Query local, rotated, or remote request journal records on a worker thread."""
        fleet_key = str(message.get("fleet") or "")
        filter_mode = str(message.get("filter") or "recent")
        raw_slow = message.get("slow_ms")
        slow_ms = (
            float(raw_slow)
            if isinstance(raw_slow, int | float) and not isinstance(raw_slow, bool)
            else None
        )
        journal_override = str(message.get("journal") or "")

        def job() -> None:
            try:
                res = self._chat.query_journal(
                    fleet_key=fleet_key,
                    filter_mode=filter_mode,
                    slow_ms=slow_ms,
                    journal_override=journal_override,
                )
            except Exception as exc:
                res = {
                    "type": "journal_result",
                    "fleet": fleet_key,
                    "mode": "empty",
                    "filter": filter_mode,
                    "slow_ms": slow_ms or 1000.0,
                    "notice": Redactor().text(str(exc) or type(exc).__name__),
                    "files": [],
                    "summary": None,
                    "requests": [],
                    "router_figures": None,
                }
            self._send(res)

        threading.Thread(target=job, name="app-journal", daemon=True).start()

    def _job_start(self, form_id: str, params: Mapping[str, Any], fleet: str) -> None:
        """Start a background measurement or diagnostic job and push `job_state` updates."""
        secrets = self._secrets_for(fleet)
        try:
            self._jobs.start(
                form_id,
                params,
                secrets=secrets,
                on_update=lambda jobs, latest: self._send(
                    {"type": "job_state", "jobs": jobs, "latest": latest}
                ),
            )
        except Exception as exc:
            err = Redactor(secrets).text(str(exc) or type(exc).__name__)
            self._send(
                {
                    "type": "job_state",
                    "jobs": self._jobs.snapshot(),
                    "error": err,
                }
            )

    def _settings_save(self, params: Mapping[str, Any]) -> None:
        """Validate, persist, and broadcast updated user settings."""
        redactor = Redactor()
        current = user_settings.load()
        try:
            checked = user_settings.validate(
                theme=params.get("theme", current.theme),
                density=params.get("density", current.density),
                window_s=params.get("window_s", current.window_s),
                default_fleet=params.get("default_fleet", current.default_fleet),
            )
            user_settings.save(checked)
        except (OSError, ValueError) as exc:
            self._send(
                {
                    "type": "settings",
                    "settings": redactor.value(self._effective_settings()),
                    "look": self._resolved_look(
                        str(self._effective_settings()["effective"].get("theme") or "auto")
                    ),
                    "error": redactor.text(str(exc)),
                }
            )
            return
        eff = self._effective_settings()
        self._board.set_window(float(eff["effective"].get("window_s") or 30.0))
        self._send(
            {
                "type": "settings",
                "settings": redactor.value(eff),
                "look": self._resolved_look(str(eff["effective"].get("theme") or "auto")),
                "error": "",
            }
        )
        self._send(self._board.snapshot())

    def _valid_target(self, tracker: Any, action: str, target: str, entry: str) -> bool:
        """Whether `target` and `entry` are valid for fleet `action`."""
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
        """Validate and launch an asynchronous fleet or engine lifecycle action."""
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
            secrets = Redactor(tracker.tokens)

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
        """Return known router control tokens for `fleet` so output can be redacted."""
        if fleet and fleet != "@endpoint":
            tracker = self._board.tracker(fleet)
            return tracker.tokens if tracker is not None else ()
        snap = self._board.snapshot()
        collected: list[str] = []
        for item in snap.get("fleets") or ():
            tr = self._board.tracker(str(item.get("location") or ""))
            if tr is not None:
                collected.extend(tr.tokens)
        return tuple(dict.fromkeys(collected))

    def _tool(self, tool: str, params: Mapping[str, Any], fleet: str) -> None:
        """Run a `Toolbox` operation on a background thread and send `tool_result`."""
        secrets = self._secrets_for(fleet)

        def job() -> None:
            result = self._tools.execute(tool, params, secrets=secrets)
            self._send(result)

        threading.Thread(target=job, name="app-tool", daemon=True).start()

    def _shell(self, params: Mapping[str, Any], fleet: str) -> None:
        """Run an interactive SSH host shell while the UI suspends the alternate screen."""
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
        interrupted = status == INTERRUPTED and not error
        summary = (
            f"You stopped narwhal {label}"
            if interrupted
            else (f"Closed host shell ({label})" if status == 0 and not error else "")
        )
        shell_err = (
            ""
            if interrupted
            else (error or (f"{label} exited with status {status}" if status else ""))
        )
        ok = (status == 0 or interrupted) and not shell_err
        self._send(
            {
                "type": "tool_result",
                "tool": "shell",
                "ok": ok,
                "summary": summary,
                "error": shell_err,
                "rows": [
                    [
                        (
                            summary or shell_err,
                            "ok"
                            if status == 0 and not shell_err
                            else ("info" if interrupted else "bad"),
                        )
                    ]
                ],
                "data": {"status": status, "label": label},
                "tunnels": self._tools.list_tunnels(),
            }
        )
        self._send(
            {"type": "ran", "name": label, "status": status if (interrupted or shell_err) else 0}
        )
        self._send(self._board.snapshot())

    def _save(self, name: str, location: str) -> None:
        """Register a named fleet in `fleets.json` and refresh the board."""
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
        """Coalesce and serve queued inspector tab requests on a background thread."""
        while (message := self._views.get()) is not None:
            while not self._views.empty():
                if (message := self._views.get()) is None:
                    return
            asked = {key: str(message.get(key) or "") for key in ("fleet", "engine", "name")}
            tracker = self._board.tracker(asked["fleet"])
            rows = tracker.view(asked["name"], asked["engine"]) if tracker is not None else []
            self._send({"type": "view", **asked, "rows": rows})

    def _serve(self) -> None:
        """Process UI requests and push periodic fleet board snapshots until exit."""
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
                self._chat.close_all()
                self._deploy.close_all()
                self._jobs.close_all()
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
    find: Callable[[], Path | None] | None = None,
    start: Callable[[Path], int | None] | None = None,
    initial_place: Mapping[str, Any] | None = None,
    extra_sources: Sequence[Source] = (),
    cli_fleet: str | None = None,
    endpoint_override: Mapping[str, Any] | None = None,
) -> int | None:
    """Launch the terminal app when usable and Node is available, or return None."""
    if not usable():
        return None
    binary = (find or node.find)()
    if binary is None:
        return None
    eff = user_settings.effective(
        cli_theme=theme_mode(),
        cli_theme_explicit=theme_explicit(),
        cli_fleet=cli_fleet,
    )
    win_s = float(eff["effective"].get("window_s") or 30.0)
    launcher = start or (
        lambda path: Host(
            path,
            Board(window_s=win_s, extra_sources=extra_sources),
            initial_place=initial_place,
            cli_fleet=cli_fleet,
            endpoint_override=endpoint_override,
        ).run()
    )
    return launcher(binary)


def missing_app_error(command_name: str, *, fallback: str) -> int:
    """Print an actionable missing-Node or non-capable-TERM error to `stderr` and return `2`."""
    if os.environ.get("TERM", "dumb") == "dumb":
        reason = "TERM=dumb does not support the interactive terminal app"
    elif not UI.is_file():
        reason = "the terminal app bundle is missing"
    else:
        reason = f"interactive terminal screens require Node.js {node.OLDEST} or later"
    print(
        f"narwhal: {command_name}: {reason}; install the app runtime with "
        f"{node.INSTALL} or run non-interactively with {fallback}",
        file=sys.stderr,
    )
    return 2


def launch_screen(
    place: Mapping[str, Any],
    *,
    command_name: str,
    fallback: str,
    extra_sources: Sequence[Source] = (),
    cli_fleet: str | None = None,
    endpoint_override: Mapping[str, Any] | None = None,
) -> int:
    """Open the app directly on `place`, or print an actionable error and exit `2`."""
    status = open_app(
        initial_place=place,
        extra_sources=extra_sources,
        cli_fleet=cli_fleet,
        endpoint_override=endpoint_override,
    )
    if status is None:
        return missing_app_error(command_name, fallback=fallback)
    return status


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
