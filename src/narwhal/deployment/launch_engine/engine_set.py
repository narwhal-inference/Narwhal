"""Helm StatefulSet values renderer for Kubernetes engine launch plans."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from narwhal.files import digest as file_digest

from ..spec.fleet_resource.engines import default_ports
from ..spec.fleet_resource.identity import ATTESTATION_KEY_SECRET
from ..spec.topology import DP_RPC_BASE
from .backend import engine_backend, plan_launcher
from .checkpoint import json_digest
from .kubernetes import LAUNCH_VOLUME, MANIFESTS, SIDECAR, delivered_files, literal
from .plan import kv_events_tcp_endpoints

STATEFULSET = "engine"
ROLE_ENV = "NARWHAL_ROLE"
SPEC_MOUNT = "/narwhal-spec"
SPEC_VOLUME = "narwhal-spec"
ROLE_VOLUMES = ("narwhal-hooks", "narwhal-pod", LAUNCH_VOLUME)
MODEL_VOLUME = "model"
SCHEMA = "narwhal.engine-set"
SCHEMA_VERSION = 1
ROLE = re.compile(r"engine-([1-9][0-9]*)")
LAUNCHER_DEFINITIONS = r"""import hashlib, json, os, re, sys
EXPANSION = re.compile(r"\$\$|\$\(([A-Za-z_][A-Za-z0-9_]*)\)")
def expand(value, defined):
    return EXPANSION.sub(lambda m: "$" if m[0] == "$$" else defined.get(m[1], m[0]), value)
def launch(spec_dir, pins, container, environ, execute):
    role = environ.pop("NARWHAL_ROLE", "")
    path = os.path.join(spec_dir, container + ".json")
    with open(path, "rb") as stream:
        data = stream.read()
    if hashlib.sha256(data).hexdigest() != pins.get(role, {}).get(container):
        sys.exit(f"narwhal: {path} differs from the SHA-256 pinned for {role}")
    spec = json.loads(data)
    defined = {name: environ[name] for name in spec["defined"] if name in environ}
    for item in spec["env"]:
        defined[item["name"]] = environ[item["name"]] = expand(item["value"], defined)
    argv = [expand(part, defined) for part in spec["command"]]
    execute(argv[0], argv, environ)
