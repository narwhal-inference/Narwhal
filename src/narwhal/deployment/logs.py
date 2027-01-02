"""Redacted, multiplexed log streaming for deploy stages and fleet roles."""

from __future__ import annotations

import contextlib
import json
import os
import queue
import re
import shlex
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from rich.text import Text

from ..redaction import Redactor, credential_field, credential_name
from ..terminal.console import render_console

DEFAULT_TAIL = 50
FOLLOW_POLL_S = 0.2
_TS_PREFIX = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))\s+(.*)$"
)
ROLE_COLORS = {
    "router": "green",
    "standby-router": "green",
    "prefill": "cyan",
    "decode": "magenta",
    "haproxy": "yellow",
    "witness": "yellow",
}


@dataclass(frozen=True)
class LogLine:
    """One redacted log line from a file, SSH container, or Kubernetes pod."""

    source: str
    role: str
    timestamp: str | None
    text: str

    def as_dict(self) -> dict[str, Any]:
        """Serialize this log line to a JSON-compatible dictionary."""
        return {
            "source": self.source,
            "role": self.role,
            "timestamp": self.timestamp,
            "text": self.text,
        }


def local_secrets(run_dir: Path) -> list[str]:
    """Read router tokens from `router-token` files near `run_dir` for redaction."""
    candidates: list[Path] = [run_dir / "router-token", run_dir.parent / "router-token"]
    lifecycle = run_dir / "lifecycle.json"
    if lifecycle.is_file():
        with contextlib.suppress(OSError, ValueError):
            inner = json.loads(lifecycle.read_text(encoding="utf-8")).get("run")
            if isinstance(inner, str) and inner:
                candidates.append(Path(inner) / "router-token")
    found: list[str] = []
    seen: set[Path] = set()
    for token_path in candidates:
        resolved = token_path.resolve()
        if resolved in seen or not token_path.is_file():
            continue
        seen.add(resolved)
        with contextlib.suppress(OSError):
            token = token_path.read_text(encoding="utf-8").strip()
            if token:
                found.append(token)
    return found


def build_redactor(
    env: Mapping[str, str] | None = None,
    extra_secrets: Iterable[str] = (),
) -> Redactor:
    """Build a `Redactor` seeded with credential values from `env` and `extra_secrets`."""
    secrets = list(extra_secrets)
    if env:
        for key, value in env.items():
            if value and (credential_name(key) or credential_field(key)):
                secrets.append(value)
    return Redactor(secrets)


def split_timestamp(line: str) -> tuple[str | None, str]:
    """Split any leading ISO-8601 timestamp from `line` into `(timestamp, body)`."""
    match = _TS_PREFIX.match(line)
    if match:
        return match.group(1), match.group(2)
    return None, line


def role_style(role: str) -> str:
    """Select the Rich color name for a fleet or deployment role."""
    if role in ROLE_COLORS:
        return ROLE_COLORS[role]
    if role.startswith("router"):
        return "green"
    if role.startswith("engine"):
        return "cyan"
    if role.startswith(("gate", "stage")):
        return "blue"
    return "yellow"


def format_line(line: LogLine, *, no_color: bool = False) -> Text:
    """Format `line` as Rich `Text` with optional role coloring."""
    prefix = f"[{line.source}]"
    ts = f"{line.timestamp} " if line.timestamp else ""
    if no_color:
        return Text(f"{ts}{prefix} {line.text}")
    return Text.assemble(
        (ts, "dim"),
        (prefix, f"bold {role_style(line.role)}"),
        " ",
        line.text,
    )


def emit_line(line: LogLine, console: Any | None, *, file: TextIO | None = None) -> None:
    """Write one formatted log line to a Rich console or plain stream."""
    if console is not None:
        console.print(format_line(line, no_color=bool(console.no_color)))
        return
    text = format_line(line, no_color=True).plain + "\n"
    if file is not None:
        file.write(text)
        file.flush()
    else:
        print(text, end="", flush=True)


