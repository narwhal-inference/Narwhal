"""Launcher interface and capability ABCs implemented by engine backends."""

from __future__ import annotations

import subprocess
import sys
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any, ClassVar, cast

if TYPE_CHECKING:
    from ...backends import EngineBackend
    from ..attestation_contract.capture import Capture, CaptureContext
    from ..attestation_contract.document import AttestationContext, AttestationEvidence
    from .check import CheckContext
    from .settings import LaunchSettings


@dataclass(frozen=True)
class LiveProbe:
    """Optional live HTTP probe checks beyond health, version, and served model."""

    process_start: Callable[[str], float] | None
    completion: bool


class EngineLauncher(ABC):
    """Launch, runtime check, and attestation interface for an engine backend."""

    runtime_script: ClassVar[Path]
    side_channel: ClassVar[str]
    api_key_env: ClassVar[str]
    image_packages: ClassVar[str]
    environment_prefixes: ClassVar[tuple[str, ...]]
    managed_environment: ClassVar[frozenset[str]]
    launch_settings: ClassVar[LaunchSettings]
    check_summary: ClassVar[str]
    prefix_cache_name: ClassVar[str]
    probe_reader: ClassVar[ModuleType]
    pod_inspections: ClassVar[ModuleType | None] = None
    launch_varying_flags: ClassVar[frozenset[str]]
    live_probe: ClassVar[LiveProbe]
    fleet_settings: ClassVar[frozenset[str]] = frozenset(
        {"ENGINE_BACKEND", "ENGINE_CONNECTOR", "KV_CACHE_DTYPE"}
    )
    kv_cache_dtypes: ClassVar[tuple[str, ...]]
    default_block_size: ClassVar[int | None] = None
    intra_host_environment: ClassVar[Mapping[str, str]] = {}
    # CLI flag for the NCCL rendezvous port, or None if the backend does not have one.
    nccl_port_flag: ClassVar[str | None] = None
    # CLI flag for the data-parallel RPC port, or None if the backend does not have one.
    dp_rpc_port_flag: ClassVar[str | None] = None
    # Whether multi-DP engines can publish ZMQ cache events over IPC Unix sockets.
    multi_dp_ipc_kv_events: ClassVar[bool] = True
    attestation: ClassVar[ModuleType]
    dev: ClassVar[ModuleType]

    @abstractmethod
    def validate_runtime(self, runtime: dict) -> None:
        """Validate that the engine backend can launch the runtime record."""
        ...

    @abstractmethod
    def discovered_runtime(
        self, observed: dict, setting: Callable[[str, str], str], connector: str
    ) -> dict:
        """Build a runtime record from values discovered on an engine host."""
        ...

    @abstractmethod
    def sequence_limit(self, runtime: dict) -> int:
        """Return the concurrent sequence limit configured in a runtime record."""
        ...

    def engine_sequence_limit(self, record: Mapping[str, Any]) -> int:
        """Return the aggregate concurrent sequence limit for an engine launch record."""
        return self.sequence_limit(record["runtime"])

    def parallel_role_problem(
        self, *, expert_parallel: bool, pinned: bool, label: str
    ) -> str | None:
        """Return why an engine's parallel and role-pin settings are incompatible, or None."""
        return None

    @abstractmethod
    def engine_env(
        self, host: str, side_channel_port: int, api_key: str, bind_host: str | None = None
    ) -> dict[str, str]:
        """Build environment variables configuring the engine side channel and API key."""
        ...

    @abstractmethod
    def side_channel_address(self, env: Mapping[str, str]) -> tuple[str, int]:
        """Extract the side-channel host and port from engine environment variables."""
        ...

    @abstractmethod
    def serve(
        self,
        record: dict,
        *,
        model: str,
        served_name: str,
        host: str,
        port: int,
        kv_events: dict | None,
        evict_peers: bool,
    ) -> tuple[list[str], dict]:
        """Build engine CLI arguments and the KV connector record for one launch."""
        ...

    def config_files(self, record: dict, directory: str) -> tuple[dict[str, str], list[str]]:
        """Build extra engine configuration files and the CLI flags referencing them."""
        return {}, []

    def runtime_pins(self, runtime: dict) -> dict:
        """Return backend-specific runtime values to pin in the launch plan."""
        return {}

    @abstractmethod
    def memory_fraction(self, args: list[str]) -> str | None:
        """Extract the GPU memory utilization value from engine arguments, or None."""
        ...

    @abstractmethod
    def runtime_probe(self, context: CheckContext) -> list[str]:
        """Build runtime check arguments for the engine's Python interpreter."""
        ...

    def attestation_captures(self, context: CaptureContext) -> list[Capture]:
        """Build live capture steps for the engine's attestation."""
        return cast("list[Capture]", self.attestation.attestation_captures(context))

    @abstractmethod
    def transfer_package(self, plan: dict) -> str | None:
        """Return the pinned KV transfer package name from a launch plan, or None."""
        ...

    def attestation_evidence(self, context: AttestationContext) -> AttestationEvidence:
        """Collect backend evidence for the engine's attestation document."""
        return cast("AttestationEvidence", self.attestation.attestation_evidence(context))

    def dev_runtime(self, template: dict, model_dir: Path, memory_fraction: float) -> dict:
        """Build a runtime record for an engine in a local development fleet."""
        return cast(dict, self.dev.runtime(template, model_dir, memory_fraction))

    def check_dev_imports(self, runtime: dict) -> None:
        """Verify that required engine packages import on the workstation."""
        self.dev.check_imports()

    def check_dev_files(self, runtime: dict) -> None:
        """Verify local files required by an engine in a development fleet."""
        return None

    def colocated_roll_problem(self, host_id: str, record: Mapping[str, Any]) -> str:
        """Return why a colocated launch record blocks a rolling restart, or empty string."""
        from .plan import ipc_cache_off

        runtime = record.get("runtime") or {}
        merged_env = {**(runtime.get("environment") or {}), **(record.get("environment") or {})}
        gpu_tls = (record.get("transfer") or {}).get("gpu_tls")
        visible = [dev for dev in str(merged_env.get("CUDA_VISIBLE_DEVICES", "")).split(",") if dev]
        own_gpus = record.get("gpu_ids") or []
        if (
            gpu_tls == "cuda"
            and (record.get("shared_device") is not None or len(visible) > len(own_gpus))
            and not ipc_cache_off(merged_env.get("UCX_CUDA_IPC_CACHE"))
        ):
            return (
                f"colocated engines on {host_id} keep a stopped CUDA IPC peer's GPU memory "
                "mapped while UCX_CUDA_IPC_CACHE is on; set UCX_CUDA_IPC_CACHE to n in the "
                "spec.engines.launch entry NARWHAL_ENGINE_ENV and run narwhal deploy run "
                "before rolling"
            )
        return ""


