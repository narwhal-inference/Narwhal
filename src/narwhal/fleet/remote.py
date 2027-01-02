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
import sys
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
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


def parse_remote_local(path: Path | str | None) -> tuple[str, str] | None:
    """Split `path` into `(host, run)` when it names a remote `HOST:DIR` fleet."""
    if path is None:
        return None
    candidate = Path(path) if isinstance(path, str) else path
    if candidate.exists():
        return None
    matched = re.fullmatch(r"([^\s:/]+):(.+)", str(path))
    if not matched or matched[2].startswith("//"):
        return None
    if not DESTINATION.fullmatch(matched[1]):
        return None
    return matched[1], matched[2]


def extract_remote_error(
    code: int,
    doc: Mapping[str, Any],
    stderr: str,
) -> tuple[int, str, str, str]:
    """Return `(exit_code, status, error_code, message)` from a remote JSON command result."""
    raw_exit = doc.get("exit_code", code)
    is_int = isinstance(raw_exit, int) and not isinstance(raw_exit, bool)
    exit_code = int(raw_exit) if is_int else code
    status = str(doc.get("status") or ("success" if exit_code == 0 else "error"))
    errors = [row for row in (doc.get("errors") or []) if isinstance(row, Mapping)]
    error_code = str(errors[0].get("code") or status) if errors else status
    message = str(errors[0].get("message") or stderr or status) if errors else (stderr or status)
    return exit_code, status, error_code, message


def _quoted(path: str) -> str:
    """Quote `path` for POSIX shell while preserving leading `~` expansion."""
    if path == "~" or path.startswith("~/"):
        return '"$HOME"' + shlex.quote(path[1:])
    return shlex.quote(path)


