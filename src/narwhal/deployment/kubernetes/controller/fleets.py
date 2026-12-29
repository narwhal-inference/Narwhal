"""Field accessors for NarwhalFleet manifests."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ...spec.fleet_resource.identity import REQUESTED_AT


def generation(fleet: Mapping[str, Any]) -> int:
    """Return `metadata.generation` from `fleet`, clamped to at least 1."""
    value = (fleet.get("metadata") or {}).get("generation")
    return value if isinstance(value, int) and value > 0 else 1


def requested_at(fleet: Mapping[str, Any]) -> str:
    """Return the `requested-at` annotation value from `fleet`, or `""`."""
    return str(((fleet.get("metadata") or {}).get("annotations") or {}).get(REQUESTED_AT) or "")


def uid(fleet: Mapping[str, Any]) -> str:
    """Return `metadata.uid` from `fleet`, or `""`."""
    return str((fleet.get("metadata") or {}).get("uid") or "")


def spec(fleet: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return the `spec` mapping from `fleet`, or an empty dictionary."""
    spec = fleet.get("spec")
    return spec if isinstance(spec, Mapping) else {}
