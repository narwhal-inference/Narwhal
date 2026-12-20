---
description: Edit a deployed fleet's inputs, rerun affected stages, stop at a specific stage, and reuse profiles from earlier runs.
type: guide
---

# Rerunning a deployment

Edit the fleet file and rerun the deployment. Narwhal identifies which stages the change affects and reuses eligible results from the prior run.

See [Deployment stages and reuse](../concepts/deployment-stages.md) for reuse rules and [Deployment stages](../reference/stages.md) for each stage's inputs.

## Prerequisites

- A run directory from an earlier `narwhal deploy run` (see [Deploying to SSH hosts](ssh.md), [Deploying to Kubernetes](kubernetes.md), or [Running a local fleet](local.md)).
- That run's fleet file. Pass the same `--target`, `--fleet`, and `--run` flags as the original run, except in [Reuse the profiles of an earlier run](#reuse-the-profiles-of-an-earlier-run), which uses a new `--run`.

`--until` and `--reuse-from` work on SSH hosts and with `--target kubernetes`. `--target local` rejects both.

## Rerun after a change

The example below changes the time-to-first-token target on an SSH fleet. `spec.slo.ttftS` feeds the `slo` input, which triggers `fleet-limits`, `preflight`, `router-start`, and (with `--trial`) `trial`. Because `profile` and `calibrate` ignore `slo`, the runner keeps their recorded results without re-measuring engines.

### Change the input

Edit the fleet file, or fix the host, image, or checkpoint flagged by a stage. This edit updates `ttftS` in a fleet file that already defines both targets:

```yaml
spec:
  slo:
    ttftS: "2.5"
    tpotS: "0.05"
```

To preserve the run record, keep the fleet name and `--run` unchanged. The default run directory is `.narwhal/runs/NAME`, where `NAME` is `spec.ssh.monitoring.fleetName` on SSH hosts and `metadata.namespace` on Kubernetes.

### Preview the stages

`plan` compares the run record against current inputs and reports which stages `run` would execute and why, without starting any processes.

```bash
narwhal deploy plan
```

On SSH hosts, each stage runs, keeps its recorded result, or reuses evidence from an earlier run. Stages queued to run list one or more reasons:

| Reason | Cause |
| --- | --- |
| `no attempt yet` | The stage has not run in this run directory. |
| `attempt <n> <status>` | The last attempt did not pass. |
| `the last run did not include this instance` | An engine, host, or network path was removed before the stage finished, then added back. |
| `resumes interrupted attempt <n>` | An interrupt stopped the last attempt. |
| `output <path> changed` | A stage evidence file changed after completion. |
| `output of <stage> changed` | An earlier stage's evidence file changed after completion. |
| `the stage definition changed` | The stage definition differs from the recorded one. |
| `<fact> changed` | An input or upstream stage output differs from the recorded value. |
| `<fact> is gone` | A process or object started by the stage has stopped or disappeared. |

For the `ttftS` edit, `plan` displays `profile` and `calibrate` as `holds` and `fleet-limits` as `runs: slo changed`.

With `--target kubernetes`, `plan` compares the fleet file against the live NarwhalFleet and the workstation's cached run record. Run `narwhal deploy status --target kubernetes --fleet narwhal-fleet.yaml` first to refresh that cache.

### Run again

```bash
narwhal deploy run
```

`run` skips stages whose recorded results hold and stops at the first failure. In this example, it skips `profile` and `calibrate`, runs a new `fleet-limits` attempt to write the updated router fleet file, then runs the remaining stages `plan` listed.

After a failure, fix the cause and rerun the same command. `run` creates a new attempt and saves each attempt's evidence under `stages/<stage>/attempt-<n>` in the run directory.

With `--target kubernetes`, `run` applies the edited NarwhalFleet and the controller reruns affected stages on its next pass.

### Check the result

```bash
narwhal deploy status
```

In a terminal, `status` prints one row per fully passing gate (`passed: <n> stages`, with `up to attempt <n>` after a rerun). For gates with stopped stages, it lists those stages along with each failure reason and evidence directory. When piped, it prints `<stage>: <status>, attempt <n>, <evidence directory>` per stage.

