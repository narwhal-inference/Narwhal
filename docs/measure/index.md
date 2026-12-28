---
description: Review each deployment measurement, the stage that runs it, and the command to repeat it standalone.
type: guide
---

# Measure

## Measurements and their stages

On SSH hosts and Kubernetes, `narwhal deploy run` runs these measurements in order, one per stage. Use the standalone command to repeat a measurement outside a deployment:

| Stage | Measurement | Standalone command | Guide |
| --- | --- | --- | --- |
| `cache-capture` | Live cache layout for each engine, on backends that capture it | `narwhal-engine capture-cache` | [Qualifying the transfer fabric](../deploy/fabric.md) |
| `transfer-measure` | KV handoff size for each engine, on backends that measure it | `narwhal deploy transfer-measure` (SSH hosts) | [Qualifying the transfer fabric](../deploy/fabric.md) |
| `cache-groups` | Cache-equivalence groups | `narwhal deploy cache-groups` (SSH hosts) | [Qualifying the transfer fabric](../deploy/fabric.md) |
| `fabric-budget`, `fabric-edge` | Handoff bandwidth needed per group and a sample of each directed edge between engine hosts | `narwhal deploy fabric` (SSH hosts) | [Qualifying the transfer fabric](../deploy/fabric.md) |
| `profile` | Prefill and decode curves for each idle engine | `narwhal-profile` | [Profiling engines](profiling.md) |
| `calibrate` | First-token time for every directed engine pair | `narwhal-check --calibrate-first-token` | [Running preflight and calibration](preflight.md) |
| `fleet-limits` | Not a measurement. Sets the first-token deadline from the calibrated candidate and writes the router fleet file | None. Set the deadline manually in the router fleet file | [Running preflight and calibration](preflight.md#set-the-deadline) |
| `preflight` | Preflight gates, including a KV handoff across every directed engine pair | `narwhal-check` | [Running preflight and calibration](preflight.md) |
| `trial` | Share of requests within latency limits at each offered rate (SSH hosts only, with `--trial`) | `python -m narwhal.deployment.load_trial` (load client only) | [Running a capacity trial](capacity-trial.md) |

A local fleet runs only the `profile` stage from this table. For stage order and rerun triggers, see [Deployment stages](../reference/stages.md).

Pass `--until` to stop a run after a given stage. This example stops an SSH deployment after profiling and leaves calibration and preflight for a later run:

```bash
narwhal deploy run --until profile
```

Later runs repeat a measurement only when one of its inputs changes. See [Rerunning a deployment](../deploy/rerun.md).

## Guides

<div class="grid cards" markdown>

-   [Profiling engines](profiling.md)

    ---

    Measure, refit, merge, and copy engine profiles with `narwhal-profile`.

-   [Running preflight and calibration](preflight.md)

    ---

    Run the preflight gates, save and verify directed KV evidence, and calibrate the first-token deadline with `narwhal-check`.

-   [Running a capacity trial](capacity-trial.md)

    ---

    Offer a synthetic workload at fixed rates and check each rate against latency thresholds.

-   [Comparing Narwhal with NVIDIA Dynamo](comparing-with-dynamo.md)

    ---

    Reproduce the 8-GPU B200 benchmarks across workload shifts, coding traces, overload spikes, fault recovery, and unit economics.

-   [Simulating fleets with what-if](what-if.md)

    ---

    Replay traces or synthetic workload shapes against profile cards on CPU, compare adaptive role switching with fixed splits, and write `narwhal-fleet.yaml`.

-   [Exporting and sharing profile cards](profile-cards.md)

    ---

    Export redacted `.card.json` files with `narwhal-profile --export-card`, verify sample refits and roofline bounds on CPU, and contribute bundled cards.

</div>
