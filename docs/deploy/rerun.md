---
description: Edit a deployed fleet's inputs, rerun affected stages, add or remove SSH engines, stop at a specific stage, and reuse profiles.
type: guide
---

# Rerunning a deployment

Edit `narwhal-fleet.yaml` and run `narwhal deploy run` again to apply configuration changes to a deployed fleet. Narwhal runs only the stages that your change affects and keeps valid results from the earlier run.

For stage reuse rules, see [Deployment stages and reuse](../concepts/deployment-stages.md). For each stage's inputs and products, see [Deployment stages](../reference/stages.md).

## Prerequisites

- A run directory from an earlier `narwhal deploy run`. See [Deploying to SSH hosts](ssh.md), [Deploying to Kubernetes](kubernetes.md), or [Running a local fleet](local.md).
- That run's fleet file (`narwhal-fleet.yaml`).
- The same `--target`, `--fleet`, and `--run` flags as the original run. When you [reuse the profiles of an earlier run](#reuse-the-profiles-of-an-earlier-run), pass a new `--run` directory instead.

`--until` and `--reuse-from` work on SSH hosts and with `--target kubernetes`. `--target local` rejects both flags.

## Rerun after a change

This example updates `spec.slo.ttftS` on an SSH fleet. Changing `slo` reruns `fleet-limits`, `preflight`, `router-start`, and (with `--trial`) `trial`. Because `profile` and `calibrate` do not read `slo`, the runner keeps their recorded results without re-measuring engines.

1. Edit the fleet file, or fix the host, image, or checkpoint that a stage reported:

    ```yaml
    spec:
      slo:
        ttftS: "2.5"
        tpotS: "0.05"
    ```

    Keep the fleet name and `--run` unchanged to preserve the run record. The default run directory is `.narwhal/runs/NAME`. `NAME` comes from `spec.ssh.monitoring.fleetName` on SSH hosts and `metadata.namespace` on Kubernetes.

2. With `--target kubernetes`, refresh the workstation's cached run record first:

    ```bash
    narwhal deploy status --target kubernetes --fleet narwhal-fleet.yaml
    ```

3. Preview which stages will run:

    ```bash
    narwhal deploy plan
    ```

    `plan` compares the run record against current inputs without starting any processes. For the `ttftS` edit, `plan` prints `profile` and `calibrate` as `holds` and `fleet-limits` as `runs: slo changed`. With `--target kubernetes`, `plan` compares the fleet file against the live NarwhalFleet and the cached run record.

4. Rerun the affected stages:

    ```bash
    narwhal deploy run
    ```

    `run` skips stages whose recorded results hold and stops at the first failure. For the `ttftS` edit, `run` skips `profile` and `calibrate`, runs `fleet-limits` to write the updated router fleet file, and runs the remaining planned stages. With `--target kubernetes`, `run` applies the edited NarwhalFleet and the controller reruns affected stages on its next pass.

    If a stage fails, fix the cause and run `narwhal deploy run` again. Each attempt writes evidence to `stages/<stage>/attempt-<n>` in the run directory.

5. Check the deployment status:

    ```bash
    narwhal deploy status
    ```

    In a terminal, `status` prints one row per passing gate (`passed: <n> stages`, with `up to attempt <n>` after a rerun). For gates with stopped stages, `status` lists each failed stage, failure reason, and evidence directory. When piped, `status` prints `<stage>: <status>, attempt <n>, <evidence directory>` per stage.

### Rerun reasons and run record

On SSH hosts, `narwhal deploy plan` prints one or more reasons for every stage queued to run:

| Reason | Cause |
| --- | --- |
| `no attempt yet` | No attempt exists in this run directory. |
| `attempt <n> <status>` | The previous attempt did not pass. |
| `the last run did not include this instance` | An earlier run omitted this engine, host, or network path before completion, and the current fleet restores it. |
| `resumes interrupted attempt <n>` | An interrupt stopped the previous attempt. |
| `output <path> changed` | A stage evidence file changed after completion. |
| `output of <stage> changed` | An upstream stage's evidence file changed after completion. |
| `the stage definition changed` | The stage definition differs from the recorded definition. |
| `<fact> changed` | An input or upstream stage product differs from the recorded value. |
| `<fact> is gone` | A process or object from the stage stopped or disappeared. |

`run.json` records why each attempt ran. After the `ttftS` edit, `profile` and `fleet-limits` differ in three fields:

| Field | `profile` | `fleet-limits` |
| --- | --- | --- |
| `attempt` | Earlier run's attempt number | One higher than the earlier run |
| `directory` | Earlier attempt directory | New `stages/fleet-limits/attempt-<n>` |
| `reasons` | Earlier run's reasons | `slo changed` |

For schema details, see [Run record and deployment status](../reference/files/run-record.md). For persistent failures, see [Deployment stages](../troubleshooting/deploy.md).

## Add or remove an engine on SSH hosts

Update `spec.engines.nodes` in `narwhal-fleet.yaml` to add or remove an SSH engine without restarting unchanged processes:

1. Edit `spec.engines.nodes` in `narwhal-fleet.yaml` to add or remove the engine entry.
2. Preview the planned engine changes before touching any host:

    ```bash
    narwhal deploy plan
    ```

    `plan` prints an `Engines:` summary note, and `--format json` writes `data.engines` with four engine ID lists:

    | List | Meaning |
    | --- | --- |
    | `starts` | Engines whose containers `engine-start` starts during the run. |
    | `joins` | Started engines that `router-start` joins to the primary router. |
    | `removes` | Former engines that `router-start` drains, removes from membership, and stops. |
    | `keeps` | Configured engines whose running containers stay untouched. |

3. Apply the change:

    ```bash
    narwhal deploy run
    ```

When no fleet-wide input changes, unchanged engines skip `engine-inspect` through `sidecar-verify` and continue serving under the primary router:

- `profile` reuses saved profiles for unchanged engines. When attestation and KV capacity match, `profile` copies a saved profile to the added engine instead of running a live sweep.
- `calibrate` reuses saved pair timings. Under a serving router, `calibrate` drains and readmits one active peer at a time to measure only pairs that include the added engine.
- `router-start` updates the active limits files in place and calls the router membership API (`join` or `remove`) without restarting the router container. For removed engines, `router-start` drains and removes them from membership before stopping their engine and sidecar containers.
- If a join check fails, `router-start` restores the previous limits files, prints the failed check, and exits while existing engines keep serving requests.

Combining a `spec.engines.nodes` edit with another change (such as `spec.engines.image` or `spec.slo`) reruns every stage that the extra change requires. For manual membership commands, see [Adding and removing engines](../operate/membership.md).

## Stop at a stage

Pass `--until <stage>` to stop execution after a specific stage. By default, runs end at `monitoring` on SSH hosts, `trial` with `--trial`, and `router-start` on Kubernetes. For all stage names, see [Deployment stages](../reference/stages.md).

1. Run the deployment up to the target stage (for example, `profile` on SSH hosts):

    ```bash
    narwhal deploy run --until profile
    ```

    On SSH hosts, `run` stops before starting a router and prints `<fleet name> reached profile`. With `--target kubernetes`, `run` writes `spec.until` on the applied NarwhalFleet so the controller pauses its pass at that stage.

2. Run `narwhal deploy run` without `--until` to finish the remaining stages:

    ```bash
    narwhal deploy run
    ```

To run through `trial`, pass `--trial` with a [trial file](../measure/capacity-trial.md#write-the-trial-file).

## Reuse the profiles of an earlier run

`profile` and `calibrate` can copy evidence from an earlier run on the same target instead of re-measuring. Reuse requires matching stage inputs and identical host hardware, drivers, and network interfaces. Every copied file must also match its digest in the earlier run record.

### Reuse on SSH hosts

Pass the earlier run directory to `--reuse-from`. That directory must differ from `--run`, belong to the current user, and restrict access from other users. When you omit `--reuse-from`, `plan` and `run` search the parent directory of `--run` for the newest matching run on the same engine hosts.

1. Stop the earlier fleet first so host ports do not collide:

    !!! warning

        This command stops the routers and engines, so the fleet stops serving requests.

    ```bash
    narwhal deploy down --run .narwhal/runs/first-fleet
    ```

2. Preview profile and calibration reuse with a new `--run` directory:

    ```bash
    narwhal deploy plan --run .narwhal/runs/second --reuse-from .narwhal/runs/first-fleet
    ```

    `plan` prints one of three reuse statuses for `profile` and `calibrate`:

    | Phrase | Meaning |
    | --- | --- |
    | `reuses run <id>'s evidence` | `run` copies the saved evidence. |
    | `reuses run <id>'s evidence if <facts> match` | An upstream stage must run before `run` can compare `<facts>`. |
    | `reuse of run <id> blocked: <mismatches>` | `run` re-measures the stage and lists every differing input or host fact. |

3. Run the new deployment with the same flags:

    ```bash
    narwhal deploy run --run .narwhal/runs/second --reuse-from .narwhal/runs/first-fleet
    ```

    `run` prints the reuse status for each stage. Pass `--run .narwhal/runs/second` to all later commands for this fleet.

4. Check the recorded reuse status:

    ```bash
    narwhal deploy status --run .narwhal/runs/second
    ```

    `status` prints `passed, reused from run <id>` for each reused stage.

### Reuse on Kubernetes

The controller stores each fleet's run directory on the state volume under the NarwhalFleet UID. Recreating a NarwhalFleet assigns a new UID and run directory. `status.previousRuns` lists earlier run UIDs still retained on the volume.

Each workstation `--run` directory binds to one NarwhalFleet UID. If you recreated the NarwhalFleet, pass a new `--run` path in step 2 and in all later commands.

1. Read the retained run UIDs from the live NarwhalFleet:

    ```bash
    kubectl get narwhalfleets fleet --namespace <namespace> -o jsonpath='{.status.previousRuns}'
    ```

2. Run the deployment with a listed `<uid>` in `--reuse-from`:

    ```bash
    narwhal deploy run --target kubernetes --run .narwhal/runs/<new-name> --reuse-from <uid>
    ```

    `run` writes `<uid>` to `spec.reuseFrom` and prints `<stage>: reuses run <id>'s evidence` for each copied stage. `run` rejects a `--reuse-from` value that conflicts with `spec.reuseFrom` in `narwhal-fleet.yaml`.

The controller retains up to `spec.retainRuns` run directories per namespace (including the current run) and prunes older directories. It never prunes `spec.reuseFrom`. If that directory is missing from the volume, the controller logs a warning and re-measures. See [NarwhalFleet](../reference/configuration/narwhalfleet.md).
