"""Fleet run-directory paths, private JSON I/O, and retention pruning on the state volume."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import stat
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from ...pipeline import run_record, stages
from ...pipeline.runner.contract import check_directory
from .log import log

RUNS = "runs"


def run_directory(state: Path, namespace: str, uid: str) -> Path:
    """Return the run-directory path for `namespace` and fleet `uid` on `state`."""
    return state / RUNS / namespace / uid


def read_record(directory: Path) -> dict[str, Any] | None:
    """Read `run.json` from `directory`, or return None when absent or unreadable."""
    try:
        return run_record.read(directory) if (directory / run_record.RECORD).is_file() else None
    except (OSError, ValueError) as exc:
        log.warning("cannot read the run record in %s: %s", directory, exc)
        return None


def read_private(path: Path) -> dict[str, Any] | None:
    """Read a JSON object from a regular file owned by the current UID, or return None."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as exc:
        log.warning("cannot read %s: %s", path, exc)
        return None
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            log.warning("%s is not a regular file this user owns; ignoring it", path)
            return None
        try:
            found = json.loads(stream.read(1 << 20))
        except ValueError:
            return None
    return found if isinstance(found, dict) else None


_UID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def prune_runs(
    state: Path,
    namespace: str,
    keep: str,
    retain: int,
    source: str | None = None,
    prune_tree: Callable[[str], bool] | None = None,
) -> list[str]:
    """Delete expired fleet run directories and return the retained fleet UIDs."""
    parent = state / RUNS / namespace
    found = []
    for path in parent.iterdir() if parent.is_dir() else ():
        if path.name in (keep, source) or not _UID.fullmatch(path.name):
            continue
        if path.is_symlink() or not path.is_dir():
            continue
        found.append((path.stat().st_mtime, path.name, path))
    found.sort(reverse=True)
    kept = found[: max(retain - 1, 0)]
    for _, name, path in found[len(kept) :]:
        record = read_record(path)
        if record is not None and prune_tree is not None and not prune_tree(str(record["run_id"])):
            continue
        log.info("pruning the run directory of fleet %s", name)
        shutil.rmtree(path, ignore_errors=True)
    return [name for _, name, _ in kept]


def write_private(directory: Path, name: str, document: Mapping[str, Any]) -> None:
    """Write a JSON document into a checked run directory."""
    check_directory(directory)
    stages.write_evidence(directory / name, dict(document))


def private_dirs(path: Path) -> None:
    """Create missing directories along `path` with mode `0700`."""
    missing = []
    while not path.exists():
        missing.append(path)
        path = path.parent
    for directory in reversed(missing):
        with contextlib.suppress(FileExistsError):
            directory.mkdir(mode=0o700)
