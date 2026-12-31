"""Host script that stages a checkpoint tree in the model directory."""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import stat
import sys
import tarfile
import types
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path, PurePosixPath
from typing import IO, Any

MARKER = ".cache/huggingface/narwhal-staged.json"
FAILURE = "narwhal-host: "
_PART = re.compile(r"\.(?P<name>.+)\.narwhal-(?:old-)?[0-9a-f]{32}")
_CHUNK = 8 * 1024 * 1024


def load_checkpoint(source: str) -> types.ModuleType:
    """Compile and load the `checkpoint` helper module from `source`."""
    module = types.ModuleType("narwhal_checkpoint")
    exec(compile(source, "checkpoint.py", "exec"), module.__dict__)
    return module


def _excluded(relative: PurePosixPath) -> bool:
    return relative.parts[:2] == (".cache", "huggingface")


def safe_name(name: str) -> PurePosixPath:
    """Validate `name` as a safe relative POSIX path within a checkpoint tree."""
    path = PurePosixPath(name)
    if (
        not name
        or name.startswith("/")
        or "\\" in name
        or any(part in ("", ".", "..") for part in name.split("/"))
        or any(ord(c) < 32 for c in name)
    ):
        raise ValueError(f"the tree holds the unsafe path {name!r}")
    return path


def staged(checkpoint: Any, root: Path, expected: str) -> str | None:
    """Return the status digest when `root` already holds the `expected` checkpoint tree."""
    if root.is_symlink() or not (root / "config.json").is_file():
        return None
    try:
        status = checkpoint.checkpoint_status(root)
    except (OSError, ValueError):
        return None
    try:
        marker = json.loads((root / MARKER).read_text())
    except (OSError, ValueError):
        marker = None
    if (
        isinstance(marker, dict)
        and marker.get("tree_sha256") == expected
        and marker.get("status_sha256") == status
    ):
        return status
    try:
        manifest = checkpoint.inspect_checkpoint(root)
    except (OSError, ValueError):
        return None
    if manifest["model_tree_sha256"] != expected:
        return None
    _mark(root, expected, manifest["status_sha256"])
    return str(manifest["status_sha256"])


def _mark(root: Path, tree: str, status: str) -> None:
    marker = root / MARKER
    marker.parent.mkdir(parents=True, exist_ok=True)
    temporary = marker.with_name(f".{marker.name}-{uuid.uuid4().hex}")
    temporary.write_text(json.dumps({"tree_sha256": tree, "status_sha256": status}) + "\n")
    temporary.replace(marker)


@contextmanager
def locked(target: Path) -> Iterator[None]:
    """Acquire and hold an exclusive file lock for the model directory `target`."""
    target.parent.mkdir(parents=True, exist_ok=True)
    lock = target.parent / f".{target.name}.narwhal-lock"
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.lockf(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _clear(target: Path) -> None:
    for path in target.parent.iterdir():
        found = _PART.fullmatch(path.name)
        if found and found["name"] == target.name and path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)


def _check_target(target: Path) -> None:
    if not target.is_absolute() or target.parent == target:
        raise ValueError(f"the model directory {target} must be an absolute path below /")
    if target.is_symlink():
        raise ValueError(
            f"the model directory {target} is a symbolic link; name the directory itself"
        )
    if target.exists() and not target.is_dir():
        raise ValueError(f"the model directory {target} is not a directory")


def _write(path: Path, source: IO[bytes], size: int | None = None) -> None:
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    written = 0
    with os.fdopen(fd, "wb") as output:
        for chunk in iter(lambda: source.read(_CHUNK), b""):
            output.write(chunk)
            written += len(chunk)
        output.flush()
        os.fsync(output.fileno())
    if size is not None and written != size:
        raise ValueError(f"the tree ended inside {path.name}")


def _extract(stream: IO[bytes], into: Path) -> None:
    with tarfile.open(fileobj=stream, mode="r|") as tar:
        for member in tar:
            relative = safe_name(member.name.removeprefix("./").rstrip("/"))
            if member.isdir():
                (into / relative).mkdir(mode=0o755, parents=True, exist_ok=True)
                continue
            if not member.isfile():
                raise ValueError(f"the tree entry {member.name!r} is not a regular file")
            source = tar.extractfile(member)
            assert source is not None
            _write(into.joinpath(*relative.parts), source, member.size)


