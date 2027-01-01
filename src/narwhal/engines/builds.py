"""Accepted engine build contracts and per-engine build tracking."""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from typing import Any

from ..config import EngineContract, EngineSpec
from .attestation import read_contract

CURRENT = "current"
NEXT = "next"
FIXED_FIELDS = (
    "model_architecture",
    "model_dtype",
    "kv_heads",
    "head_size",
    "hidden_layers",
    "kv_cache_dtype",
)


def fixed_change(current: EngineContract, proposed: EngineContract) -> str:
    """Describe the first changed model or KV geometry field, or return an empty string."""
    for name in FIXED_FIELDS:
        kept, changed = getattr(current, name), getattr(proposed, name)
        if kept != changed:
            return (
                f"contract.{name} is {changed!r}, and the next build must keep the current "
                f"build's {kept!r}"
            )
    return ""


def build_problem(
    current: EngineContract, proposed: EngineContract, attested: Collection[str] | None
) -> str:
    """Validate a proposed next build contract and return a refusal reason or empty string."""
    if missing := proposed.missing(attested):
        return f"the next build leaves contract field(s) unset: {', '.join(missing)}"
    if change := fixed_change(current, proposed):
        return change
    if proposed == current:
        return "the next build matches the current build"
    return ""


@dataclass
class EngineBuilds:
    """Active and staged engine build contracts and per-engine build assignments."""

    current: EngineContract | None
    next: EngineContract | None = None
    bound: tuple[str, ...] = ()
    on_next: set[str] = field(default_factory=set)
    # Fingerprint of the initial fleet-file contract. promote() leaves this value unchanged.
    origin: str | None = None

    @classmethod
    def of_fleet(cls, contract: EngineContract | None) -> EngineBuilds:
        """Initialize build state from the fleet configuration's engine contract."""
        return cls(contract, origin=None if contract is None else contract.fingerprint())

    def alternate(self, iid: str) -> EngineContract | None:
        """Return the staged next contract if the engine is bound to it, or None."""
        return self.next if iid in self.bound else None

    def build(self, iid: str) -> str:
        """Return the build slot (`current` or `next`) that the engine last attested."""
        return NEXT if iid in self.on_next else CURRENT

    def contract(self, build: str) -> EngineContract | None:
        """Return the engine contract for the named build slot."""
        return self.next if build == NEXT else self.current

    def running(self, specs: Iterable[EngineSpec], build: str) -> list[EngineSpec]:
        """Filter engine specs to those last attested on the named build."""
        return [spec for spec in specs if self.build(spec.iid) == build]

    def record(
        self,
        iid: str,
        contract: EngineContract | None,
        *,
        expected_next: EngineContract | None = None,
    ) -> bool:
        """Record which build an engine attested and return True if its build slot changed."""
        target = self.next if expected_next is None else expected_next
        runs_next = self.next is not None and contract is not None and contract == target
        if runs_next == (iid in self.on_next):
            return False
        if runs_next:
            self.on_next.add(iid)
        else:
            self.on_next.discard(iid)
        return True

    def forget(self, iid: str) -> bool:
        """Clear build tracking for an engine and return True if it was on the next build."""
        if iid not in self.on_next:
            return False
        self.on_next.discard(iid)
        return True

    def accept(self, contract: EngineContract, engines: Iterable[str]) -> None:
        """Stage a next build contract and bind the target engines to it."""
        self.next = contract
        self.bound = tuple(engines)

    def promote(self) -> EngineContract:
        """Promote the staged next build to current and return its contract."""
        if self.next is None:
            raise ValueError("no next build is accepted")
        self.current, self.next, self.bound = self.next, None, ()
        self.on_next.clear()
        return self.current

    def withdraw(self) -> None:
        """Clear the staged next build and all bindings to it."""
        self.next, self.bound = None, ()
        self.on_next.clear()

    def placement(self, members: Iterable[str]) -> dict[str, str] | None:
        """Map each member engine ID to its build slot when a next build is staged, else None."""
        if self.next is None:
            return None
        return {iid: self.build(iid) for iid in members}

    def handoff(self) -> dict[str, Any]:
        """Serialize the build state for router state handoff."""
        return {
            "current": None if self.current is None else self.current.fields(),
            "next": None if self.next is None else self.next.fields(),
            "bound": list(self.bound),
            "on_next": sorted(self.on_next),
            "origin": self.origin,
        }

    @classmethod
    def restore(cls, raw: Any) -> EngineBuilds:
        """Deserialize and validate build state from a router handoff payload."""
        required = {"current", "next", "bound", "on_next"}
        allowed = {*required, "origin"}
        if not isinstance(raw, dict) or not (required <= set(raw) <= allowed):
            raise ValueError("handoff builds must hold current, next, bound, on_next and origin")
        raw_origin = raw.get("origin")
        if raw_origin is not None and not isinstance(raw_origin, str):
            raise ValueError("handoff builds origin must be null or a string")
        current = None if raw["current"] is None else read_contract(raw["current"])
        upcoming = None if raw["next"] is None else read_contract(raw["next"])
        bound, on_next = raw["bound"], raw["on_next"]
        for name, ids in (("bound", bound), ("on_next", on_next)):
            if not isinstance(ids, list) or not all(isinstance(iid, str) for iid in ids):
                raise ValueError(f"handoff builds {name} must be a list of engine IDs")
        if upcoming is None and (bound or on_next):
            raise ValueError("handoff builds bind engines without a next build")
        if upcoming is not None and (current is None or not bound):
            raise ValueError("handoff builds need a current build and bound engines")
        if not set(on_next) <= set(bound):
            raise ValueError("handoff builds name an engine on the next build that is not bound")
        origin = (
            raw_origin if "origin" in raw else (None if current is None else current.fingerprint())
        )
        return cls(current, upcoming, tuple(dict.fromkeys(bound)), set(on_next), origin)
