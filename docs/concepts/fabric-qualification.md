---
description: Qualify transfer fabric bandwidth between engine hosts using cache-equivalence groups, KV budgets, and directed edge samples.
type: concept
---

# Fabric qualification

Consider two engine hosts, `h1` and `h2`. Traffic from a prefill engine on `h1` to a decode engine on `h2` traverses the fabric in one direction, while `h2` to `h1` traverses the other. Deployments measure and qualify each direction separately as its own directed edge. See [Qualifying the transfer fabric](../deploy/fabric.md) for commands and verdicts, and [Profiling, calibration and fabric](../reference/configuration/measurement.md) for workload fields.

Whenever prefill and decode run on different hosts, the prompt's KV cache crosses the fabric between them. A slow fabric delays the first token of every cross-host request (see [KV handoff](kv-handoff.md)). Fabric qualification checks whether measured bitrate on each ordered host pair meets the workload's required bitrate.

Four stages run in order:

1. `cache-capture` or `transfer-measure` determines one handoff's payload size per engine.
2. `cache-groups` groups engines sharing static inputs and cache geometry.
3. `fabric-budget` computes each group's required bitrate.
4. `fabric-edge` measures each directed edge and compares measured rate against required budgets.

## Example verdict for one edge

Each direction's verdict depends on three values: handoff payload size, required workload bitrate, and measured sample bitrate. With a 1 GB handoff from engines on `h1` and default `narwhal deploy init` settings (`handoffsPerS: 1`, `burst: 1`, `transferBudgetS: 1`, `headroom: 1.25`):

```text
rate          = max(1, 1 / 1) = 1 handoff per second
required_gbps = 8 * 1e9 * 1 * 1.25 / 1e9 = 10 Gbit/s
```

Edge `h1-to-h2` passes if its sample measures at least 10 Gbit/s. A 9 Gbit/s sample fails `fabric-edge` on that edge regardless of `h2-to-h1`. Edge `h2-to-h1` has its own sample and compares against `h2`'s budget, which differs if `h2`'s engines belong to a different cache-equivalence group.

The sections below cover each piece: [Handoff size](#handoff-size), [KV budget](#kv-budget), [Directed edges and samples](#directed-edges-and-samples), and [Verdict](#verdict).

## Handoff size

Budgeting starts from one handoff's payload in bytes. Backends supply this payload in one of two ways (backends supporting neither, such as `llamacpp`, fail fabric qualification). See [Engine backends](../reference/backends.md).

- **Cache layout**: `cache-capture` records each running engine's KV layout: per tensor-parallel rank and layer, the page size in bytes, tokens per block, and extra blocks. Payload is an upper bound counting every padded page across all ranks.
- **Transfer record**: `transfer-measure` sends `spec.fabric.workload.promptTokens`-token handoffs to an idle peer and reads one handoff's payload from engine metrics. The peer must share image, model configuration, accelerator, tensor-parallel size, GPU visibility, runtime, and transport. Without such a peer, the stage fails.

From a cache layout, payload sums over every rank and layer:

```text
payload = sum((ceil(prompt_tokens / block_tokens) + extra_blocks) * page_bytes)
```

## Cache-equivalence groups

Engines join the same cache-equivalence group when they share identical static inputs and cache geometry. Static inputs cover image ID, model config digest, accelerator, tensor-parallel size, GPU visibility, runtime settings, and transfer transport. Geometry covers either the captured layout across all ranks, or the transfer record's series, prompt length, and payload.

Because grouped engines produce identical handoff sizes, they share one budget. `cache-groups` writes groups to `cache-groups.json`, naming the first engine in each group as its representative. See [Attestation and fabric evidence](../reference/files/evidence.md).

## KV budget

`fabric-budget` computes one required bitrate per group from payload and `spec.fabric.workload`:

```text
rate          = max(handoffsPerS, burst / transferBudgetS)
required_gbps = 8 * payload * rate * headroom / 1e9
```

`handoffsPerS` sets peak remote handoff rate per directed edge per source group. `burst / transferBudgetS` sets the rate needed to clear a burst within the transfer budget. The larger value sets the baseline, multiplied by `headroom`.

Each budget covers one directed host edge across every tensor-parallel rank of the source engine, and applies only to the declared workload. Match those settings to your production prompt length and handoff rate.

## Directed edges and samples

An edge is an ordered pair of different engine hosts, measuring each direction independently. Single-host fleets have no cross-host edges, so `fabric-edge` skips measurement.

Preflight validates same-host transfers, and `narwhal-check --calibrate-first-token` measures first-token latency across split requests. For single-host SSH fleets using `ucx_tcp`, `narwhal deploy plan` and `narwhal deploy run` can estimate those transfers from calibration in their [first-token budget estimate](profiles.md#first-token-budget-estimate). See [Running preflight and calibration](../measure/preflight.md).

Each edge samples every pair of source and destination endpoints. An endpoint combines fabric address, interface, and transport. For `ucx_rdma` (remote direct memory access, RDMA), it also includes the RDMA device, port, global identifier (GID) index, and RDMA over Converged Ethernet (RoCE) mode. Engines on the same host sharing an endpoint share its samples. Paired endpoints must use the same transport, and TCP engines behind one endpoint must share the same tensor-parallel size.

The measurement tool depends on transport:

| Transport | Tool | Sample |
| --- | --- | --- |
| `ucx_tcp` | `iperf3` | 10 s of TCP (after a 3 s warmup omitted by `iperf3`), with one stream per source tensor-parallel rank |
| `ucx_rdma` | `ib_write_bw` from perftest | 10 s of 1 MiB messages over a reliable connection |

The destination listens on `spec.fabric.testPort`.

Before sampling, `fabric-edge` probes both hosts and writes a link record with:

- Hosts, addresses, interfaces, and routes
- Transport, tool version, and test parameters

The probe fails under any of these conditions:

- The peer route exits via a different interface or source address, or the fabric address isn't bound to that interface.
- For `ucx_rdma`, the port is inactive, the link layer or GID type mismatches the RoCE mode, or the GID is unset.
- Under RoCE `v1` and `v2`, the GID does not belong to the fabric interface and address.

After sampling, `fabric-edge` checks that the tool matched the link record. On `ucx_tcp`, streams must run from source address to destination address and port with the expected stream count. On `ucx_rdma`, the report must name the configured device, RoCE link type, and connection type `RC`, plus the configured GID index on Ethernet links (and any link reporting one). Mismatched samples fail the stage regardless of measured bitrate.

## Verdict

`fabric-edge` compares each sample's measured rate against every source engine's budget:

```text
passed = measured_gbps >= required_gbps
```

If a sample falls below any source engine's budget, `fabric-edge` fails and reports the edge, sample, measured rate, required rate, and engine. It writes one evidence file per measured sample and source engine, plus `edge-results.json` with all edge sample results. `narwhal deploy fabric` writes the summary `fabric.json` containing group budgets and sample results. See [Attestation and fabric evidence](../reference/files/evidence.md).

## Retained samples

Each link record's digest serves as its fingerprint. Later runs reuse a passing sample whenever the link-record fingerprint matches (changing hosts, addresses, interfaces, routes, transport, tool version, or test parameters invalidates it). The stage compares the retained rate against the new budget and writes a comparison file, discarding and re-measuring if the retained rate falls short.

Workload changes therefore recompute budgets and verdicts without re-measuring unchanged links, while route or interface changes force fresh samples. See [Deployment stages and reuse](deployment-stages.md) for rerun rules.
