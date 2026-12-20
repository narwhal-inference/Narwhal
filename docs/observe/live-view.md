---
description: Interpret every section of the live terminal view drawn by narwhal fleet watch and narwhal dev watch.
type: guide
---

# Reading the live view

The live view displays engine roles, load, lifecycle states, recent latency measurements and role changes. `narwhal dev watch` draws it for a local fleet and `narwhal fleet watch` for a fleet on SSH hosts, both from the `/narwhal/state` and `/metrics` routes of the router.

For the options, see [`narwhal dev`](../reference/cli/dev.md) and [`narwhal fleet`](../reference/cli/fleet.md). For the fields behind the view, see [State route](../reference/http-api/state.md) and [Traffic metrics](../reference/telemetry/traffic-metrics.md).

## Prerequisites

- A running fleet. `narwhal dev watch` requires a launched local fleet, as in [Running a local fleet](../deploy/local.md).
- For `narwhal fleet watch`, SSH access to the router hosts (or a directly reachable router URL) and the control token from the fleet's secrets file or `NARWHAL_ROUTER_TOKEN`. `narwhal dev watch` reads the local fleet's token automatically.

## Open the view

### Watch a local fleet

```bash
narwhal dev watch
```

The command reads the fleet in `runs/dev`. Pass `--run` for another run directory.

### Watch a fleet on SSH hosts

```bash
narwhal fleet watch
```

It connects to the routers in the fleet file over SSH and follows the new lease holder after a takeover. To query a router reachable directly (such as through a tunnel), pass `--router` with its base URL, repeated for each router in a pair. Because `--router` skips reading `narwhal-fleet.yaml` by default, add `--fleet` to read the control token from the secrets file, or export `NARWHAL_ROUTER_TOKEN`.

`narwhal fleet watch` doesn't support `--target kubernetes`, because your workstation can't reach cluster routers directly. Watch Kubernetes fleets in Grafana instead (see [Reading the dashboard](dashboard.md)).

### Configure the refresh interval

Both commands redraw every second until you press Ctrl+C. `--interval` sets the seconds between redraws. `--once` takes two readings one interval apart, prints one frame and exits. `narwhal dev watch --once` prints the frame as JSON, and `narwhal fleet watch --once` prints it as text.

When standard output is not a terminal, the commands print plain-text snapshots without the history or trend columns.

## Observe an engine role change

A role change shows in three places of the view. To see one on a local fleet, run `narwhal dev demo`, which draws the same view and changes its load halfway through.

1. Find an engine in the engine table and note its `role`.
2. Watch that row. When the controller moves the engine, `role` highlights the new role.
3. In subsequent frames, watch the `role, last <seconds> s` column. A vertical mark separates the old role color from the new one.
4. Check the `role switches` line: the counter increments and the latest entry names the engine and its new role.

The `controller` line displays the reason behind the change as `moved to` and the new split until the next controller decision.

The remaining sections serve as a lookup for each part of the view.

## Read the heading

The first line shows the served model, responding router URL, and run directory or fleet file. The second line shows the prefill and decode engine counts (`narwhal dev watch` adds each engine's slots). After the second reading, it ends with `figures cover the last <seconds> s`: latency and throughput come from deltas between the newest and oldest samples in the displayed window, up to 30 seconds.

## Read the engine table

One row per engine:

| Column | Shows |
| --- | --- |
| `engine` | Engine ID. |
| `role` | `prefill` or `decode`, highlighted during the frame it changed. |
| `requests` | Router's requests on the engine, as a bar and count. |
| `state` | `live`, `draining`, `ejected`, or `quarantined`. |
| `role, last <seconds> s` | Engine's role in earlier frames (newest on the right), colored by role. A vertical mark shows where the role changed. |

For `ejected` and `quarantined`, see [Engine health](../concepts/engine-health.md). For `draining`, see [Draining and readmitting engines](../operate/drain.md).

## Read the latency and throughput figures

The second table shows median and p95 TTFT and TPOT, plus served requests and output tokens per second. Each figure comes from deltas in router histograms and counters over the heading window. The `trend` column plots earlier frames scaled between the lowest and highest displayed values.

The view displays `-` when no request completed during the measurement window.

## Read the totals

The line below the figures shows three counts since the router started:

- **`served`**: Completed requests.
- **`failed`**: Failed requests.
- **`refused, rejected or expired`**: Requests that the router refused at admission, rejected or let expire. For each outcome, see [Admission and retries](../concepts/admission.md).

## Read the role switches

The `role switches` line shows the total switches reported by the router and the five most recent, newest first. Each entry lists the engine, its new role, and the elapsed time since the view observed it.

The `controller` line shows the role controller's last decision. `moved to 3P:1D` means it applied a split of three prefill and one decode engines. Other lines start with the outcome, followed by the current split and (when different) the evaluated split, plus the decision reason if reported. For decisions, see [Role control](../concepts/role-control.md).

During `narwhal dev demo`, a `load` line shows the demo's phase.

## Recognize a lost or restarted router

When a read fails, the view prints `router unreachable:` with the error and retries on the next interval. If the router changes or its counters reset, the view clears its window, role history, and trends and starts fresh from the new readings.
