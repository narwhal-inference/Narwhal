---
description: Inspect router readiness, lease state, engine membership, and deployment stages for a running fleet.
type: guide
---

# Checking fleet state

Inspect live router state, engine placement, and deployment records without changing the fleet:

| Question | Command or route |
| --- | --- |
| Which router holds the lease, and which engines are in placement? | [`narwhal fleet status`](#check-the-routers-and-the-engines) |
| Which deployment stages passed, and do recorded processes still match? | [`narwhal deploy status`](#check-the-deployment) |
| What health and readiness reason does one router report? | [`GET /health` and `GET /ready`](#read-the-state-of-a-router) |

For CLI flags, see [`narwhal fleet`](../reference/cli/fleet.md) and [`narwhal deploy`](../reference/cli/deploy.md). For JSON schemas, see [Inspection routes](../reference/http-api/inspection.md).

## Prerequisites

- Run commands from your fleet directory (or pass `--fleet FILE`), and add `--target kubernetes` on Kubernetes (see [Commands and routes](index.md#commands-and-routes)).

## Check the routers and the engines

`narwhal fleet status` queries `/ready` on each router and reads engine lifecycle and membership state from the primary.

1. Run `status`:

    ```bash
    narwhal fleet status
    ```

2. Read each line of the output:

    | Output line | Meaning |
    | --- | --- |
    | `Router <url>:` | Lease ownership plus `ready` or `not ready (<reason>)`. A healthy standby reports `not ready (shadowing)`. |
    | `Lease epoch <n>; membership generation <n>` | Current lease epoch and membership generation on the primary. |
    | `Wave <id>:` | Printed only during a whole-wave restart. Reports `ready to stop` or `not ready to stop` and wave members. |
    | `<engine>: <role>, <state>, in placement` | One line per member engine. Appends `out of placement` plus `ejected`, `draining`, `quarantined`, or `leaving` when applicable. |
    | `Differs from the fleet file:` | Lists any engine whose membership or state differs from the loaded fleet file. |

When every configured engine is `active` and in placement, `status` finishes with `Every engine matches the fleet file.`:

```text
Router http://192.0.2.10:8000: holds the lease, ready
Router http://192.0.2.11:8000: not ready (shadowing)
Lease epoch 11; membership generation 0
  n1: prefill, active, in placement
  n2: decode, active, in placement
  n3: decode, active, in placement
  n4: decode, active, in placement
  n5: decode, active, in placement
  n6: decode, active, in placement
  n7: decode, active, in placement
  n8: decode, active, in placement
Every engine matches the fleet file.
```

### Fleet file comparison and differences

`status` compares live membership against the fleet file whenever a `narwhal deploy run` directory is available. Pass `--run RUN` to select a non-default run directory.

| Reported difference | Meaning |
| --- | --- |
| `not a member` | The fleet file lists the engine, while live membership omits it. |
| `not in fleet file` | Live membership includes the engine, while the fleet file omits it. |
| `draining`, `drained`, `deadline exceeded`, `validating`, `blocked` | Lifecycle state of an out-of-service engine (see [Draining and readmitting engines](drain.md)). |
| `ejected` | The primary removed the engine from placement after a failed health or identity check. |
| `quarantined` | The primary holds the engine out of placement after a failed request. |

For ejection and quarantine rules, see [Engine health](../concepts/engine-health.md). To reconcile differences back to the fleet file, see [Adding and removing engines](membership.md#return-the-fleet-to-its-fleet-file).

### Exit codes

| Exit status | Meaning |
| :---: | --- |
| `0` | Every engine matches the fleet file, the primary is ready, and any standby shadows it. |
| `3` | An engine differs from the fleet file, the primary is not ready, or no standby can take over. |
| `4` | No router holds the lease, no router responded, or the SSH forward failed. |

### Reach a router directly

To query a manually started router or an existing local tunnel without opening SSH forwards:

1. Set `NARWHAL_ROUTER_TOKEN` in your environment when running without a fleet file.
2. Pass `--router` once per router (repeat `--router` for a primary and standby pair):

    ```bash
    narwhal fleet status --router http://127.0.0.1:18000
    ```

### Watch the fleet

Run `narwhal fleet watch` (add `--target kubernetes` or `--target local` when needed) for a live terminal view of roles, request counts, and latency. See [Reading the live view](../observe/live-view.md), or use Grafana for historical metrics (see [Reading the dashboard](../observe/dashboard.md)).

## Check the deployment

`narwhal deploy status` reads recorded deployment stages and checks live host processes and container images:

```bash
narwhal deploy status
```

### SSH output and live check states

On SSH hosts, `deploy status` prints one line per stage with its status, attempt number, and evidence path. Failed stages include the error and a troubleshooting link, followed by live host checks:

```text
profile: passed, reused from run 89a2ae60ed67489f927d8b5024b8c431 (<earlier run directory>), attempt 6, <run directory>/stages/profile/attempt-6
calibrate: passed, attempt 3, <run directory>/stages/calibrate/attempt-3
router-start[node-1]: passed, attempt 7, <run directory>/stages/router-start/node-1/attempt-7
monitoring: passed, attempt 3, <run directory>/stages/monitoring/attempt-3
launch[engine-1]: holds
engine_identity[engine-1]: holds
router_identity[node-1]: holds
load_balancer_identity: holds
monitoring_identity: holds
```

| Live check state | Meaning |
| --- | --- |
| `holds` | The recorded process or host fact still matches. |
| `restarted and checked` | The process restarted and passed its check, and `deploy status` updated the run record. |
| `restarted, not checked` | The process restarted while another `narwhal deploy` command held the run lock. Rerun `deploy status` after that command finishes. |
| `changed` | Host state differs from the recorded fact. |
| `gone` | The recorded process or resource is missing on the host. |
| `unreadable` | `deploy status` could not read the fact from the host. |
| `not observed` | Another command holds the run directory lock. Rerun `deploy status` after it finishes. |
| `not recorded` | An earlier Narwhal release created the run record. Run `narwhal deploy run` to refresh it. |

`deploy status` also prints the fleet's SLO targets and any unrecorded Narwhal containers on the hosts. The next `narwhal deploy run` or `narwhal deploy down` removes unrecorded containers.

On SSH hosts, `deploy status` exits with status `1` when any stage failed or timed out. It exits with status `3` when any live check reports a state other than `holds`, `restarted and checked`, or `not recorded`. Run `narwhal deploy run` to restart missing or changed processes (see [Rerunning a deployment](../deploy/rerun.md)).

### Kubernetes output

On Kubernetes, `deploy status` prints NarwhalFleet conditions, the active stage, engine counts, and serving state. When a fleet stalls, `deploy status` prints `Stalled:` with the condition reason and message. The command also exports the cluster's run record and completed stage attempts into your local run directory. See [NarwhalFleet status](../reference/configuration/status.md).

## Read the state of a router

Each router serves `GET /health` and `GET /ready` without authentication:

- On SSH hosts, query the routes from the router host, or forward the port locally with `narwhal deploy tunnel --service router` (see [Collecting diagnostics](diagnostics.md#forward-a-router-port)).
- On Kubernetes, run `narwhal fleet status --target kubernetes` to read `/ready` on each router pod, or forward the router port locally with `narwhal deploy tunnel --target kubernetes --service router`.

### `/health`

The router sets `status` on `/health` from the first matching row below. It returns HTTP 503 when lease renewal fails or a sidecar rejects the lease, and HTTP 200 otherwise:

| `status` | Meaning |
| --- | --- |
| `ok` | The router controls the fleet, finished identity checks, and has at least one live engine. |
| `fenced` | The router lost its lease, or a failure blocks takeover. |
| `maintenance` | A whole-wave drain, recovery, or restart blocks request placement. |
| `standby` | The router runs as standby. |
| `degraded` | The router controls the fleet and cannot serve requests. |

### `/ready`

Load balancers route client traffic to a router while `/ready` returns HTTP 200. When a router cannot serve, it returns HTTP 503 on `/ready` with `status: not_ready` and sets `reason` from the first matching row:

| `reason` | Meaning |
| --- | --- |
| `lease renewal failed`, `a sidecar refused lease epoch ...`, `lease held by another router`, `no fresh handoff`, `lease unavailable: ...`, or another takeover error | The router lost its lease, cannot hold it, or cannot finish takeover. See [Recovering a router](routers.md) and [`/ready` returns HTTP 503](../troubleshooting/routers.md#ready-returns-http-503). |
| `shutting down` | The router is shutting down. |
| `whole-wave drain <id>`, `whole-wave recovery <id>`, `whole-wave restart required: ...` | A whole-wave drain, recovery, or restart blocks placement (see [Restarting engines](restart-engines.md#restart-the-entire-fleet-under-whole_wave)). |
| Monitoring failure reason | A router monitoring check failed. |
| `taking over` | The router is acquiring the lease and loading saved state. |
| `shadowing` | The router runs as standby and shadows the primary. |
| `lease expired` | The router's lease expired. |
| `engine identity validation pending` | The router is checking engine process identities. |
| `no available engines` | Zero healthy engines are available for placement. |

`control_ready` is `true` whenever the router controls the fleet (holds the lease, or runs without a lease store) and its monitoring loop is healthy, even with zero available engines. `epoch` and `holder` report the router's current lease view.

While `/ready` returns HTTP 503, completion routes also return HTTP 503 (see [Completion routes](../reference/http-api/completions.md)).

### Priority queues and outcomes

On fleets using `P0`, `P1`, and `P2` [priority admission](../concepts/admission.md#priority-classes), `GET /narwhal/state` exposes top-level `preempted`, per-class queue depth in `admission.queued_by_priority`, and per-class terminal counts in `admission.priority_outcomes`. Scrape `/metrics` for `narwhal_priority_queued`, `narwhal_priority_requests_total`, `narwhal_priority_admission_wait_seconds`, and `narwhal_preempted_total`.
