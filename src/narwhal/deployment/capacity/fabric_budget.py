"""Fabric bitrate budgets for KV handoff workloads and edge evidence comparisons."""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from narwhal import files

TRANSFER_SCHEMA = "narwhal.kv-transfer-measurement"
EVIDENCE_SCHEMA = "narwhal.fabric-edge-evidence"
COMPARISON_SCHEMA = "narwhal.fabric-edge-comparison"
EVIDENCE_VERSION = 2
TRANSPORTS = ("ucx_tcp", "ucx_rdma")
RDMA_AVERAGE = "BW average[Gb/sec]"
WORKLOAD = (
    ("prompt_tokens", "NARWHAL_FABRIC_PROMPT_TOKENS", int),
    ("handoffs_per_s", "NARWHAL_FABRIC_HANDOFFS_PER_S", float),
    ("burst", "NARWHAL_FABRIC_BURST", int),
    ("transfer_budget_s", "NARWHAL_FABRIC_TRANSFER_BUDGET_S", float),
    ("headroom", "NARWHAL_FABRIC_HEADROOM", float),
)
TEST_PORT = "NARWHAL_FABRIC_TEST_PORT"


def positive(value: float, name: str) -> float:
    """Validate that value is positive and finite, and return it."""
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be positive and finite")
    return value


def integer(document: dict, key: str) -> int:
    """Read and return a positive integer field from document."""
    value = document.get(key)
    if type(value) is not int or value < 1:
        raise ValueError(f"{key} must be a positive integer")
    return value


@dataclass(frozen=True)
class Workload:
    """Declared KV handoff workload parameters used to size a fabric budget."""

    prompt_tokens: int
    handoffs_per_s: float
    burst: int
    transfer_budget_s: float
    headroom: float

    def __post_init__(self) -> None:
        integer({"prompt_tokens": self.prompt_tokens}, "prompt_tokens")
        integer({"burst": self.burst}, "burst")
        positive(self.handoffs_per_s, "handoffs_per_s")
        positive(self.transfer_budget_s, "transfer_budget_s")
        if positive(self.headroom, "headroom") < 1:
            raise ValueError("headroom must be at least 1")

    def fields(self) -> dict[str, Any]:
        """Return the workload parameters as a dictionary."""
        return asdict(self)


def workload_budget(payload: int, workload: Workload, *, multi_rank_scope: bool = False) -> dict:
    """Compute the required bitrate in Gbit/s for one directed host edge."""
    integer({"payload": payload}, "payload")
    rate = max(workload.handoffs_per_s, workload.burst / workload.transfer_budget_s)
    required = 8 * payload * rate * workload.headroom / 1e9
    positive(required, "required_gbps")
    scope = (
        "one directed host edge; all parallel ranks; declared workload"
        if multi_rank_scope
        else "one directed host edge; all TP ranks; declared workload"
    )
    return {
        "payload_bytes_per_handoff": payload,
        "peak_handoffs_per_s": workload.handoffs_per_s,
        "burst_handoffs": workload.burst,
        "transfer_budget_s": workload.transfer_budget_s,
        "headroom": workload.headroom,
        "required_gbps": required,
        "scope": scope,
    }