"""
LAUNCHER = (
    LAUNCHER_DEFINITIONS
    + "launch(sys.argv[1], json.loads(sys.argv[2]), sys.argv[3], dict(os.environ), os.execvpe)\n"
)


def escape(value: str) -> str:
    """Escape dollar signs in value against Kubernetes command variable expansion."""
    return value.replace("$", "$$")


def role_env() -> dict:
    """Build a downward-API env entry mapping metadata.name to NARWHAL_ROLE."""
    return {"name": ROLE_ENV, "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}}


def _load(run: Path) -> tuple[str, dict, dict]:
    manifests = json.loads((run / MANIFESTS).read_text())
    plan = json.loads((run / "launch.json").read_text())
    if plan.get("backend") != "kubernetes":
        raise ValueError(f"{run} holds no Kubernetes launch plan")
    plan_sha256 = file_digest(run / "launch.json")
    if manifests.get("plan_sha256") != plan_sha256:
        raise ValueError(f"{run / MANIFESTS} was rendered from another launch.json")
    return plan["role"], plan, manifests


def _service(pod_name: str, plan: dict) -> tuple[str, str]:
    host = plan["endpoint"].split("://", 1)[-1].split("/", 1)[0].rsplit(":", 1)[0]
    labels = host.split(".")
    if len(labels) < 4 or labels[0] != pod_name or labels[3] != "svc":
        raise ValueError(
            f"{plan['role']}: the engine URL must name the pod in the engines' headless Service, "
            f"http://{pod_name}.<service>.<namespace>.svc:<port>, not {plan['endpoint']}"
        )
    return labels[1], labels[2]


@dataclass(frozen=True)
class EnginePod:
    """StatefulSet assignment and pod name for one engine role."""

    role: str
    statefulset: str
    group: str | None
    ordinal: int
    pod_name: str
    gpus: int


def statefulset_name_for_pod(pod_name: str) -> str:
    """Extract the owning StatefulSet name from an engine pod name."""
    return pod_name.rsplit("-", 1)[0]


def engine_pods(gpus_by_role: Mapping[str, int]) -> dict[str, EnginePod]:
    """Assign homogeneous or per-shape StatefulSets and pod names for engine roles."""
    ordered = sorted(gpus_by_role.items(), key=lambda item: int(item[0].split("-")[1]))
    roles = [role for role, _ in ordered]
    if roles != [f"engine-{n}" for n in range(1, len(roles) + 1)]:
        raise ValueError(
            f"the StatefulSet names its pods engine-1 onwards; the plans name {', '.join(roles)}"
        )
    distinct = {int(gpus) for _, gpus in ordered}
    if len(distinct) <= 1:
        return {
            role: EnginePod(
                role=role,
                statefulset=STATEFULSET,
                group=None,
                ordinal=n,
                pod_name=role,
                gpus=int(gpus),
            )
            for n, (role, gpus) in enumerate(ordered, start=1)
        }
    runs: list[tuple[int, int, list[str]]] = []
    for n, (role, gpus) in enumerate(ordered, start=1):
        count = int(gpus)
        if runs and runs[-1][0] == count:
            runs[-1][2].append(role)
        else:
            runs.append((count, n, [role]))
    seen_groups: set[str] = set()
    assigned: dict[str, EnginePod] = {}
    for gpus, start_n, group_roles in runs:
        base_group = f"gpu{gpus}"
        group = base_group if base_group not in seen_groups else f"{base_group}-s{start_n}"
        seen_groups.add(group)
        sts = f"{STATEFULSET}-{group}"
        for offset, role in enumerate(group_roles):
            ordinal = start_n + offset
            assigned[role] = EnginePod(
                role=role,
                statefulset=sts,
                group=group,
                ordinal=ordinal,
                pod_name=f"{sts}-{ordinal}",
                gpus=gpus,
            )
    return assigned


def pod_names(gpus_by_role: Mapping[str, int]) -> dict[str, str]:
    """Map each `engine-<n>` role to its Kubernetes pod name."""
    return {role: pod.pod_name for role, pod in engine_pods(gpus_by_role).items()}


def _neutral(role: str, spec: dict, configs: dict[str, dict]) -> tuple[dict, dict, dict]:
    spec = copy.deepcopy(spec)
    files: dict[str, dict] = {}
    extracted: dict[str, Any] = {}
    for container in [*spec["initContainers"], *spec["containers"]]:
        name = container["name"]
        container.pop("ports", None)
        if name != SIDECAR:
            env = container.get("env", [])
            linked = [item for item in env if "valueFrom" in item]
            files[name] = {
                "command": container["command"],
                "env": [item for item in env if "valueFrom" not in item],
                "defined": [item["name"] for item in linked],
            }
            container["env"] = [*linked, role_env()]
            container["command"] = None
            extracted.setdefault("image", set()).add(container["image"])
            container["image"] = None
            if "resources" in container:
                extracted.setdefault("resources", set()).add(
                    json.dumps(container["resources"], sort_keys=True)
                )
                container["resources"] = None
            container["volumeMounts"].append(
                {
                    "name": SPEC_VOLUME,
                    "mountPath": SPEC_MOUNT,
                    "subPathExpr": f"$({ROLE_ENV})",
                    "readOnly": True,
                }
            )
        else:
            container["env"] = [*container["env"], role_env()]
        for mount in container["volumeMounts"]:
            expression = mount.get("subPathExpr", "")
            if mount["name"] in (*ROLE_VOLUMES, SPEC_VOLUME):
                if mount["name"] != SPEC_VOLUME and expression:
                    raise ValueError(f"{role}: {name} mounts part of {mount['name']}")
                mount["subPathExpr"] = f"$({ROLE_ENV})"
            elif expression or "subPath" in mount:
                raise ValueError(f"{role}: {name} mounts part of {mount['name']}")
    volumes = []
    for volume in spec["volumes"]:
        if volume["name"] in ROLE_VOLUMES:
            configs[volume["name"]] = volume["configMap"]
            volume = {"name": volume["name"], "projected": None}
        elif volume["name"] == MODEL_VOLUME:
            extracted["model_volume"] = {k: v for k, v in volume.items() if k != "name"}
            volume = {"name": MODEL_VOLUME}
        elif "persistentVolumeClaim" in volume:
            raise ValueError(f"{role}: the engine pod mounts the claim of volume {volume['name']}")
        volumes.append(volume)
    volumes.append({"name": SPEC_VOLUME, "projected": None})
    spec["volumes"] = volumes
    return spec, files, extracted


def _one(values: set[str], what: str) -> str:
    if len(values) != 1:
        raise ValueError(f"the engines' pods differ in {what}; one StatefulSet runs one {what}")
    return next(iter(values))


def _projected(sources: list[tuple[str, str, list[str]]]) -> dict:
    return {
        "defaultMode": 0o444,
        "sources": [
            {
                "configMap": {
                    "name": name,
                    "items": [{"key": key, "path": f"{role}/{key}"} for key in sorted(keys)],
                }
            }
            for role, name, keys in sources
        ],
    }


def spec_map(role: str, data: dict[str, str]) -> str:
    """Format the immutable ConfigMap name holding container specs for role."""
    return f"narwhal-spec-{role}-{json_digest(data)[:12]}"


def check(
    values: Mapping[str, Any],
    *,
    namespace: str,
    narwhal_image: str,
    api_key_secret: Mapping[str, str] | None,
) -> None:
    """Validate rendered StatefulSet values against fleet namespace, image, and Secret."""
    if values["namespace"] != namespace:
        raise ValueError(
            f"the engine URLs name namespace {values['namespace']}; run the fleet there, "
            f"not in {namespace}"
        )
    if values["sidecarImage"] != narwhal_image:
        raise ValueError(
            "the engines' attestation sidecars run another Narwhal image than the fleet's; "
            "prepare the engines with the fleet's Narwhal image"
        )
    template = values["podTemplate"]
    for container in [*template["initContainers"], *template["containers"]]:
        for item in container.get("env", []):
            if "secretKeyRef" in (item.get("valueFrom") or {}):
                raise ValueError(
                    f"the engine pod's {container['name']} container reads {item['name']} from "
                    "a Secret into its environment; prepare the engines again, so their pods "
                    "read the API key from a file"
                )
    for volume in template["volumes"]:
        sources = list((volume.get("projected") or {}).get("sources") or [])
        if "secret" in volume:
            sources.append({"secret": {**volume["secret"], "name": volume["secret"]["secretName"]}})
        for source in sources:
            reference = source.get("secret")
            if reference is None:
                continue
            keys = {item["key"] for item in reference.get("items", [])}
            if (reference["name"], keys) == (
                ATTESTATION_KEY_SECRET["name"],
                {ATTESTATION_KEY_SECRET["key"]},
            ):
                continue
            if api_key_secret is None or (reference["name"], keys) != (
                api_key_secret["name"],
                {api_key_secret["key"]},
            ):
                raise ValueError(
                    f"the engines read their API key from Secret {reference['name']} key "
                    f"{', '.join(sorted(keys))}; set the fleet's engine API key to that Secret "
                    "and key, so the routers and gate Jobs send it"
                )


_SIDE_CHANNEL_PORT_SUFFIXES = (
    "_SIDE_CHANNEL_PORT",
    "_BOOTSTRAP_PORT",
    "_TRANSFER_PORT",
)


def _rewrite_container_env(text: str, ports: Mapping[str, Any]) -> str:
    """Update per-ordinal port variables in a rendered `container.env` string."""
    side_channel = str(ports["sideChannel"]) if ports.get("sideChannel") is not None else None
    ucx_range = str(ports["ucxTcpPortRange"]) if ports.get("ucxTcpPortRange") else None
    lines: list[str] = []
    for line in text.splitlines(keepends=True):
        key, sep, _ = line.partition("=")
        ending = "\n" if line.endswith("\n") else ""
        if sep and side_channel is not None and key.endswith(_SIDE_CHANNEL_PORT_SUFFIXES):
            lines.append(f"{key}={side_channel}{ending}")
        elif sep and ucx_range is not None and key == "UCX_TCP_PORT_RANGE":
            lines.append(f"{key}={ucx_range}{ending}")
        else:
            lines.append(line)
    return "".join(lines)


def _dp_rpc_rewrite(
    template_plan: Mapping[str, Any],
    extra_ordinal: int,
    ports: Mapping[str, Any] | None = None,
) -> tuple[str | None, int | None, int | None]:
    """Resolve `(flag, old_port, new_port)` for a template's data-parallel RPC port flag."""
    try:
        flag = plan_launcher(template_plan).dp_rpc_port_flag
    except ValueError:
        flag = None
    if flag is None:
        return None, None, None
    args = list(template_plan.get("args") or [])
    old_raw: str | None = None
    prefix = f"{flag}="
    for idx, token in enumerate(args):
        if token == flag and idx + 1 < len(args):
            old_raw = str(args[idx + 1])
            break
        if isinstance(token, str) and token.startswith(prefix):
            old_raw = token.removeprefix(prefix)
            break
    if old_raw is None or not (old_raw.isascii() and old_raw.isdecimal()):
        return flag, None, None
    old_port = int(old_raw)
    raw_new = ports.get("dpRpc") if ports else None
    new_port = int(raw_new) if raw_new is not None else DP_RPC_BASE + extra_ordinal
    return flag, old_port, new_port


