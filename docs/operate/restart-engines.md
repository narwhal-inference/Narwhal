---
description: Restart a single engine under the individual policy, or the entire fleet as a wave under whole_wave, and return engines to placement.
type: guide
---

# Restarting engines

`recovery.engine_restart_policy` selects the restart procedure:

| Policy | Procedure | Effect on serving |
| --- | --- | --- |
| `individual` (default) | [Restart one engine](#restart-one-engine) | Other engines continue serving requests while the target engine restarts. |
| `whole_wave` | [Restart the entire fleet under `whole_wave`](#restart-the-entire-fleet-under-whole_wave) | The fleet stays unavailable until all engines restart and pass readmission checks. |

In both procedures, the router checks each new engine process before placing requests on it. For an engine that stopped without draining, see [Recover an unexpectedly stopped engine](#recover-an-unexpectedly-stopped-engine).

See [Engine recovery](../reference/configuration/recovery.md) for the setting, and [Engine lifecycle and membership](../concepts/engine-lifecycle.md) for process tracking details.

## Prerequisites

- Read engine IDs and the primary router from `narwhal fleet status`. See [Checking fleet state](state.md).
- Run `narwhal fleet` from the fleet file's directory (see [Commands and routes](index.md#commands-and-routes)).
- On SSH hosts, run `narwhal fleet restart` and `narwhal deploy run` with the fleet's run directory.
- On Kubernetes, add `--target kubernetes` to each `narwhal fleet` command and omit `--wait`.

## Restart one engine

Under the `individual` policy, `narwhal fleet restart` drains one engine, stops its process, starts a replacement, and checks placement.

On SSH hosts, run:

```bash
narwhal fleet restart n1
```

The command waits until `n1` drains and peer engines pull its KV cache. Next, it removes the engine container over SSH, runs the deployment stages that start and readmit `n1`, and checks placement.

On Kubernetes, run:

```bash
narwhal fleet restart n1 --target kubernetes
```

The fleet controller drains `n1`, removes its pod, reconciles the replacement pod through readmission, and checks placement.

Pass `--deadline SECONDS` to set the single-engine drain limit (default `300`, maximum `86400`). `narwhal fleet restart` prints one line per step (`drain`, `stop`, `start`, and `readmit`) and exits with status 0 once `n1` returns to placement. When a step fails, the command exits with status 4 and prints `Continue with:` followed by the recovery command.

Before draining, `narwhal fleet restart` checks the restart policy and host KV transport. It refuses with exit status 1 and prints `narwhal fleet drain --wave` in three cases:

- `recovery.engine_restart_policy` is `whole_wave`, or a whole-wave restart is active.
- The named engine is the last schedulable engine in the fleet.
- Colocated host engines share KV over CUDA IPC or Mooncake `nvlink_intra` without releasing a stopped peer's GPU memory.

Run `narwhal fleet status` to check that `n1` reports `active` and `in placement`.

## Recover an unexpectedly stopped engine

Under `individual`, the router ejects an engine when its health or process identity check fails, and remaining engines serve traffic. Once `/health` and the attestation sidecar respond again, the router runs readmission checks and returns the engine to placement.

When readmission checks fail, the router keeps the engine `blocked`. The router retries failed readmission checks after 5, 10, 20, and 40 seconds, then every 60 seconds. `narwhal fleet status` shows the failed check.

When the process exited, run `narwhal fleet restart <engine>` (replace `<engine>` with the ID, and add `--target kubernetes` on Kubernetes). See [Restart one engine](#restart-one-engine).

When `status` reports that an engine needs a relaunch, peer KV transfers to it are failing (as after a long freeze). Because its health check still passes, run `narwhal fleet restart <engine>` to drain, stop, start, and readmit a fresh process.

## Restart the entire fleet under `whole_wave`

Use this procedure for engines on SSH hosts, on Kubernetes, or under a site supervisor.

Under `whole_wave`, the router replaces engines only as one wave. A wave starts in one of two ways:

- The operator runs a whole-wave drain.
- The router ejects an engine or detects a new engine process. It removes every engine from placement, marks each `blocked`, and reports `whole-wave restart required: <reason>` on `/ready`.

Under either policy, a router that rejects its saved handoff on resume also requires a wave. See [Recovering a router](routers.md#check-the-resumed-router).

During an active wave, `/health` reports `maintenance`, and `/ready` and completion routes return HTTP 503. Between automatic recovery attempts, `/health` reports `degraded`. Close fleet ingress first if clients must not receive HTTP 503 responses.

### Request the wave drain

`narwhal fleet drain --wave` drains every member engine together as one whole-wave restart. On SSH hosts, pass `--wait` to return once the wave can stop:

!!! warning

    During an active wave, the router returns HTTP 503 for completion requests until every engine restarts and rejoins placement.

```bash
narwhal fleet drain --wave --wait
```

Pass `--deadline SECONDS` to set the wave drain limit (default `300`, maximum `86400`). When an engine passes its drain deadline during `--wait`, `drain` reports `degraded` and exits with status 3.

Run the same command even after the router starts a wave automatically. The router records each engine's pre-restart process identity before allowing readmission.

On Kubernetes, `narwhal fleet drain` rejects `--wait`. Start the wave drain with `--target kubernetes`:

```bash
narwhal fleet drain --wave --target kubernetes
```

For request fields and the lifecycle document, see [Control routes](../reference/http-api/control.md).

### Wait until the wave can stop

When running `drain --wave` without `--wait`, check `narwhal fleet status` until the `Wave` line reports `ready to stop`:

```bash
narwhal fleet status
```

On Kubernetes, add `--target kubernetes`. With `--format json`, wait until `data.wave.ready_to_stop` equals `true`.

### Restart every engine

On SSH hosts, stop the engine containers on each host, then run `narwhal deploy run` to start replacements and readmit the wave.

On Kubernetes, remove the engine pods once `status` reports `ready to stop`. The fleet controller starts replacement pods and readmits the wave on its next pass.

Under a site supervisor, stop every engine process tree through the supervisor and check that only intended processes use accelerator memory. Start every engine from the same immutable image, and start a fresh attestation sidecar for each engine.

### Readmit the wave

`narwhal deploy run` readmits the wave automatically. For engines started outside `narwhal deploy`, pass every wave member in one command:

```bash
narwhal fleet readmit n1 n2 n3 n4
```

`readmit` sends the wave in one request and checks that every engine runs a process started after the drain. When all checks pass, the wave ends and the router becomes ready. When any check fails, all engines stay `blocked`. Fix the cause and rerun `readmit`.

Restore fleet ingress after `/ready` returns HTTP 200.
