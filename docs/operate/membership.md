---
description: Add or remove running engines with narwhal fleet join and remove, and reconcile membership to the fleet file with narwhal fleet reset.
type: guide
---

# Adding and removing engines

Use `narwhal fleet` commands to change engine membership on the primary router while it serves requests:

| Task | Command | Effect on live membership |
| --- | --- | --- |
| Add a configured engine | `narwhal fleet join <engine>` | Admits an engine from the router fleet file. |
| Add an unconfigured engine | `narwhal fleet join --entry <file>` | Admits an engine from a standalone YAML or JSON entry. |
| Drain and remove an engine | `narwhal fleet remove <engine>` | Drains active requests, then removes the engine from membership. |
| Cordon engines to warm standby | `narwhal fleet cordon <engine>` | Drains active requests, stops the engine, and keeps the host-RAM cache. |
| Restore cordoned engines | `narwhal fleet restore <engine>` | Checks the host-RAM cache, starts the engine, and returns it to placement. |
| Autoscale unpinned SSH engines | `narwhal fleet autoscale` | Adds or cordons unpinned SSH engines based on router demand. |
| Reconcile to the fleet file | `narwhal fleet reset` | Joins missing configured engines and readmits `drained` or `blocked` members. |

These commands update live membership without editing `narwhal-fleet.yaml`. When live membership differs from `narwhal-fleet.yaml`, `narwhal fleet status` reports `not in fleet file` or `not a member`.

For CLI flags, see [`narwhal fleet`](../reference/cli/fleet.md). For HTTP route schemas and lifecycle states, see [Control routes](../reference/http-api/control.md) and [Engine lifecycle and membership](../concepts/engine-lifecycle.md).

## Prerequisites

