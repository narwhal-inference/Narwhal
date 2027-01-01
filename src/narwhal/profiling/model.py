"""Fitted engine latency profile, field validation, and throughput predictions."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import MISSING, asdict, dataclass, fields
from typing import Any

from .fitting import MAX_HOST_CACHED_CV_MAPE, cached_features, split_step

_FLOAT_FIELDS = (
    "ttft_a",
    "ttft_b",
    "ttft_c",
    "tpot_slope",
    "tpot_intercept",
    "tpot_request_slope",
    "decode_fit_mape",
    "decode_cv_mape",
    "colocated_prefill_rps",
    "colocated_decode_rps",
    "ttft_split",
    "cached_ttft_a",
    "cached_ttft_b",
    "cached_ttft_c",
    "cached_ttft_d",
    "cached_cv_mape",
    "host_cached_ttft_a",
    "host_cached_ttft_b",
    "host_cached_ttft_c",
    "host_cached_ttft_d",
    "host_cached_cv_mape",
    "decode_prefill_slowdown",
    "decode_prefill_max_share",
    "ttft_queue_b",
    "ttft_queue_c",
)


_INT_FIELDS = (
    "kv_capacity_tokens",
    "decode_min_requests",
    "decode_max_requests",
    "decode_min_kv_tokens",
    "decode_max_kv_tokens",
    "prefill_min_tokens",
    "prefill_max_tokens",
    "decode_min_output_tokens",
    "decode_max_output_tokens",
    "colocated_prefill_engines",
    "colocated_decode_engines",
    "ttft_block_tokens",
    "cached_min_prefix_tokens",
    "cached_max_prefix_tokens",
    "cached_min_suffix_tokens",
    "cached_max_suffix_tokens",
    "host_cached_min_prefix_tokens",
    "host_cached_max_prefix_tokens",
    "host_cached_min_suffix_tokens",
    "host_cached_max_suffix_tokens",
)


_REQUIRED_FIELDS = ("iid", "ttft_a", "ttft_b", "ttft_c", "tpot_slope", "tpot_intercept")


CACHED_PROFILE_FIELDS = (
    "cached_ttft_a",
    "cached_ttft_b",
    "cached_ttft_c",
    "cached_ttft_d",
    "cached_cv_mape",
    "cached_min_prefix_tokens",
    "cached_max_prefix_tokens",
    "cached_min_suffix_tokens",
    "cached_max_suffix_tokens",
)


HOST_CACHED_PROFILE_FIELDS = (
    "host_cached_ttft_a",
    "host_cached_ttft_b",
    "host_cached_ttft_c",
    "host_cached_ttft_d",
    "host_cached_cv_mape",
    "host_cached_min_prefix_tokens",
    "host_cached_max_prefix_tokens",
    "host_cached_min_suffix_tokens",
    "host_cached_max_suffix_tokens",
)


PREFILL_SHARE_FIELDS = ("decode_prefill_slowdown", "decode_prefill_max_share")


QUEUE_FIELDS = ("ttft_queue_b", "ttft_queue_c")


_DECODE_BOUNDS = (
    "decode_min_requests",
    "decode_max_requests",
    "decode_min_kv_tokens",
    "decode_max_kv_tokens",
)


def _check(raw: Mapping[str, Any], label: str) -> None:
    """Raise ValueError when a profile row breaks the field contract."""
    where = f"profile {label}"
    iid = raw.get("iid")
    if not isinstance(iid, str) or not iid:
        raise ValueError(f"{where}: iid must be a nonempty string")
    generation = raw.get("generation_digest")
    if generation is not None and (
        not isinstance(generation, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", generation) is None
    ):
        raise ValueError(f"{where}: generation_digest must be a sha256 digest")
    nominal = raw.get("nominal", False)
    if not isinstance(nominal, bool):
        raise ValueError(f"{where}: nominal must be true or false")
    if nominal and generation is not None:
        raise ValueError(f"{where}: a nominal profile carries no generation_digest")
    values: dict[str, float] = {}
    for name in _FLOAT_FIELDS:
        value = raw.get(name, _OPTIONAL_DEFAULTS.get(name))
        if value is None and name in _OPTIONAL_FLOAT_FIELDS:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{where}: {name} must be a number")
        if not math.isfinite(value):
            raise ValueError(f"{where}: {name} must be finite")
        values[name] = float(value)
    for name in _INT_FIELDS:
        value = raw.get(name)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{where}: {name} must be an integer")
        if value < 1:
            raise ValueError(f"{where}: {name} must be positive")
        values[name] = float(value)
    for name in ("ttft_a", "ttft_b", "ttft_c", "tpot_intercept", "tpot_request_slope"):
        if values[name] < 0:
            raise ValueError(f"{where}: {name} must be nonnegative")
    if values["tpot_slope"] < 0:
        raise ValueError(f"{where}: tpot_slope must be nonnegative")
    if values["tpot_slope"] == 0 and not all(
        name in values for name in ("decode_max_requests", "decode_max_kv_tokens")
    ):
        raise ValueError(f"{where}: zero tpot_slope requires measured decode bounds")
    for name in _OPTIONAL_FLOAT_FIELDS:
        if name in values and values[name] < 0:
            raise ValueError(f"{where}: {name} must be nonnegative")
    for lo, hi in (
        ("decode_min_requests", "decode_max_requests"),
        ("decode_min_kv_tokens", "decode_max_kv_tokens"),
        ("prefill_min_tokens", "prefill_max_tokens"),
        ("decode_min_output_tokens", "decode_max_output_tokens"),
        ("cached_min_prefix_tokens", "cached_max_prefix_tokens"),
        ("cached_min_suffix_tokens", "cached_max_suffix_tokens"),
        ("host_cached_min_prefix_tokens", "host_cached_max_prefix_tokens"),
        ("host_cached_min_suffix_tokens", "host_cached_max_suffix_tokens"),
    ):
        if lo in values and hi in values and values[lo] > values[hi]:
            raise ValueError(f"{where}: {lo} must not exceed {hi}")
    if (
        "kv_capacity_tokens" in values
        and "decode_max_kv_tokens" in values
        and values["kv_capacity_tokens"] < values["decode_max_kv_tokens"]
    ):
        raise ValueError(f"{where}: kv_capacity_tokens must be at least decode_max_kv_tokens")
    for name in (*_DECODE_BOUNDS, "decode_fit_mape", "decode_cv_mape"):
        if name not in values:
            raise ValueError(f"{where}: {name} is required on a current profile")
    if ("ttft_block_tokens" in values) != ("ttft_split" in values):
        raise ValueError(f"{where}: ttft_block_tokens and ttft_split go together")
    if ("decode_prefill_slowdown" in values) != ("decode_prefill_max_share" in values):
        raise ValueError(
            f"{where}: decode_prefill_slowdown and decode_prefill_max_share go together"
        )
    if ("ttft_queue_b" in values) != ("ttft_queue_c" in values):
        raise ValueError(f"{where}: ttft_queue_b and ttft_queue_c go together")
    if "decode_prefill_max_share" in values and not 0 < values["decode_prefill_max_share"] < 1:
        raise ValueError(f"{where}: decode_prefill_max_share must be above 0 and below 1")
    cached = [name for name in CACHED_PROFILE_FIELDS if name in values]
    if cached and len(cached) != len(CACHED_PROFILE_FIELDS):
        missing = sorted(set(CACHED_PROFILE_FIELDS) - set(cached))
        raise ValueError(f"{where}: a cached prefill fit requires {', '.join(missing)}")
    host_cached = [name for name in HOST_CACHED_PROFILE_FIELDS if name in values]
    if host_cached and len(host_cached) != len(HOST_CACHED_PROFILE_FIELDS):
        missing = sorted(set(HOST_CACHED_PROFILE_FIELDS) - set(host_cached))
        raise ValueError(f"{where}: a host cached prefill fit requires {', '.join(missing)}")
    group = raw.get("colocated_group")
    role = raw.get("colocated_target_role")
    mix = (raw.get("colocated_prefill_engines"), raw.get("colocated_decode_engines"))
    loads = (raw.get("colocated_prefill_rps"), raw.get("colocated_decode_rps"))
    if group is not None:
        if not isinstance(group, str) or not group:
            raise ValueError(f"{where}: colocated_group must be a nonempty string")
        if role not in ("prefill", "decode"):
            raise ValueError(f"{where}: colocated_target_role must be prefill or decode")
        if mix[0] is None or mix[1] is None or any(value is None for value in loads):
            raise ValueError(f"{where}: colocated role mix and neighbour load are required")
        if mix[0] + mix[1] < 2:
            raise ValueError(f"{where}: colocated role mix and neighbour load are required")
    elif role is not None or any(value is not None for value in (*mix, *loads)):
        raise ValueError(f"{where}: colocated role mix requires colocated_group")


@dataclass(frozen=True)
class Profile:
    """Fitted prefill and decode latency model and measured domain for one engine."""

    iid: str
    ttft_a: float
    ttft_b: float
    ttft_c: float
    tpot_slope: float
    tpot_intercept: float
    generation_digest: str | None = None
    kv_capacity_tokens: int | None = None
    tpot_request_slope: float = 0.0
    decode_min_requests: int | None = None
    decode_max_requests: int | None = None
    decode_min_kv_tokens: int | None = None
    decode_max_kv_tokens: int | None = None
    decode_fit_mape: float | None = None
    decode_cv_mape: float | None = None
    prefill_min_tokens: int | None = None
    prefill_max_tokens: int | None = None
    decode_min_output_tokens: int | None = None
    decode_max_output_tokens: int | None = None
    colocated_group: str | None = None
    colocated_target_role: str | None = None
    colocated_prefill_engines: int | None = None
    colocated_decode_engines: int | None = None
    colocated_prefill_rps: float | None = None
    colocated_decode_rps: float | None = None
    ttft_block_tokens: int | None = None
    ttft_split: float | None = None
    cached_ttft_a: float | None = None
    cached_ttft_b: float | None = None
    cached_ttft_c: float | None = None
    cached_ttft_d: float | None = None
    cached_cv_mape: float | None = None
    cached_min_prefix_tokens: int | None = None
    cached_max_prefix_tokens: int | None = None
    cached_min_suffix_tokens: int | None = None
    cached_max_suffix_tokens: int | None = None
    host_cached_ttft_a: float | None = None
    host_cached_ttft_b: float | None = None
    host_cached_ttft_c: float | None = None
    host_cached_ttft_d: float | None = None
    host_cached_cv_mape: float | None = None
    host_cached_min_prefix_tokens: int | None = None
    host_cached_max_prefix_tokens: int | None = None
    host_cached_min_suffix_tokens: int | None = None
    host_cached_max_suffix_tokens: int | None = None
    decode_prefill_slowdown: float | None = None
    decode_prefill_max_share: float | None = None
    ttft_queue_b: float | None = None
    ttft_queue_c: float | None = None
    nominal: bool = False

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Raise ValueError when a field is invalid."""
        label = self.iid if isinstance(self.iid, str) and self.iid else "<unnamed>"
        _check({f.name: getattr(self, f.name) for f in fields(self)}, label)

    def prefill_time(self, input_len: int) -> float:
        """Predict cold-prefill latency in seconds for `input_len` tokens."""
        tokens = max(input_len, self.prefill_min_tokens or 0)
        x = float(tokens)
        return max(
            0.0, self.ttft_a * x * x + self.ttft_b * x + self.ttft_c + self._split_step(tokens)
        )

    def _split_step(self, tokens: int) -> float:
        return split_step(tokens, self.ttft_split, self.ttft_block_tokens)

    def cached_prefill_time(self, prefix_tokens: int, suffix_tokens: int) -> float | None:
        """Predict warm-prefill latency in seconds, or return None outside the fitted domain."""
        if prefix_tokens <= 0:
            return self.prefill_time(suffix_tokens)
        if (
            self.cached_ttft_a is None
            or self.cached_ttft_b is None
            or self.cached_ttft_c is None
            or self.cached_ttft_d is None
            or self.cached_min_prefix_tokens is None
            or self.cached_max_prefix_tokens is None
            or self.cached_min_suffix_tokens is None
            or self.cached_max_suffix_tokens is None
            or not self.cached_min_prefix_tokens <= prefix_tokens <= self.cached_max_prefix_tokens
            or not self.cached_min_suffix_tokens <= suffix_tokens <= self.cached_max_suffix_tokens
        ):
            return None
        attention, suffix, _, prefix = cached_features(float(prefix_tokens), float(suffix_tokens))
        return max(
            0.0,
            self.cached_ttft_a * attention
            + self.cached_ttft_b * suffix
            + self.cached_ttft_d * prefix
            + self.cached_ttft_c
            + self._split_step(suffix_tokens),
        )

    def host_cached_prefill_time(
        self, host_prefix_tokens: int, gpu_prefix_tokens: int, suffix_tokens: int
    ) -> float | None:
        """Predict tiered prefill latency in seconds, or return None outside the fitted domain."""
        if host_prefix_tokens < 0 or gpu_prefix_tokens < 0 or suffix_tokens < 0:
            return None
        if host_prefix_tokens == 0:
            return self.cached_prefill_time(gpu_prefix_tokens, suffix_tokens)
        total_prefix = host_prefix_tokens + gpu_prefix_tokens
        if (
            self.host_cached_ttft_a is None
            or self.host_cached_ttft_b is None
            or self.host_cached_ttft_c is None
            or self.host_cached_ttft_d is None
            or self.host_cached_min_prefix_tokens is None
            or self.host_cached_max_prefix_tokens is None
            or self.host_cached_min_suffix_tokens is None
            or self.host_cached_max_suffix_tokens is None
            or not (
                self.host_cached_min_prefix_tokens
                <= total_prefix
                <= self.host_cached_max_prefix_tokens
            )
            or not (
                self.host_cached_min_suffix_tokens
                <= suffix_tokens
                <= self.host_cached_max_suffix_tokens
            )
        ):
            return None
        attention, suffix, _, _ = cached_features(float(total_prefix), float(suffix_tokens))
        gpu_linear = (
            min(self.cached_ttft_d, self.host_cached_ttft_d)
            if self.cached_ttft_d is not None
            else 0.0
        )
        return max(
            0.0,
            self.host_cached_ttft_a * attention
            + self.host_cached_ttft_b * suffix
            + self.host_cached_ttft_d * float(host_prefix_tokens)
            + gpu_linear * float(gpu_prefix_tokens)
            + self.host_cached_ttft_c
            + self._split_step(suffix_tokens),
        )

    def covers_prefill(self, input_len: int) -> bool:
        """Return True when `input_len` does not exceed the measured prefill ceiling."""
        return self.prefill_max_tokens is None or input_len <= self.prefill_max_tokens

    def covers_output(self, output_len: float) -> bool:
        """Return True when `output_len` meets the shortest measured decode output length."""
        return self.decode_min_output_tokens is None or output_len >= self.decode_min_output_tokens

    def token_interval(self, batch_tokens: float, batch_requests: float = 0.0) -> float:
        """Predict the inter-token interval in seconds at `(batch_tokens, batch_requests)`."""
        return max(
            0.0,
            self.tpot_slope * float(batch_tokens)
            + self.tpot_request_slope * float(batch_requests)
            + self.tpot_intercept,
        )

    def max_tokens(self, tpot_slo_s: float, batch_requests: float = 0.0) -> float:
        """Compute the maximum KV token batch that satisfies `tpot_slo_s` at `batch_requests`."""
        if self.decode_max_requests is not None and batch_requests > self.decode_max_requests:
            return 0.0
        fixed = self.tpot_intercept + self.tpot_request_slope * float(batch_requests)
        if fixed > tpot_slo_s:
            return 0.0
        capacity = (
            float("inf")
            if self.tpot_slope <= 0
            else max(0.0, (tpot_slo_s - fixed) / self.tpot_slope)
        )
        if self.decode_max_kv_tokens is not None:
            capacity = min(capacity, self.decode_max_kv_tokens)
        return capacity

    def covers_decode(self, batch_requests: float, batch_tokens: float) -> bool:
        """Return True when `batch_requests` and `batch_tokens` stay within measured ceilings."""
        requests = self.decode_max_requests is None or batch_requests <= self.decode_max_requests
        tokens = self.decode_max_kv_tokens is None or batch_tokens <= self.decode_max_kv_tokens
        return requests and tokens

    @property
    def decode_token_limit(self) -> int | None:
        """Effective KV token ceiling across hardware capacity and measured decode batches."""
        bounds = [b for b in (self.kv_capacity_tokens, self.decode_max_kv_tokens) if b is not None]
        return min(bounds) if bounds else None

    def decode_request_limit(self, context_tokens: float) -> int:
        """Compute the maximum concurrent decode requests covered at `context_tokens`."""
        measured = self.decode_max_requests
        if context_tokens <= 0 or measured is None or measured <= 0:
            return 0
        limits = [measured]
        token_limit = self.decode_token_limit
        if token_limit is not None:
            limits.append(max(1, int(token_limit / context_tokens)))
        return max(1, min(limits))

    def decode_rps(
        self,
        tpot_slo_s: float,
        context_tokens: float,
        output_tokens: float,
        *,
        correction: float = 1.0,
        first_token_wait_s: float = 0.0,
    ) -> float:
        """Estimate sustainable decode requests per second within `tpot_slo_s` and seat limits."""
        if (
            context_tokens <= 0
            or output_tokens <= 0
            or correction <= 0
            or not self.covers_output(output_tokens)
        ):
            return 0.0
        hi = self.decode_request_limit(context_tokens)
        if hi <= 0:
            return 0.0
        budget = tpot_slo_s / correction
        increment = self.tpot_request_slope + self.tpot_slope * context_tokens
        if increment > 0:
            best = min(hi, math.floor((budget - self.tpot_intercept) / increment))
        else:
            best = hi
        if best < 1:
            return 0.0
        batch_tokens = best * context_tokens
        if not self.covers_decode(best, batch_tokens):
            return 0.0
        interval = (
            self.token_interval(
                max(batch_tokens, self.decode_min_kv_tokens or 0),
                max(best, self.decode_min_requests or 1),
            )
            * correction
        )
        if interval <= 0 or interval > tpot_slo_s:
            return 0.0
        generation_s = output_tokens * interval
        # A decode request holds its concurrency seat from placement until its final token.
        # `first_token_wait_s` covers KV handoff plus prefill when the router places decode early.
        seat_s = max(0.0, first_token_wait_s) + generation_s
        return min(best / generation_s, hi / seat_s)


