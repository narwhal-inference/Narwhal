---
description: Deploy Narwhal's bundled Prometheus and Grafana stack on SSH hosts, Kubernetes, or beside a manually started fleet, and scrape measurement tools.
type: guide
---

# Setting up monitoring

Narwhal bundles Prometheus, Grafana, scrape configs, alert rules, and the **Narwhal Orchestrator** dashboard:

| Target | Started by | Your setup steps |
| --- | --- | --- |
| [On SSH hosts](#monitor-a-fleet-on-ssh-hosts) | `monitoring` stage of `narwhal deploy run` | Forward ports to open Grafana and verify scrapes |
| [On Kubernetes](#monitor-a-fleet-on-kubernetes) | Helm chart (`prometheus` and `grafana` Services) | Port-forward Grafana and align `monitoring.controlTokenSecret` if customized |
| [Local or manually started](#monitor-a-manually-started-fleet) | `make observe` | Start the stack with the router URL and control token |

<a id="send-alerts-to-an-alertmanager"></a>
<a id="scrape-the-engine-gpus"></a>
<a id="scrape-engine-gpus"></a>

To delegate scraping to `kube-prometheus-stack`, route alerts to Alertmanager, or collect NVIDIA Data Center GPU Manager (DCGM) GPU metrics, see [Prometheus Operator and DCGM](../integrations/monitoring.md). For dashboard panels and alert expressions, see [Reading the dashboard](dashboard.md) and [Alert rules](../reference/telemetry/alerts.md).

## Prerequisites

- SSH hosts: a deployed fleet and its run directory on the management workstation.
- Kubernetes: `kubectl` and `helm` access to the fleet namespace.

## Monitor a fleet on SSH hosts

During `narwhal deploy run`, the `monitoring` stage starts Prometheus, Grafana, and the Grafana image renderer via Docker Compose on the primary router host. Prometheus retains metrics for 30 days and runs these scrape jobs:

| Scrape job | Targets |
| --- | --- |
| `narwhal-router` | Both routers in a pair, or the single router |
| `engines` | Engine endpoints discovered from `/narwhal/targets` |
| `sidecars` | Each attestation sidecar |
| `narwhal-witness` | Lease witness on a router pair |
| `gpus` | Per-engine DCGM targets when configured (see [Scrape the engine GPUs](../integrations/monitoring.md#scrape-the-engine-gpus)) |

The `monitoring` stage writes the control token to `runs/observability/mounts/prometheus/router-token` on the host, with `mounts` set to mode `0700`. Prometheus sends that token only to router `/metrics` and `/narwhal/targets`. It scrapes engines, sidecars, and the witness without the control token.

### Open Grafana

Prometheus listens on `127.0.0.1:9090` and Grafana listens on `127.0.0.1:3000` on the router host by default. Forward both ports to your management workstation until interrupted:

```bash
narwhal deploy tunnel --forward 3000:3000 --forward 9090:9090
```

Open `http://127.0.0.1:3000/d/narwhal-router/narwhal-orchestrator`. Grafana enables anonymous dashboard access when bound to a loopback address.

!!! warning

    Binding Prometheus to a non-loopback address exposes fleet metrics and scrape targets to any host that can reach the port. Keep the default loopback address with `narwhal deploy tunnel`, or restrict the port with a firewall.

To change listen addresses, set `spec.ssh.monitoring.grafanaBindAddress` and `spec.ssh.monitoring.prometheusListenAddress` in the fleet file and rerun `narwhal deploy run`. Grafana always listens on port 3000. On non-loopback addresses, sign in as `admin` with the password in `~/Narwhal-deploy/<run_id>/runs/observability/grafana-admin-password` on the primary router host for the run that started the stack. See [SSH target](../reference/configuration/ssh.md).

### Check the scrape

With the tunnel open, list Prometheus's active scrape targets:

```bash
curl -fsS http://127.0.0.1:9090/api/v1/targets
```

Each entry in `activeTargets` names its job in `scrapePool` and reports `health: "up"` after a successful scrape. Failed scrapes record the error in `lastError`.

### Render the dashboard as an image

Grafana renders dashboards and individual panels through the renderer at `/render/d/narwhal-router/narwhal-orchestrator`. The renderer's default `BROWSER_MAX_HEIGHT` is 3,000 pixels, while the full dashboard is about 3,800 pixels tall at 1,600 pixels wide. Full-dashboard renders cut off inside the **Deployment** row, so render lower rows as individual panels.

## Monitor a fleet on Kubernetes

<a id="use-the-clusters-prometheus-and-grafana"></a>
<a id="send-alerts-and-connect-cluster-monitoring"></a>

With default values, the Helm chart deploys Services `prometheus` (port 9090) and `grafana` (port 3000, without the image renderer) in the fleet namespace. See [Use the cluster's Prometheus and Grafana](../integrations/monitoring.md#use-the-clusters-prometheus-and-grafana) to hand monitoring to `kube-prometheus-stack` or route alerts to Alertmanager, and [Helm chart values](../reference/configuration/helm-values.md) for all `monitoring.*` values.

### Open Grafana

Forward the Grafana Service to your workstation:

```bash
kubectl port-forward --address 127.0.0.1 --namespace <namespace> svc/grafana 13000:3000
```

Grafana requires a login unless `monitoring.grafana.anonymous` is enabled. When `monitoring.grafana.admin` is unset, the controller creates Secret `grafana-admin` for user `admin`. Print that password:

```bash
kubectl get secret grafana-admin --namespace <namespace> -o jsonpath='{.data.password}' | base64 -d
```

### Check the scrape

Forward the Prometheus Service to your workstation:

```bash
kubectl port-forward --address 127.0.0.1 --namespace <namespace> svc/prometheus 19090:9090
```

In a second terminal, query the scrape targets and confirm each `activeTargets` entry reports `health: "up"`:

```bash
curl -fsS http://127.0.0.1:19090/api/v1/targets
```

### Give Prometheus the control token

Router `/metrics` and `/narwhal/targets` require the control token. The bundled Prometheus mounts it from `monitoring.controlTokenSecret` (default `narwhal-router-token`, key `token`), which the controller generates when `spec.controlTokenSecret` is unset. If your fleet sets a custom `spec.controlTokenSecret`, point `monitoring.controlTokenSecret` to the same Secret name and key. Until Prometheus can read that Secret, router targets report `unable to read authorization credentials` in `lastError` and engine targets stay empty.

## Monitor a manually started fleet

Run `make observe` (or `python -m narwhal.observability.stack.start.cli`) to start the bundled Docker Compose monitoring stack on the local host for a local fleet or manually started router.

### Check the host

| Requirement | Value |
| --- | --- |
| OS | Linux |
| Docker | Docker Engine with the Compose v2 plugin (`docker compose version` prints its version) |
| Ports | 9090 for Prometheus, 3000 for Grafana, and 8081 for the renderer, free on `127.0.0.1` |
| Source | A repository checkout for `make observe`, or the installed package for the CLI module |

### Start the stack

`make observe` reads the router origin from `NARWHAL_ROUTER_URL` and the control token from `NARWHAL_ROUTER_TOKEN`. A local fleet started without `NARWHAL_ROUTER_TOKEN` writes its token to `<run dir>/router-token`. Start the stack for a local router on its default port:

```bash
NARWHAL_ROUTER_TOKEN=$(cat runs/dev/router-token) \
  NARWHAL_ROUTER_URL=http://127.0.0.1:18000 make observe
```

Without a repository checkout, export `NARWHAL_ROUTER_TOKEN` and run the CLI module directly:

```bash
python -m narwhal.observability.stack.start.cli --router-url http://127.0.0.1:18000
```

The CLI writes the Prometheus, Grafana, and token files under `./runs/observability/mounts`, starts the containers, and waits up to 60 seconds for the services and initial target scrapes. Once ready, it prints `<service> ready at <URL>` with the container ID and image for Prometheus and Grafana. If `NARWHAL_ROUTER_TOKEN` is unset, a listener port is in use, or a router or engine target fails its initial scrape, the command exits with `observability startup failed:` and the cause.

### Check the stack

The start command waits for the first scrape of the router and every engine before returning. List active scrape targets (also shown on Prometheus's `/targets` page):

```bash
curl -fsS http://127.0.0.1:9090/api/v1/targets
```

If a later `/narwhal/targets` read fails, Prometheus retains the last successful engine target list. Before the first successful read, no engine targets appear.

Query the loaded alert rules:

```bash
curl -fsS http://127.0.0.1:9090/api/v1/rules
```

Check Grafana health:

```bash
curl -fsS http://127.0.0.1:3000/api/health
```

### Name a router pair and set the other options

For a router pair, pass both routers, the load balancer fronting the primary, and the lease witness (ports below are examples):

```bash
python -m narwhal.observability.stack.start.cli \
  --router-url http://127.0.0.1:8000 --router-url http://127.0.0.1:8001 \
  --targets-url http://127.0.0.1:8080 \
  --witness-url http://127.0.0.1:8470
```

Configure optional targets and bind addresses with flags or environment variables:

| Variable | Option | Sets |
| --- | --- | --- |
| `NARWHAL_SIDECAR_URLS` | `--sidecar-url` | Comma-separated attestation sidecar origins to scrape |
| `NARWHAL_FLEET_NAME` | `--fleet-name` | `fleet` label for every series (default `default`) |
| `NARWHAL_ALERTMANAGER_URL` | `--alertmanager-url` | Alertmanager URL for forwarding alerts |
| `NARWHAL_ENGINE_GPUS` | `--engine-gpu` | Comma-separated [engine GPUs](../integrations/monitoring.md#scrape-the-engine-gpus) as `IID=UUID@ORIGIN` |
| `NARWHAL_PROMETHEUS_LISTEN_ADDRESS` | | Prometheus listen address and port (default `127.0.0.1:9090`) |
| `NARWHAL_GRAFANA_BIND_ADDRESS` | | Grafana bind address (default `127.0.0.1`) |

!!! warning

    Binding Prometheus to a non-loopback address exposes fleet metrics and scrape targets to any host that can reach the port. Keep the default loopback address with an SSH tunnel, or restrict the port with a firewall.

With a non-loopback Grafana address, sign in as `admin` using the password in `runs/observability/grafana-admin-password` under the working directory where the stack started.

Fleet names accept lowercase letters, digits, `.`, `_`, and `-`. Restarting the stack from the same directory with a new fleet name removes the previous fleet's containers while keeping their volumes.

See [Module commands](../reference/cli/modules.md) and [Environment variables](../reference/configuration/environment.md) for all flags and variables.

## Scrape the measurement tools

`narwhal-check` and `narwhal-profile` serve progress metrics while preflight checks, first-token calibration, or live sweeps run. The dashboard reads these series to show an engine as `Preflight`, `Calibrating`, or `Profiling`.

Set `NARWHAL_TOOL_METRICS_URL` to an `http://host:port` address when starting the monitoring stack so the `narwhal-tools` job scrapes that endpoint:

```bash
NARWHAL_ROUTER_TOKEN=<control token> NARWHAL_ROUTER_URL=http://127.0.0.1:8000 \
  NARWHAL_TOOL_METRICS_URL=http://127.0.0.1:9108 make observe
```

Pass the same address in `--metrics-url` (or `NARWHAL_TOOL_METRICS_URL`) when running the tool:

```bash
narwhal-check --fleet fleet.json --metrics-url http://127.0.0.1:9108
```

Each tool listens only while its operation runs, so the target stays down between runs and bundled target-down alerts exclude this job. See [Deployment and process metrics](../reference/telemetry/process-metrics.md).