def _rewrite_flag_port(
    args: list[str], flag: str | None, old_port: int | None, new_port: int | None
) -> list[str]:
    """Rewrite `flag` port values (`--flag PORT` or `--flag=PORT`) in `args`."""
    if flag is None or old_port is None or new_port is None:
        return args
    old_str = str(old_port)
    new_str = str(new_port)
    prefix = f"{flag}="
    out = list(args)
    for idx in range(len(out)):
        if out[idx] == flag and idx + 1 < len(out) and out[idx + 1] == old_str:
            out[idx + 1] = new_str
        elif out[idx] == f"{prefix}{old_str}":
            out[idx] = f"{prefix}{new_str}"
    return out


def _kv_events_rewrite(
    template_plan: Mapping[str, Any],
    extra_ordinal: int,
) -> tuple[str | None, str | None, str | None, str | None, str | None]:
    """Resolve `(flag, old_ep, old_replay, new_ep, new_replay)` for loopback TCP KV events."""
    events = template_plan.get("kv_events")
    if not isinstance(events, Mapping) or events.get("socket_dir"):
        return None, None, None, None, None
    old_ep = str(events.get("endpoint") or "")
    old_replay = str(events.get("replay_endpoint") or "")
    if not (old_ep.startswith("tcp://127.0.0.1:") and old_replay.startswith("tcp://127.0.0.1:")):
        return None, None, None, None, None
    args = list(template_plan.get("args") or [])
    try:
        backend = engine_backend(template_plan.get("engine"))
        flag = backend.engine_launcher().launch_settings.kv_events_flag
        dp_size = backend.identity.data_parallel_size({"launch": {"args": args}})
    except ValueError:
        flag = "--kv-events-config"
        dp_size = 1
    if dp_size <= 1:
        old_ep_port = urlsplit(old_ep).port
        old_replay_port = urlsplit(old_replay).port
        if (
            old_ep_port is not None
            and old_replay_port is not None
            and old_replay_port > old_ep_port
        ):
            dp_size = old_replay_port - old_ep_port
    updated = kv_events_tcp_endpoints(extra_ordinal, dp_size)
    return flag, old_ep, old_replay, updated["endpoint"], updated["replay_endpoint"]


