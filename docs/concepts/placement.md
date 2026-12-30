---
description: Estimate per-engine prefill and decode costs, filter candidates, manage seats, lend prefill on decode engines, and inspect placement records.
type: concept
---

# Placement

The scheduler places each leg of a request separately: prefill first, then decode. Single-leg requests run only prefill (see [Sequential connectors](kv-handoff.md#sequential-connectors)). For each leg, the scheduler estimates every candidate engine's cost and picks among candidates meeting the budget. Prefill costs measure seconds against `slo.ttft_s`, and decode costs measure tokens against decode headroom. See [Serving](../reference/configuration/serving.md) and [SLO and role control](../reference/configuration/role-control.md) for settings.

## Prefill price

An engine's prefill price predicts how many seconds it needs to finish prefilling the request:

```text
prefill price = (resident prefill seconds + prefill seconds of the request) * prefill correction
                + probation penalty
```

Each engine's profile predicts prefill duration from prompt length. When an engine already caches a leading prefix in GPU memory or an accessible host-RAM pool, the scheduler uses the matching warm-prefill curve instead (see [Prefix residency](prefix-residency.md) and [Profiles and cost models](profiles.md)).

Engines prefill resident prompts in shared batches. To estimate their combined time, the scheduler subtracts each prompt's constant (`host_cached_ttft_c` for host-warm prefills, `cached_ttft_c` for GPU-warm prefills, `ttft_c` otherwise), sums the remainders, and adds the largest constant back once. It then adds the incoming request's full predicted time. Decode-slot projection, role control, and [prefill on decode engines](#prefill-on-decode-engines) reuse this calculation.

Suppose two resident prompts take 0.25 s and 0.20 s, each with a 0.05 s constant. Together they take `(0.25 - 0.05) + (0.20 - 0.05) + 0.05 = 0.40 s`. Adding an incoming 0.30 s prompt brings the base estimate to 0.70 s (at [prefill correction](#prefill-correction) `1.0` and zero probation penalty).

### Queue time

When a profile includes `ttft_queue_b` and `ttft_queue_c`, every queued prompt after the first adds queue overhead:

```text
queue time = ttft_queue_c + ttft_queue_b * uncached prompt tokens
```

The incoming request joins the queue on the same terms. The scheduler takes the larger of that queue-adjusted total and the base estimate. `narwhal-profile` fits queue time from concurrent bursts because queued batches can exceed single-constant predictions (see [Profiles and cost models](profiles.md#queue-time)).

In the example above, a 0.05 s queue time per prompt gives three queued prompts `0.20 + 0.15 + 0.25 + 0.05 + 2 * 0.05 = 0.75 s`. Because 0.75 s exceeds 0.70 s, the scheduler uses 0.75 s. With a 0.01 s queue time, the queue total is 0.67 s, so the estimate stays at 0.70 s.

Prefill seats and the role controller's waiting-prompt projection apply the same queue time to every prompt after the first on an engine. Because the role controller's arrival demand estimate does not assign prompts to specific engines, it adds queue time to every arriving prompt.

### Prefill correction

Profiling measures each prefill with one active request and an idle decode engine. Under live traffic, prefill calls can run slower, and SGLang prefills also wait for the decode engine to accept the KV cache.

The router compares observed prefill duration against profiled duration on eligible calls. A call qualifies only when all four conditions hold:

- It is the request's first attempt.
- It runs on a prefill engine, excluding lent prefill on decode engines.
- No other prefill call or decode leg runs concurrently on that engine.
- Its decode leg does not wait for a sequence seat.

Skipping concurrent and seat-waiting calls prevents router-side queueing from inflating the correction factor.

The router tracks a smoothed observed-to-predicted ratio per engine and scales these estimates by it:

- Prefill price, including resident prompts ahead of the request.
- Solo prefill time for `prompt` refusals (see [TTFT check](admission.md#ttft-check)).
- Prefill seat counts and decode-slot projections.
- Lent prefill duration on decode engines and the decode wait behind it.
- Role-controller resident and queued prefill seconds, projected TTFT, and observed prefill load. For prefill demand, the role controller uses the median correction across prefill engines (see [Role control](role-control.md)).

At the end of each `controller.monitor_interval_s` pass, the router checks eligible calls collected since the previous update. Below `controller.reactive.prefill_correction_min_samples`, calls carry into the next interval. Otherwise, the router divides total observed time by total profiled time, weighting longer prompts higher. It clamps that ratio between `controller.reactive.prefill_correction_min` (default `1.0`) and `controller.reactive.prefill_correction_max` (default `2.0`), then steps the smoothed ratio toward it by `controller.reactive.prefill_correction_alpha`.

The `1.0` floor prevents estimating faster than profile after an untracked prefix hit, while the `2.0` cap bounds upward drift from slow outliers. The router writes each engine's factor to `admission_price.prefill_correction` (see [Request journal](../reference/files/journal.md#admission-price)).

### Projected first token

For each candidate prefill engine, the scheduler projects time to first token:

```text
projected first token = time since arrival + max(prefill price, decode wait) + mean handoff delay
```

For single-leg requests served by the prefill engine alone, the projection is `time since arrival + prefill price`.

Decode wait is the shortest remaining lent prefill across available decode engines other than the candidate prefill engine, or `0` when none run lent prefill. Decode legs wait behind lent prefill running for other requests on the same engine. See [TTFT check](admission.md#ttft-check) for how the router measures `mean handoff delay` (excluding lent-prefill overlap) and computes the budget `slo.ttft_s * (1 + serving.admission_margin)`.

Among candidates meeting that budget, the scheduler picks the engine with the fewest resident decode tokens, breaking ties by lowest prefill price. Whenever a lending decode engine is among the candidates, the scheduler picks the earliest projected first token instead.

## Decode price

An engine's decode price measures how many tokens the request would push the engine past its decode headroom:

```text
decode price = resident decode tokens + tokens of the request - headroom + probation penalty / slo.tpot_s
```

Headroom is the maximum token count the profile predicts the engine can serve while keeping every stream within `slo.tpot_s` at the resulting stream count. Any decode price of `0` or less meets the budget.

Among qualifying engines, the scheduler picks the fewest resident prefill tokens, breaking ties by smallest fraction of headroom used.

Each request counts its prompt tokens plus output tokens generated so far, so resident requests grow as they decode. Suppose a decode engine holds 6,000 tokens and has 10,000 tokens of headroom at one additional stream. Placing a 1,200-token prompt yields `6,000 + 1,200 - 10,000 = -2,800` tokens and uses 72% of headroom.

### Decode correction

The router compares observed output-token intervals against profile predictions at the same load and tracks a smoothed ratio per engine. When computing headroom, it divides `slo.tpot_s` by that ratio so engines decoding slower than profiled receive less headroom.

`controller.reactive.decode_correction_min` and `controller.reactive.decode_correction_max` clamp the ratio, and `controller.reactive.decode_correction_alpha` sets the smoothing step. An interval needs at least `controller.reactive.decode_correction_min_samples` token gaps without concurrent prefill to update the ratio.

## Candidates

Candidates for a leg are available engines holding the target role (see [Engine health](engine-health.md#states-of-an-engine) for unavailable states).

Whenever other candidates remain, the scheduler skips:

- Engines reserved by the role controller for an upcoming role switch.
- For decode, the engine that ran prefill for the same request.
- Under engine-held roles, prefill-decode pairs with a stale handoff path (see [KV handoff](kv-handoff.md#stale-handoff-paths)).
- For decode, engines that missed a first-token deadline and still have a leg awaiting its first token.

An engine sidelined after missing a first-token deadline rejoins decode candidates once any waiting leg receives its first token. If no legs are waiting, the scheduler sends one test leg. After a router takeover, engines can miss deadlines while finishing streams started by the previous primary.

Retries also exclude engines that failed earlier attempts of the same request (see [Retries](admission.md#retries)).

On backends with router-assigned roles, if zero available engines hold the target role, any unpinned available engine can serve it.

## Requests that fit no engine

When no candidate meets the budget, the scheduler still selects an engine. For prefill, it prefers prefill engines over lending decode engines, picking fewest resident tokens of the other phase and then lowest prefill price. When no candidate's raw prefill price meets `slo.ttft_s` (excluding wait time and handoff delay, so ordinary queueing does not count), the scheduler increments `unserved`. In `predictive` mode, admission checks projected TTFT on the chosen engine and refuses over-budget requests before prefill starts (see [Admission and retries](admission.md)).

## Seats

Each engine tracks separate seat limits per phase:

| Phase | Seat limit |
| --- | --- |
| Prefill | Number of mean-length prompts the engine prefills within `slo.ttft_s` (at least `1`), using mean prompt length over `controller.reactive.window_s`. When the profile defines [queue time](#queue-time), the scheduler also computes queued capacity and keeps the smaller limit. |
| Decode | Smaller of the engine's attested sequence limit and `decode_max_requests` in its profile. |

When a phase's limit is unknown, such as prefill before any prompt arrives in the window, that phase enforces no seat cap.

With `serving.queue_capacity` above `0`, requests wait in arrival order until a candidate frees a seat. With queueing disabled, prefill dispatches immediately. Decode picks a candidate with a free seat, or the engine freeing a seat earliest when all seats are full.

In `GET /narwhal/state`, `seats` reports per-engine seat limits and mean prompt length.

## Prefill on decode engines

`serving.prefill_on_decode` lets decode engines lend prefill capacity. Because prefix-cache views on decode engines can be stale, the scheduler always estimates lent prefill cold.

### Lending eligibility

A decode engine can lend prefill only when all seven conditions hold:

- The fleet file does not pin the engine, and the engine has no pending role switch, probation, or missed first-token deadline.
- At least one other decode engine is available, and zero decode legs are waiting for seats.
- Another engine will have a free decode slot when lent prefill finishes, so the lender never holds prompt KV waiting for a slot. Single-leg requests skip this check.
- The engine's profile includes measured decode slowdown under concurrent prefill.
- Combined KV tokens stay within profile limits, counting the new prompt and prefilled prompts awaiting KV pulls.
- Active decode streams stay within `slo.tpot_s` under the slowdown, and prefill takes at most the profiled share of remaining stream time.
- Resident and new lent prefill plus mean handoff delay stays within 80% of each waiting decode leg's slack before its calibrated [first-token limit](kv-handoff.md#first-token-limit). The 80% cap leaves margin because lent prefill uses an idle curve while sharing the GPU with decode.

### Lender selection and queueing

To join the candidate list, an eligible lender must beat every prefill engine's projected first token by a required margin. That margin equals the slowdown added to the lender's decode legs plus 5% of `slo.ttft_s`. Active decode streams slow by `decode_prefill_slowdown` times added prefill time, while legs awaiting their first token wait the full added prefill time. The extra 5% margin prevents prediction noise from shifting prefill onto decode engines. Once a lender qualifies, the scheduler picks the earliest [projected first token](#projected-first-token).

The scheduler compares lenders against every prefill engine, including engines whose prefill seats are full. When `serving.queue_capacity` is above `0` and the chosen prefill engine has full seats, the request queues there instead of spilling onto a decode engine. When queueing is `0`, prefill seats do not constrain placement.

See [First token limit](kv-handoff.md#first-token-limit) for how resident lent prefill extends timeouts on decode legs starting on a lender. Journal rows record the chosen prefill engine's role in `prefill_role`.

## What the operator observes

- Journal rows record `prefill_iid`, `decode_iid`, and `admission_price`. On prefix-cache hits, `cache_placement` logs the chosen engine, GPU and host cached tokens, corrected warm and cold prefill estimates, and the cold-choice engine. See [Request journal](../reference/files/journal.md).
- In `GET /narwhal/state`, `resident`, `load`, `seats`, and `unserved` report active requests per engine, per-role load, seat limits, and over-budget placements. See [State route](../reference/http-api/state.md).
