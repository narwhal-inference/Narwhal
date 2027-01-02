"""Asynchronous `narwhal fleet` action runner and outcome parser for the terminal app."""

from __future__ import annotations

import json
import signal
import subprocess
import threading
from collections.abc import Callable, Mapping, Sequence
from typing import Any

CONFIRMED = ("--yes",)
FLEET_TARGET = "@fleet"
ROUTER_TARGETS = ("router", "standby-router")
ACTIONS: dict[str, tuple[str, ...]] = {
    "drain": CONFIRMED,
    "readmit": (),
    "restart": CONFIRMED,
    "join": (),
    "remove": CONFIRMED,
    "reset": (),
    "cordon": CONFIRMED,
    "restore": (),
    "autoscale": (),
}
Done = Callable[[str, str], None]


def build_argv(
    action: str,
    target: str,
    reach: Sequence[str],
    *,
    entry: str = "",
    allow_outage: bool = False,
) -> tuple[str, ...]:
    """CLI argument tuple for `narwhal fleet <action>` with `--format json`."""
    if action not in ACTIONS:
        raise ValueError(f"unsupported fleet action: {action}")
    if target.startswith("-") or entry.startswith("-"):
        raise ValueError("action targets cannot start with '-'")
    if action == "drain":
        selector: tuple[str, ...] = ("--wave",) if target in ("", FLEET_TARGET) else (target,)
        return ("fleet", "drain", *selector, *reach, *CONFIRMED, "--format", "json")
    if action == "restart":
        if target in ROUTER_TARGETS:
            outage = ("--allow-outage",) if allow_outage else ()
            return (
                "fleet",
                "restart",
                "--role",
                target,
                *outage,
                *reach,
                *CONFIRMED,
                "--format",
                "json",
            )
        return ("fleet", "restart", target, *reach, *CONFIRMED, "--format", "json")
    if action == "join":
        chosen = ("--entry", entry) if entry else (target,)
        return ("fleet", "join", *chosen, *reach, "--format", "json")
    if action == "reset":
        return ("fleet", "reset", *reach, "--format", "json")
    if action == "restore":
        chosen = ("--all",) if target in ("", FLEET_TARGET) else (target,)
        return ("fleet", "restore", *chosen, *reach, "--format", "json")
    if action == "autoscale":
        return ("fleet", "autoscale", "--once", *reach, "--format", "json")
    return ("fleet", action, target, *reach, *ACTIONS[action], "--format", "json")


def _summarize_data(action: str, data: Mapping[str, Any]) -> str:
    """Format a concise outcome line matching `narwhal fleet` CLI output."""
    lines: list[str] = []
    changes = data.get("changes")
    if isinstance(changes, list) and changes:
        for change in changes:
            if not isinstance(change, Mapping):
                continue
            where = f" at {change['router']}" if change.get("router") else ""
            verb = change.get("action", action)
            eng = change.get("engine", "")
            res = change.get("outcome", "")
            item = f"{verb} {eng}{where}: {res}".strip()
            if change.get("reason"):
                item += f" ({change['reason']})"
            if change.get("error"):
                item += f": {change['error']}"
            lines.append(item)
            if change.get("stop_hint"):
                lines.append(str(change["stop_hint"]))
            if change.get("warning"):
                lines.append(str(change["warning"]))
    steps = data.get("steps")
    if not lines and isinstance(steps, list) and steps:
        from ..fleet import restart, warm_standby

        formatter = (
            restart.format_step
            if (data.get("action") or action) == "restart"
            else warm_standby.format_step
        )
        for step in steps:
            if isinstance(step, Mapping):
                lines.extend(formatter(dict(step)))
    if not lines and (action == "autoscale" or data.get("once") is True or "desired_total" in data):
        from ..fleet.cli import format_autoscale_tick

        lines.append(format_autoscale_tick(data))
    lines.extend(
        f"{diff['engine']} still differs from the fleet file: {diff['difference']}"
        for diff in (data.get("differences") or ())
        if isinstance(diff, Mapping) and diff.get("engine") and diff.get("difference")
    )
    return ". ".join(part.rstrip(".") for part in lines if part)


