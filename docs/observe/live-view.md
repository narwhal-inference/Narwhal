---
description: Interpret every section and keyboard shortcut of the live terminal view in the Narwhal app, narwhal fleet watch, and narwhal dev watch.
type: guide
---

# Reading the live view

Run `narwhal`, `narwhal dev watch`, `narwhal fleet watch`, or `narwhal fleet console` to inspect engine roles, queues, states, rolling latency, and role switches. The live view polls `/narwhal/state` and `/metrics` on the primary router.

For CLI flags, see [`narwhal dev`](../reference/cli/dev.md) and [`narwhal fleet`](../reference/cli/fleet.md). For underlying HTTP fields and counters, see [State route](../reference/http-api/state.md) and [Traffic metrics](../reference/telemetry/traffic-metrics.md).

## Prerequisites

- A running fleet (for a local setup, see [Running a local fleet](../deploy/local.md)).
- Node.js 22 or later (`narwhal-inference[app]` or system `node`) for the interactive app view. `--once`, `--format json`, and piped output run without Node.js.
- On SSH hosts, SSH access to the router hosts (or `--router URL`) and the router control token.
- On Kubernetes, write access to the `NarwhalFleet` resource.
- On a local fleet, read access to the run directory (`runs/dev` by default) so `watch` can load the control token.

## Open the view

### Watch all saved and local fleets

```bash
narwhal
```

`Home` lists every discovered local fleet and saved fleet with its reachability state and role split. Each row also shows active requests, request rate, 95th-percentile TTFT, and a token-throughput sparkline. Press `Enter` on any row to open that fleet's `Fleet` view.

### Watch a local fleet

```bash
narwhal dev watch
```

Both `narwhal dev watch` and `narwhal fleet watch --target local` read `runs/dev` by default. Pass `--run DIR` to select another run directory.

### Watch a fleet on SSH hosts

```bash
narwhal fleet watch
```

`narwhal fleet watch` opens an SSH forward to each router in `narwhal-fleet.yaml` and follows the new primary after a takeover. To query a reachable URL directly (such as a local tunnel), pass `--router URL` once per router. With `--router`, `watch` skips `narwhal-fleet.yaml` by default. Pass `--fleet FILE` to load the secrets file, or set `NARWHAL_ROUTER_TOKEN`.

### Watch a fleet on Kubernetes

```bash
narwhal fleet watch --target kubernetes
```

Pass `--fleet FILE`, `--namespace NAME`, or `--run DIR` to select the fleet. While `watch` runs, the fleet controller keeps one `router-check` Job polling the primary and writing compact samples to `status.watch`. Your workstation needs only the fleet editor Role, without port forwards or Secret read access. For longer history, see [Reading the dashboard](dashboard.md).

### Print a single snapshot or JSON frame

Pass `--once` to take two readings one `--interval` apart (`1.0` second by default), print one frame, and exit. Add `--format json` to print that frame as a `narwhal.command-result` JSON document. When standard output is not a terminal, `watch` prints plain-text snapshots without requiring Node.js.

### Use interactive keyboard controls

Press `?` anywhere in the app to open the built-in keyboard reference. Every single-key and control shortcut across the app and live view is listed below:

#### Global and navigation keys

| Key | Scope | Action |
| --- | --- | --- |
| `/` or `Ctrl+K` | Everywhere outside text input | Open `Find` to search and jump to any fleet, engine, screen, or command. |
| `?` | Everywhere outside text input | Open or close the in-app keyboard reference. |
| `,` | `Home` and `Start` | Open persistent `Settings` (theme, density, rolling time window, and default fleet). |
| `q` | Everywhere outside text input | Exit the app and restore terminal settings. |
| `Esc` | Sub-screens and active streams | Return to the previous screen, close a detail view, or cancel an active chat stream. |
| `Up` / `Down` or `k` / `j` | Tables, menus, and views | Move the cursor or scroll one line up or down. |
| `PgUp` / `PgDn` | Tables and views | Scroll one page up or down. |
| `Home` / `End` | Tables and views | Jump to the first or last row. |
| `Enter` | Tables, menus, and forms | Open the selected fleet, engine detail, request detail, or form control. |
| `1` through `8` | `Home` and `Fleet` | Open `Watch` (`1`), `Explain` (`2`), `Logs` (`3`), `Journal` (`4`), `Ask` (`5`), `Charts` (`6`), `Events` (`7`), or `Tools` (`8`). |
| `Tab` / `Shift+Tab` | `Home`, `Fleet`, and forms | Cycle live views (`Watch`, `Explain`, `Logs`, `Journal`, `Charts`, `Events`) or move across form controls. |
| `[` / `]` | Views and forms | Step to the previous or next fleet, engine, filter tab, or subcommand tab. |
| `v` | Views and forms | Toggle between `compact` and `comfortable` layout density. |

#### Live-view inspection and fleet shortcuts

