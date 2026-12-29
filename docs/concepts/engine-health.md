---
description: Classify leg failures, run health and inference verification, apply holds and probation, detect decode drift, and readmit engines.
type: concept
---

# Engine health

The router classifies each failed request leg to decide whether an engine stays eligible for placement. A separate check, [decode drift](#decode-drift), detects engines that keep finishing requests while decoding slower than profiled. See [Engine recovery](../reference/configuration/recovery.md) for settings and [Engines](../troubleshooting/engines.md) for recovery steps.

## States of an engine

The scheduler routes new requests only to available engines. In-flight requests continue running when an engine becomes unavailable, while the scheduler stops assigning new requests to it.

| State | Meaning | State field |
| --- | --- | --- |
| Ejected | The router removed the engine from placement until a readmission check passes. | `ejected` |
| On hold | The router keeps the engine out of placement for a set duration or until an inference probe passes. | `holds`, `quarantined` |
| Draining | An operator or restart drains the engine. | `draining` |
| Changing role | An engine-side role change or transfer refresh is in progress. | None |
| Unattested | With `engine_contract`, the router could not connect to the engine or check its process. The engine must attest again. | None |

Engines on probation stay eligible for placement at a higher placement cost. For drains and readmission checks, see [Engine lifecycle and membership](engine-lifecycle.md). For attestation, see [Engine attestation](attestation.md).

## Failure classes

The router counts consecutive failed request legs per engine and failure class. Until a streak reaches `recovery.eject_after`, the engine keeps taking placements unless a [timed hold](#holds) applies. At `recovery.eject_after`, the router runs the class's recovery action:

| Class | Failures | Action | New placements on the engine |
| --- | --- | --- | --- |
| `connection` | Connection refused, connection timeout, unreachable host, or DNS failure. | Eject | Stop until a readmission check passes. |
| `timeout` | Request timeout or unclassified error, such as a read or protocol error. | [Health verification](#health-verification) | Continue if `/health` responds. Otherwise eject and stop. |
| `overload` | HTTP 408 or 429 from the engine, or a decode leg missing its first-token deadline. | [Health verification](#health-verification) | Same as `timeout`. |
| `inference_status` | HTTP 401 or a 5xx response. The router does not [retry](admission.md#retries) status 401 or 5xx codes other than 500, 502, 503, and 504. | [Inference verification](#inference-verification) | Stop immediately under hold until the inference probe passes. Eject if the probe fails. |
| `kv_handoff` | Prefill response missing KV handoff parameters. | [Inference verification](#inference-verification) | Same as `inference_status`. |
| `stream` | Decode stream stalled or ended without its expected terminator. | [Inference verification](#inference-verification) | Same as `inference_status`. |

With `engine_contract` in the fleet file, a single refused or failed connection pauses placements on that engine until it re-attests. Connection timeouts only increment the `connection` streak.

!!! note "A first-token timeout does not eject the engine"

    Missing the first-token limit (which includes KV transfer time) counts as `overload` and never starts a timed hold. While `/health` responds, the scheduler keeps routing to the engine and records a risk event for the role controller. See [KV handoff](kv-handoff.md#first-token-limit) and [Role control](role-control.md#demand-evidence).

    Single-leg requests served by a prefill engine alone are the exception. Missing `serving.prefill_timeout_s` counts as `timeout`, records no risk event, and can start a timed hold.

Three error types do not increment failure streaks:

- Router connection-pool timeouts (`local_pool`).
- File-descriptor or memory exhaustion on the router, which leaves trust unchanged and keeps unattested engines out of placement until attestation passes.
- Client 4xx responses other than 401, 408, and 429.

Successful legs clear related streaks. A prefill leg clears `connection`, `inference_status`, and `kv_handoff`. A decode leg or single-leg prefill request clears `connection`, `inference_status`, and `stream`. A `/health` response clears `connection`, `timeout`, `overload`, and liveness misses.

## Verification

### Health verification

The router calls the engine's `/health` route once. If `/health` responds, the router clears the engine's failure streaks. Otherwise, the router ejects the engine with cause `health_probe`.

### Inference verification

The router places an `inference` hold on the suspect engine and runs a one-token test request. If the suspect is changing roles, the router waits for the switch to finish before probing.

- Under router-assigned roles, after a stream failure, the router pairs the suspect with that request's prefill engine, then another available prefill engine. If neither pair finishes, or after any other failure class, the suspect runs both legs itself.
- Under engine-held roles, the router pairs a suspect decode engine with an available prefill engine. After a stream failure, it tries that request's prefill engine first. It pairs a suspect prefill engine with an available decode engine.

The router handles probe results under four rules:

- If both legs succeed, the router clears the failure streaks and returns the engine to placement.
- If the suspect fails, the router ejects it with cause `inference_probe`.
- If the peer fails, the router retries with the next available peer.
- If no peer is available for an engine-held role, or the probe cannot run, the engine stays on hold and retries every `controller.monitor_interval_s * recovery.readmit_every`.

The router records each probe result in the journal as an `engine_probe` event.

## Holds

A hold keeps an engine out of placement without ejecting it:

- `inference` holds an inference suspect until its inference probe passes.
- `timed` holds an engine for `recovery.failure_quarantine_s` after a failed leg attributed to it. The default `0` disables timed holds.

A timed hold ends when its duration expires or the engine passes a liveness sweep. Any hold ends when the router ejects or drains the engine.

## Liveness sweep

Every `controller.monitor_interval_s * recovery.liveness_every`, the router calls `/health` on every engine that is not ejected or draining. Missing `recovery.liveness_misses` consecutive sweeps ejects the engine with cause `liveness`. If a sweep cannot get a connection from the router's pool, the router records neither a response nor a miss.

Setting `recovery.liveness_every` to `0` disables silence ejections. Fleets with `engine_contract` set still sweep every 10 intervals to re-check process identity (see [Engine attestation](attestation.md)).

## Decode drift

The drift tracker detects decode engines that keep completing requests while generating tokens slower than profiled. On each monitoring pass, the tracker computes one residual per decode engine:

```text
residual = observed token interval / token interval that the profile predicts for the resident load
```

If an engine runs prefill concurrently, the tracker skips the sample, resets the window, and zeros the engine's consecutive band counts.

Every `recovery.health.window_s`, the tracker closes each engine's window. The tracker skips windows with fewer than `recovery.health.min_samples` residuals and scores all other windows by their mean residual.

Each engine keeps a moving-average baseline of its healthy window scores. A window crosses the drift limit when its score exceeds:

```text
limit = recovery.health.drift_band * max(baseline, 1.0)
```

The tracker suppresses fleet-wide slowdowns when at least three engines report scored windows and at least half of the peers also cross their limits. During a fleet-wide slowdown, a window counts as over-limit only if its score exceeds `recovery.health.relative_band` times the peer median. Set `relative_band` to `0` to disable this guard.

Consecutive over-limit windows escalate from probation to ejection:

- After `recovery.health.probation_windows` consecutive over-limit windows, the engine enters probation. The scheduler adds `recovery.health.probation_penalty_s` to its placement cost so peers take requests first.
- After `recovery.health.evict_windows` consecutive over-limit windows, the router ejects the engine with cause `drift`.
- Probation clears after `recovery.health.recovery_windows` consecutive within-limit windows, or once the engine switches to prefill and finishes its remaining decode streams.

`GET /narwhal/state` lists probationary engines under `probation` and reports scored and undersampled window counts under `health`.

## The last engine of a role

If no other available engine covers a role, the router does not hold that engine or eject it for a failed probe or drift. Instead, the router keeps the engine in placement and logs that it stays in service. If an ejection or drain leaves a held engine as the sole engine for its role, the router lifts the hold with cause `uncovered`.

Connection failures, liveness misses, process identity mismatches, profile generation mismatches, and failed role changes bypass this safeguard and eject even the last engine. The router also stops routing to the last engine if it becomes unattested.

In-flight requests on an ejected engine run until they finish or time out. SGLang engines must be idle before switching roles. If requests awaiting a first token block an urgent role switch on an ejected engine, the router cancels them and applies normal [retry rules](admission.md#retries).

## Readmission

Every `controller.monitor_interval_s * recovery.readmit_every`, the router probes `/health` on each ejected engine:

- Without `engine_contract`, a `/health` response readmits the engine, after an inference probe if the engine was an inference suspect.
- With `engine_contract`, responses from both `/health` and the attestation sidecar start readmission validation (see [Engine lifecycle and membership](engine-lifecycle.md#automatic-recovery)).

Under `recovery.engine_restart_policy: whole_wave`, any ejection blocks the fleet until every engine restarts (see [Restarting engines](../operate/restart-engines.md)).

## What the operator observes

- `GET /narwhal/state` reports engine availability under `ejected`, `holds`, `probation`, and `health`. `breaker` reports failure streaks, active verifications, and ejection, hold, probe, and readmission counts by cause. See [State route](../reference/http-api/state.md).
- The journal records `engine_ejected`, `engine_hold_started`, `engine_hold_ended`, `engine_readmitted`, and `engine_probe` events. See [Request journal](../reference/files/journal.md).
- For Prometheus metrics, see [Engine and runtime metrics](../reference/telemetry/engine-metrics.md).
- For CLI inspection, see [Checking fleet state](../operate/state.md).
