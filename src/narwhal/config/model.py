"""Fleet configuration dataclasses for engines, attestation contracts, and hardware."""

from __future__ import annotations

import math
import os
from collections.abc import Collection
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..backends import DEFAULT_BACKEND
from ..backends import load as load_backend
from ..contracts import canonical_digest
from ..scheduling.autoscaling import AutoscalingConfig
from ..scheduling.control import SLO, Thresholds
from ..serving.policy import ServingPolicy
from ..types import Role


@dataclass(frozen=True)
class EngineSpec:
    """Fleet engine entry with ID, URL, role, pin, attestation endpoint, node, and hardware."""

    iid: str
    url: str
    role: Role = Role.DECODE
    pin: bool = False
    attestation_url: str = ""
    shared_device: SharedDeviceAllocation | None = None
    node: str = ""
    hardware: HardwareSpec | None = None
    backfill: bool = False


@dataclass(frozen=True)
class SharedDeviceAllocation:
    """Fractional GPU memory and device allowance for an engine sharing a GPU."""

    group: str
    gpu_uuid: str
    device_allowance: float
    gpu_memory_utilization: float


@dataclass(frozen=True)
class EngineContract:
    """Build, model layout, and KV transfer fields that every engine must attest."""

    engine_version: str = ""
    image_digest: str = ""
    transfer_version: str = ""
    connector_version: int = 0
    model_architecture: str = ""
    model_dtype: str = ""
    kv_heads: int = 0
    head_size: int = 0
    hidden_layers: int = 0
    attention_backend: str = ""
    kv_cache_dtype: str = ""
    cross_layers_blocks: bool | None = None
    hybrid_kv_cache_manager: bool | None = None
    connector: str = ""
    kv_role: str = ""
    transfer_mode: str = ""
    speculative_config: str = ""
    speculative_cache_compatible: bool | None = None
    enforce_handshake_compat: bool | None = True
    dp_size: int = 0
    ep_size: int = 0
    dwdp: bool | None = None
    mla: bool | None = None

    def fields(self) -> dict[str, str | int | bool | None]:
        """Return all contract fields as a dictionary keyed by field name."""
        return asdict(self)

    def fingerprint(self) -> str:
        """Return a 16-hex-character digest of the contract fields."""
        data = self.fields()
        if data.get("speculative_cache_compatible") is None:
            data.pop("speculative_cache_compatible", None)
        if not data.get("dp_size"):
            data.pop("dp_size", None)
        if not data.get("ep_size"):
            data.pop("ep_size", None)
        if data.get("dwdp") is None:
            data.pop("dwdp", None)
        if not data.get("mla"):
            data.pop("mla", None)
        return canonical_digest(data)[7:23]

    def residency_fingerprint(self) -> str:
        """Return a parallel-shape-neutral digest for KV prefix-residency namespaces."""
        data = self.fields()
        if data.get("speculative_cache_compatible") is None:
            data.pop("speculative_cache_compatible", None)
        for key in ("dp_size", "ep_size", "dwdp"):
            data.pop(key, None)
        if not data.get("mla"):
            data.pop("mla", None)
        return canonical_digest(data)[7:23]

    def missing(self, attested: Collection[str] | None = None) -> list[str]:
        """Return sorted names of unset optional fields attested by the backend."""
        optional = {
            "transfer_version",
            "connector_version",
            "model_architecture",
            "model_dtype",
            "kv_heads",
            "head_size",
            "hidden_layers",
            "attention_backend",
            "kv_cache_dtype",
            "cross_layers_blocks",
            "hybrid_kv_cache_manager",
            "kv_role",
            "transfer_mode",
            "speculative_config",
        }
        fields = self.fields()
        return sorted(
            key
            for key in optional
            if (attested is None or key in attested)
            and (
                fields[key] is None
                or fields[key] == ""
                or (not isinstance(fields[key], bool) and fields[key] == 0)
            )
        )


CONTRACT_INT_FIELDS = (
    "connector_version",
    "kv_heads",
    "head_size",
    "hidden_layers",
    "dp_size",
    "ep_size",
)
CONTRACT_LAYOUT_FLAGS = ("cross_layers_blocks", "hybrid_kv_cache_manager")


def attested_contract_fields(backend: str) -> frozenset[str] | None:
    """Return the contract field names attested by `backend`, or None if unknown."""
    try:
        return load_backend(backend).identity.contract_fields
    except ValueError:
        return None


def checks_handshake(attested: Collection[str] | None) -> bool:
    """Return True when the backend attests `enforce_handshake_compat`."""
    return attested is None or "enforce_handshake_compat" in attested


