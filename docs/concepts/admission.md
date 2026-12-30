---
description: Enforce in-flight limits, saturation guards, admission queues, predictive SLO refusals, request deadlines, and retry budgets.
type: concept
---

# Admission and retries

Before dispatching a request, the router runs an ordered sequence of checks that can queue, reject, or refuse it. Clients may resubmit any request rejected or refused before dispatch. Once dispatched, failed engine attempts follow separate retry rules and share a fleet retry budget. See [Serving](../reference/configuration/serving.md) for settings and [Completion routes](../reference/http-api/completions.md) for HTTP status codes and error bodies.

<a id="order-of-the-checks"></a>

## Check order

Every completion request passes through these checks in order:

| Check | Response | Journal `terminal` and `reason` | Troubleshooting |
| --- | --- | --- | --- |
| In-flight limit at ingress | HTTP 429 `server_overloaded_error` | `rejected`, `inflight_limit` | [In-flight limit](../troubleshooting/requests.md#http-429-with-router-in-flight-limit-reached) |
| Router saturation | HTTP 429 `server_overloaded_error` | `rejected`, `saturated` | [Saturation](../troubleshooting/requests.md#http-429-with-router-saturated) |
| Router readiness | HTTP 503 | `rejected`, `not_ready` | [Router not ready](../troubleshooting/requests.md#http-503-with-router-is-not-ready) |
| Admission seat | HTTP 429 `server_overloaded_error` or HTTP 504 `queue_expired` | `rejected`, `inflight_limit` or `expired`, `queue_timeout` | [In-flight limit](../troubleshooting/requests.md#http-429-with-router-in-flight-limit-reached), [HTTP 504](../troubleshooting/requests.md#http-504) |
| Prefill seat | HTTP 504 `expired` | `expired`, `queue_timeout` | [HTTP 504](../troubleshooting/requests.md#http-504) |
| Predictive admission | HTTP 429 `server_overloaded_error` or HTTP 400 `invalid_request_error` | `refused`, the cause | [Projected TTFT](../troubleshooting/requests.md#http-429-with-a-projected-ttft) |
| Request deadline | HTTP 504 `request_expired` | `expired`, `deadline` | [HTTP 504](../troubleshooting/requests.md#http-504) |

<a id="waiting-and-retrying"></a>

## In-flight limit

`--max-concurrent` on `narwhal-serve` caps concurrent admitted requests (or `serving.max_connections` when `--max-concurrent` is unset). Each admitted request holds one admission seat until completion.

Ingress counts every admitted and queued completion request in the router. Once that total reaches the seat limit plus total queue capacity, ingress rejects new arrivals with HTTP 429. Non-`P0` traffic cannot consume `P0`'s reserved `serving.queue_capacity` slots.

## Saturation

The router samples event-loop lag every 50 ms. Once it collects 8 samples over the last 2 s, it also tracks median request-sizing duration. If either metric reaches one quarter of `slo.ttft_s`, the router marks itself saturated and rejects new requests at ingress.

In `GET /narwhal/state`, `admission.loop_lag_s`, `admission.sizing_delay_s`, and `admission.saturation_threshold_s` report both metrics and the threshold.

## Admission queue

When all admission seats are busy and `serving.queue_capacity` is `0`, the router rejects new arrivals immediately. When `serving.queue_capacity` is above `0`, arrivals wait in order for an admission seat and then a prefill seat. Both waits share `serving.queue_timeout_s`.

A queued request leaves without dispatching in three cases:

- Wait time exceeds `serving.queue_timeout_s`, so the router returns HTTP 504 (`queue_expired` for an admission seat, or `expired` with `Request deadline expired` for a prefill seat).
- The request reaches its overall request deadline.
- In `predictive` mode, the request fails an admission check while waiting, so the router refuses it.

### Priority classes

The router supports three priority classes: `P0` for primary SLO traffic, `P1` for secondary traffic, and `P2` for background work. Untagged requests always default to `P0`.

Configure `serving.priority_header` or `serving.priority_auth_env` to enable priority tagging. The router reads `P0`, `P1`, or `P2` from the configured lowercase HTTP header or the `narwhal_priority` body field, and strips `narwhal_priority` before forwarding requests to engines. When `serving.priority_auth_env` is set, the router verifies Bearer credentials against a shared secret or a JSON token-to-priority map. Authenticated callers can downgrade priority below their credential class, and can never upgrade above it.

The router enforces isolation across priority queues and admission checks:

- Admission and seat queues serve `P0` before `P1`, and `P1` before `P2`, in arrival order within each class.
- The router caps `P1` and `P2` waiters at `p1_queue_capacity` and `p2_queue_capacity` so they never consume `P0` queue slots.
- When pool load exceeds `p1_max_pressure` or `p2_max_pressure`, the router queues lower-priority requests or returns HTTP 429 (`server_overloaded_error`) with `reason: "priority_pressure"`.
- The router holds `P2` requests while any `P0` waiter is queued and excludes `P2` from urgent role-switch alarms.

The router also protects `P0` prefix caches and decode seats during contention:

- The router attaches a `cache_salt` namespace to unsalted `P2` requests on vLLM and SGLang.
- Setting `backfill: true` on one or more fleet engines confines `P2` prefill strictly to those engines.
- Under `P0` decode seat pressure or urgent demand, the router preempts active `P2` decode streams to free seats.
- The router aborts each preempted upstream stream immediately without penalizing engine health or circuit breakers.
- Preempted streams finish with `finish_reason: "preempted"`, `narwhal_resume` metadata, and journal `outcome: "preempted"`.

## Predictive admission

`serving.admission` selects the mode. `predictive` refuses requests projected to miss the SLO, while `open` disables predictive refusals and enforces only capacity and queue limits. In `predictive` mode, the router checks requests while they wait for an admission or prefill seat, and again after prefill placement before prefill starts.

### TTFT check

The router compares the chosen prefill engine's [projected first token](placement.md#projected-first-token) against the admission budget:

```text
budget = slo.ttft_s * (1 + serving.admission_margin)
```

Single-leg requests served by the prefill engine alone omit decode wait and handoff delay (see [Sequential connectors](kv-handoff.md#sequential-connectors)). For two-leg requests, the projection adds the decode pool's mean handoff delay, measured from prefill completion to the first decoded token. The router excludes three cases from that mean:

- Handoffs where the decode engine ran lent prefill for other requests. Decode wait already covers that prefill, and KV transfer can overlap with it.
- Handoffs on legs with a projected slot wait whose first token arrived past the calibrated [first-token limit](kv-handoff.md#first-token-limit). Decode checks account for slot wait separately.
- An engine's first handoff after joining the fleet or switching to decode, plus any overlapping handoffs. That initial transfer can take several seconds longer than steady-state handoffs.

When projected TTFT exceeds `budget`, the router refuses the request under one of three causes:

| Cause | Condition |
| --- | --- |
| `prompt` | The prompt alone exceeds `budget` on every live prefill engine, even under each engine's [corrected prefill estimate](placement.md#prefill-correction). |
| `queue` | The prompt fits on its own, but work queued ahead of it pushes projected TTFT past `budget`. |
| `aggregate_unpriced` | No engine holds the prefill role, every candidate carries decode work, and profiles omit a prefill estimate for that mixed state. |

### Decode checks

Next, the router estimates when active decode requests finish and when in-flight prefills need decode slots. Each estimate includes remaining post-prefill KV handoff delay and token generation time. On SGLang, when any decode engine has a fresh path from the chosen prefill engine, the router skips candidates with a [stale handoff path](kv-handoff.md#stale-handoff-paths).

The router skips decode checks for single-leg requests and whenever any projected decode engine's profile omits a request limit. Otherwise, it refuses the request under three causes:

| Cause | Condition |
| --- | --- |
| `slot_wait` | Every decode slot will be busy when prefill finishes, and waiting pushes projected TTFT past `budget`. Once 16 samples exist over the last 60 s, the router adds p99 slot-wait lateness as headroom, capped at `0.5 * slo.ttft_s`. |
| `kv_capacity` | Combined KV tokens across overlapping streams exceed the decode engines' token limits. |
| `tpot` | Adding the request pushes every decode engine past `slo.tpot_s`, even though an idle engine could meet `slo.tpot_s`. |

Each `slot_wait` refusal also signals the role controller (see [Role control](role-control.md#decode-slot-wait)).

On sequential connectors, admission may admit a request expected to wait for a decode slot. The router then extends the decode leg's [first-token limit](kv-handoff.md#first-token-limit) to cover that wait, capped at the request's TTFT deadline.

### Refusal response

Temporary refusals return HTTP 429 (`server_overloaded_error`). A `queue` refusal reports projected TTFT and `budget`, setting `retry-after` to the overage minus elapsed wait time (rounded up to at least `1` second). A `prompt` refusal reports the prompt's shortest solo prefill time (`cheapest_own_prefill`) and `budget`. All other 429 messages report that engines are busy with decode work and set `retry-after: 1`. Check `reason` in the journal row for the failed check and `admission_price` for the projection terms.

If a prompt cannot fit within the TTFT budget on any engine in the fleet, the router returns HTTP 400 (`invalid_request_error`). Shorten the prompt or raise `slo.ttft_s`.

## Request deadline

Each request expires `serving.request_timeout_s` after arrival. That deadline caps every wait and engine call. A request hitting the deadline before producing output returns HTTP 504 with `request_expired`.

## Retries

An attempt consists of one prefill leg and one decode leg, or one call for single-leg requests. After a failed attempt, the router retries only when all six conditions hold:

- The router already dispatched the attempt to an engine.
- The router sent no output to the client yet (streaming requests stop retrying after the first relayed event).
- Total attempts so far sit below `serving.max_attempts`.
- The failure is transient. Transient failures cover engine HTTP 408, 429, 500, 502, 503, or 504 responses, network or protocol errors, engine timeouts, and expired KV handoffs. Timeouts from the router's own connection pool are not transient.
- Backoff finishes before the request deadline.
- At least one retry-budget credit remains.

Backoff before attempt `n + 1` picks a uniform random delay between `0` and `bound`:

```text
bound = min(serving.retry_cap_s, serving.retry_base_s * 2 ^ (n - 1))
```

Each retry places legs fresh and skips engines implicated in earlier failures of the same request:

- After a leg failure, the scheduler skips that engine for the same leg.
- After an unreachable engine or dropped connection, the scheduler skips that engine for both legs.
- After a decode failure post-connect and pre-output, the scheduler also skips that attempt's prefill engine for prefill.

If no eligible engine remains for a leg, the router returns HTTP 503 `backend_unavailable`.

In `predictive` mode, retries skip the TTFT check and run only decode checks (or skip both for single-leg requests). Seat-wait extensions still cap at the original TTFT deadline. If a retry starts its decode leg past that deadline, the router enforces only the calibrated limit.

### Retry budget

All requests share one retry pool capped at `serving.retry_budget`. Each dispatched retry spends one credit. Once a request starts streaming output or finishes a buffered reply, the router restores `serving.retry_replenish` credits once for that request, up to the cap. When failures empty the pool, the next retryable failure stops with `shared_budget`.

Each failed attempt appends an entry to `attempt_failures` in the journal row. Its `retry_reason` records `allowed` or the blocking condition: `not_dispatched`, `output_started`, `attempt_limit`, `non_transient`, `original_deadline`, or `shared_budget`.

## What the operator observes

- In `GET /narwhal/state`, `admission` reports seats in use, seat limit, queue length, and rejection or refusal counts. `serving` reports attempts, retry credits, and denied retries, while `outcome_reasons` breaks down counts by reason. See [State route](../reference/http-api/state.md).
- Refusal, outcome, and queue-wait counters export to Prometheus. See [Traffic metrics](../reference/telemetry/traffic-metrics.md).
- For recovery steps on HTTP 429, HTTP 503, or unretried failures, see [Requests and latency](../troubleshooting/requests.md) and [Failed attempts are not retried](../troubleshooting/requests.md#failed-attempts-are-not-retried).
