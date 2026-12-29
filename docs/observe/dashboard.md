---
description: Navigate the variables, markers, rows, and panels of the Narwhal Orchestrator Grafana dashboard.
type: guide
---

# Reading the dashboard

Use the **Narwhal Orchestrator** Grafana dashboard (`narwhal-router`) to track fleet latency against SLO targets and inspect engine roles and queue pressure. Follow [Investigate a latency rise](#investigate-a-latency-rise) when latency climbs toward an SLO target.

For the underlying Prometheus series, see [Traffic metrics](../reference/telemetry/traffic-metrics.md), [Role control metrics](../reference/telemetry/control-metrics.md), [Engine and runtime metrics](../reference/telemetry/engine-metrics.md), and [Deployment and process metrics](../reference/telemetry/process-metrics.md).

## Prerequisites

- Prometheus scraping the fleet and Grafana open at the `narwhal-router` dashboard. See [Setting up monitoring](monitoring.md).

## Choose what the dashboard shows

### Set the variables

| Variable | Selects |
| --- | --- |
| **Data source** | Prometheus data source queried by the panels |
| **Fleet** | Single `fleet` label value matched by every query |
| **Router** | Routers whose series appear (all by default) |
| **Engine detail** | Engines shown in the **Engines** and **GPUs** rows (all by default) |

### Set the time range

The dashboard opens on the last 15 minutes and refreshes every 5 seconds. The headline tables and **Engine joins and leaves** aggregate across the full displayed window, so widening the time range changes their totals.

### Know which router a panel reads

Both routers in a pair export series. Router-state panels (pools, admission, queues, and retry credits) query the active router: a selected router whose last scrape succeeded and that reports ready. If neither router qualifies, those panels fall back to the scraped router with the highest lease epoch.

Restarting a router resets its latency histograms, so quantiles rebuild from that point.

### Read the markers

Vertical event markers appear across time-series panels:

| Marker | Event |
| --- | --- |
| **Narwhal warnings** | Start of a firing `warn` alert |
| **Narwhal pages** | Start of a firing `page` alert |
| **Membership changes** | New membership generation on a ready router |
| **Router takeovers** | Router claiming a new lease epoch |
| **Engine drains** | Engine leaving placement for a drain |
| **Engine readmissions** | Engine returning to placement |

## Investigate a latency rise

1. Set **Fleet** to the affected fleet and start the time range before the rise.
2. Check **Latency** in the headline row to see whether **TTFT %SLO** or **TPOT %SLO** approaches 100%. Find when p95 crossed the target line in **Latency and token throughput**.
3. Inspect **Request outcomes** at that timestamp for higher offered load or refused, rejected, or expired requests. Check **Token throughput** for shifts in prompt or output tokens per second.
4. Locate where requests waited:
   - For a TTFT rise, compare **Queue depth** with the admission queue and prefill seat lines in **Request waiting time**.
   - For a TPOT rise, compare decode seat wait in **Request waiting time** with decode **Queue depth** and decode **Pool pressure**.
5. Check event markers and **Engine role history** for drains, ejections, role switches, membership changes, or router takeovers. In the **Engines** table, inspect **State**, **Resident**, **Running**, and **KV cache** for engines in the loaded role.

## Read the headline row

| Panel | Shows |
| --- | --- |
| **Requests** | Ended requests in the displayed range (**Offered**, **Served**, **Cancelled**, **Refused**, **Rejected**, **Failed**, **Expired**). **Within SLO** is the share meeting both TTFT and TPOT targets. **Dropped** is the share refused, rejected, failed, or expired. |
| **Latency** | 95th-percentile latency against each SLO target. **TTFT %SLO** and **TPOT %SLO** show target shares (amber from 80%, red from 100%). **TTFT p95** and **TPOT p95** report seconds. |
| **Router** | Readiness of each router scraped in the last 15 seconds, plus the count of firing Narwhal alerts. |

## Read the Engines row

The **Engines** table displays each engine's current state (8 rows per page):

| Column | Shows |
| --- | --- |
| **Engine**, **Backend** | Engine ID and backend |
| **Role** | Prefill, Decode, or N/A when the router reports neither |
| **State** | Highest-priority active condition on the engine |
| **Resident** | Router requests assigned to the engine, scaled to the busiest engine |
| **Running** | Requests the engine reports as running, scaled to the busiest engine |
| **KV cache** | Engine KV cache usage as a percentage |
| **Prefix hits** | Share of prompt tokens served from the prefix cache |
| **Tokens/s** | Prompt tokens/s on prefill engines, output tokens/s on decode engines |
| **GPU busy**, **GPU power** | Mean GPU utilization and total power draw from the NVIDIA Data Center GPU Manager (DCGM) exporter (N/A until Prometheus scrapes an exporter) |

**State** evaluates conditions in this precedence order and displays the first match: `Restarting`, `Unreachable`, `Blocked`, `Validating`, `Ejected`, `Leaving`, `Draining`, `Quarantined`, `Verifying`, `Probation`, `Preflight`, `Profiling`, `Calibrating`, `Probing`, `Backlogged`, `Switching`, `Serving`.

| State | Meaning |
| --- | --- |
| `Restarting` | Unreachable during a drain |
| `Leaving` | Draining before removal from the fleet |
| `Preflight`, `Profiling`, `Calibrating` | Active run reported by a Narwhal measurement tool (see [Scrape the measurement tools](monitoring.md#scrape-the-measurement-tools)) |
| `Probing` | Serving requests from a client other than a router or reporting tool |
| `Backlogged` | Requests are waiting on the engine |
| `Switching` | Finishing in-flight requests from the engine's previous role |

See [Engine health](../concepts/engine-health.md) for the remaining health states.

**Engine role history** plots each engine's role over time in the same row order, followed by engines that left during the displayed range. `Quarantined`, `Draining`, `Leaving`, `Ejected`, `Validating`, `Blocked`, `Unreachable`, and `Restarting` intervals replace the role for their duration.

## Read the Latency and token throughput row

| Panel | Shows |
| --- | --- |
| **Time to first token** | p50, p95, and p99 from request arrival at the router to end of prefill, with an SLO target line |
| **Time per output token** | p50, p95, and p99 mean time per output token after prefill finishes (including KV handoff and decode seat wait), with an SLO target line |
| **Token throughput** | Prompt tokens/s reported by engines and output tokens/s observed by the router |

The target line reads `SLO (configured)` or `SLO (derived)` depending on how the fleet set its target.

## Read the Request outcomes and fleet events row

| Panel | Shows |
| --- | --- |
| **Request outcomes** | Offered rate alongside completed, failed, refused (predictive), rejected (capacity), rejected (not ready), expired, cancelled, and invalid rates. See [Requests and latency](../troubleshooting/requests.md). |
| **Fleet events** | Firing alerts by alert name and engine (red for `page`, amber for `warn`). See [Alert rules](../reference/telemetry/alerts.md). |
| **Engine joins and leaves** | Membership Join and Leave counts over the displayed range. **Completed** counts engines that joined or left, **Refused** counts refused requests, and **Cancelled** counts leaves ended by readmission or a whole-wave hold. |

## Read the Pool assignments row

**Pool assignments** plots the counts of prefill, decode, and ejected engines. Equal counts overlap on the chart, and the legend displays each series' latest value.

## Read the Pool pressure, admission and queue depth row

| Panel | Shows |
| --- | --- |
| **Pool pressure** | Scheduler load on the prefill and decode pools as a fraction of each latency target |
| **Admission in-flight** | Requests holding an admission seat compared against the router's in-flight limit |
| **Queue depth** | Requests queued for admission, prefill seats, and decode seats |

See [Admission and retries](../concepts/admission.md) for admission limits and queueing.

## Read the Request waiting time and retries row

| Panel | Shows |
| --- | --- |
| **Request waiting time** | p95 wait in the admission queue, for a prefill seat, and for a decode seat, plus p95 admission-seat hold time |
| **Retries and early exits** | Rates of retry attempts, retries denied by the shared quota, requests completed after retry, and requests ending before input sizing |
| **Retry credits** | Available credits for new retries |

## Read the Deployment row

The **Deployment** row reads status from whichever router reported most recently:

| Panel | Shows |
| --- | --- |
| **Stages not passed** | Count of stage instances in the latest run that did not pass (N/A until a router reports deployment status) |
| **Stage table** | Each stage that did not pass and its state, or `No stage reported as not passed` when all stages passed |
| **Deployment age** | Elapsed time since the last full deployment, last successful preflight, and the measurements behind the active profiles and calibration (reused profiles and calibration retain their original measurement times) |
| **Reused evidence** | Stage instances copied from an earlier run and that run's ID, or `No reused evidence` when none were copied |
| **Fabric edges** | Measured bandwidth on each directed inter-host edge compared against the handoff budget for its source engines (single-host fleets produce no measured edges) |
| **Engine attestation** | Each engine's attested binding digest (a new digest indicates the router recorded a different engine binding) |
| **Supervisor restarts** | Router and sidecar restarts under Docker's restart policy, plus engine container restarts reported by Kubernetes |

See [Deployment stages](../troubleshooting/deploy.md) if a stage did not pass.

## Read the Router event loop row

**Router event loop** plots the busy fraction of the router's event loop and its monitoring deadline lag.

## Read the GPUs row

This row is collapsed by default and stays empty until Prometheus scrapes a DCGM exporter. See [Scrape the engine GPUs](../integrations/monitoring.md#scrape-the-engine-gpus).

| Panel | Shows |
| --- | --- |
| **GPU busy** | Mean utilization across each engine's GPUs |
| **GPU memory** | Memory in use on each engine's GPUs |
| **GPU power** | Total power draw across each engine's GPUs |

## Read the Router pair row

This row is collapsed by default. See [Router lease and failover](../concepts/router-failover.md) for lease epochs and failover timelines.

| Panel | Shows |
| --- | --- |
| **Router roles** | Timeline of each router as `Active`, `Standby`, `Fenced`, or `Down`, with its lease epoch below |
| **Lease witness** | Whether the SSH witness counts each router's lease as unexpired, or `Down` during scrape failures. Lower lanes show lease epoch, refused claims in the last minute, and seconds until a stateless witness can grant a lease, or `No witness is scraped for this fleet` when Prometheus scrapes no witness. |
