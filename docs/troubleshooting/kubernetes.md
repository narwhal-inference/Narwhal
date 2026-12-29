---
description: Diagnose a NarwhalFleet that fails to reach Ready using controller conditions, reasons, and messages.
type: troubleshooting
---

# Kubernetes fleets

When a NarwhalFleet does not reach `Ready`, read its status conditions first and jump to the matching section below. For every condition type and reason, see [NarwhalFleet status](../reference/configuration/status.md). For how the controller reconciles a pass, see [Kubernetes controller](../concepts/kubernetes-controller.md).

## Read the fleet's conditions

Check fleet state from your workstation:

```bash
narwhal deploy status --target kubernetes
```

`status` prints `NarwhalFleet fleet in <namespace>: <type> <status>, ...; stage <stage>, engines <ready>/<total>, <serving|not serving>`. On a stalled fleet, `status` adds a second line: `Stalled: <reason>: <message>`.

Print the full condition list with `kubectl`:

```bash
kubectl get narwhalfleet fleet --namespace <namespace> -o jsonpath='{range .status.conditions[*]}{.type}{"\t"}{.status}{"\t"}{.reason}{"\t"}{.message}{"\n"}{end}'
```

Each stage also publishes a `stage.narwhal-inference.com/<stage>` condition with the stage outcome and trigger.

