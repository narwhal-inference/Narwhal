---
description: Drain an engine out of placement with narwhal fleet drain, wait for active requests to finish, and return it with narwhal fleet readmit.
type: guide
---

# Draining and readmitting engines

`narwhal fleet drain` takes one engine out of placement. The primary router sends new requests to remaining engines while in-flight requests finish on the draining engine. The engine stays out of placement until you run `narwhal fleet readmit`.

For all CLI options, see [`narwhal fleet`](../reference/cli/fleet.md). For lifecycle states and readmission probes, see [Engine lifecycle and membership](../concepts/engine-lifecycle.md). To restart a drained engine, see [Restarting engines](restart-engines.md).

## Prerequisites

- Keep `recovery.engine_restart_policy` set to `individual` (the default). Under `whole_wave`, the primary router refuses single-engine drains. See [Restarting engines](restart-engines.md#restart-the-entire-fleet-under-whole_wave).
- Deploy the fleet with a complete `engine_contract`. The primary router refuses drains when `engine_contract` is incomplete.
- Run commands from the directory containing `narwhal-fleet.yaml`, or pass `--fleet FILE`. On Kubernetes, add `--target kubernetes`.
- Check engine IDs with `narwhal fleet status`. See [Checking fleet state](state.md).

## Drain an engine

The primary router drains one engine at a time. It refuses a single-engine drain when another engine is out of service (`draining`, `drained`, `deadline_exceeded`, `validating`, or `blocked`). It also refuses when the target is the last eligible engine. Drain and readmit one engine before draining the next.

1. Drain the target engine and wait until in-flight requests finish (replace `n1` with your engine ID):

    ```bash
    narwhal fleet drain n1 --wait
    ```

    On Kubernetes, add `--target kubernetes`:

    ```bash
    narwhal fleet drain n1 --wait --target kubernetes
    ```

2. Check the printed outcome line (`drain <engine> at <router>: <outcome>`). When the primary router refuses the request, the line includes the refusal reason.

During a drain, the engine moves through these lifecycle states:

| State | Meaning | Readmission |
| --- | --- | --- |
| `draining` | The primary router stops placing new requests on the engine while active requests finish. | Refused. Wait for `drained`. |
| `drained` | Active requests finished, and the engine stays out of placement. Wait for `ready_to_stop` before stopping its process. | Required to return the engine to placement. |
| `blocked` | The primary router could not read the engine's process identity from its sidecar, and returned HTTP 503. | Required once the sidecar responds. |

### Set the deadline

By default, the primary router allows 300 seconds for a drain. Pass `--deadline SECONDS` to set another limit, up to `86400` seconds:

```bash
narwhal fleet drain n1 --deadline 900 --wait
```

If active requests remain when the deadline expires, the engine enters `deadline_exceeded`, and `error` in `/narwhal/lifecycle` reports the remaining request count. The primary router keeps the engine out of placement, and the state moves to `drained` once the last request finishes.

### Wait for the drain

Without `--wait`, `drain` returns as soon as the primary router accepts the request. With `--wait`, `drain` polls `/narwhal/lifecycle` once per second until the engine reaches `drained` or `deadline_exceeded`. `--timeout SECONDS` bounds the total wait across SSH, Kubernetes, and `--target local` fleets (default `600`, or `--deadline + 120` when larger).

| Wait outcome | Exit status |
| --- | :---: |
| The engine reaches `drained` | `0` |
| The engine reaches `deadline_exceeded` | `3` |
| The wait ends in any other state, or no router holds the lease | `4` |

## Readmit the engine

`narwhal fleet readmit` asks the primary router to check a `drained` or `blocked` engine and return it to placement:

```bash
narwhal fleet readmit n1
```

On Kubernetes, add `--target kubernetes`.

The primary router moves the engine to `validating` and runs four readmission checks:

- Engine `/health` and process identity.
- Sidecar attestation against `engine_contract`, profile generation, and model.
- A one-token completion probe.
- Bidirectional KV handoffs with an active peer engine.

When all four checks pass, the engine enters `active` and receives new requests. An engine drained with `narwhal fleet drain` passes the process identity check whether it kept its pre-drain process or restarted.

If any check fails, the primary router marks the engine `blocked`. `readmit` prints the failed checks and exits with status `1`. Fix the underlying problem and run `narwhal fleet readmit` again. See [Engines](../troubleshooting/engines.md).

## Check the result

Run `narwhal fleet status` to check that the engine is `active` and `in placement`:

```bash
narwhal fleet status
```

When a run directory is present, `drain` and `readmit` append each action record to `fleet/actions.jsonl`. For the record schema, see [Command results and contract versions](../reference/files/command-results.md).