| Key | Scope | Action |
| --- | --- | --- |
| `n` | `Home` and `Fleet` | Jump to the next fleet needing attention or the next non-live engine. |
| `s` | `Fleet` (`Watch`) | Cycle engine table sort order across `engine`, `state`, `requests`, and `role`. |
| `i` or `Enter` | `Fleet` (`Watch`) | Open live placement, queue, and prefix-cache details for the selected engine or router. |
| `l` | `Fleet` (`Watch`) | Open redacted logs filtered to the selected engine or router. |
| `a` | `Home` | Open `Add a fleet` to save a local, `HOST:DIR`, SSH, or Kubernetes fleet name. |
| `t` | `Home` and `Start` | Open `Tools` (config validation, monitoring, service tunnels, host shells, bundles, completion). |
| `J` | `Home` and `Fleet` | Open the `Requests` journal browser with `recent`, `slow`, `failed`, and `retried` filters. |
| `f` | `Requests` | Cycle across configured fleets in the `Requests` journal browser. |
| `Space` | Forms | Cycle valid choices or toggle boolean fields on the highlighted form control. |
| `Ctrl+O` | `Ask` chat | Expand or collapse reasoning traces on completed chat turns. |
| `Ctrl+L` | `Ask` chat | Clear the chat transcript on the `Ask` screen. |
| `Ctrl+U` | `Ask` and text inputs | Clear the active prompt composer or text input field. |

#### Fleet control actions on `Fleet` (`Watch`)

Every mutating action previews its blast radius and defaults to `Cancel` when confirmation is required:

| Key | Action | Equivalent CLI command |
| --- | --- | --- |
| `d` | Drain active requests from the selected live engine. | `narwhal fleet drain <engine>` |
| `e` | Readmit a drained or ejected engine into placement. | `narwhal fleet readmit <engine>` |
| `c` | Cordon the selected engine into host-RAM warm standby. | `narwhal fleet cordon <engine>` |
| `o` | Restore the selected cordoned engine to active placement. | `narwhal fleet restore <engine>` |
| `r` | Drain and restart the selected engine or router. | `narwhal fleet restart <engine>` (or `--role`) |
| `x` | Drain and remove the selected engine from router membership. | `narwhal fleet remove <engine>` |
| `g` or `+` | Join a removed engine or entry file into router membership. | `narwhal fleet join <engine>` |
| `W` | Drain every engine together as one whole-fleet wave. | `narwhal fleet drain --wave` |
| `R` | Readmit and rejoin configured engines from the fleet file. | `narwhal fleet reset` |
| `O` | Restore all cordoned warm-standby engines at once. | `narwhal fleet restore --all` |
| `A` | Run one autoscaling demand check on an SSH fleet. | `narwhal fleet autoscale --once` |

## Observe an engine role change

A role change updates the engine row, the role history strip, and the rolling event timeline. To trigger a role switch on a local fleet, open `Ask` (`5`) and run `Demo load` (or run `narwhal dev demo`):

1. Select an engine row in the `Fleet` table and check its `role`.
2. Watch the `role, last <window>` column as traffic shifts from long replies to long prompts. Each character cell records the engine's role and state across the rolling window.
3. Press `6` to open `Charts`. Upward triangle markers (`▲` or `^` in ASCII mode) mark each role-switch frame along the TTFT, TPOT, and throughput axes.
4. Press `7` to open `Events` for the chronological list of role switches, drains, ejections, and router takeovers with elapsed ages.

## Read the heading and tabs

The top bar shows the fleet name, served model, active `prefill` and `decode` counts, primary lease epoch, and rolling window. Configure the rolling window (`10s`, `30s`, or `5m`) in `Settings` with `,`. Below the heading, tabs `1` through `8` switch between `Watch`, `Explain`, `Logs`, `Journal`, `Ask`, `Charts`, `Events`, and `Tools`.

## Read the engine and router table

`Watch` (`1`) draws one row per member engine followed by the fleet routers:

| Column | Meaning |
| --- | --- |
| `engine` | Engine or router ID, annotated with the active sort mode when `s` changes sort order. |
| `role` | `prefill`, `decode`, `standby`, or router lease role (`primary` or `standby`). |
| `requests` | In-flight router requests on the engine, drawn as a load gauge and count. |
| `state` | `live`, `draining`, `cordoned`, `removed`, `ejected`, `quarantined`, or router `ready`. |
| `role, <window>` | Rolling role and health history (newest on the right), or router lease epoch. |

Press `i` or `Enter` on an engine row to inspect its `P/D` leg counts, prefix-cache entries, and load details. For `ejected` and `quarantined`, see [Engine health](../concepts/engine-health.md). For `draining`, see [Draining and readmitting engines](../operate/drain.md).

## Read the latency figures, charts, and totals

Below the target table, `Watch` displays median and 95th-percentile TTFT and TPOT across the rolling window. `Watch` also reports served requests per second and output tokens per second. Values breaching the fleet SLO appear highlighted (with `!` in `NO_COLOR` mode). Press `6` to open `Charts`, which plots p50 and p95 series against the configured TTFT and TPOT SLO lines.

The totals row reports cumulative router counters since startup:

- `served` and `failed`: completed and failed requests.
- `refused, rejected or expired`: requests stopped at admission or queue expiry. See [Admission and retries](../concepts/admission.md).
- `SLO`: share of served requests meeting TTFT and TPOT targets over the active window.
- `switches`: total role switches executed by the controller. Press `2` (`Explain`) to inspect controller split scores, demand evidence, and active guards. See [Role control](../concepts/role-control.md).

## Recognize a lost or restarted router

When a poll fails, the heading marks the fleet unreachable with the silent duration in seconds and the connection error while retrying automatically. After a standby router takeover or counter reset, the tracker resets its rolling window and records a `takeover` entry in `Events` (`7`).
