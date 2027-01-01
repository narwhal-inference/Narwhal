"""Host-RAM warm-standby configuration parsing, RAM headroom checks, and cache constants."""

from __future__ import annotations

import os
import posixpath
import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .fleet_resource.patterns import DOT_SEGMENT, HOST_PATH_REFUSED, NORMALIZED, QUANTITY

ENABLED_ENV = "NARWHAL_WARM_STANDBY_ENABLED"
SIZE_LIMIT_ENV = "NARWHAL_WARM_STANDBY_SIZE_LIMIT"
RESERVE_GIB_ENV = "NARWHAL_WARM_STANDBY_MIN_HOST_RAM_RESERVE_GIB"
TMPFS_PATH_ENV = "NARWHAL_WARM_STANDBY_TMPFS_PATH"

VARIABLES = (ENABLED_ENV, SIZE_LIMIT_ENV, RESERVE_GIB_ENV, TMPFS_PATH_ENV)

DEFAULT_MIN_HOST_RAM_RESERVE_GIB = 32
MAX_HOST_RAM_RESERVE_GIB = 1_048_576
WARM_STANDBY_VOLUME = "warm-standby"
WARM_STANDBY_MOUNT = "/narwhal-warm-standby"
WARM_STANDBY_MODEL_SUBDIR = "model"
WARM_STANDBY_MANIFEST = "manifest.json"
WARM_STANDBY_POD_ENV = "NARWHAL_WARM_STANDBY"

_GIB = 1024**3
_QUANTITY_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)(k|[MGTPE]|[KMGTPE]i)?$")
_UNIT_SCALE: dict[str, int] = {
    "": 1,
    "k": 1000,
    "M": 1000**2,
    "G": 1000**3,
    "T": 1000**4,
    "P": 1000**5,
    "E": 1000**6,
    "Ki": 1024,
    "Mi": 1024**2,
    "Gi": 1024**3,
    "Ti": 1024**4,
    "Pi": 1024**5,
    "Ei": 1024**6,
}
_MEM_AVAILABLE_RE = re.compile(r"^MemAvailable:\s+([0-9]+)\s+kB$", re.MULTILINE)


@dataclass(frozen=True)
class WarmStandbySettings:
    """Validated host-RAM warm-standby cache limits and mount settings."""

    enabled: bool
    size_limit: str
    size_limit_bytes: int
    min_host_ram_reserve_gib: int = DEFAULT_MIN_HOST_RAM_RESERVE_GIB
    tmpfs_path: str = ""

    @property
    def min_host_ram_reserve_bytes(self) -> int:
        """Minimum free host RAM reserve in bytes."""
        return self.min_host_ram_reserve_gib * _GIB


@dataclass(frozen=True)
class HostRamObservation:
    """Observed host memory headroom and optional tmpfs mount capacity."""

    host: str
    mem_available_bytes: int
    tmpfs_total_bytes: int | None = None
    tmpfs_available_bytes: int | None = None
    tmpfs_fstype: str | None = None
    checkpoint_bytes: int | None = None


def parse_quantity_bytes(value: str, field_name: str = "spec.engines.warmStandby.sizeLimit") -> int:
    """Parse a positive Kubernetes memory quantity string into bytes."""
    if not isinstance(value, str) or not re.fullmatch(QUANTITY, value):
        raise ValueError(f"{field_name}: {value!r} is not a valid memory quantity, such as 96Gi")
    match = _QUANTITY_RE.fullmatch(value)
    if match is None:
        raise ValueError(f"{field_name}: {value!r} is not a valid memory quantity, such as 96Gi")
    try:
        amount = Decimal(match[1])
    except InvalidOperation:
        raise ValueError(f"{field_name}: {value!r} is not a valid memory quantity") from None
    scale = _UNIT_SCALE[match[2] or ""]
    total = int(amount * scale)
    if total <= 0:
        raise ValueError(f"{field_name}: memory quantity must be positive, got {value!r}")
    return total


def validate_tmpfs_path(path: str, field_name: str = "spec.engines.warmStandby.tmpfsPath") -> str:
    """Validate that `path` is a normalized absolute non-system path on a host."""
    if not isinstance(path, str) or not re.fullmatch(NORMALIZED, path):
        raise ValueError(f"{field_name}: {path!r} must be a normalized absolute path")
    if re.search(DOT_SEGMENT, path):
        raise ValueError(f"{field_name}: {path!r} must not contain . or .. segments")
    if refused := re.search(HOST_PATH_REFUSED, path):
        directory = refused.group(0).rstrip("/")
        raise ValueError(
            f"{field_name}: {path} lies inside system directory {directory}; "
            "use a dedicated mount path such as /mnt/narwhal-warm-standby"
        )
    if ":" in path or "," in path:
        raise ValueError(f"{field_name}: {path!r} must not contain ':' or ','")
    return path


