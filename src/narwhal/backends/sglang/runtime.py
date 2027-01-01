"""In-container server wrapper, import patches, and runtime checks for SGLang."""

from __future__ import annotations

import argparse
import atexit
import importlib.abc
import importlib.util
import json
import logging
import os
import runpy
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

LAUNCHER = Path(__file__)
BOOTSTRAP_PORT_ENV = "NARWHAL_SGLANG_BOOTSTRAP_PORT"
API_KEY_ENV = "NARWHAL_SGLANG_API_KEY"
SETTINGS_TAG = "NARWHAL_IMAGE_RUNTIME="


def server_args(args: list[str], environ: dict[str, str]) -> list[str]:
    """Append `--disaggregation-bootstrap-port` from `environ` to `args`."""
    return [*args, "--disaggregation-bootstrap-port", environ[BOOTSTRAP_PORT_ENV]]


def serve(args: list[str]) -> None:
    """Launch `sglang.launch_server` with persistent Mooncake registrations and log redaction."""
    environ = dict(os.environ)
    key = environ.pop(API_KEY_ENV, "")
    arguments = server_args(args, environ)
    os.environ.clear()
    os.environ.update(registration_environment(environ))
    keep_mooncake_registrations()
    warm_up_sampling()
    if key:
        redact_output(key)
    # SGLang requires the admin key on /pd_role_switch and, once set, on /flush_cache.
    keys = ["--api-key", key, "--admin-api-key", key] if key else []
    sys.argv = ["sglang.launch_server", *arguments, *keys]
    runpy.run_module("sglang.launch_server", run_name="__main__", alter_sys=True)


REDACTED = "[REDACTED]"


def redact_output(key: str) -> None:
    """Install log and stdio filters that redact `key` from engine output."""
    secrets = sorted({key, repr(key)[1:-1], json.dumps(key)[1:-1]}, key=len, reverse=True)
    make_record = logging.getLogRecordFactory()

    def record(*args: Any, **kwargs: Any) -> logging.LogRecord:
        made = make_record(*args, **kwargs)
        try:
            message = made.getMessage()
        except Exception:
            return made
        if any(secret in message for secret in secrets):
            made.msg, made.args = redact(message, secrets), ()
        return made

    logging.setLogRecordFactory(record)
    for name in ("stdout", "stderr"):
        stream = RedactingStream(getattr(sys, name), secrets)
        setattr(sys, name, stream)
        atexit.register(stream.finish)


def redact(text: str, secrets: list[str]) -> str:
    """Replace every occurrence of `secrets` in `text` with `[REDACTED]`."""
    for secret in secrets:
        text = text.replace(secret, REDACTED)
    return text


class RedactingStream:
    """Stream wrapper that redacts secrets even when split across consecutive writes."""

    def __init__(self, stream: Any, secrets: list[str]) -> None:
        self._stream = stream
        self._secrets = secrets
        self._pending = ""
        self._lock = threading.RLock()

    def write(self, text: str) -> int:
        """Write `text` while buffering any trailing prefix of a secret."""
        with self._lock:
            pending = redact(self._pending + text, self._secrets)
            held = max(
                (
                    size
                    for secret in self._secrets
                    for size in range(min(len(secret) - 1, len(pending)), 0, -1)
                    if pending.endswith(secret[:size])
                ),
                default=0,
            )
            self._pending = pending[len(pending) - held :]
            if held < len(pending):
                self._stream.write(pending[: len(pending) - held])
        return len(text)

    def writelines(self, lines: Any) -> None:
        """Write each line through the redacting buffer."""
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        """Flush the underlying stream."""
        with self._lock:
            self._stream.flush()

    def finish(self) -> None:
        """Write any buffered tail and flush the underlying stream."""
        with self._lock:
            if self._pending:
                self._stream.write(self._pending)
                self._pending = ""
            self._stream.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


