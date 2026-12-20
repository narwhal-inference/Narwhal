---
description: Add an engine to a running router, remove one after draining it, and reconcile membership back to the fleet file with narwhal fleet reset.
type: guide
---

# Adding and removing engines

Adding or removing an engine modifies the running fleet without changing its configuration file. The router keeps serving during the change, and `narwhal fleet status` reports the engine as `not in fleet file` or `not a member` until the fleet file and the membership agree again.

`narwhal fleet reset` adds missing configured engines and readmits engines in the `drained` or `blocked` state. It does not remove engines absent from the fleet file. Update the fleet file and rerun the deployment to persist membership changes.

For the request and response fields, see [Control routes](../reference/http-api/control.md). For the checks behind a join and a leave, see [Engine lifecycle and membership](../concepts/engine-lifecycle.md).

## Prerequisites

- The fleet runs with `recovery.engine_restart_policy` set to `individual` and has a complete engine contract. A router with the `whole_wave` policy refuses every join and leave.
- No engine is draining, drained, past its drain deadline, validating or blocked. The router refuses a join while any engine is out of service, and a leave while another engine is out of service.
- The workstation has `curl`, and `NARWHAL_ROUTER_TOKEN` is set to the fleet's control token.
- You can reach the lease-holding router. On SSH hosts, forward its port first (see [Collecting diagnostics](diagnostics.md#forward-a-router-port)). On Kubernetes, use the command in [Call a control route on Kubernetes](state.md#call-a-control-route-on-kubernetes). These examples use `http://127.0.0.1:18000`.

## Add an engine

### Prepare the engine

Before the request, the new engine must meet these conditions:

- The engine and its attestation sidecar must be running, and the attestation must match the fleet's engine contract. The entry sets the sidecar in `attestation_url`.
- The router's profiles file has a profile for the engine. See [Profiling engines](../measure/profiling.md).
- The engine has its own `iid`, URL and `attestation_url`. The `iid` can contain only letters, digits, `.`, `_` and `-`.
- The engine isn't part of a shared-device group.

### Send the join request

The request body is one engine entry, as in the `engines` list of the [Router fleet file](../reference/configuration/router-fleet-file.md). The body cannot reference environment variables.

This request joins the engine `n5` as a decode engine:

```bash
curl -s -X POST http://127.0.0.1:18000/narwhal/engines \
  -H "Authorization: Bearer $NARWHAL_ROUTER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"iid": "n5", "url": "http://<engine host>:<port>", "attestation_url": "http://<engine host>:<attestation port>/v1/attestation", "role": "decode"}'
```

The router reads the profiles file again and checks the attestation, the profiles and the first-token calibration of the new engine set. It then runs the readmission checks on the engine, with KV handoffs between the engine and a member engine. When every check passes, the router adds the engine and returns HTTP 200 with the new membership. `join.joined` is `true`, and `generation` is the generation of the new membership.

If the join fails, the router returns HTTP 409 and leaves the existing membership unchanged. `error` contains the reason and `join.failures` the failed checks. An entry that the router cannot parse returns HTTP 422.

The fleet file doesn't list the joined engine. `narwhal fleet status` marks it `not in fleet file`, and `narwhal fleet reset` leaves it in membership. Because the router includes membership in its state handoff, the standby restores it during takeover, and a restart with `recovery.resume` keeps it. A router starting fresh from the fleet file loads only configured engines. To persist the change, add the engine to the fleet file and [run the deployment again](../deploy/rerun.md).

## Remove an engine

The router drains the engine before removing it from the fleet. Removal occurs after its outstanding requests have completed. `deadline_s` sets the drain deadline, and the default is 300 seconds. An engine that is already drained, past its deadline or blocked can leave when it is the only engine out of service.

This request removes the engine `n5`:

```bash
curl -s -X DELETE "http://127.0.0.1:18000/narwhal/engines/n5?deadline_s=300" \
  -H "Authorization: Bearer $NARWHAL_ROUTER_TOKEN"
```

The router returns one of these statuses:

| Status | Meaning |
| :---: | --- |
| 200 | The engine had no active requests and left membership. |
| 202 | The engine is draining. `leaving` lists it until removal completes. |
| 404 | No member engine has this name. |
| 409 | Refused. `error` explains why. |
| 503 | The router couldn't read the engine's process identity or doesn't control the fleet. `error` gives the cause. |

The router refuses to remove the last eligible engine, an engine in a shared-device group, or any engine whose removal would drop the fleet below `min_prefill + min_decode`.

### Check the membership

Read the membership until `engines` omits the engine. The route needs the control token:

```bash
curl -s http://127.0.0.1:18000/narwhal/engines \
  -H "Authorization: Bearer $NARWHAL_ROUTER_TOKEN"
```

Stop the engine process and its sidecar after the engine has left.

!!! warning

    On SSH hosts, the next deployment restarts every engine and interrupts service.

To remove an engine permanently, delete it from the fleet file and [run the deployment again](../deploy/rerun.md). If you leave it in the fleet file, `narwhal fleet reset` adds it back. If you also removed its SSH host, `narwhal deploy run` prints the command to stop the engine.

## Return the fleet to its fleet file

`reset` compares live membership against the fleet file loaded by the routers and:

- Readmits every `drained` or `blocked` engine.
- Joins every engine present in the fleet file but missing from membership.
- Keeps any member absent from the fleet file.

```bash
narwhal fleet reset
```

`reset` needs the `narwhal deploy run` directory. It finds the fleet file's default run directory automatically, and `--run RUN` selects another. On Kubernetes, add `--target kubernetes`.

`reset` prints one line per change and per engine still differing from the fleet file, exiting with status 3 if any difference remains. Wait for any `draining` engine to finish draining, then rerun `reset`. Automatic recovery handles ejected engines.

To remove an engine permanently, or to keep a joined engine, change the fleet file and run the deployment again. See [Rerunning a deployment](../deploy/rerun.md).
