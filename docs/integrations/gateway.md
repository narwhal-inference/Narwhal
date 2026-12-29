---
description: Expose a Kubernetes fleet through a Gateway API Gateway using an HTTPRoute to HAProxy or an Inference Extension pool with the endpoint picker.
type: guide
---

# Gateway API and Istio

Set the Helm chart's `gateway` values to expose a Kubernetes fleet through an existing Gateway API Gateway during `helm install` or `helm upgrade`.

See [Deploying to Kubernetes](../deploy/kubernetes.md) to deploy the fleet, and [Helm chart values](../reference/configuration/helm-values.md) for every `gateway` field.

## Prerequisites

- A ready Kubernetes fleet (see [Deploying to Kubernetes](../deploy/kubernetes.md)).
- A Gateway API controller in the cluster. Narwhal is tested with Istio 1.32.0, Gateway API v1.7.0 standard-channel custom resource definitions (CRDs), and Inference Extension v1.6.2 (`InferencePool` CRD).
- `helm`, `kubectl`, and (for Istio) `istioctl` on your workstation.

## Choose a mode

Set `gateway.mode` and name the target Gateway in `gateway.parentRefs`. In both modes, the chart renders `HTTPRoute` `<release>`:

| Mode | You supply | Chart creates | Request path |
| --- | --- | --- | --- |
| `httpRoute` | A Gateway accepting routes from the fleet namespace | `HTTPRoute` targeting Service `haproxy` on port 8000 | Gateway to HAProxy to the primary |
| `inferencePool` | A Gateway with Inference Extension support, the `InferencePool` CRD, and `gateway.peers` when `networkPolicy.enabled` is `true` | `HTTPRoute` and `InferencePool` `<release>` (both router pods on port 8000), `<release>-endpoint-picker` (`Deployment`, `Service`, `ServiceAccount`, `Role`, `RoleBinding`), plus a `NetworkPolicy` (`networkPolicy.enabled`) and `PodMonitor` (`monitoring.serviceMonitors.enabled`) | Gateway directly to the router selected by the endpoint picker, bypassing HAProxy |

The `HTTPRoute` matches only these methods and exact paths. The Gateway returns HTTP 404 for all other paths, including `/narwhal/*`:

| Method | Path |
| --- | --- |
| `POST` | `/v1/completions` |
| `POST` | `/v1/chat/completions` |
| `GET` | `/v1/models` |
| `GET` | `/health` |
| `GET` | `/ready` |

## Prepare the Gateway

Skip this section if your cluster already has a Gateway that accepts routes from the fleet namespace.

### Install the Gateway API and Istio

Install the Gateway API CRDs and Istio with the `minimal` profile:

```bash
kubectl apply --server-side -f https://github.com/kubernetes-sigs/gateway-api/releases/download/v1.7.0/standard-install.yaml
istioctl install -y --set profile=minimal
```

For `inferencePool` mode, install the `InferencePool` CRD, enable Inference Extension in Istio, and disable default HTTP retries:

```bash
kubectl apply --server-side -f https://github.com/kubernetes-sigs/gateway-api-inference-extension/releases/download/v1.6.2/v1-manifests.yaml
istioctl install -y --set profile=minimal \
  --set values.pilot.env.ENABLE_GATEWAY_API_INFERENCE_EXTENSION=true \
  --set meshConfig.defaultHttpRetryPolicy.attempts=0
```

Setting `meshConfig.defaultHttpRetryPolicy.attempts=0` disables Istio's automatic retries so Istio never retries a request onto a router that the endpoint picker did not select.

### Create the Gateway

Create the `gateway` namespace, a TLS Secret with your serving certificate and private key, and an `istio` Gateway. This Gateway terminates TLS on port 443, serves HTTP on port 80, and accepts routes from all namespaces:

```bash
kubectl create namespace gateway
kubectl create secret tls inference-tls --namespace gateway \
  --cert inference.crt --key inference.key
kubectl apply -f - <<'EOF'
apiVersion: gateway.networking.k8s.io/v1
kind: Gateway
metadata:
  name: inference
  namespace: gateway
spec:
  gatewayClassName: istio
  listeners:
    - name: https
      port: 443
      protocol: HTTPS
      tls:
        mode: Terminate
        certificateRefs:
          - name: inference-tls
      allowedRoutes:
        namespaces:
          from: All
    - name: http
      port: 80
      protocol: HTTP
      allowedRoutes:
        namespaces:
          from: All
EOF
```

To serve HTTPS only, omit the `http` listener or attach the route exclusively to `https` with `"sectionName":"https"` in `gateway.parentRefs`.

Istio creates a `LoadBalancer` Service for the Gateway by default. On clusters without a load balancer, the Gateway keeps `Programmed=False` (`"reason": "AddressNotAssigned"`), even though its ClusterIP serves routes. Annotate the Gateway with `networking.istio.io/service-type: ClusterIP` to create a `ClusterIP` Service instead.

## Attach the fleet

### Route to HAProxy

Upgrade release `narwhal` to `httpRoute` mode and list the target Gateways or listeners in `gateway.parentRefs`. Replace `<version>` with the installed chart version:

```bash
helm upgrade narwhal oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  --namespace narwhal --reset-then-reuse-values \
  --set gateway.mode=httpRoute \
  --set-json 'gateway.parentRefs=[{"name":"inference","namespace":"gateway"}]'
```

Set `gateway.hostnames` to restrict the route to specific hostnames.

### Route to the router pool

When `networkPolicy.enabled` is `true` (the default), `helm` refuses to render `inferencePool` mode without `gateway.peers`. The router and endpoint picker NetworkPolicies admit traffic only from pods matching `gateway.peers`.

Upgrade the release to `inferencePool` mode and admit pods belonging to Gateway `inference`:

```bash
helm upgrade narwhal oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  --namespace narwhal --reset-then-reuse-values \
  --set gateway.mode=inferencePool \
  --set-json 'gateway.parentRefs=[{"name":"inference","namespace":"gateway"}]' \
  --set-json 'gateway.peers=[{"namespaceSelector":{"matchLabels":{"kubernetes.io/metadata.name":"gateway"}},"podSelector":{"matchLabels":{"gateway.networking.k8s.io/gateway-name":"inference"}}}]'
```

`<release>-endpoint-picker` runs `python -m narwhal.gateway.cli` from the Narwhal image, serving Envoy `ext_proc` gRPC on port 9002 and metrics on port 9090. See [Module commands](../reference/cli/modules.md) for CLI flags.

## How the endpoint picker chooses a router

The endpoint picker watches Lease `narwhal-router` and pods `router-0` and `router-1`. It routes each request to the Ready router holding the Lease.

When neither Ready router holds the Lease, the picker holds requests for up to `gateway.endpointPicker.holdSeconds` (10 by default), then returns HTTP 503. `InferencePool` sets `failureMode: FailClose`, so the Gateway rejects requests if the picker is unreachable.

The picker stops selecting a Lease holder `gateway.endpointPicker.leaseSafetyMargin` plus 0.5 seconds before an unrenewed Lease expires. The controller rejects routers whose `--lease-safety-margin` exceeds `gateway.endpointPicker.leaseSafetyMargin`. Both default to 1 second, so update `gateway.endpointPicker.leaseSafetyMargin` whenever you change `--lease-safety-margin` in `spec.routers.args`.

See [Router lease and failover](../concepts/router-failover.md) and [Deployment and process metrics](../reference/telemetry/process-metrics.md).

## Check the route

Check the `HTTPRoute` status:

```bash
kubectl get httproute narwhal --namespace narwhal
```

Find the Gateway Service address:

```bash
kubectl get service --namespace gateway
```

Verify readiness through the Gateway from a host that can reach that address:

```bash
curl -fsS http://<gateway address>/ready
```

## Route by model name

Set `gateway.headers` to require header matches on every route rule, such as `[{"name": "X-Gateway-Model-Name", "value": "<served model>"}]`, when one Gateway serves multiple fleets on separate routes.

`HTTPRoute` rules cannot inspect the JSON request body, so the Gateway needs a body-based router to copy the model name into that header. Multi-pool routing by model name is outside the tested setup.