SITE_HOOK = (
    "import launch_engine\n"
    "launch_engine.keep_mooncake_registrations()\n"
    "launch_engine.run_next_sitecustomize(__file__)\n"
)
MOONCAKE_MODULE = "sglang.srt.disaggregation.mooncake.conn"
COMMON_MODULE = "sglang.srt.disaggregation.common.conn"
METADATA_MODULE = "sglang.srt.disaggregation.utils"
ROLE_SWITCH_MODULE = "sglang.srt.disaggregation.role_switch"
DECODE_MODULE = "sglang.srt.disaggregation.decode"
SERVER_MODULE = "sglang.srt.entrypoints.http_server"
REGISTRATION_TARGETS = (
    (
        MOONCAKE_MODULE,
        "MooncakeKVManager",
        ("_registerable_regions", "register_buffer_to_engine", "deregister_buffer_to_engine"),
    ),
    (
        COMMON_MODULE,
        "CommonKVReceiver",
        ("_connect", "disconnect_endpoint", "close_all_sockets", "_setup_bootstrap_infos"),
    ),
    (COMMON_MODULE, "CommonKVManager", ("_on_heartbeat_success",)),
    (METADATA_MODULE, "MetadataBuffers", ("__init__",)),
    (ROLE_SWITCH_MODULE, None, ("_reject_reason",)),
    (DECODE_MODULE, "DecodeTransferQueue", ("has_pending_deferred_releases",)),
)
PENDING_RELEASES = "instance is not idle; deferred KV releases are pending"


def registration_environment(environ: dict[str, str]) -> dict[str, str]:
    """Prepend a temporary `sitecustomize.py` directory to `PYTHONPATH` for child processes."""
    site = Path(tempfile.mkdtemp(prefix="narwhal-sglang-site-"))
    (site / "sitecustomize.py").write_text(SITE_HOOK)
    path = environ.get("PYTHONPATH")
    return {**environ, "PYTHONPATH": f"{site}:{path}" if path else str(site)}


def run_next_sitecustomize(own: str) -> None:
    """Execute the next `sitecustomize.py` on `sys.path`, if one exists."""
    own_directory = Path(own).resolve().parent
    for entry in sys.path:
        if not entry or Path(entry).resolve() == own_directory:
            continue
        candidate = Path(entry) / "sitecustomize.py"
        if candidate.is_file():
            spec = importlib.util.spec_from_file_location("_narwhal_next_sitecustomize", candidate)
            if spec is not None and spec.loader is not None:
                spec.loader.exec_module(importlib.util.module_from_spec(spec))
            return


def missing_registration_targets(sglang_root: Path) -> list[str]:
    """Return patch targets missing from the installed SGLang source tree."""
    import ast

    missing = []
    for module, owner, functions in REGISTRATION_TARGETS:
        source = sglang_root.joinpath(*module.split(".")[1:]).with_suffix(".py")
        try:
            tree = ast.parse(source.read_text())
        except (OSError, SyntaxError):
            missing.append(module)
            continue
        body: list[ast.stmt] | None = tree.body
        if owner is not None:
            classes = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == owner]
            body = classes[0].body if classes else None
        if body is None:
            missing.append(f"{module}.{owner}")
            continue
        defined = {n.name for n in body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)}
        prefix = f"{module}.{owner}" if owner else module
        missing += [f"{prefix}.{name}" for name in functions if name not in defined]
    return missing


