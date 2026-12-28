---
description: Inspect router readiness, lease state, engine membership, and deployment stages for a running fleet.
type: guide
---

# Checking fleet state

Use these commands and HTTP endpoints to read live router state, engine placement, and deployment records without changing the fleet:

| Question | Command or route |
| --- | --- |
| Which router holds the lease, and which engines are in placement? | [`narwhal fleet status`](#check-the-routers-and-the-engines) |
| Which deployment stages passed, and do recorded processes still match? | [`narwhal deploy status`](#check-the-deployment) |
| What health and readiness reason does one router report? | [`GET /health` and `GET /ready`](#read-the-state-of-a-router) |

For CLI options, see [`narwhal fleet`](../reference/cli/fleet.md) and [`narwhal deploy`](../reference/cli/deploy.md). For JSON schemas, see [Inspection routes](../reference/http-api/inspection.md).

## Prerequisites

- Run commands from the directory containing `narwhal-fleet.yaml`, or pass `--fleet FILE`.
- On Kubernetes, add `--target kubernetes` to every `narwhal` command.

## Check the routers and the engines

`narwhal fleet status` queries `/ready` on each router and reads lifecycle and membership state from the primary router (the lease holder).

1. Run `status`:

    ```bash
    narwhal fleet status
    ```

2. Read each section of the output:

    | Output line | Meaning |
    | --- | --- |
    | `Router <url>:` | Lease ownership plus `ready` or `not ready (<reason>)`. A healthy standby reports `not ready (shadowing)`. |
    | `Lease epoch <n>; membership generation <n>` | Current lease epoch and membership generation on the primary router. |
    | `Wave <id>:` | Present only during a whole-wave restart. Shows `ready to stop` or `not ready to stop` and wave members. |
    | `<engine>: <role>, <state>, in placement` | One line per member engine. Adds `out of placement` and `ejected`, `draining`, `quarantined`, or `leaving` when active. |
    | `Differs from the fleet file:` | Lists any engine whose membership or state differs from the loaded fleet file. |

When every configured engine is active and in placement, `status` prints `Every engine matches the fleet file.` as the final line:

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

`status` compares live membership against the fleet file only when a `narwhal deploy run` directory is available. By default, `status` locates the run directory for the active fleet file. Pass `--run RUN` to select another directory.

| Reported difference | Meaning |
| --- | --- |
| `not a member` | The fleet file lists the engine, and live membership omits it. |
| `not in fleet file` | Live membership includes the engine, and the fleet file omits it. |
| `draining`, `drained`, `deadline exceeded`, `validating`, `blocked` | Lifecycle state of an out-of-service engine. See [Draining and readmitting engines](drain.md). |
| `ejected` | The primary router removed the engine from placement after a failed check. |
| `quarantined` | The primary router keeps the engine out of placement after a failed request. |

For ejection and quarantine rules, see [Engine health](../concepts/engine-health.md). To reconcile differences back to the fleet file, see [Adding and removing engines](membership.md#return-the-fleet-to-its-fleet-file).

### Exit codes

| Exit status | Meaning |
| :---: | --- |
| `0` | Every engine matches the fleet file, the primary router is ready, and any standby router shadows it. |
| `3` | An engine differs from the fleet file, the primary router is not ready, or no standby router can take over. |
| `4` | No router holds the lease, no router responded, or the SSH forward failed. |

### Reach a router directly

On SSH hosts, `narwhal fleet` opens an SSH forward to each router host automatically. To query a manually launched router or an existing local tunnel instead:

1. Set `NARWHAL_ROUTER_TOKEN` in your environment when running without a fleet file.
2. Pass `--router` once per router (repeat `--router` for a primary and standby pair):

    ```bash
    narwhal fleet status --router http://127.0.0.1:18000
    ```

### Watch the fleet

`narwhal fleet watch` renders a live terminal view of engine roles, in-flight requests, latency percentiles, and role switches. It supports SSH hosts and `--target local` fleets. See [Reading the live view](../observe/live-view.md).

`narwhal fleet watch` rejects `--target kubernetes`. Monitor Kubernetes fleets in Grafana instead (see [Reading the dashboard](../observe/dashboard.md)), or run `narwhal fleet explain --target kubernetes` for a controller snapshot.

## Check the deployment

`narwhal deploy status` reads recorded deployment stages and checks live host processes and container images.

1. Run `deploy status`:

    ```bash
    narwhal deploy status
    ```

### SSH output and live check states

On SSH hosts, `deploy status` prints one line per stage with its status, attempt number, and evidence path. Failed stages include the error and a troubleshooting link. Live host checks follow below the stage lines:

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
| `restarted and checked` | The process restarted and passed its check. `deploy status` updates the run record. |
| `restarted, not checked` | The process restarted while another `narwhal deploy` command held the run lock. Rerun `deploy status` after it finishes. |
| `changed` | The host state differs from the recorded fact. |
| `gone` | The recorded process or resource does not exist on the host. |
| `unreadable` | `deploy status` could not read the fact from the host. |
| `not observed` | Another command holds the run directory lock. Rerun `deploy status` after it finishes. |
| `not recorded` | An earlier Narwhal version created the run record. Run `narwhal deploy run` to refresh it. |

`deploy status` also lists the fleet's SLO targets and any unrecorded Narwhal containers on the hosts. The next `narwhal deploy run` or `narwhal deploy down` removes unrecorded containers.

On SSH hosts, `deploy status` exits with status `1` if any stage failed or timed out. It exits with status `3` if any live check reports a value other than `holds`, `restarted and checked`, or `not recorded`. Run `narwhal deploy run` to restart missing or changed processes. See [Rerunning a deployment](../deploy/rerun.md).

### Kubernetes output

On Kubernetes, `deploy status` prints NarwhalFleet conditions, the active stage, engine counts, and serving state. When a fleet stalls, it prints `Stalled:` with the condition reason and message. It also exports the cluster's run record and completed stage attempts into your local run directory. See [NarwhalFleet status](../reference/configuration/status.md).

## Read the state of a router

Each router serves `GET /health` and `GET /ready` without authentication.

On SSH hosts, call the routes from the router host, or open a local forward with `narwhal deploy tunnel --service router` (see [Collecting diagnostics](diagnostics.md#forward-a-router-port)).

On Kubernetes, query the pod IP from inside the router container. Replace `<namespace>` with your fleet namespace (wrap IPv6 addresses in brackets):

```bash
kubectl exec --namespace <namespace> router-0 -c router -- python3 -c \
  'import os, httpx; r = httpx.get("http://" + os.environ["NARWHAL_POD_IP"] + ":8000/ready"); print(r.status_code, r.text)'
```

### `/health`

`/health` sets `status` from the first matching row below. It returns HTTP 503 when lease renewal fails or a sidecar rejects the lease, and HTTP 200 in all other states:

| `status` | Meaning |
| --- | --- |
| `ok` | The router controls the fleet, finished identity checks, and has at least one live engine. |
| `fenced` | The router lost its lease, or a failure blocks takeover. |
| `maintenance` | A whole-wave drain, recovery, or restart blocks request placement. |
| `standby` | The router runs as standby. |
| `degraded` | The router controls the fleet and cannot serve requests. |

### `/ready`

Load balancers route client traffic to a router while `/ready` returns HTTP 200. When a router cannot serve, `/ready` returns HTTP 503 with `status: not_ready` and sets `reason` from the first matching row:

| `reason` | Meaning |
| --- | --- |
| `lease renewal failed`, `a sidecar refused lease epoch ...`, `lease held by another router`, `no fresh handoff`, `lease unavailable: ...`, or another takeover error | The router lost its lease, cannot hold it, or cannot finish takeover. See [Recovering a router](routers.md) and [`/ready` returns HTTP 503](../troubleshooting/routers.md#ready-returns-http-503). |
| `shutting down` | The router is shutting down. |
| `whole-wave drain <id>`, `whole-wave recovery <id>`, `whole-wave restart required: ...` | A whole-wave drain, recovery, or restart blocks placement. See [Restarting engines](restart-engines.md#restart-the-entire-fleet-under-whole_wave). |
| Monitoring failure reason | A router monitoring check failed. |
| `taking over` | The router is acquiring the lease and loading saved state. |
| `shadowing` | The router runs as standby and shadows the primary router. |
| `lease expired` | The router's lease expired. |
| `engine identity validation pending` | The router is checking engine process identities. |
| `no available engines` | No healthy engines are available for placement. |

`control_ready` is `true` whenever the router holds the lease and its monitoring loop is healthy, even with zero available engines. `epoch` and `holder` report the router's current lease view.

While `/ready` returns HTTP 503, completion routes also return HTTP 503. See [Completion routes](../reference/http-api/completions.md).

## Call a control route on Kubernetes

Control routes require the bearer token mounted at `/narwhal-credentials/NARWHAL_ROUTER_TOKEN` inside each router pod.

1. Identify the primary router pod (`router-0` or `router-1`) with `narwhal fleet status --target kubernetes`.
2. Replace `<namespace>` and `<router pod>`, then run:

    ```bash
    kubectl exec --namespace <namespace> <router pod> -c router -- python3 -c '
    import os, sys, httpx
    token = open("/narwhal-credentials/NARWHAL_ROUTER_TOKEN").read().strip()
    response = httpx.request(
        sys.argv[1],
        "http://" + os.environ["NARWHAL_POD_IP"] + ":8000" + sys.argv[2],
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        content=sys.argv[3] if len(sys.argv) > 3 else None,
        timeout=600,
    )
    print(response.status_code, response.text)
    ' GET /narwhal/lifecycle
    ```

3. To call another control route, replace `GET` and `/narwhal/lifecycle`. Append a JSON string as a third argument when sending a request body.
