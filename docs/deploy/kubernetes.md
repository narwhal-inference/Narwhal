---
description: Write a NarwhalFleet manifest, stage a model checkpoint, and deploy, check, or stop a Kubernetes fleet.
type: guide
---

# Deploying to Kubernetes

Write a NarwhalFleet for a cluster of GPU nodes, deploy it with `narwhal deploy run --target kubernetes`, send a request through HAProxy, and stop the fleet. The namespace controller executes deployment stages while the CLI applies the resource and monitors progress.

For every resource field, see [NarwhalFleet](../reference/configuration/narwhalfleet.md). For CLI options, see [`narwhal deploy`](../reference/cli/deploy.md).

## Prerequisites

- Complete [Helm chart installation](helm-chart.md) in the fleet's namespace.
- Complete [Get started](../get-started/index.md) on the workstation.
- Install `kubectl` on the workstation. `narwhal deploy` uses the current kubeconfig context, or `NARWHAL_KUBERNETES_CONTEXT` if set.
- Bind Role `<release>-fleet-editor` to the workstation's identity (see [Grant write access to the fleet](helm-chart.md#grant-write-access-to-the-fleet)). It also needs `get` on `pods` and `pods/log` so `narwhal deploy` can read run evidence from the export Job pod logs.
- To test via port-forward, also grant `get` on `services`, `get` and `list` on `pods`, and `create` on `pods/portforward`.
- Create a model volume mountable by every engine node, such as a PersistentVolumeClaim in the namespace.

## Write the fleet file

### Minimal fleet configuration

Each namespace holds one NarwhalFleet named `fleet`. You only need to supply the served model name and model volume.

The model volume must exist before `run`. Populate it in one of two ways:

- **Manual copy**: Copy the checkpoint into the volume before `run`. Because the manifest only references the volume name, you can write it before or after copying. The [Kubernetes quick start](../get-started/kubernetes-quick-start.md) copies first.
- **Fetch during deployment**: Configure `spec.engines.model.fetch` to download the checkpoint during the `model` stage.

