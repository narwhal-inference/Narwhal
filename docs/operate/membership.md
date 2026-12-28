---
description: Add or remove running engines with narwhal fleet join and remove, and reconcile membership to the fleet file with narwhal fleet reset.
type: guide
---

# Adding and removing engines

Adding or removing an engine modifies the running fleet without changing its configuration file. The router keeps serving during the change. Until the fleet file and membership agree, `narwhal fleet status` reports `not in fleet file` or `not a member`.

`narwhal fleet reset` adds missing configured engines and readmits engines in the `drained` or `blocked` state. It does not remove engines absent from the fleet file. Update the fleet file and rerun the deployment to persist membership changes.

For command options, see [`narwhal fleet`](../reference/cli/fleet.md). For route fields and membership checks, see [Control routes](../reference/http-api/control.md) and [Engine lifecycle and membership](../concepts/engine-lifecycle.md).

## Prerequisites

- The fleet runs with `recovery.engine_restart_policy` set to `individual` and has a complete engine contract. A router with the `whole_wave` policy refuses every join and leave.
- No engine is draining, drained, past its drain deadline, validating, or blocked. The router refuses a join while any engine is out of service, and a leave while another engine is out of service.
- Run `narwhal fleet` commands from the fleet file's directory, or pass `--fleet FILE`. On Kubernetes, add `--target kubernetes`.

## Add an engine

### Prepare the engine

Before the request, the new engine must meet these conditions:

- The engine and its attestation sidecar must be running, and the attestation must match the fleet's engine contract. The entry sets the sidecar in `attestation_url`.
- The router's profiles file has a profile for the engine. See [Profiling engines](../measure/profiling.md).
- The engine has its own `iid`, URL, and `attestation_url`. The `iid` can contain only letters, digits, `.`, `_`, and `-`.
- The engine isn't part of a shared-device group.

<a id="send-the-join-request"></a>

### Join the engine

To re-add an engine already listed in the router fleet file that current membership lacks, pass its engine ID:

```bash
narwhal fleet join n3
```

On SSH hosts, `join ENGINE` reads the router fleet file from the deployment run directory and resolves `${VARIABLE}` URLs. Pass `--run RUN` to select another run directory. On Kubernetes, add `--target kubernetes`.

To add an unconfigured engine, write one JSON or YAML entry matching `engines` in the [Router fleet file](../reference/configuration/router-fleet-file.md):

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

`--entry` resolves `${VARIABLE}` URLs from the environment and rejects any variable that does not resolve.

`narwhal fleet join` sends `POST /narwhal/engines` to the lease-holding router and prints `join <engine> at <router>: <outcome>`. The router reloads the profiles file and checks attestation, profiles, and first-token calibration for the expanded engine set. It then runs readmission checks and KV handoffs between the candidate and a member engine. When every check passes, the router adds the engine at the next membership generation, and `join` exits with status 0.

If the router refuses the join, existing membership stays unchanged. `join` prints the router's reason and each failed check from `join.failures`, then exits with status 1. With a run directory, `join` appends the action to `fleet/actions.jsonl`.

When you join an engine that the fleet file omits, `narwhal fleet status` marks it `not in fleet file`. `narwhal fleet reset` keeps it in membership. The standby restores membership during takeover, and a restart with `recovery.resume` preserves it. A router starting fresh from the fleet file loads only configured engines. To persist the change, add the engine to the fleet file and [run the deployment again](../deploy/rerun.md).

## Remove an engine

The router drains an engine before removing it from membership. Removal finishes once the engine's in-flight requests complete. An engine that is already drained, past its deadline, or blocked can leave when no other engine is out of service.

To drain and remove `n5` on SSH hosts and wait until it leaves, run:

```bash
narwhal fleet remove n5 --wait
```

`--deadline SECONDS` sets the drain timeout in seconds, up to `86400`, with a default of `300`. Without `--wait`, `remove` returns once the router accepts the request and prints `ok (leaving)` while the engine drains.

On Kubernetes, `--wait` is not supported, so start the removal and follow it with `narwhal fleet status`:

```bash
narwhal fleet remove n5 --target kubernetes
narwhal fleet status --target kubernetes
```

`narwhal fleet remove` sends `DELETE /narwhal/engines/<engine>` to the lease-holding router and prints `remove <engine> at <router>: <outcome>`:

| Outcome | Exit status | Meaning |
| --- | :---: | --- |
| `ok` | 0 | The router accepted the removal (`200` when already left, or `202` while draining). |
| `refused` | 1 | The router refused with `404` or `409`, or the engine entered `blocked` during `--wait`. |
| `degraded` | 3 | With `--wait`, the engine reached `deadline_exceeded` before leaving. |
| `failed` | 4 | No router controls the fleet, the router returned `503`, or `--timeout` expired during `--wait`. |

The router refuses removal if the target is the last eligible engine, belongs to a shared-device group, or drops membership below `min_prefill + min_decode`.

<a id="check-the-membership"></a>

### Stop the engine process

Once the engine leaves membership, `narwhal fleet remove` prints the step that stops its process and sidecar. On SSH hosts, stop and remove the engine and sidecar containers on its host. On Kubernetes, delete a standalone engine pod with `kubectl delete pod`. Do not delete a pod owned by NarwhalFleet, because the StatefulSet recreates it and stalls router readmission. Update NarwhalFleet to stop it permanently.

!!! warning

    On SSH hosts, the next deployment restarts every engine and interrupts service.

If the fleet file still lists the removed engine, `remove` warns that `narwhal fleet reset` and the next deployment add it back. To remove an engine permanently, delete it from the fleet file and [run the deployment again](../deploy/rerun.md).

## Return the fleet to its fleet file

`reset` compares live membership against the fleet file loaded by the routers and:

- Readmits every `drained` or `blocked` engine.
- Joins every engine present in the fleet file but missing from membership.
- Keeps any member absent from the fleet file.

```bash
narwhal fleet reset
```

`reset` needs the `narwhal deploy run` directory. It finds the fleet file's default run directory automatically, and `--run RUN` selects another. On Kubernetes, add `--target kubernetes`.

`reset` prints one line per change and per engine still differing from the fleet file, exiting with status 3 if any difference remains. Wait for any `draining` engine to finish draining, then rerun `reset`. Automatic recovery handles ejected engines.

To remove an engine permanently, or to keep a joined engine, change the fleet file and run the deployment again. See [Rerunning a deployment](../deploy/rerun.md).
