"""In-pod init and container entrypoints for checkpoint, runtime-check, and serve."""

from __future__ import annotations

import fcntl
import hashlib
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from types import ModuleType

ROOT = Path(__file__).parent.parent
HOOKS = Path("/narwhal-hooks")
TOOLS = Path("/narwhal-pod")
STATE = Path("/narwhal-state")
MODEL = Path("/model")
WARM_STANDBY = Path("/narwhal-warm-standby")
WARM_STANDBY_MODEL = WARM_STANDBY / "model"
WARM_STANDBY_MANIFEST = WARM_STANDBY / "manifest.json"
WARM_STANDBY_ENV = "NARWHAL_WARM_STANDBY"
ENGINE = Path("/narwhal-engine")
PROC = Path("/proc")
VERBS_DEVICES = Path("/dev/infiniband")
VERBS_CLASS = Path("/sys/class/infiniband_verbs")
CHECKPOINT_RECORD = "checkpoint.json"
RUNTIME_RECORD = "runtime-check.json"
INSPECTIONS_RECORD = "inspections.json"
STARTUP_LOG = "startup.log"
STARTUP_LOG_BYTES = 16 * 1024 * 1024
STARTUP_LOG_FULL = b"[narwhal: the startup log ends here; the container's output holds the rest]\n"
CACHE_LAYOUT = "cache-layout.json"
INSPECTIONS_MODULE = "inspections"
POD_UID_ENV = "NARWHAL_POD_UID"
NODE_NAME_ENV = "NARWHAL_NODE_NAME"


class StepFailure(Exception):
    """Error raised when an in-pod check or startup step fails."""

    pass


def local(path: Path) -> Path:
    """Resolve an absolute pod mount path relative to ROOT."""
    return ROOT / path.relative_to("/")


def file_digest(path: Path) -> str:
    """Compute the streaming SHA-256 hex digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def delivered_files() -> dict[str, dict[str, str]]:
    """Compute SHA-256 digests for all files in the hook and tool mounts."""
    return {
        str(root): {
            name: file_digest(local(root) / name)
            for name in sorted(os.listdir(local(root)))
            if not name.startswith("..")
        }
        for root in (HOOKS, TOOLS)
    }


def launch_plan() -> tuple[dict, str]:
    """Read launch.json from the hook mount and return the plan and its SHA-256."""
    path = local(HOOKS) / "launch.json"
    return json.loads(path.read_text()), file_digest(path)


def record_header(plan_sha256: str) -> dict:
    """Build the common metadata header linking a pod record to its plan and pod UID."""
    return {
        "plan_sha256": plan_sha256,
        "pod_uid": os.environ[POD_UID_ENV],
        "node": os.environ[NODE_NAME_ENV],
        "files": delivered_files(),
    }


def write_record(name: str, record: dict) -> None:
    """Write a JSON pod record file atomically into the shared state volume."""
    pending = local(STATE) / f".{name}.{os.getpid()}"
    pending.write_text(json.dumps(record, indent=2) + "\n")
    os.replace(pending, local(STATE) / name)


def network_device(plan: dict) -> dict:
    """Build the transfer device record for a TCP/network-device Kubernetes plan."""
    return {
        "verbs_device": None,
        "hca": None,
        "port": None,
        "ucx_net_devices": plan["kubernetes"]["net_devices"],
    }


def transfer_device(plan: dict) -> dict:
    """Resolve and verify the container's allocated RDMA HCA or network device."""
    if plan["kubernetes"]["hca"] is None:
        return network_device(plan)
    names = sorted(path.name for path in local(VERBS_DEVICES).glob("uverbs*"))
    if len(names) != 1:
        raise StepFailure(
            f"the container holds {len(names)} RDMA verbs devices under {VERBS_DEVICES}; "
            "the engine needs exactly one"
        )
    try:
        hca = (local(VERBS_CLASS) / names[0] / "ibdev").read_text().strip()
    except OSError as error:
        raise StepFailure(f"the HCA of {names[0]} is unreadable: {error}") from error
    if not hca:
        raise StepFailure(f"{VERBS_CLASS / names[0] / 'ibdev'} names no HCA")
    planned = plan["kubernetes"]["hca"]
    if hca != planned:
        raise StepFailure(
            f"the RDMA device plugin allocated HCA {hca} to this container, and "
            f"transfer.net_devices names {planned}, the HCA the fabric stages measure; give the "
            f"fleet an RDMA resource that holds only {planned} on this node"
        )
    port = plan["kubernetes"]["hca_port"]
    return {"verbs_device": names[0], "hca": hca, "port": port, "ucx_net_devices": f"{hca}:{port}"}