def _rewrite_kv_events_json(
    raw: str, old_ep: str, old_replay: str, new_ep: str, new_replay: str
) -> str | None:
    try:
        payload = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("endpoint") != old_ep and payload.get("replay_endpoint") != old_replay:
        return None
    updated = dict(payload)
    if updated.get("endpoint") == old_ep:
        updated["endpoint"] = new_ep
    if updated.get("replay_endpoint") == old_replay:
        updated["replay_endpoint"] = new_replay
    return json.dumps(updated)


def _rewrite_kv_events_args(
    args: list[str],
    flag: str | None,
    old_ep: str | None,
    old_replay: str | None,
    new_ep: str | None,
    new_replay: str | None,
) -> list[str]:
    """Rewrite KV-event JSON config or endpoint flags in `args` for loopback TCP endpoints."""
    if not old_ep or not old_replay or not new_ep or not new_replay:
        return args
    out = list(args)
    prefix = f"{flag}=" if flag else None
    for idx, token in enumerate(out):
        if flag and token == flag and idx + 1 < len(out):
            rewritten = _rewrite_kv_events_json(
                out[idx + 1], old_ep, old_replay, new_ep, new_replay
            )
            if rewritten is not None:
                out[idx + 1] = rewritten
        elif prefix and token.startswith(prefix):
            rewritten = _rewrite_kv_events_json(
                token.removeprefix(prefix), old_ep, old_replay, new_ep, new_replay
            )
            if rewritten is not None:
                out[idx] = f"{prefix}{rewritten}"
        elif token == "--kv-events" and idx + 1 < len(out) and out[idx + 1] == old_ep:
            out[idx + 1] = new_ep
        elif token == f"--kv-events={old_ep}":
            out[idx] = f"--kv-events={new_ep}"
        elif token == "--kv-events-replay" and idx + 1 < len(out) and out[idx + 1] == old_replay:
            out[idx + 1] = new_replay
        elif token == f"--kv-events-replay={old_replay}":
            out[idx] = f"--kv-events-replay={new_replay}"
    return out


def _rewrite_nested_json_args(
    cmd: list[str],
    rewriter: Callable[[list[str]], list[str]],
) -> list[str]:
    """Apply `rewriter` to any JSON-encoded string-list argument in `cmd`."""
    out = list(cmd)
    for idx, token in enumerate(out):
        if not token.startswith("["):
            continue
        try:
            parsed = json.loads(token)
        except ValueError:
            continue
        if isinstance(parsed, list) and all(isinstance(item, str) for item in parsed):
            updated = rewriter(parsed)
            if updated != parsed:
                out[idx] = json.dumps(updated)
    return out


