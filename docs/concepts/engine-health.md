---
description: Classify leg failures, run health and inference verification, apply holds and probation, detect decode drift, and readmit engines.
type: concept
---

# Engine health

The router classifies each failed request leg to decide whether an engine stays eligible for placement. A separate check, [decode drift](#decode-drift), catches engines that stay up while slowing down. See [Engine recovery](../reference/configuration/recovery.md) for settings and [Engines](../troubleshooting/engines.md) for recovery steps.

## States of an engine

The scheduler routes new requests only to available engines. An engine is unavailable in any of these states:

| State | Meaning | State field |
| --- | --- | --- |
| Ejected | The router removed the engine from placement until a readmission check passes. | `ejected` |
| On hold | The router keeps the engine out of placement for a set time or until an inference probe passes. | `holds`, `quarantined` |
| Draining | An operator or a restart drains the engine. | `draining` |
| Changing role | An engine-side role change or transfer refresh is in progress. | None |
| Unattested | With `engine_contract`, the router couldn't connect to the engine or verify its process. The engine must attest again. | None |

Engines on probation remain eligible for placement but have a higher placement cost. For draining and readmission checks, see [Engine lifecycle and membership](engine-lifecycle.md). For attestation, see [Engine attestation](attestation.md).

When an engine becomes unavailable, existing requests continue running, but the scheduler stops assigning new requests to it.

## Failure classes

Each failed request leg counts against its engine under one failure class. The router tracks consecutive failures per engine and class. Until a streak hits `recovery.eject_after`, the engine keeps accepting placements (unless a [timed hold](#holds) applies). At `recovery.eject_after`, the class triggers its recovery action:

| Class | Failures | Action | New placements on the engine |
| --- | --- | --- | --- |
| `connection` | Connection refused, connection timeout, unreachable host, or DNS failure. | Eject | Stop until a readmission check passes. |
| `timeout` | Request timeout or unclassified error, such as a read or protocol error. | [Health verification](#health-verification) | Continue if `/health` responds. Otherwise eject and stop. |
| `overload` | HTTP 408 or 429 from the engine, or a decode leg missing its first-token deadline. | [Health verification](#health-verification) | Same as `timeout`. |
| `inference_status` | HTTP 401 or a 5xx response. Status 401 and 5xx codes other than 500, 502, 503, and 504 aren't [retried](admission.md#retries). | [Inference verification](#inference-verification) | Stop immediately under hold until the inference probe passes. A failed probe ejects the engine. |
| `kv_handoff` | Prefill response missing KV handoff parameters. | [Inference verification](#inference-verification) | Same as `inference_status`. |
| `stream` | Decode stream stalled or ended without its expected terminator. | [Inference verification](#inference-verification) | Same as `inference_status`. |

With `engine_contract` configured, a single refused or failed connection pauses placements until the engine re-attests. Connection timeouts only increment the streak.

!!! note "A first-token timeout does not eject the engine"

    Missing the first-token limit (which includes KV transfer time) counts as `overload` and never triggers a timed hold. While `/health` passes, the scheduler keeps sending traffic to the engine and records a risk event for the role controller. See [KV handoff](kv-handoff.md#first-token-limit) and [Role control](role-control.md#demand-evidence).

    Single-leg requests served by the prefill engine alone are the exception. Missing `serving.prefill_timeout_s` counts as `timeout` instead of `overload` or a risk event, and can trigger a timed hold.

Three error types don't affect health streaks:

- **Router connection-pool timeouts** (`local_pool`).
- **Router local-resource errors** (file-descriptor or memory exhaustion): the router preserves trust and retries later, keeping unattested engines out of placement until attestation passes.
- **Client 4xx responses** other than 401, 408, and 429.

Successes clear related streaks. A prefill leg clears `connection`, `inference_status`, and `kv_handoff`. A decode leg (or single-leg prefill call) clears `connection`, `inference_status`, and `stream`. A `/health` response clears `connection`, `timeout`, `overload`, and liveness misses.

## Verification

### Health verification

The router calls the engine's health route once. If it responds, the router clears the failure streaks. Otherwise, it ejects the engine with cause `health_probe`.

### Inference verification

When inference verification fires, the router pauses new traffic to the suspect engine and sends a one-token test request through a prefill-decode pair:

- **Router-assigned roles:** After a decode stream failure, the router tests the suspect with that request's prefill engine, then one other available prefill engine. If neither finishes (or after any other failure), the suspect runs both legs itself.
- **Engine-held roles:** Suspect decode engines test with an available prefill engine (trying the failed request's prefill engine first after a stream failure). Suspect prefill engines test with available decode engines.

If the engine is mid-role-switch, the router waits for the switch to finish before probing.

- If both legs succeed, the router clears the streaks and returns the engine to placement.
- If the suspect fails, the router ejects it with cause `inference_probe`.
- If the peer fails, the router tries the next available peer.
- If an engine-held-role engine has no available peer (or probing can't run), it stays on hold and retries every `controller.monitor_interval_s * recovery.readmit_every`.

The router records each outcome in the journal as an `engine_probe` event.

## Holds

A hold temporarily removes an engine from placement without ejecting it:

- **`inference`**: Triggered for inference suspects. Lasts until the inference probe passes.
- **`timed`**: Lasts `recovery.failure_quarantine_s` after a failed leg attributed to the engine. Default `0` disables timed holds.

Timed holds expire when their duration elapses or when the engine passes a liveness sweep. Any hold also ends when the engine is ejected or drained.

## Liveness sweep

Liveness sweeps catch silent or dead engines even without traffic. Every `controller.monitor_interval_s * recovery.liveness_every`, the router calls `/health` on every engine that isn't ejected or draining. Missing `recovery.liveness_misses` consecutive sweeps ejects the engine with cause `liveness`. Probes that couldn't get a connection from the router's pool count as neither a response nor a miss.

Setting `recovery.liveness_every` to `0` disables silence ejections. Fleets with an engine contract still sweep every 10 intervals to re-check process identity. See [Engine attestation](attestation.md).

## Decode drift

An engine can keep completing requests while decoding slower than profiled. The drift tracker detects those slowdowns.

On each monitoring pass, the tracker computes one residual per decoding engine:

```text
residual = observed token interval / token interval that the profile predicts for the resident load
```

If an engine runs prefill concurrently, the tracker skips recording a residual, resets its window, and zeros its consecutive band counts.

Every `recovery.health.window_s`, the tracker closes each engine's window. Windows with fewer than `recovery.health.min_samples` residuals aren't scored. Otherwise, the window score is the mean residual.

Each engine keeps a baseline moving average of healthy window scores. A window crosses the drift limit when its score exceeds:

```text
limit = recovery.health.drift_band * max(baseline, 1.0)
```

To avoid ejecting single engines during a fleet-wide slowdown, if at least three engines have scored windows and half or more of the other engines also cross their band, the window is ignored. It counts again only when the engine's score exceeds `recovery.health.relative_band` times the median of the others (set `relative_band` to `0` to disable this fleet-wide guard).

Consecutive over-limit windows escalate from probation to ejection:

- After `recovery.health.probation_windows` consecutive windows over the limit, the engine enters probation. The scheduler adds `recovery.health.probation_penalty_s` to its placement cost so peers take traffic first.
- After `recovery.health.evict_windows` consecutive windows over the limit, the router ejects it with cause `drift`.
- Probation clears after `recovery.health.recovery_windows` consecutive within-limit windows, or once the engine finishes its last decode stream after switching to prefill.

In `/narwhal/state`, `probation` lists engines on probation and `health` reports scored and undersampled window counts per engine.

## The last engine of a role

The router refuses to hold an engine, eject it for a failed probe, or eject it for drift if no other available engine can cover its role, logging that it stays in service. If an ejection or drain leaves a held engine as the sole engine for its role, the router lifts its hold with cause `uncovered`.

That safeguard doesn't apply to connection failures, liveness misses, process identity mismatches, profile generation mismatches, or failed role changes. Those eject even the last engine in a role. The router also stops sending requests to the last engine if it becomes unattested.

In-flight requests on an ejected engine finish or time out. Because SGLang requires engines to be idle before switching roles, the router cancels requests awaiting their first token on an ejected engine when they block an urgent role switch, retrying them under normal [retry rules](admission.md#retries).

## Readmission

Every `controller.monitor_interval_s * recovery.readmit_every`, the router probes `/health` on every ejected engine.

- Without an engine contract, a `/health` response readmits the engine (inference suspects must also pass the inference probe).
- With an engine contract, responses from both `/health` and the attestation sidecar kick off readmission validation. See [Engine lifecycle and membership](engine-lifecycle.md).

With `recovery.engine_restart_policy: whole_wave`, any ejection blocks the entire fleet until every engine restarts. See [Restarting engines](../operate/restart-engines.md).

## What the operator observes

- In `GET /narwhal/state`, `ejected`, `holds`, `probation`, and `health` show each engine's status. `breaker` reports failure streaks, running verifications, and ejection, hold, probe, and readmission counts by cause. See [State route](../reference/http-api/state.md).
- The journal logs `engine_ejected`, `engine_hold_started`, `engine_hold_ended`, `engine_readmitted`, and `engine_probe` events. See [Request journal](../reference/files/journal.md).
- For Prometheus metrics, see [Engine and runtime metrics](../reference/telemetry/engine-metrics.md).
- For CLI inspection, see [Checking fleet state](../operate/state.md).