def _copy(source: Path, into: Path) -> None:
    if not source.is_dir() or source.is_symlink():
        raise ValueError(f"the source {source} is not a directory")
    for path in sorted(source.rglob("*")):
        relative = PurePosixPath(path.relative_to(source).as_posix())
        if _excluded(relative):
            continue
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            (into / relative).mkdir(mode=0o755, parents=True, exist_ok=True)
        elif stat.S_ISREG(info.st_mode):
            with path.open("rb") as stream:
                _write(into.joinpath(*relative.parts), stream, info.st_size)
        else:
            raise ValueError(f"the source entry {relative} is not a regular file or directory")


def _replace(temporary: Path, target: Path) -> None:
    old = target.parent / f".{target.name}.narwhal-old-{uuid.uuid4().hex}"
    if target.exists():
        os.rename(target, old)
    os.rename(temporary, target)
    directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    if old.exists():
        shutil.rmtree(old)


def _write_manifest(path: Path, expected: str, manifest: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}-{uuid.uuid4().hex}")
    payload = {
        "model_tree_sha256": expected,
        "status_sha256": str(manifest["status_sha256"]),
        "file_count": int(manifest["file_count"]),
        "bytes_verified": int(manifest["bytes_verified"]),
    }
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    temporary.chmod(0o644)
    temporary.replace(path)


def _verify_manifest_file(path: Path, expected: str) -> None:
    if not path.is_file() or path.is_symlink():
        raise ValueError(f"warm-standby manifest {path} is missing")
    try:
        recorded = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise ValueError(f"warm-standby manifest {path} is unreadable: {exc}") from exc
    if not isinstance(recorded, dict) or recorded.get("model_tree_sha256") != expected:
        observed = recorded.get("model_tree_sha256") if isinstance(recorded, dict) else None
        raise ValueError(
            f"warm-standby manifest {path} digest {observed!r} differs from expected {expected}"
        )


def stage(
    checkpoint: Any,
    target: Path,
    expected: str,
    *,
    stream: IO[bytes] | None = None,
    source: Path | None = None,
    manifest_path: Path | None = None,
) -> dict[str, str]:
    """Stage and verify a checkpoint tree in `target` from `stream` or `source`."""
    _check_target(target)
    with locked(target):
        _clear(target)
        if (status := staged(checkpoint, target, expected)) is not None:
            if manifest_path is not None:
                try:
                    _verify_manifest_file(manifest_path, expected)
                except ValueError:
                    manifest = checkpoint.inspect_checkpoint(target, contained=True)
                    if manifest["model_tree_sha256"] != expected:
                        raise ValueError(
                            f"the tree's digest {manifest['model_tree_sha256']} differs from "
                            f"NARWHAL_MODEL_TREE_SHA256 {expected}"
                        ) from None
                    _write_manifest(manifest_path, expected, manifest)
            return {"tree_sha256": expected, "status_sha256": status, "action": "kept"}
        temporary = target.parent / f".{target.name}.narwhal-{uuid.uuid4().hex}"
        temporary.mkdir(mode=0o755)
        try:
            if stream is not None:
                _extract(stream, temporary)
            elif source is not None:
                _copy(source, temporary)
            else:
                raise ValueError("name a tar stream or a source directory")
            os.sync()
            manifest = checkpoint.inspect_checkpoint(temporary)
            if manifest["model_tree_sha256"] != expected:
                raise ValueError(
                    f"the tree's digest {manifest['model_tree_sha256']} differs from "
                    f"NARWHAL_MODEL_TREE_SHA256 {expected}"
                )
            _mark(temporary, expected, manifest["status_sha256"])
            _replace(temporary, target)
            if manifest_path is not None:
                _write_manifest(manifest_path, expected, manifest)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)
    return {"tree_sha256": expected, "status_sha256": manifest["status_sha256"], "action": "staged"}