- `recovery.engine_restart_policy` set to `individual`, with a complete `engine_contract`. Under `whole_wave`, the primary refuses every join and removal.
- For `join`, every current member engine must be `active`.
- For `remove`, every *other* member engine must be `active` (none in `draining`, `drained`, `deadline_exceeded`, `validating`, or `blocked`). You can remove an engine that is `drained`, `deadline_exceeded`, or `blocked` when all remaining members are `active`.
- Pass `--fleet FILE` when outside the fleet directory, and pass `--target kubernetes` for membership changes on Kubernetes. See [Commands and routes](index.md#commands-and-routes).

## Add an engine

### Prepare the engine

Check four conditions on the candidate engine before running `join`:

- The engine process and its attestation sidecar are running, and sidecar attestation matches the fleet's engine contract.
- The router's profiles file includes a profile for the candidate (see [Profiling engines](../measure/profiling.md)). In homogeneous fleets with an `engine_contract`, the primary clones the fleet profile in memory for dedicated-GPU candidates.
- The candidate uses a unique `iid`, `url`, and `attestation_url`. Use only letters, digits, `.`, `_`, and `-` in `iid`.
- The candidate does not belong to a shared-device group.

<a id="send-the-join-request"></a>
<a id="join-the-engine"></a>

### Join a configured engine

Join an engine that the router fleet file already lists when live membership omits it:

1. Send the join request with the engine ID (replace `n3` with your engine ID):

    ```bash
    narwhal fleet join n3
    ```

    On SSH hosts, `join` reads the router fleet file from the run directory (or `--run RUN`) and expands `${VARIABLE}` URLs.

2. Check that `join` prints `join n3 at <router>: ok` and exits with status `0`.

### Join an unconfigured engine

Join an engine that the router fleet file does not list:

1. Write a YAML or JSON file matching one entry under `engines` in the [Router fleet file](../reference/configuration/router-fleet-file.md):

    ```yaml
    iid: n5
    url: http://192.0.2.15:8000
    attestation_url: http://192.0.2.15:8010/v1/attestation
    role: decode
    ```

    `join --entry` expands `${VARIABLE}` placeholders in `url` and `attestation_url` from your shell environment and rejects unset variables.

2. Send the join request with `--entry`:

    ```bash
    narwhal fleet join --entry n5.yaml
    ```

3. Check that `join` prints `join n5 at <router>: ok` and exits with status `0`.

### How the router processes a join

`narwhal fleet join` sends `POST /narwhal/engines` to the primary and appends the action to `fleet/actions.jsonl` when a run directory is present.

The primary executes four steps in order:

1. Reloads the profiles file from disk.
2. Checks attestation, profile coverage, and first-token calibration across the expanded engine set.
3. Runs readmission probes and bidirectional KV handoffs between the candidate and an active member.
4. Increments the membership generation and places the new engine into service.

If any step fails, the primary leaves live membership unchanged. `join` prints the refusal reason and every failed check from `join.failures`, then exits with status `1`.

### Elastic homogeneous joins

When a dedicated-GPU engine joins a fleet where all engines share the same hardware and `engine_contract`, the primary router skips `profile` and full-fleet `calibrate`:

- The primary router checks the signed attestation against `engine_contract`. It copies a measured profile from the saved profiles file in memory.
- The primary router checks the saved calibration file. It runs one KV transfer test in both directions with an active peer within `engine.first_token_timeout_s`.
- Before the new engine receives requests, the role controller compares prefill and decode load and assigns an unpinned engine to the busier role.
- During failover or `--resume` startup, the router rebuilds profiles for added engines in memory from the read-only profiles file.

### Persistence of unconfigured members

An engine joined with `--entry` stays unconfigured until you add it to `narwhal-fleet.yaml`:

| Event or command | Effect on an unconfigured member |
| --- | --- |
| `narwhal fleet status` | Reports `not in fleet file` and exits with status `3`. |
| `narwhal fleet reset` | Leaves the engine in live membership. |
| Standby takeover or `recovery.resume` restart | Preserves the engine in live membership. |
| Fresh router start from the fleet file | Drops the engine because the router loads only configured entries. |

Add the engine to `narwhal-fleet.yaml` and rerun the deployment to keep it across fresh router starts. See [Change membership through the fleet file](#change-membership-through-the-fleet-file) and [Rerunning a deployment](../deploy/rerun.md).

## Remove an engine

The primary drains in-flight requests from an engine before removing it from membership. It refuses removal in three cases:

- The target is the last eligible engine in the fleet.
- The target belongs to a shared-device group.
- Removing the target drops membership below `min_prefill + min_decode`.

<a id="automatic-scale-in-victim-selection"></a>

### Automatic scale-in selection

Send `POST /narwhal/engines/scale-in` to drain one unpinned engine without naming an engine ID:

```bash
curl -s -X POST http://<router>/narwhal/engines/scale-in \
  -H "Authorization: Bearer $NARWHAL_ROUTER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"deadline_s": 300}'
```

The primary router selects one unpinned engine to drain:

- It prefers prefill engines with the shortest estimated drain time and the fewest cached KV blocks in GPU or host memory.
- If the fleet is at `controller.min_prefill`, the router first switches the least-busy unpinned decode engine to prefill.
- If no decode engine can switch to prefill, the router selects an unpinned decode engine instead.
- The router returns HTTP `200` if removal finishes immediately, HTTP `202` while the engine drains, or HTTP `409` if no engine qualifies.

### Drain and remove an engine

1. Drain and remove the engine (replace `n5` with your engine ID):

    ```bash
    narwhal fleet remove n5 --wait
    ```

    On Kubernetes:

    ```bash
    narwhal fleet remove n5 --wait --target kubernetes
    ```

    Pass `--deadline SECONDS` (maximum `86400`) to override the 300-second drain limit. Without `--wait`, `remove` returns as soon as the primary accepts the request and prints `ok (leaving)`.

2. Check that `remove` prints `remove n5 at <router>: ok` and exits with status `0`.

`narwhal fleet remove` sends `DELETE /narwhal/engines/<engine>` to the primary and exits with one of four outcomes:

| Outcome | Exit status | Cause |
| --- | :---: | --- |
| `ok` | 0 | The primary accepted removal (`200` when the engine left immediately, or `202` while it drains). |
| `refused` | 1 | The primary returned `404` or `409`, or the engine entered `blocked` during `--wait`. |
| `degraded` | 3 | During `--wait`, the engine reached `deadline_exceeded` before leaving. |
| `failed` | 4 | No router holds the lease, the primary returned `503`, or `--timeout` expired during `--wait`. |

<a id="check-the-membership"></a>

### Stop the engine process

After the engine leaves membership, `narwhal fleet remove` prints the stop instruction for its host or cluster.

On SSH hosts:

1. Connect to the engine host.
2. Stop the engine container and its attestation sidecar container.
3. Remove both stopped containers.

On Kubernetes:

- For a standalone pod not owned by NarwhalFleet, run `kubectl delete pod <pod>`.
- Do **not** run `kubectl delete pod` on a pod owned by NarwhalFleet. The StatefulSet recreates the pod immediately and stalls router readmission. Edit the NarwhalFleet manifest instead.

If `narwhal-fleet.yaml` still lists the removed engine, `remove` warns that `narwhal fleet reset` and `narwhal deploy run` will re-add it. Remove the engine from `narwhal-fleet.yaml` and rerun the deployment to make the removal permanent (see [Change membership through the fleet file](#change-membership-through-the-fleet-file)).

## Change membership through the fleet file

On SSH hosts, edit `spec.engines.nodes` in `narwhal-fleet.yaml` to add or remove engines persistently without interrupting active traffic:

1. Add or remove the engine entry under `spec.engines.nodes` in `narwhal-fleet.yaml`.
2. Preview the planned engine changes:

    ```bash
    narwhal deploy plan
    ```

    `plan` prints `Note: Engines: starts <list>, joins <list>, removes <list>, keeps <list>`.

3. Apply the change:

    ```bash
    narwhal deploy run
    ```

When only `spec.engines.nodes` changes, `run` keeps the primary and unchanged engines running while it profiles and joins added engines or drains, removes, and stops removed engines. For stage reuse rules and combined edits (such as `spec.engines.image` or `spec.slo`), see [Add or remove an engine on SSH hosts](../deploy/rerun.md#add-or-remove-an-engine-on-ssh-hosts).

## Return the fleet to its fleet file

`narwhal fleet reset` reconciles live membership toward the fleet file loaded by the routers:

- Readmits every `drained` or `blocked` member engine.
- Joins every configured engine missing from live membership.
- Leaves unconfigured members running in live membership.

To reconcile the fleet:

1. Run `reset` from your fleet directory (requires the `narwhal deploy run` directory, or `--run RUN`):

    ```bash
    narwhal fleet reset
    ```

2. Check the output and exit status:

    - Status `0`: every configured engine is `active` and in membership (`reset` keeps unconfigured members running without failing).
    - Status `3`: at least one configured engine still differs from the fleet file (such as `draining`, `ejected`, or `quarantined`).

3. If an engine is still `draining`, wait for its drain to finish and run `narwhal fleet reset` again.

The primary recovers ejected engines automatically without operator action.

## Cordon and restore with warm standby

When `spec.engines.warmStandby.enabled` is `true`, you can stop idle engines to free GPU memory and keep model files cached in host RAM. For manifest setup and free-RAM checks, see [Keep checkpoints warm in host RAM](../deploy/kubernetes.md#keep-checkpoints-warm-in-host-ram) and [Engines and model](../reference/configuration/engines.md#warm-standby).

### Cordon engines

1. Run `narwhal fleet cordon` with an engine ID, `--node`, or `--group`:

    ```bash
    narwhal fleet cordon n2 --fleet narwhal-fleet.yaml --run runs/fleet
    ```

    On Kubernetes, add `--target kubernetes`:

    ```bash
    narwhal fleet cordon --node gpu-b --target kubernetes
    ```

2. Wait for `cordon` to finish and exit with status `0`.

`cordon` drains active requests from each selected engine. It then stops the engine and sidecar processes to free GPU memory. The cached checkpoint in host RAM and the saved profiles remain on disk, and `cordon` records the stopped engines in `fleet/cordoned.json`.

### Restore cordoned engines

1. Run `narwhal fleet restore` with an engine ID, `--node`, `--group`, or `--all`:

    ```bash
    narwhal fleet restore --all --fleet narwhal-fleet.yaml --run runs/fleet
    ```

    On Kubernetes, add `--target kubernetes`.

2. Check that `restore` exits with status `0` and returns each selected engine to `active` in `narwhal fleet status`.

Before startup on `tmpfsPath` mounts, `restore` checks the SHA-256 digest of every cached file against `model_tree_sha256`. It refuses to start an engine if any cached file is missing or changed. On Kubernetes pods that use `emptyDir`, `restore` creates the pod again, and the `checkpoint` init container copies and checks `/model` in `/narwhal-warm-standby/model`.

`restore` starts only the selected engines, checks their attestations, and returns them to placement. If the hardware and checkpoint digest match the saved run, `restore` reuses the saved profiles and calibration.

<a id="autoscale-swing-engines"></a>

## Autoscale unpinned engines

Set `spec.autoscaling.enabled` to `true` to add or remove unpinned engines based on `P0` and `P1` demand. The autoscaler ignores `P2` background requests. Every change keeps the active engine count between `minEngines` and `maxEngines`, and at or above `controller.minPrefill` plus `controller.minDecode`.

### Scaling modes

On Kubernetes, the controller adjusts fleet size automatically and writes the current state to `status.autoscaling`:

| Mode | Condition | When demand drops | When demand rises |
| --- | --- | --- | --- |
| `warmStandby` | `spec.engines.warmStandby.enabled` is `true` | Drains and cordons one unpinned engine after `scaleDownStabilizationS`. | Checks the host-RAM cache, starts one cordoned engine, and joins it. |
| `statefulSet` | `warmStandby` is off on Kubernetes | Drains the highest-ordinal unpinned pod, removes it, and reduces `StatefulSet` `spec.replicas` by 1. | Increases `StatefulSet` `spec.replicas` by 1 and joins the new pod without gate Jobs. |

On SSH hosts, set `spec.engines.warmStandby.enabled` to `true` and run [`narwhal fleet autoscale`](../reference/cli/fleet.md#narwhal-fleet-autoscale):

```bash
narwhal fleet autoscale --fleet narwhal-fleet.yaml --run runs/fleet
```

Add `--once` to run one check and exit.

### Router failover during scaling

Before the autoscaler drains or joins an engine, it writes the primary router name, target engine ID, and membership generation to `fleet/autoscaling-state.json`. If the primary router restarts or loses the `narwhal-router` Lease during the change, the next check connects to the new primary router. The autoscaler compares the saved membership generation and finishes or clears the step.
