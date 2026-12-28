---
description: Restart a single engine under the individual policy, or the entire fleet as a wave under whole_wave, and return engines to placement.
type: guide
---

# Restarting engines

The value of `recovery.engine_restart_policy` determines the restart procedure:

| Policy | Procedure | Effect on serving |
| --- | --- | --- |
| `individual`, the default | [Restart one engine](#restart-one-engine) | Other engines continue serving requests while the selected engine restarts. |
| `whole_wave` | [Restart the entire fleet under `whole_wave`](#restart-the-entire-fleet-under-whole_wave) | The fleet remains unavailable until all engines have restarted and passed validation. |

In both procedures, the router checks each new engine process before it places requests on it. For an engine that stopped without a drain, see [Recover an unexpectedly stopped engine](#recover-an-unexpectedly-stopped-engine).

See [Engine recovery](../reference/configuration/recovery.md) for the setting, and [Engine lifecycle and membership](../concepts/engine-lifecycle.md) for how the router tracks each engine process.

## Prerequisites

- Get engine IDs and the lease-holding router from `narwhal fleet status`. See [Checking fleet state](state.md).
- Run `narwhal fleet` from the fleet file's directory (see [Commands and routes](index.md#commands-and-routes)).
- On SSH hosts, install `curl` and set `NARWHAL_ROUTER_TOKEN` to the `routerToken` value in the secrets file. For a manually started router, use its control token.
- On Kubernetes, add `--target kubernetes` to each `narwhal fleet` command and omit `--wait`.

## Restart one engine

These steps apply under the `individual` policy.

### Drain the engine

Drain the engine and wait until its requests finish:

```bash
narwhal fleet drain n1 --wait
```

Other engines may still be pulling KV cache from the drained engine. Before stopping it, check that `engines.n1.ready_to_stop` is `true`. On SSH hosts, [forward the router port](diagnostics.md#forward-a-router-port) and query `/narwhal/lifecycle`:

```bash
curl -s http://127.0.0.1:18000/narwhal/lifecycle \
  -H "Authorization: Bearer $NARWHAL_ROUTER_TOKEN"
```

On Kubernetes, see [Call a control route on Kubernetes](state.md#call-a-control-route-on-kubernetes).

For the deadline and the result of the wait, see [Draining and readmitting engines](drain.md).

### Restart the engine on SSH hosts

1. Find the container on the engine host. This example selects engine `n1`:

    ```bash
    docker ps --filter name=narwhal-engine-1-
    ```

2. Stop the container. Replace `<container>` with the name from the previous step:

    ```bash
    docker stop <container>
    ```

3. Run the deployment from the workstation:

    ```bash
    narwhal deploy run
    ```

`run` detects that the recorded engine stopped, restarts it, reruns stages dependent on its process, and then runs `router-start`. If the router is still up, the deployment requests readmission instead of restarting the router, printing `router-start: readmitting <engines>` and waiting until the router places requests on the new process.

!!! note

    When vLLM engines on one host pass KV over CUDA IPC, the GPU memory of a stopped engine stays allocated while another engine on the host maps it. To release the memory, also stop the containers of the other engines on the host before `narwhal deploy run`.

### Restart the engine on Kubernetes

Delete the engine's pod. The fleet controller restarts and readmits it on the next pass.

```bash
kubectl delete pod --namespace <namespace> <engine pod>
```

### Check the engine

`narwhal fleet status` shows the engine as `active` and `in placement`:

```bash
narwhal fleet status
```

## Recover an unexpectedly stopped engine

Under the `individual` policy, the router ejects an engine whose health or process identity check fails, and the other engines take its work. Once the engine responds on `/health` and its attestation sidecar responds again, the router automatically performs the readmission checks and returns the engine to placement.

When the checks fail, the router leaves the engine `blocked`. Failed readmission checks are retried after 5, 10, 20 and 40 seconds, then every 60 seconds. `narwhal fleet status` shows the engine with the failed check.

If the engine process exited, restart it as in [Restart the engine on SSH hosts](#restart-the-engine-on-ssh-hosts) or [Restart the engine on Kubernetes](#restart-the-engine-on-kubernetes).

If `status` reports the engine needs a relaunch, peers' KV transfers to it are failing (as after a long freeze). Because its health check still passes, stop its container or delete its pod and restart it as in [Restart the engine on SSH hosts](#restart-the-engine-on-ssh-hosts) or [Restart the engine on Kubernetes](#restart-the-engine-on-kubernetes).

## Restart the entire fleet under `whole_wave`

Use this procedure for engines on SSH hosts, on Kubernetes, or under a site supervisor.

Under the `whole_wave` policy, the router changes engines only as one wave. A wave starts in one of two ways:

- The operator requests a whole-wave drain.
- The router ejects an engine, or finds that an engine process changed. It then takes every engine out of placement, marks each `blocked`, and reports `whole-wave restart required: <reason>` in the `/ready` reason.

Under either policy, a router that refuses its saved handoff at a resume also requires a wave. See [Recovering a router](routers.md#check-the-resumed-router).

During an active wave, `/health` reports `maintenance`, `/ready` returns HTTP 503, and completion requests return HTTP 503. Between automatic recovery attempts, `/health` reports `degraded`. Close your fleet ingress first if clients shouldn't see 503 errors.

### Request the wave drain

`narwhal fleet drain --wave` drains every member engine together as one whole-wave restart. Run it on SSH hosts with `--wait` to return once the wave can stop:

!!! warning

    During an active wave, the router returns HTTP 503 for completion requests until every engine restarts and rejoins placement.

```bash
narwhal fleet drain --wave --wait
```

Pass `--deadline SECONDS` to change the wave's 300-second drain limit (up to `86400` seconds). If an engine passes its drain deadline during `--wait`, `drain` reports `degraded` and exits with status 3.

Run the same command even when the router started the wave automatically. The request records each engine's pre-restart process identity, which readmission requires.

On Kubernetes, `--wait` is not supported, so start the wave drain with `--target kubernetes`:

```bash
narwhal fleet drain --wave --target kubernetes
```

For the request fields and the lifecycle document, see [Control routes](../reference/http-api/control.md).

### Wait until the wave can stop

When you run `drain --wave` without `--wait`, check `narwhal fleet status` until the `Wave` line reports `ready to stop`:

```bash
narwhal fleet status
```

On Kubernetes, add `--target kubernetes`. With `--format json`, check until `data.wave.ready_to_stop` is `true`.

### Restart every engine

On SSH hosts, stop every engine container (see [Restart the engine on SSH hosts](#restart-the-engine-on-ssh-hosts)), then run `narwhal deploy run` to restart them and readmit the wave.

On Kubernetes, delete the engine pods once `status` reports `ready to stop`. The fleet controller starts the replacement pods and readmits the wave on its next pass.

For engines under a site supervisor, stop every engine process tree through the supervisor, and check that only the intended processes use accelerator memory. Launch every engine from the same immutable image, and start a new attestation sidecar for each engine.

### Readmit the wave

`narwhal deploy run` sends the readmission. For engines that were started in another way, name every engine of the wave in one command:

```bash
narwhal fleet readmit n1 n2 n3 n4
```

`readmit` sends the wave as a single request, verifying every engine runs a process started after the drain. If all checks pass, the wave ends and the router becomes ready again. If any engine fails, all engines stay `blocked`. Fix the cause and rerun `readmit`.

Restore the ingress after `/ready` returns HTTP 200.
