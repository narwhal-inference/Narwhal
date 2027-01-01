"""Per-role runtime environment exports and engine helper-script descriptors."""

from __future__ import annotations

import hashlib
import hmac
import re
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from narwhal.files import write_private

from ...runtime.control_token import ROUTER_TOKEN_ENV
from ..launch_engine.backend import EngineLauncher, cache_capture, launcher, transfer_measurement
from ..launch_engine.settings import KV_SIDE_CHANNEL_PORT_ENV, NCCL_PORT_ENV
from ..spec import warm_standby

ENGINE_FIELDS = (
    "ENGINE_IMAGE",
    "ENGINE_MODEL_NAME",
    "MODEL_DIR",
    "RUN_DIR",
    "MODEL_CONFIG_SHA256",
    "MODEL_TREE_SHA256",
    "FABRIC_INTERFACE",
    "ENGINE_PORT",
    "ATTEST_PORT",
    "UCX_TCP_PORT_RANGE",
    KV_SIDE_CHANNEL_PORT_ENV.removeprefix("NARWHAL_"),
)
MODEL_FILE_FIELDS = ("MODEL_PATH", "MODEL_SHA256")
ROUTER_OPTIONAL = (
    "ROUTER_URL",
    "TARGETS_URL",
    "FLEET_NAME",
    "ALERTMANAGER_URL",
    "GRAFANA_BIND_ADDRESS",
    "PROMETHEUS_LISTEN_ADDRESS",
)
HELPER_DIRECTORY = "runs/deployment-tools"
ATTESTATION_KEY = "attestation.key"
ATTESTATION_KEY_ENV = "NARWHAL_ATTESTATION_KEY"
ATTESTATION_KEY_PATH = f"runs/deployment/{ATTESTATION_KEY}"
ENV_DIRECTORY = "runs/deployment/env"
ENGINE_KEY_COPY = "NARWHAL_ENGINE_API_KEY"


@dataclass(frozen=True)
class Helper:
    """Helper script copied to an engine host, with its path and digest variables."""

    name: str
    source: Path
    path_env: str
    sha256_env: str


def helpers(engine: EngineLauncher) -> list[Helper]:
    """List host helper scripts required by the `engine` launcher backend."""
    selected: list[Helper] = []
    if (capture := cache_capture(engine)) is not None:
        selected.append(
            Helper(
                "cache_capture_hook.py",
                capture.cache_hook,
                "NARWHAL_CACHE_CAPTURE_HOOK",
                "NARWHAL_CACHE_CAPTURE_HOOK_SHA256",
            )
        )
    if (measurement := transfer_measurement(engine)) is not None:
        selected.append(
            Helper(
                "transfer_measure.py",
                measurement.transfer_tool,
                "NARWHAL_TRANSFER_MEASURE_TOOL",
                "NARWHAL_TRANSFER_MEASURE_SHA256",
            )
        )
    return selected


def env_file(role: str) -> str:
    """Return the relative path to `role`'s `.env` file inside a host run directory."""
    return f"{ENV_DIRECTORY}/.env.{role}"


def attestation_key(router_token: str, own: str = "") -> str:
    """Return `own` when set, or derive an HMAC-SHA256 attestation key from `router_token`."""
    if own:
        return own
    derived = hmac.new(router_token.encode(), b"narwhal.attestation-key", hashlib.sha256)
    return derived.hexdigest()


def credential_names(fleet: Mapping[str, Any]) -> frozenset[str]:
    """Collect credential environment variable names configured for `fleet`."""
    key_name = fleet.get("engine", {}).get("engine_api_key_env")
    priority_auth = fleet.get("serving", {}).get("priority_auth_env")
    extras = [name for name in (key_name, priority_auth) if name]
    return frozenset({ROUTER_TOKEN_ENV, ENGINE_KEY_COPY, ATTESTATION_KEY_ENV, *extras})


