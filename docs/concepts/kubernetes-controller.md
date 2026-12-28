---
description: Reconcile NarwhalFleet resources using gate Jobs, Lease fencing, fleet request annotations, exports, and a persistent state volume.
type: concept
---

# Kubernetes controller

When a NarwhalFleet resource changes, the controller runs a reconcile pass, executes stage checks as gate Jobs, and writes progress to `status`. For deployment procedures, see [Deploying to Kubernetes](../deploy/kubernetes.md). For status schema details, see [NarwhalFleet status](../reference/configuration/status.md).

The Helm chart deploys the controller as a single-replica pod (`replicas: 1`, `Recreate` strategy). The controller reconciles the NarwhalFleet in its namespace through the Kubernetes [stage graph](deployment-stages.md), the same engine behind `narwhal deploy run`. Run directories persist on the state volume across pod restarts.

## One update through the controller

Editing `spec` on a deployed fleet drives five steps in order:

1. Kubernetes increments `metadata.generation`, and the controller's informer queues a reconcile pass.
2. The reconcile loop runs pre-pass checks and starts the stage graph (see [Reconcile passes](#reconcile-passes)).
3. The stage graph compares input digests against the run record on the state volume. Stages with unchanged inputs keep their results, and affected stages rerun.
4. Each running stage creates one Kubernetes Job per check. The controller writes inputs to a ConfigMap, and the Job runs the check and logs returned files. The controller checks every returned file against the SHA-256 manifest in the Job log (see [Gate Jobs](#gate-jobs)).
5. As stages report progress, the controller updates `status.stage`, `status.stages`, and the active stage condition. At the end of the pass, the controller updates `Ready`, `Reconciling`, and `Stalled`, and sets `observedGeneration` to the generation that started the pass. Passes that retry before running any stage preserve the previous `observedGeneration`.

Once every stage through `spec.until` passes, the controller waits idle for the next event. See [Controller fencing](#controller-fencing) for Lease loss handling during a pass.

## Reconcile passes

The informer watches NarwhalFleet objects in its namespace and queues a pass on four triggers:

- Creation or deletion of the NarwhalFleet object.
- A `metadata.generation` increment after a `spec` edit.
- A change to the `requested-at` annotation (set by `narwhal deploy run --target kubernetes` to rerun without editing `spec`).
- A 60-second periodic resync timer that detects cluster changes such as an unready engine node.

The reconcile loop executes one pass at a time through five steps:

1. When `spec.stopped` is `true`, delete fleet workloads, keep persistent volumes, and mark the fleet `Stopped`.
2. Run pre-pass checks. Any failure stalls the fleet before the controller creates workloads.
3. Prune older run directories down to `spec.retainRuns`.
4. Create any missing controller-generated Secrets configured by the fleet.
5. Execute the stage graph up to `spec.until`.

### Pre-pass rejections

Step 2 stalls the fleet immediately when any of these conditions holds:

- `metadata.name` is not `fleet` (each namespace permits one fleet named `fleet`).
- The installed custom resource definition (CRD) differs from the controller's compiled schema.
- The chart's admission policy or denying policy binding is absent from the cluster.
- A fleet field fails validation, or chart values disallow `spec.engines.resources.runtimeClassName`.
- `spec.routers` changes volume storage on an existing router StatefulSet.

### Pass outcomes

Each pass finishes in one of five states:

| Outcome | Cause and controller behavior |
| --- | --- |
| Passed | Every stage through `spec.until` succeeded. The controller waits for the next trigger. |
| Stalled | A pre-pass check refused the fleet, a stage failed or timed out, or a stage rejected a key or input. A missing generated-Secret policy or an invalid or unowned generated Secret also stalls the pass. |
| Retrying | A transient error or pod disruption interrupted the pass. The controller requeues with backoff. |
| Stopped | `spec.stopped` is `true`, and the controller deleted all fleet workloads. |
| Interrupted by an edit | A new fleet edit stopped the active pass. The fleet remains unready while a pass starts for the new generation. |

Stage failures, stage timeouts, and rejected keys require an operator edit or `narwhal deploy run`. The controller records the failure in `controller-stall.json` in the run directory and reports the same stall without rerunning stages until `metadata.generation` or `requested-at` changes. All other stalls re-evaluate automatically and clear within 60 seconds once you fix the cluster resource.

The controller updates `status` whenever a stage reports progress, and writes final condition values when the pass ends. See [NarwhalFleet status](../reference/configuration/status.md) and [Kubernetes fleets](../troubleshooting/kubernetes.md).

### An edit during a pass

When `spec` changes during a running pass, the controller compares the new input digests against the active pass:

- Cancels running stages whose inputs changed.
- Allows unaffected stage checks already in flight to finish.
- Stops the pass before starting the next step (even if the edit changed no stage inputs or failed validation).
- Cancels all running stages immediately when `spec.stopped` becomes `true` or you delete the fleet.

See [Deployment stages](../reference/stages.md) for stage input dependencies.

### Engine nodes

At the start of every pass, the controller checks Kubernetes node readiness for each engine and queries the primary router for excluded engines. Even after all stages pass, the controller marks `Ready` as `False` if any engine node is not `Ready` or the primary router excludes an engine. The controller logs node losses and node recoveries.

## Gate Jobs

Every check in the Kubernetes stage graph runs inside the cluster as a Kubernetes Job called a gate. Node-scoped gates pin their pod to the target node.

| Attribute | Behavior |
| --- | --- |
| Input delivery | The controller writes input files into a ConfigMap named after the Job. `python -m narwhal.deployment.kubernetes_gate` unpacks them before executing the command. |
| Output manifest | The gate wrapper prints each output file as a `narwhal-file-gz` log line, followed by a `narwhal-manifest` line with SHA-256 digests and byte sizes. The controller checks every file against that manifest. |
| Saved artifacts | The controller saves gate outputs and exit codes under `jobs/<job name>` inside the stage attempt directory on the state volume. |
| Deadline | Each Job sets `activeDeadlineSeconds` from the stage timeout, or from the gate-kind default when unset. |
| Retry policy | Jobs set `backoffLimit: 0` so failed checks do not retry inside Kubernetes. Kubernetes still replaces pods evicted by node disruptions. |
| Naming | Job names hash the fleet UID, stage, instance, attempt number, check index, and gate kind so retries never collide. |

### Controller restarts and Job adoption

The controller records the name and UID of every gate Job it creates, and applies five ownership rules:

| Job state | Controller action |
| --- | --- |
| Live matching Job | After a restart, the new pod adopts any running Job whose UID and spec digest match the run record. Long-running gates survive controller restarts. |
| Mismatched or unrecorded fleet Job | The controller deletes and recreates any fleet-owned Job whose spec disagrees with the record or has no record entry. |
| Changed UID on a recorded Job | The current stage attempt fails, and the next attempt deletes the stale Job. |
| Foreign Job | The controller never deletes a Job it does not own. Name collisions fail the stage and report the conflicting Job name. |
| Finished Job | Passing stage attempts delete their gate Jobs. Failed or timed-out Jobs fail their stage (unless pod disruption or an unready node caused the failure, which interrupts and requeues the pass). |

See [Module commands](../reference/cli/modules.md) for gate wrapper options.

## Controller fencing

The controller mutates cluster state only while holding a Kubernetes Lease named `controller.<API group>` in its namespace. This Lease is separate from the router pair's serving Lease (see [Router lease and failover](router-failover.md)).

The Lease duration is 15 seconds, and the controller renews it every 2 seconds. The controller treats the Lease as valid for 10 seconds after renewal, leaving a 5-second margin before a replacement pod can acquire it.

Two guards stop a controller pod that loses its Lease:

- The Kubernetes API client rejects every non-`GET` call without a valid local Lease and exits the process.
- A background watchdog checks Lease validity every 0.5 seconds and exits the process on expiry.

Exiting the controller leaves active gate Jobs running in the cluster. When the replacement controller pod acquires the Lease, it adopts those Jobs and resumes the pass.

If a pass records zero stage progress for 600 seconds, the controller stops renewing its Lease and exits once the Lease expires.

## Fleet requests and exports

Workstation commands (`narwhal fleet` and diagnostic exports) write request annotations onto the NarwhalFleet resource. The controller executes each request and writes the result with its matching request nonce into `status`.

### Fleet actions (`status.fleetRequests`)

The controller runs `status`, `drain`, `readmit`, `join`, `remove`, `restart`, or `reset` against the routers and engine pods. Mutating actions also append a record to `fleet/actions.jsonl` on the state volume. See [Draining and readmitting](../operate/drain.md), [Restarting](../operate/restart-engines.md), and [Membership](../operate/membership.md).

### Run exports (`status.exports`)

The controller copies the run record and missing finished stage attempts into ConfigMaps owned by an export Job. The export Job prints those ConfigMaps to its pod log without mounting the state volume. The controller records the Job name, log byte size, and SHA-256 digest in `status.exports` for workstation checks. See [Collecting diagnostics](../operate/diagnostics.md).

Both channels enforce four limits:

- Only one fleet request and one export run at a time. Concurrent requests return `a fleet request is running; retry` or `an export is running; retry`.
- At most one request of each kind can start every 5 seconds.
- `status` keeps the 4 most recent responses of each kind.
- Fleets with no run record reject both request types.

If the controller restarts during a mutating fleet action, it records an unknown outcome. Run `narwhal fleet status --target kubernetes` to inspect live state before retrying.

## State volume

The controller mounts `state.claimName` at `/narwhal-state` (or `directEngines.stateClaim` when you set `directEngines`) and maintains two directory trees:

| Path | Contents |
| --- | --- |
| `runs/<namespace>/<fleet UID>` | Run record and stage attempt evidence for one NarwhalFleet UID. Deleting and recreating the NarwhalFleet allocates a new UID and starts a clean run directory. |
| `deploy/<run ID>` | Working files for one deployment run. |

Reconcile passes read the run record to reuse passing stages across controller restarts. Retention keeps the active fleet's directory, any directory named in `spec.reuseFrom`, and the newest `spec.retainRuns - 1` older directories. Before deleting an expired run directory, the controller runs a cleanup Job to empty its `deploy/<run ID>` work tree. `status.previousRuns` lists retained UIDs available for `spec.reuseFrom`. See [Rerunning a deployment](../deploy/rerun.md).

At startup, the controller inspects `/proc/self/mountinfo` for the NFS export backing `/narwhal-state`. It refuses any fleet whose model volume mounts that same NFS export. See [Helm chart installation](../deploy/helm-chart.md) and [Helm chart values](../reference/configuration/helm-values.md).
