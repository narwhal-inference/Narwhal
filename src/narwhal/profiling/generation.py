"""Engine process-generation digests and profile binding checks."""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any

import httpx

from ..backends import load as load_backend
from ..config.model import EngineContract, EngineSpec, FleetConfig
from ..contracts import canonical_digest
from ..engines.attestation import EngineIdentity, attest_spec, fetch_spec_identity

if TYPE_CHECKING:
    from ..engines.engine_key import EngineKey
    from .model import Profile
    from .store import ProfileStore


@dataclass(frozen=True)
class GenerationEvidence:
    """Engine generation digest, source identity document, and process start timestamp."""

    digest: str
    document: dict[str, Any]
    process_start_time_seconds: float
    process_digest: str = ""

    def __post_init__(self) -> None:
        if not self.process_digest:
            object.__setattr__(self, "process_digest", self.digest)


def identity_generation(identity: EngineIdentity) -> GenerationEvidence:
    """Build unattested generation evidence from an engine's version and start time."""
    document: dict[str, Any] = {
        "engine": {
            "version": identity.version,
            "process_start_time_seconds": identity.process_start_time_seconds,
        }
    }
    return GenerationEvidence(
        canonical_digest(document), document, identity.process_start_time_seconds
    )


class AttestationMismatch(ValueError):
    """Exception raised when an engine's attestation violates the declared contract."""

    pass


async def read_generation(
    cfg: FleetConfig,
    spec: EngineSpec,
    *,
    timeout_s: float | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    key: EngineKey | None = None,
    signed: bool = False,
    alternate: EngineContract | None = None,
) -> GenerationEvidence:
    """Read generation evidence from a live engine and verify attestation under a contract."""
    contract = cfg.engine_contract
    if timeout_s is None:
        timeout_s = cfg.health_timeout_s
    identify = partial(fetch_spec_identity, event_hooks=None if key is None else key.hooks())
    if contract is None:
        keyed: dict[str, str] | None = (
            None if load_backend(cfg.backend).identity.identity_needs_key else {}
        )
        identity = await identify(
            cfg, spec, timeout_s=timeout_s, transport=transport, headers=keyed
        )
        return identity_generation(identity)
    if not spec.attestation_url:
        raise ValueError(f"{spec.iid}: attestation_url is required for profile generation")
    attested = await attest_spec(
        cfg,
        spec,
        timeout_s=timeout_s,
        transport=transport,
        identify=identify,
        signed=signed,
        alternate=alternate,
    )
    if attested.failures:
        raise AttestationMismatch(f"{spec.iid}: attestation: {'; '.join(attested.failures)}")
    payload = attested.payload
    return GenerationEvidence(
        binding_digest(payload),
        payload,
        attested.identity.process_start_time_seconds,
        payload["attestation_digest"],
    )


def binding_digest(payload: dict[str, Any]) -> str:
    """Extract the digest that binds a profile to an attestation `payload`."""
    return str(payload.get("launch_digest") or payload["attestation_digest"])


def generation_problem(iid: str, saved: str | None, live: str) -> str | None:
    """Return a mismatch description when `saved` differs from `live`, or None."""
    if saved is None:
        return f"{iid} profile has no generation evidence; reprofile before admission"
    if saved != live:
        return f"{iid} profile generation differs from the live engine; reprofile before admission"
    return None


def bound_profiles(store: ProfileStore, iid: str) -> tuple[Profile, ...]:
    """Return non-nominal profiles stored for engine `iid`."""
    return tuple(profile for profile in store.profiles_for_engine(iid) if not profile.nominal)


def nominal_problem(store: ProfileStore, iid: str) -> str | None:
    """Return an error string when engine `iid` uses a nominal profile, or None."""
    if any(profile.nominal for profile in store.profiles_for_engine(iid)):
        return f"{iid} has a nominal profile; engine_contract requires a measured one"
    return None


def profile_generation_problems(
    store: ProfileStore, iid: str, live: str, *, contract: bool
) -> list[str]:
    """Check stored profiles for engine `iid` against `live` and return any problems."""
    if not store.profiles_for_engine(iid):
        return [f"{iid} has no loaded profile; reprofile before admission"]
    if contract and (problem := nominal_problem(store, iid)):
        return [problem]
    return list(
        dict.fromkeys(
            problem
            for profile in bound_profiles(store, iid)
            if (problem := generation_problem(iid, profile.generation_digest, live)) is not None
        )
    )
