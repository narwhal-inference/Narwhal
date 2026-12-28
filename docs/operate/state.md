---
description: Inspect router readiness, lease state, engine membership, and deployment stages for a running fleet.
type: guide
---

# Checking fleet state

Use these commands and HTTP endpoints to inspect deployment status, fleet membership, and router readiness:

| Question | View |
| --- | --- |
| Which router holds the lease, and which engines are in placement? | [`narwhal fleet status`](#check-the-routers-and-the-engines) |
| Where did deployment stop, and are its recorded processes running? | [`narwhal deploy status`](#check-the-deployment) |
| What does a specific router report about itself? | [`/health` and `/ready`](#read-the-state-of-a-router) on that router |

For command options, see [`narwhal fleet`](../reference/cli/fleet.md) and [`narwhal deploy`](../reference/cli/deploy.md). For response fields, see [Inspection routes](../reference/http-api/inspection.md).

## Prerequisites

- Run commands from the directory containing `narwhal-fleet.yaml`, or pass `--fleet FILE`.
- On Kubernetes, add `--target kubernetes` to each `narwhal` command.

## Check the routers and the engines

`narwhal fleet status` calls `/ready` on each router and reads fleet state, lifecycle records, and membership from the lease holder. This command never modifies fleet state.

```bash
narwhal fleet status
```

`status` prints these lines:

| Line | Content |
| --- | --- |
| `Router <url>:` | Lease ownership and `ready` or `not ready (<reason>)` |
| `Lease epoch <n>; membership generation <n>` | Lease epoch and current membership generation |
| `Wave <id>:` | Active whole-wave restart, `ready to stop` or `not ready to stop`, and its member engines |
| `<engine>: <role>, <state>, in placement` | One line per member engine, adding `out of placement` and `ejected`, `draining`, `quarantined`, or `leaving` when active |
| `Differs from the fleet file:` | One line per engine whose membership or state differs from the loaded fleet file |

When no engine differs, the final line prints `Every engine matches the fleet file.`

Example output from a router pair with eight engines (addresses replaced):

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

The standby reports `not ready (shadowing)` while following the lease holder.

`status` compares live membership against the fleet file only with a `narwhal deploy run` directory. By default it uses the fleet file's run directory, or pass `--run RUN` to select another.

An engine differs from the fleet file in one of these ways:

| Difference | Meaning |
| --- | --- |
| `not a member` | The fleet file lists the engine, but live membership omits it. |
| `not in fleet file` | Live membership includes the engine, but the fleet file omits it. |
| `draining`, `drained`, `deadline exceeded`, `validating`, `blocked` | Lifecycle state of an out-of-service engine. See [Draining and readmitting engines](drain.md). |
| `ejected` | The router removed the engine from placement after a failed health or identity check. |
| `quarantined` | The router keeps the engine out of placement after a failed request. |

For why a router ejects or quarantines an engine, see [Engine health](../concepts/engine-health.md).

The exit status of `status` reports the result:

| Exit status | Meaning |
| :---: | --- |
| 0 | Every engine matches the fleet file, the lease holder is ready, and any standby shadows it. |
| 3 | An engine differs from the fleet file, the lease holder is not ready, or no standby can take over. |
| 4 | No router controls the fleet, no router responded, or the SSH forward failed. |

To reconcile membership back to the fleet file, see [Adding and removing engines](membership.md#return-the-fleet-to-its-fleet-file).

### Reach a router directly

On SSH hosts, `narwhal fleet` reaches each router through an SSH forward to its host. For a manual fleet or an existing tunnel, pass each router URL with `--router`:

```bash
narwhal fleet status --router http://127.0.0.1:18000
```

Repeat `--router` for each router in a pair. Without a fleet file, every command reads the control token from `NARWHAL_ROUTER_TOKEN`.

### Watch the fleet

`narwhal fleet watch` redraws each engine's role and in-flight requests on SSH hosts and local fleets (`--target local`). See [Reading the live view](../observe/live-view.md). For Kubernetes fleets, see [Reading the dashboard](../observe/dashboard.md).

## Check the deployment

`narwhal deploy status` reports recorded deployment stages and checks live host resources, such as started processes and container images.

```bash
narwhal deploy status
```

On SSH hosts, `status` prints one line per stage with its state, attempt, and evidence directory. Failed stages include the failure message and a recovery link. Live checks follow on separate lines. Example excerpt from an eight-engine fleet reusing `profile` evidence through `--reuse-from`:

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
| `holds` | The recorded fact remains current. |
| `restarted and checked` | The process restarted and passed its check. `status` updates the run record. |
| `restarted, not checked` | The process restarted while another `narwhal deploy` command ran. Rerun `status` after it finishes. |
| `changed` | The recorded fact does not match the host. |
| `gone` | The recorded process or fact does not exist. |
| `unreadable` | `status` could not read the fact from the host. |
| `not observed` | Another command holds the run directory. Rerun `status` after it finishes. |
| `not recorded` | An older Narwhal release wrote the deployment record. Run `narwhal deploy run` to update it. |

`status` also prints the fleet's SLO targets and any host container absent from the run record. The next `narwhal deploy run` or `narwhal deploy down` removes unrecorded containers.

On SSH hosts, `status` exits with 1 when any stage failed or timed out. It exits with 3 when any live check reports a state other than `holds`, `restarted and checked`, or `not recorded`. Run `narwhal deploy run` to restart missing or updated processes. See [Rerunning a deployment](../deploy/rerun.md).

On Kubernetes, `status` opens with a summary line of NarwhalFleet conditions, current stage, engine count, and serving state. Stalled fleets add a `Stalled:` line with the reason and message. `status` also copies the run record and finished attempts from the cluster into your run directory. For condition definitions, see [NarwhalFleet status](../reference/configuration/status.md).

## Read the state of a router

Each router exposes `/health` and `/ready`. On SSH hosts, call them from the router host or forward the port to your workstation (see [Collecting diagnostics](diagnostics.md#forward-a-router-port)). On Kubernetes, query them from inside the router pod, replacing `<namespace>` with your fleet namespace:

```bash
kubectl exec --namespace <namespace> router-0 -c router -- python3 -c \
  'import os, httpx; r = httpx.get("http://" + os.environ["NARWHAL_POD_IP"] + ":8000/ready"); print(r.status_code, r.text)'
```

Enclose IPv6 addresses in brackets.

### `/health`

`/health` reports router state in `status`. The first matching row determines the value:

| `status` | Meaning |
| --- | --- |
| `ok` | The router controls the fleet and has at least one healthy engine. |
| `fenced` | The router lost its lease, or an error blocks takeover. |
| `maintenance` | A whole-wave drain, recovery, or restart blocks request placement. |
| `standby` | The router runs as standby. |
| `degraded` | The router controls the fleet and cannot serve requests. |

`/health` returns HTTP 503 when lease renewal fails or an engine sidecar rejects the lease, and HTTP 200 otherwise.

### `/ready`

A load balancer sends traffic to a router while `/ready` returns HTTP 200. When not ready, `/ready` returns HTTP 503 with `status: not_ready` and sets `reason` to the first matching condition:

| `reason` | Meaning |
| --- | --- |
| `lease renewal failed`, `a sidecar refused lease epoch ...`, `lease held by another router`, `no fresh handoff`, `lease unavailable: ...`, and other takeover errors | The router lost its lease, cannot hold it, or cannot take over. See [Recovering a router](routers.md) and [`/ready` returns HTTP 503](../troubleshooting/routers.md#ready-returns-http-503). |
| `shutting down` | The router is shutting down. |
| `whole-wave drain <id>`, `whole-wave recovery <id>`, `whole-wave restart required: ...` | A full-fleet drain, recovery, or restart blocks new requests. See [Restarting engines](restart-engines.md#restart-the-entire-fleet-under-whole_wave). |
| A monitoring reason | A router monitoring check is failing. |
| `taking over` | The router is acquiring the lease and loading saved state. |
| `shadowing` | The router runs as standby and follows the active primary. |
| `lease expired` | The router's lease expired. |
| `engine identity validation pending` | The router is checking engine process identities. |
| `no available engines` | No healthy engines can take requests. |

`control_ready` is true whenever the router controls the fleet and its monitoring loop is healthy, even with zero available engines. `epoch` and `holder` report the lease known to the router.

While a router is not ready, it returns HTTP 503 for completion requests. For error codes, see [Completion routes](../reference/http-api/completions.md).

## Call a control route on Kubernetes

To read the lifecycle document on Kubernetes, run this command (replace `<namespace>` with your namespace and `<router pod>` with the lease-holding pod):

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

To call another route, replace `GET` and `/narwhal/lifecycle`, and pass a JSON body as the final argument when needed.