def delivered_module(name: str) -> ModuleType:
    """Load a delivered Python module from the pod tool mount."""
    path = local(TOOLS) / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"narwhal_pod_{name}", path)
    if spec is None or spec.loader is None:
        raise StepFailure(f"{path} is not a Python module")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def probe_environment(device: dict) -> dict[str, str]:
    """Return the process environment with UCX_NET_DEVICES set to the transfer device."""
    return {**os.environ, "UCX_NET_DEVICES": device["ucx_net_devices"]}


def judge(plan: dict, device: dict, output: str) -> dict:
    """Evaluate runtime check output using the delivered verdict and probe_reader."""
    return delivered_module("verdict").verdict(
        delivered_module("probe_reader"), plan, probe_environment(device), output
    )


def fail(message: str) -> int:
    """Print an error message to stderr and return exit status 1."""
    print(f"narwhal: {message}", file=sys.stderr)
    return 1


def hand_over(user: int) -> None:
    """Grant the attestation sidecar UID ownership and group-write mode on /narwhal-state."""
    directory = local(STATE)
    os.chown(directory, user, -1)
    directory.chmod(0o775)


def _warm_standby_enabled() -> bool:
    """Return True when warm-standby host-RAM caching is enabled for this pod."""
    return os.environ.get(WARM_STANDBY_ENV) == "1"


def _warm_excluded(relative: PurePosixPath) -> bool:
    return relative.parts[:2] == (".cache", "huggingface")


@contextmanager
def _warm_lock(root: Path) -> Iterator[None]:
    lock_path = root / ".model.narwhal-lock"
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.lockf(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _copy_checkpoint_tree(source: Path, destination: Path) -> None:
    if not source.is_dir() or source.is_symlink():
        raise StepFailure(f"checkpoint source {source} is not a directory")
    for path in sorted(source.rglob("*")):
        relative = PurePosixPath(path.relative_to(source).as_posix())
        if _warm_excluded(relative):
            continue
        info = path.lstat()
        target = destination.joinpath(*relative.parts)
        if stat.S_ISDIR(info.st_mode):
            target.mkdir(mode=0o755, parents=True, exist_ok=True)
        elif stat.S_ISREG(info.st_mode):
            target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            with path.open("rb") as src:
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
                with os.fdopen(fd, "wb") as dst:
                    shutil.copyfileobj(src, dst, 8 * 1024 * 1024)
        else:
            raise StepFailure(f"checkpoint entry {relative} is not a regular file or directory")


def _write_warm_manifest(path: Path, manifest: dict) -> None:
    pending = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}")
    payload = {
        "model_tree_sha256": str(manifest["model_tree_sha256"]),
        "status_sha256": str(manifest["status_sha256"]),
        "file_count": int(manifest["file_count"]),
        "bytes_verified": int(manifest["bytes_verified"]),
    }
    pending.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    pending.chmod(0o644)
    os.replace(pending, path)