def promote(checkpoint: Any, tree: Path, manifest: dict[str, Any], root: Path) -> None:
    """Replace the files in a mounted root with the fetched tree."""
    wanted = [str(row["path"]) for row in manifest["files"]]
    scratch = root / ".cache" / "huggingface"
    scratch.mkdir(parents=True, exist_ok=True)
    linked = True
    for name in wanted:
        relative = safe_name(name)
        source = tree.joinpath(*relative.parts)
        target = root.joinpath(*relative.parts)
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        if target.is_file() and not target.is_symlink() and os.path.samefile(source, target):
            continue
        for parent in reversed(relative.parents[:-1]):
            place = root.joinpath(*parent.parts)
            if place.is_symlink() or (place.exists() and not place.is_dir()):
                place.unlink()
            place.mkdir(mode=0o755, exist_ok=True)
        temporary = scratch / f".link-{uuid.uuid4().hex}"
        try:
            os.link(source, temporary)
        except OSError:
            linked = False
            shutil.copyfile(source, temporary)
            temporary.chmod(0o644)
        os.replace(temporary, target)
    keep = set(wanted)
    for path in sorted(root.rglob("*"), reverse=True):
        relative = PurePosixPath(path.relative_to(root).as_posix())
        if _excluded(relative) or relative == PurePosixPath(".cache"):
            continue
        if path.is_dir() and not path.is_symlink():
            with suppress(PermissionError):
                if not any(path.iterdir()):
                    path.rmdir()
        elif relative.as_posix() not in keep:
            path.unlink()
    os.sync()
    if linked and all(os.path.samefile(tree / name, root / name) for name in wanted):
        return
    found = checkpoint.inspect_checkpoint(root)
    if found["model_tree_sha256"] != manifest["model_tree_sha256"]:
        raise ValueError("the existing model tree differs from the fetched tree")


def share(root: Path) -> None:
    """Grant all users read access to regular files in `root` owned by this user."""
    for path in root.rglob("*"):
        if _excluded(PurePosixPath(path.relative_to(root).as_posix())):
            continue
        info = path.lstat()
        hidden = stat.S_ISREG(info.st_mode) and not info.st_mode & stat.S_IROTH
        if hidden and info.st_uid == os.geteuid():
            path.chmod(stat.S_IMODE(info.st_mode) | 0o444)


def mark(checkpoint: Any, root: Path, tree: str) -> str:
    """Mark a mounted root as staged and return its status digest."""
    found = str(checkpoint.checkpoint_status(root))
    _mark(root, tree, found)
    return found


def verify(
    checkpoint: Any, target: Path, expected: str, *, manifest_path: Path | None = None
) -> dict[str, Any]:
    """Re-hash every file in `target` and verify its `model_tree_sha256` against `expected`."""
    _check_target(target)
    if not target.exists():
        raise ValueError(f"warm-standby checkpoint directory {target} is missing or evicted")
    manifest = checkpoint.inspect_checkpoint(target, contained=True)
    observed = str(manifest["model_tree_sha256"])
    if observed != expected:
        raise ValueError(
            f"warm-standby checkpoint at {target} failed model_tree_sha256 verification: "
            f"observed {observed} differs from expected {expected}"
        )
    if manifest_path is not None:
        _verify_manifest_file(manifest_path, expected)
    return {
        "verified": True,
        "model_tree_sha256": observed,
        "status_sha256": str(manifest["status_sha256"]),
        "file_count": int(manifest["file_count"]),
        "bytes_verified": int(manifest["bytes_verified"]),
    }


def status(checkpoint: Any, target: Path) -> str | None:
    """Compute the checkpoint status digest for `target`, or return None on error."""
    try:
        return str(checkpoint.checkpoint_status(target))
    except (OSError, ValueError):
        return None


def main() -> int:
    """Handle one JSON model-staging request from standard input."""
    stdin = sys.stdin.buffer
    try:
        request = json.loads(stdin.readline())
        checkpoint = load_checkpoint(request["checkpoint"])
        target = Path(request["model_dir"])
        action = request["action"]
        manifest_path = Path(request["manifest_path"]) if request.get("manifest_path") else None
        if action == "status":
            result: dict[str, Any] = {"status_sha256": status(checkpoint, target)}
        elif action == "check":
            _check_target(target)
            result = {"status_sha256": staged(checkpoint, target, request["tree_sha256"])}
        elif action == "verify":
            result = verify(checkpoint, target, request["tree_sha256"], manifest_path=manifest_path)
        elif action == "receive":
            result = stage(
                checkpoint,
                target,
                request["tree_sha256"],
                stream=stdin,
                manifest_path=manifest_path,
            )
        elif action == "copy":
            result = stage(
                checkpoint,
                target,
                request["tree_sha256"],
                source=Path(request["source"]),
                manifest_path=manifest_path,
            )
        else:
            raise ValueError(f"unknown action {action!r}")
    except (OSError, ValueError, KeyError, TypeError, tarfile.TarError) as error:
        print(f"{FAILURE}{error}", file=sys.stderr)
        return 1
    json.dump(result, sys.stdout)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