def _redact_line(source: str, role: str, raw: str, redactor: Redactor) -> LogLine:
    timestamp, body = split_timestamp(raw.rstrip("\r\n"))
    return LogLine(source=source, role=role, timestamp=timestamp, text=redactor.text(body))


def _tail_file_lines(path: Path, tail: int) -> list[str]:
    try:
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return content[-tail:]


def _infer_local_role(path: Path) -> str:
    stem = path.stem.lower()
    if "standby" in stem:
        return "standby-router"
    if "router" in stem:
        return "router"
    if "haproxy" in stem or "balancer" in stem:
        return "haproxy"
    if "witness" in stem:
        return "witness"
    if stem.startswith("engine"):
        return stem
    return stem or "stage"


def discover_local_logs(
    run_dir: Path,
    *,
    stage: str | None = None,
    role: str | None = None,
    targets: Sequence[str] = (),
) -> list[tuple[str, str, Path]]:
    """Find matching `(source, role, path)` log files under `run_dir`."""
    resolved_dir = run_dir
    lifecycle = run_dir / "lifecycle.json"
    if lifecycle.is_file():
        with contextlib.suppress(OSError, ValueError):
            inner = json.loads(lifecycle.read_text(encoding="utf-8")).get("run")
            if isinstance(inner, str) and Path(inner).is_dir():
                resolved_dir = Path(inner)
    candidates: list[Path] = []
    for base in dict.fromkeys((resolved_dir, run_dir)):
        if base.is_dir():
            candidates.extend(sorted(base.rglob("*.log")))
    seen: set[Path] = set()
    found: list[tuple[str, str, Path]] = []
    wanted = {t.lower() for t in targets}
    for path in candidates:
        real = path.resolve()
        if real in seen:
            continue
        seen.add(real)
        rel = str(path)
        if stage is not None and stage.lower() not in rel.lower():
            continue
        inferred = _infer_local_role(path)
        if role is not None and role.lower() not in path.stem.lower() and role.lower() != inferred:
            continue
        if wanted and "all" not in wanted and not _matches_target(inferred, path.stem, wanted):
            continue
        found.append((path.stem, inferred, path))
    return found


def _matches_target(role: str, source: str, wanted: set[str]) -> bool:
    role_l = role.lower()
    source_l = source.lower()
    pod_match = re.fullmatch(r"engine-(?:[a-z0-9-]+-)?([1-9][0-9]*)", source_l)
    aliases = (f"engine-{pod_match[1]}", f"n{pod_match[1]}") if pod_match else ()
    for target in wanted:
        if target in (role_l, source_l) or target in aliases:
            return True
        if target in ("engine", "engines") and role_l.startswith("engine"):
            return True
        if target in ("router", "routers") and "router" in role_l:
            return True
        if target in source_l or target in role_l:
            return True
    return False