def _read_warm_manifest(path: Path) -> dict | None:
    if not path.is_file() or path.is_symlink():
        return None
    try:
        loaded = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def _stage_warm_standby(checkpoint_mod: ModuleType, expected: str) -> tuple[bool, dict]:
    """Verify or stage `/narwhal-warm-standby/model` and return `(cache_hit, manifest)`."""
    ws_root = local(WARM_STANDBY)
    ws_model = local(WARM_STANDBY_MODEL)
    ws_manifest = local(WARM_STANDBY_MANIFEST)
    if not ws_root.is_dir():
        raise StepFailure(f"warm-standby volume {WARM_STANDBY} is not mounted")
    with _warm_lock(ws_root):
        recorded = _read_warm_manifest(ws_manifest)
        if (
            recorded is not None
            and recorded.get("model_tree_sha256") == expected
            and ws_model.is_dir()
            and not ws_model.is_symlink()
        ):
            try:
                live = checkpoint_mod.inspect_checkpoint(ws_model, contained=True)
            except (OSError, ValueError):
                live = None
            if live is not None and live.get("model_tree_sha256") == expected:
                return True, live
        source_manifest = checkpoint_mod.inspect_checkpoint(local(MODEL), contained=True)
        if source_manifest["model_tree_sha256"] != expected:
            raise StepFailure(
                f"the model files under {MODEL} differ from the launch plan's tree digest"
            )
        for entry in ws_root.iterdir():
            if (
                entry.name.startswith(".model.narwhal-")
                and entry.is_dir()
                and not entry.is_symlink()
            ):
                shutil.rmtree(entry)
        temporary = ws_root / f".model.narwhal-{uuid.uuid4().hex}"
        temporary.mkdir(mode=0o755)
        try:
            _copy_checkpoint_tree(local(MODEL), temporary)
            staged = checkpoint_mod.inspect_checkpoint(temporary, contained=True)
            if staged["model_tree_sha256"] != expected:
                raise StepFailure(
                    f"the staged warm-standby files under {WARM_STANDBY_MODEL} differ from the "
                    "launch plan's tree digest"
                )
            old = ws_root / f".model.narwhal-old-{uuid.uuid4().hex}"
            if ws_model.exists() or ws_model.is_symlink():
                os.rename(ws_model, old)
            os.rename(temporary, ws_model)
            _write_warm_manifest(ws_manifest, staged)
            if old.exists() or old.is_symlink():
                if old.is_dir() and not old.is_symlink():
                    shutil.rmtree(old)
                else:
                    old.unlink()
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)
        return False, staged


def _verify_warm_standby_for_serve(expected: str) -> None:
    """Re-hash `/narwhal-warm-standby/model` and verify `manifest.json` against `expected`."""
    ws_model = local(WARM_STANDBY_MODEL)
    ws_manifest = local(WARM_STANDBY_MANIFEST)
    if not ws_model.is_dir() or ws_model.is_symlink():
        raise StepFailure(
            f"warm-standby model directory {WARM_STANDBY_MODEL} is missing or evicted"
        )
    recorded = _read_warm_manifest(ws_manifest)
    if recorded is None or recorded.get("model_tree_sha256") != expected:
        raise StepFailure(
            f"warm-standby manifest {WARM_STANDBY_MANIFEST} is missing or differs from the launch "
            "plan's tree digest"
        )
    try:
        live = delivered_module("checkpoint").inspect_checkpoint(ws_model, contained=True)
    except (OSError, ValueError) as error:
        raise StepFailure(
            f"warm-standby model verification failed under {WARM_STANDBY_MODEL}: {error}"
        ) from error
    if live.get("model_tree_sha256") != expected:
        raise StepFailure(
            f"warm-standby model files under {WARM_STANDBY_MODEL} differ from the launch plan's "
            "tree digest"
        )


def _rewrite_model_args(arguments: list[str], target: str) -> list[str]:
    """Rewrite `/model` argument references to `target` for warm-standby serving."""
    source = str(MODEL)
    prefix = source + "/"
    rewritten: list[str] = []
    for arg in arguments:
        if arg == source:
            rewritten.append(target)
        elif arg.startswith(prefix):
            rewritten.append(target + "/" + arg.removeprefix(prefix))
        elif "=" in arg:
            flag, value = arg.split("=", 1)
            if value == source:
                rewritten.append(f"{flag}={target}")
            elif value.startswith(prefix):
                rewritten.append(f"{flag}={target}/{value.removeprefix(prefix)}")
            else:
                rewritten.append(arg)
        else:
            rewritten.append(arg)
    return rewritten


