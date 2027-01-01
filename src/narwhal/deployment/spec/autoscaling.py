"""Elastic autoscaling configuration parsing, bounds validation, and swing-shape checks."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ...types import RoleModel
from ..launch_engine import engine_set
from ..launch_engine.backend import engine_backend
from . import warm_standby
from .fleet_resource.identity import MAX_ENGINES

ENABLED_ENV = "NARWHAL_AUTOSCALING_ENABLED"
MIN_ENGINES_ENV = "NARWHAL_AUTOSCALING_MIN_ENGINES"
MAX_ENGINES_ENV = "NARWHAL_AUTOSCALING_MAX_ENGINES"
TARGET_UTILIZATION_ENV = "NARWHAL_AUTOSCALING_TARGET_UTILIZATION"
SCALE_DOWN_STABILIZATION_ENV = "NARWHAL_AUTOSCALING_SCALE_DOWN_STABILIZATION_S"
POLL_INTERVAL_ENV = "NARWHAL_AUTOSCALING_POLL_INTERVAL_S"
SWING_SHAPES_ENV = "NARWHAL_AUTOSCALING_SWING_SHAPES"

VARIABLES = (
    ENABLED_ENV,
    MIN_ENGINES_ENV,
    MAX_ENGINES_ENV,
    TARGET_UTILIZATION_ENV,
    SCALE_DOWN_STABILIZATION_ENV,
    POLL_INTERVAL_ENV,
    SWING_SHAPES_ENV,
)

DEFAULT_TARGET_UTILIZATION = 0.75
DEFAULT_SCALE_DOWN_STABILIZATION_S = 300.0
DEFAULT_POLL_INTERVAL_S = 15.0
MIN_FLEET_ENGINES = 2

SHAPE_PATTERN = r"^gpu[1-9][0-9]*(-s[1-9][0-9]*)?$"
_SHAPE_RE = re.compile(SHAPE_PATTERN)
_NODE_GPU_RE = re.compile(r"^NARWHAL_NODE_([1-9][0-9]*)_(?:GPUS_PER_ENGINE|GPU_IDS)$")
_NODE_PIN_RE = re.compile(r"^NARWHAL_NODE_([1-9][0-9]*)_PIN$")


@dataclass(frozen=True)
class AutoscalingSettings:
    """Validated NarwhalFleet `spec.autoscaling` bounds, hysteresis, and swing-shape settings."""

    enabled: bool
    min_engines: int
    max_engines: int
    target_utilization: float = DEFAULT_TARGET_UTILIZATION
    scale_down_stabilization_s: float = DEFAULT_SCALE_DOWN_STABILIZATION_S
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S
    swing_shapes: tuple[str, ...] = ()

    def to_fleet_config(self) -> dict[str, Any]:
        """Serialize autoscaling settings into a `fleet.json` `autoscaling` section."""
        return {
            "enabled": self.enabled,
            "advisory": False,
            "min_engines": self.min_engines,
            "max_engines": self.max_engines,
            "target_utilization": self.target_utilization,
            "scale_down_stabilization_s": self.scale_down_stabilization_s,
            "poll_interval_s": self.poll_interval_s,
            "swing_shapes": list(self.swing_shapes),
        }


def parse_shape_name(shape: str, field_name: str = "spec.autoscaling.swingShapes") -> str:
    """Validate one mixed-shape engine group name such as `gpu2` or `gpu2-s3`."""
    if not isinstance(shape, str) or not _SHAPE_RE.fullmatch(shape):
        raise ValueError(
            f"{field_name}: {shape!r} is not a valid engine shape group name, such as gpu2"
        )
    return shape


def _parse_float(raw: object, field_name: str) -> float:
    """Parse a finite decimal string or number for `field_name`."""
    if isinstance(raw, bool):
        raise ValueError(f"{field_name}: expected a number, got {raw!r}")
    try:
        value = float(str(raw))
    except ValueError:
        raise ValueError(f"{field_name}: expected a number, got {raw!r}") from None
    if not math.isfinite(value):
        raise ValueError(f"{field_name}: must be finite, got {raw!r}")
    return value


def _parse_int(raw: object, field_name: str) -> int:
    """Parse an integer value or decimal string for `field_name`."""
    if isinstance(raw, bool):
        raise ValueError(f"{field_name}: expected an integer, got {raw!r}")
    if isinstance(raw, int):
        return raw
    text = str(raw).strip()
    if not text or not re.fullmatch(r"-?[0-9]+", text):
        raise ValueError(f"{field_name}: expected an integer, got {raw!r}")
    return int(text)


def _fixed_role_model(backend_name: str | None, connector_name: str | None) -> bool:
    """Return True when the configured backend connector pins every engine role."""
    try:
        backend = engine_backend(backend_name or None)
        connector = connector_name or backend.default_connector
        return backend.role_switcher(connector).model is RoleModel.FIXED
    except ValueError:
        return False


def _env_value(env: Mapping[str, str], node: int, field: str, default: str = "") -> str:
    """Return a per-engine setting from `env`, falling back to the fleet-wide variable."""
    return env.get(f"NARWHAL_NODE_{node}_{field}", env.get(f"NARWHAL_{field}", default))


def parallel_shape_from_env(
    env: Mapping[str, str], node: int, gpus: int
) -> tuple[int, int, bool, bool, int]:
    """Derive `(tp, dp, ep, dwdp, dcp)` for engine `node` with `gpus` from launch env vars."""
    raw_dp = _env_value(env, node, "DATA_PARALLEL_SIZE", "").strip()
    dp = int(raw_dp) if raw_dp.isascii() and raw_dp.isdecimal() and int(raw_dp) >= 1 else 1
    raw_tp = _env_value(env, node, "TENSOR_PARALLEL_SIZE", "").strip()
    if raw_tp.isascii() and raw_tp.isdecimal() and int(raw_tp) >= 1:
        tp = int(raw_tp)
    else:
        tp = gpus // dp if gpus >= dp and gpus % dp == 0 else gpus
    ep = _env_value(env, node, "EXPERT_PARALLEL", "").strip().lower() == "true"
    dwdp = _env_value(env, node, "DWDP", "").strip().lower() == "true"
    raw_dcp = _env_value(env, node, "DCP_SIZE", "").strip()
    dcp = int(raw_dcp) if raw_dcp.isascii() and raw_dcp.isdecimal() and int(raw_dcp) >= 1 else 1
    return (tp, dp, ep, dwdp, dcp)


def _analyze_shapes(
    counts: Mapping[str, int],
    pinned_roles: set[str],
    parallel_by_role: Mapping[str, tuple[int, int, bool, bool, int]],
) -> tuple[dict[str, tuple[str, ...]], set[str], set[str], set[str]]:
    """Return `(shape_map, all_pinned_shapes, mixed_pin_shapes, mixed_parallel_shapes)`."""
    if not counts:
        return {}, set(), set(), set()
    pods = engine_set.engine_pods(counts)
    grouped: dict[str, list[str]] = {}
    for role, pod in pods.items():
        shape = pod.group if pod.group is not None else f"gpu{pod.gpus}"
        grouped.setdefault(shape, []).append(role)
    shape_map = {shape: tuple(roles) for shape, roles in grouped.items()}
    all_pinned = {
        shape
        for shape, roles in shape_map.items()
        if roles and all(r in pinned_roles for r in roles)
    }
    mixed_pin = {
        shape
        for shape, roles in shape_map.items()
        if roles and any(r in pinned_roles for r in roles) and shape not in all_pinned
    }
    mixed_parallel = {
        shape
        for shape, roles in shape_map.items()
        if len({parallel_by_role[r] for r in roles if r in parallel_by_role}) > 1
    }
    return shape_map, all_pinned, mixed_pin, mixed_parallel


def _inspect_spec_engines(
    engines_block: Mapping[str, Any],
    env: Mapping[str, str] | None = None,
) -> tuple[dict[str, tuple[str, ...]], set[str], set[str], set[str], tuple[int, int, int]]:
    """Extract shape groups, pin/parallel classifications, and pinned role counts from spec."""
    env = env or {}
    nodes = engines_block.get("nodes")
    if not isinstance(nodes, Sequence) or isinstance(nodes, (str, bytes)) or not nodes:
        return {}, set(), set(), set(), (0, 0, 0)
    default_per = engines_block.get("gpusPerEngine")
    launch_env = {
        str(item.get("name", "")): str(item.get("value", ""))
        for item in (engines_block.get("launch") or ())
        if isinstance(item, Mapping)
    }
    merged_env = {**launch_env, **env}
    counts: dict[str, int] = {}
    pinned_roles: set[str] = set()
    parallel_by_role: dict[str, tuple[int, int, bool, bool, int]] = {}
    pinned_prefill = 0
    pinned_decode = 0
    fixed_all = _fixed_role_model(
        merged_env.get("NARWHAL_ENGINE_BACKEND"),
        merged_env.get("NARWHAL_ENGINE_CONNECTOR"),
    )
    for idx, node in enumerate(nodes, start=1):
        role = f"engine-{idx}"
        if not isinstance(node, Mapping):
            continue
        is_pinned = (
            fixed_all
            or node.get("pin") is True
            or merged_env.get(f"NARWHAL_NODE_{idx}_PIN", "").strip().lower() == "true"
        )
        if is_pinned:
            pinned_roles.add(role)
            explicit_role = str(
                node.get("role") or merged_env.get(f"NARWHAL_NODE_{idx}_ROLE") or ""
            ).strip()
            if explicit_role == "prefill":
                pinned_prefill += 1
            elif explicit_role == "decode":
                pinned_decode += 1
        explicit = node.get("gpus")
        if explicit is not None and not isinstance(explicit, bool):
            counts[role] = int(explicit)
        else:
            raw_ids = merged_env.get(f"NARWHAL_NODE_{idx}_GPU_IDS", "")
            ids = [part for part in raw_ids.split(",") if part.strip()]
            if ids:
                counts[role] = len(ids)
            elif default_per is not None and not isinstance(default_per, bool):
                counts[role] = int(default_per)
        if role in counts:
            parallel_by_role[role] = parallel_shape_from_env(merged_env, idx, counts[role])
    pinned_counts = (len(pinned_roles), pinned_prefill, pinned_decode)
    if len(counts) != len(nodes):
        return {}, set(), set(), set(), pinned_counts
    shape_map, all_pinned, mixed_pin, mixed_parallel = _analyze_shapes(
        counts, pinned_roles, parallel_by_role
    )
    return shape_map, all_pinned, mixed_pin, mixed_parallel, pinned_counts


def configured_shapes(
    engines_block: Mapping[str, Any],
    env: Mapping[str, str] | None = None,
) -> tuple[dict[str, tuple[str, ...]], set[str]]:
    """Derive engine shape groups and pinned shapes from `spec.engines` or `env`."""
    shape_map, all_pinned, mixed_pin, _, _ = _inspect_spec_engines(engines_block, env)
    return shape_map, all_pinned | mixed_pin


def _inspect_env_engines(
    env: Mapping[str, str],
) -> tuple[dict[str, tuple[str, ...]], set[str], set[str], set[str], tuple[int, int, int]]:
    """Extract shape groups, pin/parallel classifications, and pinned role counts from env."""
    role_numbers = sorted(
        {
            int(match[1])
            for name in env
            if (match := re.fullmatch(r"NARWHAL_NODE_([1-9][0-9]*)_(?:SSH|KUBERNETES_NODE)", name))
        }
    )
    if not role_numbers:
        return {}, set(), set(), set(), (0, 0, 0)
    default_raw = env.get("NARWHAL_GPUS_PER_ENGINE", "").strip()
    default_per = int(default_raw) if default_raw.isdecimal() else None
    counts: dict[str, int] = {}
    pinned_roles: set[str] = set()
    parallel_by_role: dict[str, tuple[int, int, bool, bool, int]] = {}
    pinned_prefill = 0
    pinned_decode = 0
    fixed_all = _fixed_role_model(
        env.get("NARWHAL_ENGINE_BACKEND"),
        env.get("NARWHAL_ENGINE_CONNECTOR"),
    )
    for n in role_numbers:
        role = f"engine-{n}"
        is_pinned = fixed_all or env.get(f"NARWHAL_NODE_{n}_PIN", "").strip().lower() == "true"
        if is_pinned:
            pinned_roles.add(role)
            explicit_role = env.get(f"NARWHAL_NODE_{n}_ROLE", "").strip()
            if explicit_role == "prefill":
                pinned_prefill += 1
            elif explicit_role == "decode":
                pinned_decode += 1
        raw_per = env.get(f"NARWHAL_NODE_{n}_GPUS_PER_ENGINE", "").strip()
        if raw_per.isdecimal():
            counts[role] = int(raw_per)
        else:
            raw_ids = env.get(f"NARWHAL_NODE_{n}_GPU_IDS", "")
            ids = [part for part in raw_ids.split(",") if part.strip()]
            if ids:
                counts[role] = len(ids)
            elif default_per is not None:
                counts[role] = default_per
        if role in counts:
            parallel_by_role[role] = parallel_shape_from_env(env, n, counts[role])
    pinned_counts = (len(pinned_roles), pinned_prefill, pinned_decode)
    if len(counts) != len(role_numbers):
        return {}, set(), set(), set(), pinned_counts
    shape_map, all_pinned, mixed_pin, mixed_parallel = _analyze_shapes(
        counts, pinned_roles, parallel_by_role
    )
    return shape_map, all_pinned, mixed_pin, mixed_parallel, pinned_counts


def configured_shapes_from_env(
    env: Mapping[str, str],
) -> tuple[dict[str, tuple[str, ...]], set[str]]:
    """Derive engine shape groups and pinned shapes from stage environment variables."""
    shape_map, all_pinned, mixed_pin, _, _ = _inspect_env_engines(env)
    return shape_map, all_pinned | mixed_pin


def _shapes_from_counts(
    counts: Mapping[str, int], pinned_roles: set[str]
) -> tuple[dict[str, tuple[str, ...]], set[str]]:
    """Map shape group names to engine roles and identify shape groups containing pinned engines."""
    shape_map, all_pinned, mixed_pin, _ = _analyze_shapes(counts, pinned_roles, {})
    return shape_map, all_pinned | mixed_pin


def validate_swing_shapes(
    shapes: Sequence[str],
    *,
    known_shapes: Mapping[str, Sequence[str]] | None = None,
    pinned_shapes: set[str] | None = None,
    mixed_pin_shapes: set[str] | None = None,
    mixed_parallel_shapes: set[str] | None = None,
    field_name: str = "spec.autoscaling.swingShapes",
) -> tuple[str, ...]:
    """Validate swing shape names against syntax, uniqueness, known fleet shapes, and pins."""
    validated: list[str] = []
    seen: set[str] = set()
    for raw in shapes:
        name = parse_shape_name(raw, field_name)
        if name in seen:
            raise ValueError(f"{field_name}: duplicate shape {name!r}")
        seen.add(name)
        validated.append(name)
    if known_shapes:
        known = sorted(known_shapes)
        for name in validated:
            if name not in known_shapes:
                raise ValueError(
                    f"{field_name}: unknown engine shape {name!r}; fleet shapes are "
                    f"{', '.join(known)}"
                )
            if mixed_pin_shapes and name in mixed_pin_shapes:
                raise ValueError(
                    f"{field_name}: shape {name!r} mixes pinned and unpinned engines in one "
                    "engine shape group and cannot swing; separate pinned engines into another "
                    "GPU-count group"
                )
            if pinned_shapes and name in pinned_shapes:
                raise ValueError(
                    f"{field_name}: shape {name!r} has only pinned engines and cannot swing"
                )
            if mixed_parallel_shapes and name in mixed_parallel_shapes:
                raise ValueError(
                    f"{field_name}: shape {name!r} mixes multiple parallel layouts in one "
                    "engine shape group and cannot swing; separate distinct parallel layouts or "
                    "enable spec.engines.warmStandby"
                )
    return tuple(validated)


def _trailing_ordinal_problem(
    known_shapes: Mapping[str, Sequence[str]],
    candidate_shapes: Sequence[str],
    max_engines: int,
) -> str | None:
    """Return an error when no candidate swing shape has free trailing ordinals for scale-out."""
    initial_nodes = sum(len(roles) for roles in known_shapes.values())
    if max_engines <= initial_nodes or not candidate_shapes:
        return None
    used_ordinals = {int(role.split("-")[1]) for roles in known_shapes.values() for role in roles}
    for shape in candidate_shapes:
        roles = known_shapes.get(shape) or ()
        if not roles:
            continue
        max_ordinal = max(int(role.split("-")[1]) for role in roles)
        if (max_ordinal + 1) not in used_ordinals:
            return None
    return (
        f"spec.autoscaling.maxEngines ({max_engines}) exceeds initial engines.nodes "
        f"({initial_nodes}), but no eligible swing shape has free trailing ordinals; place swing "
        "engines.nodes entries after pinned entries or enable spec.engines.warmStandby"
    )


def _role_floors_from_spec(spec: Mapping[str, Any]) -> tuple[int, int]:
    """Extract `(min_prefill, min_decode)` from `spec.controller`, defaulting to `(1, 1)`."""
    controller = spec.get("controller")
    if not isinstance(controller, Mapping):
        return 1, 1
    raw_p = controller.get("minPrefill", 1)
    raw_d = controller.get("minDecode", 1)
    min_p = raw_p if isinstance(raw_p, int) and not isinstance(raw_p, bool) and raw_p >= 1 else 1
    min_d = raw_d if isinstance(raw_d, int) and not isinstance(raw_d, bool) and raw_d >= 1 else 1
    return min_p, min_d


def spec_problems(spec: Mapping[str, Any], env: Mapping[str, str] | None = None) -> list[str]:
    """Validate `spec.autoscaling` offline against role floors, bounds, and engine shapes."""
    block = spec.get("autoscaling")
    if not isinstance(block, Mapping):
        return []
    problems: list[str] = []
    enabled = block.get("enabled", False)
    if not isinstance(enabled, bool):
        problems.append("spec.autoscaling.enabled must be a boolean")
        enabled = False

    min_prefill, min_decode = _role_floors_from_spec(spec)
    role_floor = min_prefill + min_decode
    engines_block = spec.get("engines")
    warm_enabled = (
        isinstance(engines_block, Mapping)
        and isinstance(engines_block.get("warmStandby"), Mapping)
        and engines_block["warmStandby"].get("enabled") is True
    )
    is_ssh = isinstance(spec.get("ssh"), Mapping)
    if isinstance(engines_block, Mapping):
        known_shapes, all_pinned, mixed_pin, mixed_parallel, pinned_counts = _inspect_spec_engines(
            engines_block, env
        )
    else:
        known_shapes, all_pinned, mixed_pin, mixed_parallel, pinned_counts = (
            {},
            set(),
            set(),
            set(),
            (0, 0, 0),
        )
    pinned_total, pinned_prefill, pinned_decode = pinned_counts
    min_viable = max(
        MIN_FLEET_ENGINES,
        role_floor,
        pinned_total,
        pinned_decode + min_prefill,
        pinned_prefill + min_decode,
    )

    min_engines: int | None = None
    max_engines: int | None = None
    if "minEngines" in block and block["minEngines"] is not None:
        try:
            min_engines = _parse_int(block["minEngines"], "spec.autoscaling.minEngines")
        except ValueError as exc:
            problems.append(str(exc))
        else:
            if min_engines < MIN_FLEET_ENGINES:
                problems.append(
                    f"spec.autoscaling.minEngines must be at least {MIN_FLEET_ENGINES}, "
                    f"got {min_engines}"
                )
            elif min_engines < role_floor:
                problems.append(
                    f"spec.autoscaling.minEngines ({min_engines}) is below "
                    f"spec.controller.minPrefill ({min_prefill}) plus "
                    f"spec.controller.minDecode ({min_decode}) ({role_floor})"
                )
            elif min_engines < min_viable:
                problems.append(
                    f"spec.autoscaling.minEngines ({min_engines}) is below minimum viable "
                    f"engine floor ({min_viable}) required by pinned engines and role floors"
                )
            elif min_engines > MAX_ENGINES:
                problems.append(
                    f"spec.autoscaling.minEngines must be at most {MAX_ENGINES}, got {min_engines}"
                )
    elif enabled:
        problems.append("set spec.autoscaling.minEngines when autoscaling.enabled is true")

    if "maxEngines" in block and block["maxEngines"] is not None:
        try:
            max_engines = _parse_int(block["maxEngines"], "spec.autoscaling.maxEngines")
        except ValueError as exc:
            problems.append(str(exc))
        else:
            if max_engines < MIN_FLEET_ENGINES:
                problems.append(
                    f"spec.autoscaling.maxEngines must be at least {MIN_FLEET_ENGINES}, "
                    f"got {max_engines}"
                )
            elif max_engines > MAX_ENGINES:
                problems.append(
                    f"spec.autoscaling.maxEngines must be at most {MAX_ENGINES}, got {max_engines}"
                )
            elif min_engines is not None and max_engines < min_engines:
                problems.append(
                    f"spec.autoscaling.maxEngines ({max_engines}) must be at least "
                    f"spec.autoscaling.minEngines ({min_engines})"
                )
            elif max_engines < min_viable:
                problems.append(
                    f"spec.autoscaling.maxEngines ({max_engines}) is below minimum viable "
                    f"engine floor ({min_viable}) required by pinned engines and role floors"
                )
    elif enabled:
        problems.append("set spec.autoscaling.maxEngines when autoscaling.enabled is true")

    if "targetUtilization" in block and block["targetUtilization"] is not None:
        try:
            util = _parse_float(block["targetUtilization"], "spec.autoscaling.targetUtilization")
        except ValueError as exc:
            problems.append(str(exc))
        else:
            if not 0.0 < util <= 1.0:
                problems.append(f"spec.autoscaling.targetUtilization must be in (0, 1], got {util}")

    if "scaleDownStabilizationS" in block and block["scaleDownStabilizationS"] is not None:
        try:
            stab = _parse_float(
                block["scaleDownStabilizationS"], "spec.autoscaling.scaleDownStabilizationS"
            )
        except ValueError as exc:
            problems.append(str(exc))
        else:
            if stab < 0.0:
                problems.append(
                    f"spec.autoscaling.scaleDownStabilizationS must be nonnegative, got {stab}"
                )

    if "pollIntervalS" in block and block["pollIntervalS"] is not None:
        try:
            poll = _parse_float(block["pollIntervalS"], "spec.autoscaling.pollIntervalS")
        except ValueError as exc:
            problems.append(str(exc))
        else:
            if poll <= 0.0:
                problems.append(f"spec.autoscaling.pollIntervalS must be positive, got {poll}")

    disallowed_parallel = mixed_parallel if not warm_enabled else set()
    ineligible_shapes = all_pinned | mixed_pin | disallowed_parallel
    validated_shapes: tuple[str, ...] = ()
    if "swingShapes" in block and block["swingShapes"] is not None:
        raw_shapes = block["swingShapes"]
        if not isinstance(raw_shapes, list):
            problems.append("spec.autoscaling.swingShapes must be a list of shape names")
        else:
            try:
                validated_shapes = validate_swing_shapes(
                    raw_shapes,
                    known_shapes=known_shapes,
                    pinned_shapes=all_pinned,
                    mixed_pin_shapes=mixed_pin,
                    mixed_parallel_shapes=disallowed_parallel,
                )
            except ValueError as exc:
                problems.append(str(exc))
    elif enabled and known_shapes and len(ineligible_shapes) == len(known_shapes):
        problems.append(
            "spec.autoscaling.enabled requires at least one unpinned engine shape with a "
            "uniform parallel layout"
        )
    if enabled and not warm_enabled and not is_ssh and max_engines is not None and known_shapes:
        candidate_shapes = (
            list(validated_shapes)
            if validated_shapes
            else [s for s in known_shapes if s not in ineligible_shapes]
        )
        if trailing_err := _trailing_ordinal_problem(known_shapes, candidate_shapes, max_engines):
            problems.append(trailing_err)
    return problems


def from_env(
    env: Mapping[str, str],
    *,
    min_prefill: int | None = None,
    min_decode: int | None = None,
) -> AutoscalingSettings | None:
    """Parse validated autoscaling settings from deployment env vars, or return None."""
    from . import router_settings

    raw_enabled = env.get(ENABLED_ENV, "").strip().lower()
    if raw_enabled in ("", "false"):
        return None
    if raw_enabled != "true":
        raise ValueError(f"{ENABLED_ENV}: expected true or false, got {env.get(ENABLED_ENV)!r}")

    if min_prefill is None or min_decode is None:
        try:
            controller = router_settings.read(env).get("controller") or {}
        except ValueError:
            controller = {}
        if min_prefill is None:
            min_prefill = int(controller.get("min_prefill", 1))
        if min_decode is None:
            min_decode = int(controller.get("min_decode", 1))
    role_floor = min_prefill + min_decode
    known_shapes, all_pinned, mixed_pin, mixed_parallel, pinned_counts = _inspect_env_engines(env)
    pinned_total, pinned_prefill, pinned_decode = pinned_counts
    min_viable = max(
        MIN_FLEET_ENGINES,
        role_floor,
        pinned_total,
        pinned_decode + min_prefill,
        pinned_prefill + min_decode,
    )

    raw_min = env.get(MIN_ENGINES_ENV, "").strip()
    if not raw_min:
        raise ValueError("spec.autoscaling.minEngines is required when autoscaling.enabled is true")
    min_engines = _parse_int(raw_min, "spec.autoscaling.minEngines")
    if min_engines < MIN_FLEET_ENGINES:
        raise ValueError(
            f"spec.autoscaling.minEngines must be at least {MIN_FLEET_ENGINES}, got {min_engines}"
        )
    if min_engines < role_floor:
        raise ValueError(
            f"spec.autoscaling.minEngines ({min_engines}) is below controller.min_prefill "
            f"({min_prefill}) plus controller.min_decode ({min_decode}) ({role_floor})"
        )
    if min_engines < min_viable:
        raise ValueError(
            f"spec.autoscaling.minEngines ({min_engines}) is below minimum viable engine floor "
            f"({min_viable}) required by pinned engines and role floors"
        )
    if min_engines > MAX_ENGINES:
        raise ValueError(
            f"spec.autoscaling.minEngines must be at most {MAX_ENGINES}, got {min_engines}"
        )

    raw_max = env.get(MAX_ENGINES_ENV, "").strip()
    if not raw_max:
        raise ValueError("spec.autoscaling.maxEngines is required when autoscaling.enabled is true")
    max_engines = _parse_int(raw_max, "spec.autoscaling.maxEngines")
    if max_engines < min_engines:
        raise ValueError(
            f"spec.autoscaling.maxEngines ({max_engines}) must be at least "
            f"spec.autoscaling.minEngines ({min_engines})"
        )
    if max_engines < min_viable:
        raise ValueError(
            f"spec.autoscaling.maxEngines ({max_engines}) is below minimum viable engine floor "
            f"({min_viable}) required by pinned engines and role floors"
        )
    if max_engines > MAX_ENGINES:
        raise ValueError(
            f"spec.autoscaling.maxEngines must be at most {MAX_ENGINES}, got {max_engines}"
        )

    raw_util = env.get(TARGET_UTILIZATION_ENV, "").strip()
    target_util = (
        _parse_float(raw_util, "spec.autoscaling.targetUtilization")
        if raw_util
        else DEFAULT_TARGET_UTILIZATION
    )
    if not 0.0 < target_util <= 1.0:
        raise ValueError(f"spec.autoscaling.targetUtilization must be in (0, 1], got {target_util}")

    raw_stab = env.get(SCALE_DOWN_STABILIZATION_ENV, "").strip()
    stabilization_s = (
        _parse_float(raw_stab, "spec.autoscaling.scaleDownStabilizationS")
        if raw_stab
        else DEFAULT_SCALE_DOWN_STABILIZATION_S
    )
    if stabilization_s < 0.0:
        raise ValueError(
            f"spec.autoscaling.scaleDownStabilizationS must be nonnegative, got {stabilization_s}"
        )

    raw_poll = env.get(POLL_INTERVAL_ENV, "").strip()
    poll_s = (
        _parse_float(raw_poll, "spec.autoscaling.pollIntervalS")
        if raw_poll
        else DEFAULT_POLL_INTERVAL_S
    )
    if poll_s <= 0.0:
        raise ValueError(f"spec.autoscaling.pollIntervalS must be positive, got {poll_s}")

    raw_shapes = env.get(SWING_SHAPES_ENV, "").strip()
    shapes_list = (
        [item.strip() for item in raw_shapes.split(",") if item.strip()] if raw_shapes else []
    )
    warm_enabled = env.get(warm_standby.ENABLED_ENV, "").strip().lower() == "true"
    disallowed_parallel = mixed_parallel if not warm_enabled else set()
    ineligible_shapes = all_pinned | mixed_pin | disallowed_parallel
    swing_shapes = validate_swing_shapes(
        shapes_list,
        known_shapes=known_shapes,
        pinned_shapes=all_pinned,
        mixed_pin_shapes=mixed_pin,
        mixed_parallel_shapes=disallowed_parallel,
    )
    if not swing_shapes and known_shapes and len(ineligible_shapes) == len(known_shapes):
        raise ValueError(
            "spec.autoscaling.enabled requires at least one unpinned engine shape with a "
            "uniform parallel layout"
        )
    is_k8s = any(re.fullmatch(r"NARWHAL_NODE_[1-9][0-9]*_KUBERNETES_NODE", key) for key in env)
    if is_k8s and not warm_enabled and known_shapes:
        candidate_shapes = (
            list(swing_shapes)
            if swing_shapes
            else [s for s in known_shapes if s not in ineligible_shapes]
        )
        if trailing_err := _trailing_ordinal_problem(known_shapes, candidate_shapes, max_engines):
            raise ValueError(trailing_err)

    return AutoscalingSettings(
        enabled=True,
        min_engines=min_engines,
        max_engines=max_engines,
        target_utilization=target_util,
        scale_down_stabilization_s=stabilization_s,
        poll_interval_s=poll_s,
        swing_shapes=swing_shapes,
    )
