---
description: Deploy Narwhal's bundled Prometheus and Grafana stack on SSH hosts, Kubernetes, or beside a manually started fleet, and scrape measurement tools.
type: guide
---

# Setting up monitoring

Narwhal bundles Prometheus, Grafana, scrape configs, alert rules, and a dashboard. Setup depends on the deployment target:

| Fleet | Started by | Manual setup |
| --- | --- | --- |
| [On SSH hosts](#monitor-a-fleet-on-ssh-hosts) | `monitoring` stage of `narwhal deploy run` | Accessing the stack and setting an Alertmanager |
| [On Kubernetes](#monitor-a-fleet-on-kubernetes) | Helm chart, or the cluster's Prometheus Operator and Grafana | Accessing the stack, setting an Alertmanager, and choosing which stack to use |
| [Local or manually started](#monitor-a-manually-started-fleet) | `make observe` | Starting the stack and configuring targets |

For the panels, see [Reading the dashboard](dashboard.md). For the alerts, see [Alert rules](../reference/telemetry/alerts.md). To use a cluster Prometheus Operator, Alertmanager, or NVIDIA Data Center GPU Manager (DCGM) GPU metrics, see [Prometheus Operator and DCGM](../integrations/monitoring.md).

## Prerequisites

- SSH hosts: a deployed fleet and its run directory.
- Kubernetes: `kubectl` and `helm` access to the fleet namespace.

## Monitor a fleet on SSH hosts

The `monitoring` stage of `narwhal deploy run` launches Prometheus, Grafana, and the Grafana image renderer via Docker Compose on the primary router host. Prometheus scrapes both routers in a pair, engines discovered from `/narwhal/targets`, each attestation sidecar, and the lease witness, retaining metrics for 30 days.

Prometheus attaches the control token to router scrapes and `/narwhal/targets` reads, not to engines, sidecars, or the witness. The stage writes the token to `runs/observability/mounts/prometheus/router-token` on the host, with `mounts` set to mode 0700.

### Open Grafana

By default, Prometheus listens on `127.0.0.1:9090` and Grafana on `127.0.0.1:3000` of the router host. This command forwards both ports to the workstation until you interrupt it:

```bash
narwhal deploy tunnel --forward 3000:3000 --forward 9090:9090
```

Open `http://127.0.0.1:3000/d/narwhal-router/narwhal-orchestrator` for the dashboard. Anonymous dashboard access is enabled when Grafana is bound to a loopback address.

!!! warning

    Binding Prometheus to a non-loopback address exposes fleet metrics and scrape targets to any host that can reach the port. Keep the default loopback address with `narwhal deploy tunnel`, or restrict the port with a firewall.

To listen on other addresses, set `spec.ssh.monitoring.grafanaBindAddress` and `spec.ssh.monitoring.prometheusListenAddress` in the fleet file and rerun `narwhal deploy run`. Grafana always listens on port 3000. On non-loopback addresses, sign in as `admin` with the password in `~/Narwhal-deploy/<run_id>/runs/observability/grafana-admin-password` on the primary router host for the run that started the stack. See [SSH target](../reference/configuration/ssh.md).

### Check the scrape

With the tunnel open, list the scrape targets of Prometheus:

```bash
curl -fsS http://127.0.0.1:9090/api/v1/targets
```

Each entry of `activeTargets` gives its scrape job in `scrapePool` and its scrape status in `health`. The jobs are `narwhal-router`, `engines` and `sidecars`, with `narwhal-witness` for a router pair and `gpus` when scraping [engine GPUs](../integrations/monitoring.md#scrape-the-engine-gpus). `health` is `up` after a successful scrape, and a failed scrape records its error in `lastError`.

### Send alerts to an Alertmanager

To route alerts from the SSH Prometheus instance to an Alertmanager, see [Send alerts to Alertmanager](../integrations/monitoring.md#send-alerts-to-alertmanager).

### Render the dashboard as an image

Grafana renders dashboards or panels through the renderer at `/render/d/narwhal-router/narwhal-orchestrator`. The renderer's default `BROWSER_MAX_HEIGHT` is 3,000 pixels, while the full dashboard is about 3,800 pixels tall at 1,600 pixels wide, so full-dashboard renders cut off inside the **Deployment** row. Render lower rows as individual panels.

## Monitor a fleet on Kubernetes

With its default values, the Helm chart starts Prometheus and Grafana in the namespace of the fleet, as the Services `prometheus` on port 9090 and `grafana` on port 3000. The Helm chart deploys Grafana without the image renderer. To use your cluster's Prometheus Operator and Grafana instead, see [Use the cluster's Prometheus and Grafana](../integrations/monitoring.md#use-the-clusters-prometheus-and-grafana).

### Open Grafana

Forward the Grafana Service to the workstation:

```bash
kubectl port-forward --address 127.0.0.1 --namespace <namespace> svc/grafana 13000:3000
```

Grafana requires authentication unless `monitoring.grafana.anonymous` is enabled. If `monitoring.grafana.admin` is not configured, the controller creates the `grafana-admin` Secret with the username `admin`. This command prints its password:

```bash
kubectl get secret grafana-admin --namespace <namespace> -o jsonpath='{.data.password}' | base64 -d
```

### Check the scrape

Forward the Prometheus port to the workstation:

```bash
kubectl port-forward --address 127.0.0.1 --namespace <namespace> svc/prometheus 19090:9090
```

In a second terminal, list the targets:

```bash
curl -fsS http://127.0.0.1:19090/api/v1/targets
```

After a successful scrape, each entry in `activeTargets` has `health: "up"` and names its scrape job in `scrapePool`.

### Give Prometheus the control token

The routers' `/metrics` and `/narwhal/targets` endpoints require the control token. The chart's Prometheus mounts it from `monitoring.controlTokenSecret` (default `narwhal-router-token`, key `token`), generated by the controller when `spec.controlTokenSecret` is unset. If your fleet sets its own Secret in `spec.controlTokenSecret`, match `monitoring.controlTokenSecret` to the same name and key. Until Prometheus can read that Secret, it sends no router requests: router targets report `unable to read authorization credentials` in `lastError`, and engine targets stay empty.

<a id="use-the-clusters-prometheus-and-grafana"></a>
### Send alerts and connect cluster monitoring

To forward alerts to Alertmanager or hand scraping and dashboards off to `kube-prometheus-stack`, see [Prometheus Operator and DCGM](../integrations/monitoring.md). For the complete monitoring value reference, see [Helm chart values](../reference/configuration/helm-values.md).

## Monitor a manually started fleet

For a manually started router or a local fleet, start the stack yourself. `make observe` starts the same stack as a deployment, on the machine where you run it.

### Check the host

| Requirement | Value |
| --- | --- |
| OS | Linux |
| Docker | Docker Engine with the Compose v2 plugin. `docker compose version` prints its version |
| Ports | 9090 for Prometheus, 3000 for Grafana and 8081 for the renderer, free on `127.0.0.1` |
| Source | A checkout of the repository for `make observe`, or the installed package for the module |

### Start the stack

`make observe` reads the router from `NARWHAL_ROUTER_URL` and the control token from `NARWHAL_ROUTER_TOKEN`. Prometheus sends that token to `/metrics` and `/narwhal/targets`. A local fleet started without `NARWHAL_ROUTER_TOKEN` stores its token in `<run dir>/router-token`. This command starts the stack for a local router on its default port:

```bash
NARWHAL_ROUTER_TOKEN=$(cat runs/dev/router-token) \
  NARWHAL_ROUTER_URL=http://127.0.0.1:18000 make observe
```

Without a checkout, run the module that `make observe` runs, with `NARWHAL_ROUTER_TOKEN` set:

```bash
python -m narwhal.observability.stack.start.cli --router-url http://127.0.0.1:18000
```

The command writes the Prometheus and Grafana files and the token to `runs/observability/mounts` under the current directory. It starts the containers and waits up to 60 seconds for the services and initial target scrapes. It prints `<service> ready at <URL>` with the container ID and image for Prometheus and Grafana. It fails with `observability startup failed:` and the cause if `NARWHAL_ROUTER_TOKEN` is unset, a listener port is in use, or a router or engine target is not up.

### Check the stack

The start command already waited for an initial scrape of the router and every engine. List the active scrape targets:

```bash
curl -fsS http://127.0.0.1:9090/api/v1/targets
```

Prometheus's `/targets` page shows the same discovery state and any scrape errors. If a `/narwhal/targets` read fails, Prometheus keeps the last successful engine target list. Before the first successful read, no engine targets appear.

Query the loaded alert rules from the host:

```bash
curl -fsS http://127.0.0.1:9090/api/v1/rules
```

Check Grafana:

```bash
curl -fsS http://127.0.0.1:3000/api/health
```

### Name a router pair and set the other options

For a router pair, name both routers, the load balancer that forwards to the primary and the witness. The ports in this command are examples:

```bash
python -m narwhal.observability.stack.start.cli \
  --router-url http://127.0.0.1:8000 --router-url http://127.0.0.1:8001 \
  --targets-url http://127.0.0.1:8080 \
  --witness-url http://127.0.0.1:8470
```

These variables set the rest:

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

With a non-loopback Grafana address, sign in as `admin` with the password in `runs/observability/grafana-admin-password` under the directory where the stack started.

Fleet names can contain lowercase letters, digits, `.`, `_`, and `-`. Starting the stack from the same directory with a new fleet name removes the previous fleet's containers while keeping their volumes.

For the options, see [Module commands](../reference/cli/modules.md). For the variables, see [Environment variables](../reference/configuration/environment.md).

## Scrape the measurement tools

`narwhal-check` and `narwhal-profile` serve their progress as metrics while a preflight, a first-token calibration or a live sweep runs. The dashboard uses them to show an engine as Preflight, Calibrating or Profiling.

Set `NARWHAL_TOOL_METRICS_URL` to an `http://host:port` address when you start the stack. The `narwhal-tools` scrape job then scrapes that address:

```bash
NARWHAL_ROUTER_TOKEN=<control token> NARWHAL_ROUTER_URL=http://127.0.0.1:8000 \
  NARWHAL_TOOL_METRICS_URL=http://127.0.0.1:9108 make observe
```

Run the tool with the same address in `--metrics-url` or in the same variable:

```bash
narwhal-check --fleet fleet.json --metrics-url http://127.0.0.1:9108
```

The tool listens only while its operation runs, so the target stays down between runs. The bundled target-down alerts exclude this job. For the metrics, see [Deployment and process metrics](../reference/telemetry/process-metrics.md).

<a id="scrape-the-engine-gpus"></a>
## Scrape engine GPUs

To collect GPU utilization, memory, and power from the NVIDIA DCGM exporter on SSH hosts, Kubernetes, or a manual stack, see [Scrape the engine GPUs](../integrations/monitoring.md#scrape-the-engine-gpus).
