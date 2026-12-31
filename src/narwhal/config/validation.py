"""Cross-field validation rules for `FleetConfig` and `EngineContract`."""

from __future__ import annotations

import math
import re
from typing import TYPE_CHECKING

from ..backends import load as load_backend
from ..deployment.spec.warm_standby import (
    MAX_HOST_RAM_RESERVE_GIB,
    parse_quantity_bytes,
    validate_tmpfs_path,
)
from ..engines.connector import EngineShape, transfer_pair_problems
from ..types import Role, RoleModel
from .model import CONTRACT_INT_FIELDS, HardwareSpec, checks_handshake

if TYPE_CHECKING:
    from .model import EngineContract, FleetConfig, SharedDeviceAllocation


def validate(config: FleetConfig, source: str = "config") -> None:
    """Validate `config` across all sections and raise `ValueError` listing every problem."""
    problems: list[str] = []
    _check_limits(config, problems)
    _check_reactive(config, problems)
    _check_health(config, problems)
    _check_backend(config, problems)
    _check_pool_minimums(config, problems)
    _check_autoscaling(config, problems)
    _check_warm_standby(config, problems)
    _check_contract(config, problems)
    _check_hardware(config, problems)
    _check_shared_devices(config, problems)
    _check_profiles(config, problems)
    if problems:
        raise ValueError(f"{source}: " + "; ".join(problems))


def _check_limits(config: FleetConfig, problems: list[str]) -> None:
    try:
        config.serving.validate()
    except ValueError as exc:
        problems.append(str(exc))
    positive = [
        ("slo.ttft_s", config.slo.ttft_s),
        ("slo.tpot_s", config.slo.tpot_s),
        ("controller.thresholds.expand", config.thresholds.expand),
        ("controller.monitor_interval_s", config.monitor_interval_s),
        ("engine.tokenize_timeout_s", config.tokenize_timeout_s),
        ("engine.pool_timeout_s", config.pool_timeout_s),
        ("engine.connect_timeout_s", config.connect_timeout_s),
        ("engine.health_timeout_s", config.health_timeout_s),
        ("serving.request_timeout_s", config.request_timeout_s),
        ("serving.prefill_timeout_s", config.prefill_timeout_s),
        ("engine.chars_per_token", config.chars_per_token),
        ("engine.first_token_timeout_s", config.first_token_timeout_s),
    ]
    for name, value in positive:
        if value <= 0:
            problems.append(f"{name} must be positive, got {value}")
    for name, value in (
        ("serving.prefill_timeout_s", config.prefill_timeout_s),
        ("engine.first_token_timeout_s", config.first_token_timeout_s),
    ):
        if value > config.request_timeout_s:
            problems.append(
                f"{name} {value} exceeds serving.request_timeout_s "
                f"{config.request_timeout_s}: the request expires before this phase limit"
            )
    not_negative = [
        ("slo.router_overhead_s", config.slo.router_overhead_s),
        ("controller.thresholds.shrink", config.thresholds.shrink),
        ("controller.thresholds.cooldown_s", config.thresholds.cooldown_s),
        ("controller.thresholds.dwell_s", config.thresholds.dwell_s),
        ("controller.reactive.movement_margin", config.reactive_movement_margin),
        ("serving.graceful_timeout_s", config.graceful_timeout_s),
        ("engine.decode_read_timeout_s", config.decode_read_timeout_s),
        ("controller.thresholds.flip_resident_guard", config.thresholds.flip_resident_guard),
        ("recovery.liveness_every", config.liveness_every),
    ]
    for name, value in not_negative:
        if value < 0:
            problems.append(f"{name} must be nonnegative, got {value}")
    if not float(config.graceful_timeout_s).is_integer():
        problems.append("serving.graceful_timeout_s must be whole seconds")

    if config.thresholds.panic_ratio != 0.0 and config.thresholds.panic_ratio < 1.0:
        problems.append(
            "controller.thresholds.panic_ratio must be 0 (off) or at least 1, "
            f"got {config.thresholds.panic_ratio}"
        )
    at_least_one = [
        ("controller.thresholds.sustained_intervals", config.thresholds.sustained_intervals),
        ("controller.monitor_failure_limit", config.monitor_failure_limit),
        ("recovery.eject_after", config.eject_after),
        ("recovery.readmit_every", config.readmit_every),
        ("recovery.liveness_misses", config.liveness_misses),
        ("serving.max_connections", config.max_connections),
        ("controller.flip_history", config.flip_history),
    ]
    for name, value in at_least_one:
        if value < 1:
            problems.append(f"{name} must be at least 1, got {value}")
    if config.control_connections < 0:
        problems.append(
            f"engine.control_connections must be nonnegative, got {config.control_connections}"
        )
    elif config.control_connections == 0:
        config.control_connections = config.resolved_control_connections()

    if config.slo.origin not in ("configured", "derived"):
        problems.append(f"slo.origin must be 'configured' or 'derived', got {config.slo.origin!r}")
    if config.admission not in ("predictive", "open"):
        problems.append(
            f"serving.admission must be 'predictive' or 'open', got {config.admission!r}"
        )
    if config.admission_margin < 0:
        problems.append(
            f"serving.admission_margin must be nonnegative, got {config.admission_margin}"
        )
    if config.failure_quarantine_s < 0:
        problems.append(
            f"recovery.failure_quarantine_s must be nonnegative, got {config.failure_quarantine_s}"
        )