def multiplex_streams(
    sources: Sequence[tuple[str, str, Iterator[str]]],
    redactor: Redactor,
    *,
    tail: int = DEFAULT_TAIL,
    follow: bool = False,
    on_line: Callable[[LogLine], None] | None = None,
    procs: list[subprocess.Popen[str]] | None = None,
    stop_event: threading.Event | None = None,
) -> list[LogLine]:
    """Merge and redact log lines across `sources`, and follow live output when requested."""
    if not sources:
        return []
    if not follow:
        collected: list[LogLine] = []
        for source, role, iterator in sources:
            collected.extend(_redact_line(source, role, raw, redactor) for raw in iterator)
        collected.sort(key=lambda item: (item.timestamp is None, item.timestamp or "", item.source))
        limited = collected[-tail:] if tail > 0 else collected
        if on_line is not None:
            for line in limited:
                on_line(line)
        return limited

    out_q: queue.Queue[LogLine | BaseException | None] = queue.Queue()
    local_stop = threading.Event()

    def stopping() -> bool:
        return local_stop.is_set() or (stop_event is not None and stop_event.is_set())

    def worker(source: str, role: str, iterator: Iterator[str]) -> None:
        try:
            for raw in iterator:
                if stopping():
                    break
                out_q.put(_redact_line(source, role, raw, redactor))
        except BaseException as exc:
            out_q.put(exc)
        finally:
            out_q.put(None)

    threads = [
        threading.Thread(target=worker, args=(source, role, iterator), daemon=True)
        for source, role, iterator in sources
    ]
    for thread in threads:
        thread.start()
    finished = 0
    collected = []
    first_error: BaseException | None = None
    try:
        while finished < len(threads):
            if stopping():
                break
            try:
                item = out_q.get(timeout=0.1)
            except queue.Empty:
                continue
            if item is None:
                finished += 1
                continue
            if isinstance(item, BaseException):
                if first_error is None:
                    first_error = item
                local_stop.set()
                continue
            collected.append(item)
            if on_line is not None:
                on_line(item)
    finally:
        local_stop.set()
        for proc in procs or ():
            if proc.poll() is None:
                with contextlib.suppress(OSError):
                    proc.terminate()
        for thread in threads:
            thread.join(timeout=1.0)
        for proc in procs or ():
            if proc.poll() is None:
                with contextlib.suppress(OSError):
                    proc.kill()
    if first_error is not None:
        raise first_error
    return collected


def _file_iterator(
    path: Path,
    *,
    tail: int,
    follow: bool,
    sleep: Callable[[float], None] = time.sleep,
    max_polls: int | None = None,
    stop_event: threading.Event | None = None,
) -> Iterator[str]:
    yield from _tail_file_lines(path, tail)
    if not follow:
        return
    try:
        offset = path.stat().st_size
    except OSError:
        offset = 0
    polls = 0
    while max_polls is None or polls < max_polls:
        if stop_event is not None:
            if stop_event.wait(FOLLOW_POLL_S):
                return
        else:
            sleep(FOLLOW_POLL_S)
        polls += 1
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if size < offset:
            offset = 0
        if size <= offset:
            continue
        with path.open("r", encoding="utf-8", errors="replace") as stream:
            stream.seek(offset)
            chunk = stream.read()
            offset = stream.tell()
        yield from chunk.splitlines()


