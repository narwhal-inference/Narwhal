---
description: Reconcile NarwhalFleet resources using gate Jobs, Lease fencing, fleet request annotations, exports, and a persistent state volume.
type: concept
---

# Kubernetes controller

When a NarwhalFleet changes, the controller runs a reconcile pass, executes due stage checks as gate Jobs, and writes progress and outcomes to `status`. See [Deploying to Kubernetes](../deploy/kubernetes.md) for deployment steps and [NarwhalFleet status](../reference/configuration/status.md) for status fields.

The chart deploys the controller as a single-replica pod (`replicas: 1`, `Recreate` strategy). It reconciles the NarwhalFleet in its namespace by running the Kubernetes [stage graph](deployment-stages.md), the same engine behind `narwhal deploy run`. Run directories live on the persistent state volume, and status updates report progress back to the resource.

## One update through the controller

Editing `spec` on a deployed fleet triggers five steps:

1. **Event.** The edit increments `metadata.generation`, and the informer queues a reconcile pass.
2. **Pass.** The reconcile loop runs deploy checks and the stage graph (see [Reconcile passes](#reconcile-passes)).
3. **Stages.** The stage graph compares edited inputs against the run record on the state volume. Unchanged stages keep their results, and changed stages rerun.
4. **Gate Job.** Each running stage spawns a Job per check. The controller places inputs in a ConfigMap, the Job runs the check and prints returned files to its log, and the controller verifies those files against the log's manifest. See [Gate Jobs](#gate-jobs).
5. **Status.** As each stage reports work, the controller updates `status.stage`, `status.stages`, and the stage condition. Once the pass finishes, it updates `Ready`, `Reconciling`, and `Stalled`, setting `observedGeneration` to the generation the pass started from (passes that retry before running stages keep the previous `observedGeneration`).

Once every stage up to `spec.until` passes, the controller stays idle until the next event. See [Controller fencing](#controller-fencing) for what happens if the controller loses its Lease mid-pass.

## Reconcile passes

An informer watches NarwhalFleet objects in the namespace and queues a pass on four events:

- Fleet creation or deletion.
- A `metadata.generation` change from editing `spec`.
- A `requested-at` annotation change (set by `narwhal deploy run --target kubernetes` to trigger a pass without editing `spec`).
- The 60-second resync timer, which catches external changes such as an unready engine node.

The reconcile loop runs one pass at a time in this order:

1. If `spec.stopped` is true, delete fleet workloads and report the fleet stopped (volumes remain).
2. Run deploy checks. A failed check stalls the fleet before creating anything.
3. Prune older fleet run directories down to `spec.retainRuns`.
4. Create any controller-generated Secrets requested by the fleet.
5. Run the stage graph up to `spec.until`.

Step 2 rejects a fleet if:

- Its name isn't `fleet` (the only allowed name per namespace).
- The installed custom resource definition (CRD) doesn't match this controller's schema.
- The chart's admission policy or denying binding is missing.
- Any fleet input is invalid, or `spec.engines.resources.runtimeClassName` isn't allowed by chart values.
- `spec.routers` modifies storage on the existing router StatefulSet.

Each pass ends in one of five outcomes:

- **Passed**: Every stage through `spec.until` succeeded. The controller waits for the next event.
- **Stalled**: A deploy check refused the fleet, a stage failed, timed out, or rejected a key/input, the generated-Secret policy is missing, or a generated Secret doesn't have valid contents or fleet ownership.
- **Retrying**: The pass was interrupted or raised an error, so the controller requeues with rate limiting.
- **Stopped**: `spec.stopped` is true and workloads were deleted.
- **Interrupted by an edit**: A concurrent fleet edit halted the pass. The fleet stays unready while a new pass starts for the new generation.

Failed or timed-out stages and refused keys wait for an edit. The controller writes failed stages to `controller-stall.json` in the run directory and repeats the stall without rerunning stages until `metadata.generation` or `requested-at` changes. All other stalls re-evaluate on the next pass, clearing within 60 seconds once fixed.

Progress updates happen whenever a stage announces work, and outcomes write to fleet conditions at pass end. See [NarwhalFleet status](../reference/configuration/status.md) for condition definitions and [Kubernetes fleets](../troubleshooting/kubernetes.md) for stall recovery.

### An edit during a pass

If the fleet changes mid-pass, the controller compares the new input digests against the running pass. It cancels stages invalidated by changed inputs, lets already-running instances in other stages finish, and stops before the next stage instance. The pass also stops at the next stage instance if the edit affects no stages or fails validation. Setting `spec.stopped` or deleting the fleet cancels every running stage. See [Deployment stages](../reference/stages.md) for input-to-stage mappings.

### Engine nodes

At the start of each pass, the controller reads every engine's node status and asks the lease-holding router which engines are excluded. A fleet whose stages all passed still reports not Ready if any engine node isn't Ready or any engine is excluded. Node losses and recoveries are logged.

## Gate Jobs

Each check in the Kubernetes stage graph runs in-cluster as a Job called a gate. A gate executes one command (pinned to one node when node-scoped) and returns files to the controller.

- **Inputs**: The controller packs input files into a ConfigMap named after the Job. `python -m narwhal.deployment.kubernetes_gate` unpacks them before running the command.
- **Returned files**: The wrapper prints each file to stdout as a `narwhal-file-gz` line, followed by a `narwhal-manifest` line carrying SHA-256 digests and sizes. The controller verifies every file against that manifest and rejects mismatches.
- **Kept output**: Gates also store outputs and exit status under `jobs/<job name>` in the stage attempt directory on the state volume.
- **Time limit**: Each Job sets `activeDeadlineSeconds` from its stage timeout, or its gate-kind default if unset.
- **Retries**: Jobs set `backoffLimit: 0` so failed gates don't retry automatically. Kubernetes still replaces pods evicted by disruptions.
- **Name**: Job names hash the fleet UID, stage, instance, attempt, and index alongside the gate kind, so later attempts never reuse names.

The controller records each created Job's name and UID. After a restart, a new controller pod adopts live Jobs whose UID and spec digest match the record, allowing long gates to survive restarts. Mismatched or unrecorded fleet-owned Jobs are deleted and recreated. If a fleet-owned Job has a different UID from the record, the attempt fails and the next attempt deletes it. It never deletes Jobs it doesn't own. Conflicts with other Jobs fail the stage and name the conflicting Job.

Failed or timed-out gate Jobs fail their stage. If failure came from pod disruption or an unready node, the pass is interrupted and retried later. Passing attempts delete their Jobs.

See [Module commands](../reference/cli/modules.md) for wrapper flags.

## Controller fencing

The controller acts only while holding a Kubernetes Lease named `controller.<API group>` in its namespace, separate from the router pair's Lease ([Router lease and failover](router-failover.md)).

The Lease has a 15-second duration. The controller renews it every 2 seconds and treats it as valid for 10 seconds after the last renewal, leaving a 5-second buffer before another pod can acquire it. Two checks stop a controller that lost the Lease:

- The API client rejects every non-`GET` request without a valid Lease and exits.
- A watchdog checks the Lease every 0.5 seconds and exits on loss.

Exiting leaves Jobs running. The restarted pod waits for the Lease and adopts live Jobs from the interrupted pass.

If a pass makes zero progress for 600 seconds, the controller stops renewing the Lease and exits once it expires. Stages report progress as they work.

## Fleet requests and exports

Workstation commands (`narwhal fleet` and export commands) write request annotations onto the NarwhalFleet, and the controller posts responses to `status`. Each request carries a nonce matching its response.

For fleet requests, the controller runs `status`, `drain`, `readmit`, `join`, `remove`, `restart`, or `reset` against the routers and pods. It records each result in `status.fleetRequests`. For mutating actions (`drain`, `readmit`, `join`, `remove`, `restart`, `reset`), the controller also appends to the run directory's action log. See [Draining and readmitting engines](../operate/drain.md), [Restarting engines](../operate/restart-engines.md), and [Adding and removing engines](../operate/membership.md).

For exports, the controller copies the run record and missing finished attempts into ConfigMaps owned by an export Job. The Job logs those ConfigMaps without mounting the state volume. The controller writes the Job name to `status.exports`, then records the log's SHA-256 digest and byte size on completion so the workstation can verify both. See [Collecting diagnostics](../operate/diagnostics.md).

Both request types share four limits:

- Only one request of each kind runs at a time. Duplicates return `a fleet request is running; retry` or `an export is running; retry`.
- At most one request of each kind starts every 5 seconds.
- `status` retains the last 4 responses per kind.
- Fleets without a run record reject both.

If the controller restarts mid-`drain`, `readmit`, `join`, `remove`, `restart`, or `reset`, it reports an unknown outcome. Check `narwhal fleet status` before retrying.

## State volume

The controller mounts `state.claimName` at `/narwhal-state` (or `directEngines.stateClaim` when `directEngines` is set). The volume persists state across controller restarts:

- **`runs/<namespace>/<fleet UID>`**: Each fleet's run directory, holding its run record and attempt evidence. Using the UID ensures deleting and recreating a fleet starts fresh.
- **`deploy/<run ID>`**: Each run's work tree.

Passes read the run record to reuse valid stages after restarts. The controller keeps the active fleet's directory, `spec.reuseFrom`, and the newest `spec.retainRuns` minus one older directories, deleting older ones after a Job empties each work tree. `status.previousRuns` lists UIDs eligible for `spec.reuseFrom`. See [Rerunning a deployment](../deploy/rerun.md).

At startup, the controller checks its mount table for the NFS export behind the state volume and refuses any model volume pointing to the same export. See [Helm chart installation](../deploy/helm-chart.md) and [Helm chart values](../reference/configuration/helm-values.md).