def _check_reactive(config: FleetConfig, problems: list[str]) -> None:
    for name, value in (
        ("controller.reactive.window_s", config.reactive_window_s),
        ("controller.reactive.utilization", config.reactive_utilization),
        ("controller.reactive.demand_floor", config.reactive_demand_floor),
        ("controller.reactive.step_s", config.reactive_step_s),
        ("controller.reactive.evidence_span_s", config.reactive_evidence_span_s),
        ("controller.reactive.evidence_max_span_s", config.reactive_evidence_max_span_s),
    ):
        if value <= 0:
            problems.append(f"{name} must be positive, got {value}")
    for name, value in (
        ("controller.reactive.confirmations", config.reactive_confirmations),
        ("controller.reactive.min_arrivals", config.reactive_min_arrivals),
        ("controller.reactive.evidence_min_arrivals", config.reactive_evidence_min_arrivals),
    ):
        if value < 1:
            problems.append(f"{name} must be at least 1, got {value}")
    if config.reactive_utilization > 1.0:
        problems.append(
            "controller.reactive.utilization is a fraction of an instance, got "
            f"{config.reactive_utilization}"
        )
    if config.reactive_movement_margin >= 1.0:
        problems.append(
            "controller.reactive.movement_margin must be below 1, got "
            f"{config.reactive_movement_margin}"
        )
    if config.reactive_demand_rise_tolerance < 0:
        problems.append(
            "controller.reactive.demand_rise_tolerance must be nonnegative, got "
            f"{config.reactive_demand_rise_tolerance}"
        )
    if config.reactive_evidence_span_s > config.reactive_evidence_max_span_s:
        problems.append(
            f"controller.reactive.evidence_span_s {config.reactive_evidence_span_s} exceeds "
            "controller.reactive.evidence_max_span_s "
            f"{config.reactive_evidence_max_span_s}: the "
            "minimum evidence duration cannot outlast the bounded lookback"
        )
    if config.reactive_evidence_max_span_s > config.reactive_window_s:
        problems.append(
            "controller.reactive.evidence_max_span_s "
            f"{config.reactive_evidence_max_span_s} exceeds controller.reactive.window_s "
            f"{config.reactive_window_s}: a demand window shorter "
            "than the bounded evidence lookback cannot collect it"
        )
    _check_correction(
        "decode",
        config.reactive_decode_correction_min,
        config.reactive_decode_correction_max,
        config.reactive_decode_correction_alpha,
        config.reactive_decode_correction_min_samples,
        problems,
    )
    _check_correction(
        "prefill",
        config.reactive_prefill_correction_min,
        config.reactive_prefill_correction_max,
        config.reactive_prefill_correction_alpha,
        config.reactive_prefill_correction_min_samples,
        problems,
    )
    if config.thresholds.shrink >= config.thresholds.expand:
        problems.append(
            f"controller.thresholds.shrink {config.thresholds.shrink} must be below "
            "controller.thresholds.expand "
            f"{config.thresholds.expand}: the band between them is where the "
            f"pool holds still"
        )


def _check_correction(
    phase: str, low: float, high: float, alpha: float, samples: int, problems: list[str]
) -> None:
    name = f"controller.reactive.{phase}_correction"
    if low <= 0:
        problems.append(f"{name}_min must be positive, got {low}")
    if high < low:
        problems.append(f"{name}_max must be at least {name}_min")
    if not 0 < alpha <= 1:
        problems.append(f"{name}_alpha must be in (0, 1], got {alpha}")
    if samples < 1:
        problems.append(f"{name}_min_samples must be at least 1")