def cache_model_dir(tmpfs_path: str) -> str:
    """Return the model subdirectory beneath a warm-standby tmpfs mountpoint."""
    return posixpath.join(tmpfs_path.rstrip("/"), WARM_STANDBY_MODEL_SUBDIR)


def cache_manifest_path(tmpfs_path: str) -> str:
    """Return the manifest JSON path beneath a warm-standby tmpfs mountpoint."""
    return posixpath.join(tmpfs_path.rstrip("/"), WARM_STANDBY_MANIFEST)


def from_env(env: Mapping[str, str]) -> WarmStandbySettings | None:
    """Parse warm-standby settings from deployment environment variables, or return None."""
    raw_enabled = env.get(ENABLED_ENV, "").strip().lower()
    if raw_enabled in ("", "false"):
        return None
    if raw_enabled != "true":
        raise ValueError(f"{ENABLED_ENV}: expected true or false, got {env.get(ENABLED_ENV)!r}")
    size_limit = env.get(SIZE_LIMIT_ENV, "").strip()
    if not size_limit:
        raise ValueError(
            "spec.engines.warmStandby.sizeLimit is required when warmStandby.enabled is true"
        )
    size_limit_bytes = parse_quantity_bytes(size_limit)
    raw_reserve = env.get(RESERVE_GIB_ENV, "").strip()
    if raw_reserve:
        if not raw_reserve.isdecimal():
            raise ValueError(
                f"spec.engines.warmStandby.minHostRamReserveGib: expected integer GiB, "
                f"got {raw_reserve!r}"
            )
        reserve_gib = int(raw_reserve)
        if not 1 <= reserve_gib <= MAX_HOST_RAM_RESERVE_GIB:
            raise ValueError(
                f"spec.engines.warmStandby.minHostRamReserveGib must lie from 1 to "
                f"{MAX_HOST_RAM_RESERVE_GIB}"
            )
    else:
        reserve_gib = DEFAULT_MIN_HOST_RAM_RESERVE_GIB
    tmpfs_path = env.get(TMPFS_PATH_ENV, "").strip()
    if tmpfs_path:
        validate_tmpfs_path(tmpfs_path)
    return WarmStandbySettings(
        enabled=True,
        size_limit=size_limit,
        size_limit_bytes=size_limit_bytes,
        min_host_ram_reserve_gib=reserve_gib,
        tmpfs_path=tmpfs_path,
    )


def parse_meminfo_available_bytes(meminfo: str) -> int:
    """Extract `MemAvailable` in bytes from `/proc/meminfo` text."""
    match = _MEM_AVAILABLE_RE.search(meminfo)
    if match is None:
        raise ValueError("/proc/meminfo does not report MemAvailable")
    return int(match[1]) * 1024


def observe_local_host_memory(host: str, tmpfs_path: str = "") -> HostRamObservation:
    """Read local `/proc/meminfo` and optional `tmpfs` mount statistics into an observation."""
    mem_available = parse_meminfo_available_bytes(Path("/proc/meminfo").read_text(encoding="utf-8"))
    total_bytes: int | None = None
    avail_bytes: int | None = None
    fstype: str | None = None
    if tmpfs_path:
        target = Path(tmpfs_path)
        probe_target = target if target.exists() else target.parent
        if probe_target.exists():
            statvfs = os.statvfs(probe_target)
            total_bytes = statvfs.f_blocks * statvfs.f_frsize
            avail_bytes = statvfs.f_bavail * statvfs.f_frsize
            fstype = _mount_fstype(str(probe_target.resolve()))
    return HostRamObservation(
        host=host,
        mem_available_bytes=mem_available,
        tmpfs_total_bytes=total_bytes,
        tmpfs_available_bytes=avail_bytes,
        tmpfs_fstype=fstype,
    )


def _mount_fstype(resolved_path: str) -> str | None:
    """Find the filesystem type of the longest mount-point prefix matching `resolved_path`."""
    try:
        mountinfo = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
    except OSError:
        return None
    best_len = -1
    best_type: str | None = None
    for line in mountinfo.splitlines():
        fields = line.split()
        if "-" not in fields[6:]:
            continue
        mount_point = fields[4]
        if (
            resolved_path == mount_point or resolved_path.startswith(mount_point.rstrip("/") + "/")
        ) and len(mount_point) > best_len:
            best_len = len(mount_point)
            tail = fields[fields.index("-", 6) + 1 :]
            best_type = tail[0] if tail else None
    return best_type


