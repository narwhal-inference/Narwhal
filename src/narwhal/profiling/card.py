"""Redacted profile cards and sample-refit verification for CPU fleet simulation."""

from __future__ import annotations

import copy
import ipaddress
import json
import math
import os
import re
import statistics
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
from typing import Any, NoReturn, TypeGuard

from ..backends import DEFAULT_BACKEND
from ..backends import load as load_backend
from ..config import FleetConfig
from ..contracts import PROFILE_CARD, validate_document, versioned
from ..redaction import REDACTED, Redactor, credential_field, credential_name
from .fitting import (
    decode_cross_validation_mape,
    decode_mape,
    fit_decode_plane,
    fit_prefill_queue,
    fit_prefill_samples,
    fit_prefill_slowdown,
)
from .model import (
    _FIELD_NAMES,
    _REQUIRED_FIELDS,
    Profile,
    evidence_matches,
    profile_row,
)
from .probe.instance import covered_decode_requests
from .probe.warm import apply_cached_fit
from .store import METHOD_VERSION, ProfileStore, measured_evidence

COEFF_TOLERANCE = 1e-9
MAX_CARD_DECODE_FIT_MAPE = 0.20
MAX_CARD_DECODE_CV_MAPE = 0.20
MIN_DECODE_STEP_BYTES = 5.0e8
MIN_ACTIVE_FLOPS_PER_TOKEN = 1.0e9


@dataclass(frozen=True)
class _GpuSku:
    """Known GPU hardware limits used for memory defaults and roofline bounds."""

    pattern: re.Pattern[str]
    memory_gib: float
    hbm_bandwidth_bps: float
    peak_flops: float


_GPU_SKUS: tuple[_GpuSku, ...] = (
    _GpuSku(re.compile(r"\bG?B200\b", re.I), 180.0, 8.0e12, 9.0e15),
    _GpuSku(re.compile(r"\bG?H200\b", re.I), 141.0, 4.8e12, 2.0e15),
    _GpuSku(re.compile(r"\bH100\b", re.I), 80.0, 3.35e12, 2.0e15),
    _GpuSku(re.compile(r"\bA100\b", re.I), 80.0, 2.04e12, 6.24e14),
    _GpuSku(re.compile(r"\bL40S\b", re.I), 48.0, 8.64e11, 7.33e14),
    _GpuSku(re.compile(r"\bMI300X\b", re.I), 192.0, 5.3e12, 2.61e15),
)

