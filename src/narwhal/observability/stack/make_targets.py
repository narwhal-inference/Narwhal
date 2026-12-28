"""Prometheus discovery targets for the routers, sidecars, witness and GPUs of a deployment."""

from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

DESCRIPTION = "Write the Prometheus discovery target files of one router or router pair."

DEFAULT_TARGETS_DIR = Path("runs") / "observability" / "mounts" / "prometheus" / "targets"
ENGINE_TARGETS_PATH = "/narwhal/targets"
ROUTER_URL_ENV = "NARWHAL_ROUTER_URL"
TARGETS_URL_ENV = "NARWHAL_TARGETS_URL"
FLEET_ENV = "NARWHAL_FLEET_NAME"
ALERTMANAGER_ENV = "NARWHAL_ALERTMANAGER_URL"
SIDECAR_URLS_ENV = "NARWHAL_SIDECAR_URLS"
WITNESS_URL_ENV = "NARWHAL_WITNESS_URL"
ENGINE_GPUS_ENV = "NARWHAL_ENGINE_GPUS"
DEFAULT_FLEET = "default"
FLEET_NAME = re.compile(r"[a-z0-9][a-z0-9_.-]{0,62}")
GPU_UUID = re.compile(r"GPU-[0-9a-f-]{8,}")


@dataclass(frozen=True)
class EngineGpu:
    """GPU of one engine, with the DCGM exporter that reports it."""

    iid: str
    uuid: str
    exporter: str


@dataclass(frozen=True)
class TargetContract:
    """Origins that Prometheus scrapes for one fleet, with its Alertmanager."""

    routers: tuple[str, ...]
    targets: str
    sidecars: tuple[str, ...] = ()
    fleet: str = DEFAULT_FLEET
    alertmanager: tuple[str, str, str] | None = None
    witness: str | None = None
    gpus: tuple[EngineGpu, ...] = ()

    @property
    def engine_targets_url(self) -> str:
        """URL that serves the engine targets of the fleet."""
        return f"http://{self.targets}{ENGINE_TARGETS_PATH}"


def metrics_authority(url: str) -> str:
    """Host and port of a metrics URL that is a bare HTTP origin."""
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"invalid metrics URL {url!r}: {exc}") from exc
    if parsed.scheme != "http":
        raise ValueError(f"metrics URL {url!r} requires http")
    if parsed.hostname is None or port is None:
        raise ValueError(f"metrics URL {url!r} requires an explicit host and port")
    if not 1 <= port <= 65535:
        raise ValueError(f"metrics URL {url!r} requires a port from 1 to 65535")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"metrics URL {url!r} contains credentials")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValueError(f"metrics URL {url!r} must identify an HTTP origin")
    return parsed.netloc


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o755)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as output:
            json.dump(value, output, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def router_urls(values: Sequence[str]) -> list[str]:
    """URLs split from repeated option values with commas between the URLs."""
    return [url.strip() for value in values for url in value.split(",") if url.strip()]


def alertmanager_origin(url: str) -> tuple[str, str, str]:
    """Scheme, authority and path of an Alertmanager URL."""
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"invalid {ALERTMANAGER_ENV} {url!r}: {exc}") from exc
    if parsed.scheme not in ("http", "https") or parsed.hostname is None or not port:
        raise ValueError(f"{ALERTMANAGER_ENV} {url!r} needs http(s)://HOST:PORT")
    if parsed.username is not None or parsed.password is not None or parsed.query:
        raise ValueError(f"{ALERTMANAGER_ENV} {url!r} must hold no credentials or query")
    return parsed.scheme, parsed.netloc, parsed.path.rstrip("/") or "/"


def engine_gpus(values: Sequence[str]) -> tuple[EngineGpu, ...]:
    """Engine GPUs parsed from IID=UUID@ORIGIN values, with commas between the entries."""
    found = []
    for entry in router_urls(values):
        iid, _, rest = entry.partition("=")
        uuid, _, origin = rest.partition("@")
        if not iid or not GPU_UUID.fullmatch(uuid) or not origin:
            raise ValueError(
                f"engine GPU {entry!r} needs IID=UUID@ORIGIN, with the UUID in lowercase as "
                "nvidia-smi reports it, such as "
                "n1=GPU-8f1c2d3e-0000-0000-0000-000000000000@http://192.0.2.10:9400"
            )
        found.append(EngineGpu(iid, uuid, metrics_authority(origin)))
    uuids = [gpu.uuid for gpu in found]
    if repeated := sorted({uuid for uuid in uuids if uuids.count(uuid) > 1}):
        raise ValueError(f"engine GPUs {', '.join(repeated)} appear more than once")
    return tuple(found)


