---
description: Interpret every section of the live terminal view drawn by narwhal fleet watch and narwhal dev watch.
type: guide
---

# Reading the live view

The live view shows engine roles, request load, lifecycle states, recent latency percentiles, and role switches. `narwhal dev watch` draws the view for a local fleet. `narwhal fleet watch` draws it on SSH hosts, Kubernetes (`--target kubernetes`), or `--target local`. Both commands poll `/narwhal/state` and `/metrics` on the primary router.

For all CLI options, see [`narwhal dev`](../reference/cli/dev.md) and [`narwhal fleet`](../reference/cli/fleet.md). For the underlying HTTP fields and counters, see [State route](../reference/http-api/state.md) and [Traffic metrics](../reference/telemetry/traffic-metrics.md).

## Prerequisites

- Start a fleet first. For a local fleet, see [Running a local fleet](../deploy/local.md).
- On SSH hosts, `narwhal fleet watch` needs SSH access to the router hosts (or `--router URL`) and the router control token.
- On Kubernetes, `narwhal fleet watch` needs write access to the `NarwhalFleet` resource.
- On a local fleet, `narwhal dev watch` and `narwhal fleet watch --target local` read the token from the run directory automatically.

## Open the view

### Watch a local fleet

```bash
narwhal dev watch
```

By default, `narwhal dev watch` and `narwhal fleet watch --target local` read `runs/dev`. Pass `--run DIR` to select another run directory.

### Watch a fleet on SSH hosts

```bash
narwhal fleet watch
```

`narwhal fleet watch` opens an SSH forward to each router in `narwhal-fleet.yaml` and follows the new primary router after a takeover. To query a directly reachable router URL (such as a local tunnel), pass `--router URL` once per router. Because `--router` skips `narwhal-fleet.yaml` by default, add `--fleet FILE` to load the control token from the secrets file, or set `NARWHAL_ROUTER_TOKEN`.

### Watch a fleet on Kubernetes

```bash
narwhal fleet watch --target kubernetes
```

Pass `--fleet FILE`, `--namespace NAME`, or `--run DIR` to select the fleet. While the view stays open, the fleet controller runs one `router-check` Job that polls the primary router and writes compact samples to `status.watch`. Your workstation needs only the fleet editor Role, without port forwards or Secret read access. For longer history, see [Reading the dashboard](dashboard.md).

### Configure the refresh interval

Both commands redraw once per second until you press `q` or Ctrl+C. Pass `--interval SECONDS` to change the delay between redraws.

Pass `--once` to take two readings one interval apart, print one frame, and exit. Add `--format json` to print that frame as JSON. When standard output is not a terminal, both commands print plain-text snapshots without the history or trend columns.

### Use interactive keyboard controls

In an interactive terminal, press single keys to inspect extra detail without restarting the command:

| Key | Action |
| --- | --- |
| `w` | Cycle the rolling latency and throughput window across `10s`, `30s`, and `5m`. |
| `c` | Toggle the `Controller & Split Scoring` table showing split scores, demand evidence, and active guards. |
| `e` | Toggle per-engine `P/D` leg counts, prefix-cache entries (`cache`), and `load` columns. |
| `p` or `Space` | Pause or resume router polling. |
| `q` or `Ctrl+C` | Exit the live view. |

## Observe an engine role change

A role change appears in three parts of the view. To watch a live change on a local fleet, run `narwhal dev demo`, which shifts workload shape halfway through the run:

1. Locate an engine in the engine table and note its `role`.
2. Watch that row. When the role controller moves the engine, `role` highlights the new role for one frame.
3. Watch the `role, last <seconds> s` column on subsequent frames. A vertical mark separates the old role color from the new role color.
4. Check the `role switches` line. The total increments, and the newest entry names the engine and its new role.

The `controller` line reports the change as `moved to <split>` until the next evaluation.

## Read the heading

The first line shows the served model, the primary router URL, and the run directory or fleet file. The second line shows prefill and decode engine counts (`narwhal dev watch` also shows slots per engine). After the second reading, the line ends with `figures cover the last <seconds> s` for the active rolling window.

## Read the engine table

The engine table prints one row per member engine:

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

The second table shows median and 95th-percentile TTFT and TPOT, plus served requests and output tokens per second. Each figure comes from router histogram and counter deltas across the active rolling window. The `trend` column plots earlier frames scaled between the lowest and highest values in view.

When zero requests complete during the window, the table shows `-`.

## Read the totals

The line below the figures table shows cumulative router totals:

- `served`: completed requests since the router started.
- `failed`: failed requests since the router started.
- `refused, rejected or expired`: requests refused at admission, rejected, or expired. See [Admission and retries](../concepts/admission.md).
- `SLO`: share of served requests that met the SLO over the active window.
- `lease`: current lease epoch on the primary router.

## Read the role switches

The `role switches` line shows total role switches on the router and the five most recent switches, newest first. Each entry names the engine, its new role, and the elapsed time since the view observed the switch.

The `controller` line summarizes the role controller's latest decision (`moved to 3P:1D` when applied, or the hold outcome, split, and reason). Press `c` to expand the `Controller & Split Scoring` table. For decision rules, see [Role control](../concepts/role-control.md).

During `narwhal dev demo`, a `load` line shows the active demo phase.

## Recognize a lost or restarted router

When a poll fails, the view prints `router unreachable:` with the error and retries on the next interval. If a new router takes over or counters reset, the view clears its rolling window, role history, and trends.
