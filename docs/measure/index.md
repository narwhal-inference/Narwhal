---
description: Review each deployment measurement, the stage that runs it, and the command to repeat it standalone.
type: guide
---

# Measure

Measure engine latency curves, KV handoff timing, and SLO attainment on live hardware, or simulate fleet sizing on CPU before reserving GPUs.

## Measurements and their stages

On SSH hosts and Kubernetes, `narwhal deploy run` executes these stages in order. Run the standalone command to repeat a step outside a deployment:

| Stage | Measurement | Standalone command | Guide |
| --- | --- | --- | --- |
| `cache-capture` | Live KV cache layout per engine on backends that report it | `narwhal-engine capture-cache` | [Qualifying the transfer fabric](../deploy/fabric.md) |
| `transfer-measure` | KV handoff size per engine on backends that measure it | `narwhal deploy transfer-measure` (SSH hosts) | [Qualifying the transfer fabric](../deploy/fabric.md) |
| `cache-groups` | Cache-equivalence groups across engines | `narwhal deploy cache-groups` (SSH hosts) | [Qualifying the transfer fabric](../deploy/fabric.md) |
| `fabric-budget`, `fabric-edge` | Required handoff bandwidth per group and a sample of each directed edge between engine hosts | `narwhal deploy fabric` (SSH hosts) | [Qualifying the transfer fabric](../deploy/fabric.md) |
| `profile` | Prefill and decode curves for each idle engine | `narwhal-profile` | [Profiling engines](profiling.md) |
| `calibrate` | First-token latency across every directed engine pair | `narwhal-check --calibrate-first-token` | [Running preflight and calibration](preflight.md) |
| `fleet-limits` | Writes the router fleet file with the calibrated first-token deadline (no live probe) | None. Edit the deadline in the router fleet file | [Running preflight and calibration](preflight.md#set-the-deadline) |
| `preflight` | Readiness gates, including a KV handoff across every directed engine pair | `narwhal-check` | [Running preflight and calibration](preflight.md) |
| `trial` | Share of requests within latency limits at each offered rate (SSH hosts only, with `--trial`) | `python -m narwhal.deployment.load_trial` (load client only) | [Running a capacity trial](capacity-trial.md) |

Local deployments run only the `profile` stage. Later `narwhal deploy run` calls repeat a stage only when its inputs change. See [Deployment stages](../reference/stages.md) and [Rerunning a deployment](../deploy/rerun.md).

Pass `--until <stage>` to stop after a specific stage. This command stops an SSH deployment after profiling and defers calibration and preflight:

```bash
narwhal deploy run --until profile
```

## Guides

<div class="grid cards" markdown>

-   [Profiling engines](profiling.md)

    ---

    Measure, refit, merge, and copy engine profiles with `narwhal-profile`.

-   [Running preflight and calibration](preflight.md)

    ---

    Run preflight gates, record directed KV evidence, calibrate the first-token deadline, and check split outputs with `narwhal-check`.

-   [Running a capacity trial](capacity-trial.md)

    ---

    Send synthetic traffic at fixed request rates and check SLO attainment.

-   [Comparing Narwhal with NVIDIA Dynamo](comparing-with-dynamo.md)

    ---

    Reproduce the 8-GPU B200 benchmarks across workload shifts, coding traces, overload spikes, fault recovery, and unit economics.

-   [Simulating fleets with what-if](what-if.md)

    ---

    Replay traces or synthetic workloads against profile cards on CPU, compare role strategies, and generate `narwhal-fleet.yaml`.

-   [Exporting and sharing profile cards](profile-cards.md)

    ---

    Export redacted `.card.json` files with `narwhal-profile --export-card`, verify cards on CPU, and contribute bundled cards.

</div>