def nominal_profile(
    iid: str,
    *,
    prefill_token_s: float,
    token_interval_s: float,
    kv_capacity_tokens: int,
    max_requests: int,
) -> Profile:
    """Build an unmeasured nominal profile from stated latency and capacity figures."""
    for name, value in (
        ("prefill_token_s", prefill_token_s),
        ("token_interval_s", token_interval_s),
    ):
        if not value > 0:
            raise ValueError(f"profile {iid}: {name} must be positive")
    return Profile(
        iid=iid,
        ttft_a=0.0,
        ttft_b=prefill_token_s,
        ttft_c=0.0,
        tpot_slope=0.0,
        tpot_intercept=token_interval_s,
        kv_capacity_tokens=kv_capacity_tokens,
        decode_min_requests=1,
        decode_max_requests=max_requests,
        decode_min_kv_tokens=1,
        decode_max_kv_tokens=kv_capacity_tokens,
        decode_fit_mape=0.0,
        decode_cv_mape=0.0,
        nominal=True,
    )


def profile_row(profile: Profile) -> dict[str, Any]:
    """Serialize `profile` to a JSON-ready dictionary without unset optional field groups."""
    row = asdict(profile)
    if not profile.nominal:
        del row["nominal"]
    if profile.decode_prefill_slowdown is None:
        for name in PREFILL_SHARE_FIELDS:
            del row[name]
    if profile.ttft_queue_c is None:
        for name in QUEUE_FIELDS:
            del row[name]
    if profile.host_cached_ttft_a is None:
        for name in HOST_CACHED_PROFILE_FIELDS:
            del row[name]
    return row


