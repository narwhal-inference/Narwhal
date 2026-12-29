---
description: Drain an engine out of placement with narwhal fleet drain, wait for active requests to finish, and return it with narwhal fleet readmit.
type: guide
---

# Draining and readmitting engines

`narwhal fleet drain` takes one engine out of placement. The primary routes new requests to remaining engines while in-flight requests finish on the draining engine. The engine stays out of placement until you run `narwhal fleet readmit`.

For CLI flags, see [`narwhal fleet`](../reference/cli/fleet.md). For lifecycle states and readmission probes, see [Engine lifecycle and membership](../concepts/engine-lifecycle.md). To restart an engine in place, see [Restarting engines](restart-engines.md).

## Prerequisites

- `recovery.engine_restart_policy` set to `individual` (the default). Under `whole_wave`, the primary refuses single-engine drains (see [Restarting engines](restart-engines.md#restart-the-entire-fleet-under-whole_wave)).
- A complete `engine_contract` in the fleet configuration.
- Pass `--fleet FILE` outside your fleet directory, and add `--target kubernetes` on Kubernetes. Check engine IDs first with `narwhal fleet status`. See [Commands and routes](index.md#commands-and-routes) and [Checking fleet state](state.md).

## Drain an engine

The primary drains one engine at a time. It refuses a single-engine drain if another engine is out of service (`draining`, `drained`, `deadline_exceeded`, `validating`, or `blocked`) or if the target is the last eligible engine.

1. Drain the target engine and wait for active requests to finish (replace `n1` with your engine ID):

    ```bash
    narwhal fleet drain n1 --wait
    ```

    On Kubernetes:

    ```bash
    narwhal fleet drain n1 --wait --target kubernetes
    ```

2. Check the printed outcome (`drain <engine> at <router>: <outcome>`). If the primary refuses the request, the line includes the refusal reason.

During a drain, the engine moves through these lifecycle states:

| State | Meaning | Readmission |
| --- | --- | --- |
| `draining` | The primary stops placing new requests on the engine while active requests finish. | Refused until `drained`. |
| `drained` | Active requests finished, and the engine stays out of placement. Wait for `ready_to_stop` before stopping its process. | Required to return the engine to placement. |
| `blocked` | The primary could not read process identity from the sidecar and returned HTTP 503. | Required once the sidecar responds. |

### Set the deadline

The primary allows 300 seconds for a drain by default. Pass `--deadline SECONDS` to set another limit, up to `86400` seconds:

```bash
narwhal fleet drain n1 --deadline 900 --wait
```

If active requests remain when the deadline expires, the primary marks the engine `deadline_exceeded` and records the remaining request count under `error` in `/narwhal/lifecycle`. The engine stays out of placement and moves to `drained` once its last request finishes.

### Wait for the drain

Without `--wait`, `drain` returns as soon as the primary accepts the request. With `--wait`, `drain` polls `/narwhal/lifecycle` once per second until the engine reaches `drained` or `deadline_exceeded`. Pass `--timeout SECONDS` to bound the total wait across SSH, Kubernetes, and `--target local` fleets (default `600`, or `--deadline + 120` when larger).

| Wait outcome | Exit status |
| --- | :---: |
| The engine reaches `drained` | `0` |
| The engine reaches `deadline_exceeded` | `3` |
| The wait ends in any other state, or no router holds the lease | `4` |

## Readmit the engine

Run `narwhal fleet readmit` to probe a `drained` or `blocked` engine and return it to placement:

```bash
narwhal fleet readmit n1
```

The primary moves the engine to `validating` and runs four readmission checks:

- Engine `/health` and process identity.
- Sidecar attestation against `engine_contract`, profile generation, and model.
- A one-token completion probe.
- Bidirectional KV handoffs with an active peer engine.

When all four checks pass, the engine enters `active` and receives new requests. An engine drained with `narwhal fleet drain` passes the process identity check whether it kept its pre-drain process or restarted.

If any check fails, the primary marks the engine `blocked`. `readmit` prints the failed checks and exits with status `1`. Fix the cause and run `narwhal fleet readmit` again (see [Engines](../troubleshooting/engines.md)).

## Check the result

Check that the engine reports `active` and `in placement`:

```bash
narwhal fleet status
```

When a run directory is present, `drain` and `readmit` append each action record to `fleet/actions.jsonl`. For the record schema, see [Command results and contract versions](../reference/files/command-results.md).