@dataclass(frozen=True)
class HardwareSpec:
    """Accelerator model, per-engine accelerator count, and parallel layout degrees."""

    accelerator: str
    accelerators_per_engine: int
    tensor_parallel: int
    data_parallel: int = 1
    expert_parallel: bool = False
    dwdp: bool = False
    dcp_size: int = 1

    @property
    def parallel_ranks(self) -> int:
        """Total parallel ranks per engine (`data_parallel * tensor_parallel`)."""
        return self.data_parallel * self.tensor_parallel

    def fields(self) -> dict[str, str | int | bool]:
        """Return hardware specification fields as a dictionary."""
        out: dict[str, str | int | bool] = {
            "accelerator": self.accelerator,
            "accelerators_per_engine": self.accelerators_per_engine,
            "tensor_parallel": self.tensor_parallel,
        }
        if self.data_parallel != 1:
            out["data_parallel"] = self.data_parallel
        if self.expert_parallel:
            out["expert_parallel"] = True
        if self.dwdp:
            out["dwdp"] = True
        if self.dcp_size != 1:
            out["dcp_size"] = self.dcp_size
        return out


@dataclass(frozen=True)
class WarmStandbyConfig:
    """Host-RAM checkpoint prestaging settings for warm engine cordon and restore."""

    enabled: bool = False
    size_limit: str = ""
    min_host_ram_reserve_gib: int = 32
    tmpfs_path: str = ""

    def fields(self) -> dict[str, str | int | bool]:
        """Return warm-standby fields as a dictionary."""
        out: dict[str, str | int | bool] = {
            "enabled": self.enabled,
            "min_host_ram_reserve_gib": self.min_host_ram_reserve_gib,
        }
        if self.size_limit:
            out["size_limit"] = self.size_limit
        if self.tmpfs_path:
            out["tmpfs_path"] = self.tmpfs_path
        return out


@dataclass(frozen=True)
class ProfileValidationPolicy:
    """Maximum decode fit and cross-validation MAPE values accepted for engine profiles."""

    max_decode_fit_mape: float = 0.05
    max_decode_cv_mape: float = 0.13

    def __post_init__(self) -> None:
        for name in ("max_decode_fit_mape", "max_decode_cv_mape"):
            value = getattr(self, name)
            if not math.isfinite(value):
                raise ValueError(f"{name} must be finite, got {value}")


