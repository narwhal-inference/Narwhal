"""Engine launcher for SGLang."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from types import ModuleType
from typing import Any, ClassVar

from ...deployment.launch_engine.backend import (
    EngineLauncher,
    LiveProbe,
    TransferMeasurement,
)
from ...deployment.launch_engine.check import CheckContext, launcher_probe
from . import attestation, dev, discovery, probe_reader
from . import plan as policy
from .runtime import API_KEY_ENV, BOOTSTRAP_PORT_ENV, LAUNCHER

BOOTSTRAP_HOST_ENV = "NARWHAL_SGLANG_BOOTSTRAP_HOST"


class SglangLauncher(EngineLauncher, TransferMeasurement):
    """Launch planning, runtime checks, and attestation captures for SGLang engines."""

    runtime_script = LAUNCHER
    transfer_tool = Path(__file__).with_name("transfer_measure.py")
    side_channel = "bootstrap"
    api_key_env = API_KEY_ENV
    image_packages = discovery.IMAGE_PACKAGES
    environment_prefixes = policy.ENV_PREFIXES
    managed_environment = frozenset(policy.MANAGED_ENV)
    launch_settings = policy.SETTINGS
    kv_cache_dtypes = policy.KV_CACHE_DTYPES
    check_summary = "Runtime identity, package pins and server arguments passed."
    prefix_cache_name = "The radix cache"
    launch_varying_flags = attestation.LAUNCH_VARYING_FLAGS
    intra_host_environment = policy.INTRA_HOST_ENV
    nccl_port_flag = policy.NCCL_PORT_FLAG
    probe_reader: ClassVar[ModuleType] = probe_reader
    attestation: ClassVar[ModuleType] = attestation
    dev: ClassVar[ModuleType] = dev
    live_probe = LiveProbe(None, completion=False)

    def validate_runtime(self, runtime: dict) -> None:
        """Validate runtime settings for an SGLang launch."""
        policy.validate_runtime(runtime)

    def discovered_runtime(
        self, observed: dict, setting: Callable[[str, str], str], connector: str
    ) -> dict:
        """Derive SGLang runtime settings from the inspected image and model."""
        return discovery.runtime(observed, setting, connector)

    def sequence_limit(self, runtime: dict) -> int:
        """Return the maximum concurrent request count from `runtime`."""
        return discovery.sequence_limit(runtime)

    def parallel_role_problem(
        self, *, expert_parallel: bool, pinned: bool, label: str
    ) -> str | None:
        """Reject unpinned expert-parallel SGLang engines because SGLang 1.0 forbids role switch."""
        return policy.expert_parallel_pin_problem(
            expert_parallel=expert_parallel, pinned=pinned, label=label
        )

    def engine_env(
        self, host: str, side_channel_port: int, api_key: str, bind_host: str | None = None
    ) -> dict[str, str]:
        """Build environment variables for the SGLang bootstrap endpoint and engine API key."""
        bootstrap = host if bind_host in (None, "0.0.0.0", "::") else bind_host
        return {
            BOOTSTRAP_HOST_ENV: bootstrap,
            BOOTSTRAP_PORT_ENV: str(side_channel_port),
            "SGLANG_HOST_IP": host,
            "SGLANG_DISAGGREGATION_BOOTSTRAP_TIMEOUT": str(policy.BOOTSTRAP_TIMEOUT_S),
            **({self.api_key_env: api_key} if api_key else {}),
        }

    def side_channel_address(self, env: Mapping[str, str]) -> tuple[str, int]:
        """Extract the bootstrap host and port from an engine environment."""
        return env[BOOTSTRAP_HOST_ENV], int(env[BOOTSTRAP_PORT_ENV])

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
        """Build serving CLI arguments and transfer metadata for an SGLang engine."""
        return policy.serve_args(
            record, model=model, served_name=served_name, host=host, port=port, kv_events=kv_events
        )

    def memory_fraction(self, args: list[str]) -> str | None:
        """Extract `--mem-fraction-static` from the serving arguments, if present."""
        return policy.memory_fraction(args)

    def runtime_probe(self, context: CheckContext) -> list[str]:
        """Build the Python command arguments for the SGLang runtime check."""
        return launcher_probe(context)

    def transfer_package(self, plan: dict) -> str | None:
        """Return the pinned transfer package name from `plan`, or None."""
        return policy.transfer_package(
            plan["connector"]["transfer_backend"], plan["expected_packages"]
        )

    def colocated_roll_problem(self, host_id: str, record: Mapping[str, Any]) -> str:
        """Return the reason a colocated launch blocks single-engine rolling, or `""`."""
        runtime = record.get("runtime") or {}
        merged_env = {**(runtime.get("environment") or {}), **(record.get("environment") or {})}
        if (
            merged_env.get("MOONCAKE_PROTOCOL") == "nvlink_intra"
            or merged_env.get("MC_INTRANODE_NVLINK") == "1"
        ):
            return (
                f"colocated SGLang engines on {host_id} keep a stopped peer's GPU memory mapped "
                "under Mooncake nvlink_intra; set MOONCAKE_PROTOCOL to tcp in the "
                "spec.engines.launch entry NARWHAL_ENGINE_ENV and run narwhal deploy run "
                "before rolling"
            )
        return ""