def keep_mooncake_registrations() -> None:
    """Install import hooks that preserve Mooncake memory registrations across role switches."""
    registered: set[tuple[int, int]] = set()
    buffers: dict[str, Any] = {}
    lock = threading.Lock()

    def report(message: str) -> None:
        print(f"narwhal: {message}", file=sys.stderr, flush=True)

    def patch_manager(module: Any) -> None:
        manager = getattr(module, "MooncakeKVManager", None)
        if manager is None or not all(
            hasattr(manager, name) for name in REGISTRATION_TARGETS[0][2]
        ):
            report(
                "Mooncake registrations are not kept: this SGLang has no matching MooncakeKVManager"
            )
            return

        def register_buffer_to_engine(self: Any) -> None:
            with lock:
                regions = [r for r in self._registerable_regions() if r not in registered]
                if regions:
                    pointers, lengths = zip(*regions, strict=True)
                    self.engine.batch_register(list(pointers), list(lengths))
                    registered.update(regions)

        def deregister_buffer_to_engine(self: Any) -> None:
            if hasattr(self, "connection_pool"):
                with self.connection_lock:
                    self.connection_pool.clear()

        manager.register_buffer_to_engine = register_buffer_to_engine
        manager.deregister_buffer_to_engine = deregister_buffer_to_engine
        report("Mooncake registrations are kept across role switches")

    def patch_metadata(module: Any) -> None:
        allocate = getattr(module, "MetadataBuffers", None)
        if allocate is None:
            report("metadata buffers are reallocated: this SGLang has no MetadataBuffers")
            return

        initialize = allocate.__init__

        def kept(cls: type, *args: Any, **kwargs: Any) -> Any:
            key = repr((args, sorted(kwargs.items())))
            with lock:
                if key not in buffers:
                    made: Any = object.__new__(cls)
                    initialize(made, *args, **kwargs)
                    buffers[key] = made
                return buffers[key]

        def initialized(self: Any, *args: Any, **kwargs: Any) -> None:
            """Keep the cached `MetadataBuffers` instance initialized by `kept`."""

        # Mutate MetadataBuffers in place because SGLang 1.0 reads attributes directly off it.
        allocate.__new__ = staticmethod(kept)
        allocate.__init__ = initialized

    def patch_role_switch(module: Any) -> None:
        reject = getattr(module, "_reject_reason", None)
        if reject is None:
            report("role switches do not wait for deferred KV releases: no _reject_reason")
            return

        def reject_reason(scheduler: Any, new_role: str) -> Any:
            rejection = reject(scheduler, new_role)
            queue = getattr(scheduler, "disagg_decode_transfer_queue", None)
            if rejection is None and queue is not None and queue.has_pending_deferred_releases():
                return PENDING_RELEASES, True
            return rejection

        module._reject_reason = reject_reason

    def patch_common(module: Any) -> None:
        receiver = getattr(module, "CommonKVReceiver", None)
        manager = getattr(module, "CommonKVManager", None)
        zmq_mod = getattr(module, "zmq", None)
        if (
            receiver is None
            or manager is None
            or zmq_mod is None
            or not hasattr(zmq_mod, "EVENT_DISCONNECTED")
            or not all(hasattr(receiver, name) for name in REGISTRATION_TARGETS[1][2])
            or not all(hasattr(manager, name) for name in REGISTRATION_TARGETS[2][2])
        ):
            report(
                "stale prefill bootstrap endpoints are not evicted on peer role switches: "
                "this SGLang has no matching CommonKVReceiver/CommonKVManager"
            )
            return

        net_addr = getattr(module, "NetworkAddress", None)
        monitors: dict[int, Any] = {}
        disconnected_endpoints: set[str] = set()

        def tcp_endpoint(info: dict[str, Any]) -> str | None:
            ip, port = info.get("rank_ip"), info.get("rank_port")
            if not ip or not port:
                return None
            if net_addr is not None:
                return str(net_addr(ip, int(port)).to_tcp())
            host = f"[{ip}]" if ":" in str(ip) and not str(ip).startswith("[") else str(ip)
            return f"tcp://{host}:{int(port)}"

        def close_monitor(monitor: Any) -> None:
            if monitor is None:
                return
            try:
                monitor.close(linger=0)
            except TypeError:
                monitor.close()
            except Exception:
                pass

        def inspect_endpoint(cls: Any, endpoint: str) -> tuple[bool, Any]:
            with cls._global_lock:
                sock = cls._socket_cache.get(endpoint)
                if sock is None:
                    return endpoint in disconnected_endpoints, None
                mon = monitors.get(id(sock))
                if mon is None:
                    return False, None
                try:
                    return bool(mon.poll(0)), sock
                except Exception:
                    return True, sock

        def evict_stale_keys(kv_mgr: Any, keys: list[str]) -> None:
            stale_sockets: dict[str, Any] = {}
            with kv_mgr.connection_lock:
                for key in keys:
                    cached = kv_mgr.connection_pool.get(key)
                    if not cached:
                        continue
                    endpoints = [ep for info in cached if (ep := tcp_endpoint(info)) is not None]
                    if not endpoints:
                        continue
                    inspected = [(ep, *inspect_endpoint(receiver, ep)) for ep in endpoints]
                    if any(stale for _, stale, _ in inspected):
                        del kv_mgr.connection_pool[key]
                        stale_sockets.update(
                            {ep: sock for ep, _, sock in inspected if sock is not None}
                        )
            for ep, expected_sock in stale_sockets.items():
                with receiver._global_lock:
                    same_sock = receiver._socket_cache.get(ep) is expected_sock
                if same_sock:
                    receiver.disconnect_endpoint(ep)

        orig_connect = receiver._connect.__func__
        orig_disconnect = receiver.disconnect_endpoint.__func__
        orig_close_all = receiver.close_all_sockets.__func__
        orig_setup = receiver._setup_bootstrap_infos
        orig_heartbeat = manager._on_heartbeat_success

        @classmethod  # type: ignore[misc]
        def connect(cls: Any, endpoint: str, *args: Any, **kwargs: Any) -> Any:
            sock, sock_lock = orig_connect(cls, endpoint, *args, **kwargs)
            with cls._global_lock:
                disconnected_endpoints.discard(endpoint)
                if (
                    id(sock) not in monitors
                    and cls._socket_cache.get(endpoint) is sock
                    and hasattr(sock, "get_monitor_socket")
                ):
                    monitors[id(sock)] = sock.get_monitor_socket(zmq_mod.EVENT_DISCONNECTED)
            return sock, sock_lock

        @classmethod  # type: ignore[misc]
        def disconnect_endpoint(cls: Any, endpoint: str) -> None:
            with cls._global_lock:
                sock = cls._socket_cache.get(endpoint)
            orig_disconnect(cls, endpoint)
            mon = None
            with cls._global_lock:
                current = cls._socket_cache.get(endpoint)
                if current is None:
                    disconnected_endpoints.add(endpoint)
                if sock is not None and current is not sock:
                    mon = monitors.pop(id(sock), None)
            close_monitor(mon)

        @classmethod  # type: ignore[misc]
        def close_all_sockets(cls: Any) -> None:
            with cls._global_lock:
                entries = list(cls._socket_cache.items())
            orig_close_all(cls)
            mons: list[Any] = []
            with cls._global_lock:
                live_ids = {id(sock) for sock in cls._socket_cache.values()}
                for endpoint, sock in entries:
                    if cls._socket_cache.get(endpoint) is None:
                        disconnected_endpoints.add(endpoint)
                    if (
                        id(sock) not in live_ids
                        and (mon := monitors.pop(id(sock), None)) is not None
                    ):
                        mons.append(mon)
                mons.extend(
                    monitors.pop(sock_id) for sock_id in list(monitors) if sock_id not in live_ids
                )
            for mon in mons:
                close_monitor(mon)

        def setup_bootstrap_infos(self: Any) -> Any:
            if hasattr(self.kv_mgr, "connection_pool") and hasattr(self, "target_cp_ranks"):
                keys = [
                    f"{self.bootstrap_addr}_{self.prefill_dp_rank}_{cp_rank}_{self.target_tp_rank}"
                    for cp_rank in self.target_cp_ranks
                ]
                evict_stale_keys(self.kv_mgr, keys)
            return orig_setup(self)

        def on_heartbeat_success(self: Any, bootstrap_addr: str) -> Any:
            if hasattr(self, "connection_pool"):
                prefix = f"{bootstrap_addr}_"
                with self.connection_lock:
                    keys = [key for key in self.connection_pool if key.startswith(prefix)]
                if keys:
                    evict_stale_keys(self, keys)
            return orig_heartbeat(self, bootstrap_addr)

        receiver._connect = connect
        receiver.disconnect_endpoint = disconnect_endpoint
        receiver.close_all_sockets = close_all_sockets
        receiver._setup_bootstrap_infos = setup_bootstrap_infos
        manager._on_heartbeat_success = on_heartbeat_success

    sys.meta_path.insert(
        0,
        PatchFinder(
            {
                MOONCAKE_MODULE: patch_manager,
                COMMON_MODULE: patch_common,
                METADATA_MODULE: patch_metadata,
                ROLE_SWITCH_MODULE: patch_role_switch,
            }
        ),
    )


