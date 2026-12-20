---
description: Expose a Kubernetes fleet through a Gateway API Gateway using an HTTPRoute to HAProxy or an Inference Extension pool with the endpoint picker.
type: guide
---

# Gateway API and Istio

Use the Helm chart's `gateway` values to expose a Kubernetes fleet through an existing Gateway API Gateway. No extra deployment stage is needed.

For fleet deployment itself, see [Deploying to Kubernetes](../deploy/kubernetes.md). For all `gateway` values, see [Helm chart values](../reference/configuration/helm-values.md).

## Prerequisites

- A ready Kubernetes fleet (see [Deploying to Kubernetes](../deploy/kubernetes.md)).
- A Gateway API implementation in the cluster. Tested with Istio 1.32.0, Gateway API v1.7.0 standard-channel custom resource definitions (CRDs), and Inference Extension v1.6.2 (`InferencePool` CRD).
- `helm`, `kubectl`, and (for Istio) `istioctl` on your workstation.

## Choose a mode

Set `gateway.mode` to one of two values. In both modes, you supply the Gateway in `gateway.parentRefs`, and the chart renders `HTTPRoute` `<release>`:

| Mode | You supply | Chart creates | Request path |
| --- | --- | --- | --- |
| `httpRoute` | A Gateway accepting routes from the fleet namespace | `HTTPRoute` targeting Service `haproxy` on port 8000 | Gateway, HAProxy, primary router |
| `inferencePool` | A Gateway supporting Gateway API Inference Extension, the `InferencePool` CRD, and (with `networkPolicy.enabled`) Gateway pods in `gateway.peers` | `HTTPRoute` targeting `InferencePool` `<release>`, the pool selecting both router pods, and Deployment/Service/ServiceAccount/Role/RoleBinding `<release>-endpoint-picker` (plus a NetworkPolicy under `networkPolicy.enabled` and PodMonitor under `monitoring.serviceMonitors.enabled`) | Gateway forwards directly to the router chosen by the endpoint picker, bypassing HAProxy |

The `HTTPRoute` matches only these methods and exact paths, returning HTTP 404 for everything else (including `/narwhal/*`):

| Method | Path |
| --- | --- |
| `POST` | `/v1/completions` |
| `POST` | `/v1/chat/completions` |
| `GET` | `/v1/models` |
| `GET` | `/health` |
| `GET` | `/ready` |

## Prepare the Gateway

Skip this section if your cluster already runs a Gateway that accepts routes from the fleet namespace.

### Install the Gateway API and Istio

Install the Gateway API CRDs and Istio with the `minimal` profile:

```bash
kubectl apply --server-side -f https://github.com/kubernetes-sigs/gateway-api/releases/download/v1.7.0/standard-install.yaml
istioctl install -y --set profile=minimal
```

For `inferencePool` mode, also install the `InferencePool` CRD, enable Inference Extension in Istio, and disable default HTTP retries:

```bash
kubectl apply --server-side -f https://github.com/kubernetes-sigs/gateway-api-inference-extension/releases/download/v1.6.2/v1-manifests.yaml
istioctl install -y --set profile=minimal \
  --set values.pilot.env.ENABLE_GATEWAY_API_INFERENCE_EXTENSION=true \
  --set meshConfig.defaultHttpRetryPolicy.attempts=0
```

`meshConfig.defaultHttpRetryPolicy.attempts=0` turns off Istio's default retries so a retried request won't land on a different router than the one chosen by the endpoint picker.

### Create the Gateway

Create a namespace, a TLS Secret with your serving certificate and private key, and a Gateway using GatewayClass `istio`. The Gateway terminates TLS on port 443 and also serves HTTP on port 80, accepting routes from all namespaces:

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

To serve TLS only, omit the `http` listener or attach the route exclusively to `https` using `"sectionName":"https"` in `gateway.parentRefs`.

Istio creates a `LoadBalancer` Service for the Gateway. On clusters without a load balancer, the Gateway reports `Programmed=False` with reason `AddressNotAssigned`, though its ClusterIP still serves routes. Annotate the Gateway with `networking.istio.io/service-type: ClusterIP` to request a `ClusterIP` Service directly.

## Attach the fleet

### Route to HAProxy

`gateway.parentRefs` lists the Gateways or listeners the route attaches to. Upgrade release `narwhal` into `httpRoute` mode while keeping existing values:

```bash
helm upgrade narwhal oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  --namespace narwhal --reset-then-reuse-values \
  --set gateway.mode=httpRoute \
  --set-json 'gateway.parentRefs=[{"name":"inference","namespace":"gateway"}]'
```

Pass the chart version currently installed. To restrict the route to specific hostnames, set `gateway.hostnames`.

### Route to the router pool

With `networkPolicy.enabled` (the default), `inferencePool` mode also requires `gateway.peers`. The router and endpoint picker NetworkPolicies allow traffic only from those peers, and the chart refuses to render without them.

Upgrade the release into `inferencePool` mode and admit pods belonging to Gateway `inference`:

```bash
helm upgrade narwhal oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  --namespace narwhal --reset-then-reuse-values \
  --set gateway.mode=inferencePool \
  --set-json 'gateway.parentRefs=[{"name":"inference","namespace":"gateway"}]' \
  --set-json 'gateway.peers=[{"namespaceSelector":{"matchLabels":{"kubernetes.io/metadata.name":"gateway"}},"podSelector":{"matchLabels":{"gateway.networking.k8s.io/gateway-name":"inference"}}}]'
```

The chart creates `InferencePool` `<release>` (selecting both router pods on port 8000) plus Deployment and Service `<release>-endpoint-picker`. The picker runs `python -m narwhal.gateway.cli` from the Narwhal image, serving Envoy `ext_proc` gRPC on port 9002 and metrics on port 9090. See [Module commands](../reference/cli/modules.md) for its flags.

## How the endpoint picker chooses a router

The picker watches Lease `narwhal-router` and pods `router-0` and `router-1`, routing requests to whichever Ready router holds the Lease.

If no Ready router holds the Lease, the picker holds the request for up to `gateway.endpointPicker.holdSeconds` (10 by default), then returns HTTP 503. The pool uses `failureMode: FailClose`, so the Gateway rejects requests when the picker is unreachable.

The picker drops a lease holder if it sees no renewal within the Lease duration minus `gateway.endpointPicker.leaseSafetyMargin` and 0.5 seconds. The controller rejects routers configured with a larger `--lease-safety-margin`. Both default to 1 second, so update `gateway.endpointPicker.leaseSafetyMargin` alongside `--lease-safety-margin` in `spec.routers.args`.

See [Router lease and failover](../concepts/router-failover.md) and [Deployment and process metrics](../reference/telemetry/process-metrics.md).

## Check the route

Check the route status:

```bash
kubectl get httproute narwhal --namespace narwhal
```

Find the Gateway Service address:

```bash
kubectl get service --namespace gateway
```

From a host that can reach that address, verify readiness through the Gateway:

```bash
curl -fsS http://<gateway address>/ready
```

## Route by model name

`gateway.headers` adds header matchers required on every route rule, such as `[{"name": "X-Gateway-Model-Name", "value": "<served model>"}]`. Use it when one Gateway serves multiple fleets on separate routes.

Because `HTTPRoute` matches cannot inspect the JSON request body, the Gateway needs a body-based router to copy the model name into that header. Multi-pool routing by model name is outside the tested setup.