def _synthesize_slot_plan(
    template_plan: Mapping[str, Any],
    template_container_env: str,
    *,
    extra_ordinal: int,
    extra_pod_name: str,
    service: str,
    namespace: str,
    ports: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], str, str, int | None, int, int, str, int | None, int | None]:
    """Derive a per-ordinal launch plan and `container.env` from a sibling template plan."""
    resolved_ports = dict(default_ports(extra_ordinal))
    if ports:
        resolved_ports.update(ports)
    template_role = str(template_plan["role"])
    extra_role = f"engine-{extra_ordinal}"
    extra_plan = copy.deepcopy(dict(template_plan))
    extra_plan["role"] = extra_role
    old_name = str(template_plan.get("name") or template_role)
    extra_plan["name"] = (
        old_name.replace(template_role, extra_role)
        if template_role in old_name
        else f"{old_name}-{extra_ordinal}"
    )
    parsed_ep = urlsplit(str(template_plan["endpoint"]))
    old_engine_port = parsed_ep.port
    new_engine_port = int(resolved_ports["engine"])
    extra_plan["endpoint"] = (
        f"{parsed_ep.scheme}://{extra_pod_name}.{service}.{namespace}.svc:{new_engine_port}"
    )
    parsed_att = urlsplit(str(template_plan["attestation_url"]))
    new_att_port = int(resolved_ports["attestation"])
    extra_plan["attestation_url"] = (
        f"{parsed_att.scheme}://{extra_pod_name}.{service}.{namespace}.svc:"
        f"{new_att_port}{parsed_att.path}"
    )
    extra_plan["attestation_port"] = new_att_port
    new_side_port = int(resolved_ports["sideChannel"])
    extra_plan["side_channel_port"] = new_side_port
    raw_old_nccl = template_plan.get("nccl_port")
    old_nccl_port = int(raw_old_nccl) if raw_old_nccl is not None else None
    new_nccl_port = (
        int(resolved_ports["nccl"])
        if old_nccl_port is not None and resolved_ports.get("nccl") is not None
        else None
    )
    if new_nccl_port is not None:
        extra_plan["nccl_port"] = new_nccl_port
    dp_rpc_flag, old_dp_rpc_port, new_dp_rpc_port = _dp_rpc_rewrite(
        template_plan, extra_ordinal, resolved_ports
    )
    kv_flag, old_kv_ep, old_kv_replay, new_kv_ep, new_kv_replay = _kv_events_rewrite(
        template_plan, extra_ordinal
    )
    if (
        new_kv_ep is not None
        and new_kv_replay is not None
        and isinstance(extra_plan.get("kv_events"), dict)
    ):
        extra_plan["kv_events"]["endpoint"] = new_kv_ep
        extra_plan["kv_events"]["replay_endpoint"] = new_kv_replay
    args = list(extra_plan.get("args") or [])
    args = _rewrite_flag_port(args, "--port", old_engine_port, new_engine_port)
    args = _rewrite_flag_port(args, "--nccl-port", old_nccl_port, new_nccl_port)
    args = _rewrite_flag_port(args, dp_rpc_flag, old_dp_rpc_port, new_dp_rpc_port)
    args = _rewrite_kv_events_args(
        args, kv_flag, old_kv_ep, old_kv_replay, new_kv_ep, new_kv_replay
    )
    extra_plan["args"] = args
    extra_container_env = _rewrite_container_env(template_container_env, resolved_ports)
    if "env_sha256" in extra_plan:
        extra_plan["env_sha256"] = hashlib.sha256(extra_container_env.encode("utf-8")).hexdigest()
    extra_plan_text = json.dumps(extra_plan, indent=2) + "\n"
    ucx_range = str(resolved_ports.get("ucxTcpPortRange") or "")
    return (
        extra_plan,
        extra_plan_text,
        extra_container_env,
        old_engine_port,
        new_engine_port,
        new_side_port,
        ucx_range,
        old_nccl_port,
        new_nccl_port,
    )


def extra_slot_launch_files(
    template_launch_dir: Path,
    extra_ordinal: int,
    *,
    statefulset: str,
    group: str | None,
    ports: Mapping[str, Any] | None = None,
) -> dict[str, bytes]:
    """Build `launch` directory bytes for an autoscaled swing ordinal from a sibling directory."""
    _, template_plan, _ = _load(template_launch_dir)
    template_pod_name = (
        f"{statefulset}-{int(str(template_plan['role']).split('-')[1])}"
        if group is not None
        else str(template_plan["role"])
    )
    service, namespace = _service(template_pod_name, template_plan)
    extra_role = f"engine-{extra_ordinal}"
    extra_pod_name = f"{statefulset}-{extra_ordinal}" if group is not None else extra_role
    template_env_text = (template_launch_dir / "container.env").read_text(encoding="utf-8")
    _, extra_plan_text, extra_env_text, *_ = _synthesize_slot_plan(
        template_plan,
        template_env_text,
        extra_ordinal=extra_ordinal,
        extra_pod_name=extra_pod_name,
        service=service,
        namespace=namespace,
        ports=ports,
    )
    files: dict[str, bytes] = {
        path.relative_to(template_launch_dir).as_posix(): path.read_bytes()
        for path in sorted(template_launch_dir.rglob("*"))
        if path.is_file()
    }
    files["launch.json"] = extra_plan_text.encode("utf-8")
    files["container.env"] = extra_env_text.encode("utf-8")
    if "hook/launch.json" in files:
        files["hook/launch.json"] = extra_plan_text.encode("utf-8")
    return files


