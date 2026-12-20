---
description: Navigate the variables, markers, rows, and panels of the Narwhal Orchestrator Grafana dashboard.
type: guide
---

# Reading the dashboard

When latency rises, select the affected fleet and time range in Narwhal Orchestrator, compare latency panels with traffic, then inspect the serving engines. [Investigate a latency rise](#investigate-a-latency-rise) walks through those steps, and the sections that follow describe each row.

For the metrics behind the panels, see [Traffic metrics](../reference/telemetry/traffic-metrics.md), [Role control metrics](../reference/telemetry/control-metrics.md), [Engine and runtime metrics](../reference/telemetry/engine-metrics.md) and [Deployment and process metrics](../reference/telemetry/process-metrics.md).

## Prerequisites

- A monitoring stack that scrapes the fleet, with Grafana open at the dashboard `narwhal-router`, as in [Setting up monitoring](monitoring.md).

## Choose what the dashboard shows

### Set the variables

| Variable | Selects |
| --- | --- |
| **Data source** | Prometheus data source queried by the panels. |
| **Fleet** | Single `fleet` label value matched by every query. |
| **Router** | Routers whose series appear (all by default). |
| **Engine detail** | Engines shown in the **Engines** and **GPUs** rows (all by default). |

### Set the time range

The dashboard opens on the last 15 minutes and refreshes every 5 seconds. The headline tables and **Engine joins and leaves** aggregate across the full displayed range, so widening the range changes their counts.

### Know which router a panel reads

A router pair exports two sets of series. Router-state panels (pools, admission, queues, and retry credits) query the active router: a selected router whose last scrape succeeded and that reports ready. If none qualifies, they fall back to the scraped router with the highest lease epoch.

A router restart resets its latency histograms, so quantiles rebuild from that point.

### Read the markers

The panels show these vertical event markers:

| Marker | Marks |
| --- | --- |
| **Narwhal warnings** | Start of a firing `warn` alert. |
| **Narwhal pages** | Start of a firing `page` alert. |
| **Membership changes** | New membership generation on a ready router. |
| **Router takeovers** | Router claiming a new lease epoch. |
| **Engine drains** | Engine leaving placement for a drain. |
| **Engine readmissions** | Engine returning to placement. |

## Investigate a latency rise

1. Set **Fleet** to the affected fleet and start the time range before the rise. The headline tables aggregate across the full displayed range.
2. Read **Latency** in the headline row. **TTFT %SLO** and **TPOT %SLO** show which target p95 approaches or exceeds. In **Latency and token throughput**, find when that percentile crossed the SLO line.
3. Inspect traffic at that timestamp. **Request outcomes** shows whether offered rate rose and whether requests began ending as refused, rejected, or expired. **Token throughput** shows whether prompt or output tokens per second shifted with it.
4. Find where requests waited. TTFT runs from arrival to end of prefill. Compare a TTFT rise with **Queue depth** and the admission queue and prefill seat lines of **Request waiting time**. TPOT runs from end of prefill to the last output token, including KV handoff and decode seat wait. Compare a TPOT rise with the decode seat line of **Request waiting time**, the decode line of **Queue depth**, and the decode pool in **Pool pressure**.
5. Check the engines. Markers flag any drain, membership change, or router takeover at that time, and **Engine role history** highlights role switches, ejections, or drains. In the **Engines** table, check **State**, **Resident**, **Running**, and **KV cache** for engines in the loaded role.

## Read the headline row

- **Requests**: Counts requests that ended in the displayed range: **Offered**, **Served**, **Cancelled**, **Refused**, **Rejected**, **Failed**, and **Expired**. **Within SLO** is the share that met both the TTFT and TPOT targets. **Dropped** is the share refused, rejected, failed, or expired.
- **Latency**: Shows latency against the SLO. **TTFT %SLO** and **TPOT %SLO** report the 95th percentile as a share of the target (amber from 80%, red from 100%). **TTFT p95** and **TPOT p95** show those percentiles in seconds.
- **Router**: Shows the readiness of each router scraped in the last 15 seconds and the count of firing Narwhal alerts.

## Read the Engines row

The table shows each engine's current state, one row per engine (8 per page):

| Column | Shows |
| --- | --- |
| **Engine**, **Backend** | Engine ID and backend. |
| **Role** | Prefill or Decode, or N/A if the router reports neither. |
| **State** | Most serious active state for the engine. |
| **Resident** | Router's requests on the engine, scaled to the busiest engine. |
| **Running** | Requests the engine reports as running, scaled to the busiest engine. |
| **KV cache** | Engine's KV cache usage as a percentage. |
| **Prefix hits** | Share of prompt tokens served from the prefix cache. |
| **Tokens/s** | Prompt tokens/s for prefill engines, output tokens/s for decode engines. |
| **GPU busy**, **GPU power** | Mean GPU utilization and total power draw from the NVIDIA Data Center GPU Manager (DCGM) exporter. N/A until Prometheus scrapes an exporter. |

**State** ranks states in this order and displays the first that applies: Restarting, Unreachable, Blocked, Validating, Ejected, Leaving, Draining, Quarantined, Verifying, Probation, Preflight, Profiling, Calibrating, Probing, Backlogged, Switching, and Serving. Restarting means unreachable during a drain. Leaving means draining prior to removal. Preflight, Profiling, and Calibrating come from a Narwhal tool reporting the engine (see [Scrape the measurement tools](monitoring.md#scrape-the-measurement-tools)). Probing means the engine is serving requests from a client other than a router or reporting tool. Backlogged means requests are waiting. Switching means the engine is still finishing requests from its previous role. For health states, see [Engine health](../concepts/engine-health.md).

**Engine role history** shows each engine's role over time in the same row order, followed by engines that left during the displayed range. Quarantined, Draining, Leaving, Ejected, Validating, Blocked, Unreachable, and Restarting periods replace the role for their duration.

## Read the Latency and token throughput row

- **Time to first token**: p50, p95, and p99 from request arrival at the router to end of prefill, with an SLO target line.
- **Time per output token**: p50, p95, and p99 mean time per output token after prefill completion (including KV handoff and decode seat wait), with an SLO target line.
- **Token throughput**: Prompt tokens per second reported by engines and output tokens per second observed by the router.

The SLO line is labeled `SLO (configured)` or `SLO (derived)` based on how the target was set.

## Read the Request outcomes and fleet events row

- **Request outcomes**: Which outcome explains unserved requests? Plots the offered rate alongside completed, failed, refused (predictive), rejected (capacity), rejected (not ready), expired, cancelled, and invalid rates. See [Requests and latency](../troubleshooting/requests.md) for causes.
- **Fleet events**: Which alerts fired, and on which engine? One row per alert and engine, red for page alerts and amber for warnings. See [Alert rules](../reference/telemetry/alerts.md).
- **Engine joins and leaves**: Did membership change? Join and Leave rows cover the displayed range. **Completed** counts engines that joined or left, **Refused** counts refused requests, and **Cancelled** counts leaves ended by readmission or a whole-wave hold.

## Read the Pool assignments row

**Pool assignments** plots the counts of prefill, decode, and ejected engines. Equal counts overlap, and the legend shows the latest value for each.

## Read the Pool pressure, admission and queue depth row

- **Pool pressure**: How heavily loaded is each pool relative to its latency target? Plots scheduler load for prefill and decode as a fraction of target.
- **Admission in-flight**: How close is the router to its in-flight limit? Plots requests holding an admission seat against the limit.
- **Queue depth**: Where are requests waiting? Plots requests queued for admission, prefill seats, and decode seats.

For the limit and queue, see [Admission and retries](../concepts/admission.md).

## Read the Request waiting time and retries row

- **Request waiting time**: How long do requests wait at each stage? Plots p95 wait in the admission queue, for a prefill seat, and for a decode seat, plus p95 admission-seat hold time.
- **Retries and early exits**: Rates of retry attempts, retries denied by the shared quota, requests completed after retry, and requests ending before input sizing.
- **Retry credits**: Available credits for new retries.

## Read the Deployment row

The deployment row uses status from whichever router reported most recently.

- **Stages not passed**: Counts the stage instances in the latest run that did not pass. It shows N/A until a router reports deployment status.
- **Stage table**: Lists each stage that did not pass and its state. If all stages passed, the table says `No stage reported as not passed`.
- **Deployment age**: Shows elapsed time since the last full deployment, the last successful preflight, and the measurements used for the current profiles and calibration. A run that reuses profiles or calibration keeps their original measurement times.
- **Reused evidence**: Lists stage instances copied from an earlier run and identifies that run. It says `No reused evidence` when the latest run copied none.
- **Fabric edges**: Compares measured bandwidth on each directed edge with the handoff budget for its source engines. Covers inter-host edges only. Single-host fleets don't produce measured edges.
- **Engine attestation**: Shows each engine's attested binding digest. A new digest means the router recorded a different engine binding.
- **Supervisor restarts**: Counts router and sidecar restarts under Docker's restart policy, plus engine container restarts reported by Kubernetes.

For a stage that did not pass, see [Deployment stages](../troubleshooting/deploy.md).

## Read the Router event loop row

**Router event loop** plots the fraction of time the router's event loop is busy and its monitoring deadline lag.

## Read the GPUs row

Collapsed by default. Plots each engine's GPUs from the NVIDIA DCGM exporter, staying empty until Prometheus scrapes an exporter. See [Scrape the engine GPUs](../integrations/monitoring.md#scrape-the-engine-gpus).

- **GPU busy**: Mean utilization across the engine's GPUs.
- **GPU memory**: Memory in use on the engine's GPUs.
- **GPU power**: Total power draw across the engine's GPUs.

## Read the Router pair row

Collapsed by default.

- **Router roles**: Timeline of each router as Active, Standby, Fenced, or Down, with its lease epoch below.
- **Lease witness**: Shows when the SSH witness counts each router's lease as unexpired, or marks the witness Down during scrape failures. Lower lanes show lease epoch, refused claims in the last minute, and seconds until a stateless witness can grant a lease. If Prometheus isn't scraping a witness, a single lane reads `No witness is scraped for this fleet`.

For the lease and a takeover, see [Router lease and failover](../concepts/router-failover.md).
