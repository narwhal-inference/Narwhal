---
description: Estimate per-engine prefill and decode costs, filter candidates, manage seats, lend prefill on decode engines, and inspect placement records.
type: concept
---

# Placement

The scheduler places each leg of a request separately: prefill, then decode (single-leg requests run only prefill, as covered in [Sequential connectors](kv-handoff.md#sequential-connectors)). For each leg, it estimates every candidate engine's cost and chooses among engines that stay within budget. See [Serving](../reference/configuration/serving.md) and [SLO and role control](../reference/configuration/role-control.md) for settings.

Each estimate uses the unit of its leg's budget: prefill estimates measure seconds against `slo.ttft_s`, and decode estimates measure tokens against decode headroom.

## Prefill price

A request's prefill estimate predicts how many seconds an engine takes to finish prefilling it:

```text
prefill price = (resident prefill seconds + prefill seconds of the request) * prefill correction
                + probation penalty
```

Each engine's profile predicts prefill duration from prompt length. When an engine already caches a leading prefix, the profile uses the shorter warm-prefill curve (see [Prefix residency](prefix-residency.md) and [Profiles and cost models](profiles.md)).

Engines prefill resident prompts in shared batches. To estimate their combined time, the scheduler subtracts each prompt's constant (`cached_ttft_c` for warm prefills, `ttft_c` otherwise), sums the remainders, and adds back the largest constant once. It then adds the incoming request's full predicted time. Decode-slot projection, role control, and [prefill on decode engines](#prefill-on-decode-engines) share this calculation.

For example, suppose two resident prompts take 0.25 s and 0.20 s, each with a 0.05 s constant. Together they contribute `(0.25 - 0.05) + (0.20 - 0.05) + 0.05 = 0.40 s`. An incoming 0.30 s prompt brings the total to 0.70 s (with [prefill correction](#prefill-correction) 1.0 and zero probation penalty).

### Queue time

When a profile includes `ttft_queue_b` and `ttft_queue_c`, every queued prompt after the first adds its queue overhead:

```text
queue time = ttft_queue_c + ttft_queue_b * uncached prompt tokens
```

The incoming request joins the queue under the same terms, and the scheduler takes the larger of the queue-adjusted estimate and the base estimate (which adds the incoming prompt's full predicted time). `narwhal-profile` measures queue time with concurrent prompts because queued batches can exceed what a single shared constant predicts. See [Profiles and cost models](profiles.md#queue-time).

In the example above, a 0.05 s queue time per prompt makes three queued prompts take `0.20 + 0.15 + 0.25 + 0.05 + 2 * 0.05 = 0.75 s`. Because 0.75 s exceeds 0.70 s, the scheduler uses 0.75 s. With a 0.01 s queue time, the queue would take 0.67 s, so the estimate stays 0.70 s.

Prefill seats and the role controller's projection of waiting prompts apply the same queue time to every prompt after the first on an engine. The role controller's demand estimate adds queue time to every arriving prompt because it doesn't track which engine each prompt hits.

### Prefill correction

Profiling times each prefill with one active request and an idle decode engine. Under live traffic, prefill calls can run slower. On SGLang, prefill also waits for the decode engine to accept the KV cache.

For eligible calls, the router compares observed duration against the engine's profiled duration. A call is eligible only when all four conditions hold:

- It is the request's first attempt.
- It runs on a prefill engine (lent prefill on decode engines is excluded).
- No other prefill call or decode leg runs on that engine concurrently.
- Its decode leg doesn't wait for a sequence seat.

Excluding queued and seat-waiting calls prevents router-side queueing from inflating the correction factor.

Per engine, the router maintains a smoothed observed-to-predicted ratio and multiplies these values by it:

- The prefill estimate, including resident prompts ahead of the request.
- Each prompt's solo prefill time for `prompt` refusals (see [Admission](admission.md#ttft-check)).
- Prefill seats and decode-slot projections.
- Lent prefill on decode engines and the decode wait behind it.
- Role-controller resident/queued prefill seconds, projected TTFT, and observed prefill load (see [Role control](role-control.md)).

For prefill work, the role controller uses the median correction across prefill engines.

At the end of each `controller.monitor_interval_s` interval, the router checks eligible calls collected since the previous update. Below `controller.reactive.prefill_correction_min_samples`, calls carry into the next interval. Otherwise, the router divides total observed time by total profiled time (weighting longer prompts more heavily), clamps the ratio between `controller.reactive.prefill_correction_min` (default `1.0`) and `controller.reactive.prefill_correction_max` (default `2.0`), and steps the smoothed ratio toward it by `controller.reactive.prefill_correction_alpha`.

The `1.0` floor prevents estimating below profile (for instance after an untracked prefix hit), while the `2.0` cap limits how far slow calls push estimates upward. Each engine's factor is written to `admission_price.prefill_correction`. See [Request journal](../reference/files/journal.md#admission-price).

### Projected first token

The scheduler compares projected time to first token against the admission budget:

```text
projected first token = time since arrival + max(prefill price, decode wait) + mean handoff delay
```

For single-leg requests served by the prefill engine alone, projection simplifies to elapsed wait time plus the prefill estimate.

Decode wait is the time until the decode engine with the least lent prefill finishes that prefill, excluding the candidate prefill engine. Decode legs wait behind prefill running for other requests on their engine. If no decode engine runs prefill, decode wait is zero. Handoff delay excludes that wait so it isn't double-counted (see [Admission](admission.md#ttft-check)).

A projection meets the budget at or below `slo.ttft_s * (1 + serving.admission_margin)` (the [admission](admission.md#ttft-check) budget). Among qualifying engines, the scheduler picks the fewest resident decode tokens, breaking ties by lowest prefill estimate. If a lending decode engine is among candidates, it picks the earliest projected first token instead.

## Decode price

A request's decode cost measures how many tokens an engine would exceed its decode headroom by:

```text
decode price = resident decode tokens + tokens of the request - headroom + probation penalty / slo.tpot_s
```

Headroom is the maximum tokens the profile predicts the engine can hold while keeping every stream within `slo.tpot_s` at the resulting stream count. A cost of zero or less meets the budget.

Among qualifying engines, the scheduler picks the fewest resident prefill tokens, breaking ties by smallest share of headroom used.

Each request counts its prompt tokens plus output tokens generated so far. An arriving request counts its prompt tokens, while resident requests grow as they decode. For example, a 1,200-token prompt placed on a decode engine holding 6,000 tokens with 10,000 tokens of headroom at one extra stream yields `6,000 + 1,200 - 10,000 = -2,800` tokens, using 72% of headroom.

### Decode correction

The router compares observed output-token intervals against profile predictions at the same load. It tracks a smoothed ratio per engine and divides `slo.tpot_s` by that ratio when computing headroom, shrinking headroom on engines decoding slower than profiled.

`controller.reactive.decode_correction_min` and `controller.reactive.decode_correction_max` clamp the ratio. `controller.reactive.decode_correction_alpha` controls adaptation speed, and an interval needs at least `controller.reactive.decode_correction_min_samples` token gaps to count. Intervals with concurrent prefill don't count.

## Candidates

Leg candidates are available engines in the target role (see [Engine health](engine-health.md#states-of-an-engine) for unavailable states).

When other candidates remain, the scheduler skips:

- Engines reserved by the role controller for a role switch.
- For decode, the engine that ran prefill for the same request.
- Under engine-held roles, pairs whose handoff path is stale (see [KV handoff](kv-handoff.md)).
- For decode, engines that missed a first-token deadline and still have a leg awaiting its first token.

An engine sidelined for a missed first-token deadline rejoins candidates once any waiting leg gets its first token. If none are waiting, the scheduler sends one test leg. After a router takeover, engines may miss deadlines while still finishing streams from the previous primary that the new router can't see.

Retries also exclude engines that failed earlier attempts for the request (see [Retries](admission.md#retries)).

With router-assigned roles, if no available engine holds a role, any unpinned available engine serves that role.

## Requests that fit no engine

If no candidate meets the budget, the scheduler still places the request. For prefill, it prefers a prefill engine over a lending decode engine, picking fewest resident tokens of the other phase and then lowest prefill estimate. It increments `unserved` when no candidate's raw estimate meets `slo.ttft_s` (excluding wait time and handoff delay, so ordinary queueing doesn't inflate `unserved`). In `predictive` mode, the router checks the chosen engine's projected TTFT and refuses requests over budget before prefill begins (see [Admission and retries](admission.md)).

## Seats

Each engine tracks separate seat limits per phase:

- **Prefill seats**: Number of mean-length prompts the engine prefills within `slo.ttft_s` (at least 1), using the mean prompt length over the last `controller.reactive.window_s`. If the profile defines a [queue time](#queue-time), the scheduler also calculates seats as a queue and keeps the smaller limit, so queue overhead never adds seats.
- **Decode seats**: The smaller of the engine's attested sequence limit and its profile's `decode_max_requests`.

When a phase's limit is unknown (such as prefill before the window sees any prompt), that phase has no seat cap.

With `serving.queue_capacity` above zero, requests queue in arrival order until a candidate has a free seat. Without queueing, prefill dispatches immediately and decode picks a candidate with a free seat (or the one freeing a seat earliest if all are full).

In `/narwhal/state`, `seats` reports per-engine limits and mean prompt length.

## Prefill on decode engines

`serving.prefill_on_decode` lets decode engines lend prefill capacity. Lent prefill is always estimated cold because prefix-cache views on lending engines can be stale.

### Lending eligibility

A decode engine can lend prefill only when all seven conditions hold:

- The engine is unpinned with no pending role switch, probation, or missed first-token deadline.
- Another decode engine is available, and no decode legs are waiting for seats.
- Another engine will have a free decode slot when lent prefill finishes (so the lender doesn't hold the prompt's KV waiting for a slot).
- The profile includes measured decode slowdown under concurrent prefill.
- Combined KV tokens stay within profile limits, counting the new prompt and any prompts already prefilled for decode legs awaiting KV pulls.
- Every active decode stream stays within `slo.tpot_s` under the slowdown, and prefill takes at most the profiled share of remaining stream time.
- Total lent prefill (including the new prompt) plus mean handoff delay stays within 80% of every waiting decode leg's remaining slack before its calibrated [first-token limit](kv-handoff.md#first-token-limit). The 80% cap leaves headroom because lent prefill uses an idle curve while sharing the GPU with decode batches.

Single-leg requests served by the prefill engine alone drop the free-decode-slot requirement.

### Lender selection and queueing

An eligible lender joins candidates only if its projected first token beats every prefill engine by more than the slowdown it adds to its decode legs plus 5% of `slo.ttft_s`. Active decode streams slow by `decode_prefill_slowdown` times added prefill time, while legs awaiting a first token wait the full added prefill time. That 5% margin stops prediction noise from pushing work onto decode engines. Once admitted, the scheduler picks the earliest projected first token ([Projected first token](#projected-first-token)).

Lenders are compared against every prefill engine, including those with full seats. When `serving.queue_capacity` is above zero and the chosen prefill engine's seats are full, the request queues there instead of shifting to a decode engine. With queueing disabled, prefill seats don't constrain placement.

See [First token limit](kv-handoff.md#first-token-limit) for how resident lent prefill affects decode legs starting on a lender. Journal rows record the prefill engine's role under `prefill_role`.

## What the operator observes

- Journal rows include `prefill_iid`, `decode_iid`, and `admission_price`. On prefix-cache hits, `cache_placement` records the chosen engine, cached tokens, corrected predicted and cold prefill times, and which engine the scheduler would have picked cold. See [Request journal](../reference/files/journal.md).
- In `GET /narwhal/state`, `resident`, `load`, `seats`, and `unserved` report active requests per engine, per-role load, seat limits, and over-budget placements. See [State route](../reference/http-api/state.md).