def _check_health(config: FleetConfig, problems: list[str]) -> None:
    if config.health_drift_band <= 1.0:
        problems.append(
            f"recovery.health.drift_band must exceed 1.0, got {config.health_drift_band}"
        )
    for name, value in (
        ("recovery.health.window_s", config.health_window_s),
        ("recovery.health.min_samples", config.health_min_samples),
        ("recovery.health.probation_windows", config.health_probation_windows),
        ("recovery.health.evict_windows", config.health_evict_windows),
        ("recovery.health.recovery_windows", config.health_recovery_windows),
    ):
        if value < 1:
            problems.append(f"{name} must be at least 1, got {value}")
    if config.monitor_interval_s > 0 and config.health_window_s >= 1:
        nominal_samples = math.floor(config.health_window_s / config.monitor_interval_s)
        if nominal_samples < config.health_min_samples:
            problems.append(
                f"recovery.health.min_samples {config.health_min_samples} exceeds the nominal "
                f"{nominal_samples} samples per recovery.health.window_s "
                f"{config.health_window_s} at controller.monitor_interval_s "
                f"{config.monitor_interval_s}"
            )
    if config.health_evict_windows < config.health_probation_windows:
        problems.append(
            f"recovery.health.evict_windows {config.health_evict_windows} is below "
            "recovery.health.probation_windows "
            f"{config.health_probation_windows}: ejection "
            "is only reachable after probation"
        )
    if config.health_probation_penalty_s < 0:
        problems.append(
            "recovery.health.probation_penalty_s must be nonnegative, got "
            f"{config.health_probation_penalty_s}"
        )
    if config.health_relative_band < 0:
        problems.append(
            f"recovery.health.relative_band must be nonnegative, got {config.health_relative_band}"
        )


def _check_backend(config: FleetConfig, problems: list[str]) -> None:
    try:
        backend = load_backend(config.backend)
    except ValueError as exc:
        problems.append(str(exc))
    else:
        try:
            backend.connector(config.connector)
        except ValueError as exc:
            problems.append(str(exc))
        else:
            model = backend.role_switcher(config.connector).model
            if model is RoleModel.FIXED and not all(spec.pin for spec in config.engines):
                problems.append(
                    f"engine.connector {config.connector!r} keeps {backend.label} engine roles "
                    "fixed; set pin on every engine"
                )
            if config.serving.prefill_on_decode is True and model is not RoleModel.ROUTER:
                problems.append(
                    f"serving.prefill_on_decode needs engines that serve either leg; "
                    f"engine.connector {config.connector!r} binds each {backend.label} engine "
                    "to its role"
                )
        if config.serving.media_domains and not backend.media_domains:
            problems.append(
                f"serving.media_domains must be empty: Narwhal does not support it for "
                f"{backend.label} engines"
            )
        if config.dialect != backend.dialect.name:
            problems.append(
                f"backend {backend.name!r} has no dialect {config.dialect!r}: "
                f"its dialect is {backend.dialect.name}"
            )


