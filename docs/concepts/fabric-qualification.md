---
description: Qualify transfer fabric bandwidth between engine hosts using cache-equivalence groups, KV budgets, and directed edge samples.
type: concept
---

# Fabric qualification

When prefill and decode run on different hosts, the prompt's KV cache crosses the network fabric between them. Insufficient fabric bandwidth delays the first token of every cross-host request (see [KV handoff](kv-handoff.md)). Traffic from a prefill engine on `h1` to a decode engine on `h2` traverses the fabric in one direction, while `h2` to `h1` traverses the reverse path. Narwhal measures and qualifies each ordered host pair separately against the workload's required bitrate. See [Qualifying the transfer fabric](../deploy/fabric.md) for commands and [Profiling, calibration and fabric](../reference/configuration/measurement.md) for workload fields.

Four deployment stages run in order:

1. `cache-capture` or `transfer-measure` determines one request's [handoff size](#handoff-size) per engine.
2. `cache-groups` groups engines that share static inputs and cache geometry.
3. `fabric-budget` computes each group's required [KV budget](#kv-budget).
4. `fabric-edge` measures [directed edges and samples](#directed-edges-and-samples) and records a pass/fail [verdict](#verdict) against each source engine's budget.

## Example verdict for one edge

Each direction's verdict compares measured edge bitrate against the source engines' required bitrate. With a 1 GB handoff from engines on `h1` and default `narwhal deploy init` settings (`handoffsPerS: 1`, `burst: 1`, `transferBudgetS: 1`, `headroom: 1.25`):

```text
rate          = max(1, 1 / 1) = 1 handoff per second
required_gbps = 8 * 1e9 * 1 * 1.25 / 1e9 = 10 Gbit/s
```

Edge `h1-to-h2` passes if its sample measures at least 10 Gbit/s. A 9 Gbit/s sample fails `fabric-edge` on `h1-to-h2` even if `h2-to-h1` passes. `fabric-edge` evaluates `h2-to-h1` against `h2`'s own sample and budget, which differs when `h2`'s engines belong to another cache-equivalence group.

## Handoff size

Backends determine one handoff's byte payload through one of two stages (backends supporting neither, such as `llamacpp`, fail fabric qualification). See [Engine backends](../reference/backends.md).

- `cache-capture` records each running engine's page size in bytes, tokens per block, and extra blocks per tensor-parallel rank and layer. It sums every padded page across all ranks and layers as an upper bound:

  ```text
  payload = sum((ceil(prompt_tokens / block_tokens) + extra_blocks) * page_bytes)
  ```

- `transfer-measure` sends `spec.fabric.workload.promptTokens`-token handoffs to an idle peer engine and reads one handoff's payload from engine metrics. The peer must share the source engine's image, model configuration, accelerator, tensor-parallel size, GPU visibility, runtime, and transport. Without a matching idle peer, `transfer-measure` fails.

## Cache-equivalence groups

`cache-groups` places engines into the same group when they share identical static inputs and cache geometry. Static inputs cover image ID, model configuration digest, accelerator, tensor-parallel size, GPU visibility, runtime settings, and transfer transport. Cache geometry covers either the captured layout across all ranks, or the transfer record's metric series, prompt length, and payload.

Grouped engines produce identical handoff sizes and share one bitrate budget. `cache-groups` writes the groups to `cache-groups.json` and names the first engine in each group as its representative. See [Attestation and fabric evidence](../reference/files/evidence.md).

## KV budget

`fabric-budget` computes one required bitrate per group from the handoff payload and `spec.fabric.workload`:

```text
rate          = max(handoffsPerS, burst / transferBudgetS)
required_gbps = 8 * payload * rate * headroom / 1e9
```

`handoffsPerS` sets the peak remote handoff rate per directed edge per source group, and `burst / transferBudgetS` sets the rate needed to drain a burst within the transfer budget. `fabric-budget` multiplies the larger rate by `headroom`.

Each budget covers one directed host edge across every tensor-parallel rank of the source engine and applies only to the declared workload. Set `spec.fabric.workload` to match your production prompt length and remote handoff rate.

## Directed edges and samples

Single-host fleets have no cross-host edges, so `fabric-edge` skips bandwidth sampling. Instead, preflight verifies same-host transfers, and `narwhal-check --calibrate-first-token` measures first-token latency across split requests (see [Running preflight and calibration](../measure/preflight.md)). On single-host SSH fleets using `ucx_tcp`, `narwhal deploy plan` and `narwhal deploy run` can reuse that calibration in their [first-token budget estimate](profiles.md#first-token-budget-estimate).

Across distinct hosts, `fabric-edge` samples every pair of source and destination endpoints. An endpoint combines fabric address, network interface, and transport. For `ucx_rdma` (remote direct memory access, RDMA), the endpoint also includes the RDMA device, port, global identifier (GID) index, and RDMA over Converged Ethernet (RoCE) mode. Engines on one host that share an endpoint reuse its samples. Paired endpoints must use the same transport, and TCP engines behind one endpoint must share the same tensor-parallel size.

`fabric-edge` selects the benchmark tool by transport, with the destination listening on `spec.fabric.testPort`:

| Transport | Tool | Sample |
| --- | --- | --- |
| `ucx_tcp` | `iperf3` | 10 s of TCP (after a 3 s warmup omitted by `iperf3`), with one stream per source tensor-parallel rank |
| `ucx_rdma` | `ib_write_bw` from perftest | 10 s of 1 MiB messages over a reliable connection |

Before sampling, `fabric-edge` probes both hosts and writes a link record capturing hosts, addresses, interfaces, routes, transport, tool version, and test parameters. The probe fails if:

- The route to the peer exits through a different interface or source address, or the fabric address is not bound to that interface.
- On `ucx_rdma`, the port is inactive, the GID is unset, or the link layer or GID type mismatches the RoCE mode.
- Under RoCE `v1` or `v2`, the GID does not belong to the fabric interface and address.

After sampling, `fabric-edge` verifies that the tool output matches the link record. On `ucx_tcp`, streams must match the expected stream count, source address, destination address, and port. On `ucx_rdma`, the report must match the configured RDMA device, RoCE link type, connection type `RC`, and configured GID index (on Ethernet links and any link reporting a GID). Any mismatch fails `fabric-edge` regardless of measured bitrate.

## Verdict

`fabric-edge` compares each sample's measured bitrate against every source engine's budget:

```text
passed = measured_gbps >= required_gbps
```

If a sample falls below any source engine's budget, `fabric-edge` fails and reports the edge, sample, measured bitrate, required bitrate, and engine. `fabric-edge` writes `edge-results.json` plus one evidence file per measured sample and source engine. `narwhal deploy fabric` writes `fabric.json` with group budgets and sample results. See [Attestation and fabric evidence](../reference/files/evidence.md).

## Retained samples

`fabric-edge` fingerprints each link record by its digest. Later runs reuse a passing sample whenever the link-record digest matches. Changing hosts, addresses, interfaces, routes, transport, tool version, or test parameters changes the digest and forces fresh sampling.

When only `spec.fabric.workload` changes, `fabric-edge` compares the retained bitrate against the updated budget and writes a comparison file. If the retained rate falls below the new budget, `fabric-edge` discards the sample and re-measures the edge. See [Deployment stages and reuse](deployment-stages.md) for stage reuse rules.