def load_contract(
    urls: Sequence[str],
    targets_url: str | None = None,
    *,
    sidecars: Sequence[str] = (),
    fleet: str | None = None,
    alertmanager: str | None = None,
    witness: str | None = None,
    gpus: Sequence[str] = (),
) -> TargetContract:
    """Target contract validated from the URLs of a deployment."""
    routers = tuple(metrics_authority(url) for url in router_urls(urls))
    if not routers:
        raise ValueError(f"--router-url or {ROUTER_URL_ENV} requires at least one router origin")
    if len(set(routers)) != len(routers):
        raise ValueError(f"router origins {', '.join(routers)} repeat a router")
    if targets_url:
        targets = metrics_authority(targets_url)
        if targets in routers:
            raise ValueError(
                f"--targets-url or {TARGETS_URL_ENV} names router {targets}; give the load "
                "balancer origin that reaches the primary, or leave it unset for a single "
                "router"
            )
    elif len(routers) == 1:
        targets = routers[0]
    else:
        raise ValueError(
            f"a router pair requires --targets-url or {TARGETS_URL_ENV}: "
            "the load balancer origin that reaches the primary"
        )
    fleet = fleet or DEFAULT_FLEET
    if not FLEET_NAME.fullmatch(fleet):
        raise ValueError(
            f"{FLEET_ENV} {fleet!r} must be lowercase letters, digits, '.', '_' or '-', "
            "starting with a letter or digit, at most 63 characters"
        )
    sidecar_origins = tuple(metrics_authority(url) for url in router_urls(sidecars))
    if len(set(sidecar_origins)) != len(sidecar_origins):
        raise ValueError(f"sidecar origins {', '.join(sidecar_origins)} repeat a sidecar")
    return TargetContract(
        routers,
        targets,
        sidecar_origins,
        fleet,
        alertmanager_origin(alertmanager) if alertmanager else None,
        metrics_authority(witness) if witness else None,
        engine_gpus(gpus),
    )


def write_contract(
    contract: TargetContract,
    targets_dir: Path = DEFAULT_TARGETS_DIR,
) -> None:
    """Write the router, sidecar, witness and engine GPU target files of a contract."""
    _write_json(targets_dir / "router.json", [{"targets": list(contract.routers)}])
    _write_json(
        targets_dir / "sidecars.json",
        [{"targets": list(contract.sidecars)}] if contract.sidecars else [],
    )
    _write_json(
        targets_dir / "witness.json",
        [{"targets": [contract.witness]}] if contract.witness else [],
    )
    _write_json(
        targets_dir / "gpus.json",
        [
            {"targets": [gpu.exporter], "labels": {"iid": gpu.iid, "engine_gpu": gpu.uuid}}
            for gpu in contract.gpus
        ],
    )


def write_targets(
    urls: Sequence[str],
    targets_url: str | None = None,
    targets_dir: Path = DEFAULT_TARGETS_DIR,
    *,
    sidecars: Sequence[str] = (),
    witness: str | None = None,
    gpus: Sequence[str] = (),
) -> TargetContract:
    """Validate the target URLs and write their discovery files."""
    contract = load_contract(
        urls,
        targets_url,
        sidecars=sidecars,
        witness=witness,
        gpus=gpus,
    )
    write_contract(contract, targets_dir)
    return contract


def build_parser() -> argparse.ArgumentParser:
    """Argument parser of the command that writes the discovery target files."""
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    parser.add_argument(
        "--router-url",
        action="append",
        help="router HTTP origin that Prometheus scrapes. Repeat the option for each router of a "
        f"pair (default: {ROUTER_URL_ENV}, with commas between the origins of a pair)",
    )
    parser.add_argument(
        "--targets-url",
        default=os.environ.get(TARGETS_URL_ENV) or None,
        help="origin that Prometheus reads the engine targets from. A router pair requires the "
        "origin of the load balancer that reaches the primary (default: "
        f"{TARGETS_URL_ENV}, else the router)",
    )
    parser.add_argument(
        "--sidecar-url",
        action="append",
        help="attestation sidecar origin that Prometheus scrapes. Repeat the option for each "
        f"engine (default: {SIDECAR_URLS_ENV}, with commas between the origins)",
    )
    parser.add_argument(
        "--witness-url",
        default=os.environ.get(WITNESS_URL_ENV) or None,
        help="narwhal-witness origin that Prometheus scrapes for the lease of a router pair "
        f"(default: {WITNESS_URL_ENV})",
    )
    parser.add_argument(
        "--engine-gpu",
        action="append",
        help="engine GPU scraped from its host DCGM exporter, formatted as IID=UUID@ORIGIN. "
        "Repeat the option for each engine GPU (default: "
        f"{ENGINE_GPUS_ENV}, with commas between the entries)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_TARGETS_DIR,
        help="directory to write the target files to (default: %(default)s)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command that writes the discovery target files."""
    parser = build_parser()
    args = parser.parse_args(argv)
    routers = args.router_url or [os.environ.get(ROUTER_URL_ENV, "")]
    if not router_urls(routers):
        parser.error(f"--router-url or {ROUTER_URL_ENV} is required")
    try:
        contract = write_targets(
            routers,
            args.targets_url,
            args.output_dir,
            sidecars=args.sidecar_url or [os.environ.get(SIDECAR_URLS_ENV, "")],
            witness=args.witness_url,
            gpus=args.engine_gpu or [os.environ.get(ENGINE_GPUS_ENV, "")],
        )
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(f"wrote routers {', '.join(contract.routers)} to {args.output_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