def _check_pool_minimums(config: FleetConfig, problems: list[str]) -> None:
    if not isinstance(config.advisory, bool):
        problems.append("controller.advisory must be a boolean")
    if not isinstance(config.reactive_decode_recovery, bool):
        problems.append("controller.reactive.decode_recovery must be a boolean")
    if not isinstance(config.min_prefill, int) or isinstance(config.min_prefill, bool):
        problems.append("controller.min_prefill must be an integer")
    elif config.min_prefill < 1:
        problems.append(f"controller.min_prefill must be at least 1, got {config.min_prefill}")
    if not isinstance(config.min_decode, int) or isinstance(config.min_decode, bool):
        problems.append("controller.min_decode must be an integer")
    elif config.min_decode < 1:
        problems.append(f"controller.min_decode must be at least 1, got {config.min_decode}")
    if not isinstance(config.opening_prefill, int) or isinstance(config.opening_prefill, bool):
        problems.append("controller.opening_prefill must be an integer")
    elif config.opening_prefill < 0:
        problems.append(
            f"controller.opening_prefill must be nonnegative, got {config.opening_prefill}"
        )
    if (
        isinstance(config.min_prefill, int)
        and not isinstance(config.min_prefill, bool)
        and isinstance(config.min_decode, int)
        and not isinstance(config.min_decode, bool)
        and config.min_prefill >= 1
        and config.min_decode >= 1
        and config.engines
        and config.min_prefill + config.min_decode > len(config.engines)
        and not (len(config.engines) == 1 and config.min_prefill == 1 and config.min_decode == 1)
    ):
        if config.min_decode == 1:
            problems.append(
                f"controller.min_prefill {config.min_prefill} permits zero decode engines "
                f"in a fleet of {len(config.engines)}; at most {len(config.engines) - 1}"
            )
        else:
            problems.append(
                f"controller.min_prefill {config.min_prefill} plus controller.min_decode "
                f"{config.min_decode} "
                f"exceeds the fleet size {len(config.engines)}"
            )
    valid_floors = (
        isinstance(config.min_prefill, int)
        and not isinstance(config.min_prefill, bool)
        and isinstance(config.min_decode, int)
        and not isinstance(config.min_decode, bool)
        and config.min_prefill >= 1
        and config.min_decode >= 1
        and len(config.engines) > 1
    )
    if valid_floors:
        prefill_capable = [e for e in config.engines if not (e.pin and e.role is Role.DECODE)]
        decode_capable = [e for e in config.engines if not (e.pin and e.role is Role.PREFILL)]
        if len(prefill_capable) < config.min_prefill:
            problems.append(
                f"only {len(prefill_capable)} engine(s) can serve prefill, fewer than "
                f"controller.min_prefill ({config.min_prefill})"
            )
        if len(decode_capable) < config.min_decode:
            problems.append(
                f"only {len(decode_capable)} engine(s) can serve decode, fewer than "
                f"controller.min_decode ({config.min_decode})"
            )
        pinned_decode = [e for e in config.engines if e.pin and e.role is Role.DECODE]
        swing = [e for e in config.engines if not e.pin]
        if pinned_decode and swing:
            floor = config.min_prefill + config.min_decode
            for engine in pinned_decode:
                surviving = [e for e in config.engines if e.iid != engine.iid]
                surviving_prefill = sum(not (e.pin and e.role is Role.DECODE) for e in surviving)
                surviving_decode = sum(not (e.pin and e.role is Role.PREFILL) for e in surviving)
                if (
                    len(surviving) < floor
                    or surviving_prefill < config.min_prefill
                    or surviving_decode < config.min_decode
                ):
                    problems.append(
                        f"losing pinned decode engine {engine.iid} leaves {len(surviving)} "
                        f"surviving engine(s) ({surviving_prefill} prefill-capable, "
                        f"{surviving_decode} decode-capable), below controller.min_prefill "
                        f"({config.min_prefill}) + controller.min_decode ({config.min_decode})"
                    )


_AUTOSCALING_SHAPE = re.compile(r"^gpu[1-9][0-9]*(-s[1-9][0-9]*)?$")


