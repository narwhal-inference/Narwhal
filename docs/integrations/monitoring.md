---
description: Connect Narwhal to an existing Prometheus Operator and Grafana stack, route alerts to Alertmanager, and scrape NVIDIA DCGM GPU metrics.
type: guide
---

# Prometheus Operator and DCGM

Connect a Narwhal fleet to an existing Prometheus Operator stack (`kube-prometheus-stack`), send alerts to Alertmanager, and scrape GPU utilization, memory, and power from the NVIDIA Data Center GPU Manager (DCGM) exporter.

For Narwhal's bundled Prometheus and Grafana stack, see [Setting up monitoring](../observe/monitoring.md). For dashboard panels, see [Reading the dashboard](../observe/dashboard.md). For alert expressions, see [Alert rules](../reference/telemetry/alerts.md).

## Prerequisites

- **Prometheus Operator**: A Kubernetes cluster running the Prometheus Operator and Grafana dashboard sidecar, plus `helm` and `kubectl` access to the fleet namespace.
- **Alertmanager**: A reachable Alertmanager instance on your network.
- **DCGM exporter**: Docker on each SSH engine host, or the NVIDIA GPU Operator running DCGM exporter pods on Kubernetes.

## Use the cluster's Prometheus and Grafana

If your cluster already runs Prometheus Operator and Grafana, the chart can hand monitoring off to them. Setting `monitoring.serviceMonitors.enabled` omits Prometheus and renders `ServiceMonitor`, `PodMonitor`, `ScrapeConfig`, and `PrometheusRule` objects. Setting `monitoring.dashboardConfigMap.enabled` omits Grafana and renders the dashboard as a ConfigMap for the Grafana sidecar. `monitoring.serviceMonitors` requires `monitoring.dashboardConfigMap`, because the chart's Grafana only queries the chart's Prometheus.

The tested setup uses kube-prometheus-stack 94.2.2 with Prometheus v3.16.0 and Grafana 13.3.2. Its Prometheus discovers monitors labeled `release: <helm release name>` across all namespaces, and its dashboard sidecar scans every namespace.

Upgrade release `narwhal` for a kube-prometheus-stack release named `kps` in namespace `monitoring`:

```bash
helm upgrade --install narwhal oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  --namespace <namespace> --reset-then-reuse-values \
  --set monitoring.serviceMonitors.enabled=true \
  --set monitoring.serviceMonitors.labels.release=kps \
  --set monitoring.dashboardConfigMap.enabled=true \
  --set-json 'networkPolicy.monitoring=[{"namespaceSelector":{"matchLabels":{"kubernetes.io/metadata.name":"monitoring"}}}]'
```

`networkPolicy.monitoring` allows the cluster's Prometheus to scrape the routers. The `ServiceMonitor` and `ScrapeConfig` read the control token from `monitoring.controlTokenSecret` inside the fleet namespace. In Grafana, pick the cluster's Prometheus from the dashboard's **Data source** dropdown.

Until a router serves traffic, Prometheus raises `PrometheusSDRefreshFailure` with `no such host` for the engines' `ScrapeConfig`. The warning clears about 10 minutes after HAProxy responds.

The chart's Prometheus scrapes only the fleet and (with `monitoring.gpuMetrics.enabled`) its [engine GPUs](#scrape-the-engine-gpus). Node GPU health, volume usage, and Job outcomes come from your cluster's own monitoring stack (such as a GPU exporter, kubelet volume metrics, and kube-state-metrics).

See [Helm chart values](../reference/configuration/helm-values.md) for all monitoring options and rendered objects.

## Send alerts to Alertmanager

Without Alertmanager, firing alerts appear only on Prometheus's `/alerts` page and in Grafana. Narwhal does not deploy Alertmanager or configure alert routes.

### On SSH hosts

Set `spec.ssh.monitoring.alertmanagerUrl` to your Alertmanager URL (`http(s)://HOST:PORT` with an optional path):

```yaml
spec:
  ssh:
    monitoring:
      alertmanagerUrl: http://alertmanager.example.com:9093
```

Rerun `narwhal deploy run` to restart Prometheus with the updated configuration.

### On Kubernetes

Set `monitoring.alertmanagerUrl` in the chart values. The chart rejects this setting alongside `monitoring.serviceMonitors.enabled`, because the cluster's Prometheus already routes alerts to its own Alertmanager.

### Configure the watchdog route

In Alertmanager, route `NarwhalWatchdog` to a dead man's switch. The rule always fires, so the switch alerts you if Prometheus or its host goes down. See [Alert rules](../reference/telemetry/alerts.md).

## Scrape the engine GPUs

Prometheus can scrape per-engine GPU utilization, memory, and power from the NVIDIA Data Center GPU Manager (DCGM) exporter. The dashboard plots all three in the **GPUs** row, and utilization and power in the **Engines** row, supporting both current and older exporter metric names.

By default, the exporter collects every 30 seconds. Drop the interval to 1 second with `-c 1000` or `DCGM_EXPORTER_INTERVAL` so panels track load spikes accurately.

### On SSH hosts

Start the exporter on every engine host, pinning its image digest and binding only the engine host address reachable from the primary router host:

```bash
docker run -d --name dcgm-exporter --restart unless-stopped --gpus all \
  -p <engine address>:9400:9400 \
  nvcr.io/nvidia/k8s/dcgm-exporter@sha256:<digest> -c 1000
```

Set the port in the fleet file and rerun `narwhal deploy run`:

```yaml
spec:
  ssh:
    monitoring:
      gpuExporterPort: 9400
```

The `monitoring` stage adds one `gpus` scrape target per engine GPU using UUIDs from `discover`, keeping only that GPU's series. The stage fails if an engine doesn't report an NVIDIA GPU UUID, and warns if a target is down or omits utilization.

### On Kubernetes

When using the chart's Prometheus with the NVIDIA GPU Operator's DCGM exporter, the Helm user needs permission to read pods and create a Role and RoleBinding in the exporter namespace.

!!! warning

    With `monitoring.gpuMetrics.enabled` and the chart's Prometheus, users who can create pods in the fleet namespace can read pods in the exporter namespace. Shell access to the Prometheus pod grants the same access.

Set `monitoring.gpuMetrics.enabled` to `true` so Prometheus keeps exporter series for the fleet's engine pods. Defaults match the GPU Operator: namespace `gpu-operator`, pod label `app: nvidia-dcgm-exporter`, and port name `metrics`. Override pod selection with `monitoring.gpuMetrics.podLabels`. To set the collect interval, add `DCGM_EXPORTER_INTERVAL=1000` under `spec.dcgmExporter.env` in the GPU Operator's ClusterPolicy.

With `monitoring.serviceMonitors.enabled`, the chart creates a `PodMonitor` instead of a scrape job and Role, and the cluster's Prometheus needs read access to those exporter pods.

### On a manually started fleet

Pass `--engine-gpu` or set `NARWHAL_ENGINE_GPUS` as `IID=UUID@ORIGIN` (comma-separated) when starting the stack with `narwhal.observability.stack.start.cli`. See [Monitor a manually started fleet](../observe/monitoring.md#monitor-a-manually-started-fleet).
