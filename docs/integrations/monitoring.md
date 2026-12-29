---
description: Connect Narwhal to an existing Prometheus Operator and Grafana stack, route alerts to Alertmanager, and scrape NVIDIA DCGM GPU metrics.
type: guide
---

# Prometheus Operator and DCGM

Connect a Narwhal fleet to an existing Prometheus Operator stack (`kube-prometheus-stack`) and route alerts to Alertmanager. Scrape GPU utilization, memory, and power from the NVIDIA Data Center GPU Manager (DCGM) exporter.

For Narwhal's bundled Prometheus and Grafana stack, see [Setting up monitoring](../observe/monitoring.md). For dashboard panels and alert expressions, see [Reading the dashboard](../observe/dashboard.md) and [Alert rules](../reference/telemetry/alerts.md).

## Prerequisites

- For Prometheus Operator: a Kubernetes cluster running Prometheus Operator and the Grafana dashboard sidecar, plus `helm` and `kubectl` access to the fleet namespace.
- For Alertmanager: a reachable Alertmanager HTTP endpoint on your network.
- For DCGM metrics: Docker on each SSH engine host, or the NVIDIA GPU Operator running DCGM exporter pods on Kubernetes.

## Use the cluster's Prometheus and Grafana

Enable `monitoring.serviceMonitors.enabled` and `monitoring.dashboardConfigMap.enabled` together to delegate scraping and dashboards to your cluster stack (tested with `kube-prometheus-stack` 94.2.2, Prometheus v3.16.0, and Grafana 13.3.2):

- Set `monitoring.serviceMonitors.enabled=true` to omit the bundled Prometheus and render `ServiceMonitor`, `PodMonitor`, `ScrapeConfig`, and `PrometheusRule` resources. Also set `monitoring.dashboardConfigMap.enabled=true`, because the bundled Grafana queries only the bundled Prometheus.
- Set `monitoring.dashboardConfigMap.enabled=true` to omit the bundled Grafana and write the dashboard JSON to a ConfigMap for the Grafana sidecar.

In `kube-prometheus-stack`, Prometheus discovers monitors labeled `release: <helm release name>` across all namespaces, and the dashboard sidecar scans every namespace. Upgrade release `narwhal` for a `kube-prometheus-stack` release named `kps` in namespace `monitoring`:

```bash
helm upgrade --install narwhal oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  --namespace <namespace> --reset-then-reuse-values \
  --set monitoring.serviceMonitors.enabled=true \
  --set monitoring.serviceMonitors.labels.release=kps \
  --set monitoring.dashboardConfigMap.enabled=true \
  --set-json 'networkPolicy.monitoring=[{"namespaceSelector":{"matchLabels":{"kubernetes.io/metadata.name":"monitoring"}}}]'
```

- Set `networkPolicy.monitoring` so the router NetworkPolicy admits scrapes from the cluster Prometheus.
- The `ServiceMonitor` and `ScrapeConfig` read the control token from `monitoring.controlTokenSecret` inside the fleet namespace (see [Give Prometheus the control token](../observe/monitoring.md#give-prometheus-the-control-token)).
- Open the dashboard in Grafana and choose the cluster Prometheus in the **Data source** dropdown.
- Before a router becomes ready, Prometheus raises `PrometheusSDRefreshFailure` with `no such host` on the engines `ScrapeConfig`. That warning clears about 10 minutes after HAProxy responds.

Narwhal's monitors scrape only fleet processes and, when `monitoring.gpuMetrics.enabled` is `true`, [engine GPUs](#scrape-the-engine-gpus). Collect node GPU health, volume usage, and Kubernetes Job outcomes through your cluster's GPU exporter, kubelet volume metrics, and `kube-state-metrics`. See [Helm chart values](../reference/configuration/helm-values.md) for all `monitoring.*` options.

## Send alerts to Alertmanager

Narwhal evaluates alert rules in Prometheus and does not deploy Alertmanager. Without an Alertmanager URL, firing alerts appear only on Prometheus's `/alerts` page and in Grafana.

### On SSH hosts

Set `spec.ssh.monitoring.alertmanagerUrl` (`http(s)://HOST:PORT` with an optional path) in the fleet file, then run `narwhal deploy run` to restart Prometheus:

```yaml
spec:
  ssh:
    monitoring:
      alertmanagerUrl: http://alertmanager.example.com:9093
```

### On Kubernetes

Set `monitoring.alertmanagerUrl` in the Helm chart values for the bundled Prometheus. `helm` rejects `monitoring.alertmanagerUrl` alongside `monitoring.serviceMonitors.enabled`, because the cluster Prometheus routes alerts through its own Alertmanager.

### Configure the watchdog route

Route `NarwhalWatchdog` in Alertmanager to a dead man's switch. `NarwhalWatchdog` fires continuously while Prometheus is healthy, so the switch alerts you if Prometheus or its host stops reporting. See [Alert rules](../reference/telemetry/alerts.md).

## Scrape the engine GPUs

Prometheus can scrape per-engine GPU utilization, memory, and power from the DCGM exporter (supporting both current and legacy exporter metric names) for the dashboard's **Engines** and **GPUs** rows.

The exporter collects every 30 seconds by default. Lower the interval to 1 second with `-c 1000` or `DCGM_EXPORTER_INTERVAL` so panels capture short load spikes.

### On SSH hosts

Run the exporter on every engine host with a pinned image digest, binding only the engine host address reachable from the primary router host:

```bash
docker run -d --name dcgm-exporter --restart unless-stopped --gpus all \
  -p <engine address>:9400:9400 \
  nvcr.io/nvidia/k8s/dcgm-exporter@sha256:<digest> -c 1000
```

Set `spec.ssh.monitoring.gpuExporterPort` in the fleet file and run `narwhal deploy run`:

```yaml
spec:
  ssh:
    monitoring:
      gpuExporterPort: 9400
```

The `monitoring` stage adds one `gpus` scrape target per engine GPU using UUIDs from `discover`, keeping only that GPU's series. The stage fails if an engine omits an NVIDIA GPU UUID, and logs a warning if an exporter target is down or omits utilization.

### On Kubernetes

To scrape the NVIDIA GPU Operator's DCGM exporter with the bundled Prometheus, grant the Helm caller permission to read pods in the exporter namespace. The caller also needs permission to create a Role and RoleBinding there.

!!! warning

    With `monitoring.gpuMetrics.enabled` and the chart's Prometheus, users who can create pods in the fleet namespace can read pods in the exporter namespace. Shell access to the Prometheus pod grants the same access.

Set `monitoring.gpuMetrics.enabled=true` so Prometheus keeps exporter series for the fleet's engine pods. Defaults match the GPU Operator: namespace `gpu-operator`, pod label `app: nvidia-dcgm-exporter`, and port name `metrics`. Override pod selection with `monitoring.gpuMetrics.podLabels`, and add `DCGM_EXPORTER_INTERVAL=1000` under `spec.dcgmExporter.env` in the GPU Operator `ClusterPolicy` for 1-second collection.

When `monitoring.serviceMonitors.enabled` is `true`, the chart renders a `PodMonitor` instead of a scrape job and Role. Grant the cluster Prometheus read access to those exporter pods.

### On a manually started fleet

Pass `--engine-gpu` or set comma-separated `NARWHAL_ENGINE_GPUS` as `IID=UUID@ORIGIN` when starting the stack with `narwhal.observability.stack.start.cli`. See [Monitor a manually started fleet](../observe/monitoring.md#monitor-a-manually-started-fleet).