def _check_autoscaling(config: FleetConfig, problems: list[str]) -> None:
    """Validate optional `autoscaling` bounds, utilization targets, and cooldowns."""
    policy = config.autoscaling
    if policy is None:
        return
    if not isinstance(policy.enabled, bool):
        problems.append("autoscaling.enabled must be a boolean")
    if not isinstance(policy.advisory, bool):
        problems.append("autoscaling.advisory must be a boolean")
    for name, minimum in (
        ("min_engines", 0),
        ("max_engines", 0),
        ("refusal_count_trigger", 1),
        ("scale_up_confirmations", 1),
        ("scale_down_confirmations", 1),
    ):
        value = getattr(policy, name)
        if not isinstance(value, int) or isinstance(value, bool):
            problems.append(f"autoscaling.{name} must be an integer")
        elif minimum == 0 and value < 0:
            problems.append(f"autoscaling.{name} must be nonnegative, got {value}")
        elif minimum == 1 and value < 1:
            problems.append(f"autoscaling.{name} must be at least 1, got {value}")
    if not 0 < policy.target_utilization <= 1.0:
        problems.append(
            f"autoscaling.target_utilization must be in (0, 1], got {policy.target_utilization}"
        )
    if not 0 < policy.kv_headroom_ratio <= 1.0:
        problems.append(
            f"autoscaling.kv_headroom_ratio must be in (0, 1], got {policy.kv_headroom_ratio}"
        )
    if policy.refusal_window_s <= 0:
        problems.append(
            f"autoscaling.refusal_window_s must be positive, got {policy.refusal_window_s}"
        )
    if policy.poll_interval_s <= 0:
        problems.append(
            f"autoscaling.poll_interval_s must be positive, got {policy.poll_interval_s}"
        )
    for name in ("scale_up_cooldown_s", "scale_down_cooldown_s", "scale_down_stabilization_s"):
        value = getattr(policy, name)
        if value < 0:
            problems.append(f"autoscaling.{name} must be nonnegative, got {value}")
    if not 0 <= policy.hysteresis_margin < 1.0:
        problems.append(
            f"autoscaling.hysteresis_margin must be in [0, 1), got {policy.hysteresis_margin}"
        )
    seen_shapes: set[str] = set()
    for shape in policy.swing_shapes:
        if not isinstance(shape, str) or not _AUTOSCALING_SHAPE.fullmatch(shape):
            problems.append(
                f"autoscaling.swing_shapes entry {shape!r} must name a shape group such as gpu2"
            )
        elif shape in seen_shapes:
            problems.append(f"autoscaling.swing_shapes repeats shape {shape!r}")
        else:
            seen_shapes.add(shape)
    valid_bounds = (
        isinstance(policy.min_engines, int)
        and not isinstance(policy.min_engines, bool)
        and isinstance(policy.max_engines, int)
        and not isinstance(policy.max_engines, bool)
    )
    valid_floors = (
        isinstance(config.min_prefill, int)
        and not isinstance(config.min_prefill, bool)
        and isinstance(config.min_decode, int)
        and not isinstance(config.min_decode, bool)
    )
    role_floor = config.min_prefill + config.min_decode if valid_floors else 2
    pinned = sum(1 for spec in config.engines if spec.pin)
    pinned_prefill = sum(1 for spec in config.engines if spec.pin and spec.role is Role.PREFILL)
    pinned_decode = sum(1 for spec in config.engines if spec.pin and spec.role is Role.DECODE)
    min_viable = (
        max(
            2,
            role_floor,
            pinned,
            pinned_decode + config.min_prefill,
            pinned_prefill + config.min_decode,
        )
        if valid_floors
        else max(2, pinned)
    )
    if valid_bounds and policy.enabled:
        if policy.min_engines < 2:
            problems.append(
                f"autoscaling.min_engines must be at least 2 when enabled, got {policy.min_engines}"
            )
        elif valid_floors and policy.min_engines < role_floor:
            problems.append(
                f"autoscaling.min_engines {policy.min_engines} is below "
                f"controller.min_prefill plus controller.min_decode ({role_floor})"
            )
        elif len(config.engines) > 1 and policy.min_engines < min_viable:
            problems.append(
                f"autoscaling.min_engines {policy.min_engines} is below minimum viable "
                f"engine count {min_viable} required by pinned engines and role floors"
            )
        if policy.max_engines < max(2, policy.min_engines):
            problems.append(
                f"autoscaling.max_engines {policy.max_engines} must be at least "
                f"autoscaling.min_engines {policy.min_engines}"
            )
    elif (
        valid_bounds
        and valid_floors
        and policy.min_engines > 0
        and len(config.engines) > 1
        and policy.min_engines < role_floor
    ):
        problems.append(
            f"autoscaling.min_engines {policy.min_engines} is below "
            f"controller.min_prefill plus controller.min_decode ({role_floor})"
        )
    elif (
        valid_bounds
        and policy.min_engines > 0
        and len(config.engines) > 1
        and policy.min_engines < min_viable
    ):
        problems.append(
            f"autoscaling.min_engines {policy.min_engines} is below minimum viable "
            f"engine count {min_viable} required by pinned engines and role floors"
        )
    if valid_bounds and policy.max_engines > 0:
        if policy.min_engines > policy.max_engines:
            problems.append(
                f"autoscaling.max_engines {policy.max_engines} must be at least "
                f"autoscaling.min_engines {policy.min_engines}"
            )
        if valid_floors and len(config.engines) > 1 and policy.max_engines < role_floor:
            problems.append(
                f"autoscaling.max_engines {policy.max_engines} is below "
                f"controller.min_prefill plus controller.min_decode ({role_floor})"
            )
        if pinned > policy.max_engines:
            problems.append(
                f"autoscaling.max_engines {policy.max_engines} is below pinned engine count "
                f"{pinned}"
            )
        elif (
            valid_floors
            and len(config.engines) > 1
            and policy.max_engines >= role_floor
            and policy.max_engines < min_viable
        ):
            problems.append(
                f"autoscaling.max_engines {policy.max_engines} is below minimum viable "
                f"engine count {min_viable} required by pinned engines and role floors"
            )
    if seen_shapes and config.engines:
        resolved_hw = {
            spec.iid: hw
            for spec in config.engines
            if (hw := config.engine_hardware(spec)) is not None
        }
        if len(resolved_hw) == len(config.engines):
            from ..deployment.launch_engine import engine_set

            counts = {
                f"engine-{idx}": resolved_hw[spec.iid].accelerators_per_engine
                for idx, spec in enumerate(config.engines, start=1)
            }
            pods = engine_set.engine_pods(counts)
            by_shape: dict[str, list[bool]] = {}
            parallel_by_shape: dict[str, set[tuple[int, int, bool, bool, int]]] = {}
            for idx, spec in enumerate(config.engines, start=1):
                pod = pods[f"engine-{idx}"]
                group = pod.group if pod.group is not None else f"gpu{pod.gpus}"
                by_shape.setdefault(group, []).append(spec.pin)
                hw = resolved_hw[spec.iid]
                parallel_by_shape.setdefault(group, set()).add(
                    (
                        hw.tensor_parallel,
                        hw.data_parallel,
                        hw.expert_parallel,
                        hw.dwdp,
                        hw.dcp_size,
                    )
                )
            warm_enabled = config.warm_standby is not None and config.warm_standby.enabled
            for shape in policy.swing_shapes:
                if not _AUTOSCALING_SHAPE.fullmatch(shape):
                    continue
                if shape not in by_shape:
                    known = ", ".join(sorted(by_shape))
                    problems.append(
                        f"autoscaling.swing_shapes names unknown shape {shape!r}; "
                        f"fleet shapes are {known}"
                    )
                elif all(by_shape[shape]):
                    problems.append(f"autoscaling.swing_shapes targets pinned shape {shape!r}")
                elif not warm_enabled and any(by_shape[shape]):
                    problems.append(
                        f"autoscaling.swing_shapes targets pinned shape {shape!r} mixing "
                        "pinned and unpinned engines"
                    )
                elif not warm_enabled and len(parallel_by_shape.get(shape, set())) > 1:
                    problems.append(
                        f"autoscaling.swing_shapes targets shape {shape!r} with mixed parallel "
                        "layouts"
                    )