_OPTIONAL_DEFAULTS: dict[str, Any] = {
    f.name: f.default for f in fields(Profile) if f.default is not MISSING
}
_OPTIONAL_FLOAT_FIELDS = tuple(
    name for name in _FLOAT_FIELDS if _OPTIONAL_DEFAULTS.get(name, MISSING) is None
)
_FIELD_NAMES = frozenset(f.name for f in fields(Profile))
_SHAPE_FIELDS = tuple(f.name for f in fields(Profile) if f.name not in ("iid", "generation_digest"))
_SHAPE_CACHE_LIMIT = 64
_SHAPE_CACHE: dict[int, tuple[Profile, tuple[object, ...]]] = {}


def profile_shape(profile: Profile) -> tuple[object, ...]:
    """Return a hashable signature of `profile`'s latency model and capacity limits."""
    pid = id(profile)
    cached = _SHAPE_CACHE.get(pid)
    if cached is not None and cached[0] is profile:
        return cached[1]
    if len(_SHAPE_CACHE) >= _SHAPE_CACHE_LIMIT:
        _SHAPE_CACHE.clear()
    shape = tuple(getattr(profile, name) for name in _SHAPE_FIELDS)
    _SHAPE_CACHE[pid] = (profile, shape)
    return shape


def has_prefill_model(profile: Profile) -> bool:
    """Return True when `profile` carries a measured or nominal prefill latency model."""
    return (profile.ttft_a, profile.ttft_b, profile.ttft_c) != (0.0, 0.0, 0.0)