def read_local_logs(
    run_dir: Path,
    redactor: Redactor,
    *,
    stage: str | None = None,
    role: str | None = None,
    targets: Sequence[str] = (),
    tail: int = DEFAULT_TAIL,
    follow: bool = False,
    on_line: Callable[[LogLine], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    max_polls: int | None = None,
    stop_event: threading.Event | None = None,
) -> list[LogLine]:
    """Read or follow redacted log files from a local or SSH run directory."""
    files = discover_local_logs(run_dir, stage=stage, role=role, targets=targets)
    sources = [
        (
            source,
            inferred,
            _file_iterator(
                path,
                tail=tail,
                follow=follow,
                sleep=sleep,
                max_polls=max_polls,
                stop_event=stop_event,
            ),
        )
        for source, inferred, path in files
    ]
    return multiplex_streams(
        sources,
        redactor,
        tail=tail,
        follow=follow,
        on_line=on_line,
        stop_event=stop_event,
    )


def _stream_subprocess(
    argv: Sequence[str],
    *,
    popen: Callable[..., subprocess.Popen[str]] = subprocess.Popen,
    procs: list[subprocess.Popen[str]] | None = None,
) -> Iterator[str]:
    proc = popen(
        list(argv),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    if procs is not None:
        procs.append(proc)
    try:
        if proc.stdout is not None:
            yield from proc.stdout
    finally:
        if proc.poll() is None:
            proc.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                proc.wait(timeout=2)
            if proc.poll() is None:
                proc.kill()


def resolve_k8s_targets(
    namespace: str,
    *,
    stage: str | None = None,
    role: str | None = None,
    targets: Sequence[str] = (),
    kubectl: str = "kubectl",
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> list[tuple[str, str, str]]:
    """List matching `(pod_name, role, container)` targets in a Kubernetes namespace."""
    proc = run_cmd(
        [kubectl, "-n", namespace, "get", "pods", "-o", "json"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"kubectl get pods exited {proc.returncode}")
    items = json.loads(proc.stdout).get("items") or []
    wanted = {t.lower() for t in targets}
    matched: list[tuple[str, str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        meta = item.get("metadata") or {}
        name = str(meta.get("name") or "")
        labels = meta.get("labels") or {}
        component = str(labels.get("app.kubernetes.io/component") or _infer_local_role(Path(name)))
        if stage is not None and stage.lower() not in name.lower():
            continue
        if role is not None and not (
            role.lower() in name.lower()
            or role.lower() == component
            or _matches_target(component, name, {role.lower()})
        ):
            continue
        if wanted and "all" not in wanted and not _matches_target(component, name, wanted):
            continue
        spec = item.get("spec") or {}
        containers = spec.get("containers") or []
        container = str(containers[0].get("name") or "") if containers else ""
        matched.append((name, component, container))
    return matched


def read_kubernetes_logs(
    namespace: str,
    redactor: Redactor,
    *,
    stage: str | None = None,
    role: str | None = None,
    targets: Sequence[str] = (),
    tail: int = DEFAULT_TAIL,
    follow: bool = False,
    kubectl: str | None = None,
    environ: Mapping[str, str] = os.environ,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    popen: Callable[..., subprocess.Popen[str]] = subprocess.Popen,
    on_line: Callable[[LogLine], None] | None = None,
    stop_event: threading.Event | None = None,
) -> list[LogLine]:
    """Stream and redact logs from matching Kubernetes pods."""
    binary = kubectl or environ.get("NARWHAL_KUBECTL") or shutil.which("kubectl")
    if not binary:
        raise RuntimeError("kubectl is not installed")
    pods = resolve_k8s_targets(
        namespace,
        stage=stage,
        role=role,
        targets=targets,
        kubectl=binary,
        run_cmd=run_cmd,
    )
    procs: list[subprocess.Popen[str]] = []
    sources: list[tuple[str, str, Iterator[str]]] = []
    for pod, comp, container in pods:
        argv = [binary, "-n", namespace, "logs", "--timestamps", f"--tail={tail}"]
        if follow:
            argv.append("-f")
        argv.append(pod)
        if container:
            argv.extend(["-c", container])
        sources.append((pod, comp, _stream_subprocess(argv, popen=popen, procs=procs)))
    return multiplex_streams(
        sources,
        redactor,
        tail=tail,
        follow=follow,
        on_line=on_line,
        procs=procs,
        stop_event=stop_event,
    )


def ssh_log_argv(
    destination: str,
    container: str,
    *,
    known_hosts: str | None = None,
    jump: str | None = None,
    tail: int = DEFAULT_TAIL,
    follow: bool = False,
) -> list[str]:
    """Build the `ssh` command that streams `docker logs` from a remote container."""
    from .spec import hosts as ssh_hosts

    dest = ssh_hosts.destination(destination, "destination")
    jump_dest = ssh_hosts.destination(jump, "jump") if jump else None
    if known_hosts:
        options = list(ssh_hosts.trust_options(Path(known_hosts)))
    else:
        options = [
            item
            for idx, item in enumerate(ssh_hosts.trust_options(Path("/dev/null")))
            if item != "UserKnownHostsFile=/dev/null"
            and not (
                item == "-o"
                and idx + 1 < len(ssh_hosts.trust_options(Path("/dev/null")))
                and ssh_hosts.trust_options(Path("/dev/null"))[idx + 1]
                == "UserKnownHostsFile=/dev/null"
            )
        ]
    if jump_dest is not None:
        options = [
            f"ProxyJump={jump_dest}" if item == "ProxyJump=none" else item for item in options
        ]
    argv = [
        "ssh",
        "-T",
        *options,
        "-o",
        "BatchMode=yes",
        "-o",
        "ClearAllForwardings=yes",
    ]
    remote_cmd = ["docker", "logs", "--timestamps", "--tail", str(tail)]
    if follow:
        remote_cmd.append("-f")
    remote_cmd.append(container)
    argv.extend(["--", dest, shlex.join(remote_cmd)])
    return argv


def read_ssh_container_logs(
    entries: Sequence[tuple[str, str, str, str]],
    redactor: Redactor,
    *,
    known_hosts: str | None = None,
    jump: str | None = None,
    tail: int = DEFAULT_TAIL,
    follow: bool = False,
    popen: Callable[..., subprocess.Popen[str]] = subprocess.Popen,
    on_line: Callable[[LogLine], None] | None = None,
    stop_event: threading.Event | None = None,
) -> list[LogLine]:
    """Stream and redact `docker logs` over SSH across remote container entries."""
    procs: list[subprocess.Popen[str]] = []
    sources = [
        (
            source,
            role,
            _stream_subprocess(
                ssh_log_argv(
                    destination,
                    container,
                    known_hosts=known_hosts,
                    jump=jump,
                    tail=tail,
                    follow=follow,
                ),
                popen=popen,
                procs=procs,
            ),
        )
        for source, role, destination, container in entries
    ]
    return multiplex_streams(
        sources,
        redactor,
        tail=tail,
        follow=follow,
        on_line=on_line,
        procs=procs,
        stop_event=stop_event,
    )


def resolve_ssh_entries(
    run_dir: Path,
    env: Mapping[str, str],
    *,
    role: str | None = None,
    targets: Sequence[str] = (),
) -> list[tuple[str, str, str, str]]:
    """Resolve `(source, role, destination, container)` log targets from an SSH run record."""
    from .pipeline import run_record
    from .spec.hosts import load_hosts

    if not (run_dir / run_record.RECORD).is_file():
        return []
    record = run_record.read(run_dir)
    run_id = str(record.get("run_id") or "")
    raw_stages = record.get("stages")
    stages: Mapping[str, Any] = raw_stages if isinstance(raw_stages, Mapping) else {}
    discover = stages.get("discover")
    if not isinstance(discover, dict):
        return []
    hosts_file = run_dir / str(discover.get("directory") or "") / "config" / "hosts.local.json"
    if not hosts_file.is_file():
        return []
    recorded_containers: dict[tuple[str, str], str] = {}
    for stage_entry in stages.values():
        if not isinstance(stage_entry, Mapping):
            continue
        for process in stage_entry.get("processes") or ():
            if not isinstance(process, Mapping):
                continue
            p_host = str(process.get("host") or "")
            p_name = str(process.get("name") or "")
            if not p_host or not p_name:
                continue
            container_name = str(
                process.get("container")
                or (f"narwhal-{run_id}-{p_name}" if run_id else "")
                or str(process.get("container_id") or "")[:12]
            )
            if container_name:
                recorded_containers[(p_host, p_name)] = container_name
    hosts = load_hosts(hosts_file, dict(env))
    wanted = {t.lower() for t in targets}
    if role is not None:
        wanted = {role.lower()}
    entries: list[tuple[str, str, str, str]] = []
    for host in hosts:
        dest = env.get(host.ssh_env, "")
        if not dest:
            continue
        for host_role in host.roles:
            if wanted and "all" not in wanted and not _matches_target(host_role, host_role, wanted):
                continue
            container = recorded_containers.get((host.id, host_role)) or (
                f"narwhal-{run_id}-{host_role}" if run_id else f"narwhal-{host_role}"
            )
            entries.append((f"{host.id}:{host_role}", host_role, dest, container))
    return entries


def make_emitter(*, json_mode: bool) -> tuple[Any | None, Callable[[LogLine], None] | None]:
    """Create a `(console, callback)` live emitter, or return `(None, None)` in JSON mode."""
    if json_mode:
        return None, None
    console = render_console()
    return console, lambda line: emit_line(line, console)
