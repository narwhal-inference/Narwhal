"""Engine launcher for vLLM."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from types import ModuleType
from typing import Any, ClassVar

from ...deployment.launch_engine.backend import (
    CacheCapture,
    CacheMeasurement,
    CacheRegistration,
    EngineLauncher,
    LiveModelDimensions,
    LiveProbe,
    ModelFormats,
)
from ...deployment.launch_engine.check import CheckContext
from . import attestation, captures, dev, discovery, inspections, probe_reader
from . import check as runtime_check
from . import plan as policy
from .identity import parse_process_start
from .runtime import LAUNCHER


class VllmLauncher(
    EngineLauncher,
    CacheCapture,
    CacheMeasurement,
    CacheRegistration,
    LiveModelDimensions,
    ModelFormats,
):
    """Launch planning, runtime checks, and attestation captures for vLLM engines."""

    runtime_script = LAUNCHER
    cache_hook = Path(__file__).with_name("cache_capture_hook.py")
    side_channel = "NIXL"
    api_key_env = "VLLM_API_KEY"
    image_packages = discovery.IMAGE_PACKAGES
    model_file_packages = discovery.GGUF_PLUGIN
    environment_prefixes = policy.ENV_PREFIXES
    managed_environment = frozenset(policy.MANAGED_ENV)
    launch_settings = policy.SETTINGS
    kv_cache_dtypes = policy.KV_CACHE_DTYPES
    default_block_size = discovery.DEFAULT_BLOCK_SIZE
    check_summary = "Runtime identity, package pins, connector import and tokenizer passed."
    prefix_cache_name = "Prefix caching"
    launch_varying_flags = attestation.LAUNCH_VARYING_FLAGS
    dp_rpc_port_flag = policy.DP_RPC_PORT_FLAG
    multi_dp_ipc_kv_events = False
    fleet_settings = EngineLauncher.fleet_settings | discovery.FLEET_SETTINGS
    probe_reader: ClassVar[ModuleType] = probe_reader
    attestation: ClassVar[ModuleType] = attestation
    dev: ClassVar[ModuleType] = dev
    live_probe = LiveProbe(parse_process_start, completion=True)
    pod_inspections: ClassVar[ModuleType] = inspections

    def validate_runtime(self, runtime: dict) -> None:
        """Validate runtime settings for a vLLM launch."""
        policy.validate_runtime(runtime)

    def discovered_runtime(
        self, observed: dict, setting: Callable[[str, str], str], connector: str
    ) -> dict:
        """Derive vLLM runtime settings from the inspected image and model."""
        return discovery.runtime(observed, setting)

    def sequence_limit(self, runtime: dict) -> int:
        """Return the maximum concurrent sequence count from `runtime`."""
        return discovery.sequence_limit(runtime)

    def engine_sequence_limit(self, record: Mapping[str, Any]) -> int:
        """Return aggregate concurrent sequences across all data-parallel ranks."""
        dp = int(record.get("data_parallel_size", 1))
        return self.sequence_limit(record["runtime"]) * max(1, dp)

    def engine_env(
        self, host: str, side_channel_port: int, api_key: str, bind_host: str | None = None
    ) -> dict[str, str]:
        """Build environment variables for the NIXL side channel, media settings, and API key."""
        return {
            "NIXL_HOST_IP": host,
            "VLLM_NIXL_SIDE_CHANNEL_HOST": host,
            "VLLM_NIXL_SIDE_CHANNEL_PORT": str(side_channel_port),
            "VLLM_MEDIA_CONNECTOR": "http",
            "VLLM_MEDIA_URL_ALLOW_REDIRECTS": "0",
            **({self.api_key_env: api_key} if api_key else {}),
        }

    def side_channel_address(self, env: Mapping[str, str]) -> tuple[str, int]:
        """Extract the NIXL side-channel host and port from an engine environment."""
        return env["VLLM_NIXL_SIDE_CHANNEL_HOST"], int(env["VLLM_NIXL_SIDE_CHANNEL_PORT"])

    def check_model(self, runtime: dict, model: str) -> None:
        """Verify that `model` is a directory or a `.gguf` file backed by a pinned plugin."""
        if not model.endswith(".gguf"):
            if not Path(model).is_dir():
                raise ValueError("vLLM launches take a model directory or a .gguf model file")
            return
        plugin = discovery.GGUF_PLUGIN
        if not runtime["expected_packages"].get(plugin):
            raise ValueError(f"GGUF launch requires a pinned {plugin} package")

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
        """Build serving CLI arguments and NIXL connector configuration for a vLLM engine."""
        return policy.serve_args(
            record,
            model=model,
            served_name=served_name,
            host=host,
            port=port,
            kv_events=kv_events,
            evict_peers=evict_peers,
        )

    def runtime_pins(self, runtime: dict) -> dict:
        """Return pinned GGUF plugin SHA-256 digests from `runtime`."""
        return policy.runtime_pins(runtime)

    def memory_fraction(self, args: list[str]) -> str | None:
        """Extract `--gpu-memory-utilization` from the serving arguments, if present."""
        return policy.memory_fraction(args)

    def runtime_probe(self, context: CheckContext) -> list[str]:
        """Build the Python command arguments for the vLLM runtime check."""
        return runtime_check.probe(context)

    def measure_cache(self, run: Path, plan: dict) -> None:
        """Run a temporary sizing container to record `cache-layout.json`."""
        captures.measure_cache(run, plan)

    def capture_cache(self, run: Path, plan: dict) -> None:
        """Copy and validate `cache-layout.json` from the running engine container."""
        captures.capture_cache(run, plan)

    def model_dimensions(self, run: Path, plan: dict) -> None:
        """Record model contract dimensions resolved by the engine image."""
        captures.model_dimensions(run, plan)

    def cache_layout(self, source: Path) -> str:
        """Extract the common `kv_cache_layout` name from `source`."""
        return captures.resolved_layout(source)

    def capture_model_dimensions(self, run: Path, out: Path) -> Path:
        """Inspect and record live model contract dimensions, then return the capture path."""
        return attestation.capture_model_dimensions(run, out)

    def transfer_package(self, plan: dict) -> str | None:
        """Return `'nixl'` or `'nixl-rocm'` when pinned in `plan['expected_packages']`."""
        return attestation.nixl_package(plan)

    def check_dev_files(self, runtime: dict) -> None:
        """Verify the local GGUF plugin installation against pinned digests in `runtime`."""
        dev.check_plugin(runtime)