def _script(run: str, mark: str) -> str:
    """Build a POSIX shell script that prints delimited contents of `FILES` in `run`."""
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
    """Return the last non-empty stripped line from `text`, or `""`."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else ""


class RemoteRun:
    """SSH reader and Unix-socket forwarder for a local fleet run directory on `host`."""

    def __init__(
        self,
        host: str,
        run: str,
        *,
        ssh: Sequence[str] | None = None,
        socket_path: Path | None = None,
    ) -> None:
        if not DESTINATION.fullmatch(host):
            raise ValueError(f"{host!r} is not an SSH destination")
        self.host, self.run = host, run
        self._ssh = SSH if ssh is None else tuple(ssh)
        self._fixed_socket = socket_path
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
        """Read `instance.json`, `lifecycle.json`, `template.json`, and `router-token` over SSH."""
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
        """Start an `ssh -L` Unix-socket forward to the remote router and wait until ready."""
        try:
            origin = urlsplit(self.address)
            hostname, port = origin.hostname, origin.port
        except ValueError:
            hostname, port = None, None
        if not hostname or port is None:
            raise RemoteFleetError(f"the fleet files of {self.run} on {self.host} are damaged")
        target = f"[{hostname}]" if ":" in hostname else hostname
        if self._fixed_socket is not None:
            folder: Path | None = None
            path = self._fixed_socket
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.unlink(missing_ok=True)
        else:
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
                if folder is not None:
                    shutil.rmtree(folder, ignore_errors=True)
                else:
                    path.unlink(missing_ok=True)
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
            if folder is not None:
                shutil.rmtree(folder, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)
            stderr_file.seek(0)
            error = stderr_file.read().decode(errors="replace")
            cause = _last_line(error) or "SSH socket forward did not open"
            raise RemoteFleetError(f"cannot reach {self.host} over SSH: {cause}")

    def _close(self) -> None:
        """Kill any running SSH forward process and remove its socket file or directory."""
        if self._process is not None:
            self._process.kill()
            self._process.communicate()
            self._process = None
        if self._folder is not None:
            shutil.rmtree(self._folder, ignore_errors=True)
            self._folder = None
        elif self._fixed_socket is not None:
            self._fixed_socket.unlink(missing_ok=True)

    def socket(self) -> Path:
        """Open or reuse the SSH forward and return its local Unix socket path."""
        with self._lock:
            target = self._fixed_socket or (
                self._folder / "router.sock" if self._folder is not None else None
            )
            if self._process is not None and self._process.poll() is None and target is not None:
                return target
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
            if self._fixed_socket is not None:
                return self._fixed_socket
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


def _remote_cli_script(run: str, argv_tail: Sequence[str]) -> str:
    """Build a POSIX shell script that runs `narwhal --format json` for `run` on a remote host."""
    quoted_run = _quoted(run)
    quoted_args = " ".join(shlex.quote(arg) for arg in argv_tail)
    fallback_py = shlex.quote(sys.executable)
    return (
        f"RUN_DIR={quoted_run}\n"
        'PY_BIN=""\n'
        'if [ -f "$RUN_DIR/instance.json" ] && command -v python3 >/dev/null 2>&1; then\n'
        "  PY_BIN=$(python3 -c 'import json, os, sys\n"
        "try:\n"
        '    p = json.load(open(sys.argv[1], encoding="utf-8")).get("python_executable", "")\n'
        '    print(p if p and os.access(p, os.X_OK) else "")\n'
        "except Exception:\n"
        '    pass\' "$RUN_DIR/instance.json")\n'
        "fi\n"
        'if [ -n "$PY_BIN" ]; then\n'
        f'  exec "$PY_BIN" -m narwhal.command --format json {quoted_args} --run "$RUN_DIR"\n'
        "fi\n"
        "if command -v narwhal >/dev/null 2>&1; then\n"
        f'  exec narwhal --format json {quoted_args} --run "$RUN_DIR"\n'
        "fi\n"
        'if [ -x "$HOME/.local/bin/narwhal" ]; then\n'
        f'  exec "$HOME/.local/bin/narwhal" --format json {quoted_args} --run "$RUN_DIR"\n'
        "fi\n"
        f"if [ -x {fallback_py} ]; then\n"
        f'  exec {fallback_py} -m narwhal.command --format json {quoted_args} --run "$RUN_DIR"\n'
        "fi\n"
        "echo 'narwhal is not installed on the remote host' >&2\n"
        "exit 127\n"
    )


def run_remote_narwhal(
    host: str,
    run: str,
    argv_tail: Sequence[str],
    *,
    ssh: Sequence[str] | None = None,
    timeout_s: float = 600.0,
) -> tuple[int, dict[str, Any] | None, str]:
    """Execute `narwhal --format json` for `run` on `host` over non-interactive SSH."""
    if not DESTINATION.fullmatch(host):
        raise ValueError(f"{host!r} is not an SSH destination")
    ssh_cmd = SSH if ssh is None else tuple(ssh)
    try:
        done = subprocess.run(
            [*ssh_cmd, *OPTIONS, "-T", "--", host, "sh -s"],
            input=_remote_cli_script(run, argv_tail),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise RemoteFleetError(f"{host} did not finish within {timeout_s:.0f} s") from None
    stdout = done.stdout.strip()
    parsed: dict[str, Any] | None = None
    if stdout:
        for line in reversed(stdout.splitlines()):
            candidate = line.strip()
            if candidate.startswith("{") and candidate.endswith("}"):
                with contextlib.suppress(ValueError):
                    obj = json.loads(candidate)
                    if isinstance(obj, dict) and obj.get("schema") == "narwhal.command-result":
                        parsed = obj
                        break
    if parsed is None and done.returncode == 255:
        cause = _last_line(done.stderr) or "ssh exited 255"
        raise RemoteFleetError(f"cannot reach {host} over SSH: {cause}")
    if parsed is None and done.returncode == 127:
        cause = _last_line(done.stderr) or f"narwhal is not installed on {host}"
        raise RemoteFleetError(f"cannot run narwhal on {host}: {cause}")
    return done.returncode, parsed, done.stderr.strip()
