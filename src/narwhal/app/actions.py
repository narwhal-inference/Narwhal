from __future__ import annotations

import json
import signal
import subprocess
import threading
from collections.abc import Callable, Sequence
from typing import Any

CONFIRMED = ("--yes",)
ACTIONS: dict[str, tuple[str, ...]] = {
    "drain": CONFIRMED,
    "readmit": (),
    "restart": CONFIRMED,
    "cordon": CONFIRMED,
    "restore": (),
}
Done = Callable[[str], None]


def failure(status: int, output: str) -> str:
    if status == 0:
        return ""
    try:
        document: dict[str, Any] = json.loads(output)
        data = document.get("data") or {}
        causes = [
            *(one.get("message") for one in document.get("errors") or ()),
            data.get("error"),
            *(one.get("error") for one in data.get("changes") or ()),
        ]
    except (ValueError, AttributeError, TypeError):
        causes = []
    return next((str(one) for one in causes if one), f"exit status {status}")


class Runner:
    def __init__(self, command: Callable[[tuple[str, ...]], list[str]]) -> None:
        self._command = command
        self._process: subprocess.Popen[str] | None = None
        self._thread: threading.Thread | None = None
        self.title = ""

    @property
    def busy(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, action: str, engine: str, reach: Sequence[str], done: Done) -> None:
        argv = ("fleet", action, engine, *reach, *ACTIONS[action], "--format", "json")
        self.title = f"narwhal fleet {action} {engine}"
        self._process = subprocess.Popen(
            self._command(argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
        self._thread = threading.Thread(target=self._wait, args=(self._process, done), daemon=True)
        self._thread.start()

    @staticmethod
    def _wait(process: subprocess.Popen[str], done: Done) -> None:
        output, _ = process.communicate()
        done(failure(process.returncode, output))

    def finish(self) -> None:
        if not self.busy or self._thread is None or self._process is None:
            return
        print(f"Waiting for {self.title} to finish. Press Ctrl+C to stop it.", flush=True)
        try:
            self._thread.join()
        except KeyboardInterrupt:
            self._process.send_signal(signal.SIGINT)
            self._thread.join()
