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
- On SSH hosts, run `narwhal fleet restart` and `narwhal deploy run` with the fleet's run directory.
- On Kubernetes, add `--target kubernetes` to each `narwhal fleet` command and omit `--wait`.

## Restart one engine

Under the `individual` policy, `narwhal fleet restart` drains one engine, stops its process, starts a replacement, and verifies that it returns to placement.

On SSH hosts, run:

```bash
narwhal fleet restart n1
```

The command waits until `n1` finishes draining and peers finish pulling KV cache from it. It then removes the engine container over SSH, runs the deployment stages that start and readmit `n1`, and verifies placement.

On Kubernetes, run:

```bash
narwhal fleet restart n1 --target kubernetes
```

The fleet controller drains `n1`, deletes its pod, reconciles the replacement pod through readmission, and verifies placement.

Pass `--deadline SECONDS` to change the 300-second single-engine drain limit (up to `86400` seconds). `narwhal fleet restart` prints one line per step (`drain`, `stop`, `start`, and `readmit`) and exits with status 0 once `n1` returns to placement. If a step fails, the command exits with status 4 and prints `Continue with:` followed by the recovery command.

Before draining, `narwhal fleet restart` checks the restart policy and host KV transport. It refuses with exit status 1 and names `narwhal fleet drain --wave` in three cases:

- `recovery.engine_restart_policy` is `whole_wave`, or a whole-wave restart is already active.
- The named engine is the last schedulable engine in the fleet.
- Colocated engines on the host share KV over CUDA IPC or Mooncake `nvlink_intra` without releasing a stopped peer's GPU memory.

Check `narwhal fleet status` at any time to confirm that `n1` is `active` and `in placement`.

## Recover an unexpectedly stopped engine

Under the `individual` policy, the router ejects an engine whose health or process identity check fails, and the other engines take its work. Once the engine responds on `/health` and its attestation sidecar responds again, the router automatically performs the readmission checks and returns the engine to placement.

When the checks fail, the router leaves the engine `blocked`. Failed readmission checks are retried after 5, 10, 20 and 40 seconds, then every 60 seconds. `narwhal fleet status` shows the engine with the failed check.

If the engine process exited, run `narwhal fleet restart <engine>` (replacing `<engine>` with the engine ID, and adding `--target kubernetes` on Kubernetes) as in [Restart one engine](#restart-one-engine).

If `status` reports the engine needs a relaunch, peers' KV transfers to it are failing (as after a long freeze). Because its health check still passes, run `narwhal fleet restart <engine>` to drain, stop, start, and readmit a fresh process.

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

Run the same command even when the router started the wave automatically. The router records each engine's pre-restart process identity before allowing readmission.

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

On SSH hosts, stop the engine containers on each host, then run `narwhal deploy run` to start replacements and readmit the wave.

On Kubernetes, delete the engine pods once `status` reports `ready to stop`. The fleet controller starts the replacement pods and readmits the wave on its next pass.

For engines under a site supervisor, stop every engine process tree through the supervisor, and check that only the intended processes use accelerator memory. Launch every engine from the same immutable image, and start a new attestation sidecar for each engine.

### Readmit the wave

`narwhal deploy run` sends the readmission. For engines that were started in another way, name every engine of the wave in one command:

```bash
narwhal fleet readmit n1 n2 n3 n4
```

`readmit` sends the wave as a single request, verifying every engine runs a process started after the drain. If all checks pass, the wave ends and the router becomes ready again. If any engine fails, all engines stay `blocked`. Fix the cause and rerun `readmit`.

Restore the ingress after `/ready` returns HTTP 200.
