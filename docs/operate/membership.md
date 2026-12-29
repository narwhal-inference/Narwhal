---
description: Add or remove running engines with narwhal fleet join and remove, and reconcile membership to the fleet file with narwhal fleet reset.
type: guide
---

# Adding and removing engines

Use `narwhal fleet join`, `remove`, and `reset` to change engine membership on the primary router (the lease holder). The primary router continues to serve requests while membership changes.

| Task | Command | Effect on live membership |
| --- | --- | --- |
| Add a configured engine | `narwhal fleet join <engine>` | Admits an engine from the router fleet file. |
| Add an unconfigured engine | `narwhal fleet join --entry <file>` | Admits an engine from a standalone YAML or JSON entry. |
| Drain and remove an engine | `narwhal fleet remove <engine>` | Drains in-flight work, then removes the engine from membership. |
| Reconcile to the fleet file | `narwhal fleet reset` | Joins missing configured engines and readmits `drained` or `blocked` members. |

Membership commands do not edit `narwhal-fleet.yaml`. When live membership differs from the fleet file, `narwhal fleet status` prints `not in fleet file` or `not a member`.

For all CLI flags, see [`narwhal fleet`](../reference/cli/fleet.md). For HTTP route schemas and lifecycle states, see [Control routes](../reference/http-api/control.md) and [Engine lifecycle and membership](../concepts/engine-lifecycle.md).

## Prerequisites

- Set `recovery.engine_restart_policy` to `individual`, and deploy with a complete engine contract. Under `whole_wave`, the primary router refuses every join and leave request.
- Before a join, check that every current member engine is `active`. The primary router refuses a join when any engine is out of service.
- Before a removal, check that no *other* member engine is out of service (`draining`, `drained`, `deadline_exceeded`, `validating`, or `blocked`). You can remove an engine that is `drained`, `deadline_exceeded`, or `blocked` when all remaining members are `active`.
- Run commands from the directory containing `narwhal-fleet.yaml`, or pass `--fleet FILE`.
- On Kubernetes, add `--target kubernetes` to every `narwhal fleet` command.

## Add an engine

### Prepare the engine

Check all four conditions for the candidate engine before you send a join request:

- The engine process and its attestation sidecar must be running. The sidecar attestation must match the fleet's engine contract.
- The router's profiles file must contain a profile for the candidate engine. See [Profiling engines](../measure/profiling.md).
- The candidate must have a unique `iid`, `url`, and `attestation_url`. Use only letters, digits, `.`, `_`, and `-` in `iid`.
- The candidate must not belong to a shared-device group.

<a id="send-the-join-request"></a>
<a id="join-the-engine"></a>

### Join a configured engine

Use this procedure when the router fleet file already lists the engine, and current membership omits it.

1. Send the join request with the engine ID (replace `n3` with your engine ID):

    ```bash
    narwhal fleet join n3
    ```

    On SSH hosts, `join` reads the router fleet file from the default deployment run directory and expands `${VARIABLE}` URLs. Pass `--run RUN` to read a different run directory. On Kubernetes, add `--target kubernetes`.

2. Check the command output and exit status.

    On success, `join` prints `join n3 at <router>: ok` and exits with status `0`.

### Join an unconfigured engine

Use this procedure when the router fleet file does not list the engine.

1. Write one YAML or JSON file matching an item in `engines` in the [Router fleet file](../reference/configuration/router-fleet-file.md):

    ```yaml
    iid: n5
    url: http://192.0.2.15:8000
    attestation_url: http://192.0.2.15:8010/v1/attestation
    role: decode
    ```

    You may use `${VARIABLE}` placeholders in `url` and `attestation_url`. `join --entry` expands them from your shell environment and rejects unset variables.

2. Send the join request with `--entry`:

    ```bash
    narwhal fleet join --entry n5.yaml
    ```

    On Kubernetes, add `--target kubernetes`.

3. Check that the command prints `join n5 at <router>: ok` and exits with status `0`.

### How the router processes a join

`narwhal fleet join` sends `POST /narwhal/engines` to the primary router. With a run directory, `join` appends the result to `fleet/actions.jsonl`.

The primary router runs four steps in order:

1. Reloads the profiles file from disk.
2. Checks attestation, profile coverage, and first-token calibration across the expanded engine set.
3. Runs readmission probes and bidirectional KV handoffs between the candidate and an active member.
4. Increments the membership generation and places the new engine into service.

If any step fails, the primary router keeps existing membership unchanged. `join` prints the refusal reason and every failed check from `join.failures`, then exits with status `1`.

### Persistence of unconfigured members

An engine joined with `--entry` remains unconfigured until you add it to `narwhal-fleet.yaml`:

| Event or command | Effect on an unconfigured member |
| --- | --- |
| `narwhal fleet status` | Marks the engine as `not in fleet file` and exits with status `3`. |
| `narwhal fleet reset` | Keeps the engine in live membership. |
| Standby takeover or `recovery.resume` restart | Preserves the engine in live membership. |
| Fresh router start from the fleet file | Drops the engine, because the router loads only configured entries. |

To make the addition permanent:

1. Add the engine to `narwhal-fleet.yaml`.
2. Rerun the deployment. See [Rerunning a deployment](../deploy/rerun.md).

## Remove an engine

The primary router drains an engine before removing it from membership. Removal finishes after all in-flight requests on that engine complete.

The primary router refuses removal in three cases:

- The target is the last eligible engine in the fleet.
- The target belongs to a shared-device group.
- Removing the target drops membership below `min_prefill + min_decode`.

### Drain and remove an engine

On SSH hosts or local fleets (`--target local`):

1. Start removal and wait until the engine leaves (replace `n5` with your engine ID):

    ```bash
    narwhal fleet remove n5 --wait
    ```

    To change the 300-second drain limit, pass `--deadline SECONDS` (maximum `86400`). Without `--wait`, `remove` returns as soon as the primary router accepts the request and prints `ok (leaving)`.

2. Check that the command prints `remove n5 at <router>: ok` and exits with status `0`.

On Kubernetes (`narwhal fleet remove` rejects `--wait` with `--target kubernetes`):

1. Start removal on the cluster:

    ```bash
    narwhal fleet remove n5 --target kubernetes
    ```

2. Poll `narwhal fleet status` until `n5` disappears from the member list:

    ```bash
    narwhal fleet status --target kubernetes
    ```

`narwhal fleet remove` sends `DELETE /narwhal/engines/<engine>` to the primary router and exits with one of four outcomes:

| Outcome | Exit status | Cause |
| --- | :---: | --- |
| `ok` | 0 | The primary router accepted removal (`200` when the engine left immediately, or `202` while it drains). |
| `refused` | 1 | The primary router returned `404` or `409`, or the engine entered `blocked` during `--wait`. |
| `degraded` | 3 | During `--wait`, the engine reached `deadline_exceeded` before leaving. |
| `failed` | 4 | No router holds the lease, the router returned `503`, or `--timeout` expired during `--wait`. |

<a id="check-the-membership"></a>

### Stop the engine process

After the engine leaves membership, `narwhal fleet remove` prints the stop instruction for its host or cluster.

On SSH hosts:

1. Connect to the engine's host.
2. Stop the engine container and its attestation sidecar container.
3. Remove both stopped containers.

On Kubernetes:

- For a standalone pod not owned by NarwhalFleet, run `kubectl delete pod <pod>`.
- Do **not** run `kubectl delete pod` on a pod owned by NarwhalFleet. The StatefulSet recreates the pod immediately and stalls router readmission. Edit the NarwhalFleet manifest instead.

If `narwhal-fleet.yaml` still lists the removed engine, `remove` prints a warning. `narwhal fleet reset` and `narwhal deploy run` add listed engines back. To make the removal permanent:

1. Remove the engine from `narwhal-fleet.yaml`.
2. Rerun the deployment. See [Add or remove an engine on SSH hosts](../deploy/rerun.md#add-or-remove-an-engine-on-ssh-hosts).

## Change membership through the fleet file

On SSH hosts, update `spec.engines.nodes` in `narwhal-fleet.yaml` to add or remove an engine while the fleet continues to serve:

1. Edit `spec.engines.nodes` in `narwhal-fleet.yaml` to add or remove the engine entry.
2. Preview the planned engine changes:

    ```bash
    narwhal deploy plan
    ```

    `plan` prints `Note: Engines: starts <list>, joins <list>, removes <list>, keeps <list>`.

3. Apply the membership change:

    ```bash
    narwhal deploy run
    ```

    On success, `run` keeps the primary router and unchanged engines running in their existing containers.

When only `spec.engines.nodes` changes, `run` updates only the affected engines:

- When you add an engine, `run` starts, profiles, calibrates, and joins only that engine. If the primary router refuses the join, `run` stops, names the failed check, and leaves existing engines serving.
- When you remove an engine, `run` drains and removes it from router membership, then stops its engine container and sidecar.

If you also change another fleet setting (such as `spec.engines.image` or `spec.slo`), `run` executes every stage that the change requires. For stage reuse details, see [Add or remove an engine on SSH hosts](../deploy/rerun.md#add-or-remove-an-engine-on-ssh-hosts).

## Return the fleet to its fleet file

`narwhal fleet reset` reconciles live membership toward the fleet file loaded by the routers:

- Readmits every `drained` or `blocked` member engine.
- Joins every engine present in the fleet file and absent from live membership.
- Leaves unconfigured members running in live membership.

To reconcile the fleet:

1. Run `reset` from the fleet file's directory (requires the `narwhal deploy run` directory, or `--run RUN`):

    ```bash
    narwhal fleet reset
    ```

    On Kubernetes, add `--target kubernetes`.

2. Check the printed lines and exit status:

    - Status `0`: every configured engine is `active` and in membership (`reset` keeps unconfigured members running without failing).
    - Status `3`: at least one configured engine still differs from the fleet file (such as `draining`, `ejected`, or `quarantined`).

3. If an engine is still `draining`, wait for its drain to finish, then run `narwhal fleet reset` again.

Automatic recovery handles ejected engines without operator action.