def _fmt_gib(num_bytes: int) -> str:
    return f"{num_bytes / _GIB:.1f} GiB"


def validate_host_ram_headroom(
    settings: WarmStandbySettings,
    observation: HostRamObservation,
    *,
    require_tmpfs: bool = False,
    pods_on_node: int = 1,
) -> None:
    """Refuse to cache shards when free host RAM or tmpfs capacity violates warm-standby limits."""
    host = observation.host
    if (
        observation.checkpoint_bytes is not None
        and observation.checkpoint_bytes > settings.size_limit_bytes
    ):
        raise ValueError(
            f"{host}: checkpoint size ({_fmt_gib(observation.checkpoint_bytes)}) exceeds "
            f"spec.engines.warmStandby.sizeLimit ({settings.size_limit})"
        )
    copies = 1 if settings.tmpfs_path else max(1, pods_on_node)
    required_cache = settings.size_limit_bytes * copies
    reserve = settings.min_host_ram_reserve_bytes
    if observation.mem_available_bytes - required_cache < reserve:
        allocation = (
            f"{copies} x spec.engines.warmStandby.sizeLimit "
            f"({settings.size_limit}, {_fmt_gib(required_cache)})"
            if copies > 1
            else f"spec.engines.warmStandby.sizeLimit ({settings.size_limit})"
        )
        raise ValueError(
            f"{host}: host MemAvailable ({_fmt_gib(observation.mem_available_bytes)}) cannot pin "
            f"{allocation} while keeping minHostRamReserveGib "
            f"({settings.min_host_ram_reserve_gib} GiB) free for the OS and secondary workloads"
        )
    if require_tmpfs:
        if observation.tmpfs_fstype is not None and observation.tmpfs_fstype != "tmpfs":
            raise ValueError(
                f"{host}: spec.engines.warmStandby.tmpfsPath ({settings.tmpfs_path}) is mounted "
                f"on {observation.tmpfs_fstype}, not tmpfs"
            )
        if observation.tmpfs_total_bytes is None:
            raise ValueError(
                f"{host}: spec.engines.warmStandby.tmpfsPath ({settings.tmpfs_path}) capacity "
                "could not be read on a mounted tmpfs filesystem"
            )
        needed_tmpfs = max(observation.checkpoint_bytes or 0, required_cache)
        if observation.tmpfs_total_bytes < needed_tmpfs:
            raise ValueError(
                f"{host}: tmpfs capacity ({_fmt_gib(observation.tmpfs_total_bytes)}) at "
                f"{settings.tmpfs_path} is below required cache size ({_fmt_gib(needed_tmpfs)})"
            )
        if (
            observation.tmpfs_available_bytes is not None
            and observation.checkpoint_bytes is not None
            and observation.tmpfs_available_bytes < observation.checkpoint_bytes
        ):
            raise ValueError(
                f"{host}: tmpfs available space ({_fmt_gib(observation.tmpfs_available_bytes)}) "
                f"at {settings.tmpfs_path} is below checkpoint size "
                f"({_fmt_gib(observation.checkpoint_bytes)})"
            )


def observation_from_probe(
    host: str,
    probe: Mapping[str, object],
    *,
    fallback_mem_bytes: int | None = None,
    checkpoint_bytes: int | None = None,
) -> HostRamObservation:
    """Build a `HostRamObservation` from a discovery probe payload and optional fallback memory."""
    raw_mem = probe.get("mem_available_bytes")
    if isinstance(raw_mem, int) and not isinstance(raw_mem, bool) and raw_mem > 0:
        mem_available = raw_mem
    elif fallback_mem_bytes is not None and fallback_mem_bytes > 0:
        mem_available = fallback_mem_bytes
    else:
        raise ValueError(
            f"{host}: discovery did not report host MemAvailable for warmStandby validation"
        )
    raw_total = probe.get("tmpfs_total_bytes")
    raw_avail = probe.get("tmpfs_available_bytes")
    raw_fstype = probe.get("tmpfs_fstype")
    return HostRamObservation(
        host=host,
        mem_available_bytes=mem_available,
        tmpfs_total_bytes=(
            raw_total if isinstance(raw_total, int) and not isinstance(raw_total, bool) else None
        ),
        tmpfs_available_bytes=(
            raw_avail if isinstance(raw_avail, int) and not isinstance(raw_avail, bool) else None
        ),
        tmpfs_fstype=str(raw_fstype) if isinstance(raw_fstype, str) and raw_fstype else None,
        checkpoint_bytes=checkpoint_bytes,
    )