def warm_up_sampling() -> None:
    """Install an import hook that compiles softmax kernels during disaggregation warmup."""

    def patch_server(module: Any) -> None:
        send = getattr(module, "_send_disaggregation_warmup_requests", None)
        if send is None:
            print(
                "narwhal: the first request above temperature 0 may stall: "
                "this SGLang has no _send_disaggregation_warmup_requests",
                file=sys.stderr,
                flush=True,
            )
            return

        async def send_sampled(
            url: str, headers: dict[str, str], ssl_verify: bool | str, timeout: int
        ) -> list[int]:
            statuses = await send(url=url, headers=headers, ssl_verify=ssl_verify, timeout=timeout)
            sampled = [
                module.requests.post(
                    f"{url}/generate",
                    json={
                        "sampling_params": {
                            "temperature": 1.0,
                            "max_new_tokens": 8,
                            "ignore_eos": True,
                        },
                        "bootstrap_host": module.FAKE_BOOTSTRAP_HOST,
                        "bootstrap_room": rank,
                        "input_ids": [10, 11, 12, 13],
                        "routed_dp_rank": rank,
                    },
                    headers=headers,
                    verify=ssl_verify,
                    timeout=timeout,
                ).status_code
                for rank in range(len(statuses))
            ]
            return [*statuses, *sampled]

        module._send_disaggregation_warmup_requests = send_sampled

    sys.meta_path.insert(0, PatchFinder({SERVER_MODULE: patch_server}))