def _group_values(
    loaded: Sequence[tuple[str, dict, dict]],
    pods: Mapping[str, EnginePod],
    *,
    statefulset: str,
    group: str | None,
    ordinal_start: int,
    extra_ordinals: Sequence[int] = (),
    extra_ports: Mapping[int, Mapping[str, Any]] | None = None,
) -> dict:
    """Combine one contiguous same-shape group of launch directories into StatefulSet values."""
    template: dict | None = None
    shapes: dict[str, set[str]] = {"image": set(), "resources": set(), "model": set()}
    services, accesses = set(), set()
    config_maps: dict[str, dict] = {}
    sources: dict[str, list[tuple[str, str, list[str]]]] = {name: [] for name in ROLE_VOLUMES}
    spec_sources: list[tuple[str, str, list[str]]] = []
    pins: dict[str, dict[str, str]] = {}
    sidecars = []
    roles = [role for role, _, _ in loaded]
    first_role = roles[0] if roles else "engine-1"
    last_slot: tuple[str, dict, dict[str, dict], dict[str, dict], dict[str, dict], str] | None = (
        None
    )
    for role, plan, manifests in loaded:
        pod_name = pods[role].pod_name
        services.add(_service(pod_name, plan))
        sidecars.append(urlsplit(plan["attestation_url"]).netloc)
        maps = {item["metadata"]["name"]: item for item in manifests["configMaps"]}
        configs: dict[str, dict] = {}
        neutral, files, extracted = _neutral(role, manifests["podSpec"], configs)
        shapes["image"] |= extracted["image"]
        shapes["resources"] |= extracted.get("resources", set())
        shapes["model"].add(json.dumps(extracted["model_volume"], sort_keys=True))
        accesses.add(
            json.dumps({k: manifests[k] for k in ("serviceAccount", "role", "roleBinding")})
        )
        if template is not None and json_digest(neutral) != json_digest(template):
            raise ValueError(
                f"{role}'s pod differs from {first_role}'s beyond its role; one StatefulSet runs "
                "every engine, so their plans may differ only in role, ports and engine flags"
            )
        template = neutral
        for volume, reference in configs.items():
            name = reference["name"]
            config_maps.setdefault(name, maps[name])
            if config_maps[name] != maps[name]:
                raise ValueError(f"two plans render ConfigMap {name} with different data")
            sources[volume].append((pod_name, name, list(maps[name]["data"])))
        data = {
            f"{container}.json": json.dumps(file, indent=2, sort_keys=True) + "\n"
            for container, file in files.items()
        }
        pins[pod_name] = {
            name.removesuffix(".json"): hashlib.sha256(text.encode()).hexdigest()
            for name, text in data.items()
        }
        name = spec_map(role, data)
        config_maps[name] = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": name},
            "immutable": True,
            "data": data,
        }
        spec_sources.append((pod_name, name, list(data)))
        last_slot = (role, plan, configs, maps, files, str(manifests["plan_sha256"]))
    if template is None:
        raise ValueError("name the launch directory of at least one engine")
    resources = json.loads(_one(shapes["resources"], "resource limits"))["limits"]
    model_volume = json.loads(_one(shapes["model"], "model volume"))
    if len(services) != 1:
        raise ValueError("the engine URLs name more than one headless Service or namespace")
    [(service, namespace)] = services
    prepared_pods: list[str] = [pods[role].pod_name for role in roles]
    if extra_ordinals and last_slot is not None:
        (
            _template_role,
            template_plan,
            template_configs,
            template_maps,
            template_files,
            template_plan_sha,
        ) = last_slot
        old_pins_str = literal(
            json.dumps(delivered_files(template_plan, template_plan_sha), sort_keys=True)
        )
        hooks_ref = template_configs["narwhal-hooks"]["name"]
        pod_ref = template_configs["narwhal-pod"]["name"]
        launch_ref = template_configs[LAUNCH_VOLUME]["name"]
        hooks_cm_data = template_maps[hooks_ref]["data"]
        pod_cm_keys = list(template_maps[pod_ref]["data"])
        launch_cm_data = template_maps[launch_ref]["data"]
        for extra_ordinal in extra_ordinals:
            extra_role = f"engine-{extra_ordinal}"
            extra_pod_name = f"{statefulset}-{extra_ordinal}" if group is not None else extra_role
            if extra_pod_name in pins:
                continue
            (
                extra_plan,
                extra_plan_text,
                extra_env_text,
                old_engine_port,
                new_engine_port,
                new_side_port,
                ucx_range,
                old_nccl_port,
                new_nccl_port,
            ) = _synthesize_slot_plan(
                template_plan,
                str(launch_cm_data.get("container.env") or ""),
                extra_ordinal=extra_ordinal,
                extra_pod_name=extra_pod_name,
                service=service,
                namespace=namespace,
                ports=(extra_ports or {}).get(extra_ordinal),
            )
            extra_plan_sha = hashlib.sha256(extra_plan_text.encode("utf-8")).hexdigest()
            new_pins_str = literal(
                json.dumps(delivered_files(extra_plan, extra_plan_sha), sort_keys=True)
            )
            extra_hooks_data = {**hooks_cm_data, "launch.json": extra_plan_text}
            extra_hooks_name = f"{extra_plan['name']}-hooks"
            config_maps[extra_hooks_name] = {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": extra_hooks_name},
                "immutable": True,
                "data": extra_hooks_data,
            }
            sources["narwhal-hooks"].append(
                (extra_pod_name, extra_hooks_name, list(extra_hooks_data))
            )
            sources["narwhal-pod"].append((extra_pod_name, pod_ref, pod_cm_keys))
            extra_launch_data = {
                **launch_cm_data,
                "launch.json": extra_plan_text,
                "container.env": extra_env_text,
            }
            extra_launch_name = f"{extra_plan['name']}-launch"
            config_maps[extra_launch_name] = {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": extra_launch_name},
                "immutable": True,
                "data": extra_launch_data,
            }
            sources[LAUNCH_VOLUME].append(
                (extra_pod_name, extra_launch_name, list(extra_launch_data))
            )
            dp_rpc_flag, old_dp_rpc_port, new_dp_rpc_port = _dp_rpc_rewrite(
                template_plan, extra_ordinal, (extra_ports or {}).get(extra_ordinal)
            )
            kv_flag, old_kv_ep, old_kv_replay, new_kv_ep, new_kv_replay = _kv_events_rewrite(
                template_plan, extra_ordinal
            )

            def _rewrite_engine_args(
                items: list[str],
                *,
                old_ep: int | None = old_engine_port,
                new_ep: int = new_engine_port,
                old_nccl: int | None = old_nccl_port,
                new_nccl: int | None = new_nccl_port,
                rpc_flag: str | None = dp_rpc_flag,
                old_rpc: int | None = old_dp_rpc_port,
                new_rpc: int | None = new_dp_rpc_port,
                ev_flag: str | None = kv_flag,
                old_kv: str | None = old_kv_ep,
                old_rep: str | None = old_kv_replay,
                new_kv: str | None = new_kv_ep,
                new_rep: str | None = new_kv_replay,
            ) -> list[str]:
                items = _rewrite_flag_port(items, "--port", old_ep, new_ep)
                items = _rewrite_flag_port(items, "--nccl-port", old_nccl, new_nccl)
                items = _rewrite_flag_port(items, rpc_flag, old_rpc, new_rpc)
                return _rewrite_kv_events_args(items, ev_flag, old_kv, old_rep, new_kv, new_rep)

            extra_spec_files = copy.deepcopy(template_files)
            for cname, cfile in extra_spec_files.items():
                cmd = [new_pins_str if part == old_pins_str else part for part in cfile["command"]]
                if cname == "engine":
                    cmd = _rewrite_engine_args(cmd)
                elif cname == "runtime-check":
                    cmd = _rewrite_nested_json_args(cmd, _rewrite_engine_args)
                else:
                    cmd = _rewrite_kv_events_args(
                        cmd, kv_flag, old_kv_ep, old_kv_replay, new_kv_ep, new_kv_replay
                    )
                cfile["command"] = cmd
                for item in cfile.get("env", []):
                    item_name = str(item.get("name") or "")
                    if item_name.endswith(_SIDE_CHANNEL_PORT_SUFFIXES):
                        item["value"] = str(new_side_port)
                    elif item_name == "UCX_TCP_PORT_RANGE" and ucx_range:
                        item["value"] = ucx_range
            extra_spec_data = {
                f"{container}.json": json.dumps(file, indent=2, sort_keys=True) + "\n"
                for container, file in extra_spec_files.items()
            }
            pins[extra_pod_name] = {
                name.removesuffix(".json"): hashlib.sha256(text.encode()).hexdigest()
                for name, text in extra_spec_data.items()
            }
            extra_spec_name = spec_map(extra_role, extra_spec_data)
            config_maps[extra_spec_name] = {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": extra_spec_name},
                "immutable": True,
                "data": extra_spec_data,
            }
            spec_sources.append((extra_pod_name, extra_spec_name, list(extra_spec_data)))
            prepared_pods.append(extra_pod_name)
    access = json.loads(_one(accesses, "attestation access objects"))
    plan = loaded[0][1]
    gpu_resource = plan["kubernetes"]["gpu_resource"]
    rdma_resource = plan["kubernetes"]["rdma_resource"]
    limits = {gpu_resource: str(plan["kubernetes"]["gpus"])}
    if rdma_resource is not None:
        limits[rdma_resource] = "1"
    if resources != limits:
        raise ValueError("the engine pod's resource limits differ from its plan")
    command = [
        "python3",
        "-I",
        "-B",
        "-c",
        escape(LAUNCHER),
        SPEC_MOUNT,
        escape(json.dumps(pins, sort_keys=True, separators=(",", ":"))),
    ]
    for container in [*template["initContainers"], *template["containers"]]:
        if container["name"] != SIDECAR:
            container["command"] = [*command, container["name"]]
    for volume in template["volumes"]:
        if volume["name"] in ROLE_VOLUMES:
            volume["projected"] = _projected(sources[volume["name"]])
        elif volume["name"] == SPEC_VOLUME:
            volume["projected"] = _projected(spec_sources)
    result: dict[str, Any] = {
        "schema": SCHEMA,
        "schemaVersion": SCHEMA_VERSION,
        "count": len(roles),
        "preparedPods": prepared_pods,
        "image": _one(shapes["image"], "engine image"),
        "gpuResource": gpu_resource,
        "gpus": plan["kubernetes"]["gpus"],
        "rdmaResource": rdma_resource,
        "modelVolume": model_volume,
        "serviceName": service,
        "namespace": namespace,
        "sidecarImage": plan["kubernetes"]["sidecar_image"],
        "sidecars": sidecars,
        "configMaps": [config_maps[name] for name in sorted(config_maps)],
        "access": access,
        "podTemplate": template,
    }
    if group is not None:
        result["statefulSet"] = statefulset
        result["group"] = group
        result["ordinalStart"] = ordinal_start
        result["roles"] = roles
        result["pods"] = {role: pods[role].pod_name for role in roles}
    return result


