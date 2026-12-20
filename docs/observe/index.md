---
description: Compare the live view, monitoring stack, and Grafana dashboard to choose the right tool for inspecting a fleet.
type: guide
hide:
  - toc
---

# Observe

## Choose a view

Pick a view based on whether you need current fleet state or historical trends:

| Question | View | Needs |
| --- | --- | --- |
| What is the fleet doing right now? Which role does each engine hold, how loaded is it, and did a role just change? | [Live view](live-view.md) | A local or SSH fleet reachable from your workstation. Doesn't need the monitoring stack, and discards history on exit. |
| How did latency change over time? Did the fleet meet its SLO, which alerts fired, and what do engine metrics show? | [Dashboard](dashboard.md) | The monitoring stack. Also required for Kubernetes fleets, which the live view can't reach. |

To reach Grafana or run Narwhal's bundled stack for a local or manually started fleet, see [Setting up monitoring](monitoring.md). To connect Prometheus Operator, Alertmanager, or NVIDIA DCGM GPU metrics, see [Prometheus Operator and DCGM](../integrations/monitoring.md). To check fleet state from the CLI, see [Checking fleet state](../operate/state.md). To collect logs and state for a report, see [Collecting diagnostics](../operate/diagnostics.md).

<div class="grid cards" markdown>

-   [Setting up monitoring](monitoring.md)

    ---

    Run Prometheus and Grafana on SSH hosts, Kubernetes, or beside a manually started fleet.

-   [Reading the live view](live-view.md)

    ---

    Read each section of the terminal view drawn by `narwhal fleet watch` and `narwhal dev watch`.

-   [Reading the dashboard](dashboard.md)

    ---

    Map questions about the fleet to the matching row and panel in Grafana.

-   [Request journal](../reference/files/journal.md)

    ---

    Look up the fields written for each request in the router journal.

-   [Traffic metrics](../reference/telemetry/traffic-metrics.md)

    ---

    Look up metrics exposed by the router at `/metrics`.

-   [Alert rules](../reference/telemetry/alerts.md)

    ---

    Look up the expression and meaning of each shipped alert rule.

</div>

## Live view

`narwhal dev watch` shows a local fleet, and `narwhal fleet watch` shows a fleet on SSH hosts. Both poll `/narwhal/state` and `/metrics` from the lease-holding router once a second. The view summarizes each engine's role, request count, and health, plus TTFT, TPOT, throughput, role changes, and the controller's last decision over the past 30 seconds. Use Prometheus and the dashboard for longer time ranges or Kubernetes fleets.

## Monitoring stack

Narwhal ships Prometheus and Grafana with preconfigured scraping, 17 alert rules, and a dashboard. Every 5 seconds, Prometheus scrapes routers, engines discovered from `/narwhal/targets`, and attestation sidecars, plus the lease witness and measurement tools when configured. Firing alerts forward to Alertmanager if configured. The `monitoring` stage of `narwhal deploy run` starts the stack on SSH hosts, the Helm chart runs it on Kubernetes, and local or manual fleets use `make observe`.

## Dashboard

The Narwhal Orchestrator dashboard in Grafana queries Prometheus history over your selected time range. In addition to the live view figures, it displays:

- Request outcomes by rate and the share within the SLO.
- Engine-reported running requests, KV cache use, and prefix cache hits.
- Engine role history and firing alerts.
- Deployment status and router pair lease state.
