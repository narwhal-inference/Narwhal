"""Fleet-wide engine contract verification and router fleet file updates."""

from __future__ import annotations

import asyncio
import dataclasses
import os
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx

from ...backends import load as load_backend
from ...config import EngineContract, EngineSpec, FleetConfig
from ...engines.attestation import (
    attested_launch,
    attested_option,
    fetch_spec_identity,
    model_disagreement,
    model_identity,
    verify_attestation,
)
from ...engines.connector import EngineShape, transfer_pair_problems
from ...types import Role
from .evidence import read_json, write_private_json

PARALLEL_CONTRACT_FIELDS = frozenset({"dp_size", "ep_size", "dwdp"})


def _attested_int(payload: Mapping[str, Any], *flags: str) -> int | None:
    for flag in flags:
        raw = attested_option(payload, flag)
        if raw is not None and raw.isdigit() and int(raw) > 0:
            return int(raw)
    return None


def _engine_parallel_mismatch(engine: EngineSpec, contract: EngineContract) -> list[str]:
    hw = engine.hardware
    if hw is None:
        return []
    expected_dp = hw.data_parallel if hw.data_parallel > 1 else 0
    expected_ep = hw.parallel_ranks if hw.expert_parallel else 0
    expected_dwdp = True if hw.dwdp else None
    problems: list[str] = []
    if contract.dp_size != expected_dp:
        problems.append(f"contract.dp_size is {contract.dp_size!r}, expected {expected_dp!r}")
    if contract.ep_size != expected_ep:
        problems.append(f"contract.ep_size is {contract.ep_size!r}, expected {expected_ep!r}")
    if contract.dwdp != expected_dwdp:
        problems.append(f"contract.dwdp is {contract.dwdp!r}, expected {expected_dwdp!r}")
    return problems


def _live_engine_shape(
    engine: EngineSpec,
    fleet: FleetConfig,
    contract: EngineContract,
    payload: Mapping[str, Any],
) -> EngineShape | None:
    hw = fleet.engine_hardware(engine)
    block_size = _attested_int(payload, "--block-size", "--page-size")
    if hw is not None:
        return EngineShape(
            hw.tensor_parallel,
            block_size,
            data_parallel=hw.data_parallel,
            expert_parallel=hw.expert_parallel,
            dcp_size=hw.dcp_size,
        )
    tp = _attested_int(payload, "--tensor-parallel-size", "--tp-size")
    if tp is None:
        return None
    dp = max(
        1, contract.dp_size or (_attested_int(payload, "--data-parallel-size", "--dp-size") or 1)
    )
    dcp = _attested_int(payload, "--decode-context-parallel-size") or 1
    ep = contract.ep_size > 0
    if ep and dp > 1 and attested_option(payload, "--tp-size") is not None and tp % dp == 0:
        tp = tp // dp
    return EngineShape(tp, block_size, data_parallel=dp, expert_parallel=ep, dcp_size=dcp)


def finalize_fleet(path: Path) -> EngineContract:
    """Verify every engine's sidecar attestation and write engine_contract to the fleet file."""
    if path.is_symlink():
        raise ValueError("Fleet configuration must be a regular private file")
    fleet = FleetConfig.load(path)
    contracts: dict[str, EngineContract] = {}
    payloads: dict[str, Mapping[str, Any]] = {}
    models: dict[str, dict[str, Any]] = {}
    headers = fleet.engine_headers()
    backend = load_backend(fleet.backend)
    reader = backend.identity
    mixed_parallel = fleet.hardware is None and any(
        engine.hardware is not None for engine in fleet.engines
    )
    with httpx.Client(timeout=fleet.health_timeout_s) as client:
        for engine in fleet.engines:
            identity = asyncio.run(fetch_spec_identity(fleet, engine, headers=headers))
            response = client.get(engine.attestation_url)
            response.raise_for_status()
            payload = response.json()
            raw = payload.get("contract")
            if not isinstance(raw, dict):
                raise ValueError(f"{engine.iid}: sidecar returned no contract")
            contract = EngineContract(**raw)
            failures = verify_attestation(payload, contract, identity)
            if failures:
                raise ValueError(f"{engine.iid}: " + "; ".join(failures))
            if missing := contract.missing(reader.contract_fields):
                raise ValueError(f"{engine.iid}: incomplete contract: " + ", ".join(missing))
            if mixed_parallel and (mismatch := _engine_parallel_mismatch(engine, contract)):
                raise ValueError(f"{engine.iid}: " + "; ".join(mismatch))
            contracts[engine.iid] = contract
            payloads[engine.iid] = payload
            models[engine.iid] = model_identity(attested_launch(payload))
    ignore = PARALLEL_CONTRACT_FIELDS if mixed_parallel else frozenset()
    if disagreement := contract_disagreement(contracts, ignore=ignore):
        raise ValueError(f"Engine sidecars report different contracts. {disagreement}")
    if disagreement := model_disagreement(models):
        raise ValueError(f"Engine sidecars attest different model files: {disagreement}")
    shared = contracts[fleet.engines[0].iid]
    if mixed_parallel and contract_disagreement(contracts):
        shared = dataclasses.replace(shared, dp_size=0, ep_size=0, dwdp=None)
    shapes = {
        engine.iid: shape
        for engine in fleet.engines
        if (shape := _live_engine_shape(engine, fleet, contracts[engine.iid], payloads[engine.iid]))
        is not None
    }
    if len(shapes) >= 2:
        kv = backend.connector(fleet.connector)
        producers = [e.iid for e in fleet.engines if not (e.pin and e.role is Role.DECODE)]
        consumers = [e.iid for e in fleet.engines if not (e.pin and e.role is Role.PREFILL)]
        pairs = [(a, b) for a in producers for b in consumers if a != b]
        kv_heads = shared.kv_heads if shared.kv_heads > 0 else None
        mla = shared.mla is True or "MLA" in shared.attention_backend.upper()
        if pair_problems := transfer_pair_problems(
            kv, shapes, pairs=pairs, kv_heads=kv_heads, mla=mla
        ):
            raise ValueError("; ".join(pair_problems))
    raw_fleet = read_json(path)
    if "engine_contract" in raw_fleet:
        if raw_fleet["engine_contract"] != shared.fields():
            raise ValueError("Existing router contract differs from the live sidecars")
        return shared
    raw_fleet["engine_contract"] = shared.fields()
    backup = path.with_name(f"{path.stem}.before-attestation-{uuid.uuid4().hex}.json")
    write_private_json(backup, read_json(path))
    temporary = path.with_name(path.name + f".tmp-{uuid.uuid4().hex}")
    try:
        write_private_json(temporary, raw_fleet)
        parsed = FleetConfig.load(temporary)
        if parsed.engine_contract != shared:
            raise ValueError("Generated router contract failed fleet validation")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return shared


def contract_disagreement(
    contracts: Mapping[str, EngineContract], *, ignore: frozenset[str] = frozenset()
) -> str:
    """Format contract field mismatches across engines, or return an empty string."""
    rows = {iid: contract.fields() for iid, contract in sorted(contracts.items())}
    found = []
    for name in (field.name for field in dataclasses.fields(EngineContract)):
        if name in ignore:
            continue
        engines: dict[Any, list[str]] = {}
        for iid, row in rows.items():
            engines.setdefault(row[name], []).append(iid)
        if len(engines) > 1:
            listed = ", ".join(f"{value!r} ({', '.join(ids)})" for value, ids in engines.items())
            found.append(f"{name} differs: {listed}")
    return ". ".join(found)
