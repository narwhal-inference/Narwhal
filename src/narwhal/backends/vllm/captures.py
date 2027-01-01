"""KV cache layout, model dimension, and connector policy captures for vLLM."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from narwhal.files import digest, write_private

from ...deployment.attestation_contract.pod_engine import (
    engine_record,
    live_pod,
    recorded_inspection,
)
from ...deployment.launch_engine import pod as pod_steps
from ...deployment.launch_engine.check import read_checked, require_cache_binding, require_checked
from ...deployment.launch_engine.docker import docker, run_runtime_script, serving_container
from ...deployment.launch_engine.plan import container_options
from .inspections import (
    CACHE_REGISTRATION,
    CACHE_REGISTRATION_TAG,
    HANDSHAKE_POLICY,
    HANDSHAKE_POLICY_TAG,
    connector_config,
    inspection,
)
from .plan import nixl_config
from .runtime import LAUNCHER


def model_dimensions(run: Path, plan: dict) -> None:
    """Run an image container to record model contract dimensions in `model-dimensions.json`."""
    require_checked(run, plan)
    if digest(LAUNCHER) != plan["launcher_sha256"]:
        raise ValueError("launcher changed; prepare and check a fresh launch plan")
    destination = run / "model-dimensions.json"
    if destination.exists():
        raise ValueError("model dimensions exist; retain the capture and use a fresh plan")
    output = docker(
        [
            "run",
            "--rm",
            *container_options(plan),
            "--mount",
            f"type=bind,src={LAUNCHER.resolve()},dst=/narwhal-inspect.py,readonly",
            "--mount",
            f"type=bind,src={run / 'launch.json'},dst=/narwhal-launch.json,readonly",
            "--entrypoint",
            "python3",
            plan["image"],
            "/narwhal-inspect.py",
            "_model-dimensions",
            "--plan",
            "/narwhal-launch.json",
        ],
        run,
        "model-dimensions.log",
    )
    prefix = "NARWHAL_MODEL_DIMENSIONS="
    records = [
        json.loads(line[len(prefix) :]) for line in output.splitlines() if line.startswith(prefix)
    ]
    if len(records) != 1 or records[0]["plan_sha256"] != digest(run / "launch.json"):
        raise ValueError(
            "model dimension capture must match this plan; inspect model-dimensions.log"
        )
    write_private(destination, json.dumps(records[0], indent=2) + "\n")
    print("Model contract dimensions captured in model-dimensions.json.")


def inspection_log(run: Path, out: Path, name: str) -> str:
    """Return the path of inspection log `name` relative to `run`."""
    return str((out / name).relative_to(run))


def layout_record(run: Path, plan: dict, out: Path) -> Path:
    """Return the `cache-layout.json` path for `plan`."""
    if plan.get("backend") == "kubernetes":
        return out / "cache-layout.json"
    return run / "cache-layout.json"


def resolved_layout(source: Path) -> str:
    """Extract the common `kv_cache_layout` name shared across all TP ranks in `source`."""
    if not source.is_file():
        raise ValueError(f"the engine has captured no live KV cache layout in {source.name}")
    names = {rank.get("kv_cache_layout") for rank in json.loads(source.read_bytes())["ranks"]}
    if len(names) != 1 or None in names:
        raise ValueError(f"{source.name} must hold one resolved KV cache layout across TP ranks")
    return str(next(iter(names)))


def inspected(run: Path, plan: dict, out: Path, name: str, image_arguments: list[str]) -> str:
    """Run inspection `name` in the engine pod or image and return stdout."""
    log = out / f"{name}.log"
    if plan.get("backend") == "kubernetes":
        engine = live_pod(read_checked(run))
        return recorded_inspection(
            engine, name, inspection(plan, digest(run / "launch.json"), name), log
        )
    script = {"cache-registration": CACHE_REGISTRATION, "handshake-policy": HANDSHAKE_POLICY}[name]
    return run_runtime_script(
        run, plan, script, image_arguments, inspection_log(run, out, log.name)
    )


def parallel_sizes(args: list[str]) -> tuple[int, int]:
    """Extract positive `(tensor_parallel_size, data_parallel_size)` from serving `args`."""
    tp = int(args[args.index("--tensor-parallel-size") + 1])
    dp = int(args[args.index("--data-parallel-size") + 1]) if "--data-parallel-size" in args else 1
    if tp < 1 or dp < 1:
        raise ValueError("parallel sizes must be positive integers")
    return tp, dp


def verify_layout_ranks(
    ranks: list[dict],
    tp: int,
    dp: int,
    *,
    tp_only_error: str,
    multi_rank_label: str,
) -> None:
    """Verify that `ranks` covers all `dp * tp` ranks and consistent per-DP groups."""
    expected = dp * tp
    rank_ids = [value for rank in ranks if type(value := rank.get("rank")) is int]
    if (
        len(ranks) != expected
        or len(rank_ids) != expected
        or sorted(rank_ids) != list(range(expected))
    ):
        if dp == 1:
            raise ValueError(tp_only_error)
        raise ValueError(
            f"{multi_rank_label} requires all {expected} parallel ranks (dp={dp} * tp={tp}) "
            "exactly once"
        )
    if dp > 1 and any("dp_rank" in rank for rank in ranks):
        if not all(
            type(rank.get("dp_rank")) is int and 0 <= rank["dp_rank"] < dp for rank in ranks
        ):
            raise ValueError(
                f"{multi_rank_label} requires integer dp_rank in 0..{dp - 1} on every rank"
            )
        counts: dict[int, int] = {}
        for rank in ranks:
            dp_rank = rank["dp_rank"]
            counts[dp_rank] = counts.get(dp_rank, 0) + 1
        if len(counts) != dp or any(count != tp for count in counts.values()):
            raise ValueError(
                f"{multi_rank_label} requires {tp} ranks for each dp_rank in 0..{dp - 1}"
            )


def registration_layout(run: Path, plan: dict, out: Path) -> None:
    """Inspect and record whether the connector registers cross-layer KV blocks."""
    require_checked(run, plan)
    destination = out / "cache-registration.json"
    if destination.exists():
        raise ValueError(
            "cache registration capture exists; retain it and use a fresh inspection plan"
        )
    source = layout_record(run, plan, out)
    name = resolved_layout(source)
    data = source.read_bytes()
    record = json.loads(data)
    for field, expected in (
        ("image", plan["image"]),
        ("model_config_sha256", plan["model_config_sha256"]),
        ("launch_config_sha256", plan["launch_sha256"]),
    ):
        if record[field] != expected:
            raise ValueError("cache layout record differs from this image, model or launch input")
    tp, dp = parallel_sizes(plan["args"])
    verify_layout_ranks(
        record["ranks"],
        tp,
        dp,
        tp_only_error="cache layout record requires every TP rank exactly once",
        multi_rank_label="cache layout record",
    )
    output = inspected(run, plan, out, "cache-registration", [name])
    records = [
        result
        for result in tagged_records(output, CACHE_REGISTRATION_TAG)
        if result.get("kv_cache_layout") == name
    ]
    if len(records) != 1 or type(records[0].get("cross_layers_blocks")) is not bool:
        raise ValueError(
            f"cache registration inspection requires one boolean result for {name}; inspect its log"
        )
    result = records[0]
    result.update(
        image=plan["image"],
        plan_sha256=digest(run / "launch.json"),
        input_path=str(source.resolve()),
        input_sha256=hashlib.sha256(data).hexdigest(),
        input_kind="runtime_cache_layout",
        launcher_sha256=digest(LAUNCHER),
    )
    write_private(destination, json.dumps(result, indent=2) + "\n")


def handshake_policy(run: Path, plan: dict, out: Path) -> None:
    """Inspect and record that the NIXL connector enforces handshake compatibility."""
    require_checked(run, plan)
    destination = out / "handshake-policy.json"
    if destination.exists():
        raise ValueError(
            "handshake policy capture exists; retain it and use a fresh inspection plan"
        )
    connector = connector_config(plan)
    nixl = nixl_config(connector)
    if nixl is None:
        raise ValueError("serving plan requires a NixlConnector transfer configuration")
    output = inspected(run, plan, out, "handshake-policy", [json.dumps(nixl)])
    records = tagged_records(output, HANDSHAKE_POLICY_TAG)
    if len(records) != 1 or records[0].get("enforce_handshake_compat") is not True:
        raise ValueError("handshake policy inspection requires boolean true; inspect its log")
    result = records[0]
    result.update(
        image=plan["image"],
        plan_sha256=digest(run / "launch.json"),
        connector_config=connector,
        launcher_sha256=digest(LAUNCHER),
    )
    write_private(destination, json.dumps(result, indent=2) + "\n")


def tagged_records(output: str, prefix: str) -> list[dict]:
    """Parse JSON objects from lines in `output` that start with `prefix`."""
    return [
        json.loads(line[len(prefix) :]) for line in output.splitlines() if line.startswith(prefix)
    ]


def measure_cache(run: Path, plan: dict) -> None:
    """Run a temporary sizing container to record `cache-layout.json`, then remove it."""
    require_checked(run, plan)
    if digest(LAUNCHER) != plan["launcher_sha256"]:
        raise ValueError("launcher changed; prepare and check a fresh launch plan")
    if any(
        (run / name).exists() for name in ("container.id", "cache-probe.id", "cache-layout.json")
    ):
        raise ValueError("launch directory has a container or sizing record; use a fresh plan")
    cid = docker(
        [
            "create",
            "--name",
            plan["name"] + "-cache-probe",
            *container_options(plan),
            "--mount",
            f"type=bind,src={LAUNCHER.resolve()},dst=/narwhal-probe.py,readonly",
            "--mount",
            f"type=bind,src={run},dst=/narwhal-probe",
            "--entrypoint",
            "python3",
            plan["image"],
            "/narwhal-probe.py",
            "_cache-probe",
            "--plan",
            "/narwhal-probe/launch.json",
        ],
        run,
        "cache-probe.log",
    )
    if not re.fullmatch(r"[0-9a-f]{64}", cid):
        raise ValueError("Docker returned an invalid probe ID; inspect cache-probe.log")
    write_private(run / "cache-probe.id", cid + "\n")
    docker(["start", "--attach", cid], run, "cache-probe.log")
    state = json.loads(
        docker(["inspect", "--format", "{{json .State}}", cid], run, "cache-probe.log")
    )
    if state["Running"] or state["ExitCode"] != 0:
        raise ValueError("cache probe failed; inspect cache-probe.log and the recorded container")
    value = json.loads((run / "cache-layout.pending.json").read_text())
    if value["plan_sha256"] != digest(run / "launch.json"):
        raise ValueError("cache probe output differs from the launch plan")
    docker(["rm", cid], run, "cache-probe.log")
    write_private(run / "cache-layout.json", json.dumps(value, indent=2) + "\n")
    print("Runtime cache pages captured in cache-layout.json; sizing container removed.")


def capture_cache(run: Path, plan: dict) -> None:
    """Copy and validate `cache-layout.json` from the running engine container."""
    require_checked(run, plan)
    destination = run / "cache-layout.json"
    pending = run / "cache-layout.pending.json"
    if destination.exists() or pending.exists():
        raise ValueError("cache layout capture exists; retain it and use a fresh plan")
    cid = serving_container(run, "cache-capture.log")
    docker(["cp", f"{cid}:/tmp/narwhal-cache-layout.json", str(pending)], run, "cache-capture.log")
    pending.chmod(0o600)
    require_live_layout(json.loads(pending.read_text()), run, plan)
    write_private(destination, pending.read_text())
    pending.unlink()
    print("Live serving cache pages captured in cache-layout.json; container remains running.")


def require_live_layout(record: dict, run: Path, plan: dict) -> None:
    """Verify that `record` matches `plan` and includes every parallel rank once."""
    require_cache_binding(record, run, plan)
    tp, dp = parallel_sizes(plan["args"])
    verify_layout_ranks(
        record["ranks"],
        tp,
        dp,
        tp_only_error="live cache capture requires every TP rank exactly once",
        multi_rank_label="live cache capture",
    )


def cache_layout_capture(run: Path, plan: dict, out: Path) -> Path:
    """Copy and validate `cache-layout.json` from a live Kubernetes pod."""
    require_checked(run, plan)
    source = engine_record(live_pod(read_checked(run)), pod_steps.CACHE_LAYOUT)
    text = source.read_text()
    require_live_layout(json.loads(text), run, plan)
    destination = out / "cache-layout.json"
    write_private(destination, text)
    return destination
