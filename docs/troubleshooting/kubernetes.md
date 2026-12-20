---
description: Diagnose a NarwhalFleet that fails to reach Ready using controller conditions, reasons, and messages.
type: troubleshooting
---

# Kubernetes fleets

When a fleet doesn't become ready, read its conditions first, then jump to the matching section below. For every condition type and reason, see [NarwhalFleet status](../reference/configuration/status.md). For how the controller runs a pass, see [Kubernetes controller](../concepts/kubernetes-controller.md).

## Read the fleet's conditions

Print the fleet's state from the workstation:

```bash
narwhal deploy status --target kubernetes
```

`status` prints one line of the form `NarwhalFleet fleet in <namespace>: <type> <status>, ...; stage <stage>, engines <ready>/<total>, <serving|not serving>`. For a stalled fleet, a second line follows: `Stalled: <reason>: <message>`.

Read the full message of each condition with `kubectl`:

```bash
kubectl get narwhalfleet fleet --namespace <namespace> -o jsonpath='{range .status.conditions[*]}{.type}{"\t"}{.status}{"\t"}{.reason}{"\t"}{.message}{"\n"}{end}'
```

Each stage has its own condition of type `stage.narwhal-inference.com/<stage>` reporting the stage failure and why it ran.

Jump to the section matching the conditions:

