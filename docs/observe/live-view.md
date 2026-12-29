---
description: Interpret every section of the live terminal view drawn by narwhal fleet watch and narwhal dev watch.
type: guide
---

# Reading the live view

Run `narwhal dev watch` (local fleet) or `narwhal fleet watch` (SSH hosts, `--target kubernetes`, or `--target local`) to inspect engine roles, request load, lifecycle states, rolling latency percentiles, and role switches. Both commands poll `/narwhal/state` and `/metrics` on the primary.

For CLI flags, see [`narwhal dev`](../reference/cli/dev.md) and [`narwhal fleet`](../reference/cli/fleet.md). For underlying HTTP fields and counters, see [State route](../reference/http-api/state.md) and [Traffic metrics](../reference/telemetry/traffic-metrics.md).

## Prerequisites

- A running fleet (for a local setup, see [Running a local fleet](../deploy/local.md)).
- On SSH hosts, SSH access to the router hosts (or `--router URL`) and the router control token.
- On Kubernetes, write access to the `NarwhalFleet` resource.
- On a local fleet, read access to the run directory (`runs/dev` by default) so `watch` can load the control token.

## Open the view

### Watch a local fleet

```bash
narwhal dev watch
```

Both `narwhal dev watch` and `narwhal fleet watch --target local` read `runs/dev` by default. Pass `--run DIR` to select another run directory.

### Watch a fleet on SSH hosts

```bash
narwhal fleet watch
```

`narwhal fleet watch` opens an SSH forward to each router in `narwhal-fleet.yaml` and follows the new primary after a takeover. To query a reachable URL directly (such as a local tunnel), pass `--router URL` once per router. When you pass `--router`, `watch` skips `narwhal-fleet.yaml` unless you also pass `--fleet FILE` to load the secrets file or set `NARWHAL_ROUTER_TOKEN`.

### Watch a fleet on Kubernetes

```bash
narwhal fleet watch --target kubernetes
```

Pass `--fleet FILE`, `--namespace NAME`, or `--run DIR` to select the fleet. While `watch` runs, the fleet controller keeps one `router-check` Job polling the primary and writing compact samples to `status.watch`. Your workstation needs only the fleet editor Role, without port forwards or Secret read access. For longer history, see [Reading the dashboard](dashboard.md).

### Configure the refresh interval

Both commands redraw once per second until you press `q` or `Ctrl+C`. Pass `--interval SECONDS` to change the polling interval.

Pass `--once` to take two readings one interval apart, print one frame, and exit. Add `--format json` to print that frame as JSON. When standard output is not a terminal, `watch` prints plain-text snapshots without history or trend columns.

### Use interactive keyboard controls

Press single keys in an interactive terminal to change the view without restarting `watch`:

| Key | Action |
| --- | --- |
| `w` | Cycle the rolling latency and throughput window across `10s`, `30s`, and `5m`. |
| `c` | Toggle the `Controller & Split Scoring` table (split scores, demand evidence, and active guards). |
| `e` | Toggle per-engine `P/D` leg counts, prefix-cache entries (`cache`), and `load` columns. |
| `p` or `Space` | Pause or resume router polling. |
| `q` or `Ctrl+C` | Exit the live view. |

## Observe an engine role change

A role change updates three parts of the view. To trigger one on a local fleet, run `narwhal dev demo`, which shifts workload shape mid-run:

1. Find an engine row in the engine table and check its `role`.
2. Watch that row. When the role controller moves the engine, `watch` highlights the new `role` value for one frame.
3. Watch `role, last <seconds> s` on later frames. `watch` draws a vertical mark between the old and new role colors.
4. Check `role switches`. The total increases by one, and the newest entry names the engine and its new role.

The `controller` line shows `moved to <split>` until the next controller evaluation.

## Read the heading

Line 1 shows the served model, the primary URL, and the run directory or fleet file. Line 2 shows prefill and decode engine counts (`narwhal dev watch` also prints slots per engine). After the second reading, line 2 ends with `figures cover the last <seconds> s` for the active rolling window.

## Read the engine table

`watch` prints one row per member engine:

| Column | Meaning |
| --- | --- |
| `engine` | Engine ID. |
| `role` | `prefill` or `decode`, highlighted on the frame where the role changed. |
| `requests` | In-flight router requests on the engine, shown as a bar and count. |
| `state` | `live`, `draining`, `ejected`, or `quarantined`. |
| `P/D`, `cache`, `load` | Shown when you press `e`. Lists prefill/decode leg counts, prefix-cache entries, and engine load. |
| `role, last <seconds> s` | Recent role history (newest on the right), colored by role with a vertical mark at each switch. |

For `ejected` and `quarantined`, see [Engine health](../concepts/engine-health.md). For `draining`, see [Draining and readmitting engines](../operate/drain.md).

## Read the latency and throughput figures

`watch` prints median and 95th-percentile TTFT and TPOT, served requests per second, and output tokens per second in the figures table. `watch` computes each value from router histogram and counter deltas across the active rolling window. The `trend` column plots earlier frames scaled between the lowest and highest values in view.

When zero requests complete during the window, `watch` prints `-`.

## Read the totals

The summary line below the figures table shows cumulative router totals:

- `served`: completed requests since the router started.
- `failed`: failed requests since the router started.
- `refused, rejected or expired`: requests refused at admission, rejected, or expired. See [Admission and retries](../concepts/admission.md).
- `SLO`: share of served requests within the SLO over the active window.
- `lease`: current lease epoch on the primary.

## Read the role switches

`role switches` shows total switches on the router and the five most recent switches, newest first. Each entry lists the engine, its new role, and the elapsed time since `watch` observed the switch.

`controller` shows the role controller's latest decision (`moved to 3P:1D` when applied, or the hold outcome, split, and reason). Press `c` to expand `Controller & Split Scoring`. For decision rules, see [Role control](../concepts/role-control.md).

During `narwhal dev demo`, a `load` line shows the active demo phase.

## Recognize a lost or restarted router

When a poll fails, `watch` prints `router unreachable:` with the error and retries on the next interval. After a router takeover or counter reset, `watch` clears its rolling window, role history, and trends.
