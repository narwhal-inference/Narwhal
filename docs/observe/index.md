---
description: Compare the live view, monitoring stack, and Grafana dashboard to choose the right tool for inspecting a fleet.
type: guide
hide:
  - toc
---

# Observe

Watch live engine roles and latency in your terminal, or query historical metrics and alerts through Prometheus and Grafana.

## Choose a view

| Question | View | Needs |
| --- | --- | --- |
| What is the fleet doing right now? Which role does each engine hold, how loaded is it, and did a role just change? | [Live view](live-view.md) | A local, SSH, or Kubernetes fleet. Polls the primary directly without the monitoring stack. |
| How did latency change over time? Did the fleet meet its SLO, which alerts fired, and what do engine metrics show? | [Dashboard](dashboard.md) | Prometheus and Grafana. |

See [Setting up monitoring](monitoring.md) to start the bundled stack, or [Prometheus Operator and DCGM](../integrations/monitoring.md) to connect Prometheus Operator, Alertmanager, or NVIDIA DCGM GPU metrics. For one-shot CLI checks and diagnostic bundles, see [Checking fleet state](../operate/state.md) and [Collecting diagnostics](../operate/diagnostics.md).

<div class="grid cards" markdown>

-   [Setting up monitoring](monitoring.md)

    ---

    Run Prometheus and Grafana on SSH hosts, Kubernetes, or beside a manual fleet.

-   [Reading the live view](live-view.md)

    ---

    Read each section of the terminal view drawn by `narwhal fleet watch` and `narwhal dev watch`.

-   [Reading the dashboard](dashboard.md)

    ---

    Map fleet questions to the matching row and panel in Grafana.

-   [Request journal](../reference/files/journal.md)

    ---

    Inspect per-request fields recorded in the router journal.

-   [Traffic metrics](../reference/telemetry/traffic-metrics.md)

    ---

    Query counters, gauges, and histograms exposed by the router at `/metrics`.

-   [Alert rules](../reference/telemetry/alerts.md)

    ---

    Review the expression and meaning of each shipped alert rule.

</div>

## Live view

`narwhal dev watch` inspects a local fleet, and `narwhal fleet watch` inspects SSH, Kubernetes (`--target kubernetes`), or `--target local` fleets. Both commands poll `/narwhal/state` and `/metrics` on the primary once per second without storing history after exit.

## Monitoring stack

Narwhal ships Prometheus and Grafana with scrape rules, 17 alert rules, and the Narwhal Orchestrator dashboard. Every 5 seconds, Prometheus scrapes routers, engines listed at `/narwhal/targets`, attestation sidecars, and any configured lease witness or measurement tool. When you configure an Alertmanager URL, Prometheus forwards firing alerts to Alertmanager.

On SSH hosts, the `monitoring` stage of `narwhal deploy run` starts the stack. On Kubernetes, the Helm chart deploys it, and `make observe` starts it locally.

## Dashboard

The Grafana dashboard queries Prometheus over your selected time range and adds four views beyond the terminal live view:

- Request outcome rates and the share within the SLO.
- Engine-reported running requests, KV cache use, and prefix cache hits.
- Engine role history and firing alerts.
- Deployment status and router pair lease state.