def has_decode_model(profile: Profile) -> bool:
    """Return True when `profile` carries a measured or nominal decode latency model."""
    return (profile.tpot_slope, profile.tpot_request_slope, profile.tpot_intercept) != (
        0.0,
        0.0,
        0.0,
    )


def profiles_homogeneous(profiles: Sequence[Profile]) -> bool:
    """Return True when every profile in `profiles` shares one capacity signature."""
    if len(profiles) <= 1:
        return True
    first = profile_shape(profiles[0])
    return all(profile_shape(profile) == first for profile in profiles[1:])


def evidence_matches(saved: object, row: Profile) -> bool:
    """Return True when `saved` deserializes to a profile equal to `row`."""
    if not isinstance(saved, dict):
        return False
    try:
        return Profile(**saved) == row
    except (TypeError, ValueError):
        return False


def decode_evidence_problems(
    profile: Profile,
    *,
    max_fit_mape: float,
    max_cv_mape: float,
) -> list[str]:
    """Check `profile`'s decode domain and MAPE bounds and return any validation errors."""
    iid = profile.iid
    problems = []
    if profile.decode_min_requests == profile.decode_max_requests:
        problems.append(
            f"{iid} decode request domain is a single point "
            f"({profile.decode_min_requests}); the sweep must span both axes independently"
        )
    if profile.decode_min_kv_tokens == profile.decode_max_kv_tokens:
        problems.append(
            f"{iid} decode KV token domain is a single point "
            f"({profile.decode_min_kv_tokens}); the sweep must span both axes independently"
        )
    if profile.decode_fit_mape is None:
        problems.append(f"{iid} carries no decode_fit_mape evidence")
    elif profile.decode_fit_mape > max_fit_mape:
        problems.append(
            f"{iid} decode_fit_mape {profile.decode_fit_mape:.4f} exceeds the "
            f"profile-validation limit {max_fit_mape:g}"
        )
    if profile.decode_cv_mape is None:
        problems.append(f"{iid} carries no decode_cv_mape evidence")
    elif profile.decode_cv_mape > max_cv_mape:
        problems.append(
            f"{iid} decode_cv_mape {profile.decode_cv_mape:.4f} exceeds the "
            f"profile-validation limit {max_cv_mape:g}"
        )
    return problems