`run.json` records why each attempt ran. After the example edit, the two stages differ in these fields:

| Field | `profile` | `fleet-limits` |
| --- | --- | --- |
| `attempt` | Earlier run's attempt number | One higher than the earlier run |
| `directory` | Earlier attempt directory | New `stages/fleet-limits/attempt-<n>` |
| `reasons` | Earlier run's reasons | `slo changed` |

See [Run record and deployment status](../reference/files/run-record.md) for schema details and [Deployment stages](../troubleshooting/deploy.md) for persistent failures.

## Stop at a stage

`--until` sets the final stage to execute. By default, runs end at `monitoring` on SSH hosts, `trial` with `--trial`, and `router-start` on Kubernetes. See [Deployment stages](../reference/stages.md) for stage names.

This command stops an SSH deployment after `profile` without starting a router:

```bash
narwhal deploy run --until profile
```

It prints `<fleet name> reached profile`. Run `narwhal deploy run` again to finish the deployment. To stop at `trial`, pass `--trial` with the [trial file](../measure/capacity-trial.md#write-the-trial-file).

On Kubernetes, `--until` writes `spec.until` on the applied NarwhalFleet so the controller pauses its pass at that stage.

## Reuse the profiles of an earlier run

`profile` and `calibrate` can copy evidence from an earlier run on the same target instead of re-measuring. Reuse applies only when inputs match and hosts report identical hardware, drivers, and interfaces, and every copied file matches its digest in the earlier run record.

### Reuse on SSH hosts

Pass the earlier run directory to `--reuse-from`. It must differ from `--run`, be owned by the current user, and restrict access from other users. If omitted, `plan` and `run` search `--run`'s parent directory for the newest matching run on the same engine hosts.

Stop the earlier fleet first so ports do not collide:

!!! warning

    This command stops the routers and engines, so the fleet stops serving requests.

```bash
narwhal deploy down --run .narwhal/runs/first-fleet
```

Preview reuse with `plan`:

```bash
narwhal deploy plan --run .narwhal/runs/second --reuse-from .narwhal/runs/first-fleet
```

`plan` reports one of these statuses for `profile` and `calibrate`:

| Phrase | Meaning |
| --- | --- |
| `reuses run <id>'s evidence` | `run` copies the evidence. |
| `reuses run <id>'s evidence if <facts> match` | Waiting on an earlier stage that has not run yet. |
| `reuse of run <id> blocked: <mismatches>` | `run` re-measures. Mismatches list every differing input or host fact. |

Run with the same flags:

```bash
narwhal deploy run --run .narwhal/runs/second --reuse-from .narwhal/runs/first-fleet
```

`run` prints the same status for each stage. Pass the new `--run` to all later commands. `narwhal deploy status --run .narwhal/runs/second` displays `passed, reused from run <id>`.

### Reuse on Kubernetes

The controller stores each fleet's run directory on the state volume under the NarwhalFleet UID. Deleting and recreating a NarwhalFleet assigns a new UID and run directory. `status.previousRuns` lists earlier run UIDs still retained on the volume.

Read those UIDs from the live fleet:

```bash
kubectl get narwhalfleets fleet --namespace <namespace> -o jsonpath='{.status.previousRuns}'
```

Each workstation run directory is bound to one NarwhalFleet. If that fleet was deleted, pass a new `--run` path here and in all subsequent commands. Replace `<uid>` with one of the listed UIDs, which `run` writes to `spec.reuseFrom`:

```bash
narwhal deploy run --target kubernetes --run .narwhal/runs/<new-name> --reuse-from <uid>
```

`run` rejects a `--reuse-from` value that conflicts with `spec.reuseFrom` in the fleet file. It prints `<stage>: reuses run <id>'s evidence` for each copied stage.

The controller retains up to `spec.retainRuns` run directories per namespace (including the current one) and prunes older ones, while never deleting `spec.reuseFrom`. If that directory is already gone, the controller logs a warning and re-measures. See [NarwhalFleet](../reference/configuration/narwhalfleet.md).