def statefulset_values(
    runs: Sequence[Path],
    *,
    extra_ordinals: Sequence[int] = (),
    extra_ports: Mapping[int, Mapping[str, Any]] | None = None,
) -> dict:
    """Combine per-engine Kubernetes launch directories into one StatefulSet values dict."""
    loaded = sorted((_load(run) for run in runs), key=lambda item: int(item[0].split("-")[1]))
    roles = [role for role, _, _ in loaded]
    if roles != [f"engine-{n}" for n in range(1, len(roles) + 1)]:
        raise ValueError(
            f"the StatefulSet names its pods engine-1 onwards; the plans name {', '.join(roles)}"
        )
    if not loaded:
        raise ValueError("name the launch directory of at least one engine")
    pods = {
        role: EnginePod(
            role=role,
            statefulset=STATEFULSET,
            group=None,
            ordinal=n,
            pod_name=role,
            gpus=int(plan["kubernetes"]["gpus"]),
        )
        for n, (role, plan, _) in enumerate(loaded, start=1)
    }
    return _group_values(
        loaded,
        pods,
        statefulset=STATEFULSET,
        group=None,
        ordinal_start=1,
        extra_ordinals=extra_ordinals,
        extra_ports=extra_ports,
    )


def engine_sets(
    runs: Sequence[Path],
    *,
    extra_slots: Mapping[str, Sequence[int]] | None = None,
    extra_ports: Mapping[int, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build single-StatefulSet values for uniform fleets or per-shape sets for mixed fleets."""
    loaded = sorted((_load(run) for run in runs), key=lambda item: int(item[0].split("-")[1]))
    if not loaded:
        raise ValueError("name the launch directory of at least one engine")
    roles = [role for role, _, _ in loaded]
    if roles != [f"engine-{n}" for n in range(1, len(roles) + 1)]:
        raise ValueError(
            f"the StatefulSet names its pods engine-1 onwards; the plans name {', '.join(roles)}"
        )
    gpus_by_role = {role: int(plan["kubernetes"]["gpus"]) for role, plan, _ in loaded}
    if len(set(gpus_by_role.values())) <= 1:
        return statefulset_values(
            runs,
            extra_ordinals=(extra_slots or {}).get(STATEFULSET, ()),
            extra_ports=extra_ports,
        )
    pods = engine_pods(gpus_by_role)
    grouped: list[tuple[str, str, int, list[tuple[str, dict, dict]]]] = []
    for item in loaded:
        pod = pods[item[0]]
        if pod.group is None:
            raise ValueError(f"{item[0]} has no engine group in mixed-shape fleet")
        if grouped and grouped[-1][0] == pod.statefulset:
            grouped[-1][3].append(item)
        else:
            grouped.append((pod.statefulset, pod.group, pod.ordinal, [item]))
    sets = [
        _group_values(
            items,
            pods,
            statefulset=sts,
            group=group,
            ordinal_start=start_n,
            extra_ordinals=(extra_slots or {}).get(sts, ()),
            extra_ports=extra_ports,
        )
        for sts, group, start_n, items in grouped
    ]
    services = {(s["serviceName"], s["namespace"]) for s in sets}
    if len(services) != 1:
        raise ValueError("the engine URLs name more than one headless Service or namespace")
    [(service, namespace)] = services
    sidecar_images = {s["sidecarImage"] for s in sets}
    if len(sidecar_images) != 1:
        raise ValueError("the engines' attestation sidecars differ in Narwhal image")
    sidecars = [urlsplit(plan["attestation_url"]).netloc for _, plan, _ in loaded]
    return {
        "schema": SCHEMA,
        "schemaVersion": SCHEMA_VERSION,
        "count": len(roles),
        "serviceName": service,
        "namespace": namespace,
        "sidecarImage": next(iter(sidecar_images)),
        "sidecars": sidecars,
        "sets": sets,
    }