def host_cached_evidence_problems(
    profile: Profile, *, max_cv_mape: float = MAX_HOST_CACHED_CV_MAPE
) -> list[str]:
    """Check `profile`'s host-cached domain, CV error, and monotonicity when present."""
    if profile.host_cached_ttft_a is None:
        return []
    iid = profile.iid
    problems: list[str] = []
    if profile.host_cached_min_prefix_tokens == profile.host_cached_max_prefix_tokens:
        problems.append(
            f"{iid} host-cached prefix domain is a single point "
            f"({profile.host_cached_min_prefix_tokens}); the sweep must span multiple prefixes"
        )
    if profile.host_cached_min_suffix_tokens == profile.host_cached_max_suffix_tokens:
        problems.append(
            f"{iid} host-cached suffix domain is a single point "
            f"({profile.host_cached_min_suffix_tokens}); the sweep must span multiple suffixes"
        )
    if profile.host_cached_cv_mape is None:
        problems.append(f"{iid} carries no host_cached_cv_mape evidence")
    elif profile.host_cached_cv_mape > max_cv_mape:
        problems.append(
            f"{iid} host_cached_cv_mape {profile.host_cached_cv_mape:.4f} exceeds the "
            f"profile-validation limit {max_cv_mape:g}"
        )
    prefix = profile.host_cached_max_prefix_tokens
    suffix = profile.host_cached_min_suffix_tokens
    if prefix is not None and suffix is not None:
        host_s = profile.host_cached_prefill_time(prefix, 0, suffix)
        cold_s = profile.prefill_time(prefix + suffix)
        if host_s is None or not math.isfinite(host_s):
            problems.append(f"{iid} host-cached prefill prediction is unreadable")
        elif host_s > cold_s:
            problems.append(
                f"{iid} host-cached prefill {host_s:.4f}s exceeds cold prefill {cold_s:.4f}s "
                f"at prefix {prefix}, suffix {suffix}"
            )
    if (
        profile.cached_ttft_a is not None
        and profile.cached_min_prefix_tokens is not None
        and profile.cached_max_prefix_tokens is not None
        and profile.cached_min_suffix_tokens is not None
        and profile.cached_max_suffix_tokens is not None
        and profile.host_cached_min_prefix_tokens is not None
        and profile.host_cached_max_prefix_tokens is not None
        and profile.host_cached_min_suffix_tokens is not None
        and profile.host_cached_max_suffix_tokens is not None
    ):
        overlap_prefix_lo = max(
            profile.cached_min_prefix_tokens, profile.host_cached_min_prefix_tokens
        )
        overlap_prefix_hi = min(
            profile.cached_max_prefix_tokens, profile.host_cached_max_prefix_tokens
        )
        overlap_suffix_lo = max(
            profile.cached_min_suffix_tokens, profile.host_cached_min_suffix_tokens
        )
        overlap_suffix_hi = min(
            profile.cached_max_suffix_tokens, profile.host_cached_max_suffix_tokens
        )
        if overlap_prefix_lo <= overlap_prefix_hi and overlap_suffix_lo <= overlap_suffix_hi:
            overlap_host = profile.host_cached_prefill_time(overlap_prefix_hi, 0, overlap_suffix_lo)
            overlap_gpu = profile.cached_prefill_time(overlap_prefix_hi, overlap_suffix_lo)
            if (
                overlap_host is not None
                and overlap_gpu is not None
                and math.isfinite(overlap_host)
                and overlap_host < overlap_gpu
            ):
                problems.append(
                    f"{iid} host-cached prefill {overlap_host:.4f}s is faster than GPU-cached "
                    f"prefill {overlap_gpu:.4f}s at prefix {overlap_prefix_hi}, "
                    f"suffix {overlap_suffix_lo}"
                )
    return problems