def checkpoint(user: int) -> int:
    """Hash pod model files, stage warm-standby cache if enabled, and write checkpoint.json."""
    hand_over(user)
    plan, plan_sha256 = launch_plan()
    header = record_header(plan_sha256)
    checkpoint_mod = delivered_module("checkpoint")
    if _warm_standby_enabled():
        try:
            cache_hit, ws_manifest = _stage_warm_standby(checkpoint_mod, plan["model_tree_sha256"])
            source_status = checkpoint_mod.checkpoint_status(local(MODEL), contained=True)
        except (OSError, ValueError, StepFailure) as error:
            message = f"checkpoint inspection failed: {error}"
            write_record(CHECKPOINT_RECORD, {**header, "error": message})
            return fail(message)
        write_record(
            CHECKPOINT_RECORD,
            {
                **header,
                "model_tree_sha256": ws_manifest["model_tree_sha256"],
                "status_sha256": source_status,
                "file_count": ws_manifest["file_count"],
                "bytes_verified": ws_manifest["bytes_verified"],
                "warm_standby": {
                    "cache_hit": cache_hit,
                    "path": str(WARM_STANDBY_MODEL),
                    "model_tree_sha256": ws_manifest["model_tree_sha256"],
                    "status_sha256": ws_manifest["status_sha256"],
                },
            },
        )
        return 0
    try:
        manifest = checkpoint_mod.inspect_checkpoint(local(MODEL), contained=True)
    except (OSError, ValueError, StepFailure) as error:
        message = f"checkpoint inspection failed: {error}"
        write_record(CHECKPOINT_RECORD, {**header, "error": message})
        return fail(message)
    write_record(
        CHECKPOINT_RECORD,
        {
            **header,
            "model_tree_sha256": manifest["model_tree_sha256"],
            "status_sha256": manifest["status_sha256"],
            "file_count": manifest["file_count"],
            "bytes_verified": manifest["bytes_verified"],
        },
    )
    if manifest["model_tree_sha256"] != plan["model_tree_sha256"]:
        return fail(f"the model files under {MODEL} differ from the launch plan's tree digest")
    return 0


def runtime_check(seconds: float, probe: list[str]) -> int:
    """Run the pod runtime check subprocess and record its output and verdict."""
    plan, plan_sha256 = launch_plan()
    header = record_header(plan_sha256)
    try:
        device = transfer_device(plan)
    except StepFailure as error:
        write_record(RUNTIME_RECORD, {**header, "error": str(error)})
        return fail(str(error))
    try:
        result = subprocess.run(
            [sys.executable, *probe],
            env=probe_environment(device),
            capture_output=True,
            text=True,
            timeout=seconds,
        )
    except subprocess.TimeoutExpired as error:
        message = f"the runtime check exceeded {seconds:g} seconds"
        write_record(
            RUNTIME_RECORD,
            {
                **header,
                "transfer_device": device,
                "error": message,
                "stdout": _text(error.stdout),
                "stderr": _text(error.stderr),
            },
        )
        return fail(message)
    record = {
        **header,
        "transfer_device": device,
        "returncode": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
    }
    sys.stdout.write(result.stdout)
    sys.stderr.write(result.stderr)
    if result.returncode:
        write_record(RUNTIME_RECORD, record)
        return fail(f"the runtime check exited {result.returncode}")
    try:
        judged = judge(plan, device, result.stdout)
    except ValueError as error:
        write_record(RUNTIME_RECORD, {**record, "error": str(error)})
        return fail(str(error))
    write_record(RUNTIME_RECORD, {**record, "verdict": judged})
    return 0


