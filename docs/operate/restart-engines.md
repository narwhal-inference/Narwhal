---
description: Restart a single engine under the individual policy, or the entire fleet as a wave under whole_wave, and return engines to placement.
type: guide
---

# Restarting engines

Pick the restart procedure that matches `recovery.engine_restart_policy` in your fleet configuration:

| Policy | Procedure | Effect on client traffic |
| --- | --- | --- |
| `individual` (default) | [Restart one engine](#restart-one-engine) | Remaining engines keep serving requests while the target engine restarts. |
| `whole_wave` | [Restart the entire fleet under `whole_wave`](#restart-the-entire-fleet-under-whole_wave) | The primary returns HTTP 503 until every engine restarts and passes readmission checks. |

Under both policies, the primary probes each new engine process before placing traffic on it. If an engine stopped unexpectedly without draining first, see [Recover an unexpectedly stopped engine](#recover-an-unexpectedly-stopped-engine).

For policy fields, see [Engine recovery](../reference/configuration/recovery.md). For process identity tracking, see [Engine lifecycle and membership](../concepts/engine-lifecycle.md).

## Prerequisites

- Check engine IDs and the primary URL with `narwhal fleet status` (see [Checking fleet state](state.md)).
- Pass `--fleet FILE` outside your fleet directory, `--run RUN` for a non-default SSH run directory, and `--target kubernetes` for Kubernetes engine restarts. See [Commands and routes](index.md#commands-and-routes).

## Restart one engine

Under `individual`, `narwhal fleet restart` drains one engine, replaces its container or pod, readmits the new process, and checks placement.

### Pre-drain safety checks

Before draining traffic, `narwhal fleet restart` checks the restart policy and host KV transport. It exits with status `1` and recommends `narwhal fleet drain --wave` in three cases:

- `recovery.engine_restart_policy` is `whole_wave`, or a whole-wave restart is active.
- The target is the last schedulable engine in the fleet.
- Colocated engines on the host share KV cache over CUDA IPC or Mooncake `nvlink_intra` without releasing GPU memory when a peer stops.

### Procedure

1. Restart the target engine (replace `n1` with your engine ID):

    On SSH hosts:

    ```bash
    narwhal fleet restart n1
    ```

    On Kubernetes:

    ```bash
    narwhal fleet restart n1 --target kubernetes
    ```

    Pass `--deadline SECONDS` (maximum `86400`) to override the 300-second drain limit.

2. Watch the four step lines printed by `restart`: `drain`, `stop`, `start`, and `readmit`.

    - On SSH hosts, `restart` waits for in-flight requests and peer KV reads to finish. Next, it removes the container over SSH, runs the start and readmission stages, and checks placement.
    - On Kubernetes, the fleet controller drains `n1`, removes its pod, reconciles the replacement pod through readmission, and checks placement.

3. Check the exit status:

    | Exit status | Meaning | Next action |
    | :---: | --- | --- |
    | `0` | `n1` restarted and returned to placement as `active`. | Run `narwhal fleet status` to check the fleet. |
    | `1` | A pre-drain check or the primary refused the request before draining. | Follow the printed instruction (for example, `narwhal fleet drain --wave`). |
    | `4` | A step (`drain`, `stop`, `start`, or `readmit`) failed, or no router holds the lease. | Run the recovery command printed after `Continue with:`. |

## Recover an unexpectedly stopped engine

Under `individual`, the primary ejects an engine when a health probe or process identity check fails, while remaining engines continue serving.

Match the engine state in `narwhal fleet status` to the required action:

| Observed symptom | System behavior | Operator action |
| --- | --- | --- |
| Engine and sidecar respond again on `/health` | The primary runs readmission checks automatically and returns the engine to placement. | None, unless checks fail. |
| Engine stays `blocked` after responding | A readmission check failed. The primary retries after 5, 10, 20, and 40 seconds, then every 60 seconds. | Inspect the failed check in `narwhal fleet status` and fix the host or model issue. |
| Engine process exited and stayed down | The container or pod is not running. | Run `narwhal fleet restart <engine>` (add `--target kubernetes` on Kubernetes). |
| `status` reports that the engine needs a relaunch | `/health` still passes, so automatic recovery does not run, even though peer KV transfers to the engine fail (as after a freeze). | Run `narwhal fleet restart <engine>` to drain and replace the process. |

## Restart the entire fleet under `whole_wave`

Use this procedure on SSH hosts, on Kubernetes, or under a site supervisor.

Under `whole_wave`, the primary replaces all member engines together in one wave. A wave starts in one of three ways:

- You start a wave drain with `narwhal fleet drain --wave`.
- The primary ejects an engine or detects a changed engine process. It removes all engines from placement, marks them `blocked`, and sets `/ready` to `whole-wave restart required: <reason>`.
- A router rejects its saved state handoff on resume under either restart policy (see [Recovering a router](routers.md#check-the-resumed-router)).

During an active wave, `/health` reports `maintenance` (or `degraded` between automatic recovery attempts), and both `/ready` and completion routes return HTTP 503. Shift traffic away at your external ingress first if clients must not receive HTTP 503 responses.

### Request the wave drain

Run `narwhal fleet drain --wave` even if the primary started the wave automatically. The command records each engine's pre-restart process identity so readmission can check that every engine restarted.

!!! warning

    `narwhal fleet drain --wave` takes the entire fleet out of placement. The primary router returns HTTP 503 for completion requests until every engine restarts and passes readmission.

1. Drain all member engines and wait until the wave is ready to stop:

    ```bash
    narwhal fleet drain --wave --wait
    ```

    On Kubernetes:

    ```bash
    narwhal fleet drain --wave --wait --target kubernetes
    ```

    Pass `--deadline SECONDS` (maximum `86400`) to override the 300-second drain limit. If an engine exceeds the deadline during `--wait`, `drain` reports `degraded` and exits with status `3`.

For HTTP fields and lifecycle states, see [Control routes](../reference/http-api/control.md).

### Wait until the wave can stop

Skip this check when `narwhal fleet drain --wave --wait` already exited with status `0`.

1. Poll `narwhal fleet status` until the `Wave` line reports `ready to stop`:

    ```bash
    narwhal fleet status
    ```

    With `--format json`, check that `data.wave.ready_to_stop` is `true`.

### Restart every engine

Restart every member engine once the wave reports `ready to stop`.

On SSH hosts:

1. Stop the engine containers on every engine host.
2. Run `narwhal deploy run` from your workstation to start replacement containers and readmit the wave.

On Kubernetes:

1. Remove the engine pods (`kubectl delete pod`).
2. Wait for the fleet controller to start replacement pods and readmit the wave on its next pass.

Under a site supervisor:

1. Stop every engine process tree through the supervisor.
2. Check that zero leftover processes hold GPU memory.
3. Start every engine from the same immutable container image.
4. Start a new attestation sidecar for each engine.

### Readmit the wave

Skip step 1 on SSH hosts and Kubernetes when `narwhal deploy run` or the fleet controller already readmitted the wave.

1. For engines started under a site supervisor or by hand, readmit all wave members in one command:

    ```bash
    narwhal fleet readmit n1 n2 n3 n4
    ```

    The primary checks that every engine started a new process after the wave drain. If any engine fails a check, all engines stay `blocked`. Fix the reported failure and rerun `narwhal fleet readmit`.

2. Run `narwhal fleet status` to check that `/ready` returns HTTP 200 and every engine is `active`.
3. Reopen external ingress if you shifted traffic away before the wave.
