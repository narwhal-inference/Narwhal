"""Parser for vLLM runtime check output."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

VERSION_LABEL = "API"
UCX_PEER_RELEASE = (1, 22)


def nixl_config(connector: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return the direct or `MultiConnector`-nested `NixlConnector` configuration, or None."""
    if not isinstance(connector, Mapping):
        return None
    kind = connector.get("kv_connector")
    if kind == "NixlConnector":
        return dict(connector)
    if kind != "MultiConnector":
        return None
    extra = connector.get("kv_connector_extra_config")
    if not isinstance(extra, Mapping):
        return None
    children = extra.get("connectors")
    if not isinstance(children, list):
        return None
    matches = [
        dict(child)
        for child in children
        if isinstance(child, Mapping) and child.get("kv_connector") == "NixlConnector"
    ]
    return matches[0] if len(matches) == 1 else None


def releases_peers(ucx_version: str | None, evicts: bool) -> bool:
    """Return True when `ucx_version` is at least 1.22 and peer TTL eviction is enabled."""
    try:
        version = tuple(int(part) for part in (ucx_version or "").split(".")[:2])
    except ValueError:
        return False
    return version >= UCX_PEER_RELEASE and evicts


def tagged(output: str, prefix: str) -> list:
    """Parse JSON objects from lines in `output` that start with `prefix`."""
    return [
        json.loads(line[len(prefix) :]) for line in output.splitlines() if line.startswith(prefix)
    ]


def probe_result(plan: dict, environment: dict[str, str], output: str) -> dict:
    """Parse version, cache settings, and UCX peer-release notes from runtime check output."""
    records = tagged(output, "NARWHAL_IMAGE_RUNTIME=")
    if len(records) != 1:
        raise ValueError("runtime check requires one runtime version record")
    if output.splitlines().count("NARWHAL_TOKENIZER_READY=1") != 1:
        raise ValueError("runtime check requires one tokenizer confirmation")
    if plan.get("runtime_pins") and tagged(output, "NARWHAL_GGUF_PLUGIN=") != [
        plan["runtime_pins"]
    ]:
        raise ValueError("GGUF plugin files differ from the pinned digests")
    ucx = records[0].get("ucx_version")
    if ucx is not None and not isinstance(ucx, str):
        raise ValueError("runtime check returned an invalid UCX version")
    settings = tagged(output, "NARWHAL_CACHE_SETTINGS=")
    if len(settings) != 1:
        raise ValueError("runtime check requires one resolved cache setting")
    ipc_cache = environment.get("UCX_CUDA_IPC_CACHE")
    nixl = nixl_config(plan["connector"])
    if nixl is None:
        raise ValueError("serving plan requires a NixlConnector transfer configuration")
    evicts = "engine_ttl" in nixl["kv_connector_extra_config"]
    ipc_peers = plan.get("cuda_ipc_peers", evicts)
    peer_release = not ipc_peers or releases_peers(ucx, evicts)
    notes = []
    if ipc_peers and peer_release:
        notes.append(
            "UCX_CUDA_IPC_CACHE is off: peers release a stopped engine's GPU memory, "
            "transfers from a restarted or idle-evicted producer map its KV memory per transfer, "
            "and transfers and decoding slow as the engine serves until it restarts."
        )
    if not peer_release:
        notes.append(
            f"UCX {ucx or 'version unknown'} with UCX_CUDA_IPC_CACHE={ipc_cache or 'y'} keeps "
            "a stopped CUDA IPC peer's GPU memory mapped; recover a crashed engine with a "
            "whole-wave restart."
        )
    return {
        "version": records[0].get("vllm_api_version"),
        "prefix_caching": settings[0].get("prefix_caching"),
        "kv_events": settings[0].get("kv_events"),
        "fields": {"ucx_version": ucx, "peer_release": peer_release},
        "notes": notes,
    }