def _text(output: str | bytes | None) -> str:
    if isinstance(output, bytes):
        return output.decode(errors="replace")
    return output or ""


def passed_records(plan: dict, plan_sha256: str) -> dict:
    """Verify that checkpoint.json and runtime-check.json both passed for this pod."""
    records = {}
    for name in (CHECKPOINT_RECORD, RUNTIME_RECORD):
        try:
            record = json.loads((local(STATE) / name).read_text())
        except (OSError, ValueError) as error:
            raise StepFailure(f"{STATE / name} is unreadable: {error}") from error
        if record.get("plan_sha256") != plan_sha256 or record.get("pod_uid") != os.environ.get(
            POD_UID_ENV
        ):
            raise StepFailure(f"{STATE / name} belongs to another launch plan or pod")
        if "error" in record:
            raise StepFailure(f"{STATE / name} records a failure: {record['error']}")
        records[name] = record
    if records[CHECKPOINT_RECORD].get("model_tree_sha256") != plan["model_tree_sha256"]:
        raise StepFailure("the checked model files differ from the launch plan's tree digest")
    runtime = records[RUNTIME_RECORD]
    if (
        runtime.get("returncode") != 0
        or not isinstance(runtime.get("stdout"), str)
        or not isinstance(runtime.get("verdict"), dict)
    ):
        raise StepFailure("the runtime check did not pass")
    return runtime


def process_name() -> str:
    """Build a unique <pid>-<start_ticks> identifier for the current process."""
    stat = local(PROC / "self" / "stat").read_text()
    # Field 22 of /proc/<pid>/stat (index 19 after comm) is process start ticks.
    return f"{stat.split(' ', 1)[0]}-{stat.rsplit(')', 1)[1].split()[19]}"


def process_directory() -> Path:
    """Create a fresh per-process record directory under /narwhal-engine."""
    root = local(ENGINE)
    name = process_name()
    for entry in root.iterdir():
        if entry.name == name:
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    directory = root / name
    directory.mkdir(mode=0o755)
    return directory


def inspect(plan: dict, plan_sha256: str, device: dict, directory: Path) -> None:
    """Run backend pod inspections if present and write inspections.json."""
    if not (local(TOOLS) / f"{INSPECTIONS_MODULE}.py").exists():
        return
    commands = delivered_module(INSPECTIONS_MODULE).inspections(plan, plan_sha256)
    environment = {**probe_environment(device), "NARWHAL_CAPTURE_CACHE": "0"}
    seconds = plan["kubernetes"]["runtime_check_seconds"]
    records = {}
    for name, argv in sorted(commands.items()):
        try:
            result = subprocess.run(
                [sys.executable, *argv],
                env=environment,
                capture_output=True,
                text=True,
                timeout=seconds,
            )
        except subprocess.TimeoutExpired as error:
            records[name] = {
                "argv": argv,
                "error": f"the inspection exceeded {seconds:g} seconds",
                "stdout": _text(error.stdout),
                "stderr": _text(error.stderr),
            }
            continue
        records[name] = {
            "argv": argv,
            "returncode": result.returncode,
            "stdout": result.stdout,
            "stderr": result.stderr,
        }
    path = directory / INSPECTIONS_RECORD
    path.write_text(json.dumps(records, indent=2) + "\n")
    path.chmod(0o644)