@dataclass
class FleetConfig:
    """Router fleet configuration covering model, engines, SLO targets, and runtime policies."""

    model: str
    engines: list[EngineSpec]
    slo: SLO
    thresholds: Thresholds = field(default_factory=Thresholds)
    monitor_interval_s: float = 1.0
    monitor_failure_limit: int = 5
    advisory: bool = False
    reactive_window_s: float = 120.0
    reactive_evidence_span_s: float = 60.0
    reactive_evidence_max_span_s: float = 120.0
    reactive_evidence_min_arrivals: int = 10
    reactive_demand_rise_tolerance: float = 0.25
    reactive_confirmations: int = 2
    reactive_utilization: float = 0.8
    reactive_min_arrivals: int = 10
    reactive_demand_floor: float = 0.5
    reactive_movement_margin: float = 0.05
    reactive_step_s: float = 5.0
    reactive_decode_correction_min: float = 0.5
    reactive_decode_correction_max: float = 2.0
    reactive_decode_correction_alpha: float = 0.2
    reactive_decode_correction_min_samples: int = 8
    reactive_prefill_correction_min: float = 1.0
    reactive_prefill_correction_max: float = 2.0
    reactive_prefill_correction_alpha: float = 0.2
    reactive_prefill_correction_min_samples: int = 8
    reactive_decode_recovery: bool = False
    eject_after: int = 3
    readmit_every: int = 10
    liveness_every: int = 10
    liveness_misses: int = 2
    engine_restart_policy: str = "individual"
    tokenize_timeout_s: float = 2.0
    max_connections: int = 768
    serving: ServingPolicy = field(default_factory=ServingPolicy)
    control_connections: int = 0
    pool_timeout_s: float = 5.0
    connect_timeout_s: float = 10.0
    health_timeout_s: float = 5.0
    flip_history: int = 1000
    graceful_timeout_s: float = 30.0
    profiles_path: Path = Path("runs/profiles.json")
    request_timeout_s: float = 600.0
    prefill_timeout_s: float = 120.0
    chars_per_token: float = 3.8
    tokenize: bool = True
    engine_api_key_env: str = ""
    decode_read_timeout_s: float = 10.0
    first_token_timeout_s: float = 2.5
    first_token_calibration_path: Path | None = None
    attestation_key_path: Path | None = None
    failure_quarantine_s: float = 0.0
    admission: str = "predictive"
    admission_margin: float = 0.0
    health_window_s: float = 30.0
    health_drift_band: float = 2.0
    health_min_samples: int = 3
    health_probation_windows: int = 3
    health_evict_windows: int = 5
    health_recovery_windows: int = 3
    health_probation_penalty_s: float = 1.5
    health_relative_band: float = 1.5
    state_path: Path = Path("runs/state.json")
    resume: bool = False
    min_prefill: int = 1
    min_decode: int = 1
    opening_prefill: int = 0
    backend: str = DEFAULT_BACKEND
    connector: str = ""
    dialect: str = ""
    engine_contract: EngineContract | None = None
    hardware: HardwareSpec | None = None
    autoscaling: AutoscalingConfig | None = None
    warm_standby: WarmStandbyConfig | None = None
    profile_validation: ProfileValidationPolicy = field(default_factory=ProfileValidationPolicy)
    source_sha256: str = field(default="", compare=False, repr=False)

    def __post_init__(self) -> None:
        problems = [
            f"{name} must be finite, got {getattr(self, name)}"
            for name in _FINITE_FLOAT_FIELDS
            if not math.isfinite(getattr(self, name))
        ]
        if problems:
            raise ValueError("; ".join(problems))
        try:
            backend = load_backend(self.backend)
        except ValueError:
            return
        self.connector = self.connector or backend.default_connector
        self.dialect = self.dialect or backend.dialect.name

    def attested_fields(self) -> frozenset[str] | None:
        """Return the contract field names attested by the configured backend."""
        return attested_contract_fields(self.backend)

    def contract_missing(self) -> list[str] | None:
        """Return unset attested fields on `engine_contract`, or None when unconfigured."""
        if self.engine_contract is None:
            return None
        return self.engine_contract.missing(self.attested_fields())

    def engine_hardware(self, engine: EngineSpec | str) -> HardwareSpec | None:
        """Return hardware metadata for `engine`, falling back to fleet-level `hardware`."""
        if isinstance(engine, str):
            spec = next((item for item in self.engines if item.iid == engine), None)
            if spec is None:
                return self.hardware
        else:
            spec = engine
        return spec.hardware if spec.hardware is not None else self.hardware

    @staticmethod
    def load(path: str | Path) -> FleetConfig:
        """Load and validate a `FleetConfig` from `path`."""
        from .loading import load

        return load(path)

    def resolved_control_connections(self) -> int:
        """Return the control connection limit, defaulting to `max(4, 2 * len(engines))`."""
        if self.control_connections > 0:
            return self.control_connections
        return max(4, 2 * len(self.engines))

    def probe_deadline_s(self) -> float:
        """Return the per-probe timeout in seconds."""
        return max(self.first_token_timeout_s or 0.0, self.health_timeout_s)

    def engine_auth_mode(self) -> str:
        """Return the engine authentication mode (`"engine-credential"` or `"boundary"`)."""
        if self.engine_api_key_env:
            return "engine-credential"
        return "boundary"

    def resolve_engine_key(self) -> str | None:
        """Read the engine API key from `engine_api_key_env`, or return None if unconfigured."""
        if not self.engine_api_key_env:
            return None
        key = os.environ.get(self.engine_api_key_env)
        if not key:
            raise ValueError(
                f"engine_api_key_env {self.engine_api_key_env} is not set in the environment"
            )
        return key

    def engine_headers(self) -> dict[str, str]:
        """Build HTTP authorization headers for requests sent to engines."""
        key = self.resolve_engine_key()
        return {"authorization": f"Bearer {key}"} if key is not None else {}

    def validate(self, source: str = "config") -> None:
        """Validate all configuration fields and raise `ValueError` listing every violation."""
        from .validation import validate

        validate(self, source)

    def save(self, path: str | Path) -> None:
        """Serialize and write this configuration to `path` as JSON."""
        from .serialization import save

        save(self, path)

    @staticmethod
    def from_env() -> FleetConfig:
        """Load the `FleetConfig` at the path in `NARWHAL_FLEET`."""
        path = os.environ.get("NARWHAL_FLEET")
        if not path:
            raise RuntimeError("set NARWHAL_FLEET to a fleet config file")
        return FleetConfig.load(path)


_FINITE_FLOAT_FIELDS = (
    "monitor_interval_s",
    "reactive_window_s",
    "reactive_evidence_span_s",
    "reactive_evidence_max_span_s",
    "reactive_demand_rise_tolerance",
    "reactive_utilization",
    "reactive_demand_floor",
    "reactive_movement_margin",
    "reactive_step_s",
    "reactive_decode_correction_min",
    "reactive_decode_correction_max",
    "reactive_decode_correction_alpha",
    "reactive_prefill_correction_min",
    "reactive_prefill_correction_max",
    "reactive_prefill_correction_alpha",
    "tokenize_timeout_s",
    "pool_timeout_s",
    "connect_timeout_s",
    "health_timeout_s",
    "graceful_timeout_s",
    "request_timeout_s",
    "prefill_timeout_s",
    "chars_per_token",
    "decode_read_timeout_s",
    "first_token_timeout_s",
    "failure_quarantine_s",
    "admission_margin",
    "health_window_s",
    "health_drift_band",
    "health_probation_penalty_s",
    "health_relative_band",
)
