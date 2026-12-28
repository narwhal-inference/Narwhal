---
description: Restart a single engine under the individual policy, or the entire fleet as a wave under whole_wave, and return engines to placement.
type: guide
---

# Restarting engines

Choose the restart procedure that matches `recovery.engine_restart_policy` in your fleet configuration:

| Policy | Procedure | Effect on client traffic |
| --- | --- | --- |
| `individual` (default) | [Restart one engine](#restart-one-engine) | Remaining engines continue to serve requests while the target engine restarts. |
| `whole_wave` | [Restart the entire fleet under `whole_wave`](#restart-the-entire-fleet-under-whole_wave) | The primary router returns HTTP 503 until all engines restart and pass readmission checks. |

In both modes, the primary router runs readmission checks on each new engine process before placing traffic on it. If an engine stopped unexpectedly without draining first, see [Recover an unexpectedly stopped engine](#recover-an-unexpectedly-stopped-engine).

For policy settings, see [Engine recovery](../reference/configuration/recovery.md). For process identity tracking, see [Engine lifecycle and membership](../concepts/engine-lifecycle.md).

## Prerequisites

- Check engine IDs and the primary router URL with `narwhal fleet status`. See [Checking fleet state](state.md).
- Run commands from the directory containing `narwhal-fleet.yaml`, or pass `--fleet FILE`.
- On SSH hosts, ensure the fleet's `narwhal deploy run` directory is available (or pass `--run RUN`).
- On Kubernetes, add `--target kubernetes` to every `narwhal fleet` command and omit `--wait`.

## Restart one engine

Under `individual`, `narwhal fleet restart` drains one engine, replaces its container or pod, readmits the new process, and checks placement.

### Pre-drain safety checks

Before draining any traffic, `narwhal fleet restart` checks the restart policy and host KV transport. It refuses with exit status `1` and recommends `narwhal fleet drain --wave` in three situations:

- `recovery.engine_restart_policy` is `whole_wave`, or a whole-wave restart is already active.
- The target engine is the last schedulable engine in the fleet.
- Colocated engines on the host share KV cache over CUDA IPC or Mooncake `nvlink_intra` without releasing stopped peer GPU memory.

### Procedure

1. Run `narwhal fleet restart` with the target engine ID (replace `n1` with your engine ID):

    On SSH hosts:

    ```bash
    narwhal fleet restart n1
    ```

    On Kubernetes:

    ```bash
    narwhal fleet restart n1 --target kubernetes
    ```

    To change the 300-second drain limit, add `--deadline SECONDS` (maximum `86400`).

2. Monitor the four step lines printed by the command: `drain`, `stop`, `start`, and `readmit`.

    - On SSH hosts, `restart` waits for in-flight requests and peer KV reads to finish. Next, it removes the container over SSH, runs the start and readmission stages, and checks placement.
    - On Kubernetes, the fleet controller drains `n1`, removes its pod, reconciles the replacement pod through readmission, and checks placement.

3. Check the exit status:

    | Exit status | Meaning | Next action |
    | :---: | --- | --- |
    | `0` | `n1` restarted and returned to placement as `active`. | Run `narwhal fleet status` to check the fleet. |
    | `1` | Pre-drain check or router refused the request before draining. | Follow the printed message (for example, `narwhal fleet drain --wave`). |
    | `4` | A step (`drain`, `stop`, `start`, or `readmit`) failed, or no router holds the lease. | Run the recovery command printed after `Continue with:`. |

## Recover an unexpectedly stopped engine

Under `individual`, the primary router ejects an engine when a health check or process identity check fails. Remaining engines serve new requests.

Select your recovery action from the engine state shown in `narwhal fleet status`:

| Observed symptom | System behavior | Operator action |
| --- | --- | --- |
| Engine and sidecar respond again on `/health` | The primary router runs readmission checks automatically and returns the engine to placement. | None, unless checks fail. |
| Engine stays `blocked` after responding | A readmission check failed. The primary router retries after 5, 10, 20, and 40 seconds, then every 60 seconds. | Read the failed check in `narwhal fleet status` and fix the underlying host or model issue. |
| Engine process exited and stayed down | The container or pod is not running. | Run `narwhal fleet restart <engine>` (add `--target kubernetes` on Kubernetes). |
| `status` reports that the engine needs a relaunch | `/health` still passes, so automatic recovery does not trigger, while peer KV transfers to the engine fail (as after a freeze). | Run `narwhal fleet restart <engine>` to drain and replace the process. |

## Restart the entire fleet under `whole_wave`

Use this procedure for fleets on SSH hosts, on Kubernetes, or under a site supervisor.

Under `whole_wave`, the primary router replaces all member engines together as a single wave. A wave starts in one of three ways:

- You request a wave drain with `narwhal fleet drain --wave`.
- The primary router ejects an engine or detects a changed engine process. It removes all engines from placement, marks them `blocked`, and sets `/ready` to `whole-wave restart required: <reason>`.
- A router rejects its saved state handoff on resume under either restart policy. See [Recovering a router](routers.md#check-the-resumed-router).

During an active wave, `/health` reports `maintenance` (or `degraded` between automatic recovery attempts). Both `/ready` and completion routes return HTTP 503. If clients must not receive HTTP 503 responses, shift traffic away at your external ingress before starting the wave.

### Request the wave drain

Run `narwhal fleet drain --wave` even if the primary router already started the wave automatically. This step records each engine's pre-restart process identity so readmission can check that every engine restarted.

!!! warning

    `narwhal fleet drain --wave` takes the entire fleet out of placement. The primary router returns HTTP 503 for completion requests until every engine restarts and passes readmission.

On SSH hosts:

1. Drain all member engines and wait until the wave is ready to stop:

    ```bash
    narwhal fleet drain --wave --wait
    ```

    To change the 300-second drain limit, pass `--deadline SECONDS` (maximum `86400`). If an engine exceeds the deadline during `--wait`, `drain` reports `degraded` and exits with status `3`.

On Kubernetes (`narwhal fleet drain` rejects `--wait` with `--target kubernetes`):

1. Start the wave drain:

    ```bash
    narwhal fleet drain --wave --target kubernetes
    ```

For HTTP fields and lifecycle state details, see [Control routes](../reference/http-api/control.md).

### Wait until the wave can stop

Skip this section if `narwhal fleet drain --wave --wait` already exited with status `0`.

1. Poll `narwhal fleet status` until the `Wave` line prints `ready to stop`:

    ```bash
    narwhal fleet status
    ```

    On Kubernetes, add `--target kubernetes`. With `--format json`, check that `data.wave.ready_to_stop` is `true`.

### Restart every engine

Follow the steps for your deployment target once the wave reports `ready to stop`.

On SSH hosts:

1. Stop the engine containers on every engine host.
2. Run `narwhal deploy run` from your workstation to start replacement containers and readmit the wave.

On Kubernetes:

1. Remove the engine pods (`kubectl delete pod`).
2. Wait for the fleet controller to start replacement pods and readmit the wave on its next pass.

Under a site supervisor:

1. Stop every engine process tree through the supervisor.
2. Check that no leftover processes hold GPU memory.
3. Start every engine from the same immutable container image.
4. Start a new attestation sidecar for each engine.

### Readmit the wave

Skip step 1 on SSH hosts and Kubernetes when `narwhal deploy run` or the fleet controller already readmitted the wave.

1. For engines started under a site supervisor or by hand, pass every member of the wave in one command:

    ```bash
    narwhal fleet readmit n1 n2 n3 n4
    ```

    The primary router checks that every engine started a new process after the wave drain. If any engine fails a check, all engines remain `blocked`. Fix the reported failure and run `narwhal fleet readmit` again.

2. Check `narwhal fleet status` to ensure `/ready` returns HTTP 200 and every engine is `active`.

3. Reopen external fleet ingress if you closed it before the wave.
