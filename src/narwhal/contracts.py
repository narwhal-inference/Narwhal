"""Document schema names and version contracts across Narwhal."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any

FLEET = "fleet"
EFFECTIVE_CONFIG = "effective_config"
PROFILES = "profiles"
PROFILE_CARD = "profile_card"
SIMULATION_REPORT = "simulation_report"
HANDOFF = "handoff"
LEASE = "lease"
LEASE_FENCE = "lease_fence"
RESIDENCY_STATE = "residency_state"
WITNESS = "witness"
LIFECYCLE = "lifecycle"
JOURNAL = "journal"
STATE = "state"
METRICS = "metrics"
ATTESTATION = "attestation"
CLI = "cli"
COMMAND_RESULT = "command_result"
DIAGNOSTIC_BUNDLE = "diagnostic_bundle"
MEMBERSHIP = "membership"
ENGINE_BUILDS = "engine_builds"
DEPLOYMENT_RUN = "deployment_run"
DEPLOYMENT_STATUS = "deployment_status"
TRIAL = "trial"
RELEASE_MANIFEST = "release_manifest"

API_GROUP = "narwhal-inference.com"


@dataclass(frozen=True)
class Contract:
    """Document schema name and the versions this build writes and reads."""

    schema: str
    current: int = 1
    older: tuple[int, ...] = ()

    def reads(self) -> tuple[int, ...]:
        """Return all schema versions supported for reading."""
        return (*self.older, self.current)


CONTRACTS: dict[str, Contract] = {
    FLEET: Contract("narwhal.fleet", 2),
    EFFECTIVE_CONFIG: Contract("narwhal.effective-config", 2),
    PROFILES: Contract("narwhal.profiles"),
    PROFILE_CARD: Contract("narwhal.profile-card"),
    SIMULATION_REPORT: Contract("narwhal.simulation-report"),
    # Rolling router upgrades exchange v2 handoffs (signed without a nonce) while primary and
    # standby run mixed releases. Remove v2 support in the next major release.
    HANDOFF: Contract("narwhal.handoff", 3, older=(2,)),
    LEASE: Contract("narwhal.router-lease"),
    LEASE_FENCE: Contract("narwhal.lease-fence"),
    RESIDENCY_STATE: Contract("narwhal.residency-state"),
    WITNESS: Contract("narwhal.witness-lease"),
    LIFECYCLE: Contract("narwhal.lifecycle"),
    MEMBERSHIP: Contract("narwhal.membership"),
    ENGINE_BUILDS: Contract("narwhal.engine-builds"),
    JOURNAL: Contract("narwhal.journal"),
    STATE: Contract("narwhal.state"),
    METRICS: Contract("narwhal.metrics", 4),
    ATTESTATION: Contract("narwhal.attestation", 2, (1,)),
    CLI: Contract("narwhal.contract-manifest"),
    COMMAND_RESULT: Contract("narwhal.command-result"),
    DIAGNOSTIC_BUNDLE: Contract("narwhal.diagnostic-bundle"),
    DEPLOYMENT_RUN: Contract("narwhal.deployment-run", 7),
    DEPLOYMENT_STATUS: Contract("narwhal.deployment-status"),
    TRIAL: Contract("narwhal.capacity-trial"),
    RELEASE_MANIFEST: Contract("narwhal.release-manifest"),
}


class ContractVersionError(ValueError):
    """Error raised for an unsupported document schema or version."""

    pass


def current(name: str) -> int:
    """Return the schema version this build writes for `name`."""
    return _contract(name).current


def versioned(name: str, body: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of `body` stamped with the contract's `schema` and `schema_version`."""
    spec = writer_contract(name, body)
    return {"schema": spec.schema, "schema_version": spec.current, **body}


def writer_contract(name: str, body: Mapping[str, Any]) -> Contract:
    """Validate that `body` defines no schema fields and return the `Contract` for `name`."""
    if "schema" in body or "schema_version" in body:
        fields = ", ".join(sorted({"schema", "schema_version"} & set(body)))
        raise ValueError(f"{name} body cannot replace {fields}")
    return _contract(name)


def canonical_digest(value: Any) -> str:
    """Compute the `sha256:` digest of `value` serialized as canonical JSON."""
    raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + sha256(raw).hexdigest()


def validate_document(document: Any, name: str) -> int:
    """Validate `document` against contract `name` and return its schema version."""
    if not isinstance(document, Mapping):
        raise ContractVersionError(f"{name} document must be an object")
    spec = _contract(name)
    schema = document.get("schema")
    if schema != spec.schema:
        raise ContractVersionError(f"{name} schema is {schema!r}, expected {spec.schema!r}")

    if "schema_version" not in document:
        raise ContractVersionError(f"{name} document has no schema_version")
    version = document["schema_version"]
    if not isinstance(version, int) or isinstance(version, bool) or version < 0:
        raise ContractVersionError(f"{name} schema_version must be a nonnegative integer")
    if version not in spec.reads():
        relation = "newer than" if version > spec.current else "not readable by"
        readable = ", ".join(str(number) for number in spec.reads())
        raise ContractVersionError(
            f"{name} schema version {version} is {relation} this build "
            f"(writes {spec.current}, reads {readable})"
            if spec.older
            else f"{name} schema version {version} is {relation} this build "
            f"(writes and reads {spec.current})"
        )
    return version


def validate_any_document(document: Any, names: tuple[str, ...]) -> tuple[str, int]:
    """Validate `document` against any contract in `names` and return `(name, version)`."""
    if not names:
        raise ValueError("at least one contract name is required")
    if not isinstance(document, Mapping):
        raise ContractVersionError("document must be an object")
    schema = document.get("schema")
    for name in names:
        if _contract(name).schema == schema:
            return name, validate_document(document, name)
    expected = ", ".join(_contract(name).schema for name in names)
    raise ContractVersionError(f"schema is {schema!r}, expected one of {expected}")


def validate_jsonl_row(row: Any, *names: str) -> tuple[str, int]:
    """Validate a JSONL row (or its `meta` header) and return `(name, version)`."""
    if not isinstance(row, Mapping):
        raise ContractVersionError("JSONL row must be an object")
    document = row.get("meta") if isinstance(row.get("meta"), Mapping) else row
    return validate_any_document(document, tuple(names))


def read_jsonl(path: Path, *names: str) -> list[dict[str, Any]]:
    """Read and validate all non-empty JSONL rows from `path` against `names`."""
    rows: list[dict[str, Any]] = []
    for line_number, line in enumerate(path.read_text().splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            validate_jsonl_row(row, *names)
        except (json.JSONDecodeError, ContractVersionError) as exc:
            raise ContractVersionError(f"{path}:{line_number}: {exc}") from exc
        rows.append(dict(row))
    return rows


def read_json(path: Path, name: str) -> dict[str, Any]:
    """Read a JSON file from `path` and validate it against contract `name`."""
    try:
        document = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise ContractVersionError(f"{path}: malformed JSON: {exc}") from exc
    validate_document(document, name)
    return dict(document)


def manifest() -> dict[str, Any]:
    """Build the contract version manifest for all registered schemas."""
    rows = {
        name: {
            "schema": spec.schema,
            "write": spec.current,
            "read": list(spec.reads()),
        }
        for name, spec in sorted(CONTRACTS.items())
    }
    return versioned(CLI, {"contracts": rows})


def _contract(name: str) -> Contract:
    try:
        return CONTRACTS[name]
    except KeyError as exc:
        raise ValueError(f"unknown interface contract {name!r}") from exc