def outcome(status: int, output: str, *, action: str = "") -> tuple[str, str]:
    """Extract `(summary, error)` from a `narwhal fleet --format json` subprocess exit."""
    document: Mapping[str, Any] = {}
    data: Mapping[str, Any] = {}
    try:
        parsed = json.loads(output)
        if isinstance(parsed, Mapping):
            document = parsed
            raw_data = parsed.get("data")
            if isinstance(raw_data, Mapping):
                data = raw_data
    except ValueError:
        pass
    summary = _summarize_data(action, data) if data else ""
    if status == 0:
        return summary, ""
    causes: list[Any] = [
        *(one.get("message") for one in (document.get("errors") or ()) if isinstance(one, Mapping)),
        data.get("error"),
        *(one.get("error") for one in (data.get("changes") or ()) if isinstance(one, Mapping)),
        *(one.get("error") for one in (data.get("steps") or ()) if isinstance(one, Mapping)),
    ]
    first = next((str(one) for one in causes if one), f"exit status {status}")
    if summary and first not in summary:
        return summary, f"{summary}. {first}"
    return summary, first


def failure(status: int, output: str) -> str:
    """Error reason extracted from a failed `narwhal fleet --format json` subprocess."""
    if status == 0:
        return ""
    try:
        parsed = json.loads(output)
        if not isinstance(parsed, Mapping):
            return f"exit status {status}"
        raw_data = parsed.get("data")
        data = raw_data if isinstance(raw_data, Mapping) else {}
        causes = [
            *(
                one.get("message")
                for one in (parsed.get("errors") or ())
                if isinstance(one, Mapping)
            ),
            data.get("error"),
            *(one.get("error") for one in (data.get("changes") or ()) if isinstance(one, Mapping)),
            *(one.get("error") for one in (data.get("steps") or ()) if isinstance(one, Mapping)),
        ]
    except ValueError:
        causes = []
    return next((str(one) for one in causes if one), f"exit status {status}")


class Runner:
    """Single-flight background subprocess runner for `narwhal fleet` actions."""

    def __init__(self, command: Callable[[tuple[str, ...]], list[str]]) -> None:
        self._command = command
        self._process: subprocess.Popen[str] | None = None
        self._thread: threading.Thread | None = None
        self.title = ""

    @property
    def busy(self) -> bool:
        """Whether an action subprocess is currently running."""
        return self._thread is not None and self._thread.is_alive()

    def start(
        self,
        action: str,
        target: str,
        reach: Sequence[str],
        done: Done | Callable[[str], None],
        *,
        entry: str = "",
        allow_outage: bool = False,
    ) -> None:
        """Start `narwhal fleet <action>` in a background session and invoke `done` on exit."""
        argv = build_argv(action, target, reach, entry=entry, allow_outage=allow_outage)
        label = entry or ("" if target == FLEET_TARGET else target)
        self.title = f"narwhal fleet {action}" + (f" {label}" if label else "")
        self._process = subprocess.Popen(
            self._command(argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
        self._thread = threading.Thread(
            target=self._wait,
            args=(self._process, action, done),
            daemon=True,
        )
        self._thread.start()

    @staticmethod
    def _wait(
        process: subprocess.Popen[str],
        action: str,
        done: Done | Callable[[str], None],
    ) -> None:
        output, _ = process.communicate()
        summary, err = outcome(process.returncode, output, action=action)
        try:
            done(summary, err)  # type: ignore[call-arg]
        except TypeError:
            done(failure(process.returncode, output))  # type: ignore[call-arg]

    def finish(self) -> None:
        """Wait for any running fleet action to complete, forwarding `Ctrl+C` if pressed."""
        if not self.busy or self._thread is None or self._process is None:
            return
        print(f"Waiting for {self.title} to finish. Press Ctrl+C to stop it.", flush=True)
        try:
            self._thread.join()
        except KeyboardInterrupt:
            self._process.send_signal(signal.SIGINT)
            self._thread.join()