def _check_warm_standby(config: FleetConfig, problems: list[str]) -> None:
    """Validate optional `warm_standby` bounds, size limit, and tmpfs path."""
    warm = config.warm_standby
    if warm is None:
        return
    if not isinstance(warm.enabled, bool):
        problems.append("warm_standby.enabled must be a boolean")
    if (
        not isinstance(warm.min_host_ram_reserve_gib, int)
        or isinstance(warm.min_host_ram_reserve_gib, bool)
        or not 1 <= warm.min_host_ram_reserve_gib <= MAX_HOST_RAM_RESERVE_GIB
    ):
        problems.append(
            "warm_standby.min_host_ram_reserve_gib must be an integer from 1 to "
            f"{MAX_HOST_RAM_RESERVE_GIB}, got {warm.min_host_ram_reserve_gib}"
        )
    if warm.enabled and not warm.size_limit:
        problems.append("warm_standby.size_limit is required when warm_standby.enabled is true")
    if warm.size_limit:
        try:
            parse_quantity_bytes(warm.size_limit, "warm_standby.size_limit")
        except ValueError as error:
            problems.append(str(error))
    if warm.tmpfs_path:
        try:
            validate_tmpfs_path(warm.tmpfs_path, "warm_standby.tmpfs_path")
        except ValueError as error:
            problems.append(str(error))


def _check_contract(config: FleetConfig, problems: list[str]) -> None:
    if config.engine_restart_policy not in ("individual", "whole_wave"):
        problems.append("recovery.engine_restart_policy must be 'individual' or 'whole_wave'")
    if config.engine_restart_policy == "whole_wave":
        if config.engine_contract is None or config.contract_missing():
            problems.append(
                "recovery.engine_restart_policy whole_wave requires a complete engine_contract"
            )
        if config.liveness_every <= 0:
            problems.append(
                "recovery.engine_restart_policy whole_wave requires recovery.liveness_every > 0"
            )
    if config.engine_contract is not None:
        problems.extend(
            contract_problems(config.engine_contract, config.attested_fields(), config.backend)
        )