VARIABLE = re.compile(r"[A-Z_][A-Z0-9_]*")
TEE = """import json, os, sys
log = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
room, full = int(sys.argv[2]), sys.argv[3].encode()
values = [value for value in map(os.environ.get, sys.argv[4:]) if value]
forms = {form for value in values for form in (value, repr(value)[1:-1], json.dumps(value)[1:-1])}
secrets = sorted((form.encode() for form in forms), key=len, reverse=True)


def held(data):
    for size in range(min(max(map(len, secrets), default=1) - 1, len(data)), 0, -1):
        if any(secret.startswith(data[-size:]) for secret in secrets):
            return size
    return 0


def write(target, data):
    view = memoryview(data)
    while view:
        view = view[os.write(target, view):]


def emit(data):
    global log, room
    write(1, data)
    if log is None:
        return
    write(log, data[:room])
    room -= min(room, len(data))
    if not room:
        write(log, b"\\n" + full)
        os.close(log)
        log = None


pending = b""
while chunk := os.read(0, 65536):
    pending += chunk
    for secret in secrets:
        pending = pending.replace(secret, b"[REDACTED]")
    keep = held(pending)
    emit(pending[: len(pending) - keep])
    pending = pending[len(pending) - keep :]
emit(pending)
"""


def tee_command(path: Path, variables: Sequence[str]) -> list[str]:
    """Build the Python subprocess command that logs and redacts engine output."""
    full = STARTUP_LOG_FULL.decode()
    return [
        sys.executable,
        "-I",
        "-B",
        "-c",
        TEE,
        str(path),
        str(STARTUP_LOG_BYTES),
        full,
        *variables,
    ]


def tee(path: Path, variables: Sequence[str]) -> None:
    """Pipe this process's stdout and stderr through the redacting startup log writer."""
    reader, writer = os.pipe()
    subprocess.Popen(tee_command(path, variables), stdin=reader)
    os.close(reader)
    for target in (1, 2):
        os.dup2(writer, target)
    os.close(writer)


def serve(variables: list[str], arguments: list[str]) -> int:
    """Re-verify pod records, run inspections, attach log redaction, and exec the engine."""
    if not all(VARIABLE.fullmatch(name) for name in variables):
        return fail("the credential variables must be environment variable names")
    plan, plan_sha256 = launch_plan()
    if arguments != plan["args"]:
        return fail("the engine arguments differ from the launch plan")
    try:
        checked = passed_records(plan, plan_sha256)
        device = transfer_device(plan)
    except StepFailure as error:
        return fail(str(error))
    if device != checked.get("transfer_device"):
        return fail("the allocated HCA differs from the HCA the runtime check recorded")
    try:
        judged = judge(plan, device, checked["stdout"])
    except ValueError as error:
        return fail(f"the recorded runtime check output fails: {error}")
    if judged != checked["verdict"]:
        return fail("the recorded verdict differs from the recorded runtime check output")
    launch_args = arguments
    if _warm_standby_enabled():
        try:
            _verify_warm_standby_for_serve(plan["model_tree_sha256"])
        except StepFailure as error:
            return fail(str(error))
        launch_args = _rewrite_model_args(arguments, str(WARM_STANDBY_MODEL))
    directory = process_directory()
    inspect(plan, plan_sha256, device, directory)
    os.environ["UCX_NET_DEVICES"] = device["ucx_net_devices"]
    if "cache_capture_sha256" in plan:
        os.environ.update(
            NARWHAL_CAPTURE_CACHE="1",
            NARWHAL_CACHE_PLAN=str(HOOKS / "launch.json"),
            NARWHAL_CACHE_OUTPUT=str(ENGINE / directory.name / CACHE_LAYOUT),
        )
    sys.stdout.flush()
    sys.stderr.flush()
    tee(directory / STARTUP_LOG, variables)
    os.execv(sys.executable, ["python3", *launch_args])


def main(argv: list[str]) -> int:
    """Dispatch the checkpoint, runtime-check, or serve pod step from CLI arguments."""
    if argv[:1] == ["checkpoint"] and len(argv) == 2 and argv[1].isdigit():
        return checkpoint(int(argv[1]))
    if argv[:1] == ["runtime-check"] and len(argv) > 2:
        return runtime_check(float(argv[1]), argv[2:])
    if argv[:1] == ["serve"] and len(argv) > 2:
        return serve(argv[1].split(","), argv[2:])
    return fail(
        "usage: pod.py checkpoint <user> | runtime-check <seconds> <probe> | "
        "serve <credential variables> <engine>"
    )


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
