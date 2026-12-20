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

Whoever can edit `NarwhalFleet` picks the engine image, which receives the engine API key. They can also start `hostNetwork` engine and fabric pods on fleet nodes and pass `apiKeySecret` and `controlTokenSecret` to engines and routers. In practice, write access to `NarwhalFleet` grants read access to every Secret in the namespace. Assign it via the `<release>-fleet-editor` Role, which the chart creates unbound. Kubernetes' built-in `edit` and `admin` roles don't include it.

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

You don't need to set any of these values with the released chart. If you write a values file, keep it in the git-ignored `config/helm/` directory.

| Value | Meaning |
| --- | --- |
| `images.narwhal` | Narwhal image pinned by registry digest (`<repository>@sha256:<hex>`). Used by the controller, routers, gate Jobs, export Jobs, and attestation sidecars. |
| `images.host` | narwhal-host image pinned by registry digest. Fabric Jobs run `ib_write_bw`, `iperf3`, and `ip` from it. Overridden by `spec.images.host` on a fleet. |
| `images.haproxy` | HAProxy image pinned by registry digest (default: the release's `haproxy:3.4-alpine`). Overridden by `spec.images.haproxy` on a fleet. |
| `images.engines` | Tested engine images pinned by registry digest under `vllm`, `sglang`, and `trtllm`, matching the release manifest's `engines` map. Overridden per backend by `spec.engines.image`. |
| `releaseManifest` | Release manifest pinned by `spec.release` (pass via `--set-file releaseManifest=narwhal-release-manifest.json`). The controller rejects pinned fleets until the SHA-256 matches, then fills in omitted images from the manifest. An invalid manifest affects only pinned fleets. Default: empty. |
| `controller.runAsUser`, `controller.runAsGroup` | Non-root UID and GID for the controller (default: `10001`). This group owns run directories on the state volume. |
| `controller.keyCheckPeriodSeconds` | Interval in seconds between engine API key checks (default: `900`). Each check runs a Job. Editing the fleet or updating the `requested-at` annotation also triggers a check. |
| `controller.resources`, `controller.nodeSelector`, `controller.tolerations` | Resource requests/limits and placement for the controller pod. |
| `directEngines` | Direct-start engine configs generated by `direct_values`. |
| `state.claimName`, `state.storageClassName`, `state.size` | State PVC name (default: `narwhal-state`), ReadWriteMany storage class (uses the cluster default when unset), and size (default: `200Gi`). |
| `haproxy.clusterDomain` | Cluster DNS domain used in Prometheus scrape targets (default: `cluster.local`). |
| `haproxy.disruptionBudget.enabled` | Limits voluntary evictions to one HAProxy pod at a time. Default: `true`. |
| `routers.disruptionBudget.enabled` | Limits voluntary evictions to one router pod at a time. Default: `true`. |
| `modelVolumeSources`, `modelHostPathPrefixes`, `modelNfsServers`, `modelNfsPathPrefixes`, `modelCsiDrivers` | Model volume allow-lists. See [Who may write the fleet](#who-may-write-the-fleet). |
| `sidecarUser` | Non-root user for each engine pod's attestation sidecar (default `10002`). Must differ from `controller.runAsUser` and `10001` (the Narwhal image user). Shares primary group `controller.runAsGroup` with the controller, routers, and gate Jobs to expose published attestations. |
| `runtimeClassNames` | Allowed RuntimeClasses for pods in the namespace, such as `["nvidia"]`. Empty by default (only the default runtime is permitted). |
| `networkPolicy.enabled` | Restrict router ingress to HAProxy, gate Jobs, the peer router, and Prometheus (default: `true`). |
| `networkPolicy.monitoring` | Extra NetworkPolicy peers allowed to reach the routers, such as a cluster Prometheus namespace. |
| `monitoring` | Prometheus and Grafana settings. See [Monitoring](#monitoring). |
| `gateway` | Gateway API `HTTPRoute` or `InferencePool` settings. See [Gateway](#gateway). |

## Volumes

| Workload | State volume | Other volumes |
| --- | --- | --- |
| Controller | Full volume (read-write) at `/narwhal-state` | Settings at `/etc/narwhal` |
| Engine pod, from the controller | Not mounted. Records and sidecar evidence stay in an `emptyDir` at `/narwhal-state`, served by the sidecar to gate Jobs | Model volume (read-only) and sidecar launch files from a ConfigMap (read-only) |
| Gate Job, from the controller | Only required directories, each via `subPath`. Fabric Jobs mount only their output directory | Discovery Jobs mount the model volume read-only at `/model` |
| Direct engine pod | Not mounted | Model volume (read-only) and `narwhal-engine-shared` |

## Routers

The controller deploys `router-0` and `router-1` behind the headless `routers` Service, configured from the fleet's `routers` settings.

The router holding the `narwhal-router` Lease acts as primary. See [Kubernetes Lease](https://docs.narwhal-inference.com/concepts/router-failover/#kubernetes-lease). Because Kubernetes RBAC can't restrict `create` to one resource name, the chart pre-creates the Lease. It also creates the `narwhal-router` ServiceAccount, Role, and RoleBinding with only `get` and `update` on that Lease. Run `helm upgrade` to recreate the Lease if it's deleted.

Router pods run as UID 10001 on a read-only root filesystem, and only the router container mounts the ServiceAccount token. Routers read their fleet file, profiles, and calibration from a ConfigMap instead of mounting the state claim, and write only to `/tmp` and `/narwhal-router`. Set `routers.storageClassName` to use a PersistentVolumeClaim for `/narwhal-router` instead of the default `emptyDir`.

The controller places HAProxy in front of the routers: one pod per engine node (up to two), unless `haproxy.replicas` overrides the count. Pods spread across nodes, and the chart's PodDisruptionBudget prevents node drains from evicting both at once.

HAProxy forwards `POST /v1/completions`, `POST /v1/chat/completions`, `GET /v1/models`, `GET /health`, `GET /ready`, and `GET /narwhal/targets`, returning HTTP 404 for everything else. The `<release>-routers` NetworkPolicy restricts ingress on router port `8000` to HAProxy, gate Jobs, the peer router, the bundled Prometheus, `networkPolicy.monitoring` peers, and (under `gateway.mode: inferencePool`) `gateway.peers`. Your cluster CNI must enforce NetworkPolicies for this restriction to take effect.

## Gateway

`gateway.mode` exposes the fleet through an existing Gateway API Gateway. Both modes render an `HTTPRoute` named `<release>` attached to `gateway.parentRefs`. It matches the same HTTP methods and exact paths that HAProxy forwards, except for `GET /narwhal/targets` (which stays internal for Prometheus scraping). Both the chart and HAProxy's route filter (`narwhal.deployment.balancer`) read this list from `src/narwhal/deployment/serving-routes.json` (linked at `files/serving-routes.json`). All other paths, including `/narwhal/*`, return 404 at the Gateway.

- `httpRoute`: routes traffic to the `haproxy` Service.
- `inferencePool`: routes traffic to the `<release>` `InferencePool` (`inference.networking.k8s.io/v1`), targeting router pods on port `8000`. The `<release>-endpoint-picker` Deployment and Service send each request to the ready router pod holding the `narwhal-router` Lease. If no ready router holds the Lease, the picker queues requests for up to `gateway.endpointPicker.holdSeconds` before returning HTTP 503. The pool's `failureMode` is `FailClose`. The picker runs `python -m narwhal.gateway.cli` from `images.narwhal`. Its NetworkPolicy allows `gateway.peers` on gRPC port `9002` and monitoring peers on metrics port `9090`. Meanwhile, the router NetworkPolicy allows `gateway.peers` on port `8000`. When `monitoring.serviceMonitors.enabled` is `true`, the `<release>-endpoint-picker` PodMonitor scrapes the picker.

Tested with Istio 1.32.0, Gateway API v1.7.0 standard-channel CRDs, and the Inference Extension v1.6.2 `InferencePool` CRD. See [Gateway API and Istio](https://docs.narwhal-inference.com/integrations/gateway/) to configure either mode and route by model name.

| Value | Meaning |
| --- | --- |
| `gateway.mode` | `""` (default), `httpRoute`, or `inferencePool`. |
| `gateway.parentRefs` | Route `parentRefs`, such as `[{"name": "inference", "namespace": "gateway"}]`. Required when `gateway.mode` is set. |
| `gateway.hostnames` | Hostnames matched by the route. Empty matches all listener hostnames. |
| `gateway.headers` | Extra HTTP header matches required on every route, such as `[{"name": "X-Gateway-Model-Name", "value": "<model>"}]`. |
| `gateway.peers` | NetworkPolicy peers selecting the Gateway pods. Required with `inferencePool` when `networkPolicy.enabled` is `true`. |
| `gateway.endpointPicker.replicas` | Endpoint picker replica count (default: `2`). |
| `gateway.endpointPicker.leaseSafetyMargin` | Seconds subtracted (plus 0.5 s) from the Lease duration before the picker stops routing to an unrenewed holder (default: `1`). The controller rejects fleets whose router `--lease-safety-margin` exceeds this value (default `1` unless set in `spec.routers.args`). |
| `gateway.endpointPicker.holdSeconds` | Seconds the picker holds a request while no ready router holds the Lease before returning HTTP 503. Default `10` (matches HAProxy). |
| `gateway.endpointPicker.resources`, `nodeSelector`, `tolerations` | Resource requests/limits and placement for endpoint picker pods. |

## Monitoring

By default, the chart runs Prometheus and Grafana using the files staged by `make observe`: [`prometheus.yml`](../../../src/narwhal/observability/stack/prometheus.yml), [`prometheus-alerts.yml`](../../../src/narwhal/observability/stack/prometheus-alerts.yml), and Grafana provisioning under [`src/narwhal/observability/stack/grafana`](../../../src/narwhal/observability/stack/grafana). The chart links them from `files/observability/`.

Prometheus scrapes `router-0` and `router-1` by pod DNS name. It discovers engine targets from `/narwhal/targets` on the active router via the `haproxy` Service and scrapes each engine once. Both `/metrics` and `/narwhal/targets` require the control token, which Prometheus mounts from `monitoring.controlTokenSecret` and sends only to those endpoints.

Prometheus also scrapes each engine pod's attestation sidecar at `engine-<n>.engines.<namespace>.svc:<attestation port>` to collect container restart counts and drive the `NarwhalHostDown` alert. After the `discover` stage passes, the controller writes the sidecar list to the `sidecar-targets` ConfigMap, which Prometheus mounts as `sidecars.json` (skipping sidecar scrapes until it exists). Every metric series carries the `fleet` label. The `prometheus` (port `9090`) and `grafana` (port `3000`) Services expose the UIs inside the namespace. Grafana requires login unless `monitoring.grafana.anonymous` is enabled. The chart doesn't deploy the Grafana image renderer.

The rendered dashboard lives at `files/observability/grafana-narwhal.json`. `tools/maintenance/crd_schema.py` generates it, and a unit test verifies it matches the output of `make observe`.

| Value | Meaning |
| --- | --- |
| `monitoring.enabled` | Deploy bundled Prometheus and Grafana (default: `true`). |
| `monitoring.fleet` | Value of the `fleet` label added to every series, letting one Prometheus and dashboard track multiple fleets. Defaults to the release name. |
| `monitoring.controlTokenSecret` | `{"name", "key"}` referencing the control token Secret. Must match `spec.controlTokenSecret` on the `NarwhalFleet`. Defaults to `narwhal-router-token` (key `token`), which the controller generates. Used by Prometheus or the operator monitors to scrape routers. |
| `monitoring.alertmanagerUrl` | Alertmanager URL (`http(s)://HOST:PORT` with an optional path) for the bundled Prometheus. When unset, alerts appear only on the Prometheus alerts page. Disallowed with `monitoring.serviceMonitors.enabled`, where the cluster Prometheus manages Alertmanager routing. |
| `monitoring.prometheus.image`, `monitoring.grafana.image` | Prometheus and Grafana images pinned by registry digest (defaults: Prometheus `v3.16.0` and Grafana `13.3.2`). |
| `monitoring.grafana.admin` | `{"secretName", "userKey", "passwordKey"}` pointing to an existing Secret for Grafana's admin login (all three keys required). When unset, the controller creates `grafana-admin`. See [Controller](#controller). |
| `monitoring.grafana.anonymous` | Allow anyone who can reach Grafana to view dashboards without signing in (default: `false`). |
| `monitoring.prometheus.storage`, `monitoring.grafana.storage` | `{"storageClassName", "size"}` for a ReadWriteOnce data PVC. When unset, data is ephemeral to the pod. With `monitoring.grafana.storage`, an init container resets Grafana's admin password from the login Secret on each start. |
| `monitoring.prometheus.resources`, `monitoring.grafana.resources` | Container `requests` and `limits`. |
| `monitoring.prometheus.nodeSelector`, `monitoring.prometheus.tolerations`, `monitoring.prometheus.affinity` | Placement for the Prometheus pod. By default, pod affinity avoids scheduling Prometheus on router nodes so losing the active router's node doesn't silence its alerts. Setting `affinity` replaces that default. |
| `monitoring.serviceMonitors.enabled` | Use the cluster's Prometheus Operator instead of bundled Prometheus (default: `false`). |
| `monitoring.serviceMonitors.labels` | Labels applied to monitors and `PrometheusRule` so the cluster Prometheus selects them. |
| `monitoring.gpuMetrics.enabled` | Scrape engine GPUs from NVIDIA Data Center GPU Manager (DCGM) exporter pods run by the GPU Operator (default: `false`). With bundled Prometheus, the chart also creates the `prometheus` ServiceAccount, Role, and RoleBinding to read pods in the exporter namespace. |
| `monitoring.gpuMetrics.namespace`, `monitoring.gpuMetrics.podLabels`, `monitoring.gpuMetrics.port` | Exporter namespace, pod labels, and metrics port name (defaults: `gpu-operator`, `app: nvidia-dcgm-exporter`, and `metrics`). |
| `monitoring.dashboardConfigMap.enabled` | Use the cluster's Grafana instead of bundled Grafana (default: `false`). |
| `monitoring.dashboardConfigMap.label`, `monitoring.dashboardConfigMap.labelValue` | Label watched by the cluster Grafana dashboard sidecar (default: `grafana_dashboard: "1"`). |

Prometheus retains 30 days of samples. Changing configuration or the dashboard triggers a restart of the pod that reads it.

### The cluster's Prometheus and Grafana

On a cluster that already runs the Prometheus Operator and Grafana (such as kube-prometheus-stack), the chart can integrate with them instead of deploying its own. The tested setup is kube-prometheus-stack 94.2.2 installed as release `kps`, as shown in [Use the cluster's Prometheus and Grafana](https://docs.narwhal-inference.com/integrations/monitoring/#use-the-clusters-prometheus-and-grafana). Pass labels matching that release and admit the `monitoring` namespace via `networkPolicy.monitoring`:

```bash
helm upgrade --install narwhal oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  --namespace <namespace> --reset-then-reuse-values \
  --set monitoring.serviceMonitors.enabled=true \
  --set monitoring.serviceMonitors.labels.release=kps \
  --set monitoring.dashboardConfigMap.enabled=true \
  --set-json 'networkPolicy.monitoring=[{"namespaceSelector":{"matchLabels":{"kubernetes.io/metadata.name":"monitoring"}}}]' 
```

The bundled Grafana reads only the bundled Prometheus, so `monitoring.serviceMonitors` requires `monitoring.dashboardConfigMap`. You can enable `monitoring.dashboardConfigMap` alone to keep the bundled Prometheus.

When `monitoring.serviceMonitors.enabled` is `true`, the chart skips deploying Prometheus and renders these objects from `prometheus.yml` and `prometheus-alerts.yml`:

| Object | What it scrapes or holds |
| --- | --- |
| `ServiceMonitor` `<release>-routers` | Both routers via the `routers` Service on port `http`. |
| `PodMonitor` `<release>-sidecars` | The `attestation` container on each engine pod at `engine-<n>.engines.<namespace>.svc:<attestation port>`. The controller sets the port in `narwhal-inference.com/attestation-port` when pinning the pod to a node and omits pods without it. The admission policy lets only the controller set that annotation. |
| `ScrapeConfig` `<release>-engines` | Engines returned by `/narwhal/targets`, fetched through the `haproxy` Service on port `8000`. |
| `PodMonitor` `<release>-gpus` | With `monitoring.gpuMetrics.enabled`, DCGM exporter pods in `monitoring.gpuMetrics.namespace`. Retains series for the fleet's engine pods. |
| `PrometheusRule` `<release>-alerts` | Alert rules from `prometheus-alerts.yml`, unchanged. |

The `ServiceMonitor` selects routers labeled `app.kubernetes.io/name: narwhal` and `app.kubernetes.io/component: router` on the `routers` Service's `http` port. The `<release>-sidecars` `PodMonitor` targets the `attestation` container on pods labeled `app.kubernetes.io/component: engine`. HAProxy doesn't expose its own metrics.

Each target receives the same job name, address, `fleet` label, and 5-second scrape interval from `prometheus.yml` (required by the router alert rules). The Prometheus Operator also adds a `namespace` label to router and sidecar series. Engine series from `ScrapeConfig` don't include a `namespace` label.

The `ServiceMonitor` and `ScrapeConfig` authenticate with the control token from `monitoring.controlTokenSecret`, which the Prometheus Operator reads from the release namespace.

The cluster Prometheus selects objects matching its `serviceMonitorSelector`, `podMonitorSelector` (for sidecars, GPU exporter, and endpoint picker), `scrapeConfigSelector`, and `ruleSelector`. Add those selector labels to `monitoring.serviceMonitors.labels`. A Prometheus without a `scrapeConfigSelector` won't scrape engines. Use `networkPolicy.monitoring` to let the cluster Prometheus reach the routers through the NetworkPolicy.

Multiple fleets can share one Prometheus: every series carries a `fleet` label, and all rules match and aggregate within a single fleet. Each release deploys the same `PrometheusRule`, and Alertmanager deduplicates identical alerts.

When `monitoring.dashboardConfigMap.enabled` is `true`, the chart skips deploying Grafana and renders the dashboard into the `<release>-dashboard` ConfigMap, labeled for the Grafana dashboard sidecar. The dashboard uses Grafana's v2 format, which your Grafana version must support. Select the cluster's Prometheus in the dashboard data source variable.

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

**Router drain.** The test drains both worker nodes at the same time. One router must stay ready throughout the drain, both must recover afterward, and a completion request must succeed.

**Worker failure.** The test pauses one worker without involving the controller. After the node turns `NotReady`, the Service must drop that worker's HAProxy pod. Once kube-proxy on the surviving worker updates, every request must succeed, a replacement HAProxy pod must start on the surviving worker, and `EngineNodesReady` must report the paused node.