_URL_SCHEME = re.compile(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://")
_IPV4_CANDIDATE = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
_BRACKET_IPV6 = re.compile(r"\[([0-9a-fA-F:]+)\]")
_IPV6_TOKEN = re.compile(r"(?<![\w:])(?:[0-9a-fA-F]{0,4}:){2,7}[0-9a-fA-F]{0,4}(?![\w:])")
_GPU_UUID = re.compile(r"\bGPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4,})+\b")
_PRIVATE_KEY = re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")
_API_TOKEN = re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")
_HOST_PORT = re.compile(r"(?<![\w:])(?:localhost|[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+):\d{2,5}\b")
_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:[/\\]")
_ENDPOINT_ENV_REF = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")
_DISCOVER_HOST_FILE = re.compile(r"^engine-\d+\.json$")
_MODEL_REPO = re.compile(r"^[A-Za-z0-9][\w.-]*(?:/[A-Za-z0-9][\w.-]*)?$")
_FORBIDDEN_MODEL_PREFIXES = frozenset(
    {
        "config",
        "data",
        "dev",
        "etc",
        "home",
        "mnt",
        "models",
        "opt",
        "private",
        "proc",
        "profiles",
        "root",
        "runs",
        "srv",
        "stages",
        "sys",
        "tmp",
        "users",
        "usr",
        "var",
        "volumes",
        "weights",
    }
)
_FORBIDDEN_FILE_SUFFIXES = (
    ".bin",
    ".env",
    ".json",
    ".key",
    ".log",
    ".pem",
    ".pt",
    ".py",
    ".safetensors",
    ".sh",
    ".sock",
    ".toml",
    ".yaml",
    ".yml",
)

_ALLOWED_TOP_KEYS = frozenset(
    {
        "schema",
        "schema_version",
        "method_version",
        "environment",
        "handoff",
        "profile",
        "samples",
    }
)
_ALLOWED_SAMPLE_KEYS = frozenset(
    {
        "max_model_len",
        "prefill_block_tokens",
        "prefix_cache_hit_tokens",
        "prefill",
        "prefill_queue",
        "decode",
        "cached_prefill",
        "prefill_share",
    }
)
_ALLOWED_CACHED_KEYS = frozenset(
    {
        "target_prefix",
        "target_suffix",
        "repeat",
        "state",
        "prefix_tokens",
        "suffix_tokens",
        "seconds",
    }
)
_REQUIRED_CACHED_KEYS = _ALLOWED_CACHED_KEYS - {"repeat"}


def _reject_constant(name: str) -> NoReturn:
    raise ValueError(f"non-finite JSON constant {name}")


def _is_number(value: Any) -> TypeGuard[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_pos_int(value: Any) -> TypeGuard[int]:
    return type(value) is int and value >= 1


def _nonempty_str(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a nonempty string")
    return value.strip()


def _match_gpu_sku(gpu_model: str) -> _GpuSku | None:
    return next((sku for sku in _GPU_SKUS if sku.pattern.search(gpu_model)), None)


def _default_gpu_memory_gib(gpu_model: str) -> float | None:
    sku = _match_gpu_sku(gpu_model)
    if sku is None:
        return None
    explicit = re.search(r"\b(\d{2,3})\s*GB\b", gpu_model, re.I)
    if explicit is not None:
        return float(int(explicit[1]))
    return sku.memory_gib


@dataclass(frozen=True)
class CardHandoff:
    """Measured or declared KV handoff delay and transfer rate between engines."""

    transport: str
    fixed_s: float
    per_token_s: float
    bytes_per_s: float | None = None
    calibrated_max_tokens: int | None = None

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Raise ValueError when a handoff field is invalid."""
        _nonempty_str(self.transport, "handoff.transport")
        for name in ("fixed_s", "per_token_s"):
            val = getattr(self, name)
            if not _is_number(val) or float(val) < 0.0:
                raise ValueError(f"handoff.{name} must be a finite nonnegative number")
        if self.bytes_per_s is not None and (
            not _is_number(self.bytes_per_s) or float(self.bytes_per_s) <= 0.0
        ):
            raise ValueError("handoff.bytes_per_s must be a finite positive number")
        if self.calibrated_max_tokens is not None and not _is_pos_int(self.calibrated_max_tokens):
            raise ValueError("handoff.calibrated_max_tokens must be a positive integer")

    def transfer_time(self, tokens: int) -> float:
        """Predict KV handoff duration in seconds for `tokens`."""
        return max(0.0, float(self.fixed_s) + float(self.per_token_s) * max(0, tokens))

    def to_dict(self) -> dict[str, Any]:
        """Serialize the handoff parameters to a JSON-compatible dictionary."""
        row: dict[str, Any] = {
            "transport": self.transport,
            "fixed_s": float(self.fixed_s),
            "per_token_s": float(self.per_token_s),
        }
        if self.bytes_per_s is not None:
            row["bytes_per_s"] = float(self.bytes_per_s)
        if self.calibrated_max_tokens is not None:
            row["calibrated_max_tokens"] = self.calibrated_max_tokens
        return row

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> CardHandoff:
        """Parse and validate handoff parameters from `raw`."""
        if not isinstance(raw, Mapping):
            raise ValueError("handoff must be an object")
        known = {f.name for f in fields(cls)}
        unknown = sorted(set(raw) - known)
        if unknown:
            raise ValueError(f"unknown handoff field(s): {', '.join(unknown)}")
        missing = sorted({"transport", "fixed_s", "per_token_s"} - set(raw))
        if missing:
            raise ValueError(f"missing handoff field(s): {', '.join(missing)}")
        return cls(
            transport=raw["transport"],
            fixed_s=raw["fixed_s"],
            per_token_s=raw["per_token_s"],
            bytes_per_s=raw.get("bytes_per_s"),
            calibrated_max_tokens=raw.get("calibrated_max_tokens"),
        )


@dataclass(frozen=True)
class CardEnvironment:
    """Hardware, runtime, and model settings for a measured profile card."""

    gpu_model: str
    gpu_memory_gib: float
    tp_size: int
    backend: str
    backend_version: str
    connector: str
    model: str
    dtype: str
    kv_cache_dtype: str
    max_num_seqs: int
    block_size: int
    attention_backend: str
    graph_mode: str
    driver_version: str
    kv_bytes_per_token: int

    def __post_init__(self) -> None:
        self.validate()
        object.__setattr__(self, "gpu_memory_gib", float(self.gpu_memory_gib))

    def validate(self) -> None:
        """Raise ValueError when an environment field is invalid."""
        for name in (
            "gpu_model",
            "backend",
            "backend_version",
            "connector",
            "model",
            "dtype",
            "kv_cache_dtype",
            "attention_backend",
            "graph_mode",
            "driver_version",
        ):
            _nonempty_str(getattr(self, name), f"environment.{name}")
        if not _is_number(self.gpu_memory_gib) or float(self.gpu_memory_gib) <= 0.0:
            raise ValueError("environment.gpu_memory_gib must be a finite positive number")
        for name in ("tp_size", "max_num_seqs", "block_size", "kv_bytes_per_token"):
            if not _is_pos_int(getattr(self, name)):
                raise ValueError(f"environment.{name} must be a positive integer")

    def to_dict(self) -> dict[str, Any]:
        """Serialize the environment settings to a JSON-compatible dictionary."""
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> CardEnvironment:
        """Parse and validate environment settings from `raw`."""
        if not isinstance(raw, Mapping):
            raise ValueError("environment must be an object")
        known = {f.name for f in fields(cls)}
        unknown = sorted(set(raw) - known)
        if unknown:
            raise ValueError(f"unknown environment field(s): {', '.join(unknown)}")
        missing = sorted(known - set(raw))
        if missing:
            raise ValueError(f"missing environment field(s): {', '.join(missing)}")
        return cls(**{name: raw[name] for name in known})


@dataclass(frozen=True)
class ProfileCard:
    """Redacted, sample-verified engine profile card for CPU fleet simulation."""

    environment: CardEnvironment
    profile: Profile
    samples: dict[str, Any]
    handoff: CardHandoff | None = None
    method_version: int = METHOD_VERSION

    def to_document(self) -> dict[str, Any]:
        """Build a versioned `narwhal.profile-card` JSON document."""
        body: dict[str, Any] = {
            "method_version": self.method_version,
            "environment": self.environment.to_dict(),
            "handoff": None if self.handoff is None else self.handoff.to_dict(),
            "profile": profile_row(self.profile),
            "samples": copy.deepcopy(self.samples),
        }
        return versioned(PROFILE_CARD, body)


def _check_string_leaks(value: str, *, field_path: str, extra_secrets: set[str]) -> None:
    for secret in extra_secrets:
        if secret and secret in value:
            raise ValueError(f"profile card leaks configured credential in {field_path}")
    if _URL_SCHEME.search(value):
        raise ValueError(f"profile card contains a URL in {field_path}: {value!r}")
    if _GPU_UUID.search(value):
        raise ValueError(f"profile card contains a GPU UUID in {field_path}")
    if _PRIVATE_KEY.search(value) or _API_TOKEN.search(value) or REDACTED in value:
        raise ValueError(f"profile card contains credential material in {field_path}")
    pattern_redactor = Redactor()
    pattern_redactor.secrets.clear()
    if pattern_redactor.text(value) != value:
        raise ValueError(f"profile card contains credential material in {field_path}")
    for candidate in _IPV4_CANDIDATE.findall(value):
        try:
            ipaddress.IPv4Address(candidate)
        except ipaddress.AddressValueError:
            continue
        raise ValueError(f"profile card contains an IP address in {field_path}: {candidate}")
    for candidate in (*_BRACKET_IPV6.findall(value), *_IPV6_TOKEN.findall(value)):
        try:
            ipaddress.IPv6Address(candidate)
        except ipaddress.AddressValueError:
            continue
        raise ValueError(f"profile card contains an IP address in {field_path}: {candidate}")
    if _HOST_PORT.search(value):
        raise ValueError(f"profile card contains a network endpoint in {field_path}: {value!r}")
    if "\\" in value or _WINDOWS_DRIVE.match(value):
        raise ValueError(f"profile card contains a filesystem path in {field_path}: {value!r}")
    if value.startswith(("/", "~/", "./", "../")) or "/../" in value or "/./" in value:
        raise ValueError(f"profile card contains a filesystem path in {field_path}: {value!r}")
    if field_path == "environment.model":
        if "/" in value:
            if not _MODEL_REPO.fullmatch(value):
                raise ValueError(
                    f"profile card contains a filesystem path in {field_path}: {value!r}"
                )
            prefix, _, repo = value.partition("/")
            if prefix.lower() in _FORBIDDEN_MODEL_PREFIXES or repo.lower().endswith(
                _FORBIDDEN_FILE_SUFFIXES
            ):
                raise ValueError(
                    f"profile card contains a filesystem path in {field_path}: {value!r}"
                )
    elif "/" in value:
        raise ValueError(f"profile card contains a filesystem path in {field_path}: {value!r}")


def _scan_structure_leaks(
    node: Any, *, field_path: str = "", extra_secrets: set[str] | None = None
) -> None:
    secrets = extra_secrets or set()
    if isinstance(node, Mapping):
        for key, item in node.items():
            key_str = str(key)
            next_path = f"{field_path}.{key_str}" if field_path else key_str
            if key_str != "kv_bytes_per_token" and credential_field(key_str):
                raise ValueError(f"profile card contains credential field {next_path}")
            _scan_structure_leaks(item, field_path=next_path, extra_secrets=secrets)
    elif isinstance(node, list | tuple):
        for index, item in enumerate(node):
            next_path = f"{field_path}[{index}]"
            _scan_structure_leaks(item, field_path=next_path, extra_secrets=secrets)
    elif isinstance(node, str):
        _check_string_leaks(node, field_path=field_path, extra_secrets=secrets)


def _scan_serialized_leaks(serialized: str, extra_secrets: set[str] | None = None) -> None:
    secrets = extra_secrets or set()
    for secret in secrets:
        if secret and secret in serialized:
            raise ValueError("profile card leaks configured credential in serialized output")
    if _URL_SCHEME.search(serialized):
        raise ValueError("profile card serialized output contains a URL")
    if _GPU_UUID.search(serialized):
        raise ValueError("profile card serialized output contains a GPU UUID")
    if _PRIVATE_KEY.search(serialized) or _API_TOKEN.search(serialized) or REDACTED in serialized:
        raise ValueError("profile card serialized output contains credential material")
    for candidate in _IPV4_CANDIDATE.findall(serialized):
        try:
            ipaddress.IPv4Address(candidate)
        except ipaddress.AddressValueError:
            continue
        raise ValueError(f"profile card serialized output contains an IP address: {candidate}")
    for candidate in (*_BRACKET_IPV6.findall(serialized), *_IPV6_TOKEN.findall(serialized)):
        try:
            ipaddress.IPv6Address(candidate)
        except ipaddress.AddressValueError:
            continue
        raise ValueError(f"profile card serialized output contains an IP address: {candidate}")


def _require_close(actual: float | None, expected: float, name: str) -> None:
    if actual is None or not math.isclose(
        actual, expected, rel_tol=COEFF_TOLERANCE, abs_tol=COEFF_TOLERANCE
    ):
        raise ValueError(
            f"profile card {name} {actual!r} differs from sample refit {expected!r} "
            f"(tolerance {COEFF_TOLERANCE:g})"
        )


def _parse_point_list(raw: Any, width: int, label: str) -> list[tuple[float, ...]]:
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"profile card {label} must be a nonempty list")
    parsed: list[tuple[float, ...]] = []
    for item in raw:
        if (
            not isinstance(item, list | tuple)
            or len(item) != width
            or any(not _is_number(v) for v in item)
        ):
            raise ValueError(f"profile card {label} entries must hold {width} finite numbers")
        parsed.append(tuple(float(v) for v in item))
    return parsed


def _validate_cached_samples(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("profile card samples.cached_prefill must be a nonempty list")
    cleaned: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise ValueError("profile card cached_prefill entry must be an object")
        unknown = sorted(set(item) - _ALLOWED_CACHED_KEYS)
        if unknown:
            raise ValueError(f"unknown cached_prefill sample field(s): {', '.join(unknown)}")
        missing = sorted(_REQUIRED_CACHED_KEYS - set(item))
        if missing:
            raise ValueError(f"missing cached_prefill sample field(s): {', '.join(missing)}")
        if item["state"] not in ("warm", "cold"):
            raise ValueError(f"invalid cached_prefill sample state {item['state']!r}")
        for key in ("target_prefix", "target_suffix", "prefix_tokens", "suffix_tokens", "seconds"):
            if not _is_number(item[key]):
                raise ValueError(f"cached_prefill.{key} must be a finite number")
        if "repeat" in item and (type(item["repeat"]) is not int or item["repeat"] < 0):
            raise ValueError("cached_prefill.repeat must be a nonnegative integer")
        row: dict[str, Any] = {
            "target_prefix": int(item["target_prefix"])
            if type(item["target_prefix"]) is int
            else float(item["target_prefix"]),
            "target_suffix": int(item["target_suffix"])
            if type(item["target_suffix"]) is int
            else float(item["target_suffix"]),
            "state": item["state"],
            "prefix_tokens": int(item["prefix_tokens"])
            if type(item["prefix_tokens"]) is int
            else float(item["prefix_tokens"]),
            "suffix_tokens": int(item["suffix_tokens"])
            if type(item["suffix_tokens"]) is int
            else float(item["suffix_tokens"]),
            "seconds": float(item["seconds"]),
        }
        if "repeat" in item:
            row["repeat"] = item["repeat"]
        cleaned.append(row)
    return cleaned


def _normalize_exported_model(raw: str) -> str:
    candidate = raw.strip()
    if not candidate:
        raise ValueError("model name is required to export a profile card")
    try:
        _check_string_leaks(candidate, field_path="environment.model", extra_secrets=set())
    except ValueError:
        pass
    else:
        return candidate

    slashed = _WINDOWS_DRIVE.sub("", candidate.replace("\\", "/"))
    parts = [part for part in slashed.split("/") if part and part not in (".", "..")]
    if len(parts) >= 2 and parts[-1].lower().endswith(_FORBIDDEN_FILE_SUFFIXES):
        parts.pop()
    if not parts:
        raise ValueError(f"cannot derive a public model identifier from {raw!r}")

    under_user_home = len(parts) >= 3 and parts[-3].lower() in ("home", "users")
    if not under_user_home and len(parts) >= 2:
        org, repo = parts[-2], parts[-1]
        pair = f"{org}/{repo}"
        if (
            org.lower() not in _FORBIDDEN_MODEL_PREFIXES
            and not repo.lower().endswith(_FORBIDDEN_FILE_SUFFIXES)
            and _MODEL_REPO.fullmatch(pair)
        ):
            _check_string_leaks(pair, field_path="environment.model", extra_secrets=set())
            return pair

    leaf = parts[-1]
    if (
        leaf.lower() not in _FORBIDDEN_MODEL_PREFIXES
        and not leaf.lower().endswith(_FORBIDDEN_FILE_SUFFIXES)
        and _MODEL_REPO.fullmatch(leaf)
    ):
        _check_string_leaks(leaf, field_path="environment.model", extra_secrets=set())
        return leaf

    raise ValueError(
        f"cannot derive a public model identifier from {raw!r}; pass --model <org>/<model>"
    )


def _check_roofline(env: CardEnvironment, profile: Profile) -> None:
    if (
        profile.kv_capacity_tokens is not None
        and env.kv_bytes_per_token > 0
        and profile.kv_capacity_tokens * env.kv_bytes_per_token
        > env.tp_size * env.gpu_memory_gib * (1024**3)
    ):
        kv_gib = (profile.kv_capacity_tokens * env.kv_bytes_per_token) / (1024**3)
        total_gib = env.tp_size * env.gpu_memory_gib
        raise ValueError(
            f"profile card KV capacity ({kv_gib:.2f} GiB) exceeds total GPU memory "
            f"({total_gib:.2f} GiB across TP{env.tp_size})"
        )
    if profile.tpot_intercept <= 0.0:
        raise ValueError("profile card violates roofline lower bound: tpot_intercept must exceed 0")
    max_prefill = profile.prefill_max_tokens or 1
    if profile.ttft_b + profile.ttft_a * max_prefill <= 0.0:
        raise ValueError("profile card violates roofline lower bound: prefill slope must exceed 0")
    sku = _match_gpu_sku(env.gpu_model)
    if sku is None:
        return
    agg_hbm_bps = env.tp_size * sku.hbm_bandwidth_bps
    agg_flops = env.tp_size * sku.peak_flops
    min_tpot_intercept = MIN_DECODE_STEP_BYTES / agg_hbm_bps
    if profile.tpot_intercept < min_tpot_intercept:
        raise ValueError(
            f"profile card tpot_intercept {profile.tpot_intercept:.3e}s is below the "
            f"{env.gpu_model} TP{env.tp_size} HBM roofline bound {min_tpot_intercept:.3e}s"
        )
    min_ttft_b = max(
        MIN_ACTIVE_FLOPS_PER_TOKEN / agg_flops,
        0.25 * env.kv_bytes_per_token / agg_hbm_bps,
    )
    if profile.ttft_b < min_ttft_b:
        raise ValueError(
            f"profile card ttft_b {profile.ttft_b:.3e}s/token is below the "
            f"{env.gpu_model} TP{env.tp_size} compute/HBM roofline bound {min_ttft_b:.3e}s/token"
        )


def _load_profile_row(raw: Any) -> Profile:
    if not isinstance(raw, Mapping):
        raise ValueError("profile card profile must be an object")
    unknown = sorted(set(raw) - _FIELD_NAMES)
    if unknown:
        raise ValueError(f"unknown profile field(s): {', '.join(unknown)}")
    missing = sorted(name for name in _REQUIRED_FIELDS if name not in raw)
    if missing:
        raise ValueError(f"missing profile field(s): {', '.join(missing)}")
    return Profile(**dict(raw))


def verify_profile_card(
    source: Path | str | Mapping[str, Any] | ProfileCard,
    *,
    extra_secrets: set[str] | None = None,
) -> ProfileCard:
    """Verify a profile card against its raw samples, roofline bounds, and redaction rules."""
    if isinstance(source, ProfileCard):
        serialized = json.dumps(source.to_document(), indent=2, allow_nan=False)
        document: Any = json.loads(serialized, parse_constant=_reject_constant)
    elif isinstance(source, Path | str):
        serialized = Path(source).read_text(encoding="utf-8")
        document = json.loads(serialized, parse_constant=_reject_constant)
    elif isinstance(source, Mapping):
        serialized = json.dumps(dict(source), indent=2, allow_nan=False)
        document = json.loads(serialized, parse_constant=_reject_constant)
    else:
        raise ValueError("profile card source must be a path, mapping, or ProfileCard")

    validate_document(document, PROFILE_CARD)
    unknown_top = sorted(set(document) - _ALLOWED_TOP_KEYS)
    if unknown_top:
        raise ValueError(f"unknown profile card field(s): {', '.join(unknown_top)}")
    if document.get("method_version") != METHOD_VERSION:
        raise ValueError(
            f"profile card requires method_version {METHOD_VERSION}, "
            f"got {document.get('method_version')!r}"
        )

    _scan_serialized_leaks(serialized, extra_secrets)
    _scan_structure_leaks(document, extra_secrets=extra_secrets)

    env = CardEnvironment.from_dict(document.get("environment"))
    backend = load_backend(env.backend)
    backend.connector(env.connector)

    raw_handoff = document.get("handoff")
    handoff = None if raw_handoff is None else CardHandoff.from_dict(raw_handoff)

    profile = _load_profile_row(document.get("profile"))
    if profile.iid != "card":
        raise ValueError(f"profile card requires profile.iid == 'card', got {profile.iid!r}")
    if profile.generation_digest is not None:
        raise ValueError("profile card must omit generation_digest")
    if profile.nominal:
        raise ValueError("profile card rejects nominal profiles")
    if profile.colocated_group is not None:
        raise ValueError("profile card rejects colocated profiles")

    raw_samples = document.get("samples")
    if not isinstance(raw_samples, Mapping):
        raise ValueError("profile card samples must be an object")
    unknown_samples = sorted(set(raw_samples) - _ALLOWED_SAMPLE_KEYS)
    if unknown_samples:
        raise ValueError(f"unknown profile card sample field(s): {', '.join(unknown_samples)}")

    max_model_len = raw_samples.get("max_model_len")
    if max_model_len is not None and not _is_pos_int(max_model_len):
        raise ValueError("profile card samples.max_model_len must be a positive integer")
    block_tokens = raw_samples.get("prefill_block_tokens")
    if block_tokens is not None and not _is_pos_int(block_tokens):
        raise ValueError("profile card samples.prefill_block_tokens must be a positive integer")
    hit_tokens = raw_samples.get("prefix_cache_hit_tokens")
    if hit_tokens not in (None, 0) or isinstance(hit_tokens, bool):
        raise ValueError("profile card cold sweep must have zero prefix_cache_hit_tokens")

    prefill_pts = [
        (row[0], row[1]) for row in _parse_point_list(raw_samples.get("prefill"), 2, "prefill")
    ]
    (ttft_a, ttft_b, ttft_c, ttft_split), _, _ = fit_prefill_samples(prefill_pts, block_tokens)
    _require_close(profile.ttft_a, ttft_a, "ttft_a")
    _require_close(profile.ttft_b, ttft_b, "ttft_b")
    _require_close(profile.ttft_c, ttft_c, "ttft_c")
    if ttft_split is None:
        if profile.ttft_split is not None or profile.ttft_block_tokens is not None:
            raise ValueError("profile card carries an unverified ttft_split term")
    else:
        _require_close(profile.ttft_split, ttft_split, "ttft_split")
        if profile.ttft_block_tokens != block_tokens:
            raise ValueError("profile card ttft_block_tokens differs from prefill_block_tokens")
    expected_pmin = math.floor(min(x for x, _ in prefill_pts))
    expected_pmax = math.ceil(max(x for x, _ in prefill_pts))
    if profile.prefill_min_tokens != expected_pmin or profile.prefill_max_tokens != expected_pmax:
        raise ValueError("profile card prefill token bounds do not match raw prefill samples")

    if profile.ttft_queue_b is None or profile.ttft_queue_c is None:
        raise ValueError("profile card requires burst queue terms ttft_queue_b and ttft_queue_c")
    queue_pts = [
        (row[0], row[1], row[2])
        for row in _parse_point_list(raw_samples.get("prefill_queue"), 3, "prefill_queue")
    ]
    queue_b, queue_c = fit_prefill_queue(queue_pts, profile.prefill_time, profile.ttft_c)
    _require_close(profile.ttft_queue_b, queue_b, "ttft_queue_b")
    _require_close(profile.ttft_queue_c, queue_c, "ttft_queue_c")

    exports_cache_counter = backend.metrics.prefix_hits_series is not None
    has_cached_profile = profile.cached_ttft_a is not None
    raw_cached = raw_samples.get("cached_prefill")
    if exports_cache_counter and not has_cached_profile:
        raise ValueError(
            f"profile card for backend {env.backend!r} requires cached_ttft_* warm prefill terms"
        )
    if has_cached_profile or raw_cached:
        if not has_cached_profile:
            raise ValueError("profile card carries cached_prefill samples without cached_ttft_*")
        cached_samples = _validate_cached_samples(raw_cached)
        refitted_cached, _ = apply_cached_fit(profile, cached_samples)
        for name in (
            "cached_ttft_a",
            "cached_ttft_b",
            "cached_ttft_c",
            "cached_ttft_d",
            "cached_cv_mape",
        ):
            _require_close(getattr(profile, name), getattr(refitted_cached, name), name)
        for name in (
            "cached_min_prefix_tokens",
            "cached_max_prefix_tokens",
            "cached_min_suffix_tokens",
            "cached_max_suffix_tokens",
        ):
            if getattr(profile, name) != getattr(refitted_cached, name):
                raise ValueError(f"profile card {name} differs from warm prefill samples")

    decode_pts = [
        (row[0], row[1], row[2])
        for row in _parse_point_list(raw_samples.get("decode"), 3, "decode")
    ]
    slope, request_slope, intercept = fit_decode_plane(decode_pts)
    fit_err = decode_mape(decode_pts, (slope, request_slope, intercept))
    cv_err = decode_cross_validation_mape(decode_pts)
    if cv_err is None:
        raise ValueError("profile card decode samples are insufficient for cross-validation")
    _require_close(profile.tpot_slope, slope, "tpot_slope")
    _require_close(profile.tpot_request_slope, request_slope, "tpot_request_slope")
    _require_close(profile.tpot_intercept, intercept, "tpot_intercept")
    _require_close(profile.decode_fit_mape, fit_err, "decode_fit_mape")
    _require_close(profile.decode_cv_mape, cv_err, "decode_cv_mape")
    if fit_err > MAX_CARD_DECODE_FIT_MAPE or cv_err > MAX_CARD_DECODE_CV_MAPE:
        raise ValueError("profile card decode fit error exceeds verification limit")

    expected_dmin_req = max(1, math.ceil(min(r for r, _, _ in decode_pts)))
    expected_dmax_req = max(1, math.floor(covered_decode_requests(decode_pts)))
    expected_dmin_kv = max(1, math.ceil(min(k for _, k, _ in decode_pts)))
    expected_dmax_kv = max(1, math.floor(max(k for _, k, _ in decode_pts)))
    if (
        profile.decode_min_requests != expected_dmin_req
        or profile.decode_max_requests != expected_dmax_req
        or profile.decode_min_kv_tokens != expected_dmin_kv
        or profile.decode_max_kv_tokens != expected_dmax_kv
    ):
        raise ValueError("profile card decode domain bounds do not match raw decode samples")
    if expected_dmin_req == expected_dmax_req or expected_dmin_kv == expected_dmax_kv:
        raise ValueError("profile card decode sweep must span at least two request and KV points")

    raw_share = raw_samples.get("prefill_share")
    if profile.decode_prefill_slowdown is not None:
        if profile.decode_prefill_max_share is None:
            raise ValueError(
                "profile card decode_prefill_slowdown requires decode_prefill_max_share"
            )
        share_pts = [
            (row[0], row[1], row[2]) for row in _parse_point_list(raw_share, 3, "prefill_share")
        ]
        slowdown, max_share = fit_prefill_slowdown(share_pts)
        _require_close(profile.decode_prefill_slowdown, slowdown, "decode_prefill_slowdown")
        _require_close(profile.decode_prefill_max_share, max_share, "decode_prefill_max_share")
    elif raw_share:
        raise ValueError(
            "profile card carries prefill_share samples without decode_prefill_slowdown"
        )

    _check_roofline(env, profile)

    cleaned_samples: dict[str, Any] = {
        "prefill_block_tokens": block_tokens,
        "prefill": [[x, y] for x, y in prefill_pts],
        "prefill_queue": [[c, n, s] for c, n, s in queue_pts],
        "decode": [[r, k, s] for r, k, s in decode_pts],
    }
    if max_model_len is not None:
        cleaned_samples["max_model_len"] = max_model_len
    if hit_tokens is not None:
        cleaned_samples["prefix_cache_hit_tokens"] = hit_tokens
    if has_cached_profile:
        cleaned_samples["cached_prefill"] = _validate_cached_samples(raw_cached)
    if profile.decode_prefill_slowdown is not None and raw_share:
        cleaned_samples["prefill_share"] = [list(pt) for pt in share_pts]

    return ProfileCard(
        environment=env,
        profile=profile,
        samples=cleaned_samples,
        handoff=handoff,
        method_version=METHOD_VERSION,
    )


def load_profile_card(path: Path | str) -> ProfileCard:
    """Load and verify a profile card from a JSON file."""
    return verify_profile_card(Path(path))


def _arg_option(args: list[Any], *flags: str) -> str | None:
    for index, item in enumerate(args):
        if not isinstance(item, str):
            continue
        name, eq, value = item.partition("=")
        if name in flags:
            if eq:
                return value
            if index + 1 < len(args) and isinstance(args[index + 1], str):
                return args[index + 1]
    return None


def _has_flag(args: list[Any], *flags: str) -> bool:
    return any(isinstance(item, str) and item.partition("=")[0] in flags for item in args)


_MLA_ARCHITECTURE_PREFIXES = ("DeepseekV2", "DeepseekV3")
_MAX_UNCOMPRESSED_MLA_HEAD_SIZE = 256


def _stage_path_order(path: Path) -> tuple[int, str]:
    attempt = 0
    for part in path.parts:
        if part.startswith("attempt-") and part[8:].isdigit():
            attempt = int(part[8:])
    return (-attempt, str(path))


def _find_stages_dir(anchor: Path) -> Path | None:
    resolved = anchor.resolve()
    for parent in (resolved, *resolved.parents):
        if parent.name == "stages" and parent.is_dir():
            return parent
    for parent in (resolved, *resolved.parents):
        deploy_dir = parent / "deploy"
        if not deploy_dir.is_dir():
            continue
        sibling_matches = [
            candidate for candidate in sorted(deploy_dir.glob("*/stages")) if candidate.is_dir()
        ]
        if len(sibling_matches) == 1:
            return sibling_matches[0]
    return None


def _first_json(
    root: Path | None,
    pattern: str,
    *,
    name_pattern: re.Pattern[str] | None = None,
) -> dict[str, Any] | None:
    if root is None or not root.is_dir():
        return None
    for path in sorted(root.glob(pattern), key=_stage_path_order):
        lower = path.name.lower()
        if "secret" in lower or "env" in lower or not path.is_file():
            continue
        if name_pattern is not None and name_pattern.fullmatch(path.name) is None:
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(payload, dict):
            return payload
    return None


def _kv_element_bytes(dtype: str, kv_cache_dtype: str) -> int:
    kv_lower = kv_cache_dtype.lower()
    if kv_lower in ("fp8", "fp8_e4m3", "fp8_e5m2", "int8") or "8" in kv_lower or "4" in kv_lower:
        return 1
    if kv_lower in ("float32", "fp32", "float"):
        return 4
    if kv_lower == "auto" and dtype.lower() in ("float32", "fp32", "float"):
        return 4
    return 2


def _is_mla_contract(source: Mapping[str, Any], dims_doc: Mapping[str, Any]) -> bool:
    if dims_doc.get("use_mla") is True:
        return True
    attention = str(source.get("attention_backend") or "").upper()
    if "MLA" in attention:
        return True
    architecture = str(source.get("model_architecture") or dims_doc.get("model_architecture") or "")
    return architecture.startswith(_MLA_ARCHITECTURE_PREFIXES)


def _extract_kv_bytes_per_token(
    *,
    stages_dir: Path | None,
    contract: Mapping[str, Any],
    dtype: str,
    kv_cache_dtype: str,
    model_path: str | None = None,
) -> int | None:
    kv_width = _kv_element_bytes(dtype, kv_cache_dtype)
    model_cfg = _first_json(stages_dir, "fabric-budget/*/attempt-*/budget/model-config.json")
    if model_cfg is None and model_path:
        try:
            local_cfg = Path(model_path) / "config.json"
            if local_cfg.is_file():
                loaded_cfg = json.loads(local_cfg.read_text(encoding="utf-8"))
                if isinstance(loaded_cfg, dict):
                    model_cfg = loaded_cfg
        except (OSError, ValueError):
            model_cfg = None
    if model_cfg is not None:
        from ..deployment.capacity.feasibility import ModelShape

        try:
            shape = ModelShape.of(model_cfg, kv_width=kv_width)
            if shape.kv_bytes_per_token > 0:
                return max(1, math.ceil(shape.kv_bytes_per_token))
        except ValueError:
            pass
    dims_doc = (
        _first_json(stages_dir, "attest-capture/*/attempt-*/attestation/model-dimensions.json")
        or {}
    )
    raw_dims_contract = dims_doc.get("contract")
    dims_contract = raw_dims_contract if isinstance(raw_dims_contract, Mapping) else {}
    for source in (contract, dims_contract):
        kv_heads = source.get("kv_heads")
        head_size = source.get("head_size")
        layers = source.get("hidden_layers")
        if _is_pos_int(kv_heads) and _is_pos_int(head_size) and _is_pos_int(layers):
            if _is_mla_contract(source, dims_doc):
                if dims_doc.get("use_mla") is True or head_size > _MAX_UNCOMPRESSED_MLA_HEAD_SIZE:
                    return int(head_size * layers * kv_width)
                continue
            return int(2 * kv_heads * head_size * layers * kv_width)
    transfer = _first_json(stages_dir, "transfer-measure/*/attempt-*/transfer/transfer.json")
    if transfer is not None:
        payload = transfer.get("payload_bytes_per_handoff")
        tokens = transfer.get("prompt_tokens")
        if _is_pos_int(payload) and _is_pos_int(tokens):
            return max(1, int(payload) // int(tokens))
    return None


def _extract_handoff(
    *,
    stages_dir: Path | None,
    cfg: FleetConfig | None,
    discover_launch: Mapping[str, Any] | None,
    kv_bytes_per_token: int,
) -> CardHandoff | None:
    cal_doc: dict[str, Any] | None = None
    if cfg is not None and cfg.first_token_calibration_path is not None:
        cal_path = cfg.first_token_calibration_path
        if cal_path.is_file():
            try:
                loaded = json.loads(cal_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cal_doc = loaded
            except (OSError, ValueError):
                cal_doc = None
    if cal_doc is None:
        cal_doc = _first_json(
            stages_dir, "calibrate/attempt-*/host/first-token-calibration.json"
        ) or _first_json(stages_dir, "fleet-limits/attempt-*/first-token-calibration.json")
    if not isinstance(cal_doc, dict) or cal_doc.get("status") != "complete":
        return None
    attempts = cal_doc.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        return None
    by_target: dict[int, tuple[list[float], list[float]]] = {}
    for row in attempts:
        if not isinstance(row, Mapping) or row.get("status") != "completed":
            continue
        target = row.get("target_input_tokens")
        actual = row.get("actual_input_tokens", target)
        elapsed = row.get("first_token_seconds")
        if type(target) is int and _is_number(actual) and _is_number(elapsed) and elapsed >= 0:
            toks, times = by_target.setdefault(target, ([], []))
            toks.append(float(actual))
            times.append(float(elapsed))
    if not by_target:
        return None
    points = [
        (statistics.median(toks), statistics.median(times))
        for _, (toks, times) in sorted(by_target.items())
    ]
    if len(points) == 1:
        fixed_s, per_token_s = max(0.0, points[0][1]), 0.0
    else:
        mean_x = sum(x for x, _ in points) / len(points)
        mean_y = sum(y for _, y in points) / len(points)
        spread = sum((x - mean_x) ** 2 for x, _ in points)
        slope = (
            max(0.0, sum((x - mean_x) * (y - mean_y) for x, y in points) / spread)
            if spread > 0
            else 0.0
        )
        per_token_s = slope
        fixed_s = max(0.0, mean_y - slope * mean_x)

    transport = "calibrated"
    if isinstance(discover_launch, Mapping):
        engines_map = discover_launch.get("engines")
        if isinstance(engines_map, Mapping) and engines_map:
            first_eng = next(iter(engines_map.values()))
            if isinstance(first_eng, Mapping):
                if first_eng.get("nvlink_peers"):
                    transport = "nvlink"
                elif isinstance(first_eng.get("transfer"), Mapping) and isinstance(
                    first_eng["transfer"].get("transport"), str
                ):
                    transport = first_eng["transfer"]["transport"]

    bytes_per_s = kv_bytes_per_token / per_token_s if per_token_s > 0 else None
    max_tokens = max(max(1, round(x)) for x, _ in points)
    return CardHandoff(
        transport=transport,
        fixed_s=fixed_s,
        per_token_s=per_token_s,
        bytes_per_s=bytes_per_s,
        calibrated_max_tokens=max_tokens,
    )


def _allowlisted_samples(evidence: Mapping[str, Any], profile: Profile) -> dict[str, Any]:
    raw_prefill = evidence.get("prefill")
    prefill_pts = _parse_point_list(raw_prefill, 2, "prefill")

    queue_section = evidence.get("prefill_queue")
    raw_queue = (
        queue_section.get("samples") if isinstance(queue_section, Mapping) else queue_section
    )
    queue_pts = _parse_point_list(raw_queue, 3, "prefill_queue")

    raw_decode = evidence.get("decode")
    decode_pts = _parse_point_list(raw_decode, 3, "decode")

    samples: dict[str, Any] = {
        "prefill_block_tokens": evidence.get("prefill_block_tokens"),
        "prefill": [[row[0], row[1]] for row in prefill_pts],
        "prefill_queue": [[row[0], row[1], row[2]] for row in queue_pts],
        "decode": [[row[0], row[1], row[2]] for row in decode_pts],
    }
    if _is_pos_int(evidence.get("max_model_len")):
        samples["max_model_len"] = evidence["max_model_len"]
    if evidence.get("prefix_cache_hit_tokens") is not None:
        samples["prefix_cache_hit_tokens"] = evidence["prefix_cache_hit_tokens"]

    cached_section = evidence.get("cached_prefill")
    raw_cached = (
        cached_section.get("samples") if isinstance(cached_section, Mapping) else cached_section
    )
    if (
        (profile.cached_ttft_a is not None or raw_cached)
        and isinstance(raw_cached, list)
        and raw_cached
    ):
        projected_cached = [
            {k: v for k, v in item.items() if k in _ALLOWED_CACHED_KEYS}
            if isinstance(item, Mapping)
            else item
            for item in raw_cached
        ]
        samples["cached_prefill"] = _validate_cached_samples(projected_cached)

    if profile.decode_prefill_slowdown is not None:
        share_section = evidence.get("prefill_share")
        raw_share = (
            share_section.get("samples") if isinstance(share_section, Mapping) else share_section
        )
        if not isinstance(raw_share, list) or not raw_share:
            raise ValueError("saved samples lack prefill_share rows for decode_prefill_slowdown")
        share_rows: list[list[float]] = []
        for item in raw_share:
            if isinstance(item, Mapping):
                st, wn, iv = item.get("stall_s"), item.get("window_s"), item.get("interval_s")
                if not (_is_number(st) and _is_number(wn) and _is_number(iv)):
                    raise ValueError("invalid prefill_share sample mapping")
                share_rows.append([float(st), float(wn), float(iv)])
            elif (
                isinstance(item, list | tuple)
                and len(item) == 3
                and all(_is_number(v) for v in item)
            ):
                share_rows.append([float(item[0]), float(item[1]), float(item[2])])
            else:
                raise ValueError("invalid prefill_share sample row")
        samples["prefill_share"] = share_rows

    return samples


def load_fleet_for_card(path: Path | str) -> FleetConfig:
    """Load a fleet config for offline card export without requiring live endpoint URLs."""
    fleet_path = Path(path)
    raw = json.loads(fleet_path.read_text(encoding="utf-8"), parse_constant=_reject_constant)
    injected: dict[str, str | None] = {}
    if isinstance(raw, Mapping) and isinstance(raw.get("engines"), list):
        for index, engine in enumerate(raw["engines"]):
            if not isinstance(engine, Mapping):
                continue
            for key in ("url", "attestation_url"):
                value = engine.get(key)
                match = _ENDPOINT_ENV_REF.fullmatch(value) if isinstance(value, str) else None
                if match is None or credential_name(match[1]):
                    continue
                var = match[1]
                if not os.environ.get(var, "").strip() and var not in injected:
                    injected[var] = os.environ.get(var)
                    os.environ[var] = f"http://offline-card-export-{index}.invalid:8000"
    try:
        return FleetConfig.load(fleet_path)
    finally:
        for var, previous in injected.items():
            if previous is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = previous


def _resolve_profiles_path(
    profiles_path: Path,
    fleet_path: Path | None,
    stages_dir: Path | None = None,
) -> Path:
    if profiles_path.is_file():
        return profiles_path
    if fleet_path is not None:
        if not profiles_path.is_absolute():
            rel_candidate = fleet_path.parent / profiles_path
            if rel_candidate.is_file():
                return rel_candidate
        sibling = fleet_path.parent / "profiles.json"
        if sibling.is_file():
            return sibling
    if stages_dir is not None and stages_dir.is_dir():
        for pattern in ("fleet-limits/attempt-*/profiles.json", "profile/attempt-*/profiles.json"):
            for candidate in sorted(stages_dir.glob(pattern), key=_stage_path_order):
                if candidate.is_file() and candidate.with_suffix(".samples.json").is_file():
                    return candidate
    return profiles_path


def _check_sidecar_method_version(samples_path: Path) -> dict[str, Any]:
    record = json.loads(samples_path.read_text(encoding="utf-8"), parse_constant=_reject_constant)
    if not isinstance(record, dict):
        raise ValueError(f"invalid profile samples: {samples_path}")
    if record.get("method_version") != METHOD_VERSION:
        raise ValueError(
            f"{samples_path}: profile card export requires method_version {METHOD_VERSION}, "
            f"got {record.get('method_version')!r}"
        )
    if isinstance(record.get("sources"), list):
        for source in record["sources"]:
            if isinstance(source, Mapping) and isinstance(source.get("samples"), str):
                recorded = Path(source["samples"])
                for candidate in (samples_path.parent / recorded, recorded):
                    if candidate.is_file():
                        _check_sidecar_method_version(candidate)
                        break
    return record


def export_profile_card(
    profiles_path: Path | str,
    output_path: Path | str | None = None,
    *,
    samples_path: Path | str | None = None,
    fleet: FleetConfig | Path | str | None = None,
    cfg: FleetConfig | None = None,
    engine_id: str | None = None,
    environment: CardEnvironment | Mapping[str, Any] | None = None,
    handoff: CardHandoff | Mapping[str, Any] | None = None,
    **overrides: Any,
) -> ProfileCard:
    """Export, redact, and verify one profile card from a measured profile store."""
    out = None if output_path is None else Path(output_path)
    if out is not None and (out.exists() or out.is_symlink()):
        raise FileExistsError(f"output exists: {out}; choose a fresh card path")

    fleet_path: Path | None = None
    if isinstance(fleet, FleetConfig):
        cfg = fleet
    elif isinstance(fleet, Path | str):
        fleet_path = Path(fleet)
        if cfg is None:
            cfg = load_fleet_for_card(fleet_path)

    fleet_stages_dir = _find_stages_dir(fleet_path) if fleet_path is not None else None
    resolved_profiles = _resolve_profiles_path(
        Path(profiles_path),
        fleet_path,
        stages_dir=fleet_stages_dir,
    )
    if not resolved_profiles.is_file():
        raise FileNotFoundError(f"missing profile store: {resolved_profiles}")
    resolved_samples = (
        Path(samples_path)
        if samples_path is not None
        else resolved_profiles.with_suffix(".samples.json")
    )
    if not resolved_samples.is_file():
        raise FileNotFoundError(f"missing source measurement sidecar: {resolved_samples}")

    sidecar_top = _check_sidecar_method_version(resolved_samples)
    evidence_by_id, problems = measured_evidence(resolved_samples)
    if problems:
        raise problems[0]

    store = ProfileStore(resolved_profiles)
    all_rows = store.all_profiles()
    if not all_rows:
        raise ValueError(f"empty source profiles: {resolved_profiles}")

    if engine_id is not None:
        candidates = store.profiles_for_engine(engine_id)
        if not candidates:
            raise ValueError(f"{resolved_profiles} holds no profile for {engine_id}")
    else:
        ordered_ids = (
            [spec.iid for spec in cfg.engines]
            if cfg is not None
            else sorted({row.iid for row in all_rows})
        )
        candidates = tuple(
            row
            for iid in ordered_ids
            for row in store.profiles_for_engine(iid)
            if not row.nominal and row.colocated_group is None and row.generation_digest is not None
        )
        if not candidates:
            candidates = all_rows

    selected = candidates[0]
    if selected.nominal or selected.generation_digest is None:
        raise ValueError(f"{selected.iid} has a nominal profile; export only a measured one")
    if selected.colocated_group is not None:
        raise ValueError(
            f"{selected.iid} was profiled in colocated group {selected.colocated_group}; "
            "profile cards require a dedicated non-colocated engine"
        )

    matched_evidence = next(
        (
            item
            for item in evidence_by_id.get(selected.iid, [])
            if evidence_matches(item.get("profile"), selected)
        ),
        None,
    )
    if matched_evidence is None:
        raise ValueError(
            f"{resolved_samples}: profile {selected.iid} lacks matching measurement evidence"
        )

    extra_secrets: set[str] = set()
    if (
        cfg is not None
        and cfg.engine_api_key_env
        and (secret_val := os.environ.get(cfg.engine_api_key_env))
    ):
        extra_secrets.add(secret_val)

    stages_dir = fleet_stages_dir or _find_stages_dir(resolved_profiles)
    discover_launch = _first_json(stages_dir, "discover/attempt-*/config/engine-launch.local.json")
    discover_host = _first_json(
        stages_dir,
        "discover/attempt-*/discovery/engine-*.json",
        name_pattern=_DISCOVER_HOST_FILE,
    )
    inspect_host = _first_json(
        stages_dir, "engine-inspect/*/attempt-*/inspection/host-inspection.json"
    )
    checked_engine = _first_json(stages_dir, "engine-check/*/attempt-*/checked.json")

    discover_eng: Mapping[str, Any] = {}
    if isinstance(discover_launch, Mapping) and isinstance(discover_launch.get("engines"), Mapping):
        role_key = f"engine-{selected.iid.removeprefix('n')}"
        selected_val = discover_launch["engines"].get(role_key) or next(
            iter(discover_launch["engines"].values()), None
        )
        if isinstance(selected_val, Mapping):
            discover_eng = selected_val
    discover_runtime: Mapping[str, Any] = (
        discover_eng["runtime"] if isinstance(discover_eng.get("runtime"), Mapping) else {}
    )

    gen_ev = matched_evidence.get("generation_evidence")
    gen_map: Mapping[str, Any] = gen_ev if isinstance(gen_ev, Mapping) else {}
    contract_map: Mapping[str, Any] = (
        gen_map["contract"]
        if isinstance(gen_map.get("contract"), Mapping)
        else cfg.engine_contract.fields()
        if cfg is not None and cfg.engine_contract is not None
        else {}
    )
    launch_map: Mapping[str, Any] = (
        gen_map["launch"] if isinstance(gen_map.get("launch"), Mapping) else {}
    )
    raw_launch_args = launch_map.get("args")
    launch_args = raw_launch_args if isinstance(raw_launch_args, list) else []
    raw_extra_args = discover_runtime.get("extra_args")
    extra_args = raw_extra_args if isinstance(raw_extra_args, list) else []
    all_args = [*launch_args, *extra_args]

    if isinstance(environment, CardEnvironment):
        env_fields = environment.to_dict()
    else:
        env_overrides: dict[str, Any] = {}
        if isinstance(environment, Mapping):
            env_overrides.update(environment)
        env_overrides.update({key: val for key, val in overrides.items() if val is not None})

        backend_name = (
            env_overrides.get("backend")
            or (cfg.backend if cfg is not None else None)
            or discover_runtime.get("backend")
            or DEFAULT_BACKEND
        )
        backend_obj = load_backend(str(backend_name))

        raw_conn = (
            env_overrides.get("connector")
            or (cfg.connector if cfg is not None and cfg.connector else None)
            or contract_map.get("connector")
            or discover_runtime.get("connector")
            or backend_obj.default_connector
        )
        resolved_conn = next(
            (
                item.name
                for item in backend_obj.connectors.values()
                if raw_conn in (item.name, item.contract_name)
            ),
            str(raw_conn),
        )

        raw_launch_pkgs = launch_map.get("expected_packages")
        raw_disc_pkgs = discover_runtime.get("expected_packages")
        packages: Mapping[str, Any] = (
            raw_launch_pkgs
            if isinstance(raw_launch_pkgs, Mapping)
            else raw_disc_pkgs
            if isinstance(raw_disc_pkgs, Mapping)
            else {}
        )
        raw_engine_info = gen_map.get("engine")
        engine_info: Mapping[str, Any] = (
            raw_engine_info if isinstance(raw_engine_info, Mapping) else {}
        )
        backend_version = (
            env_overrides.get("backend_version")
            or contract_map.get("engine_version")
            or engine_info.get("version")
            or packages.get(backend_obj.name)
            or (checked_engine or {}).get("engine_version")
            or "unknown"
        )

        engine_hw = cfg.engine_hardware(selected.iid) if cfg is not None else None
        gpu_model = (
            env_overrides.get("gpu_model")
            or (engine_hw.accelerator if engine_hw is not None else None)
            or discover_eng.get("accelerator")
        )
        if not gpu_model and isinstance(discover_host, Mapping):
            gpus = discover_host.get("gpus")
            if isinstance(gpus, list) and gpus and isinstance(gpus[0], Mapping):
                gpu_model = gpus[0].get("name")
        if not gpu_model and isinstance(inspect_host, Mapping):
            accel = inspect_host.get("accelerators")
            gpus = accel.get("gpus") if isinstance(accel, Mapping) else None
            if isinstance(gpus, list) and gpus and isinstance(gpus[0], Mapping):
                gpu_model = gpus[0].get("name")
        if not isinstance(gpu_model, str) or not gpu_model.strip():
            raise ValueError(
                "gpu_model is required; set hardware.accelerator in the fleet config or pass "
                "--gpu-model"
            )

        gpu_memory_gib = env_overrides.get("gpu_memory_gib")
        if gpu_memory_gib is None:
            gpu_memory_gib = _default_gpu_memory_gib(gpu_model)
        if gpu_memory_gib is None:
            raise ValueError(
                f"gpu_memory_gib is required for unknown GPU model {gpu_model!r}; "
                "pass --gpu-memory-gib"
            )

        arg_tp = _arg_option(
            all_args, "--tensor-parallel-size", "--tp-size", "--tensor_parallel_size"
        )
        tp_size = (
            env_overrides.get("tp_size")
            or (engine_hw.tensor_parallel if engine_hw is not None else None)
            or discover_eng.get("tensor_parallel_size")
            or (int(arg_tp) if arg_tp and arg_tp.isdigit() else None)
            or 1
        )

        raw_model_override = env_overrides.get("model")
        raw_model_name = (
            raw_model_override
            or (cfg.model if cfg is not None else None)
            or sidecar_top.get("model")
        )
        if not isinstance(raw_model_name, str) or not raw_model_name.strip():
            raise ValueError("model name is required to export a profile card")
        model_name = (
            raw_model_name.strip()
            if isinstance(raw_model_override, str) and raw_model_override.strip()
            else _normalize_exported_model(raw_model_name)
        )

        dtype = (
            env_overrides.get("dtype")
            or contract_map.get("model_dtype")
            or discover_runtime.get("model_dtype")
            or _arg_option(all_args, "--dtype")
            or "auto"
        )
        kv_cache_dtype = (
            env_overrides.get("kv_cache_dtype")
            or contract_map.get("kv_cache_dtype")
            or discover_runtime.get("kv_cache_dtype")
            or _arg_option(all_args, "--kv-cache-dtype", "--kv_cache_dtype")
            or "auto"
        )

        max_num_seqs = (
            env_overrides.get("max_num_seqs")
            or matched_evidence.get("max_num_seqs")
            or backend_obj.identity.sequence_limit({"launch": dict(launch_map)})
            or discover_runtime.get("max_sequences")
            or selected.decode_max_requests
        )

        arg_block = _arg_option(all_args, "--block-size", "--page-size")
        cfg_block: int | None = None
        if isinstance(launch_map.get("config_files"), Mapping):
            for text_cfg in launch_map["config_files"].values():
                if isinstance(text_cfg, str):
                    try:
                        parsed_cfg = json.loads(text_cfg)
                        cand = (parsed_cfg.get("kv_cache_config") or {}).get("tokens_per_block")
                        if _is_pos_int(cand):
                            cfg_block = cand
                    except ValueError:
                        pass
        block_size = (
            env_overrides.get("block_size")
            or discover_runtime.get("block_size")
            or (int(arg_block) if arg_block and arg_block.isdigit() else None)
            or cfg_block
            or selected.ttft_block_tokens
            or matched_evidence.get("prefill_block_tokens")
            or 16
        )

        attention_backend = (
            env_overrides.get("attention_backend")
            or contract_map.get("attention_backend")
            or _arg_option(all_args, "--decode-attention-backend", "--attention-backend")
            or "default"
        )

        eager = _has_flag(
            all_args,
            "--enforce-eager",
            "--disable-decode-cuda-graph",
            "--disable-cuda-graph",
        )
        graph_mode = env_overrides.get("graph_mode") or ("eager" if eager else "cuda_graph")

        discovered_driver: str | None = None
        if isinstance(discover_host, Mapping) and isinstance(discover_host.get("drivers"), Mapping):
            drv = discover_host["drivers"].get("gpu_driver")
            if isinstance(drv, str) and drv.strip():
                discovered_driver = drv.strip()
        driver_version = env_overrides.get("driver_version") or discovered_driver or "unknown"

        kv_bytes = env_overrides.get("kv_bytes_per_token")
        if kv_bytes is None:
            kv_bytes = _extract_kv_bytes_per_token(
                stages_dir=stages_dir,
                contract=contract_map,
                dtype=str(dtype),
                kv_cache_dtype=str(kv_cache_dtype),
                model_path=(
                    cfg.model if cfg is not None and isinstance(cfg.model, str) else raw_model_name
                ),
            )
        if kv_bytes is None:
            raise ValueError(
                "kv_bytes_per_token is required; provide an engine_contract, model config, or "
                "--kv-bytes-per-token"
            )

        known_env_names = {f.name for f in fields(CardEnvironment)}
        unknown_overrides = sorted(set(env_overrides) - known_env_names)
        if unknown_overrides:
            raise ValueError(
                f"unknown card environment override(s): {', '.join(unknown_overrides)}"
            )

        env_fields = {
            "gpu_model": gpu_model,
            "gpu_memory_gib": gpu_memory_gib,
            "tp_size": tp_size,
            "backend": backend_obj.name,
            "backend_version": backend_version,
            "connector": resolved_conn,
            "model": model_name,
            "dtype": dtype,
            "kv_cache_dtype": kv_cache_dtype,
            "max_num_seqs": max_num_seqs,
            "block_size": block_size,
            "attention_backend": attention_backend,
            "graph_mode": graph_mode,
            "driver_version": driver_version,
            "kv_bytes_per_token": kv_bytes,
        }

    card_env = CardEnvironment.from_dict(env_fields)

    if isinstance(handoff, CardHandoff):
        card_handoff: CardHandoff | None = handoff
    elif isinstance(handoff, Mapping):
        card_handoff = CardHandoff.from_dict(handoff)
    else:
        card_handoff = _extract_handoff(
            stages_dir=stages_dir,
            cfg=cfg,
            discover_launch=discover_launch,
            kv_bytes_per_token=card_env.kv_bytes_per_token,
        )

    card_profile = replace(selected, iid="card", generation_digest=None)
    card_samples = _allowlisted_samples(matched_evidence, card_profile)
    candidate = ProfileCard(
        environment=card_env,
        profile=card_profile,
        samples=card_samples,
        handoff=card_handoff,
        method_version=METHOD_VERSION,
    )
    serialized = json.dumps(candidate.to_document(), indent=2, allow_nan=False) + "\n"
    _scan_serialized_leaks(serialized, extra_secrets)
    verified = verify_profile_card(
        json.loads(serialized, parse_constant=_reject_constant),
        extra_secrets=extra_secrets,
    )
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(serialized, encoding="utf-8")
    return verified
