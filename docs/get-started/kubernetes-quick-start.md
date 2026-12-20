---
description: Install the narwhal Helm chart, deploy a fleet from one NarwhalFleet resource, and send a request.
type: guide
---

# Kubernetes quick start

Install the `narwhal` chart, stage a checkpoint, deploy a fleet from one NarwhalFleet resource, and send a request. For custom secrets, automatic checkpoint fetching, and router options, see [Deploying to Kubernetes](../deploy/kubernetes.md).

## What you supply

| Input | Used for |
| --- | --- |
| A checkpoint directory with `config.json` at its root | The model loaded by every engine |
| Storage backing a PersistentVolumeClaim mountable by every engine node | The model volume referenced by the fleet file, with `config.json` at its root |
| A served model name | `spec.engines.model.name` in the fleet file, and the `model` field of each request |

## Prerequisites

- Complete [Get started](index.md) on the workstation.
- Install `kubectl` and `helm` on the workstation, and select the cluster's kubectl context. The `narwhal deploy` commands call `kubectl`.
- Check the cluster against the requirements in [Helm chart installation](../deploy/helm-chart.md).

## Install the chart

Replace `<version>` with the output of `narwhal --version` and install the chart into a new `narwhal` namespace:

```bash
helm install narwhal oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  --namespace narwhal --create-namespace
```

## Stage the checkpoint

Create a PersistentVolumeClaim named `models` in the `narwhal` namespace and copy the checkpoint into it with `config.json` at the root. By default, the chart allows only a PersistentVolumeClaim as the model volume.

The checkpoint must be in the volume before `narwhal deploy run`, because the `discover` stage reads it on every engine node. To have the fleet fetch the checkpoint instead, see [Stage the checkpoint](../deploy/kubernetes.md#stage-the-checkpoint).

## Write the fleet file

Save this resource as `narwhal-fleet.yaml`. Set `spec.engines.model.name` to the served model name and `claimName` to the checkpoint claim:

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

The controller derives the remaining settings automatically. It schedules engines on every Ready, schedulable GPU node and pins the checkpoint digest. It also computes SLO targets and generates Secrets for the router token and engine key. For every field, see [NarwhalFleet](../reference/configuration/narwhalfleet.md).

## Deploy the fleet

```bash
narwhal deploy run --target kubernetes
```

`run` applies `narwhal-fleet.yaml` with server-side apply and follows the controller until the fleet is ready. It copies the run record to `.narwhal/runs/narwhal`. When ready, the last line reads `The fleet is ready: every stage up to <stage> passed, engines <count>.`

If you interrupt `run`, the controller keeps reconciling the fleet. Run the command again to reconnect. When a stage fails, `run` prints the stage name, a recovery link, and its evidence directory. For common causes, see [Kubernetes fleets](../troubleshooting/kubernetes.md).

## Check the fleet

```bash
narwhal deploy status --target kubernetes --run .narwhal/runs/narwhal
```

`status` refreshes the copied evidence, prints the fleet conditions and each stage's state from the run record, and checks whether each recorded pod is still running.

## Send a request

The `haproxy` Service forwards completion traffic to the active router. Forward local port 18000 to it in a second terminal:

```bash
kubectl port-forward --address 127.0.0.1 --namespace narwhal svc/haproxy 18000:8000
```

Check through HAProxy that the fleet is ready:

```bash
curl -fsS http://127.0.0.1:18000/ready
```

A ready fleet returns `status: ready`. Until then, `curl` exits with an error.

Send a chat completion with the model name from the fleet file:

```bash
curl http://127.0.0.1:18000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model": "served-model", "messages": [{"role": "user", "content": "What is the capital of France?"}], "max_tokens": 64}'
```

The router returns the completion as one JSON object. For the request and response fields, see [Completion routes](../reference/http-api/completions.md).

## Stop the fleet

```bash
narwhal deploy down --target kubernetes --run .narwhal/runs/narwhal
```

`down` stops the fleet through the controller and preserves its volumes. Run `narwhal deploy run --target kubernetes` again to restart it. To delete the NarwhalFleet as well, see the warning in [Delete the fleet](../deploy/kubernetes.md#delete-the-fleet).