class CacheCapture(ABC):
    """Engine backend that captures the cache layout of a serving engine."""

    cache_hook: ClassVar[Path]
    native_capture: ClassVar[bool] = False

    @abstractmethod
    def capture_cache(self, run: Path, plan: dict) -> None:
        """Capture cache-layout.json from the serving engine of a checked plan."""
        ...


class TransferMeasurement(ABC):
    """Engine backend that ships a tool to measure KV transfer."""

    transfer_tool: ClassVar[Path]


class CacheMeasurement(ABC):
    """Engine backend that sizes its cache in a temporary container."""

    @abstractmethod
    def measure_cache(self, run: Path, plan: dict) -> None:
        """Size the KV cache in a temporary container and write cache-layout.json."""
        ...


class CacheRegistration(ABC):
    """Engine backend that resolves a cache layout from a capture file."""

    @abstractmethod
    def cache_layout(self, source: Path) -> str:
        """Resolve the KV cache layout name from a capture file."""
        ...


class LiveModelDimensions(ABC):
    """Engine backend that reads the model dimensions through a checked plan."""

    @abstractmethod
    def model_dimensions(self, run: Path, plan: dict) -> None:
        """Inspect model dimensions for a checked plan and write model-dimensions.json."""
        ...

    @abstractmethod
    def capture_model_dimensions(self, run: Path, out: Path) -> Path:
        """Capture model dimensions into out and return the written record path."""
        ...


class ModelFormats(ABC):
    """Engine backend that loads model files as well as model directories."""

    model_file_packages: ClassVar[str | None] = None

    @abstractmethod
    def check_model(self, runtime: dict, model: str) -> None:
        """Validate that the engine backend can load the given model path."""
        ...


def cache_capture(engine: EngineLauncher) -> CacheCapture | None:
    """Return engine as a CacheCapture instance when supported, or None."""
    return engine if isinstance(engine, CacheCapture) else None


def transfer_measurement(engine: EngineLauncher) -> TransferMeasurement | None:
    """Return engine as a TransferMeasurement instance when supported, or None."""
    return engine if isinstance(engine, TransferMeasurement) else None


def run_import_check(script: str, label: str, *, traceback_fails: bool = False) -> None:
    """Run an import check script in a fresh interpreter and raise ValueError on failure."""
    try:
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        detail = exc.stderr[-800:] if isinstance(exc, subprocess.CalledProcessError) else str(exc)
        raise ValueError(f"native {label} import failed: {detail}") from exc
    if traceback_fails and result.stderr and "Traceback" in result.stderr:
        raise ValueError(f"native {label} import reported: {result.stderr[-800:]}")


def engine_backend(name: str | None = None) -> EngineBackend:
    """Load the named engine backend, or the default backend when name is None."""
    from ...backends import DEFAULT_BACKEND, load

    return load(name or DEFAULT_BACKEND)


def launcher(name: str | None = None) -> EngineLauncher:
    """Return the EngineLauncher for the named or default engine backend."""
    return engine_backend(name).engine_launcher()


def plan_launcher(plan: Mapping) -> EngineLauncher:
    """Return the EngineLauncher for the backend named in a launch plan."""
    return launcher(plan.get("engine"))