[Stage the checkpoint](#stage-the-checkpoint) covers both options. Save this manifest as `narwhal-fleet.yaml` and fill in the three values:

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

The repository has the same manifest with comments in `deploy/layouts/kubernetes/fleet.yaml`.

With just those fields, `discover` schedules engines on every Ready, schedulable GPU node. `fleet-limits` derives SLO targets from profiles and calibration, and the controller generates the router control token and engine API key.

### Choose the engine nodes

Skip this step if engines should run on every GPU node.

Set these fields in `spec.engines` to control placement:

| Field | Effect |
| --- | --- |
| `nodeSelector` | Restricts engine placement to nodes with matching labels. |
| `nodeCount` | Selects this many eligible nodes in name order. |
| `tolerations` | Allows engine pods and gate Jobs to schedule on tainted nodes. Other scheduling constraints still apply. |
| `gpusPerEngine` | Sets each engine pod's GPU request. Each node runs as many engines as its GPUs fit. |
| `nodes` | Assigns a specific node per engine, overriding `discover`. |
| `resources.gpu` | Specifies the GPU device plugin resource when nodes advertise more than one `<domain>/gpu` resource. |
| `resources.rdma` | Specifies the remote direct memory access (RDMA) device plugin resource required by `ucx_rdma` engines. |
| `resources.runtimeClassName` | Specifies the RuntimeClass when the default container runtime does not expose GPUs. |

For field types and rules, see [Engines and model](../reference/configuration/engines.md).

### Pin the release

Skip this step to use the chart's default images.

`spec.release` pins the fleet to a Narwhal release via `version` and `manifestSha256`. The controller rejects the fleet until the chart's `releaseManifest` value matches that SHA-256. See [Verifying a release](release.md).

## Stage the checkpoint

`spec.engines.modelVolume` mounts the checkpoint read-only at `/model` in every engine pod. Set exactly one source: `persistentVolumeClaim`, `hostPath`, `nfs`, or `csi`. Only `persistentVolumeClaim` is allowed until the cluster administrator enables others (see [Allow the model volume source](helm-chart.md#allow-the-model-volume-source)).

Populate the volume using one of these methods.

### Stage the checkpoint manually

Copy the checkpoint into the volume before the first run, with `config.json` at its root, and omit `spec.engines.model.fetch`. Without `spec.engines.model.treeSha256`, the first successful `discover` hashes the tree on every engine node and records it in `status.model.treeSha256`. Later runs reject any different tree.

### Configure the checkpoint source

When `spec.engines.model.fetch` is set, the `model` stage downloads the checkpoint before `discover` using a writable model-fetch Job. For `hostPath` volumes, one Job runs per engine node. Supported `source` values:

| Source | Fetches |
| --- | --- |
| `hf://<owner>/<name>` | A Hugging Face Hub repository at the `revision` commit |
| `s3://<bucket>/<prefix>` | Every object under the prefix in an S3-compatible bucket |

Set `spec.engines.model.treeSha256` whenever using `fetch` so the `model` stage can verify the downloaded files. Set `revision` to the full 40-character commit hash. If the volume already holds the expected model, the stage skips the download.

This example fetches a Hub repository:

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

For a private source, create a Secret holding the access token and reference it in `fetch.tokenSecret`. Use a Hub token for Hugging Face, or `<access key ID>:<secret access key>` (plus `:<session token>` for temporary credentials) for S3. Only the model-fetch Job reads this Secret.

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

## Supply your own secrets

Skip this step to let the controller generate Secrets `narwhal-router-token` (key `token`) and `narwhal-engine-key` (key `key`), both owned by the fleet. The controller always generates the attestation key in `narwhal-attestation-key` (key `key`). See [Signed attestations](../concepts/attestation.md#signed-attestations).

Each value must be at least 32 random bytes. Control tokens need at least 64 hex digits or 43 base64url characters. Generate one with Python:

```bash
python -c 'import secrets; print(secrets.token_hex(32))'
```

Create one Secret for each value and specify them in the fleet. `controlTokenSecret` and `engines.apiKeySecret` must specify two different Secret keys.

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

If you set `spec.controlTokenSecret`, point `monitoring.controlTokenSecret` in the chart at the same Secret and key so Prometheus can scrape the routers. Replace `<version>` with the installed chart version:

```bash
helm upgrade narwhal oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  --namespace narwhal --reset-then-reuse-values \
  --set monitoring.controlTokenSecret.name=<secret> \
  --set monitoring.controlTokenSecret.key=<key>
```

To rotate a secret, point the fleet at a new Secret and update `monitoring.controlTokenSecret` if rotating the control token. Pods mount secrets as files rather than environment variables. See [Security model](../concepts/security.md#credentials-in-containers) for credential scope.

## Set the routers and HAProxy

Skip this step to keep the defaults.

The controller runs two routers (`router-0` and `router-1`) behind HAProxy on the `haproxy` Service at port 8000. HAProxy accepts HTTP/1.0 and HTTP/1.1 only, returning `HTTP/1.1 405 Method Not Allowed` to clients sending the HTTP/2 preface.

| Field | Default | Effect |
| --- | --- | --- |
| `spec.routers.storageClassName` | None | Gives each router a PersistentVolumeClaim for its journal and handoff state instead of a node-local `emptyDir`. Requires `spec.routers.size`. |
| `spec.routers.size` | `1Gi` | Sets the claim request or `emptyDir` size limit. |
| `spec.routers.args` | None | Adds `narwhal-serve` flags such as `--lease-ttl 6`. |
| `spec.routers.requests` | `cpu: 500m`, `memory: 512Mi` | Sets CPU and memory requests per router container. |
| `spec.haproxy.replicas` | One per engine node, max 2 | Sets the HAProxy pod count. |
| `spec.haproxy.clusterDomain` | `cluster.local` | Sets the cluster DNS domain. |
| `spec.haproxy.requests` | `cpu: 100m`, `memory: 256Mi` | Sets CPU and memory requests per HAProxy container. |

For primary election, see [Router lease and failover](../concepts/router-failover.md).

## Deploy the fleet

### Preview the run

`plan` validates the fleet file, dry-runs the apply against the API server, and reports which stages `run` would execute and why. It does not modify the cluster.

```bash
narwhal deploy plan --target kubernetes
```

`plan`, `run`, `status`, and `down` read `narwhal-fleet.yaml` in the current directory unless you pass `--fleet` or `--run`. Add `--model` with a local model directory or `config.json` to check whether the first-token budget fits your TTFT target.

### Run the fleet

```bash
narwhal deploy run --target kubernetes
```

`run` applies the NarwhalFleet via server-side apply and watches the controller until the fleet is ready or stalled. It logs one line per stage transition with the current state and passed count. A ready fleet finishes by confirming every stage through `router-start` passed and printing the checked engine count.

`run` saves the run record and completed attempt evidence in `.narwhal/runs/<namespace>`, or the path passed to `--run`.

Stages execute in order: `access`, `model`, `discover`, `engine-prepare`, `install`, `engine-start`, `engine-check`, `cache-capture`, `transfer-measure`, `cache-groups`, `fabric-budget`, `fabric-edge`, `attest-capture`, `sidecar-start`, `sidecar-verify`, `finalize-fleet`, `profile`, `calibrate`, `fleet-limits`, `preflight`, and `router-start`. The controller skips `model` without `spec.engines.model.fetch`, and skips `cache-capture` or `transfer-measure` when unsupported by the backend. See [Deployment stages](../reference/stages.md).

`run` waits up to 86400 seconds unless `--timeout` overrides it. Interrupting `run` only stops log tailing while the controller continues reconciling.

If a stage fails, the controller marks the fleet `Stalled` and `run` prints the stage, failure reason, and evidence directory. Fix the cause and rerun the command to resume at that stage. See [Kubernetes fleets](../troubleshooting/kubernetes.md) and [Rerunning a deployment](rerun.md).

!!! note

    If another field manager (such as `kubectl apply` or a GitOps tool) owns fields under `spec`, `run` skips applying changes and only watches progress. Update the fleet through that manager instead.

### Check the fleet

```bash
narwhal deploy status --target kubernetes --fleet narwhal-fleet.yaml
```

`status` refreshes evidence, prints fleet conditions and each stage's state from the run record, and checks whether each pod started by the run is still up. For a live fleet, the first line ends with `serving`.

The resource reports the same state to `kubectl`:

```bash
kubectl get narwhalfleet fleet --namespace narwhal
```

For the columns and conditions, see [NarwhalFleet status](../reference/configuration/status.md).

### Send a request

Forward a workstation port to HAProxy in one terminal:

```bash
kubectl port-forward --address 127.0.0.1 --namespace narwhal svc/haproxy 18000:8000
```

In a second terminal, check through HAProxy that the fleet is ready:

```bash
curl -fsS http://127.0.0.1:18000/ready
```

HAProxy forwards `POST /v1/completions`, `POST /v1/chat/completions`, `GET /v1/models`, `GET /health`, `GET /ready`, and `GET /narwhal/targets` to the primary router and returns HTTP 404 for everything else. `GET /narwhal/targets` requires the control token, which Prometheus sends. See [Completion routes](../reference/http-api/completions.md) for request schemas.

## Remove the fleet

### Stop the fleet

```bash
narwhal deploy down --target kubernetes --fleet narwhal-fleet.yaml
```

`down` sets `spec.stopped` and waits up to 900 seconds for the controller to stop the fleet. The controller stops routers, HAProxy, engines, and Jobs while preserving volumes. `down` reports each pod as stopped or not running. Run `narwhal deploy run --target kubernetes` later to start it back up.

### Delete the fleet

!!! warning

    `down --delete` deletes the NarwhalFleet after stopping it. Kubernetes garbage collection then removes every object owned by the fleet, including controller-generated Secrets.

```bash
narwhal deploy down --target kubernetes --fleet narwhal-fleet.yaml --delete
```

The state claim and model volume remain. The local run directory stays bound to the deleted fleet, so pass a new `--run` path when deploying a replacement fleet. To remove the controller too, see [Uninstall the chart](helm-chart.md#uninstall-the-chart).