def _rank_payload(rank: dict, rank_tokens: int) -> int:
    layers = rank["layers"]
    if not layers or len({layer["layer"] for layer in layers}) != len(layers):
        raise ValueError("runtime cache sizing requires distinct layers on every rank")
    payload = 0
    for layer in layers:
        page = integer(layer, "page_bytes")
        block = integer(layer, "block_tokens")
        extra = layer["extra_blocks"]
        if type(extra) is not int or extra < 0:
            raise ValueError("runtime cache extra_blocks must be a nonnegative integer")
        payload += (((rank_tokens + block - 1) // block) + extra) * page
    return payload


def runtime_payload(
    layout: dict,
    tp: int,
    prompt_tokens: int,
    *,
    data_parallel_size: int = 1,
    dcp_size: int = 1,
) -> int:
    """Compute the upper-bound KV handoff payload in bytes across one request's attention ranks."""
    integer({"prompt_tokens": prompt_tokens}, "prompt_tokens")
    integer({"tp": tp}, "tp")
    integer({"data_parallel_size": data_parallel_size}, "data_parallel_size")
    integer({"dcp_size": dcp_size}, "dcp_size")
    if dcp_size > tp or tp % dcp_size != 0:
        raise ValueError("runtime cache sizing requires dcp_size to divide tp")
    if layout["schema_version"] != 1 or layout["sizing"] != "runtime_padded_page_upper_bound":
        raise ValueError("unsupported runtime cache sizing record")
    ranks = layout["ranks"]
    expected = data_parallel_size * tp
    if len(ranks) != expected or sorted(rank["rank"] for rank in ranks) != list(range(expected)):
        if data_parallel_size == 1:
            raise ValueError("runtime cache sizing requires every TP rank exactly once")
        raise ValueError(
            f"runtime cache sizing requires every parallel rank "
            f"(dp={data_parallel_size} * tp={tp} = {expected}) exactly once"
        )
    ordered = sorted(ranks, key=lambda rank: rank["rank"])
    rank_tokens = (prompt_tokens + dcp_size - 1) // dcp_size
    if data_parallel_size == 1:
        return sum(_rank_payload(rank, rank_tokens) for rank in ordered)
    by_dp: dict[int, list[dict]] = {}
    if any("dp_rank" in rank for rank in ordered):
        if not all(
            type(rank.get("dp_rank")) is int and 0 <= rank["dp_rank"] < data_parallel_size
            for rank in ordered
        ):
            raise ValueError(
                f"runtime cache sizing requires integer dp_rank in 0..{data_parallel_size - 1} "
                "on every rank when dp_rank is present"
            )
        for rank in ordered:
            by_dp.setdefault(rank["dp_rank"], []).append(rank)
        if len(by_dp) != data_parallel_size or any(len(group) != tp for group in by_dp.values()):
            raise ValueError(
                f"runtime cache sizing requires {tp} ranks for each of {data_parallel_size} "
                "data-parallel replicas"
            )
    else:
        for dp_rank in range(data_parallel_size):
            by_dp[dp_rank] = ordered[dp_rank * tp : (dp_rank + 1) * tp]
    return max(sum(_rank_payload(rank, rank_tokens) for rank in group) for group in by_dp.values())


def runtime_layout_name(layout: dict) -> str | None:
    """Return the shared kv_cache_layout name across TP ranks, or None when unset."""
    names = {rank.get("kv_cache_layout") for rank in layout["ranks"]}
    if names == {None}:
        return None
    if len(names) != 1 or None in names:
        raise ValueError(
            "TP ranks resolved different KV cache layouts; each layout needs its own cache group"
        )
    name = names.pop()
    if not isinstance(name, str) or not name:
        raise ValueError("the runtime cache layout names no KV cache layout")
    return name


def transfer_record(data: bytes, prompt_tokens: int) -> tuple[int, dict]:
    """Validate a KV transfer measurement record and return its payload bytes and metadata."""
    record = json.loads(data)
    if record.get("schema") != TRANSFER_SCHEMA or record.get("schema_version") != 1:
        raise ValueError("unsupported KV transfer measurement record")
    if record.get("prompt_tokens") != prompt_tokens:
        raise ValueError("the transfer record measured another prompt length")
    snapshots = record.get("metrics_sha256")
    if (
        not isinstance(snapshots, dict)
        or set(snapshots) != {"before.prom", "after.prom"}
        or not all(
            isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
            for value in snapshots.values()
        )
    ):
        raise ValueError("the transfer record needs the SHA-256 of both metric snapshots")
    if not isinstance(record.get("series"), str) or not record["series"]:
        raise ValueError("the transfer record names no measured series")
    return integer(record, "payload_bytes_per_handoff"), {
        "layout": "measured_transfer",
        "measured_series": record["series"],
        "measured_handoffs": integer(record, "handoffs"),
        "transfer_record_sha256": hashlib.sha256(data).hexdigest(),
        "transfer_metrics_sha256": [snapshots["before.prom"], snapshots["after.prom"]],
    }


def budget(
    model_data: bytes,
    launch_data: bytes,
    workload: Workload,
    *,
    runtime_layout: bytes | None = None,
    transfer: bytes | None = None,
) -> dict:
    """Compute a cache group's fabric budget from a runtime cache layout or transfer record."""
    if (runtime_layout is None) == (transfer is None):
        raise ValueError("size the budget from one runtime layout or one transfer record")
    launch = json.loads(launch_data)
    tp = integer(launch, "tensor_parallel_size")
    dp = integer(launch, "data_parallel_size") if "data_parallel_size" in launch else 1
    dcp = integer(launch, "dcp_size") if "dcp_size" in launch else 1
    if dcp > tp or tp % dcp != 0:
        raise ValueError(f"dcp_size ({dcp}) must divide tensor_parallel_size ({tp})")
    raw_ep = launch.get("expert_parallel", False)
    raw_dwdp = launch.get("dwdp", False)
    if type(raw_ep) is not bool:
        raise ValueError("expert_parallel must be true or false")
    if type(raw_dwdp) is not bool:
        raise ValueError("dwdp must be true or false")
    if raw_dwdp and not raw_ep:
        raise ValueError("dwdp requires expert_parallel to be true")
    ep = raw_ep
    dwdp = raw_dwdp
    multi_rank = dp > 1 or ep or dwdp or dcp > 1
    hashes = {
        "model_config_sha256": hashlib.sha256(model_data).hexdigest(),
        "launch_config_sha256": hashlib.sha256(launch_data).hexdigest(),
    }
    if runtime_layout is not None:
        runtime = json.loads(runtime_layout)
        if any(runtime[key] != value for key, value in hashes.items()):
            raise ValueError("runtime cache sizing differs from the model or launch record")
        payload = runtime_payload(
            runtime,
            tp,
            workload.prompt_tokens,
            data_parallel_size=dp,
            dcp_size=dcp,
        )
        result = workload_budget(payload, workload, multi_rank_scope=multi_rank)
        result.update(
            layout=runtime["sizing"],
            prompt_tokens=workload.prompt_tokens,
            runtime_layout_sha256=hashlib.sha256(runtime_layout).hexdigest(),
            image=runtime["image"],
            plan_sha256=runtime["plan_sha256"],
        )
        if (name := runtime_layout_name(runtime)) is not None:
            result["kv_cache_layout"] = name
    else:
        assert transfer is not None
        payload, evidence = transfer_record(transfer, workload.prompt_tokens)
        result = workload_budget(payload, workload, multi_rank_scope=multi_rank)
        result.update(prompt_tokens=workload.prompt_tokens, **evidence)
    result.update(tensor_parallel_size=tp, **hashes)
    if dp != 1:
        result["data_parallel_size"] = dp
    if ep:
        result["expert_parallel"] = True
    if dwdp:
        result["dwdp"] = True
    if dcp != 1:
        result["dcp_size"] = dcp
    return result


def received_gbps(sample: dict) -> float:
    """Extract the received TCP bitrate in Gbit/s from an iperf3 JSON report."""
    if sample.get("error"):
        raise ValueError(f"iperf3 reported an error: {sample['error']}")
    protocol = sample["start"]["test_start"]["protocol"]
    if protocol != "TCP":
        raise ValueError(f"the iperf3 sample ran over {protocol}, not TCP")
    received = sample["end"]["sum_received"]
    positive(float(received["seconds"]), "sample duration")
    return positive(float(received["bits_per_second"]), "received bitrate") / 1e9


def rdma_gbps(report: str, message_bytes: int) -> float:
    """Extract the average RDMA bitrate in Gbit/s from an ib_write_bw report."""
    lines = [line.strip() for line in report.splitlines()]
    headers = [index for index, line in enumerate(lines) if RDMA_AVERAGE in line]
    if len(headers) != 1:
        raise ValueError(f"the perftest report has no single {RDMA_AVERAGE} column")
    columns = re.split(r"\s{2,}", lines[headers[0]])
    rows = [line.split() for line in lines[headers[0] + 1 :] if line and line[0].isdigit()]
    if len(rows) != 1 or len(rows[0]) != len(columns):
        raise ValueError("the perftest report needs one result row under its header")
    values = dict(zip(columns, rows[0], strict=True))
    if values.get("#bytes") != str(message_bytes):
        raise ValueError(f"the perftest report measured another message size than {message_bytes}")
    return positive(float(values[RDMA_AVERAGE]), "measured_gbps")


def sample_gbps(transport: str, data: bytes, message_bytes: int | None = None) -> float:
    """Parse the measured bitrate in Gbit/s from a TCP or RDMA sample report."""
    if transport == "ucx_tcp":
        return received_gbps(json.loads(data))
    if transport == "ucx_rdma" and message_bytes is not None:
        return rdma_gbps(data.decode(), message_bytes)
    raise ValueError(f"no sample rate for transport {transport}")


LINK_FIELDS = {
    "source_host",
    "destination_host",
    "source_address",
    "destination_address",
    "source_interface",
    "destination_interface",
    "source_route",
    "destination_route",
    "transport",
    "tool_version",
    "test_parameters",
}


def link_fingerprint(link: dict) -> str:
    """Validate a link record and return its canonical SHA-256 hex digest."""
    if set(link) != LINK_FIELDS:
        raise ValueError("link record requires host, address, interface, route and test fields")
    for name in LINK_FIELDS - {"test_parameters"}:
        if not isinstance(link[name], str) or not link[name].strip():
            raise ValueError(f"link record requires {name}")
    if link["source_host"] == link["destination_host"]:
        raise ValueError("link record requires two distinct hosts")
    if link["transport"] not in TRANSPORTS:
        raise ValueError("link record requires ucx_tcp or ucx_rdma")
    parameters = link["test_parameters"]
    if not isinstance(parameters, dict) or not parameters:
        raise ValueError("link record requires test parameters")
    if any(
        not isinstance(key, str) or not key or value is None for key, value in parameters.items()
    ):
        raise ValueError("link test parameters require named values")
    return hashlib.sha256(
        json.dumps(link, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _required(budget_data: bytes) -> float:
    return positive(float(json.loads(budget_data)["required_gbps"]), "required_gbps")


def record_edge(
    link_path: Path, budget_path: Path, sample_path: Path, role: str, out: Path
) -> dict:
    """Compare a fresh bitrate sample against a role's budget and write edge evidence."""
    link = json.loads(link_path.read_text())
    fingerprint = link_fingerprint(link)
    sample_data = sample_path.read_bytes()
    message_bytes = link["test_parameters"].get("message_bytes")
    measured = sample_gbps(link["transport"], sample_data, message_bytes)
    budget_data = budget_path.read_bytes()
    required = _required(budget_data)
    evidence = {
        "schema": EVIDENCE_SCHEMA,
        "schema_version": EVIDENCE_VERSION,
        "source_role": role,
        "link_sha256": fingerprint,
        "sample_sha256": hashlib.sha256(sample_data).hexdigest(),
        "budget_sha256": hashlib.sha256(budget_data).hexdigest(),
        "measured_gbps": measured,
        "required_gbps": required,
        "passed": measured >= required,
    }
    write_json(out, evidence)
    return evidence


def retained_evidence(evidence: dict, fingerprint: str, sample_data: bytes) -> bool:
    """Return True when retained edge evidence matches the link fingerprint and sample bytes."""
    return (
        evidence.get("schema") == EVIDENCE_SCHEMA
        and evidence.get("schema_version") == EVIDENCE_VERSION
        and evidence.get("link_sha256") == fingerprint
        and evidence.get("sample_sha256") == hashlib.sha256(sample_data).hexdigest()
    )


def reuse_edge(
    link_path: Path,
    evidence_path: Path,
    sample_path: Path,
    budget_path: Path,
    role: str,
    out: Path,
) -> dict:
    """Compare a retained sample's bitrate against a role's current budget and write it."""
    fingerprint = link_fingerprint(json.loads(link_path.read_text()))
    evidence_data = evidence_path.read_bytes()
    evidence = json.loads(evidence_data)
    if not retained_evidence(evidence, fingerprint, sample_path.read_bytes()):
        raise ValueError("the link record or the retained sample differs from the evidence")
    measured = positive(float(evidence["measured_gbps"]), "measured_gbps")
    budget_data = budget_path.read_bytes()
    required = _required(budget_data)
    comparison = {
        "schema": COMPARISON_SCHEMA,
        "schema_version": EVIDENCE_VERSION,
        "source_role": role,
        "link_sha256": fingerprint,
        "sample_sha256": evidence["sample_sha256"],
        "source_evidence_sha256": hashlib.sha256(evidence_data).hexdigest(),
        "budget_sha256": hashlib.sha256(budget_data).hexdigest(),
        "measured_gbps": measured,
        "required_gbps": required,
        "passed": measured >= required,
    }
    write_json(out, comparison)
    return comparison


def write_json(path: Path, value: dict) -> None:
    """Write a dictionary to a private indented JSON file."""
    files.write_private(path, json.dumps(value, indent=2) + "\n")
