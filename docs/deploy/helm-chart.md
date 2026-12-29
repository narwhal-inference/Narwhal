---
description: Install and upgrade the narwhal Helm chart, configure state and model volumes, and review the Kubernetes objects it creates.
type: guide
---

# Helm chart installation

Install the `narwhal` Helm chart to run the namespace controller that reconciles your NarwhalFleet resource. Dedicate one namespace to each release and fleet, with no other workloads.

After installing the chart, follow [Deploying to Kubernetes](kubernetes.md) to deploy a fleet. For every chart setting, see [Helm chart values](../reference/configuration/helm-values.md).

## Requirements

| Requirement | Details |
| --- | --- |
| Kubernetes | 1.35 or later |
| Workstation tools | `helm` and `kubectl`, with permission to create a CustomResourceDefinition, a ClusterRole, and a ValidatingAdmissionPolicy |
| Namespace | One dedicated namespace per release, with no other workloads |
| Storage | A ReadWriteMany StorageClass for the state PersistentVolumeClaim (`200Gi` default request) |
| Shared storage ownership | Storage that preserves numeric user and group IDs set by clients |
| GPU device plugin | Installed on every engine node |
| Remote direct memory access (RDMA) device plugin | Installed on every engine node when engines use `ucx_rdma` |
| Network plugin | Enforces NetworkPolicy |
| Pod Security | `privileged` level on the fleet namespace |

Engine pods use the host network and request `IPC_LOCK`, which Pod Security `baseline` rejects. The chart's admission policy enforces `baseline` rules on all other pods in the namespace.

## Install the chart

### Verify the release

Narwhal publishes each chart version to `oci://ghcr.io/narwhal-inference/charts/narwhal` with default image digests from the matching release manifest. You do not need to override image values for a standard release. To verify chart and image signatures before installing, see [Verifying a release](release.md).

### Label the namespace

Skip this step unless your cluster enforces Pod Security `baseline` by default.

Create the namespace and set its Pod Security enforcement level to `privileged`:

```bash
kubectl create namespace narwhal
kubectl label namespace narwhal pod-security.kubernetes.io/enforce=privileged
```

### Choose the state storage

The controller stores run directories on the state PersistentVolumeClaim. Pass `--set state.storageClassName=<class>` to select a ReadWriteMany StorageClass, or omit it when the cluster default supports ReadWriteMany.

The state volume root must be writable by all users, which dynamic Network File System (NFS) provisioners set by default. The controller runs as `controller.runAsUser` (`10001` by default) and creates run directories at the volume root. The kubelet creates each gate Job directory as `root` with the volume root's mode, and several gate Jobs write there as user `10001`.

!!! warning

    Mode `0777` lets any user with directory access read or modify run directories and each run's salt. Dedicate the directory or NFS export to the state claim, isolated from other workloads, node users, and NFS clients.

For a `hostPath` volume or manually created NFS export, run `chmod 0777` on the volume root. With stricter permissions, the controller fails with `PermissionError: [Errno 13] Permission denied: '/narwhal-state/runs'`, or a gate Job fails with `cannot create /narwhal-keep/status: Permission denied`.

### Allow the model volume source

Skip this step when engines read the checkpoint from a PersistentVolumeClaim (`persistentVolumeClaim`), the only source in `modelVolumeSources` by default.

To allow another `spec.engines.modelVolume` source, add it to `modelVolumeSources` and populate its allow-list. Leaving an allow-list empty disables that source.

| Source | Chart values to set |
| --- | --- |
| `hostPath` | Directory under a prefix in `modelHostPathPrefixes` |
| `nfs` | Server in `modelNfsServers` and directory under a prefix in `modelNfsPathPrefixes` |
| `csi` | Driver in `modelCsiDrivers` |

Regardless of configured prefixes, the controller rejects any `hostPath` inside these node system, kubelet, or container runtime directories:

- `/proc`, `/sys`, `/dev`, `/run`, `/var/run`, `/etc`, `/boot`, `/root`, `/home`, `/host`, `/var/log`, `/var/snap`, `/opt/cni`
- `/var`, `/var/lib`, and `/opt`
- `/var/lib/{kubelet,etcd,containerd,docker,containers,cri-o,crio,rancher,k0s,cni}`

Store host checkpoints under a separate directory such as `/srv/models`.

!!! warning

    Allowing a model volume source that overlaps the state claim exposes every run's salt. Do not allow an NFS directory that backs, contains, or lies inside the state claim export, or a Container Storage Interface (CSI) driver that can reach state storage.

### Allow the GPU RuntimeClass

Skip this step if the default container runtime on engine nodes already exposes GPUs.

Pods in the namespace can only use a RuntimeClass listed in `runtimeClassNames`. Pass `--set-json 'runtimeClassNames=["<class>"]'` when installing the chart, using the same class name as `spec.engines.resources.runtimeClassName`.

### Run the installation

Install release `narwhal` into namespace `narwhal` with default values:

```bash
helm install narwhal oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  --namespace narwhal --create-namespace
```

Helm installs the CustomResourceDefinition before the chart templates.

### Verify the installation

Wait for the controller Deployment to become available:

```bash
kubectl rollout status deployment/narwhal-controller --namespace narwhal
```

The controller then waits for a NarwhalFleet named `fleet` in the namespace.

## What the chart installs

`helm install` creates the cluster and namespace resources below. When you apply a NarwhalFleet, the controller creates and owns the engine pods, gate Jobs, router pair, and HAProxy.

- CustomResourceDefinition `narwhalfleets.narwhal-inference.com`.
- Controller Deployment `<release>-controller` with its ServiceAccount, ConfigMap, Role, and RoleBinding, plus Role and RoleBinding `<release>-controller-secrets`. ClusterRoles `<namespace>-<release>-narwhal-nodes` and `<namespace>-<release>-narwhal-secret-policy` (with their bindings) let the controller read nodes, the CustomResourceDefinition, and namespace admission policies.
- Admission policies `<namespace>-narwhal` and `<namespace>-narwhal-secrets` with their bindings.
- ServiceAccount, Role, and RoleBinding `<release>-engine` for engines, and ServiceAccount, Role, RoleBinding, and Lease `narwhal-router` for routers.
- Role `<release>-fleet-editor`, unbound by default.
- State PersistentVolumeClaim `narwhal-state` (set by `state.claimName`).
- NetworkPolicy `<release>-routers`, unless `networkPolicy.enabled` is `false`.
- PodDisruptionBudgets `<release>-haproxy` and `<release>-routers` (unless `haproxy.disruptionBudget.enabled` or `routers.disruptionBudget.enabled` is `false`). `<release>-routers` limits voluntary evictions to one router pod at a time.
- Prometheus and Grafana, unless `monitoring.enabled` is `false`. Enabling `monitoring.gpuMetrics.enabled` with the chart's Prometheus also creates ServiceAccount `prometheus` and Role and RoleBinding `<namespace>-<release>-prometheus` in the exporter namespace. See [Setting up monitoring](../observe/monitoring.md).
- `HTTPRoute` `<release>` when `gateway.mode` is set, plus `InferencePool` and the endpoint picker in `inferencePool` mode. See [Gateway API and Istio](../integrations/gateway.md).

For controller reconciliation details, see [Kubernetes controller](../concepts/kubernetes-controller.md). For access rules, see [Security model](../concepts/security.md).

## Grant write access to the fleet

Anyone who can edit a NarwhalFleet controls the engine image, which receives the engine API key. Fleet write access therefore grants effective read access to every Secret in the namespace, so the default Kubernetes `edit` and `admin` roles exclude NarwhalFleet.

Bind `<release>-fleet-editor` to each identity that deploys the fleet. Replace `narwhal` with your release or namespace name if different:

```bash
kubectl create rolebinding fleet-editors --namespace narwhal \
  --role narwhal-fleet-editor --group <group>
```

## Upgrade the chart

Apply the updated CustomResourceDefinition before running `helm upgrade`, because Helm does not update existing CustomResourceDefinitions:

```bash
helm show crds oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  | kubectl apply --server-side --force-conflicts -f -
helm upgrade narwhal oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  --namespace narwhal --reset-then-reuse-values
```

If the CustomResourceDefinition lags behind the controller schema, the controller marks the fleet `Stalled` (`SchemaStale`). For full fleet upgrade steps and `helm upgrade` flags, see [Upgrading a fleet](../operate/upgrade.md).

## Uninstall the chart

1. Delete the fleet:

    !!! warning

        This command stops the fleet, then deletes the NarwhalFleet and its generated Secrets.

    ```bash
    narwhal deploy down --target kubernetes --fleet narwhal-fleet.yaml --delete
    ```

    If you manage the fleet with `kubectl apply` or a GitOps tool, delete the NarwhalFleet there instead.

2. Uninstall the Helm release:

    ```bash
    helm uninstall narwhal --namespace narwhal
    ```

    `helm uninstall` leaves the state claim, the router Lease `narwhal-router`, the controller Lease `controller.narwhal-inference.com`, and the admission policy `<namespace>-narwhal` with its binding.

3. If you will not deploy in this namespace again, delete the state claim to remove stored run salts. Deleting the namespace also removes any model PersistentVolumeClaim in it.

    !!! warning

        This command deletes the evidence from every run, so future fleets cannot reuse those profiles.

    ```bash
    kubectl delete pvc narwhal-state --namespace narwhal
    ```

    If the volume reclaim policy is `Retain` (the default for manually created volumes), also delete the PersistentVolume and wipe its backing directory.

4. If you kept the state claim, skip this step so the admission policy continues blocking other pods from mounting it. Otherwise, after all fleet pods terminate, delete the binding and policy (replace the first `narwhal` with your namespace):

    ```bash
    kubectl delete validatingadmissionpolicybinding narwhal-narwhal
    kubectl delete validatingadmissionpolicy narwhal-narwhal
    ```

5. If no other namespace in the cluster uses Narwhal, delete the CustomResourceDefinition:

    !!! warning

        This command deletes every NarwhalFleet across all namespaces in the cluster.

    ```bash
    kubectl delete crd narwhalfleets.narwhal-inference.com
    ```