| Observation | Section |
| --- | --- |
| `run` prints `the API server refused the fleet`, and the fleet was not applied | [The API server refuses the fleet](#the-api-server-refuses-the-fleet) |
| `status` prints `no status yet` | [The fleet has no status](#the-fleet-has-no-status) |
| `Stalled` is `True` with the reason `NameRefused`, `SchemaStale`, `AdmissionPolicyMissing`, `InputRefused`, `RouterStorageImmutable` or `SecretNotOwned` | [`Stalled` is `True` with an input reason](#stalled-is-true-with-an-input-reason) |
| `Stalled` is `True` with the reason `StageFailed` | [`Stalled` is `True` with `StageFailed`](#stalled-is-true-with-stagefailed), then [A gate Job fails](#a-gate-job-fails) or [An engine pod does not start](#an-engine-pod-does-not-start) by the failure |
| `Reconciling` has the reason `Retrying` | [`Reconciling` has the reason `Retrying`](#reconciling-has-the-reason-retrying) |
| `Ready` is `False` with the reason `EngineNodeNotReady` | [An engine node is not Ready](#an-engine-node-is-not-ready) |
| `Ready` is `False` with the reason `EnginesHeld` | [The routers keep engines out of placement](#the-routers-keep-engines-out-of-placement) |
| `run` prints `the fleet was neither ready nor stalled` | [`run` stops following the fleet](#run-stops-following-the-fleet) |

## The API server refuses the fleet

`run` prints `narwhal: deploy run: the API server refused the fleet: <message>` and exits with status 2. The message identifies the field rejected by the custom resource definition (CRD) schema or an admission policy. Fix the field and rerun. See [NarwhalFleet](../reference/configuration/narwhalfleet.md).

`run` exits with status 4 and prints `other field managers own fields this apply sets: <field> (<manager>), ...` when another client owns fields in the fleet spec. Update or remove those fields through that client.

## The fleet has no status

`status` prints `no status yet` instead of conditions, and `kubectl` shows no `status` field. The controller hasn't published status yet.

1. Check that the controller pod runs:

    ```bash
    kubectl get pods --namespace <namespace> --selector app.kubernetes.io/component=controller
    ```

2. Read the controller log:

    ```bash
    kubectl logs --namespace <namespace> deployment/<release>-controller
    ```

    An active controller logs `holding the controller Lease`. Lines starting with `controller Lease:` explain why it can't acquire the Lease.

3. When the Deployment does not exist, install the chart as in [Helm chart installation](../deploy/helm-chart.md).

## `Stalled` is `True` with an input reason

The controller won't create resources until you edit the fleet. `run` prints `the fleet is stalled: <reason>: <message>`.

| Reason | Message starts with | Action |
| --- | --- | --- |
| `NameRefused` | `a namespace holds one NarwhalFleet, and it is named fleet` | Name the resource `fleet`. |
| `SchemaStale` | `the installed CRD narwhalfleets.narwhal-inference.com does not hold this controller's schema` | Apply the CRD of the installed chart release with `kubectl apply --server-side`. |
| `AdmissionPolicyMissing` | `the admission policy <name> or its binding is missing or does not deny` | Install or upgrade the chart so it creates the policy and binding. |
| `InputRefused` | Refused field | Fix the field in the fleet spec. |
| `RouterStorageImmutable` | Changed `spec.routers` storage field | Restore the previous `spec.routers` block, or delete the StatefulSet `router`. |
| `SecretNotOwned` | `the Secret <name> exists and the fleet does not own it` or `the Secret <name> is not Opaque or holds no key <key>` | Delete the Secret so the controller generates it, or reference your own Secret in the spec field named in the message. |

If `InputRefused` reports `engines.resources.runtimeClassName: the cluster admin allows only <names> in runtimeClassNames`, add the fleet's RuntimeClass to the chart value `runtimeClassNames`. See [Helm chart values](../reference/configuration/helm-values.md).

`run` exits with status 2 for `InputRefused`, `NameRefused` and `RouterStorageImmutable`.

## `Stalled` is `True` with `StageFailed`

A stage failed or timed out, so the controller stopped the pass. The message reads `<stage>[<instance>] <status>: <failure>`, and the stage condition reports `Failed` or `Timeout`. `run` prints the failed stage with a `Recovery` link and the `Evidence` directory containing files copied from the state volume.

1. Read the failure and the files in the `Evidence` directory.
2. Repair the cause. The next sections cover the failures of gate Jobs and engine pods.
3. Run `narwhal deploy run --target kubernetes` again. `run` asks the controller for a new pass and prints `The fleet was stalled: <message>; it runs again.` An edit of the fleet's spec also starts a new pass.

When the message contains `engines stopped for discovery; the fleet is not serving`, the `discover` stage stopped the engines before it failed, and `Ready` has the reason `EnginesStopped`. The fleet serves again once a pass succeeds.

## A gate Job fails

The stage failure message has the form `<node>: Job <name> exited <status>: <cause>; inspect <log>`. A gate Job runs one check of a stage on the cluster.

| Cause | Action |
| --- | --- |
| `the kubelet on <node> refused the pod: <reason>: <message>` | Fix the kubelet issue, such as a missing device or volume on the node. |
| `container <name>: CreateContainerConfigError: <message>` or `container <name>: InvalidImageName: <message>` | Correct the Secret, ConfigMap, or image reference in the message. |
| `did not finish within its time limit` | Raise the stage limit in `spec.timeouts.stages`. |
| `the Job is gone before it finished` | Run again. |
| Last line printed by the check | Inspect the Job log in the `Evidence` directory for earlier lines. |

The controller reports `Job <name> exists and another owner controls it; this fleet's gate cannot run under its name, so remove it` when an unowned Job already uses that name. Delete that Job.

Messages matching `Job <name>: the cluster ended pod <pod> on <node>: <reason>: <message>; the next pass runs the gate again` indicate an eviction, preemption, or node shutdown. The controller retries the gate automatically.

## An engine pod does not start

The `engine-start` stage fails with `<node>: <role> start exited <status>: <cause>; inspect <log>`. The engine pods are named `engine-1`, `engine-2` and so on, and each has the containers `engine` and `attestation`.

| Cause | Action |
| --- | --- |
| The image pull message of the container | Correct `spec.engines.image` or the pull credentials of the namespace. |
| `the engine pod's runtime check refused: <line>` | Correct the launch setting in the line. See [Engine launch settings](../reference/configuration/engine-launch.md). |
| `no node can schedule the pod: <message>` | Free the GPU or remote direct memory access (RDMA) resource the scheduler reports on the node. |
| `the engine container did not become ready within <seconds>s` | Read the engine log, then raise the `engine-start` limit in `spec.timeouts.stages` when the model needs longer to load. |

Read the log of an engine that did not become ready:

```bash
kubectl logs --namespace <namespace> engine-1 --container engine
```

The stage fails with `<node>: <role> placement exited 1: the scheduler placed <role> on <node>, and discovery inspected <other node>` when the pod lands on a different node than `discover` inspected. Free the inspected node or update that engine's entry in `spec.engines.nodes`, then rerun.

## `Reconciling` has the reason `Retrying`

The pass hit a transient error that the controller retries automatically, such as `<error type>: <text>` for a failed API call or `<run directory>: another runner holds this run: ...` while an earlier pass still owns the run directory.

1. Wait for the next pass.
2. When the message stays the same, read the controller log for the full error:

    ```bash
    kubectl logs --namespace <namespace> deployment/<release>-controller
    ```

The controller logs `the pass has shown no progress for 600s; the controller stops renewing its Lease and ends once the Lease lapses, and the next holder adopts its Jobs` when a pass hangs. The next Lease holder adopts the pass's Jobs.

## An engine node is not Ready

`Ready` is `False` with the reason `EngineNodeNotReady`, and `EngineNodesReady` is `False` with the reason `NodeNotReady`. The message lists each lost node with its engines and counts the engines on Ready nodes. The routers keep serving while one prefill and one decode engine remain. The controller runs a pass every 60 seconds until the node returns.

1. Bring the node back. Each engine pod stays on its node and serves again when the node returns.
2. When the node does not return, confirm that it is powered off, then delete its Node object or taint it:

    ```bash
    kubectl taint node <node> node.kubernetes.io/out-of-service=nodeshutdown:NoExecute
    ```

3. Remove the taint once the node is back.

A stage that needs the lost node reports `Job <name> cannot run: node <node> <reason>; the controller tries again once the node is Ready` or `<role> cannot start: node <node> <reason>; ...`.

<a id="the-routers-hold-engines-out-of-placement"></a>

## The routers keep engines out of placement

Every stage passed, and `Ready` is `False` with the reason `EnginesHeld`. The message is `the routers hold <engines> out of placement: <engine> <reason>; ...`. The `engines` column of the fleet counts only the engines in placement.

Follow [Engines](engines.md) for each engine's reported reason.

## `run` stops following the fleet

`run` prints `the fleet was neither ready nor stalled after <seconds> s; the controller keeps running it, and narwhal deploy status reports it` and exits with status 4. The controller continues the pass.

Run `narwhal deploy status --target kubernetes` to read the stage that runs, or run `narwhal deploy run --target kubernetes` again with a larger `--timeout` to keep following.
