---
description: Run transfer-measure, cache-groups, and fabric standalone against an SSH fleet run directory and read their verdicts.
type: guide
---

# Qualifying the transfer fabric

Re-qualify KV transfer bandwidth between SSH engine hosts after a network change without redeploying the fleet. Narwhal tests each direction between two hosts as a separate directed edge. Passing traffic from host A to host B does not verify B to A.

`narwhal deploy run` executes these same checks during the `transfer-measure`, `cache-groups`, `fabric-budget`, and `fabric-edge` stages. For group and budget derivation, see [Fabric qualification](../concepts/fabric-qualification.md). For all CLI flags, see [`narwhal deploy`](../reference/cli/deploy.md).

## Prerequisites

- A running SSH fleet whose run directory passed the `roles` stage on every host (see [Deploying to SSH hosts](ssh.md)).
- The fleet and secrets files for that run. Run `transfer-measure` and `fabric` from the directory containing those files, or pass `--fleet` (`narwhal deploy cache-groups` neither reads those files nor accepts `--fleet`).
- Firewall rules allowing `spec.fabric.testPort` between engine hosts on their fabric addresses (see [SSH host preparation](ssh-hosts.md)).

Run the commands below in order. Each command writes to a new `--out` directory and leaves the run record unchanged:

| Command | Measures or derives | Writes in `--out` |
| --- | --- | --- |
| [`transfer-measure`](#measure-the-kv-handoffs) | KV handoff size per engine, for backends that measure handoffs | `transfer-measure.json` and `<role>/transfer.json` per engine |
| [`cache-groups`](#derive-the-cache-groups) | Engines sharing a cache geometry | `cache-groups.json` |
| [`fabric`](#qualify-the-edges) | Bandwidth budget per group and measured rate per directed edge | `fabric.json`, `fabric-budget/<representative>/budget.json`, and one directory per edge under `fabric-edge` |

## Choose the source of the cache geometry

Backends report KV handoff size either from a captured cache layout or from a live handoff measurement (see [Engine backends](../reference/backends.md)):

- If the backend captures cache layouts, use `stages/cache-capture/<role>/attempt-<n>/cache-layout.json` inside the run directory and skip to [Derive the cache groups](#derive-the-cache-groups).
- If the backend measures live handoffs, run `transfer-measure` first to write `<role>/transfer.json` per engine.

## Measure the KV handoffs

`transfer-measure` sends handoffs from each engine to the next idle engine with matching launch inputs and records the payload size. Every engine needs a peer sharing the same image, model configuration, accelerator, tensor parallel size, GPU visibility, runtime, and transport.

Pass a non-existent output directory to `--out`:

```bash
narwhal deploy transfer-measure --out runs/handoffs
```

For each engine, `transfer-measure` prints `transfer-measure <role>: <bytes> bytes per handoff to <peer>`, writes `<role>/transfer.json` with the before-and-after metric snapshots, and saves the fleet summary to `transfer-measure.json`.

If no engine in the fleet measures handoffs, `transfer-measure` exits with an error pointing to `narwhal-engine capture-cache`. Use the captured `cache-layout.json` files instead.

## Derive the cache groups

`cache-groups` reads the launch records from `--run` (written by the `roles` stage) alongside each engine's geometry evidence and writes `cache-groups.json`. Pass `--cache-layout` once per engine with a captured layout, or `--transfer-record` once per engine with measured handoffs. `cache-groups` rejects missing or mismatched evidence.

Group two engines from captured cache layouts:

```bash
narwhal deploy cache-groups --run .narwhal/runs/first-fleet --out runs/groups \
  --cache-layout engine-1=<run directory>/stages/cache-capture/engine-1/attempt-1/cache-layout.json \
  --cache-layout engine-2=<run directory>/stages/cache-capture/engine-2/attempt-1/cache-layout.json
```

Or group the same engines from measured handoffs:

```bash
narwhal deploy cache-groups --run .narwhal/runs/first-fleet --out runs/groups \
  --transfer-record engine-1=runs/handoffs/engine-1/transfer.json \
  --transfer-record engine-2=runs/handoffs/engine-2/transfer.json
```

`cache-groups` prints `<group>: representative=<role>; roles=<roles>` for each group.

## Qualify the edges

`fabric` computes each cache group's bandwidth budget from `spec.fabric.workload`, measures every directed host-to-host edge, and checks the measured rate against each source engine's budget. It runs `iperf3` over `ucx_tcp` and `ib_write_bw` over `ucx_rdma`. See [Profiling, calibration and fabric](../reference/configuration/measurement.md) for workload fields.

Pass a non-existent output directory to `--out`:

```bash
narwhal deploy fabric --groups runs/groups/cache-groups.json --out runs/fabric
```

`fabric` prints these lines:

| Line | Meaning |
| --- | --- |
| `fabric-budget <representative> (<roles>): <rate> Gbit/s per directed host edge` | Required rate on each edge for engines in `<representative>`'s group. |
| `fabric-edge <edge> <sample>: measured <rate> Gbit/s; <role> needs <rate>; passed` | The sample met every source engine's budget. |
| `Qualified <n> directed samples; evidence in <out>` | Every directed edge passed. |
| `No directed host edges: every engine runs on one host. Preflight checks transfers between engines of one host.` | All engines run on one host, so `fabric` skips edge tests. |

If a sample falls short of a budget, `fabric` stops at that edge, prints `measured <rate> Gbit/s, below the <rate> Gbit/s budget of <role>`, and exits with status 1. Pass or fail, `fabric` writes `fabric.json` in `--out`, group budgets under `fabric-budget/<representative>/budget.json`, and edge samples under `fabric-edge/<edge>`. See [Attestation and fabric evidence](../reference/files/evidence.md) for output schemas and [Deployment stages](../troubleshooting/deploy.md) for slow-edge diagnostics.

## Reuse earlier samples

Pass a prior `fabric` output directory (containing `fabric.json`) to `--retained`. `fabric` reuses a sample when its link record matches the current link and its rate still meets current budgets. It re-measures all remaining edges.

```bash
narwhal deploy fabric --groups runs/groups/cache-groups.json --out runs/fabric-2 --retained runs/fabric
```

`fabric` prints reused edges as `retained sample` and newly tested edges as `measured`.
