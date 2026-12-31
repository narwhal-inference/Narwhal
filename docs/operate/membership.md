---
description: Add or remove running engines with narwhal fleet join and remove, and reconcile membership to the fleet file with narwhal fleet reset.
type: guide
---

# Adding and removing engines

Use `narwhal fleet join`, `remove`, and `reset` to change engine membership on the primary while it continues serving requests:

| Task | Command | Effect on live membership |
| --- | --- | --- |
| Add a configured engine | `narwhal fleet join <engine>` | Admits an engine from the router fleet file. |
| Add an unconfigured engine | `narwhal fleet join --entry <file>` | Admits an engine from a standalone YAML or JSON entry. |
| Drain and remove an engine | `narwhal fleet remove <engine>` | Drains in-flight work, then removes the engine from membership. |
| Cordon engines to warm standby | `narwhal fleet cordon <engine>` | Drains traffic, stops the engine process, and keeps host-RAM weights warm. |
| Restore cordoned engines | `narwhal fleet restore <engine>` | Re-verifies host-RAM weights, restarts the engine, and readmits it. |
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

When a dedicated-GPU engine joins a homogeneous fleet under `engine_contract`, the primary skips reprofiling and full mesh calibration:

- The primary verifies signed attestation against `engine_contract` and clones a measured entry from the saved profiles file in memory.
- The primary validates the saved fleet calibration and checks a single-peer bidirectional KV handoff against `engine.first_token_timeout_s`.
- Before admitting traffic, the role controller compares prefill and decode pressure and places an unpinned switchable engine in the bottlenecked role.
- Standby takeover and `recovery.resume` synthesize elastic member profiles in memory from the homogeneous profile file on read-only mounts.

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

### Automatic scale-in victim selection

Send `POST /narwhal/engines/scale-in` when an autoscaler removes capacity without naming a specific engine:

```bash
curl -s -X POST http://<router>/narwhal/engines/scale-in \
  -H "Authorization: Bearer $NARWHAL_ROUTER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"deadline_s": 300}'
```

The primary selects one unpinned victim engine before starting its drain:

- The primary ranks prefill engines ahead of decode engines by estimated drain horizon and unbacked GPU and local host-memory blocks.
- When live prefill count equals `controller.min_prefill`, the primary flips the lowest-load eligible decode engine to prefill first.
- The primary falls back to unpinned decode engines only when pins, advisory mode, or busy donors block every prefill drain and replacement flip.
- The primary returns HTTP `200` when the victim leaves immediately, HTTP `202` while draining, or HTTP `409` when no engine qualifies.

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

Enable `spec.engines.warmStandby` in `narwhal-fleet.yaml` to cache verified checkpoint shards in host RAM while cordoned engines release GPU memory. During `discover`, Narwhal checks per-node `MemAvailable` and `tmpfs` capacity against all engines placed on that node. It refuses to pin shards when free host RAM would fall below `minHostRamReserveGib`.

On Kubernetes, the controller mounts a pod-scoped memory-backed `emptyDir` volume with `sizeLimit` at `/narwhal-warm-standby`, or a node-scoped `hostPath` directory when `tmpfsPath` is set. On SSH hosts, `discover` stages verified read-only shards into `<tmpfsPath>/model` and writes `<tmpfsPath>/manifest.json`. See [Engines and model](../reference/configuration/engines.md#warm-standby).

### Cordon engines

Select target engines by engine ID, `--node`, or `--group` (which matches a node group or rack prefix):

```bash
narwhal fleet cordon n2 --fleet narwhal-fleet.yaml --run runs/fleet
```

On Kubernetes, pass `--target kubernetes`:

```bash
narwhal fleet cordon --node gpu-b --target kubernetes
```

`cordon` drains every selected engine through `Leaving` and `Draining` with zero dropped streams, then stops the engine and sidecar processes to free GPU memory. It keeps the host-RAM checkpoint cache and saved profiles intact and records cordoned metadata under `fleet/cordoned.json`.

### Restore cordoned engines

Restore cordoned engines by engine ID, `--node`, `--group`, or `--all`:

```bash
narwhal fleet restore --all --fleet narwhal-fleet.yaml --run runs/fleet
```

On SSH hosts and Kubernetes nodes with `tmpfsPath`, `restore` re-hashes the host-RAM checkpoint directory against the pinned `model_tree_sha256` digest before startup and refuses any engine whose cache is tampered, missing, or evicted. On Kubernetes pods using pod-scoped `emptyDir`, deleting a cordoned pod clears its `emptyDir` volume; when `restore` recreates the selected pod, the `checkpoint` init container copies shards from `/model` into `/narwhal-warm-standby/model`, verifies `model_tree_sha256`, and writes `manifest.json` before the engine loads weights from `/narwhal-warm-standby/model`. `restore` starts only the selected cordoned engines, completes startup verification and live attestation, and readmits them to placement. When the hardware fingerprint and checkpoint digest match the saved run, `restore` skips `profile` and `calibrate`.

## Autoscale swing engines

Enable `spec.autoscaling` to reconcile active swing engines against live `P0` and `P1` demand while excluding `P2` background traffic. Every scaling decision enforces `minEngines`, `maxEngines`, and the `controller.minPrefill + controller.minDecode` role floor.

### Reconciliation modes

The autoscaler selects an actuation path from `spec.engines.warmStandby`:

| Mode | Triggered when | Scale-in action | Scale-out action |
| --- | --- | --- | --- |
| `warmStandby` | `spec.engines.warmStandby.enabled` is `true` | Drains and cordons an idle swing engine to 0 MiB GPU memory after `scaleDownStabilizationS`. | Verifies the cached checkpoint digest, restarts the cordoned engine from host RAM, and joins it. |
| `statefulSet` | `warmStandby` is off on Kubernetes | Drains the highest-ordinal unpinned swing pod, removes it from membership, and decrements `StatefulSet` `spec.replicas`. | Increments an unpinned swing `StatefulSet` `spec.replicas` and joins the new pod without `discover`, `profile`, or `preflight` Jobs. |

On SSH fleets, the async SSH autoscaler applies the same demand policy through host-RAM cordon and restore.

### Failover safety during scaling

Before starting a drain or join, the autoscaler records the active `narwhal-router` Lease holder, target engine, and router membership generation in `fleet/autoscaling-state.json`. If the primary router restarts or loses Lease `narwhal-router` mid-scale, the next poll switches to the new Lease holder. The autoscaler compares the preserved membership generation and finishes or clears the transition without leaving draining or joining engines stranded.
