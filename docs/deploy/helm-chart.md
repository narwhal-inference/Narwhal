---
description: Install and upgrade the narwhal Helm chart, configure state and model volumes, and review the Kubernetes objects it creates.
type: guide
---

# Helm chart installation

Install the `narwhal` Helm chart in the namespace where you will create the NarwhalFleet resource. The chart deploys the fleet controller, which manages the fleet inside the same namespace. Dedicate one namespace per release and fleet.

After installing, see [Deploying to Kubernetes](kubernetes.md) to bring up a fleet. For all chart values, see [Helm chart values](../reference/configuration/helm-values.md).

## Requirements

| Requirement | Supported |
| --- | --- |
| Kubernetes | 1.35 or later |
| Workstation tools | `helm` and `kubectl`, with permission to create a CustomResourceDefinition, a ClusterRole, and a ValidatingAdmissionPolicy |
| Namespace | One dedicated namespace per release, with no other workloads |
| Storage | A StorageClass supporting ReadWriteMany for the state claim (200Gi default request) |
| Shared storage ownership | Storage that preserves numeric user and group IDs set by clients |
| GPU device plugin | On every engine node |
| Remote direct memory access (RDMA) device plugin | On every engine node when engines use `ucx_rdma` |
| Network plugin | Must enforce NetworkPolicy |
| Pod Security | `privileged` level in the namespace |

Engine pods run on the host network and add `IPC_LOCK`, which Pod Security `baseline` rejects. The chart's admission policy enforces `baseline` rules on all other pods in the namespace.

## Install the chart

### Verify the release

Each release publishes the chart to `oci://ghcr.io/narwhal-inference/charts/narwhal` at that release version. Default image values match the release manifest, so you don't need to override them. To verify chart and image signatures first, see [Verifying a release](release.md).

### Label the namespace

Skip this step unless the cluster enforces the Pod Security `baseline` level by default.

Create the namespace and set its Pod Security level to `privileged`:

```bash
kubectl create namespace narwhal
kubectl label namespace narwhal pod-security.kubernetes.io/enforce=privileged
```

### Choose the state storage

The controller stores every run directory on the state claim. If you omit `state.storageClassName`, the cluster's default StorageClass provisions the claim and must support ReadWriteMany. Otherwise, pass a compatible class with `--set state.storageClassName=<class>`.

The controller and gate Jobs write to the state volume root as different users. The controller runs as `controller.runAsUser` (`10001` by default) and creates run directories there. The kubelet creates each gate Job's directory as `root` with the volume root's mode, and several gates then write to it as user `10001`. The volume root must therefore be writable by every user, matching a dynamic NFS provisioner's default.

!!! warning

    Mode `0777` lets any user with directory access read and modify the run directories, which store each run's salt. Use a directory or NFS export dedicated to the state claim, isolated from other workloads, node users, and NFS clients.

For a `hostPath` volume or manually created NFS export, run `chmod 0777` on its root.

With stricter permissions, passes fail with `PermissionError: [Errno 13] Permission denied: '/narwhal-state/runs'`, or a gate Job fails with `cannot create /narwhal-keep/status: Permission denied`.

### Allow the model volume source

Skip this step when engines read the checkpoint from a PersistentVolumeClaim, the only source enabled in `modelVolumeSources` by default.

Any other `spec.engines.modelVolume` source must be listed in `modelVolumeSources` and its corresponding allow-list. An empty allow-list disables that source.

| Source | Values to set |
| --- | --- |
| `hostPath` | A directory under a path in `modelHostPathPrefixes` |
| `nfs` | The server in `modelNfsServers` and a directory under a path in `modelNfsPathPrefixes` |
| `csi` | The driver in `modelCsiDrivers` |

Regardless of configured prefixes, the controller rejects any `hostPath` inside these node system, kubelet, or container runtime directories:

- `/proc`, `/sys`, `/dev`, `/run`, `/var/run`, `/etc`, `/boot`, `/root`, `/home`, `/host`, `/var/log`, `/var/snap`, `/opt/cni`
- `/var`, `/var/lib`, and `/opt`
- `/var/lib/{kubelet,etcd,containerd,docker,containers,cri-o,crio,rancher,k0s,cni}`

Keep the checkpoint in a directory such as `/srv/models`.

!!! warning

    The state claim stores the salt of every run. Do not allow an NFS directory that backs, contains, or lies inside the state claim export, or a CSI driver that can reach its storage.

### Allow the GPU RuntimeClass

Skip this step if the engine nodes' default container runtime already exposes GPUs.

Pods in the namespace may only use a RuntimeClass listed in `runtimeClassNames`. Add `--set-json 'runtimeClassNames=["<class>"]'` to the install command, matching `spec.engines.resources.runtimeClassName`.

### Run the installation

Install release `narwhal` into namespace `narwhal` with default values:

```bash
helm install narwhal oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  --namespace narwhal --create-namespace
```

Helm installs the CustomResourceDefinition before the chart's templates.

### Verify the installation

Wait for the controller to become available:

```bash
kubectl rollout status deployment/narwhal-controller --namespace narwhal
```

The controller then waits for a NarwhalFleet named `fleet` in the namespace.

## What the chart installs

The chart creates these namespace and cluster objects. Later, the controller creates and owns the engines, gate Jobs, router pair, and HAProxy from the NarwhalFleet.

- The NarwhalFleet CustomResourceDefinition, `narwhalfleets.narwhal-inference.com`.
- The controller Deployment `<release>-controller` with its ServiceAccount, ConfigMap, Role, and RoleBinding. It also installs the Role and RoleBinding `<release>-controller-secrets`, plus ClusterRoles `<namespace>-<release>-narwhal-nodes` and `<namespace>-<release>-narwhal-secret-policy` with their bindings. Those ClusterRoles read nodes, the CustomResourceDefinition, and namespace admission policies.
- The admission policies `<namespace>-narwhal` and `<namespace>-narwhal-secrets` with their bindings.
- The engines' ServiceAccount, Role, and RoleBinding (`<release>-engine`), and the routers' ServiceAccount, Role, RoleBinding, and Lease (`narwhal-router`).
- The Role `<release>-fleet-editor`, unbound by default.
- The state PersistentVolumeClaim `narwhal-state` (configured by `state.claimName`).
- The NetworkPolicy `<release>-routers`, unless `networkPolicy.enabled` is `false`.
- The PodDisruptionBudget `<release>-haproxy`, unless `haproxy.disruptionBudget.enabled` is `false`.
- The PodDisruptionBudget `<release>-routers`, unless `routers.disruptionBudget.enabled` is `false`. It limits voluntary evictions to one router pod at a time.
- Prometheus and Grafana, unless `monitoring.enabled` is `false`. With `monitoring.gpuMetrics.enabled` and the chart's Prometheus, the chart also installs ServiceAccount `prometheus` plus Role and RoleBinding `<namespace>-<release>-prometheus` in the exporter's namespace. See [Setting up monitoring](../observe/monitoring.md).
- The `HTTPRoute` `<release>` and, in `inferencePool` mode, the `InferencePool` and endpoint picker when `gateway.mode` is set. See [Gateway API and Istio](../integrations/gateway.md).

For how the controller uses these objects, see [Kubernetes controller](../concepts/kubernetes-controller.md). For access rules, see [Security model](../concepts/security.md).

## Grant write access to the fleet

Editing a NarwhalFleet selects the engine image, which receives the engine API key. Write access therefore grants effective read access to every Secret in the namespace. The default Kubernetes `edit` and `admin` roles exclude NarwhalFleet.

Bind `<release>-fleet-editor` to each identity that deploys the fleet. Replace `narwhal` with your release or namespace name if different:

```bash
kubectl create rolebinding fleet-editors --namespace narwhal \
  --role narwhal-fleet-editor --group <group>
```

## Upgrade the chart

Helm never upgrades CustomResourceDefinitions. Apply the new release's CRD first, then upgrade the release:

```bash
helm show crds oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  | kubectl apply --server-side --force-conflicts -f -
helm upgrade narwhal oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  --namespace narwhal --reset-then-reuse-values
```

Until the CRD matches the controller's schema, the fleet stays `Stalled` with reason `SchemaStale`. For upgrading a running fleet and flag details, see [Upgrading a fleet](../operate/upgrade.md).

## Uninstall the chart

1. Delete the fleet:

    !!! warning

        This command stops the fleet, then deletes the NarwhalFleet and its generated Secrets.

    ```bash
    narwhal deploy down --target kubernetes --fleet narwhal-fleet.yaml --delete
    ```

    If you manage the fleet with `kubectl apply` or a GitOps tool, delete the NarwhalFleet there instead.

2. Uninstall the release:

    ```bash
    helm uninstall narwhal --namespace narwhal
    ```

    `helm uninstall` keeps the state claim, the router Lease `narwhal-router`, the controller's Lease `controller.narwhal-inference.com`, and the admission policy `<namespace>-narwhal` with its binding.

3. If you don't plan to deploy again, delete the state claim because its run directories store each run's salt. Deleting the namespace also removes any model claim inside it.

    !!! warning

        This command deletes the evidence from every run, so new fleets can't reuse those profiles.

    ```bash
    kubectl delete pvc narwhal-state --namespace narwhal
    ```

    If the volume reclaim policy is `Retain` (the default for manually created volumes), also delete the PersistentVolume and its directory contents.

4. Once all fleet pods terminate, delete the admission policy and its binding. If you kept the state claim, keep the policy so other pods cannot mount it. Replace the first `narwhal` with your namespace name if different:

    ```bash
    kubectl delete validatingadmissionpolicybinding narwhal-narwhal
    kubectl delete validatingadmissionpolicy narwhal-narwhal
    ```

5. If Narwhal isn't used in any other namespace, delete the CustomResourceDefinition:

    !!! warning

        This command deletes the fleets in every namespace of the cluster.

    ```bash
    kubectl delete crd narwhalfleets.narwhal-inference.com
    ```