class PatchFinder(importlib.abc.MetaPathFinder):
    """Meta-path import finder that applies post-load patches to target SGLang modules."""

    def __init__(self, patches: dict[str, Any]) -> None:
        self.patches = patches
        self.searching: set[str] = set()
        self.lock = threading.Lock()

    def find_spec(self, name: str, path: Any = None, target: Any = None) -> Any:
        """Wrap the target module's loader so its patch runs immediately after execution."""
        with self.lock:
            if name not in self.patches or name in self.searching:
                return None
            self.searching.add(name)
        try:
            spec = importlib.util.find_spec(name)
        finally:
            with self.lock:
                self.searching.discard(name)
        if spec is None or spec.loader is None:
            return spec
        execute = spec.loader.exec_module
        patch = self.patches[name]

        def exec_module(module: Any) -> None:
            execute(module)
            patch(module)

        spec.loader.exec_module = exec_module  # type: ignore[method-assign]
        return spec


def ships_code(directory: Path) -> bool:
    """Return True when a model directory declares `auto_map` custom code in its config."""

    def has_auto_map(value: object) -> bool:
        if isinstance(value, dict):
            return bool(value.get("auto_map")) or any(has_auto_map(item) for item in value.values())
        if isinstance(value, list):
            return any(has_auto_map(item) for item in value)
        return False

    for name in ("config.json", "tokenizer_config.json"):
        path = directory / name
        if path.is_file() and has_auto_map(json.loads(path.read_text())):
            return True
    return False


def settings(expected: dict[str, str], args: list[str]) -> dict:
    """Verify package pins and patch targets, then return SGLang version and cache settings."""
    import importlib.metadata as metadata

    observed = {name: metadata.version(name) for name in expected}
    if any(
        (found if "+" in expected[name] else found.split("+", 1)[0]) != expected[name]
        for name, found in observed.items()
    ):
        raise ValueError(f"image package versions differ: {json.dumps(observed)}")
    import sglang  # type: ignore[import-not-found]
    from sglang.srt.server_args import ServerArgs  # type: ignore[import-not-found]

    parser = argparse.ArgumentParser()
    ServerArgs.add_cli_args(parser)
    parsed = parser.parse_args([*args, "--disaggregation-bootstrap-port", "1"])
    tokenizer = parsed.tokenizer_path
    if (
        tokenizer
        and tokenizer != parsed.model_path
        and not parsed.trust_remote_code
        and ships_code(Path(tokenizer))
    ):
        raise ValueError("Tokenizer metadata requires --trust-remote-code in the launch record")
    if missing := missing_registration_targets(Path(sglang.__file__).parent):
        raise ValueError(
            "this SGLang lacks what the Mooncake registration fix replaces: " + ", ".join(missing)
        )
    events = json.loads(parsed.kv_events_config) if parsed.kv_events_config else None
    return {
        "sglang_version": sglang.__version__,
        "prefix_caching": not parsed.disable_radix_cache,
        "kv_events": None
        if events is None
        else {key: events.get(key) for key in ("endpoint", "replay_endpoint")},
    }


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser for the in-container SGLang launcher."""
    parser = argparse.ArgumentParser(
        description="Run the SGLang server or check the engine image. serve passes the "
        "arguments after it to the SGLang server, without parsing them."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    description = (
        "Check the package versions of the engine image and print the SGLang version and the "
        "cache settings, as JSON after NARWHAL_IMAGE_RUNTIME=."
    )
    check = sub.add_parser("_check", help=description, description=description)
    check.add_argument("expected", help="JSON object of the package versions the image must have")
    check.add_argument("arguments", help="JSON list of launch server arguments")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Dispatch `serve` or `_check` inside the SGLang engine container."""
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["serve"]:
        serve(argv[1:])
        return 0
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = settings(json.loads(args.expected), json.loads(args.arguments))
    except (ValueError, ImportError, SystemExit) as error:
        parser.exit(1, f"narwhal-engine: {args.command}: {error}\n")
    print(SETTINGS_TAG + json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
