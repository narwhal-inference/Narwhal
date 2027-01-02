"""SSH tunnel and run-directory reader for a local fleet on another machine."""

from __future__ import annotations

import contextlib
import json
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

CONNECT_S = 10
READ_S = 20.0
RETRY_S = 5.0
SSH: tuple[str, ...] = ("ssh",)
OPTIONS = (
    "-o",
    "BatchMode=yes",
    "-o",
    f"ConnectTimeout={CONNECT_S}",
    "-o",
    "ServerAliveInterval=5",
    "-o",
    "ServerAliveCountMax=3",
)
DESTINATION = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.@%+-]*")
FILES = ("instance.json", "lifecycle.json", "template.json", "router-token")


class RemoteFleetError(OSError):
    """Error raised when a remote local fleet cannot be read or forwarded over SSH."""

    pass


def _quoted(path: str) -> str:
    if path == "~" or path.startswith("~/"):
        return '"$HOME"' + shlex.quote(path[1:])
    return shlex.quote(path)


def _script(run: str, mark: str) -> str:
    shown = " ".join(FILES)
    return (
        f"cd -- {_quoted(run)} || exit 3\n"
        f"for f in {shown}; do\n"
        f"  printf '%s\\n' \"{mark} $f\"\n"
        '  [ -f "$f" ] && cat -- "$f"\n'
        "  printf '\\n'\n"
        "done\n"
    )


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else ""


class RemoteRun:
    """SSH reader and Unix-socket forwarder for a local fleet run directory on `host`."""

    def __init__(self, host: str, run: str, *, ssh: Sequence[str] | None = None) -> None:
        if not DESTINATION.fullmatch(host):
            raise ValueError(f"{host!r} is not an SSH destination")
        self.host, self.run = host, run
        self._ssh = SSH if ssh is None else tuple(ssh)
        self._lock = threading.Lock()
        self._folder: Path | None = None
        self._process: subprocess.Popen[bytes] | None = None
        self._tried = 0.0
        self._failure = ""
        self.documents: dict[str, Any] = {}
        self.token = ""

    @property
    def address(self) -> str:
        """Router HTTP base URL recorded in `instance.json`."""
        return str((self.documents.get("instance.json") or {}).get("router_url") or "")

    def _read(self) -> None:
        mark = f"narwhal-{secrets.token_hex(16)}"
        try:
            done = subprocess.run(
                [*self._ssh, *OPTIONS, "-T", "--", self.host, "sh -s"],
                input=_script(self.run, mark),
                capture_output=True,
                text=True,
                timeout=READ_S,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise RemoteFleetError(f"{self.host} did not answer within {READ_S:.0f} s") from None
        if done.returncode == 3:
            raise RemoteFleetError(f"{self.host} has no directory {self.run}")
        if done.returncode:
            cause = _last_line(done.stderr) or f"ssh exited {done.returncode}"
            raise RemoteFleetError(f"cannot reach {self.host} over SSH: {cause}")
        found = {}
        for part in done.stdout.split(f"{mark} ")[1:]:
            name, _, text = part.partition("\n")
            found[name] = text.strip()
        if not found.get("instance.json"):
            raise RemoteFleetError(f"{self.run} on {self.host} does not contain a local fleet")
        self.token = found.pop("router-token", "")
        try:
            self.documents = {name: json.loads(text) for name, text in found.items() if text}
            origin = urlsplit(self.address)
            hostname, port = origin.hostname, origin.port
        except ValueError:
            hostname, port = None, None
        if not hostname or port is None:
            raise RemoteFleetError(f"the fleet files of {self.run} on {self.host} are damaged")

    def _forward(self) -> None:
        try:
            origin = urlsplit(self.address)
            hostname, port = origin.hostname, origin.port
        except ValueError:
            hostname, port = None, None
        if not hostname or port is None:
            raise RemoteFleetError(f"the fleet files of {self.run} on {self.host} are damaged")
        target = f"[{hostname}]" if ":" in hostname else hostname
        folder = Path(tempfile.mkdtemp(prefix="narwhal-"))
        path = folder / "router.sock"
        with tempfile.TemporaryFile() as stderr_file:
            try:
                process = subprocess.Popen(
                    [
                        *[*self._ssh, *OPTIONS, "-T"],
                        *["-o", "ExitOnForwardFailure=yes", "-o", "StreamLocalBindMask=0177"],
                        *["-L", f"{path}:{target}:{port}", "--", self.host],
                        "exec cat >/dev/null",
                    ],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=stderr_file,
                    start_new_session=True,
                )
            except OSError:
                shutil.rmtree(folder, ignore_errors=True)
                raise
            deadline = time.monotonic() + CONNECT_S + 2
            while time.monotonic() < deadline and process.poll() is None:
                with (
                    contextlib.suppress(OSError),
                    socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe,
                ):
                    probe.connect(str(path))
                    self._folder, self._process = folder, process
                    return
                time.sleep(0.05)
            process.kill()
            process.communicate()
            shutil.rmtree(folder, ignore_errors=True)
            stderr_file.seek(0)
            error = stderr_file.read().decode(errors="replace")
            cause = _last_line(error) or "SSH socket forward did not open"
            raise RemoteFleetError(f"cannot reach {self.host} over SSH: {cause}")

    def _close(self) -> None:
        if self._process is not None:
            self._process.kill()
            self._process.communicate()
            self._process = None
        if self._folder is not None:
            shutil.rmtree(self._folder, ignore_errors=True)
            self._folder = None

    def socket(self) -> Path:
        """Open or reuse the SSH forward and return its local Unix socket path."""
        with self._lock:
            if self._process is not None and self._process.poll() is None and self._folder:
                return self._folder / "router.sock"
            self._close()
            if self._failure and time.monotonic() - self._tried < RETRY_S:
                raise RemoteFleetError(self._failure)
            try:
                self._read()
                self._forward()
            except OSError as error:
                self._tried, self._failure = time.monotonic(), str(error)
                raise
            self._failure = ""
            assert self._folder is not None
            return self._folder / "router.sock"

    def refresh(self) -> None:
        """Close the active forward and clear cached connection failures."""
        with self._lock:
            self._close()
            self._failure = ""

    def close(self) -> None:
        """Stop the SSH forward process and delete its temporary socket directory."""
        with self._lock:
            self._close()