| Observation | Section |
| --- | --- |
| `run` prints `the API server refused the fleet` and exits without applying the resource | [The API server refuses the fleet](#the-api-server-refuses-the-fleet) |
| `status` prints `no status yet` | [The fleet has no status](#the-fleet-has-no-status) |
| `Stalled` is `True` (`NameRefused`, `SchemaStale`, `AdmissionPolicyMissing`, `InputRefused`, `RouterStorageImmutable`, or `SecretNotOwned`) | [`Stalled` is `True` with an input reason](#stalled-is-true-with-an-input-reason) |
| `Stalled` is `True` (`"reason": "StageFailed"`) | [`Stalled` is `True` with `StageFailed`](#stalled-is-true-with-stagefailed), then [A gate Job fails](#a-gate-job-fails) or [An engine pod does not start](#an-engine-pod-does-not-start) |
| `Reconciling` sets `"reason": "Retrying"` | [`Reconciling` has the reason `Retrying`](#reconciling-has-the-reason-retrying) |
| `Ready` is `False` (`"reason": "EngineNodeNotReady"`) | [An engine node is not Ready](#an-engine-node-is-not-ready) |
| `Ready` is `False` (`"reason": "EnginesHeld"`) | [The routers keep engines out of placement](#the-routers-keep-engines-out-of-placement) |
| `run` prints `the fleet was neither ready nor stalled` | [`run` stops following the fleet](#run-stops-following-the-fleet) |

## The API server refuses the fleet

`run` prints `narwhal: deploy run: the API server refused the fleet: <message>` and exits with status 2 when the custom resource definition (CRD) schema or an admission policy rejects a field. Fix the rejected field in the fleet manifest and rerun. See [NarwhalFleet](../reference/configuration/narwhalfleet.md).

If another client owns fields in `spec`, `run` exits with status 4 and prints `other field managers own fields this apply sets: <field> (<manager>), ...`. Update or clear those fields through that client.

## The fleet has no status

`status` prints `no status yet` and the NarwhalFleet object has no `status` block until the controller reconciles it.

1. Check that the controller pod is running:

    ```bash
    kubectl get pods --namespace <namespace> --selector app.kubernetes.io/component=controller
    ```

2. Read the controller log:

    ```bash
    kubectl logs --namespace <namespace> deployment/<release>-controller
    ```

    An active controller logs `holding the controller Lease`. Lines starting with `controller Lease:` explain why the pod could not acquire the Lease.

3. If the controller Deployment is absent, install the chart as described in [Helm chart installation](../deploy/helm-chart.md).

## `Stalled` is `True` with an input reason

The controller stops before creating workload resources, and `run` prints `the fleet is stalled: <reason>: <message>`. `run` exits with status 2 for `InputRefused`, `NameRefused`, and `RouterStorageImmutable`.

| Reason | Message starts with | Action |
| --- | --- | --- |
| `NameRefused` | `a namespace holds one NarwhalFleet, and it is named fleet` | Name the NarwhalFleet resource `fleet`. |
| `SchemaStale` | `the installed CRD narwhalfleets.narwhal-inference.com does not hold this controller's schema` | Apply the CRD from the installed chart release with `kubectl apply --server-side`. |
| `AdmissionPolicyMissing` | `the admission policy <name> or its binding is missing or does not deny` | Install or upgrade the Helm chart so it creates the policy and binding. |
| `InputRefused` | Rejected field path | Fix the field in `spec`. |
| `RouterStorageImmutable` | Changed `spec.routers` storage field | Restore the previous `spec.routers` block, or delete the `router` StatefulSet. |
| `SecretNotOwned` | `the Secret <name> exists and the fleet does not own it` or `the Secret <name> is not Opaque or holds no key <key>` | Delete the Secret so the controller generates it, or reference your own Secret in the spec field named in the error. |

If `InputRefused` reports `engines.resources.runtimeClassName: the cluster admin allows only <names> in runtimeClassNames`, add the fleet's RuntimeClass to the `runtimeClassNames` chart value. See [Helm chart values](../reference/configuration/helm-values.md).

## `Stalled` is `True` with `StageFailed`

When a stage fails or times out, the controller stops the pass, sets the stage condition to `Failed` or `Timeout`, and sets `Stalled` to `<stage>[<instance>] <status>: <failure>`. `run` prints the failed stage with a `Recovery` link and copies diagnostic files from the state volume into the local `Evidence` directory.

1. Read the failure message and inspect the files in `Evidence`.
2. Fix the failure cause (see [A gate Job fails](#a-gate-job-fails) or [An engine pod does not start](#an-engine-pod-does-not-start)).
3. Start a new pass by editing `spec` or running `narwhal deploy run --target kubernetes` (`run` prints `The fleet was stalled: <message>; it runs again.`).

If the failure message includes `engines stopped for discovery; the fleet is not serving`, `discover` stopped the engines before failing and `Ready` reports `EnginesStopped`. The fleet resumes serving once a pass succeeds.

## A gate Job fails

A gate Job runs one stage check on the cluster and reports failures as `<node>: Job <name> exited <status>: <cause>; inspect <log>`.

| Cause | Action |
| --- | --- |
| `the kubelet on <node> refused the pod: <reason>: <message>` | Fix the node-level kubelet issue, such as a missing device or volume. |
| `container <name>: CreateContainerConfigError: <message>` or `container <name>: InvalidImageName: <message>` | Fix the Secret, ConfigMap, or image reference named in `<message>`. |
| `did not finish within its time limit` | Raise the stage timeout in `spec.timeouts.stages`. |
| `the Job is gone before it finished` | Run `narwhal deploy run --target kubernetes` again. |
| Last line printed by the check | Inspect the Job log in the `Evidence` directory for full output. |

If an unowned Job already holds the gate's name, the controller reports `Job <name> exists and another owner controls it; this fleet's gate cannot run under its name, so remove it`. Delete the conflicting Job.

If an eviction, preemption, or node shutdown ends a gate pod, the controller reports `Job <name>: the cluster ended pod <pod> on <node>: <reason>: <message>; the next pass runs the gate again` and retries the gate automatically.

## An engine pod does not start

`engine-start` fails with `<node>: <role> start exited <status>: <cause>; inspect <log>`. The controller names engine pods `engine-1`, `engine-2`, and so on, each containing `engine` and `attestation` containers.

| Cause | Action |
| --- | --- |
| Container image pull error | Fix `spec.engines.image` or the namespace image pull credentials. |
| `the engine pod's runtime check refused: <line>` | Fix the launch setting named in `<line>`. See [Engine launch settings](../reference/configuration/engine-launch.md). |
| `no node can schedule the pod: <message>` | Free the GPU or remote direct memory access (RDMA) resource reported by the scheduler. |
| `the engine container did not become ready within <seconds>s` | Inspect the `engine` container log, and raise `engine-start` in `spec.timeouts.stages` if model loading needs more time. |

Read the `engine` container log with `kubectl`:

```bash
kubectl logs --namespace <namespace> engine-1 --container engine
```

If the scheduler places an engine pod on a different node than `discover` inspected, `engine-start` fails with `<node>: <role> placement exited 1: the scheduler placed <role> on <node>, and discovery inspected <other node>`. Free capacity on the inspected node or update `spec.engines.nodes`, then rerun.

## `Reconciling` has the reason `Retrying`

The controller hit a transient error and retries automatically. Common causes include `<error type>: <text>` from a failed API call, or `<run directory>: another runner holds this run: ...` while an earlier pass finishes.

1. Wait for the next reconciliation pass.
2. If the message persists, read the controller log for the full error:

    ```bash
    kubectl logs --namespace <namespace> deployment/<release>-controller
    ```

If a pass shows no progress for 600 seconds, the controller stops renewing its Lease, exits after the Lease lapses, and logs `the pass has shown no progress for 600s; the controller stops renewing its Lease and ends once the Lease lapses, and the next holder adopts its Jobs`.

## An engine node is not Ready

When an engine node loses readiness, `Ready` becomes `False` (`EngineNodeNotReady`) and `EngineNodesReady` becomes `False` (`NodeNotReady`). The condition message lists each lost node, its engines, and the engine count on Ready nodes. Routers keep serving while at least one prefill engine and one decode engine remain Ready, and the controller retries every 60 seconds.

1. Restore the node. Engine pods stay bound to their node and resume serving once the node returns.
2. If the node cannot return, check that power to the node is off, then delete its Node object or taint it out of service:

    ```bash
    kubectl taint node <node> node.kubernetes.io/out-of-service=nodeshutdown:NoExecute
    ```

3. Clear the taint once the node returns.

Any stage that requires the unavailable node waits with `Job <name> cannot run: node <node> <reason>; the controller tries again once the node is Ready` or `<role> cannot start: node <node> <reason>; ...`.

<a id="the-routers-hold-engines-out-of-placement"></a>

## The routers keep engines out of placement

All deployment stages passed, `Ready` is `False` (`"reason": "EnginesHeld"`), and the condition message reports `the routers hold <engines> out of placement: <engine> <reason>; ...`. The fleet's `engines` count includes only engines in placement. Follow [Engines](engines.md) for each engine's reported reason.

## `run` stops following the fleet

When reconciliation outlasts the CLI wait timeout, `run` exits with status 4 and prints `the fleet was neither ready nor stalled after <seconds> s; the controller keeps running it, and narwhal deploy status reports it`. The controller continues the pass in the cluster. Check progress with `narwhal deploy status --target kubernetes`, or rerun `narwhal deploy run --target kubernetes` with a larger `--timeout`.
