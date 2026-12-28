---
description: Add or remove running engines with narwhal fleet join and remove, and reconcile membership to the fleet file with narwhal fleet reset.
type: guide
---

# Adding and removing engines

Adding or removing an engine changes live router membership without editing the fleet file. The router continues serving requests during the change. When live membership differs from the fleet file, `narwhal fleet status` prints `not in fleet file` or `not a member`.

`narwhal fleet reset` adds missing configured engines and readmits `drained` or `blocked` engines. It keeps running members absent from the fleet file. Update the fleet file and rerun the deployment to make membership changes permanent.

For command options, see [`narwhal fleet`](../reference/cli/fleet.md). For route fields and membership rules, see [Control routes](../reference/http-api/control.md) and [Engine lifecycle and membership](../concepts/engine-lifecycle.md).

## Prerequisites

- The fleet uses `recovery.engine_restart_policy` set to `individual` and defines a complete engine contract. A router under `whole_wave` refuses every join and leave.
- Every engine is active and in placement. The router refuses a join when any engine is out of service. The router refuses a leave when another engine is out of service.
- Run `narwhal fleet` from the fleet file's directory, or pass `--fleet FILE`. On Kubernetes, add `--target kubernetes`.

## Add an engine

### Prepare the engine

Before joining, check these conditions for the new engine:

- The engine and its attestation sidecar run, and the attestation matches the fleet's engine contract. Set the sidecar endpoint in `attestation_url`.
- The router's profiles file contains a profile for the engine. See [Profiling engines](../measure/profiling.md).
- The engine uses a unique `iid`, URL, and `attestation_url`. Use only letters, digits, `.`, `_`, and `-` in `iid`.
- The engine does not belong to a shared-device group.

<a id="send-the-join-request"></a>

### Join the engine

To re-add a configured engine that is not a current member, pass its engine ID:

```bash
narwhal fleet join n3
```

On SSH hosts, `join ENGINE` reads the router fleet file from the run directory and resolves `${VARIABLE}` URLs. Pass `--run RUN` to select another run directory. On Kubernetes, add `--target kubernetes`.

To add an engine absent from the fleet file, write a JSON or YAML entry matching `engines` in the [Router fleet file](../reference/configuration/router-fleet-file.md):

```yaml
iid: n5
url: http://192.0.2.15:8000
attestation_url: http://192.0.2.15:8010/v1/attestation
role: decode
```

Pass the entry file with `--entry`:

```bash
narwhal fleet join --entry n5.yaml
```

`--entry` resolves `${VARIABLE}` URLs from the environment and rejects unresolved variables.

`narwhal fleet join` sends `POST /narwhal/engines` to the primary router and prints `join <engine> at <router>: <outcome>`. The router reloads the profiles file and checks attestation, profiles, and first-token calibration for the expanded set. Next, the router runs readmission checks and KV handoffs between the candidate and a member engine. When all checks pass, the router admits the engine at the next membership generation, and `join` exits with status 0.

When the router refuses the join, live membership stays unchanged. `join` prints the router's reason and each failed check from `join.failures`, then exits with status 1. With a run directory, `join` appends the action to `fleet/actions.jsonl`.

When you join an engine omitted from the fleet file, `narwhal fleet status` prints `not in fleet file`. `narwhal fleet reset` keeps that engine in membership. The standby restores live membership during takeover, and a restart with `recovery.resume` preserves it. A fresh router startup loads only engines from the fleet file. To keep the engine across restarts, add it to the fleet file and [run the deployment again](../deploy/rerun.md).

## Remove an engine

The router drains an engine before removing it from membership. Removal completes once the engine finishes its in-flight requests. A `drained`, `deadline_exceeded`, or `blocked` engine can leave when no other engine is out of service.

To drain `n5` on SSH hosts and wait until it leaves, run:

```bash
narwhal fleet remove n5 --wait
```

Pass `--deadline SECONDS` to set the drain timeout (default `300`, maximum `86400`). Without `--wait`, `remove` returns once the router accepts the request and prints `ok (leaving)` while the engine drains.

On Kubernetes, `narwhal fleet remove` rejects `--wait`. Start removal and monitor progress with `narwhal fleet status`:

```bash
narwhal fleet remove n5 --target kubernetes
narwhal fleet status --target kubernetes
```

`narwhal fleet remove` sends `DELETE /narwhal/engines/<engine>` to the primary router and prints `remove <engine> at <router>: <outcome>`:

| Outcome | Exit status | Meaning |
| --- | :---: | --- |
| `ok` | 0 | The router accepted removal (`200` when already absent, or `202` while draining). |
| `refused` | 1 | The router refused with `404` or `409`, or the engine entered `blocked` during `--wait`. |
| `degraded` | 3 | With `--wait`, the engine reached `deadline_exceeded` before leaving. |
| `failed` | 4 | No router controls the fleet, the router returned `503`, or `--timeout` expired during `--wait`. |

The router refuses removal when the target is the last eligible engine, belongs to a shared-device group, or lowers membership below `min_prefill + min_decode`.

<a id="check-the-membership"></a>

### Stop the engine process

After the engine leaves membership, `narwhal fleet remove` prints the step to stop its process and sidecar. On SSH hosts, stop and remove the engine and sidecar containers on its host. On Kubernetes, remove a standalone engine pod with `kubectl delete pod`. Do not remove a pod owned by NarwhalFleet, because the StatefulSet recreates it and stalls readmission. Edit the NarwhalFleet manifest to stop that pod permanently.

!!! warning

    On SSH hosts, the next deployment restarts every engine and interrupts service.

When the fleet file still lists the removed engine, `remove` warns that `narwhal fleet reset` and the next deployment add it back. To remove an engine permanently, edit the fleet file and [run the deployment again](../deploy/rerun.md).

## Return the fleet to its fleet file

`reset` compares live membership against the fleet file loaded by the routers and takes three actions:

- Readmits every `drained` or `blocked` engine.
- Joins every engine listed in the fleet file and absent from live membership.
- Keeps every member absent from the fleet file.

```bash
narwhal fleet reset
```

`reset` requires the `narwhal deploy run` directory. It uses the fleet file's default run directory, or pass `--run RUN` to select another. On Kubernetes, add `--target kubernetes`.

`reset` prints one line per action and per remaining difference, exiting with status 3 when any difference remains. Wait for any `draining` engine to finish draining, then rerun `reset`. Automatic recovery handles ejected engines.

To remove an engine permanently or keep a joined engine, edit the fleet file and rerun the deployment. See [Rerunning a deployment](../deploy/rerun.md).
