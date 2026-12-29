---
description: Reconcile NarwhalFleet resources using gate Jobs, Lease fencing, fleet request annotations, exports, and a persistent state volume.
type: concept
---

# Kubernetes controller

When a NarwhalFleet resource changes, the controller runs a reconcile pass, executes stage checks as gate Jobs, and writes progress to `status`. For deployment steps, see [Deploying to Kubernetes](../deploy/kubernetes.md). For status fields, see [NarwhalFleet status](../reference/configuration/status.md).

The Helm chart runs a single controller pod (`replicas: 1`, `Recreate` strategy) backed by a persistent state volume. The controller reconciles the NarwhalFleet in its namespace through the Kubernetes [stage graph](deployment-stages.md), using run directories persisted on the state volume across pod restarts.

## One update through the controller

Editing `spec` on a deployed NarwhalFleet runs five steps in order:

1. Kubernetes increments `metadata.generation`, and the controller's informer queues a reconcile pass.
2. The controller runs pre-pass checks and starts the [reconcile pass](#reconcile-passes).
3. The stage runner compares input digests against `run.json` on the state volume and skips unchanged stages.
4. Each running stage creates one [gate Job](#gate-jobs) per check and verifies the returned files against the Job's SHA-256 manifest.
5. As stages progress, the controller updates `status.stage`, `status.stages`, and the active stage condition. When the pass finishes, the controller updates `Ready`, `Reconciling`, `Stalled`, and sets `observedGeneration` to the generation that started the pass. Passes that retry before executing any stage keep the previous `observedGeneration`.

Once every stage through `spec.until` passes, the controller waits idle for the next trigger. See [Controller fencing](#controller-fencing) for Lease loss handling during a pass.

## Reconcile passes

The informer watches NarwhalFleet objects in its namespace and queues a pass on four triggers:

- Creation or deletion of the NarwhalFleet resource.
- A `metadata.generation` increment after a `spec` edit.
- A change to the `requested-at` annotation (set by `narwhal deploy run --target kubernetes` to rerun without editing `spec`).
- A 60-second periodic resync timer that picks up cluster changes such as an unready engine node.

The reconcile loop runs one pass at a time through five steps:

1. When `spec.stopped` is `true`, delete fleet workloads, keep persistent volumes, and mark the fleet `Stopped`.
2. Run pre-pass checks. Any rejection stalls the fleet before the controller creates workloads.
3. Prune expired run directories down to `spec.retainRuns`.
4. Create any missing controller-generated Secrets configured by the fleet.
5. Execute the stage graph up to `spec.until`.

### Pre-pass rejections

Step 2 stalls the fleet immediately when any of these conditions holds:

- `metadata.name` is not `fleet` (each namespace permits one fleet named `fleet`).
- The installed custom resource definition (CRD) differs from the controller's compiled schema.
- The chart's admission policy or denying policy binding is absent from the cluster.
- A NarwhalFleet field fails validation, or chart values disallow `spec.engines.resources.runtimeClassName`.
- `spec.routers` changes volume storage on an existing router StatefulSet.

### Pass outcomes

Each pass finishes in one of five states:

| Outcome | Cause and controller behavior |
| --- | --- |
| Passed | Every stage through `spec.until` succeeded. The controller waits for the next trigger. |
| Stalled | A pre-pass check rejected the fleet, a stage failed or timed out, or a stage rejected a key or input. A missing generated-Secret policy or an invalid or unowned generated Secret also stalls the pass. |
| Retrying | A transient error or pod disruption interrupted the pass. The controller requeues with backoff. |
| Stopped | `spec.stopped` is `true`, and the controller deleted all fleet workloads. |
| Interrupted by an edit | A new fleet edit stopped the active pass. The fleet remains unready while a pass starts for the new generation. |

Stage failures, stage timeouts, and rejected keys require a `spec` edit or `narwhal deploy run`. The controller writes the failure to `controller-stall.json` in the run directory and keeps reporting that stall without rerunning stages until `metadata.generation` or `requested-at` changes. All other stalls re-evaluate on the 60-second resync and clear once you fix the cluster resource. See [NarwhalFleet status](../reference/configuration/status.md) and [Kubernetes fleets](../troubleshooting/kubernetes.md).

### An edit during a pass

When `spec` changes during an active pass, the controller compares the new input digests against the running pass:

- It cancels running stages whose inputs changed, while letting unaffected in-flight stage checks finish.
- It stops the pass before starting the next step, even if the edit changed no stage inputs or failed validation.
- It cancels all running stages immediately when `spec.stopped` becomes `true` or you delete the NarwhalFleet.

See [Deployment stages](../reference/stages.md) for stage input dependencies.

### Engine nodes

At the start of every pass, the controller checks Kubernetes node readiness for each engine and queries the primary router for excluded engines. Even when all stages pass, the controller sets `Ready` to `False` if any engine node is not `Ready` or the primary router excludes an engine. The controller logs node losses and recoveries.

## Gate Jobs

Every check in the Kubernetes stage graph runs in the cluster as a Kubernetes Job called a gate. Node-scoped gates pin their pod to the target node.

| Attribute | Behavior |
| --- | --- |
| Input delivery | The controller writes input files into a ConfigMap named after the Job. `python -m narwhal.deployment.kubernetes_gate` unpacks them before running the check command. |
| Output manifest | The gate wrapper prints each output file as a `narwhal-file-gz` log line, followed by a `narwhal-manifest` line with SHA-256 digests and byte sizes. The controller checks every file against that manifest. |
| Saved artifacts | The controller saves gate outputs and exit codes under `jobs/<job name>` inside the stage attempt directory on the state volume. |
| Deadline | Each Job sets `activeDeadlineSeconds` from the stage timeout, or from the gate-kind default when unset. |
| Retry policy | Jobs set `backoffLimit: 0` so failed checks do not retry inside Kubernetes. Kubernetes still replaces pods evicted by node disruptions. |
| Naming | Job names hash the fleet UID, stage, instance, attempt number, check index, and gate kind so retries never collide. |

### Controller restarts and Job adoption

The controller records the name and UID of every gate Job it creates and applies five ownership rules:

| Job state | Controller action |
| --- | --- |
| Live matching Job | After a restart, the new pod adopts any running Job whose UID and spec digest match `run.json`. Long-running gates survive controller restarts. |
| Mismatched or unrecorded fleet Job | The controller deletes and recreates any fleet-owned Job whose spec disagrees with `run.json` or has no entry. |
| Changed UID on a recorded Job | The controller fails the current stage attempt and deletes the stale Job on the next attempt. |
| Foreign Job | The controller never deletes a Job it does not own. On a name collision, the controller fails the stage and reports the conflicting Job name. |
| Finished Job | The controller deletes gate Jobs after a stage attempt passes. If a Job fails or times out, the controller fails the stage. If pod disruption or an unready node caused the failure, the controller interrupts and requeues the pass. |

See [Module commands](../reference/cli/modules.md) for gate wrapper options.

## Controller fencing

The controller mutates cluster state only while holding a Kubernetes Lease named `controller.<API group>` in its namespace. This Lease is separate from the router pair's serving Lease (see [Router lease and failover](router-failover.md)).

The Lease duration is 15 seconds, and the controller renews it every 2 seconds. The controller treats a renewal as locally valid for 10 seconds, leaving a 5-second margin before a replacement pod can acquire the Lease.

Two guards stop a controller pod that loses its Lease:

- The Kubernetes API client blocks every non-`GET` call without a valid local Lease and exits the process.
- A background watchdog checks Lease validity every 0.5 seconds and exits the process on expiry.

Exiting leaves active gate Jobs running so the replacement controller pod can adopt them after acquiring the Lease.

If a pass records zero stage progress for 600 seconds, the controller stops renewing its Lease and exits once it expires.

## Fleet requests and exports

Workstation commands (`narwhal fleet` and diagnostic exports) write request annotations with a nonce onto the NarwhalFleet resource. The controller executes each request and writes the result and matching nonce into `status`.

### Fleet actions (`status.fleetRequests`)

The controller runs `status`, `drain`, `readmit`, `join`, `remove`, `restart`, or `reset` against the routers and engine pods, and appends mutating actions to `fleet/actions.jsonl` on the state volume. See [Draining and readmitting](../operate/drain.md), [Restarting](../operate/restart-engines.md), and [Membership](../operate/membership.md).

### Run exports (`status.exports`)

The controller copies `run.json` and any unexported finished stage attempts into ConfigMaps owned by an export Job. The export Job prints those ConfigMaps to its pod log without mounting the state volume. The controller records the Job name, log byte size, and SHA-256 digest in `status.exports` for workstation verification. See [Collecting diagnostics](../operate/diagnostics.md).

The controller enforces four limits on fleet actions and exports:

- At most one fleet request and one export run at a time. Concurrent requests return `a fleet request is running; retry` or `an export is running; retry`.
- At most one request of each kind can start every 5 seconds.
- `status` retains the 4 most recent responses of each kind.
- The controller rejects both request types when the fleet has no run record.

If the controller restarts during a mutating fleet action, it records an unknown outcome. Run `narwhal fleet status --target kubernetes` to inspect live state before retrying.

## State volume

The controller mounts `state.claimName` at `/narwhal-state` (or `directEngines.stateClaim` when you set `directEngines`) and maintains two directory trees:

| Path | Contents |
| --- | --- |
| `runs/<namespace>/<fleet UID>` | Run record and stage attempt evidence for one NarwhalFleet UID. Deleting and recreating the NarwhalFleet allocates a new UID and starts a clean run directory. |
| `deploy/<run ID>` | Working files for one deployment run. |

When pruning run directories, the controller keeps the active fleet's directory, any directory named in `spec.reuseFrom`, and the newest `spec.retainRuns - 1` older directories. Before deleting an expired directory, the controller runs a cleanup Job to empty its `deploy/<run ID>` tree. `status.previousRuns` lists retained UIDs available for `spec.reuseFrom`. See [Rerunning a deployment](../deploy/rerun.md).

At startup, the controller inspects `/proc/self/mountinfo` for any NFS export backing `/narwhal-state` and refuses fleets whose model volume mounts that same NFS export. See [Helm chart installation](../deploy/helm-chart.md) and [Helm chart values](../reference/configuration/helm-values.md).
