# Narwhal Helm chart

The chart deploys the fleet controller for a single namespace along with the supporting resources the controller doesn't create:

- the `NarwhalFleet` CRD (in `crds/`)
- the controller Deployment, ServiceAccount, Role, RoleBinding, and a ClusterRole for reading nodes and the `NarwhalFleet` CRD
- the namespace admission policy that limits what a fleet can run
- the engine ServiceAccount and a fleet-editor Role
- the state PersistentVolumeClaim (retained on `helm uninstall`)
- a NetworkPolicy protecting the routers
- bundled Prometheus and Grafana (when `monitoring.enabled` is `true`), or monitors, alert rules, and a dashboard for [the cluster's own stack](#the-clusters-prometheus-and-grafana)
- an `HTTPRoute`, plus an endpoint picker for `InferencePool`, when you set [`gateway.mode`](#gateway)
- optional [direct engines](#direct-engines) on CPUs without attestation

See [Deploying to Kubernetes](https://docs.narwhal-inference.com/deploy/kubernetes/) for the full lifecycle from install to recovery, or the [Kubernetes quick start](https://docs.narwhal-inference.com/get-started/kubernetes-quick-start/) to launch a first fleet from the reference layout.

From the namespace's `NarwhalFleet`, the controller creates and owns (via owner references) the engines, gate Jobs, router pair, and HAProxy. The chart doesn't render those objects. Your cluster needs Kubernetes 1.35 or later and any GPU and RDMA device plugins your fleet requests. It also needs a ReadWriteMany StorageClass (either the cluster default or `state.storageClassName`) for the state claim. Install each release in its own dedicated namespace. See [Who may write the fleet](#who-may-write-the-fleet).

Each release publishes the chart to `oci://ghcr.io/narwhal-inference/charts/narwhal` at the release version. It also publishes the `narwhal` (`ghcr.io/narwhal-inference/narwhal`) and `narwhal-host` (`ghcr.io/narwhal-inference/narwhal-host`) images, plus a [release manifest](https://docs.narwhal-inference.com/reference/files/release-manifest/) pinning every image by digest. Because the published chart already defaults to those digests, you can install it without setting image values. The release workflow signs the images, chart, and manifest keylessly. See [Verifying a release](https://docs.narwhal-inference.com/deploy/release/#verify-the-images-and-the-chart) to check those signatures.

In this repository's `deploy/helm/narwhal`, `images.narwhal` and `images.host` are empty. The chart won't render until you set `images.narwhal`. Fabric Jobs also require `images.host` or the fleet's `spec.images.host`, such as when deploying images you [build yourself](https://docs.narwhal-inference.com/deploy/release/#deploy-custom-images).

## Installing and upgrading

Install the released chart without a values file:

```bash
helm install narwhal oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  --namespace narwhal --create-namespace
```

By default, the state claim requests 200Gi from the cluster's default StorageClass, and Prometheus and Grafana use the release-pinned images. The controller writes Grafana's admin credentials to the `grafana-admin` Secret. Read the password with:

```bash
kubectl get secret grafana-admin --namespace narwhal -o jsonpath='{.data.password}' | base64 -d
```

Override only what differs for your site, such as `runtimeClassNames` or a model volume allow-list.

Helm installs the CRD from `crds/` before rendering templates, but it never upgrades or deletes CRDs. Apply the new release's CRD server-side before each upgrade:

```bash
helm show crds oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  | kubectl apply --server-side --force-conflicts -f -
helm upgrade narwhal oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  --namespace narwhal --reset-then-reuse-values
```

See [Upgrading a fleet](https://docs.narwhal-inference.com/operate/upgrade/#upgrade-the-chart) for details on these flags. Until the CRD matches the controller's schema, the fleet stays `Stalled` with reason `SchemaStale`. Running `kubectl delete crd narwhalfleets.narwhal-inference.com` deletes the CRD along with every fleet across all namespaces.

## Controller

The controller runs as a single pod using `strategy: Recreate`. It executes as the non-root user `controller.runAsUser` (default `10001`) with a read-only root filesystem, all capabilities dropped, and the `RuntimeDefault` seccomp profile. Only the controller container mounts a projected ServiceAccount token (valid for one hour). It mounts the state claim at `/narwhal-state` and reads chart settings from `/etc/narwhal/controller.json`.

Its Role in the namespace grants:

| Resources | Verbs |
| --- | --- |
| `narwhalfleets` | get, list, watch |
| `narwhalfleets/status` | patch |
| `jobs` | get, list, watch, create, delete |
| `pods` | get, list, watch, patch, delete |
| `pods/log` | get |
| `configmaps`, `services`, `statefulsets`, `deployments` | get, list, watch, create, patch, delete |
| `leases` | create |
| `leases` named `controller.narwhal-inference.com` only | get, update |
| `leases` named `narwhal-router` only (used by the routers) | get |
| `secrets` | create |
| `secrets` named `narwhal-router-token`, `narwhal-engine-key`, and `narwhal-attestation-key` only | get |

The other Roles are in [What the chart installs](https://docs.narwhal-inference.com/deploy/helm-chart/#what-the-chart-installs).
The controller doesn't hold any RBAC verbs or `pods/exec` access. It passes `apiKeySecret` and `controlTokenSecret` references into pods that need them, without ever reading Secrets referenced by the fleet.

The controller generates up to four Secrets:

- `narwhal-router-token` when you omit `controlTokenSecret`.
- `narwhal-engine-key` when you omit `engines.apiKeySecret`.
- `narwhal-attestation-key` for every fleet. Attestation sidecars sign engine attestations with this key, and routers verify those signatures.
- `grafana-admin` when you omit `monitoring.grafana.admin`. This Secret stores `admin` under `user` and a random password under `password`. The controller creates it after acquiring the controller Lease, keeps any existing `grafana-admin` Secret, and recreates a deleted one within a minute.

Deleting the `NarwhalFleet` deletes the first three Secrets. Deleting the `grafana` Deployment deletes `grafana-admin`.

The `<namespace>-narwhal-secrets` admission policy restricts the controller to creating only these immutable `Opaque` Secrets, preventing it from minting ServiceAccount token Secrets. If that policy or its binding is missing, the controller skips generating fleet Secrets.

## Who may write the fleet

Whoever can edit `NarwhalFleet` picks the engine image, which receives the engine API key. They can also start `hostNetwork` engine and fabric pods on fleet nodes and pass `apiKeySecret` and `controlTokenSecret` to engines and routers. In practice, write access to `NarwhalFleet` grants read access to every Secret in the namespace. Assign it via the unbound `<release>-fleet-editor` Role created by the chart. Kubernetes' built-in `edit` and `admin` roles don't include it.

The `<namespace>-narwhal` admission policy and its binding cover every pod, Job, StatefulSet, Deployment, ReplicaSet, and ephemeral container created or updated in the namespace. They enforce the Pod Security baseline rules:

- Only the controller's engine StatefulSet, fabric and `transfer-measure` gate Jobs, and their pods may use the host network or add `IPC_LOCK`. Inside those engine pods, the `checkpoint` init container may also add `CHOWN` and `FOWNER`. Other containers can't add capabilities.
- Each engine pod's attestation sidecar runs as `sidecarUser` in group `controller.runAsGroup`, while every other container in the pod runs as UID/GID `0` regardless of image defaults. Engine pods don't set supplementary groups or `fsGroup`.
- Pods can't run privileged, share the host PID or IPC namespace, bind a host port, unmask `/proc`, or run a Windows host process. They can't set an unconfined AppArmor profile, use a RuntimeClass outside `runtimeClassNames`, or set a sysctl outside the baseline safe list. They also can't set an SELinux user or role, or an SELinux type outside the standard container types.
- Pods must use the `RuntimeDefault` or a `Localhost` seccomp profile. The only exception is an engine pod requesting an `amd.com` GPU resource, which may run unconfined for ROCm launches. The controller rejects engine images whose probe reports ROCm on a non-AMD resource, or CUDA on an AMD resource.
- Every container image must be pinned by registry digest. Only the controller or an actor allowed to update the admission policy (such as the installer) can change images on the controller pod or on controller-created pods. The controller itself replaces pods by deleting them.
- Only the `<release>-controller` Deployment, its ReplicaSets, and their pods may use the controller ServiceAccount. The policy accepts a `<release>-controller` Deployment only from actors allowed to update the policy.
- Only the controller-managed router StatefulSet and its pods may run as the `narwhal-router` ServiceAccount.
- Only the controller Deployment, controller-created workloads, and the ReplicaSets and pods Kubernetes spawns for them may mount the state claim. Users who can create Jobs or pods in the namespace can't mount the state claim or the controller's token. Updates that leave a workload's pod template unchanged still pass this check.
- Among those workloads, only the controller pods mount the root of the state claim. Every other container mounts a `subPath` directory under `deploy/`.
- Users can't attach ephemeral containers to the controller pod or to protected controller-managed pods. That includes pods with the engine, router, gate, or HAProxy label, those ServiceAccounts, host networking, or the state claim mounted. A pod's ServiceAccount, host network setting, and volumes are immutable, and its component label can't be modified or removed.
- Only the Job controller can create a pod owned by a Job or labeled with `job-name` or `batch.kubernetes.io/job-name`. Updates can't add either field to an existing pod.
- The `model` volume must match the allow-lists in this section (matching the controller's check) and be mounted read-only in every container. All other volumes must be ConfigMap, Secret, emptyDir, projected, downward API, or PersistentVolumeClaim volumes.

The policy trusts the engine, router, gate, and HAProxy labels only on objects created by trusted actors. Those actors are the controller's ServiceAccount (workloads), the Deployment controller (ReplicaSets), and the Job, StatefulSet, or ReplicaSet controller (pods). It rejects anyone else who creates objects with those labels, and blocks adding or removing them on existing pods. Updates to pods are checked only for images and ephemeral containers. Direct engines use the `direct-engine` label, and the policy doesn't grant them special permissions.

Admission control can't stop a user who can act as the controller. The router NetworkPolicy also admits any pod labeled as Prometheus, unless `monitoring.enabled` is `false` or `monitoring.serviceMonitors.enabled` is `true`, in which case that label rule is omitted. Use `networkPolicy.monitoring` to allow a cluster Prometheus to scrape the routers.

The namespace needs the Pod Security `privileged` level because `baseline` blocks host networking and `IPC_LOCK` on engine pods. If your cluster defaults to `baseline`, label the namespace `pod-security.kubernetes.io/enforce=privileged`. The admission policy then enforces baseline rules on every other pod.

`helm uninstall` keeps the admission policy and its binding, the state claim, the `narwhal-router` Lease, and the `controller.narwhal-inference.com` Lease. After deleting every fleet in the namespace, delete the admission policy and binding manually:

```bash
kubectl delete validatingadmissionpolicybinding <namespace>-narwhal
kubectl delete validatingadmissionpolicy <namespace>-narwhal
```

If you don't plan to redeploy, delete the state claim or namespace as well, since run directories store run salts and key-check HMACs. After changing the model volume allow-lists, wait a few seconds for the API server to apply the updated policy.

By default, `modelVolumeSources` allows only `persistentVolumeClaim`. Other sources stay disabled until you populate their allow-lists (all empty by default):

- `hostPath`: add an allowed directory to `modelHostPathPrefixes`.
- `nfs`: add the server to `modelNfsServers` and the export path to `modelNfsPathPrefixes`.
- `csi`: add the driver name to `modelCsiDrivers`.

Because the state claim stores every run's salt and key-check HMACs, model volumes must never reach its backing storage. Don't allow-list a CSI driver that can reach the claim, or an NFS path overlapping the state claim export (like an NFS subdir provisioner root). The controller blocks overlapping NFS volumes and NFS CSI `server`/`share` attributes, but it can't inspect other CSI driver attributes or non-NFS state claims.

## Direct engines

`directEngines` replaces a fleet's attested engines with engines started straight from their container image, similar to `narwhal dev` on a host. They run on CPUs without a launch plan, attestation, or gate Jobs, so the resulting fleet omits `engine_contract`. Use them to test the chart on a cluster without GPUs. Production fleets require attested engines managed by a `NarwhalFleet`.

The chart creates these pods directly. They use the `direct-engine` component label and the `RuntimeDefault` seccomp profile, without host networking or added Linux capabilities.

`narwhal.deployment.provision.direct_engine_set.direct_values` generates these values from a backend's direct-start config (currently supported only by llama.cpp). Each pod listens on port `8080` at its pod IP and mounts the model volume read-only at `/model`. It also mounts the ReadWriteMany `narwhal-engine-shared` claim at `/narwhal-shared` for KV handoff slot files. Engine threads match the pod's whole-CPU limit. Generate the matching fleet entries with `direct_engine_set.fleet_engines`, which produces URLs of the form `http://engine-<n>.<service>.<namespace>.svc.<cluster domain>:8080` and nominal profiles.

## Values

The released chart installs with default values. Store any overrides in the git-ignored `config/helm/` directory. For every key, type, default, and validation rule, see [Helm chart values](https://docs.narwhal-inference.com/reference/configuration/helm-values/).

Key groups:

- **Images and manifest:** `images.narwhal`, `images.host`, `images.haproxy`, `images.engines`, and `releaseManifest` (set with `--set-file releaseManifest=narwhal-release-manifest.json`, and invalid manifests block only fleets pinned via `spec.release`).
- **Controller and sidecar:** `controller.runAsUser` / `controller.runAsGroup` (default `10001`), `controller.keyCheckPeriodSeconds` (`900`), `sidecarUser` (`10002`, must differ from `controller.runAsUser` and `10001`, shares primary group `controller.runAsGroup`).
- **Storage, placement, and networking:** `state.*` (default PVC `narwhal-state`, `200Gi`), `haproxy.clusterDomain` (`cluster.local`), `haproxy.disruptionBudget.enabled`, `routers.disruptionBudget.enabled`, `runtimeClassNames`, `networkPolicy.enabled`, `networkPolicy.monitoring`, and the model volume allow-lists under [Who may write the fleet](#who-may-write-the-fleet).
- **Optional modes:** `directEngines`, `gateway.*` ([Gateway](#gateway)), and `monitoring.*` ([Monitoring](#monitoring)).

## Volumes

| Workload | State volume | Other volumes |
| --- | --- | --- |
| Controller | Full volume (read-write) at `/narwhal-state` | Settings at `/etc/narwhal` |
| Engine pod, from the controller | Not mounted (`emptyDir` at `/narwhal-state`, served by the sidecar to gate Jobs) | Model volume (read-only), sidecar launch files ConfigMap (read-only) |
| Gate Job, from the controller | Required directories via `subPath` (fabric Jobs mount only their output directory) | Model volume read-only at `/model` (discovery Jobs) |
| Direct engine pod | Not mounted | Model volume (read-only) and `narwhal-engine-shared` |

## Routers

The controller deploys `router-0` and `router-1` behind the headless `routers` Service from the fleet's `routers` settings. The holder of the `narwhal-router` Lease acts as primary ([Kubernetes Lease](https://docs.narwhal-inference.com/concepts/router-failover/#kubernetes-lease)). Because Kubernetes RBAC can't scope `create` to one resource name, the chart pre-creates the Lease and grants `narwhal-router` only `get` and `update` on it. Run `helm upgrade` to recreate it if deleted.

Router pods run as UID `10001` on a read-only root filesystem, mount config from a ConfigMap, and write only to `/tmp` and `/narwhal-router` (set `routers.storageClassName` for a PVC). HAProxy runs one pod per engine node (up to two, or `haproxy.replicas`) with a PodDisruptionBudget, forwarding only `POST /v1/completions`, `POST /v1/chat/completions`, `GET /v1/models`, `GET /health`, `GET /ready`, and `GET /narwhal/targets`. The `<release>-routers` NetworkPolicy restricts ingress on port `8000` to HAProxy, gate Jobs, the peer router, Prometheus, `networkPolicy.monitoring` peers, and (under `gateway.mode: inferencePool`) `gateway.peers`.

## Gateway

`gateway.mode` (`httpRoute` or `inferencePool`) attaches an `HTTPRoute` named `<release>` to `gateway.parentRefs`, matching the HAProxy routes except `GET /narwhal/targets` (read from `src/narwhal/deployment/serving-routes.json`, linked at `files/serving-routes.json`). Other paths return 404.

- `httpRoute`: targets the `haproxy` Service.
- `inferencePool`: targets the `<release>` `InferencePool` (`failureMode: FailClose`). The `<release>-endpoint-picker` (`python -m narwhal.gateway.cli`) routes to the ready Lease holder, holding requests up to `gateway.endpointPicker.holdSeconds` (default `10`) before returning HTTP 503. Its NetworkPolicy admits `gateway.peers` on gRPC port `9002` and monitoring on port `9090`.

Tested with Istio 1.32.0, Gateway API v1.7.0, and Inference Extension v1.6.2. See [Gateway API and Istio](https://docs.narwhal-inference.com/integrations/gateway/) and [Helm chart values](https://docs.narwhal-inference.com/reference/configuration/helm-values/#gateway) for setup and all options.

## Monitoring

By default, the chart deploys Prometheus (30-day retention, `v3.16.0`) and Grafana (`13.3.2`, no image renderer) using files linked from `files/observability/`: [`prometheus.yml`](../../../src/narwhal/observability/stack/prometheus.yml), [`prometheus-alerts.yml`](../../../src/narwhal/observability/stack/prometheus-alerts.yml), and Grafana provisioning under [`src/narwhal/observability/stack/grafana`](../../../src/narwhal/observability/stack/grafana). `tools/maintenance/crd_schema.py` writes `files/observability/grafana-narwhal.json` (verified by unit test against `make observe`).

Prometheus scrapes `router-0`, `router-1`, engine targets from `/narwhal/targets` via `haproxy`, and engine attestation sidecars from the `sidecar-targets` ConfigMap (created after `discover`). Every series carries the `fleet` label. Prometheus sends the control token from `monitoring.controlTokenSecret` only to `/metrics` and `/narwhal/targets`. By default, pod affinity keeps Prometheus off router nodes.

See [Helm chart values](https://docs.narwhal-inference.com/reference/configuration/helm-values/#monitoring) for all `monitoring.*` keys (including Alertmanager, storage, anonymous access, and DCGM GPU metrics).

### The cluster's Prometheus and Grafana

On clusters running Prometheus Operator and Grafana (tested with kube-prometheus-stack `94.2.2` as release `kps`), follow [Use the cluster's Prometheus and Grafana](https://docs.narwhal-inference.com/integrations/monitoring/#use-the-clusters-prometheus-and-grafana):

```bash
helm upgrade --install narwhal oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  --namespace <namespace> --reset-then-reuse-values \
  --set monitoring.serviceMonitors.enabled=true \
  --set monitoring.serviceMonitors.labels.release=kps \
  --set monitoring.dashboardConfigMap.enabled=true \
  --set-json 'networkPolicy.monitoring=[{"namespaceSelector":{"matchLabels":{"kubernetes.io/metadata.name":"monitoring"}}}]'
```

`monitoring.serviceMonitors` requires `monitoring.dashboardConfigMap` (the bundled Grafana reads only the bundled Prometheus). When enabled, the chart skips Prometheus and renders:

- `ServiceMonitor` `<release>-routers` (selects `routers` Service port `http`)
- `PodMonitor` `<release>-sidecars` (targets container `attestation` using the controller-set `narwhal-inference.com/attestation-port` annotation)
- `ScrapeConfig` `<release>-engines` (targets `/narwhal/targets` via `haproxy:8000`, without the Operator's `namespace` label)
- `PodMonitor` `<release>-gpus` (when `monitoring.gpuMetrics.enabled` is `true`, scrapes DCGM exporters in `monitoring.gpuMetrics.namespace`)
- `PrometheusRule` `<release>-alerts` (rules from `prometheus-alerts.yml`)

Add the cluster Prometheus labels for `serviceMonitorSelector`, `podMonitorSelector` (for sidecars, GPU exporter, and endpoint picker), `scrapeConfigSelector`, and `ruleSelector` to `monitoring.serviceMonitors.labels`. A Prometheus without `scrapeConfigSelector` won't scrape engines. With `monitoring.dashboardConfigMap.enabled`, the chart skips Grafana and renders `<release>-dashboard` in Grafana's v2 format.

## Checking the chart

`make chart-check` installs the pinned helm and kubeconform into `local/bin`. It runs `helm lint --strict` and renders the chart for each of these releases:

- only the release image stamps, matching a default release install
- a release with the state claim and bundled Prometheus and Grafana
- the same release using the cluster's Prometheus and Grafana
- a release behind a Gateway, for each mode
- a release with direct engines

It validates rendered manifests against pinned Kubernetes API schemas (`yannh/kubernetes-json-schema` via `tools/maintenance/chart_check.py`), Prometheus Operator v0.95.2 CRDs (`tools/maintenance/operator_schemas.py`), and Gateway API CRDs (`tools/maintenance/gateway_crds.py`). Each release's values and manifests are saved under `runs/chart`.

Run `python -m tools.maintenance.chart_live --kubeconfig <file> --namespace <ns> --release <name>` to verify a live release against an API server. It checks controller RBAC grants, generated objects, admission-policy rejections, and model volume rules. Adding `--lifecycle <chart> <values> --upgrade-set <key>=<value>` also cycles through uninstall, install, upgrade, uninstall, and reinstall while the admission policy stays active.

`make chart-e2e` also installs pinned `kind` and `kubectl`. It deploys the chart and controller onto a kind cluster with one control plane and two workers advertising fake GPU and RDMA resources. It builds the Narwhal image from the repository `Dockerfile` and caches the default `narwhal dev` template model in `local/cache/chart-e2e/`. Without real GPUs, the controller stops at `discover`, so the test verifies the stages it can reach:

- the fleet becomes Ready up to `access`
- neither the fleet nor the chart drifts
- an edit reruns only the stages affected by the changed input
- a restarted controller adopts the running discovery Jobs without duplicating them
- `spec.stopped` deletes the workloads and keeps the volumes
- the admission policy refuses a namespace editor's forged engine pod
- deleting the fleet garbage-collects its owned objects

It also checks that the API server stores the Prometheus Operator objects.

The test requires Docker and about 3 GB of free memory. It runs two llama.cpp direct engines alongside controller-built routers and HAProxy. Routers must schedule onto separate workers without mounting a ReadWriteMany claim, and an unauthenticated `POST /narwhal/engines` request must return HTTP 401.

**Router failover.** While traffic flows through `haproxy`, the test deletes the router pod holding the Lease. The standby router must acquire the Lease, and every request must succeed within HAProxy's 10-second wait limit.

**Router drain.** The test drains both worker nodes concurrently. One router must stay ready throughout the drain, both must recover afterward, and a completion request must succeed.

**Worker failure.** The test pauses one worker without involving the controller. After the node turns `NotReady`, the Service must drop that worker's HAProxy pod. Once kube-proxy on the surviving worker updates, every request must succeed, a replacement HAProxy pod must start on the surviving worker, and `EngineNodesReady` must report the paused node.
