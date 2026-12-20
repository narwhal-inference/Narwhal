---
description: Drain an engine out of placement with narwhal fleet drain, wait for active requests to finish, and return it with narwhal fleet readmit.
type: guide
---

# Draining and readmitting engines

`narwhal fleet drain` takes one engine out of placement. New requests go elsewhere. Requests already on the engine finish there. The engine stays out of placement until `narwhal fleet readmit` returns it.

For the complete option reference, see [`narwhal fleet`](../reference/cli/fleet.md). For the lifecycle states and the readmission checks, see [Engine lifecycle and membership](../concepts/engine-lifecycle.md). To restart the engine while it is drained, see [Restarting engines](restart-engines.md).

## Prerequisites

- The fleet runs with `recovery.engine_restart_policy` set to `individual`, which is the default. A router with the `whole_wave` policy refuses to drain a single engine. See [Restarting engines](restart-engines.md#restart-the-entire-fleet-under-whole_wave).
- The fleet has an engine contract. `narwhal deploy` writes one. Routers without a complete `engine_contract` refuse drains.
- Run commands from the fleet file's directory. See [Commands and routes](index.md#commands-and-routes). On Kubernetes, add `--target kubernetes`.
- Get engine IDs from `narwhal fleet status`. See [Checking fleet state](state.md).

## Drain an engine

The router drains one engine at a time. It refuses if another engine is draining, drained, past its deadline, validating, or blocked, or if the target is the last eligible engine. Drain and readmit one engine before draining the next.

This command drains `n1` and waits until it finishes:

```bash
narwhal fleet drain n1 --wait
```

The engine transitions through these states:

| State | Meaning | Readmission |
| --- | --- | --- |
| `draining` | No new requests go to the engine while active requests finish. | Refused. Wait for `drained`. |
| `drained` | Active requests finished. The engine stays out of placement. Wait for `ready_to_stop` before stopping it. | Required to return the engine to placement. |
| `blocked` | The router couldn't read the engine's process identity from its attestation sidecar. The drain returns HTTP 503. | Required once the sidecar responds. |

`drain` prints one line, in the form `drain <engine> at <router>: <outcome>`, with the reason when the router refused the request.

### Set the deadline

The router allows the engine 300 seconds to drain. `--deadline SECONDS` sets another limit, up to 86400 seconds:

```bash
narwhal fleet drain n1 --deadline 900 --wait
```

When the deadline passes while requests remain, the state is `deadline_exceeded`, and the engine's `error` in the lifecycle document reports how many requests remain. The router keeps the engine out of placement, and the state changes to `drained` once the last request ends.

### Wait for the drain

Without `--wait`, `drain` returns as soon as the router accepts the request. With `--wait`, it reads the lifecycle state every second until the engine is `drained` or `deadline_exceeded`. `--timeout SECONDS` limits the wait, and the default is 600 seconds.

| Result of the wait | Exit status |
| --- | :---: |
| The engine is `drained` | 0 |
| The engine is `deadline_exceeded` | 3 |
| The engine is in another state when the wait ends | 4 |

`--timeout` also limits each request to the router. `--wait` applies on SSH hosts. On Kubernetes, the fleet controller runs the drain request, so follow the drain with `narwhal fleet status --target kubernetes`.

## Readmit the engine

`readmit` asks the router to check the engine and return it to placement. The router accepts the request for an engine that is `drained` or `blocked`.

```bash
narwhal fleet readmit n1
```

The router moves the engine to `validating` and runs its readmission checks:

- Engine health and process identity.
- Attestation against the engine contract, profile generation, and model.
- A one-token completion.
- A KV handoff with a peer engine in each direction the engine serves.

When every check passes, the engine becomes `active` and accepts new requests.

An engine drained with `narwhal fleet drain` passes the process identity check whether it kept its pre-drain process or started a new one.

If a check fails, the router leaves the engine `blocked`, and `readmit` prints the failed checks and exits with status 1. Fix the cause and run `readmit` again. See [Engines](../troubleshooting/engines.md).

## Check the result

`narwhal fleet status` shows the engine as `active` and `in placement`, omitting it from `Differs from the fleet file:`.

```bash
narwhal fleet status
```

With a run directory, `drain` and `readmit` append each action to `fleet/actions.jsonl` in that directory. For its fields, see [Command results and contract versions](../reference/files/command-results.md).