def contract_problems(
    contract: EngineContract, attested: frozenset[str] | None, backend: str, label: str = ""
) -> list[str]:
    """Validate `contract` against `attested` fields for `backend` and return any errors."""
    label = label or "engine_contract"
    problems = []
    if not contract.engine_version:
        problems.append(f"{label}.engine_version is required")
    if not contract.connector:
        problems.append(f"{label}.connector is required")
    if checks_handshake(attested) and contract.enforce_handshake_compat is not True:
        problems.append(
            f"{label}.enforce_handshake_compat must stay true; "
            "disabling the connector's compatibility check permits silent corruption"
        )
    if attested is not None:
        problems.extend(
            f"{label}.{name} is not attested by backend {backend!r}; leave it unset"
            for name, value in contract.fields().items()
            if name not in attested and value not in (None, "", 0)
        )
    if contract.image_digest and not re.fullmatch(r"sha256:[0-9a-f]{64}", contract.image_digest):
        problems.append(f"{label}.image_digest must be an immutable sha256:<64 hex> digest")
    problems.extend(
        f"{label}.{name} must be nonnegative"
        for name in CONTRACT_INT_FIELDS
        if getattr(contract, name) < 0
    )
    return problems


def _check_hardware_spec(
    hardware: HardwareSpec,
    prefix: str,
    problems: list[str],
    *,
    kv_heads: int | None = None,
    mla: bool = False,
) -> bool:
    start = len(problems)
    if not hardware.accelerator:
        problems.append(f"{prefix}.accelerator is required")
    if hardware.accelerators_per_engine < 1:
        problems.append(f"{prefix}.accelerators_per_engine must be at least 1")
    if hardware.tensor_parallel < 1:
        problems.append(f"{prefix}.tensor_parallel must be at least 1")
    if hardware.data_parallel < 1:
        problems.append(f"{prefix}.data_parallel must be at least 1")
    if hardware.dcp_size < 1:
        problems.append(f"{prefix}.dcp_size must be at least 1")
    elif hardware.tensor_parallel >= 1 and (
        hardware.dcp_size > hardware.tensor_parallel
        or hardware.tensor_parallel % hardware.dcp_size != 0
    ):
        problems.append(
            f"{prefix}.dcp_size ({hardware.dcp_size}) must divide {prefix}.tensor_parallel "
            f"({hardware.tensor_parallel})"
        )
    if hardware.dwdp and not hardware.expert_parallel:
        problems.append(f"{prefix}.dwdp requires {prefix}.expert_parallel to be true")
    if (
        hardware.accelerators_per_engine >= 1
        and hardware.tensor_parallel >= 1
        and hardware.data_parallel >= 1
    ):
        wide = (
            hardware.data_parallel > 1
            or hardware.expert_parallel
            or hardware.dwdp
            or hardware.dcp_size > 1
        )
        ranks = hardware.parallel_ranks
        if wide:
            if ranks != hardware.accelerators_per_engine:
                problems.append(
                    f"{prefix}.data_parallel ({hardware.data_parallel}) * "
                    f"{prefix}.tensor_parallel ({hardware.tensor_parallel}) must equal "
                    f"{prefix}.accelerators_per_engine ({hardware.accelerators_per_engine})"
                )
        elif hardware.tensor_parallel > hardware.accelerators_per_engine:
            problems.append(
                f"{prefix}.tensor_parallel cannot exceed {prefix}.accelerators_per_engine"
            )
    if (
        not mla
        and kv_heads is not None
        and kv_heads > 0
        and hardware.tensor_parallel >= 1
        and hardware.dcp_size >= 1
        and hardware.tensor_parallel % hardware.dcp_size == 0
    ):
        kv_shards = hardware.tensor_parallel // hardware.dcp_size
        if kv_shards > 1 and kv_heads % kv_shards != 0 and kv_shards % kv_heads != 0:
            if hardware.dcp_size > 1:
                problems.append(
                    f"engine_contract.kv_heads ({kv_heads}) is not divisible "
                    f"by {prefix}.tensor_parallel / {prefix}.dcp_size ({kv_shards})"
                )
            else:
                problems.append(
                    f"engine_contract.kv_heads ({kv_heads}) is not divisible "
                    f"by {prefix}.tensor_parallel ({hardware.tensor_parallel})"
                )
    return len(problems) == start


