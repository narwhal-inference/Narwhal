---
description: Install the narwhal Helm chart, deploy a fleet from one NarwhalFleet resource, and send a request.
type: guide
---

# Kubernetes quick start

Install the `narwhal` Helm chart, stage a model checkpoint, deploy a fleet from one NarwhalFleet resource, and send a chat completion. For custom secrets, automatic checkpoint fetching, and router settings, see [Deploying to Kubernetes](../deploy/kubernetes.md).

<a id="what-you-supply"></a>

## Prerequisites

- Complete [Get started](index.md) on your workstation.
- Install `kubectl` and `helm` on the workstation and select the target cluster context (`narwhal deploy` invokes `kubectl`).
- Check the cluster against [Helm chart installation](../deploy/helm-chart.md).
- Prepare a model checkpoint directory (with `config.json` at its root) and cluster storage for a PersistentVolumeClaim mountable on every GPU node.

## Install the chart

Replace `<version>` with the version from `narwhal --version` and install the chart into the `narwhal` namespace:

```bash
helm install narwhal oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  --namespace narwhal --create-namespace
```

## Stage the checkpoint

Create a PersistentVolumeClaim named `models` in the `narwhal` namespace and copy the checkpoint into it with `config.json` at the volume root. By default, the chart permits only a PersistentVolumeClaim for `modelVolume`.

Populate the volume before running `narwhal deploy run`, because the `discover` stage inspects the checkpoint on every GPU node. To fetch the checkpoint automatically during deployment instead, see [Stage the checkpoint](../deploy/kubernetes.md#stage-the-checkpoint).

## Write the fleet file

Save this manifest as `narwhal-fleet.yaml`. Set `spec.engines.model.name` to the model name clients will send in requests, and `claimName` to your checkpoint claim:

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

The controller schedules engines on every Ready, schedulable GPU node and pins the checkpoint digest. It also derives SLO targets and generates Secrets for the router token and engine key. See [NarwhalFleet](../reference/configuration/narwhalfleet.md) for all resource fields.

## Deploy the fleet

```bash
narwhal deploy run --target kubernetes
```

`run` applies `narwhal-fleet.yaml` with server-side apply, watches the controller reconcile the fleet, and copies the run record to `.narwhal/runs/narwhal`. When the fleet is ready, `run` prints `The fleet is ready: every stage up to <stage> passed, engines <count>.`

If you interrupt `run`, the controller continues reconciling in the cluster, and rerunning the command reconnects to it. On a stage failure, `run` reports the stage, recovery link, and local evidence path. See [Kubernetes fleets](../troubleshooting/kubernetes.md) for common causes.

## Check the fleet

```bash
narwhal deploy status --target kubernetes --run .narwhal/runs/narwhal
```

`status` refreshes local evidence, prints fleet conditions and stage states from the run record, and checks that recorded pods are running.

## Send a request

Forward local port 18000 to the `haproxy` Service, which routes traffic to the active router. Leave this running in a second terminal:

```bash
kubectl port-forward --address 127.0.0.1 --namespace narwhal svc/haproxy 18000:8000
```

Check that the router is ready:

```bash
curl -fsS http://127.0.0.1:18000/ready
```

`curl` exits with an error until the router returns `status: ready`. Then send a chat completion using `spec.engines.model.name`:

```bash
curl http://127.0.0.1:18000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model": "served-model", "messages": [{"role": "user", "content": "What is the capital of France?"}], "max_tokens": 64}'
```

See [Completion routes](../reference/http-api/completions.md) for the JSON completion schema.

## Stop the fleet

```bash
narwhal deploy down --target kubernetes --run .narwhal/runs/narwhal
```

`down` tells the controller to stop the fleet while preserving its volumes. Rerun `narwhal deploy run --target kubernetes` to restart it. To delete the NarwhalFleet resource too, see [Delete the fleet](../deploy/kubernetes.md#delete-the-fleet).
