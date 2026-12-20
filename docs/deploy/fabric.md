---
description: Run transfer-measure, cache-groups, and fabric standalone against an SSH fleet run directory and read their verdicts.
type: guide
---

# Qualifying the transfer fabric

After a network change, re-qualify KV transfers between SSH engine hosts without a new deployment. Each direction is qualified separately: passing traffic from host A to host B verifies only that direction, so B to A needs its own sample. Each direction between two hosts is a directed edge.

`narwhal deploy run` executes these same checks during its `transfer-measure`, `cache-groups`, `fabric-budget`, and `fabric-edge` stages. For how groups and budgets are derived, see [Fabric qualification](../concepts/fabric-qualification.md). For the full option reference, see [`narwhal deploy`](../reference/cli/deploy.md).

## Prerequisites

- An SSH fleet run directory where the `roles` stage passed on every host (see [Deploying to SSH hosts](ssh.md)), with engines still running.
- That run's fleet and secrets files. Run these commands from the directory containing them, or pass `--fleet`. `narwhal deploy cache-groups` doesn't use these files or accept `--fleet`.
- Open firewall access on `spec.fabric.testPort` between the engine hosts' fabric addresses. See [SSH host preparation](ssh-hosts.md).

Run the three commands in order. Each writes only to `--out` and leaves the run record untouched:

| Command | Measures or derives | Writes in `--out` |
| --- | --- | --- |
| [`transfer-measure`](#measure-the-kv-handoffs) | KV handoff size per engine, for backends that measure handoffs | `transfer-measure.json` and `<role>/transfer.json` per engine |
| [`cache-groups`](#derive-the-cache-groups) | Engines sharing a cache geometry | `cache-groups.json` |
| [`fabric`](#qualify-the-edges) | Bandwidth budget per group and measured rate per directed edge | `fabric.json`, `fabric-budget/<representative>/budget.json`, and one directory per edge under `fabric-edge` |

## Choose the source of the cache geometry

Each backend reports KV handoff size in one of two ways. See [Engine backends](../reference/backends.md) for each backend's method.

- **Captured cache layout**: The `cache-capture` stage writes `cache-layout.json` per engine. For `engine-1`, that file is `stages/cache-capture/engine-1/attempt-<n>/cache-layout.json` inside the run directory. Skip the next step.
- **Measured handoff**: `transfer-measure` writes `transfer.json` per engine. Run the next step.

## Measure the KV handoffs

`transfer-measure` sends handoffs from each engine to the next idle engine with matching launch inputs and records payload size. Every engine needs a peer with the same image, model configuration, accelerator, tensor parallel size, GPU visibility, runtime, and transport.

`--out` must be a directory that does not exist yet:

```bash
narwhal deploy transfer-measure --out runs/handoffs
```

For each engine, `transfer-measure` prints `transfer-measure <role>: <bytes> bytes per handoff to <peer>` and writes `<role>/transfer.json` with the two metric snapshots used to compute it. It writes the summary to `transfer-measure.json`.

If no engine in the fleet measures handoffs, the command exits with an error pointing to `narwhal-engine capture-cache`. Use the captured cache layouts instead.

## Derive the cache groups

`cache-groups` reads each engine's launch records and geometry evidence and writes `cache-groups.json`. Pass `--cache-layout` once per engine that captures its layout, or `--transfer-record` once per engine that measures handoffs. The command rejects engines with missing or mismatched evidence. It requires `--run`, the run directory where the `roles` stage wrote the launch records.

This command groups two engines from captured layouts:

```bash
narwhal deploy cache-groups --run .narwhal/runs/first-fleet --out runs/groups \
  --cache-layout engine-1=<run directory>/stages/cache-capture/engine-1/attempt-1/cache-layout.json \
  --cache-layout engine-2=<run directory>/stages/cache-capture/engine-2/attempt-1/cache-layout.json
```

This command groups the same engines from measured handoffs:

```bash
narwhal deploy cache-groups --run .narwhal/runs/first-fleet --out runs/groups \
  --transfer-record engine-1=runs/handoffs/engine-1/transfer.json \
  --transfer-record engine-2=runs/handoffs/engine-2/transfer.json
```

`cache-groups` prints one line per group: `<group>: representative=<role>; roles=<roles>`.

## Qualify the edges

`fabric` computes each cache group's KV budget from `spec.fabric.workload`, then measures every directed edge between two engine hosts and checks it against each source engine's budget. Two engine hosts A and B form two edges, A to B and B to A, each passing or failing independently. It measures with `iperf3` over `ucx_tcp` and `ib_write_bw` over `ucx_rdma`. See [Profiling, calibration and fabric](../reference/configuration/measurement.md) for workload fields.

`--out` must be a directory that does not exist yet:

```bash
narwhal deploy fabric --groups runs/groups/cache-groups.json --out runs/fabric
```

`fabric` prints these lines:

| Line | Meaning |
| --- | --- |
| `fabric-budget <representative> (<roles>): <rate> Gbit/s per directed host edge` | Required rate on each edge for engines in the group represented by `<representative>`. |
| `fabric-edge <edge> <sample>: measured <rate> Gbit/s; <role> needs <rate>; passed` | A sample met every source engine's budget. |
| `Qualified <n> directed samples; evidence in <out>` | Every edge passed. |
| `No directed host edges: every engine runs on one host. Preflight checks transfers between engines of one host.` | All engines share one host, so `fabric` skips edge measurements. |

If a sample misses a budget, `fabric` stops at that edge, prints `measured <rate> Gbit/s, below the <rate> Gbit/s budget of <role>`, and exits with status 1. Either way, it writes the summary to `fabric.json` in `--out`, group budgets to `fabric-budget/<representative>/budget.json`, and edge samples under `fabric-edge/<edge>`. See [Attestation and fabric evidence](../reference/files/evidence.md) for output files and [Deployment stages](../troubleshooting/deploy.md) for diagnosing slow edges.

## Reuse earlier samples

Pass an earlier `fabric` output directory to `--retained`. `fabric` reuses a sample only if its link record is unchanged and it still meets current budgets, re-measuring everything else.

```bash
narwhal deploy fabric --groups runs/groups/cache-groups.json --out runs/fabric-2 --retained runs/fabric
```

Reused samples print as `retained sample` and new ones as `measured`. The retained directory must contain `fabric.json`.