def _check_hardware(config: FleetConfig, problems: list[str]) -> None:
    kv_heads = (
        config.engine_contract.kv_heads
        if config.engine_contract is not None and config.engine_contract.kv_heads > 0
        else None
    )
    mla = bool(
        config.engine_contract is not None
        and (
            config.engine_contract.mla is True
            or "MLA" in config.engine_contract.attention_backend.upper()
        )
    )
    valid = True
    if config.hardware is not None:
        valid = (
            _check_hardware_spec(config.hardware, "hardware", problems, kv_heads=kv_heads, mla=mla)
            and valid
        )
    with_own = [
        (engine.iid, engine.hardware) for engine in config.engines if engine.hardware is not None
    ]
    for iid, hardware in with_own:
        valid = (
            _check_hardware_spec(hardware, f"{iid}.hardware", problems, kv_heads=kv_heads, mla=mla)
            and valid
        )
    if config.hardware is None and with_own and len(with_own) != len(config.engines):
        missing = ", ".join(engine.iid for engine in config.engines if engine.hardware is None)
        problems.append(
            f"{missing}: per-engine hardware is required on every engine when fleet hardware is "
            "omitted"
        )
        return
    if not valid:
        return
    resolved = {
        engine.iid: hw
        for engine in config.engines
        if (hw := config.engine_hardware(engine)) is not None
    }
    if len(resolved) < 2:
        return
    accelerators = {hw.accelerator for hw in resolved.values()}
    if len(accelerators) > 1:
        problems.append("engines must share one hardware.accelerator")
    try:
        kv = load_backend(config.backend).connector(config.connector)
    except ValueError:
        return
    producers = [e.iid for e in config.engines if not (e.pin and e.role is Role.DECODE)]
    consumers = [e.iid for e in config.engines if not (e.pin and e.role is Role.PREFILL)]
    pairs = [(a, b) for a in producers for b in consumers if a != b]
    shapes = {
        iid: EngineShape(
            hw.tensor_parallel,
            data_parallel=hw.data_parallel,
            expert_parallel=hw.expert_parallel,
            dcp_size=hw.dcp_size,
        )
        for iid, hw in resolved.items()
    }
    problems.extend(transfer_pair_problems(kv, shapes, pairs=pairs, kv_heads=kv_heads, mla=mla))


def _check_shared_devices(config: FleetConfig, problems: list[str]) -> None:
    shared_groups: dict[str, list[tuple[str, SharedDeviceAllocation]]] = {}
    for engine in config.engines:
        allocation = engine.shared_device
        if allocation is None:
            continue
        if not allocation.group or not allocation.gpu_uuid:
            problems.append(f"{engine.iid}: shared_device requires group and gpu_uuid")
        for name in ("device_allowance", "gpu_memory_utilization"):
            fraction = getattr(allocation, name)
            if not math.isfinite(fraction) or not 0 < fraction <= 1:
                problems.append(f"{engine.iid}: shared_device.{name} must be above 0 and at most 1")
        shared_groups.setdefault(allocation.group, []).append((engine.iid, allocation))
    for group, members in shared_groups.items():
        identities = {(a.gpu_uuid, a.device_allowance) for _, a in members}
        if len(identities) != 1:
            problems.append(f"shared_device group {group}: GPU identity or allowance differs")
        if not 2 <= len(members) <= 8:
            problems.append(f"shared_device group {group}: requires two to eight engines")
        if (
            sum(a.gpu_memory_utilization for _, a in members)
            > members[0][1].device_allowance + 1e-12
        ):
            problems.append(f"shared_device group {group}: memory budgets exceed device allowance")


def _check_profiles(config: FleetConfig, problems: list[str]) -> None:
    for name, value in (
        (
            "profiles.max_decode_fit_mape",
            config.profile_validation.max_decode_fit_mape,
        ),
        (
            "profiles.max_decode_cv_mape",
            config.profile_validation.max_decode_cv_mape,
        ),
    ):
        if value <= 0:
            problems.append(f"{name} must be positive, got {value}")
    if config.profile_validation.max_decode_fit_mape > config.reactive_movement_margin:
        problems.append(
            "profiles.max_decode_fit_mape "
            f"{config.profile_validation.max_decode_fit_mape} "
            "exceeds controller.reactive.movement_margin "
            f"{config.reactive_movement_margin}"
        )