def select_values(
    role: str, node: int | None, fleet: dict, env: Mapping[str, str], *, by_reference: bool = False
) -> dict[str, str]:
    """Select and validate runtime environment variables for a `router` or `engine` role."""
    values: dict[str, str] = {}

    def include(name: str, source: str | None = None, *, required: bool = True) -> None:
        source = source or name
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", name) or "SSH" in name:
            raise ValueError("fleet environment references must use deployment variable names")
        value = env.get(source, "")
        if value:
            values[name] = value
        elif required:
            raise ValueError(f"{source} is unset or empty")

    key_name = fleet.get("engine", {}).get("engine_api_key_env")
    if by_reference:
        if held := sorted(n for n in (key_name, ENGINE_KEY_COPY) if n and env.get(n)):
            raise ValueError(
                f"{', '.join(held)} holds the engine API key; the engines read it from their "
                "Secret, so unset it"
            )
    elif key_name:
        include(key_name)
        if role == "engine":
            values[ENGINE_KEY_COPY] = values[key_name]

    if role == "router":
        priority_auth = fleet.get("serving", {}).get("priority_auth_env")
        if by_reference:
            if env.get(ROUTER_TOKEN_ENV):
                raise ValueError(
                    f"{ROUTER_TOKEN_ENV} holds the router control token; the routers read it "
                    "from their Secret, so unset it"
                )
            if priority_auth and env.get(priority_auth):
                raise ValueError(
                    f"{priority_auth} holds priority auth credentials; the routers read it "
                    "from their Secret, so unset it"
                )
        else:
            include(ROUTER_TOKEN_ENV)
            if priority_auth:
                include(priority_auth)
        values["NARWHAL_FLEET"] = "runs/deployment/fleet.json"
        for field in ROUTER_OPTIONAL:
            include(f"NARWHAL_{field}", required=False)
        for engine in fleet["engines"]:
            for field in ("url", "attestation_url"):
                reference = re.fullmatch(r"\$\{([^}]+)\}", engine.get(field, ""))
                if reference:
                    include(reference[1])
    elif role == "engine":
        if node is None or node < 1:
            raise ValueError("engine export requires a positive node number")
        engine = launcher(fleet.get("engine", {}).get("backend"))
        for helper in helpers(engine):
            values[helper.path_env] = f"{HELPER_DIRECTORY}/{helper.name}"
        values["NARWHAL_ENGINE_LAUNCH_CONFIG"] = f"config/engine-launch.engine-{node}.json"
        fields: tuple[str, ...] = ENGINE_FIELDS
        if engine.nccl_port_flag is not None:
            fields = (*fields, NCCL_PORT_ENV.removeprefix("NARWHAL_"))
        for field in fields:
            name = f"NARWHAL_{field}"
            override = f"NARWHAL_NODE_{node}_{field}"
            include(name, override if override in env else name)
        for field in MODEL_FILE_FIELDS:
            name = f"NARWHAL_{field}"
            override = f"NARWHAL_NODE_{node}_{field}"
            include(name, override if override in env else name, required=False)
        if sum(f"NARWHAL_{field}" in values for field in MODEL_FILE_FIELDS) == 1:
            raise ValueError("set NARWHAL_MODEL_PATH and NARWHAL_MODEL_SHA256 together")
        for name in env:
            if re.fullmatch(r"NARWHAL_NODE_[1-9][0-9]*_IP", name):
                include(name)
        for field in ("URL", "ATTESTATION_URL"):
            include(f"NARWHAL_NODE_{node}_{field}", required=False)
        for name in warm_standby.VARIABLES:
            include(name, required=False)
    else:
        raise ValueError("role must be router or engine")
    return values


def read_environment(path: Path) -> dict[str, str]:
    """Parse `export NAME=value` lines from `path` into a variable mapping."""
    values = {}
    for number, line in enumerate(path.read_text().splitlines(), start=1):
        words = shlex.split(line)
        if len(words) != 2 or words[0] != "export" or "=" not in words[1]:
            raise ValueError(f"{path} line {number}: expected export NAME=value")
        name, value = words[1].split("=", 1)
        values[name] = value
    return values


def write_environment(path: Path, values: Mapping[str, str]) -> None:
    """Write `values` as sorted `export NAME=value` lines to a mode-`0600` file."""
    content = "".join(
        f"export {name}={shlex.quote(value)}\n" for name, value in sorted(values.items())
    )
    write_private(path, content)
