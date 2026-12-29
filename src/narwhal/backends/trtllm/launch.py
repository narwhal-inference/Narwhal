"""Engine launcher for TensorRT-LLM."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from types import ModuleType
from typing import ClassVar

from ...deployment.launch_engine.backend import CacheCapture, EngineLauncher, LiveProbe
from ...deployment.launch_engine.check import CheckContext, launcher_probe
from . import attestation, captures, dev, discovery, probe_reader
from . import plan as policy
from .runtime import API_KEY_ENV, LAUNCHER

SIDE_CHANNEL_HOST_ENV = "NARWHAL_TRTLLM_TRANSFER_HOST"
SIDE_CHANNEL_PORT_ENV = "NARWHAL_TRTLLM_TRANSFER_PORT"


class TrtllmLauncher(EngineLauncher, CacheCapture):
    """Launch planning, runtime checks, and attestation captures for TensorRT-LLM engines."""

    runtime_script = LAUNCHER
    cache_hook = Path(__file__).with_name("cache_capture_hook.py")
    native_capture = True
    side_channel = "transfer"
    api_key_env = API_KEY_ENV
    image_packages = discovery.IMAGE_PACKAGES
    environment_prefixes = policy.ENV_PREFIXES
    managed_environment = frozenset(policy.MANAGED_ENV)
    launch_settings = policy.SETTINGS
    kv_cache_dtypes = policy.KV_CACHE_DTYPES
    check_summary = "Runtime identity, package pins and server configuration passed."
    prefix_cache_name = "KV block reuse"
    launch_varying_flags = attestation.LAUNCH_VARYING_FLAGS
    probe_reader: ClassVar[ModuleType] = probe_reader
    attestation: ClassVar[ModuleType] = attestation
    dev: ClassVar[ModuleType] = dev
    live_probe = LiveProbe(None, completion=True)

    def validate_runtime(self, runtime: dict) -> None:
        """Validate runtime settings for a TensorRT-LLM launch."""
        policy.validate_runtime(runtime)

    def discovered_runtime(
        self, observed: dict, setting: Callable[[str, str], str], connector: str
    ) -> dict:
        """Derive TensorRT-LLM runtime settings from the inspected image and model."""
        return discovery.runtime(observed, setting, connector)

    def sequence_limit(self, runtime: dict) -> int:
        """Return the configured maximum batch size from `runtime`."""
        return discovery.sequence_limit(runtime)

    def engine_env(
        self, host: str, side_channel_port: int, api_key: str, bind_host: str | None = None
    ) -> dict[str, str]:
        """Build environment variables for the TensorRT-LLM transfer endpoint and API key."""
        return {
            SIDE_CHANNEL_HOST_ENV: host,
            SIDE_CHANNEL_PORT_ENV: str(side_channel_port),
            **({self.api_key_env: api_key} if api_key else {}),
        }

    def side_channel_address(self, env: Mapping[str, str]) -> tuple[str, int]:
        """Extract the KV transfer host and port from an engine environment."""
        return env[SIDE_CHANNEL_HOST_ENV], int(env[SIDE_CHANNEL_PORT_ENV])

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
        """Build serving CLI arguments and transfer metadata for a TensorRT-LLM engine."""
        args = policy.serve_args(record, model=model, served_name=served_name, host=host, port=port)
        return args, policy.transfer(record["runtime"])

    def config_files(self, record: dict, directory: str) -> tuple[dict[str, str], list[str]]:
        """Render `engine.json` and return it alongside the `--config` CLI arguments."""
        return policy.config_files(record, directory)

    def memory_fraction(self, args: list[str]) -> str | None:
        """Extract `--free_gpu_memory_fraction` from the serving arguments, if present."""
        return policy.memory_fraction(args)

    def runtime_probe(self, context: CheckContext) -> list[str]:
        """Build the Python command arguments for the TensorRT-LLM runtime check."""
        return launcher_probe(context)

    def capture_cache(self, run: Path, plan: dict) -> None:
        """Collect the serving engine's KV cache layout into `cache-layout.json`."""
        captures.capture_cache(run, plan)

    def transfer_package(self, plan: dict) -> str | None:
        """Return `'tensorrt_llm'` when pinned in `plan['expected_packages']`, or None."""
        return "tensorrt_llm" if plan["expected_packages"].get("tensorrt_llm") else None
