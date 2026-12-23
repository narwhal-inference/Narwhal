---
description: Enforce in-flight limits, saturation guards, admission queues, predictive SLO refusals, request deadlines, and retry budgets.
type: concept
---

# Admission and retries

Before dispatching a request, the router runs an ordered set of checks that can reject it or queue it for a seat. If a dispatched attempt fails, separate retry rules decide whether to try again. For settings, see [Serving](../reference/configuration/serving.md). For status codes and error bodies, see [Completion routes](../reference/http-api/completions.md).

## Order of the checks

Every request passes through these checks in order. The last column links to recovery steps for each response.

| Check | Response | Journal `terminal` and `reason` | Troubleshooting |
| --- | --- | --- | --- |
| In-flight limit at ingress | HTTP 429 `server_overloaded_error` | `rejected`, `inflight_limit` | [In-flight limit](../troubleshooting/requests.md#http-429-with-router-in-flight-limit-reached) |
| Router saturation | HTTP 429 `server_overloaded_error` | `rejected`, `saturated` | [Saturation](../troubleshooting/requests.md#http-429-with-router-saturated) |
| Router readiness | HTTP 503 | `rejected`, `not_ready` | [Router not ready](../troubleshooting/requests.md#http-503-with-router-is-not-ready) |
| Admission seat | HTTP 429 `server_overloaded_error` or HTTP 504 `queue_expired` | `rejected`, `inflight_limit` or `expired`, `queue_timeout` | [In-flight limit](../troubleshooting/requests.md#http-429-with-router-in-flight-limit-reached), [HTTP 504](../troubleshooting/requests.md#http-504) |
| Prefill seat | HTTP 504 `expired` | `expired`, `queue_timeout` | [HTTP 504](../troubleshooting/requests.md#http-504) |
| Predictive admission | HTTP 429 `server_overloaded_error` or HTTP 400 `invalid_request_error` | `refused`, the cause | [Projected TTFT](../troubleshooting/requests.md#http-429-with-a-projected-ttft) |
| Request deadline | HTTP 504 `request_expired` | `expired`, `deadline` | [HTTP 504](../troubleshooting/requests.md#http-504) |

## Waiting and retrying

Before dispatch, a request may wait for an admission seat and then a prefill seat. `serving.queue_capacity` enables these queues, and both waits share `serving.queue_timeout_s`.

After an engine attempt fails, the router checks the [retry conditions](#retries) and shared [retry budget](#retry-budget). It spends a credit when it dispatches the next attempt. The client may resubmit a request the router refused before dispatch.

## In-flight limit

The router accepts at most a fixed number of concurrent requests, controlled by `--max-concurrent` on `narwhal-serve` (falling back to `serving.max_connections` when unset). Each admitted request holds one admission seat until completion.

Ingress counts every completion request in the router, whether admitted or queued, and rejects new arrivals once that count reaches the limit plus `serving.queue_capacity`.

## Saturation

Every 50 ms, the router measures event-loop lag. Once it collects 8 samples over the last 2 s, it also tracks the median request-sizing duration. If either metric reaches a quarter of `slo.ttft_s`, the router marks itself saturated and rejects new requests at ingress.

In `/narwhal/state`, `admission.loop_lag_s`, `admission.sizing_delay_s`, and `admission.saturation_threshold_s` report both metrics and the threshold.

## Admission queue

When every admission seat is busy, new requests wait in the admission queue if `serving.queue_capacity` is above zero. Otherwise, the router rejects them immediately.

The queue grants seats in arrival order. A queued request leaves without a seat in four cases:

- The queue already holds `serving.queue_capacity` requests on arrival, so the router rejects it.
- Wait time exceeds `serving.queue_timeout_s`, returning HTTP 504 with `queue_expired`. The same limit governs prefill-seat waits, returning error type `expired` and message `Request deadline expired`.
- The request reaches its deadline.
- In `predictive` mode, the request fails an admission check while waiting and gets refused.

## Predictive admission

`serving.admission` selects the mode. In `predictive` mode, the router refuses requests projected to miss the SLO. `open` disables that predictive refusal. Queue and capacity limits still apply. The router checks a request while it waits for an admission seat or a prefill seat, and again after the scheduler chooses a prefill engine, before prefill starts.

### TTFT check

The router projects the time to first token of the request on the chosen prefill engine:

```text
projected TTFT = time since arrival + max(prefill price, decode wait) + mean handoff delay of the decode engines
```

When the prefill engine serves a request alone, the router projects TTFT as elapsed wait time plus the engine's estimated prefill cost. See [Sequential connectors](kv-handoff.md#sequential-connectors).

Prefill cost and decode wait reuse the projection from [Placement](placement.md#projected-first-token). The router measures handoff delay from the end of prefill to the first decoded token, excluding three cases from the mean:

- Handoffs where the decode engine ran lent prefill for other requests. The decode wait already accounts for that prefill, and the engine can transfer KV while it runs.
- Handoffs on a leg with a projected slot wait whose first token arrives past the calibrated [first-token limit](kv-handoff.md#first-token-limit). The decode checks account for that slot wait separately.
- An engine's first handoff after joining the fleet or switching to decode, plus any overlapping handoffs, because that first transfer can take several seconds longer than steady-state handoffs.

The router refuses the request when the projection exceeds the budget:

```text
budget = slo.ttft_s * (1 + serving.admission_margin)
```

The router records one of three refusal causes:

- **`prompt`**: The prompt exceeds the TTFT budget on every live prefill engine, even using each engine's [corrected prefill estimate](placement.md#prefill-correction).
- **`queue`**: The prompt fits, but queued work ahead of it pushes projected TTFT over budget.
- **`aggregate_unpriced`**: No engine holds the prefill role, every candidate carries decode work, and the profile doesn't include a prefill estimate for that mixed state.

### Decode checks

Next, the router projects when each resident decode stream finishes and when each prefilling request will need a decode slot. Each projection includes any remaining post-prefill KV handoff delay plus remaining token generation. On SGLang, if any decode engine has a fresh path from the chosen prefill engine, the router excludes candidates with a [stale handoff path](kv-handoff.md#stale-handoff-paths).

The router skips decode checks for single-leg requests served by the prefill engine alone, and whenever any projected decode engine omits a request limit from its profile. Otherwise, it can refuse a request for three causes:

- **`slot_wait`**: Every decode slot will be occupied when prefill finishes, and waiting for one pushes projected TTFT past the budget. The router adds headroom equal to the 99th percentile of recent slot-wait lateness over the last 60 s (once 16 samples exist), capped at half of `slo.ttft_s`.
- **`kv_capacity`**: Combined KV tokens for overlapping streams exceed the engines' decode token limits.
- **`tpot`**: No decode engine can keep its streams within `slo.tpot_s` once the request begins decoding, even though an idle engine could.

A `slot_wait` refusal is also a signal for the role controller. See [Role control](role-control.md#decode-slot-wait).

On a sequential connector, when admission expects a request to wait for a decode slot, the router extends the decode leg's first-token limit to cover that wait up to the request's TTFT deadline. See [First token limit](kv-handoff.md#first-token-limit).

### Refusal response

Temporary refusals return HTTP 429 (`server_overloaded_error`). For a `queue` refusal, the message reports the projected TTFT and budget, and `retry-after` equals the overage minus elapsed wait time, rounded up to at least 1 second. For a `prompt` refusal, the message reports the prompt's shortest solo prefill time (`cheapest_own_prefill`) and the budget. All other 429 messages state only that engines are busy with decode work and set `retry-after: 1`. Check `reason` in the journal row to see which check failed.

If a prompt is too long to fit within the TTFT budget on any engine in the fleet, the router returns HTTP 400 (`invalid_request_error`). Shorten the prompt or raise `slo.ttft_s`.

Each request's journal row records the terms of the projection in `admission_price`.

## Request deadline

Each request expires `serving.request_timeout_s` after arrival. That deadline caps every wait and engine call. A request that hits the deadline before producing output returns HTTP 504 with `request_expired`.

## Retries

An attempt consists of one prefill leg and one decode leg, or a single call when the prefill engine serves the request alone. After a failed attempt, the router retries only when all of these hold:

- The router already dispatched the attempt to an engine.
- No output has reached the client yet. Streaming requests stop retrying after the first relayed event.
- Total attempts so far are below `serving.max_attempts`.
- The failure is transient: a network error, timeout, protocol error, HTTP status 408, 429, 500, 502, 503, or 504 from an engine, or an expired KV handoff. Timeouts from the router's own connection pool are not transient.
- The backoff finishes before the request deadline.
- At least one retry-budget credit remains.

Backoff before attempt `n + 1` picks a random delay between zero and this bound:

```text
bound = min(serving.retry_cap_s, serving.retry_base_s * 2 ^ (n - 1))
```

Retries place each leg fresh and exclude engines implicated in earlier failures:

- **Leg failure:** skip that engine for the same leg.
- **Unreachable engine or dropped connection:** skip that engine for both legs.
- **Decode failure after connecting, before any output:** also skip that attempt's prefill engine for prefill.

If no eligible engine remains for a leg, the router returns HTTP 503 `backend_unavailable`.

In `predictive` mode, retries skip the TTFT check and run only decode checks (or skip decode checks too for single-leg requests). Seat-wait extensions still cap at the original TTFT deadline. If the retry starts its decode leg past that deadline, the router enforces only the calibrated limit.

### Retry budget

All requests share a retry pool capped at `serving.retry_budget`. Each dispatched retry spends one credit. Once a request starts streaming output or completes a buffered response, the router restores `serving.retry_replenish` credits once for that request, up to the cap. When failures drain the pool, the next retryable request fails with `shared_budget`.

Each failed attempt appends an entry to `attempt_failures` in the request's journal row. Its `retry_reason` is `allowed` or the blocking condition: `not_dispatched`, `output_started`, `attempt_limit`, `non_transient`, `original_deadline`, or `shared_budget`.

## What the operator observes

- In `GET /narwhal/state`, `admission` reports seats in use, the seat limit, queue length, and rejected/refused counts. `serving` reports attempts, retry credits, and denied retries, and `outcome_reasons` breaks down counts by reason. See [State route](../reference/http-api/state.md).
- For refusal, outcome, and queue-wait metrics, see [Traffic metrics](../reference/telemetry/traffic-metrics.md).
- To troubleshoot HTTP 429 or 503 responses, see [Requests and latency](../troubleshooting/requests.md). For unretried failures, see [Failed attempts are not retried](../troubleshooting/requests.md#failed-attempts-are-not-retried).
