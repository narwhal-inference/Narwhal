---
description: Write a NarwhalFleet manifest, stage a model checkpoint, and deploy, check, or stop a Kubernetes fleet.
type: guide
---

# Deploying to Kubernetes

Define a NarwhalFleet, deploy it with `narwhal deploy run --target kubernetes`, verify requests through HAProxy, and stop or delete the fleet. `narwhal deploy` applies the NarwhalFleet and streams progress while the namespace controller runs each deployment stage.

For all manifest fields, see [NarwhalFleet](../reference/configuration/narwhalfleet.md). For command flags, see [`narwhal deploy`](../reference/cli/deploy.md).

## Prerequisites

- Complete [Helm chart installation](helm-chart.md) in the fleet namespace.
- Install `narwhal` (see [Get started](../get-started/index.md)) and `kubectl` on your workstation. `narwhal deploy` uses the current kubeconfig context, or `NARWHAL_KUBERNETES_CONTEXT` if set.
- Bind Role `<release>-fleet-editor` to your Kubernetes identity (see [Grant write access to the fleet](helm-chart.md#grant-write-access-to-the-fleet)). Also grant `get` on `pods` and `pods/log` so `narwhal deploy` can read run evidence from export Job pod logs.
- For `kubectl port-forward` testing, also grant `get` on `services`, `get` and `list` on `pods`, and `create` on `pods/portforward`.
- Create a model volume accessible from every engine node, such as a PersistentVolumeClaim in the fleet namespace.

## Write the fleet file

### Minimal fleet configuration

Each namespace holds one NarwhalFleet named `fleet`. In a minimal manifest, set the namespace, served model name, and an existing model volume (see [Stage the checkpoint](#stage-the-checkpoint)).

Save this manifest as `narwhal-fleet.yaml` and set the namespace, model name, and claim name:

```yaml
apiVersion: narwhal-inference.com/v1alpha1
kind: NarwhalFleet
metadata:
  name: fleet
  namespace: narwhal
spec:
  engines:
    model:
      name: served-model
    modelVolume:
      persistentVolumeClaim:
        claimName: models
```

An annotated copy of this manifest lives at `deploy/layouts/kubernetes/fleet.yaml` in the repository.

With these defaults, `discover` places engines on every Ready, schedulable GPU node. `fleet-limits` derives SLO targets from profiles and calibration, and the controller generates the router control token and engine API key.

### Choose the engine nodes

Skip this step if engines should run on every GPU node.

Set these fields under `spec.engines` to control placement:

| Field | Effect |
| --- | --- |
| `nodeSelector` | Restricts engine placement to nodes with matching labels. |
| `nodeCount` | Selects this many eligible nodes in name order. |
| `tolerations` | Lets engine pods and gate Jobs schedule on tainted nodes. Other scheduling constraints still apply. |
| `gpusPerEngine` | Sets each engine pod's GPU request. Each node runs as many engines as its GPUs fit. |
| `nodes` | Assigns a specific node (and optional per-engine `gpus` count) to each engine instead of selecting nodes in `discover`. |
| `resources.gpu` | Selects the GPU device plugin resource when nodes advertise more than one `<domain>/gpu` resource. |
| `resources.rdma` | Selects the remote direct memory access (RDMA) device plugin resource required by `ucx_rdma` engines. |
| `resources.runtimeClassName` | Selects the RuntimeClass when the default container runtime does not expose GPUs. |

For field types and validation rules, see [Engines and model](../reference/configuration/engines.md).

### Run mixed-size engine groups

To mix engine GPU counts on Kubernetes, set `gpus` on each entry of `spec.engines.nodes` (or set `spec.engines.gpusPerEngine` as the default).

```yaml
spec:
  engines:
    nodes:
      - node: gpu-a
        gpus: 4
      - node: gpu-b
        gpus: 2
      - node: gpu-b
        gpus: 2
```

When all engines request the same GPU count, the controller creates one `StatefulSet` named `engine` with pods `engine-1` onward. When GPU counts differ, the controller creates one `StatefulSet` per contiguous GPU-count group (`engine-gpu4`, `engine-gpu2`). Each group uses a distinct `narwhal-inference.com/engine-group` selector label and matching `ordinals.start`, so every pod name ends with its engine number (`engine-gpu4-1`, `engine-gpu2-2`). All engine pods share the `engines` headless Service, the namespace admission policy, and controller RBAC.

### Run asymmetric expert-parallel pools

Set `role: decode` and `pin: true` in `spec.engines.nodes` to pair a wide expert-parallel decode engine with elastic swing engines. See the annotated [asymmetric-ep reference manifest](https://github.com/narwhal-inference/Narwhal/blob/main/deploy/layouts/asymmetric-ep/fleet.yaml).

```yaml
spec:
  engines:
    nodes:
      - node: gpu-a
        gpus: 4
        role: decode
        pin: true
      - node: gpu-b
        gpus: 2
      - node: gpu-c
        gpus: 2
    launch:
      - name: NARWHAL_NODE_1_TENSOR_PARALLEL_SIZE
        value: "1"
      - name: NARWHAL_NODE_1_DATA_PARALLEL_SIZE
        value: "4"
      - name: NARWHAL_NODE_1_EXPERT_PARALLEL
        value: "true"
      - name: NARWHAL_NODE_2_TENSOR_PARALLEL_SIZE
        value: "2"
      - name: NARWHAL_NODE_3_TENSOR_PARALLEL_SIZE
        value: "2"
```

`narwhal deploy plan --target kubernetes --model <config.json>` validates every active prefill-to-decode pair against backend KV connector rules:

- Tensor-parallel divisibility and decode context-parallel size compatibility.
- Grouped-query attention KV head limits, or Multi-head Latent Attention compatibility.
- Matching block or page sizes across paired engines.
- Survival floors so remaining swing engines still meet `spec.controller.minPrefill` and `spec.controller.minDecode` if a pinned decode engine leaves.

At runtime, draining or ejecting the pinned decode engine wakes the role controller immediately. The controller promotes a surviving swing engine to decode without waiting for cooldown or dwell timers.

### Pin the release

Skip this step to use the chart's default images.

Set `spec.release.version` and `spec.release.manifestSha256` to pin the fleet to a verified Narwhal release. The controller rejects the fleet unless the chart's `releaseManifest` value matches `manifestSha256`. See [Verifying a release](release.md).

## Stage the checkpoint

The controller mounts `spec.engines.modelVolume` read-only at `/model` in every engine pod. Set one volume source: `persistentVolumeClaim`, `hostPath`, `nfs`, or `csi`. By default, the chart allows only `persistentVolumeClaim` (see [Allow the model volume source](helm-chart.md#allow-the-model-volume-source)).

### Stage the checkpoint manually

Copy the checkpoint into the volume before the first run, with `config.json` at its root, and omit `spec.engines.model.fetch` (see the [Kubernetes quick start](../get-started/kubernetes-quick-start.md)). If you omit `spec.engines.model.treeSha256`, the first successful `discover` stage hashes the file tree on every engine node and records the digest in `status.model.treeSha256`. Later `discover` runs reject any different tree.

### Configure the checkpoint source

Set `spec.engines.model.fetch` to download the checkpoint during the `model` stage before `discover`. The controller runs a writable model-fetch Job (one Job per engine node for `hostPath` volumes) from either source:

| Source | Fetches |
| --- | --- |
| `hf://<owner>/<name>` | A Hugging Face Hub repository at the `revision` commit |
| `s3://<bucket>/<prefix>` | Every object under the prefix in an S3-compatible bucket |

Set `spec.engines.model.treeSha256` whenever you configure `fetch` so the `model` stage can verify the downloaded files. Set `revision` to the full 40-character commit hash. If the volume already holds the expected model, the `model` stage skips the download.

To fetch a Hugging Face Hub repository:

```yaml
spec:
  engines:
    model:
      name: served-model
      treeSha256: <model_tree_sha256>
      fetch:
        source: hf://<owner>/<name>
        revision: <commit>
```

For a private repository or bucket, store the credentials in a Secret and reference it in `fetch.tokenSecret`. Use a Hub token for Hugging Face, or `<access key ID>:<secret access key>` (plus `:<session token>` for temporary credentials) for S3. Only the model-fetch Job reads this Secret.

```bash
kubectl create secret generic model-token --namespace narwhal \
  --from-literal=token=<token>
```

```yaml
      fetch:
        tokenSecret:
          name: model-token
          key: token
```

### Keep checkpoints warm in host RAM

Skip this step unless you cordon and restore engines for elastic capacity.

Set `spec.engines.warmStandby` to mount a memory-backed `emptyDir` volume with `sizeLimit` on every engine pod:

```yaml
spec:
  engines:
    warmStandby:
      enabled: true
      sizeLimit: 96Gi
      minHostRamReserveGib: 32
```

During `discover`, the controller checks per-node `MemAvailable` against every engine placed on that node. It refuses to pin shards if free host RAM would fall below `minHostRamReserveGib`. Set `tmpfsPath` to a pre-mounted node `tmpfs` directory allowed by `modelVolumeSources` and `modelHostPathPrefixes` to retain cached shards across pod deletion. Leaving `warmStandby` unset or `enabled: false` keeps engine pod manifests unchanged. See [Cordon and restore with warm standby](../operate/membership.md#cordon-and-restore-with-warm-standby) and [Engines and model](../reference/configuration/engines.md#warm-standby).

### Autoscale swing engines

Skip this step to keep a fixed engine count.

Set `spec.autoscaling` to adjust unpinned swing engines from live router demand:

```yaml
spec:
  autoscaling:
    enabled: true
    minEngines: 2
    maxEngines: 8
    targetUtilization: "0.75"
    scaleDownStabilizationS: "300.0"
    swingShapes:
      - gpu2
```

`narwhal deploy plan` validates `minEngines`, `maxEngines`, `targetUtilization`, and `swingShapes` offline before touching the cluster. The controller rejects `minEngines` below `controller.minPrefill` plus `controller.minDecode` and rejects pinned or unknown shapes in `swingShapes`.

While serving, the controller coordinates only with the router holding Lease `narwhal-router` and updates `status.autoscaling`. Membership changes reuse `/narwhal-state` profiles without spawning `discover`, `profile`, or `preflight` gate Jobs. When a fleet supplies a custom `spec.controlTokenSecret`, grant the controller ServiceAccount `get` access on that Secret so the autoscaler can call the primary router.

- With `spec.engines.warmStandby.enabled` set to `true`, the controller cordons idle swing pods after `scaleDownStabilizationS` and restores them from host RAM on demand.
- Without warm standby, the controller scales unpinned swing `StatefulSet` `spec.replicas` and runs live router `join` and `remove` calls.
- If `router-0` fails over to `router-1` mid-scale, the controller switches to the new Lease holder and completes the transition without stranding pods.

See [NarwhalFleet](../reference/configuration/narwhalfleet.md#specautoscaling) and [Autoscale swing engines](../operate/membership.md#autoscale-swing-engines).

## Supply your own secrets

Skip this step to let the controller generate fleet-owned Secrets `narwhal-router-token` (key `token`) and `narwhal-engine-key` (key `key`). The controller always generates the attestation key in `narwhal-attestation-key` (key `key`). See [Signed attestations](../concepts/attestation.md#signed-attestations).

Each secret value must contain at least 32 random bytes. Control tokens require at least 64 hex digits or 43 base64url characters. Generate one with Python:

```bash
python -c 'import secrets; print(secrets.token_hex(32))'
```

Create a Secret for each credential and reference them in the manifest. Use distinct Secret keys for `controlTokenSecret` and `engines.apiKeySecret`:

```yaml
spec:
  controlTokenSecret:
    name: <secret>
    key: <key>
  engines:
    apiKeySecret:
      name: <secret>
      key: <key>
```

If you set `spec.controlTokenSecret`, point `monitoring.controlTokenSecret` in the Helm release at the same Secret and key so Prometheus can scrape the routers. Replace `<version>` with the installed chart version:

```bash
helm upgrade narwhal oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  --namespace narwhal --reset-then-reuse-values \
  --set monitoring.controlTokenSecret.name=<secret> \
  --set monitoring.controlTokenSecret.key=<key>
```

To rotate a credential, point the fleet at a new Secret, and update `monitoring.controlTokenSecret` when rotating the control token. The controller mounts Secrets into pods as files instead of environment variables. See [Security model](../concepts/security.md#credentials-in-containers) for credential scope.

<a id="set-the-routers-and-haproxy"></a>

## Configure routers and HAProxy

Skip this step to keep the defaults.

The controller runs two routers (`router-0` and `router-1`) behind HAProxy on the `haproxy` Service at port 8000. HAProxy accepts HTTP/1.0 and HTTP/1.1 only, and returns `HTTP/1.1 405 Method Not Allowed` if a client sends the HTTP/2 preface.

| Field | Default | Effect |
| --- | --- | --- |
| `spec.routers.storageClassName` | None | Gives each router a PersistentVolumeClaim for its journal and handoff state instead of a node-local `emptyDir`. Requires `spec.routers.size`. |
| `spec.routers.size` | `1Gi` | Sets the claim request or `emptyDir` size limit. |
| `spec.routers.args` | None | Adds `narwhal-serve` flags such as `--lease-ttl 6`. |
| `spec.routers.requests` | `cpu: 500m`, `memory: 512Mi` | Sets CPU and memory requests per router container. |
| `spec.haproxy.replicas` | One per engine node, max 2 | Sets the HAProxy pod count. |
| `spec.haproxy.clusterDomain` | `cluster.local` | Sets the cluster DNS domain. |
| `spec.haproxy.requests` | `cpu: 100m`, `memory: 256Mi` | Sets CPU and memory requests per HAProxy container. |

For primary election details, see [Router lease and failover](../concepts/router-failover.md).

## Deploy the fleet

### Preview the run

Validate the fleet file, run a server-side dry-run against the API server, and list which stages `run` would execute without modifying the cluster:

```bash
narwhal deploy plan --target kubernetes
```

`plan`, `run`, `status`, and `down` read `narwhal-fleet.yaml` in the current directory unless you pass `--fleet` or `--run`. Pass `--model` with a local model directory or `config.json` to check whether the first-token budget fits your TTFT target.

### Run the fleet

```bash
narwhal deploy run --target kubernetes
```

`run` applies the NarwhalFleet with server-side apply and watches the controller until the fleet becomes ready or stalls. It prints one line per stage transition with the current state and passed count. When every stage through `router-start` passes, `run` prints the checked engine count and exits.

`run` saves the run record and completed attempt evidence under `.narwhal/runs/<namespace>`, or at the path passed to `--run`.

The controller executes stages in order: `access`, `model`, `discover`, `engine-prepare`, `install`, `engine-start`, `engine-check`, `cache-capture`, `transfer-measure`, `cache-groups`, `fabric-budget`, `fabric-edge`, `attest-capture`, `sidecar-start`, `sidecar-verify`, `finalize-fleet`, `profile`, `calibrate`, `fleet-limits`, `preflight`, and `router-start`. The controller skips `model` when `spec.engines.model.fetch` is unset, and skips `cache-capture` or `transfer-measure` when the engine backend does not support them. See [Deployment stages](../reference/stages.md).

`run` waits up to 86400 seconds unless you override `--timeout`. Interrupting `run` stops local log output while the controller continues reconciling in the cluster.

If a stage fails, the controller marks the fleet `Stalled` and `run` prints the failed stage, reason, and evidence directory. Fix the failure and rerun the command to resume from that stage. See [Kubernetes fleets](../troubleshooting/kubernetes.md) and [Rerunning a deployment](rerun.md).

!!! note

    If another field manager (such as `kubectl apply` or a GitOps tool) owns fields under `spec`, `run` skips applying changes and only watches progress. Update the fleet through that manager instead.

### Check the fleet

```bash
narwhal deploy status --target kubernetes --fleet narwhal-fleet.yaml
```

`status` refreshes local evidence, prints fleet conditions and stage states from the run record, and checks that pods from the run are still running. For a healthy serving fleet, the first line ends with `serving`.

You can also inspect the NarwhalFleet condition directly with `kubectl`:

```bash
kubectl get narwhalfleet fleet --namespace narwhal
```

For output columns and status conditions, see [NarwhalFleet status](../reference/configuration/status.md).

### Send a request

Forward a local workstation port to HAProxy in one terminal:

```bash
kubectl port-forward --address 127.0.0.1 --namespace narwhal svc/haproxy 18000:8000
```

In a second terminal, query `/ready` through HAProxy:

```bash
curl -fsS http://127.0.0.1:18000/ready
```

HAProxy forwards `POST /v1/completions`, `POST /v1/chat/completions`, `GET /v1/models`, `GET /health`, `GET /ready`, and `GET /narwhal/targets` to the primary router, and returns HTTP 404 for all other paths. `GET /narwhal/targets` requires the control token, which Prometheus sends. See [Completion routes](../reference/http-api/completions.md) for request schemas.

## Remove the fleet

### Stop the fleet

```bash
narwhal deploy down --target kubernetes --fleet narwhal-fleet.yaml
```

`down` sets `spec.stopped` and waits up to 900 seconds for the controller to stop the fleet. The controller stops the routers, HAProxy, engines, and Jobs, and keeps all volumes intact. `down` reports each pod as stopped or not running. Run `narwhal deploy run --target kubernetes` later to start the fleet again.

### Delete the fleet

!!! warning

    `down --delete` deletes the NarwhalFleet after stopping it. Kubernetes garbage collection then removes every object owned by the fleet, including controller-generated Secrets.

```bash
narwhal deploy down --target kubernetes --fleet narwhal-fleet.yaml --delete
```

`down --delete` leaves the state claim and model volume in place. Because the local run directory remains bound to the deleted fleet, pass a new `--run` path if you deploy a replacement fleet. To remove the controller as well, see [Uninstall the chart](helm-chart.md#uninstall-the-chart).
