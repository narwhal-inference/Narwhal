"""Multi-fleet HAProxy endpoint lifecycle, weight calculation, and SSH socket supervision."""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..deployment import balancer
from ..deployment.spec import fleet_spec, release_manifest
from ..files import replace_private
from ..runtime.control_token import ROUTER_TOKEN_ENV, headers, token_problem
from . import names, remote
from .names import SavedFleet

SCHEMA = "narwhal.fleets-endpoint"
DEFAULT_BIND = "127.0.0.1:8080"
DEFAULT_PORT = 8080
PROBE_TIMEOUT_S = 2.0
START_TIMEOUT_S = 15.0
MIN_HAPROXY_VERSION = (3, 4)
NON_LOOPBACK_WARNING = (
    "narwhal: fleets endpoint up: warning: binding {bind} exposes the multi-fleet endpoint "
    "beyond loopback without client authentication; place an authenticating proxy in front of it."
)


@dataclass(frozen=True)
class ResolvedFleet:
    """Resolved upstream target, served model, and slot count for one named fleet."""

    name: str
    target: str
    location: str
    address: str
    model: str
    slots: int | None
    weight: int = 1
    ssl: bool = False
    remote_host: str = ""
    remote_run: str = ""
    client_url: str = ""

    def as_backend(self) -> balancer.FleetBackend:
        """Convert to a `balancer.FleetBackend` for HAProxy rendering."""
        return balancer.FleetBackend(
            name=self.name,
            address=self.address,
            model=self.model,
            slots=self.slots,
            weight=self.weight,
            ssl=self.ssl,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize fleet endpoint metadata for `endpoint.json` and JSON command output."""
        return {
            "fleet": self.name,
            "target": self.target,
            "location": self.location,
            "address": self.address,
            "model": self.model,
            "slots": self.slots,
            "weight": self.weight,
            **({"url": self.client_url} if self.client_url else {}),
        }


@dataclass(frozen=True)
class ActiveEndpoint:
    """Connection URL and resolved fleets for an active or ephemeral HAProxy endpoint."""

    url: str
    bind: str
    runtime: str
    fleets: tuple[ResolvedFleet, ...]
    reused: bool = False


def state_path() -> Path:
    """Return the `endpoint.json` path beside `fleets.json`."""
    return names.path().parent / "endpoint.json"


def _container_name() -> str:
    """Return the deterministic Docker container name for the managed HAProxy endpoint."""
    digest = hashlib.sha256(str(state_path()).encode("utf-8")).hexdigest()[:12]
    return f"narwhal-endpoint-{digest}"


def normalize_bind(bind: str | None, port: int | None = None) -> tuple[str, str, int]:
    """Validate and normalize `--bind` and optional `--port` into `(bind, probe_url, port)`."""
    raw = (bind or DEFAULT_BIND).strip()
    if not raw:
        raise ValueError("--bind cannot be empty")
    if raw.startswith(":"):
        port_str = raw[1:]
        if port_str and not port_str.isdigit():
            raise ValueError(f"invalid port in --bind {raw!r}")
        port_num = port if port is not None else (int(port_str) if port_str else DEFAULT_PORT)
        _check_port(port_num)
        return f":{port_num}", f"http://127.0.0.1:{port_num}", port_num
    probe = raw if "://" in raw else f"http://{raw}"
    if "://" in raw:
        raise ValueError("--bind takes HOST:PORT or HOST, without a URL scheme")
    parsed = urlsplit(probe)
    host = parsed.hostname
    if not host:
        raise ValueError(f"invalid --bind address {raw!r}")
    try:
        parsed_port = parsed.port
    except ValueError:
        raise ValueError(f"invalid port in --bind {raw!r}") from None
    effective_port = (
        port if port is not None else (parsed_port if parsed_port is not None else DEFAULT_PORT)
    )
    _check_port(effective_port)
    formatted_host = f"[{host}]" if ":" in host else host
    normalized = f"{formatted_host}:{effective_port}"
    probe_host = (
        "127.0.0.1"
        if host in ("0.0.0.0", "*")  # noqa: S104
        else ("[::1]" if host == "::" else formatted_host)
    )
    return normalized, f"http://{probe_host}:{effective_port}", effective_port


def _check_port(port: int) -> None:
    """Raise `ValueError` when `port` falls outside `1..65535`."""
    if not 1 <= port <= 65535:
        raise ValueError(f"port must be between 1 and 65535, got {port}")


def validate_client_url(url: str, *, where: str = "--url") -> str:
    """Validate an HTTP or HTTPS base URL without embedded credentials."""
    cleaned = url.strip().rstrip("/")
    parsed = urlsplit(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"{where}: use an http:// or https:// base URL, got {url!r}")
    if parsed.username or parsed.password or "@" in parsed.netloc:
        raise ValueError(f"{where}: do not embed credentials in URL")
    if parsed.query or parsed.fragment:
        raise ValueError(f"{where}: URL must not include a query or fragment")
    try:
        port = parsed.port
    except ValueError:
        raise ValueError(f"{where}: invalid port in {url!r}") from None
    if port is not None:
        _check_port(port)
    return cleaned


def parse_url_overrides(items: Sequence[str]) -> dict[str, str]:
    """Parse `FLEET=URL` overrides into a mapping keyed by saved fleet name."""
    overrides: dict[str, str] = {}
    for item in items:
        fleet_name, sep, raw_url = item.partition("=")
        fleet_name = fleet_name.strip()
        if not sep or not names.NAME.fullmatch(fleet_name):
            raise ValueError(f"--url {item!r} must have the form FLEET=http://HOST:PORT")
        overrides[fleet_name] = validate_client_url(raw_url, where=f"--url {fleet_name}")
    return overrides


def _positive_int(value: Any) -> int | None:
    """Return `value` when it is a positive integer, or None."""
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _template_slots(template_doc: Mapping[str, Any] | None) -> int | None:
    """Extract the per-engine slot count from a local `template.json` mapping."""
    if not isinstance(template_doc, Mapping):
        return None
    runtime = template_doc.get("runtime")
    if isinstance(runtime, Mapping):
        for key in ("slots", "max_sequences"):
            if (found := _positive_int(runtime.get(key))) is not None:
                return found
    return _positive_int(template_doc.get("max_num_seqs"))


def _profile_decode_limits(profiles_path: Path | None) -> dict[str, int]:
    """Load per-engine `decode_max_requests` limits from `profiles.json` when present."""
    if profiles_path is None or not profiles_path.is_file():
        return {}
    with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
        raw = json.loads(profiles_path.read_text(encoding="utf-8"))
        rows = raw.get("profiles") if isinstance(raw, Mapping) else None
        if isinstance(rows, list):
            out: dict[str, int] = {}
            for row in rows:
                if isinstance(row, Mapping) and isinstance(row.get("iid"), str):
                    limit = _positive_int(row.get("decode_max_requests"))
                    if limit is not None:
                        out[row["iid"]] = limit
            return out
        if isinstance(rows, Mapping):
            out = {}
            for iid, row in rows.items():
                if isinstance(iid, str) and isinstance(row, Mapping):
                    limit = _positive_int(row.get("decode_max_requests"))
                    if limit is not None:
                        out[iid] = limit
            return out
    return {}


def compute_fleet_slots(
    *,
    state_doc: Mapping[str, Any] | None,
    template_doc: Mapping[str, Any] | None,
    profile_limits: Mapping[str, int] | None = None,
    configured_engines: Sequence[str] = (),
    engine_count: int | None = None,
) -> int | None:
    """Compute total fleet slots from attested sequence limits, template slots, or profiles."""
    tpl_slots = _template_slots(template_doc)
    prof_map = dict(profile_limits or {})
    seats_engines: Mapping[str, Any] = {}
    engine_ids: list[str] = []
    if isinstance(state_doc, Mapping):
        seats = state_doc.get("seats")
        if isinstance(seats, Mapping) and isinstance(seats.get("engines"), Mapping):
            seats_engines = seats["engines"]
        pools = state_doc.get("pools")
        seen: dict[str, None] = {}
        if isinstance(pools, Mapping):
            for members in pools.values():
                if isinstance(members, list):
                    for iid in members:
                        if isinstance(iid, str) and iid:
                            seen[iid] = None
        for iid in seats_engines:
            if isinstance(iid, str) and iid:
                seen[iid] = None
        resident = state_doc.get("resident")
        if isinstance(resident, Mapping):
            for iid in resident:
                if isinstance(iid, str) and iid:
                    seen[iid] = None
        engine_ids = list(seen)
    if not engine_ids and configured_engines:
        engine_ids = list(dict.fromkeys(e for e in configured_engines if e))

    if engine_ids:
        total = 0
        known = False
        for iid in engine_ids:
            seat_info = seats_engines.get(iid)
            seat_map = seat_info if isinstance(seat_info, Mapping) else {}
            chosen = (
                _positive_int(seat_map.get("sequence_limit"))
                or tpl_slots
                or _positive_int(prof_map.get(iid))
                or _positive_int(seat_map.get("decode"))
            )
            if chosen is not None:
                total += chosen
                known = True
        if known:
            return total

    if tpl_slots is not None and engine_count is not None and engine_count > 0:
        return tpl_slots * engine_count
    if prof_map:
        positive = [v for v in prof_map.values() if v > 0]
        if positive:
            if engine_count is not None and engine_count > len(positive):
                return sum(positive) + positive[0] * (engine_count - len(positive))
            return sum(positive)
    return tpl_slots


def _probe_router(
    base_url: str,
    *,
    token: str = "",
    uds: Path | None = None,
    timeout_s: float = PROBE_TIMEOUT_S,
) -> tuple[dict[str, Any] | None, str | None]:
    """Probe `/v1/models` and `/narwhal/state` on `base_url` and return `(state, model)`."""
    transport = httpx.HTTPTransport(uds=str(uds)) if uds is not None else None
    auth = headers(token) if token and token_problem(token) is None else {}
    state_doc: dict[str, Any] | None = None
    model_name: str | None = None
    with (
        contextlib.suppress(httpx.HTTPError, OSError, ValueError),
        httpx.Client(timeout=timeout_s, transport=transport, trust_env=False) as client,
    ):
        models_resp = client.get(f"{base_url.rstrip('/')}/v1/models")
        if models_resp.status_code == 200:
            items = (models_resp.json() or {}).get("data") or []
            for item in items:
                if isinstance(item, Mapping) and isinstance(item.get("id"), str) and item["id"]:
                    model_name = item["id"]
                    break
        if auth:
            state_resp = client.get(f"{base_url.rstrip('/')}/narwhal/state", headers=auth)
            if state_resp.status_code == 200:
                parsed = state_resp.json()
                if isinstance(parsed, dict):
                    state_doc = parsed
    return state_doc, model_name


def _url_to_haproxy_address(url: str) -> tuple[str, bool]:
    """Convert an HTTP or HTTPS `url` into `(host:port, ssl)` for an HAProxy `server` line."""
    parsed = urlsplit(url)
    ssl = parsed.scheme == "https"
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if ssl else 80)
    formatted_host = f"[{host}]" if ":" in host else host
    return f"{formatted_host}:{port}", ssl


def _ssh_manifest_client_url(fleet_path: Path) -> str:
    """Extract a non-loopback client URL from an SSH `NarwhalFleet` manifest, or `""`."""
    with contextlib.suppress(Exception):
        doc = fleet_spec.read_document(fleet_path)
        ssh = ((doc.get("spec") or {}).get("ssh")) or {}
        if not isinstance(ssh, Mapping):
            return ""
        lb = ssh.get("loadBalancer")
        if isinstance(lb, Mapping):
            if isinstance(lb.get("url"), str) and lb["url"].strip():
                return validate_client_url(
                    lb["url"], where=f"{fleet_path} spec.ssh.loadBalancer.url"
                )
            tls = lb.get("tls")
            if isinstance(tls, Mapping) and isinstance(tls.get("url"), str) and tls["url"].strip():
                return validate_client_url(
                    tls["url"], where=f"{fleet_path} spec.ssh.loadBalancer.tls.url"
                )
        router = ssh.get("router")
        if (
            isinstance(router, Mapping)
            and isinstance(router.get("url"), str)
            and router["url"].strip()
        ):
            candidate = validate_client_url(
                router["url"], where=f"{fleet_path} spec.ssh.router.url"
            )
            addr, _ = _url_to_haproxy_address(candidate)
            if not balancer.is_loopback_bind(addr):
                return candidate
    return ""


def _resolve_local_fleet(name: str, saved: SavedFleet) -> ResolvedFleet:
    """Resolve router address, served model, and slot count for a workstation local fleet."""
    root = Path(saved.run).expanduser().resolve()
    instance_path = root / "instance.json"
    if not instance_path.is_file():
        raise ValueError(
            f"fleet {name} has no prepared local instance at {root}; "
            f"run narwhal deploy run --fleet {name}"
        )
    instance_doc = json.loads(instance_path.read_text(encoding="utf-8"))
    router_url = str(instance_doc.get("router_url") or "").rstrip("/")
    if not router_url:
        raise ValueError(f"fleet {name} instance.json has no router_url")
    template_doc: dict[str, Any] = {}
    if (root / "template.json").is_file():
        with contextlib.suppress(OSError, ValueError):
            template_doc = json.loads((root / "template.json").read_text(encoding="utf-8"))
    token = ""
    if (root / "router-token").is_file():
        with contextlib.suppress(OSError):
            token = (root / "router-token").read_text(encoding="utf-8").strip()
    run_dir: Path | None = None
    if (root / "lifecycle.json").is_file():
        with contextlib.suppress(OSError, ValueError):
            raw_run = json.loads((root / "lifecycle.json").read_text(encoding="utf-8")).get("run")
            if isinstance(raw_run, str) and raw_run:
                run_dir = Path(raw_run)
    fleet_doc: dict[str, Any] = {}
    for candidate in ([run_dir / "fleet.json"] if run_dir else []) + [root / "fleet.json"]:
        if candidate.is_file():
            with contextlib.suppress(OSError, ValueError):
                fleet_doc = json.loads(candidate.read_text(encoding="utf-8"))
                break
    profiles_path: Path | None = None
    if isinstance(fleet_doc.get("profiles"), Mapping) and fleet_doc["profiles"].get("path"):
        p = Path(str(fleet_doc["profiles"]["path"]))
        profiles_path = p if p.is_absolute() else ((run_dir or root) / p)
    elif run_dir and (run_dir / "profiles.json").is_file():
        profiles_path = run_dir / "profiles.json"

    state_doc, probed_model = _probe_router(router_url, token=token)
    model = (
        probed_model
        or (str(fleet_doc["model"]) if isinstance(fleet_doc.get("model"), str) else "")
        or str((template_doc.get("model") or {}).get("served_name") or "")
    )
    if not model:
        raise ValueError(f"cannot determine served model for fleet {name}")
    configured_engines = [
        str(e["iid"])
        for e in (fleet_doc.get("engines") or [])
        if isinstance(e, Mapping) and isinstance(e.get("iid"), str)
    ]
    engine_count = _positive_int(instance_doc.get("engine_count")) or (
        len(configured_engines) if configured_engines else None
    )
    slots = compute_fleet_slots(
        state_doc=state_doc,
        template_doc=template_doc,
        profile_limits=_profile_decode_limits(profiles_path),
        configured_engines=configured_engines,
        engine_count=engine_count,
    )
    address, ssl = _url_to_haproxy_address(router_url)
    return ResolvedFleet(
        name=name,
        target="local",
        location=saved.location,
        address=address,
        model=model,
        slots=slots,
        ssl=ssl,
    )


def _resolve_remote_local_fleet(
    name: str,
    saved: SavedFleet,
    socket_path: Path,
    *,
    hold_open: list[remote.RemoteRun] | None = None,
) -> ResolvedFleet:
    """Probe a remote `HOST:DIR` fleet over SSH and resolve its forwarded Unix socket target."""
    runner = remote.RemoteRun(saved.host, saved.run, socket_path=socket_path)
    keep = False
    try:
        sock = runner.socket()
        docs = runner.documents
        raw_tpl = docs.get("template.json")
        template_doc: dict[str, Any] = raw_tpl if isinstance(raw_tpl, dict) else {}
        raw_inst = docs.get("instance.json")
        instance_doc: dict[str, Any] = raw_inst if isinstance(raw_inst, dict) else {}
        state_doc, probed_model = _probe_router(
            runner.address or "http://router",
            token=runner.token,
            uds=sock,
        )
        model = probed_model or str((template_doc.get("model") or {}).get("served_name") or "")
        if not model:
            raise ValueError(f"cannot determine served model for fleet {name} on {saved.host}")
        slots = compute_fleet_slots(
            state_doc=state_doc,
            template_doc=template_doc,
            engine_count=_positive_int(instance_doc.get("engine_count")),
        )
        if hold_open is not None:
            hold_open.append(runner)
            keep = True
        return ResolvedFleet(
            name=name,
            target="local",
            location=saved.location,
            address=f"unix@{sock}",
            model=model,
            slots=slots,
            remote_host=saved.host,
            remote_run=saved.run,
        )
    finally:
        if not keep:
            runner.close()


def _resolve_deployed_fleet(name: str, saved: SavedFleet, client_url: str) -> ResolvedFleet:
    """Resolve upstream address, served model, and slot count for an SSH or Kubernetes fleet."""
    loaded_env: dict[str, str] = {}
    if saved.fleet:
        base = Path(saved.directory) if saved.directory else None
        with contextlib.suppress(Exception):
            loaded_env = dict(
                fleet_spec.load(
                    Path(saved.fleet), target=saved.target, environ=os.environ, base=base
                ).env
            )
    token = loaded_env.get(ROUTER_TOKEN_ENV) or os.environ.get(ROUTER_TOKEN_ENV, "")
    state_doc, probed_model = _probe_router(client_url, token=token)
    run_str = names._run_of(saved)
    run_dir = Path(run_str) if run_str else None
    fleet_doc: dict[str, Any] = {}
    profiles_path: Path | None = None
    if run_dir and run_dir.is_dir():
        for candidate in sorted(run_dir.glob("stages/*fleet-limits*/fleet.json")):
            with contextlib.suppress(OSError, ValueError):
                fleet_doc = json.loads(candidate.read_text(encoding="utf-8"))
                break
        for prof_candidate in sorted(run_dir.glob("stages/*profile*/profiles.json")):
            profiles_path = prof_candidate
            break
    model = (
        probed_model
        or loaded_env.get("NARWHAL_ENGINE_MODEL_NAME", "")
        or (str(fleet_doc["model"]) if isinstance(fleet_doc.get("model"), str) else "")
    )
    if not model and saved.fleet:
        with contextlib.suppress(Exception):
            raw_doc = fleet_spec.read_document(Path(saved.fleet))
            raw_model = (((raw_doc.get("spec") or {}).get("engines") or {}).get("model") or {}).get(
                "name"
            )
            if isinstance(raw_model, str) and raw_model.strip():
                model = raw_model.strip()
    if not model:
        raise ValueError(
            f"cannot determine served model for fleet {name} at {client_url}; "
            "ensure the fleet router is reachable or save its NarwhalFleet manifest"
        )
    configured_engines = [
        str(e["iid"])
        for e in (fleet_doc.get("engines") or [])
        if isinstance(e, Mapping) and isinstance(e.get("iid"), str)
    ]
    slots = compute_fleet_slots(
        state_doc=state_doc,
        template_doc=None,
        profile_limits=_profile_decode_limits(profiles_path),
        configured_engines=configured_engines,
        engine_count=len(configured_engines) if configured_engines else None,
    )
    address, ssl = _url_to_haproxy_address(client_url)
    return ResolvedFleet(
        name=name,
        target=saved.target,
        location=saved.location,
        address=address,
        model=model,
        slots=slots,
        ssl=ssl,
        client_url=client_url,
    )


def validate_fleet_selection(
    selected_names: Sequence[str],
    saved_map: Mapping[str, SavedFleet],
    *,
    url_overrides: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Validate selected fleet names and return client URLs for SSH and Kubernetes fleets."""
    if not selected_names:
        raise ValueError("no fleets are saved; add fleets with narwhal fleets add NAME LOCATION")
    unknown = [n for n in selected_names if n not in saved_map]
    if unknown:
        if not saved_map:
            raise ValueError(f"no fleet is named {unknown[0]}; no fleets are saved")
        raise ValueError(
            f"no fleet is named {unknown[0]}; saved fleets: {', '.join(sorted(saved_map))}"
        )
    overrides = dict(url_overrides or {})
    extra_urls = sorted(set(overrides) - set(selected_names))
    if extra_urls:
        raise ValueError(f"--url names {extra_urls[0]}, which is not among the selected fleets")

    client_urls: dict[str, str] = {}
    missing_urls: list[str] = []
    for name in selected_names:
        saved = saved_map[name]
        if saved.target == "local":
            continue
        chosen = overrides.get(name) or saved.url
        if chosen:
            client_urls[name] = validate_client_url(chosen, where=f"fleet {name}")
            continue
        if saved.target == "ssh" and saved.fleet:
            inferred = _ssh_manifest_client_url(Path(saved.fleet))
            if inferred:
                client_urls[name] = inferred
                continue
        missing_urls.append(name)

    if missing_urls:
        joined = ", ".join(missing_urls)
        raise ValueError(
            f"no reachable client URL for {joined}; pass --url FLEET=http://HOST:PORT "
            "or save one with narwhal fleets add NAME LOCATION --url http://HOST:PORT"
        )
    return client_urls


def resolve_fleets(
    selected_names: Sequence[str],
    saved_map: Mapping[str, SavedFleet],
    *,
    runtime_dir: Path,
    url_overrides: Mapping[str, str] | None = None,
    hold_open: list[remote.RemoteRun] | None = None,
) -> list[ResolvedFleet]:
    """Resolve endpoints, served models, slot counts, and scaled weights for `selected_names`."""
    client_urls = validate_fleet_selection(
        selected_names,
        saved_map,
        url_overrides=url_overrides,
    )

    raw_resolved: list[ResolvedFleet] = []
    for name in selected_names:
        saved = saved_map[name]
        if saved.target == "local" and saved.host:
            sock_path = runtime_dir / f"{name}.sock"
            raw_resolved.append(
                _resolve_remote_local_fleet(name, saved, sock_path, hold_open=hold_open)
            )
        elif saved.target == "local":
            raw_resolved.append(_resolve_local_fleet(name, saved))
        else:
            raw_resolved.append(_resolve_deployed_fleet(name, saved, client_urls[name]))

    weights = balancer.scale_weights({item.name: item.slots for item in raw_resolved})
    return [dataclasses.replace(item, weight=weights[item.name]) for item in raw_resolved]


def detect_runtime() -> tuple[str, str]:
    """Select Docker (`HAPROXY_IMAGE`) or an installed `haproxy` 3.4+ binary."""
    forced = os.environ.get("NARWHAL_ENDPOINT_RUNTIME", "").strip().lower()
    if forced != "haproxy":
        docker = shutil.which("docker")
        if docker:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                probe = subprocess.run(  # noqa: S603
                    [docker, "version", "--format", "{{.Server.Version}}"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                if probe.returncode == 0 and probe.stdout.strip():
                    return "docker", docker
        if forced == "docker":
            raise RuntimeError("Docker daemon is unavailable for narwhal fleets endpoint")

    haproxy = shutil.which("haproxy")
    if haproxy:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            ver = subprocess.run(  # noqa: S603
                [haproxy, "-v"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            matched = re.search(r"HAProxy version (\d+)\.(\d+)", ver.stdout + ver.stderr)
            if matched and (int(matched[1]), int(matched[2])) >= MIN_HAPROXY_VERSION:
                return "haproxy", haproxy
            if matched:
                raise RuntimeError(
                    f"installed haproxy is {matched[1]}.{matched[2]}, "
                    "but narwhal fleets endpoint requires haproxy 3.4 or newer (or Docker)"
                )
    raise RuntimeError(
        "narwhal fleets endpoint requires Docker or an installed haproxy 3.4 or newer"
    )


def validate_haproxy_config(
    cfg_path: Path,
    *,
    runtime: tuple[str, str] | None = None,
) -> None:
    """Validate `cfg_path` with `haproxy -c` via the pinned Docker image or host `haproxy`."""
    kind, binary = detect_runtime() if runtime is None else runtime
    mount_dir = cfg_path.parent.resolve()
    if kind == "docker":
        cmd = [
            binary,
            "run",
            "--rm",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "-v",
            f"{mount_dir}:{mount_dir}:ro",
            release_manifest.HAPROXY_IMAGE,
            "haproxy",
            "-c",
            "-f",
            str(cfg_path.resolve()),
        ]
    else:
        cmd = [binary, "-c", "-f", str(cfg_path.resolve())]
    done = subprocess.run(  # noqa: S603
        cmd, capture_output=True, text=True, timeout=30, check=False
    )
    if done.returncode != 0:
        detail = (done.stderr or done.stdout).strip() or f"haproxy -c exited {done.returncode}"
        raise ValueError(f"HAProxy rejected the generated configuration: {detail}")


def _pid_alive(pid: int | None) -> bool:
    """Return True when `pid` is a running non-zombie process."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    with contextlib.suppress(ChildProcessError, OSError):
        waited_pid, _ = os.waitpid(pid, os.WNOHANG)
        if waited_pid == pid:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    proc_stat = Path(f"/proc/{pid}/stat")
    with contextlib.suppress(OSError, ValueError, IndexError):
        if proc_stat.is_file():
            after_comm = proc_stat.read_text(encoding="utf-8").rsplit(")", 1)[1].split()
            if after_comm and after_comm[0] == "Z":
                return False
    return True


def _signal_process_tree(pid: int, sig: int) -> None:
    """Send `sig` to `pid`'s process group when `pid` leads it, or to `pid` directly."""
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        if os.getpgid(pid) == pid:
            os.killpg(pid, sig)
            return
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.kill(pid, sig)


def _stop_pid(pid: int | None, *, sig: int = signal.SIGTERM, timeout_s: float = 3.0) -> None:
    """Send `sig` to `pid` and its process group, and escalate to `SIGKILL` after `timeout_s`."""
    if not isinstance(pid, int) or pid <= 0:
        return
    _signal_process_tree(pid, sig)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return
        time.sleep(0.05)
    _signal_process_tree(pid, signal.SIGKILL)
    with contextlib.suppress(ChildProcessError, OSError):
        os.waitpid(pid, os.WNOHANG)


def _container_running(docker_bin: str, container_name: str) -> bool:
    """Return True when Docker container `container_name` is running."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        done = subprocess.run(  # noqa: S603
            [docker_bin, "inspect", "-f", "{{.State.Running}}", container_name],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return done.returncode == 0 and done.stdout.strip() == "true"
    return False


def _stop_container(docker_bin: str, container_name: str) -> None:
    """Force-remove Docker container `container_name` when present."""
    if not container_name:
        return
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(  # noqa: S603
            [docker_bin, "rm", "-f", container_name],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )


def _wait_listener(
    probe_url: str,
    *,
    is_alive: Any,
    timeout_s: float = START_TIMEOUT_S,
) -> bool:
    """Wait until HAProxy accepts HTTP connections on `probe_url` and return `/ready == 200`."""
    deadline = time.monotonic() + timeout_s
    answered = False
    while time.monotonic() < deadline:
        if not is_alive():
            break
        try:
            resp = httpx.get(f"{probe_url}/ready", timeout=0.5, trust_env=False)
            answered = True
            if resp.status_code == 200:
                return True
        except httpx.HTTPError:
            pass
        time.sleep(0.05)
    if not is_alive():
        raise RuntimeError(f"HAProxy exited before listening at {probe_url}")
    if not answered:
        raise RuntimeError(
            f"HAProxy did not accept connections at {probe_url} within {timeout_s:g}s"
        )
    return False


def _start_tunnel_holder(runtime_dir: Path, remotes: Sequence[ResolvedFleet]) -> int:
    """Launch a detached background holder keeping `RemoteRun` SSH sockets open."""
    spec_path = runtime_dir / "tunnels.json"
    ready_path = runtime_dir / "tunnels.ready"
    error_path = runtime_dir / "tunnels.error"
    payload = {
        "ssh": list(remote.SSH),
        "ready": str(ready_path),
        "error": str(error_path),
        "fleets": [
            {
                "name": item.name,
                "host": item.remote_host,
                "run": item.remote_run,
                "socket": str(runtime_dir / f"{item.name}.sock"),
            }
            for item in remotes
        ],
    }
    replace_private(spec_path, json.dumps(payload, indent=2) + "\n")
    proc = subprocess.Popen(  # noqa: S603
        [sys.executable, "-m", "narwhal.fleet.endpoint", "_hold", str(spec_path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.monotonic() + START_TIMEOUT_S
    while time.monotonic() < deadline:
        if ready_path.is_file():
            return proc.pid
        if proc.poll() is not None:
            break
        time.sleep(0.05)
    _stop_pid(proc.pid)
    cause = (
        error_path.read_text(encoding="utf-8").strip()
        if error_path.is_file()
        else "tunnel setup timed out"
    )
    raise RuntimeError(f"failed to open SSH forward for multi-fleet endpoint: {cause}")


def _start_haproxy(
    *,
    kind: str,
    binary: str,
    cfg_path: Path,
    runtime_dir: Path,
    container_name: str,
) -> tuple[int | None, str]:
    """Validate `cfg_path` and launch HAProxy via Docker or a host `haproxy` process."""
    validate_haproxy_config(cfg_path, runtime=(kind, binary))
    if kind == "docker":
        _stop_container(binary, container_name)
        done = subprocess.run(  # noqa: S603
            [
                binary,
                "run",
                "-d",
                "--rm",
                "--name",
                container_name,
                "--network",
                "host",
                "--user",
                f"{os.getuid()}:{os.getgid()}",
                "-v",
                f"{runtime_dir}:{runtime_dir}",
                release_manifest.HAPROXY_IMAGE,
                "haproxy",
                "-W",
                "-db",
                "-f",
                str(cfg_path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if done.returncode != 0:
            detail = (done.stderr or done.stdout).strip() or f"docker run exited {done.returncode}"
            raise RuntimeError(f"cannot start HAProxy container: {detail}")
        return None, container_name

    log_file = (runtime_dir / "haproxy.log").open("ab")
    try:
        proc = subprocess.Popen(  # noqa: S603
            [binary, "-W", "-db", "-f", str(cfg_path)],
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    finally:
        log_file.close()
    return proc.pid, ""


def _read_saved_state() -> dict[str, Any] | None:
    """Load the persisted `endpoint.json` record when valid, or return None."""
    path = state_path()
    if not path.is_file():
        return None
    with contextlib.suppress(OSError, ValueError):
        doc = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(doc, dict) and doc.get("schema") == SCHEMA:
            return doc
    return None


def up(
    fleet_names: Sequence[str] | None = None,
    *,
    bind: str | None = None,
    port: int | None = None,
    url_overrides: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Start or replace the background multi-fleet HAProxy endpoint and return its status."""
    saved_map = names.load()
    selected = list(dict.fromkeys(fleet_names)) if fleet_names else sorted(saved_map)
    normalized_bind, probe_url, _ = normalize_bind(bind, port)
    validate_fleet_selection(selected, saved_map, url_overrides=url_overrides)
    warnings: list[str] = []
    if not balancer.is_loopback_bind(normalized_bind):
        msg = NON_LOOPBACK_WARNING.format(bind=normalized_bind)
        warnings.append(msg)
        print(msg, file=sys.stderr)

    kind, binary = detect_runtime()
    runtime_dir = Path(tempfile.mkdtemp(prefix="narwhal-ep-")).resolve()
    os.chmod(runtime_dir, 0o700)
    tunnel_pid: int | None = None
    haproxy_pid: int | None = None
    container = ""
    succeeded = False
    try:
        resolved = resolve_fleets(
            selected,
            saved_map,
            runtime_dir=runtime_dir,
            url_overrides=url_overrides,
        )
        # Tear down any previous managed endpoint only after inputs validate cleanly.
        down()
        remotes = [item for item in resolved if item.remote_host]
        if remotes:
            tunnel_pid = _start_tunnel_holder(runtime_dir, remotes)
        cfg_text = balancer.render_fleets(normalized_bind, [item.as_backend() for item in resolved])
        cfg_path = runtime_dir / "haproxy.cfg"
        replace_private(cfg_path, cfg_text)
        haproxy_pid, container = _start_haproxy(
            kind=kind,
            binary=binary,
            cfg_path=cfg_path,
            runtime_dir=runtime_dir,
            container_name=_container_name(),
        )
        alive_fn = (
            (lambda: _container_running(binary, container))
            if kind == "docker"
            else (lambda: _pid_alive(haproxy_pid))
        )
        ready = _wait_listener(probe_url, is_alive=alive_fn)
        record = {
            "schema": SCHEMA,
            "schema_version": 1,
            "bind": normalized_bind,
            "url": probe_url,
            "runtime": kind,
            "binary": binary,
            "container": container,
            "pid": haproxy_pid,
            "tunnel_pid": tunnel_pid,
            "runtime_dir": str(runtime_dir),
            "config": str(cfg_path),
            "fleets": [item.to_dict() for item in resolved],
            "warnings": warnings,
        }
        state_path().parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        replace_private(state_path(), json.dumps(record, indent=2) + "\n")
        succeeded = True
        return {
            "status": "running" if ready else "degraded",
            "ready": ready,
            "bind": normalized_bind,
            "url": probe_url,
            "runtime": kind,
            "container": container or None,
            "pid": haproxy_pid,
            "fleets": record["fleets"],
            **({"warnings": warnings} if warnings else {}),
        }
    finally:
        if not succeeded:
            if container:
                _stop_container(binary, container)
            _stop_pid(haproxy_pid)
            _stop_pid(tunnel_pid)
            shutil.rmtree(runtime_dir, ignore_errors=True)


def status() -> dict[str, Any]:
    """Inspect the running state and `/ready` health of the managed multi-fleet endpoint."""
    record = _read_saved_state()
    if record is None:
        return {
            "status": "stopped",
            "ready": False,
            "bind": None,
            "url": None,
            "runtime": None,
            "fleets": [],
        }
    kind = str(record.get("runtime") or "")
    binary = str(record.get("binary") or shutil.which("docker") or "docker")
    container = str(record.get("container") or "")
    pid = record.get("pid") if isinstance(record.get("pid"), int) else None
    tunnel_pid = record.get("tunnel_pid") if isinstance(record.get("tunnel_pid"), int) else None
    alive = _container_running(binary, container) if kind == "docker" else _pid_alive(pid)
    tunnels_ok = tunnel_pid is None or _pid_alive(tunnel_pid)
    url = str(record.get("url") or "")
    ready = False
    if alive and url:
        with contextlib.suppress(httpx.HTTPError):
            ready = httpx.get(f"{url}/ready", timeout=1.5, trust_env=False).status_code == 200
    state = "stopped" if not alive else ("running" if (ready and tunnels_ok) else "degraded")
    return {
        "status": state,
        "ready": ready,
        "bind": record.get("bind"),
        "url": url or None,
        "runtime": kind or None,
        "container": container or None,
        "pid": pid,
        "fleets": list(record.get("fleets") or []),
    }


def down() -> dict[str, Any]:
    """Stop the managed multi-fleet HAProxy container or process and clean up its sockets."""
    record = _read_saved_state()
    docker_bin = shutil.which("docker")
    if record is None:
        if docker_bin:
            _stop_container(docker_bin, _container_name())
        return {"status": "stopped", "stopped": False}
    kind = str(record.get("runtime") or "")
    binary = str(record.get("binary") or docker_bin or "docker")
    container = str(record.get("container") or _container_name())
    pid = record.get("pid") if isinstance(record.get("pid"), int) else None
    tunnel_pid = record.get("tunnel_pid") if isinstance(record.get("tunnel_pid"), int) else None
    was_running = _container_running(binary, container) if kind == "docker" else _pid_alive(pid)
    if kind == "docker":
        _stop_container(binary, container)
    else:
        _stop_pid(pid)
    _stop_pid(tunnel_pid)
    runtime_dir = record.get("runtime_dir")
    if isinstance(runtime_dir, str) and runtime_dir:
        shutil.rmtree(runtime_dir, ignore_errors=True)
    state_path().unlink(missing_ok=True)
    return {
        "status": "stopped",
        "stopped": was_running,
        "bind": record.get("bind"),
        "url": record.get("url"),
    }


def _reusable_active(selected_names: Sequence[str]) -> ActiveEndpoint | None:
    """Return the running managed endpoint when it is healthy and matches `selected_names`."""
    current = status()
    if current.get("status") != "running" or not current.get("ready") or not current.get("url"):
        return None
    configured = [
        row
        for row in (current.get("fleets") or [])
        if isinstance(row, Mapping) and row.get("fleet")
    ]
    configured_names = [str(row["fleet"]) for row in configured]
    if set(configured_names) != set(selected_names) or len(configured_names) != len(
        set(selected_names)
    ):
        return None
    by_name = {
        str(row["fleet"]): ResolvedFleet(
            name=str(row["fleet"]),
            target=str(row.get("target") or "local"),
            location=str(row.get("location") or ""),
            address=str(row.get("address") or ""),
            model=str(row.get("model") or ""),
            slots=_positive_int(row.get("slots")),
            weight=int(row.get("weight") or 1),
            client_url=str(row.get("url") or ""),
        )
        for row in configured
    }
    return ActiveEndpoint(
        url=str(current["url"]),
        bind=str(current.get("bind") or ""),
        runtime=str(current.get("runtime") or ""),
        fleets=tuple(by_name[name] for name in selected_names),
        reused=True,
    )


def _free_loopback_port() -> int:
    """Reserve and return an unused loopback TCP port number."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextlib.contextmanager
def ephemeral(
    selected_names: Sequence[str],
    *,
    saved_map: Mapping[str, SavedFleet] | None = None,
) -> Iterator[ActiveEndpoint]:
    """Reuse the active multi-fleet endpoint or run an ephemeral one cleaned up on exit."""
    deduped = list(dict.fromkeys(selected_names))
    reused = _reusable_active(deduped)
    if reused is not None:
        yield reused
        return

    fleets_map = names.load() if saved_map is None else saved_map
    validate_fleet_selection(deduped, fleets_map)
    kind, binary = detect_runtime()
    runtime_dir = Path(tempfile.mkdtemp(prefix="narwhal-ep-")).resolve()
    os.chmod(runtime_dir, 0o700)
    held_remotes: list[remote.RemoteRun] = []
    suffix = hashlib.sha256(str(runtime_dir).encode("utf-8")).hexdigest()[:8]
    container = f"narwhal-ephemeral-{os.getpid()}-{suffix}"
    haproxy_pid: int | None = None
    previous_sigterm: Any = None
    installed_sigterm = False
    cleaned = False

    def _cleanup() -> None:
        nonlocal cleaned, haproxy_pid
        if cleaned:
            return
        cleaned = True
        if kind == "docker":
            _stop_container(binary, container)
        elif haproxy_pid is not None:
            _stop_pid(haproxy_pid)
            haproxy_pid = None
        while held_remotes:
            held_remotes.pop().close()
        shutil.rmtree(runtime_dir, ignore_errors=True)

    def _handle_sigterm(signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt(f"terminated by signal {signum}")

    with contextlib.suppress(ValueError):
        previous_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, _handle_sigterm)
        installed_sigterm = True

    try:
        resolved = resolve_fleets(
            deduped,
            fleets_map,
            runtime_dir=runtime_dir,
            hold_open=held_remotes,
        )
        port = _free_loopback_port()
        bind = f"127.0.0.1:{port}"
        probe_url = f"http://{bind}"
        cfg_text = balancer.render_fleets(bind, [item.as_backend() for item in resolved])
        cfg_path = runtime_dir / "haproxy.cfg"
        replace_private(cfg_path, cfg_text)
        haproxy_pid, started_container = _start_haproxy(
            kind=kind,
            binary=binary,
            cfg_path=cfg_path,
            runtime_dir=runtime_dir,
            container_name=container,
        )
        if started_container:
            container = started_container
        alive_fn = (
            (lambda: _container_running(binary, container))
            if kind == "docker"
            else (lambda: _pid_alive(haproxy_pid))
        )
        _wait_listener(probe_url, is_alive=alive_fn)
        yield ActiveEndpoint(
            url=probe_url,
            bind=bind,
            runtime=kind,
            fleets=tuple(resolved),
            reused=False,
        )
    finally:
        _cleanup()
        if installed_sigterm:
            with contextlib.suppress(ValueError):
                signal.signal(signal.SIGTERM, previous_sigterm)


def _hold_main(spec_file: Path) -> int:
    """Supervise `RemoteRun` Unix-socket forwards in the background until terminated."""
    spec = json.loads(spec_file.read_text(encoding="utf-8"))
    ssh_cmd = tuple(str(part) for part in (spec.get("ssh") or ("ssh",)))
    ready_path = Path(spec["ready"])
    error_path = Path(spec["error"])
    stop_event = threading.Event()

    def _on_signal(*_args: Any) -> None:
        stop_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(ValueError):
            signal.signal(sig, _on_signal)

    runners: list[remote.RemoteRun] = []
    try:
        for entry in spec.get("fleets") or []:
            if stop_event.is_set():
                return 0
            runner = remote.RemoteRun(
                str(entry["host"]),
                str(entry["run"]),
                ssh=ssh_cmd,
                socket_path=Path(str(entry["socket"])),
            )
            runner.socket()
            runners.append(runner)
        replace_private(ready_path, "ok\n")
        while not stop_event.wait(1.0):
            for runner in runners:
                if stop_event.is_set():
                    break
                if runner._process is not None and runner._process.poll() is None:
                    continue
                with contextlib.suppress(OSError):
                    runner.socket()
        return 0
    except Exception as exc:
        replace_private(error_path, f"{exc}\n")
        return 1
    finally:
        for runner in runners:
            runner.close()


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "_hold":
        raise SystemExit(_hold_main(Path(sys.argv[2])))
    raise SystemExit(2)
