"""Shared Python source for inspection probes executed on engine hosts."""

from __future__ import annotations

import inspect

from ..launch_engine.accelerators import (
    driver_identity,
    gpu_inventory,
    nvidia_gpus,
    nvlink_matrix_peers,
)
from ..launch_engine.plan import (
    SECRET_WORDS,
    checkpoint_dtype,
    conv_state_layers,
    image_environment,
    model_context_length,
    model_facts,
)


def host_memory_facts(tmpfs_path: str = "") -> dict[str, object]:
    """Read host MemAvailable and optional tmpfs capacity and filesystem type."""
    import os
    import re
    from pathlib import Path

    info: dict[str, object] = {}
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        match = re.search(r"^MemAvailable:\s+([0-9]+)\s+kB$", meminfo.read_text(), re.MULTILINE)
        if match is not None:
            info["mem_available_bytes"] = int(match[1]) * 1024
    if tmpfs_path:
        target = Path(tmpfs_path)
        probe = target if target.exists() else target.parent
        if probe.exists():
            statvfs = os.statvfs(probe)
            info["tmpfs_total_bytes"] = statvfs.f_blocks * statvfs.f_frsize
            info["tmpfs_available_bytes"] = statvfs.f_bavail * statvfs.f_frsize
            resolved = str(probe.resolve())
            mountinfo = Path("/proc/self/mountinfo")
            if mountinfo.is_file():
                best_len = -1
                for line in mountinfo.read_text().splitlines():
                    fields = line.split()
                    if "-" not in fields[6:]:
                        continue
                    mount_point = fields[4]
                    if (
                        resolved == mount_point
                        or resolved.startswith(mount_point.rstrip("/") + "/")
                    ) and len(mount_point) > best_len:
                        best_len = len(mount_point)
                        tail = fields[fields.index("-", 6) + 1 :]
                        if tail:
                            info["tmpfs_fstype"] = tail[0]
    return info


SHARED = (
    f"SECRET_WORDS = {SECRET_WORDS!r}\n\n\n"
    + "".join(
        inspect.getsource(function)
        for function in (
            conv_state_layers,
            model_context_length,
            checkpoint_dtype,
            model_facts,
            image_environment,
            nvidia_gpus,
            nvlink_matrix_peers,
            gpu_inventory,
            driver_identity,
            host_memory_facts,
        )
    )
    + """
import json, subprocess, sys
from pathlib import Path


def command(args):
    result = subprocess.run(args, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError("Inspection failed: " + args[0])
    return result.stdout


inputs = json.load(sys.stdin)
"""
)
