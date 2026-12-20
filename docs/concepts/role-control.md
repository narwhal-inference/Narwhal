---
description: Rebalance prefill and decode engines using opening splits, demand estimates, split scoring, eligibility rules, role floors, and urgent recovery.
type: concept
---

# Role control

The role controller shifts engines between prefill and decode to match live demand.

Settings appear as router fleet keys such as `controller.reactive.step_s`. For their defaults and NarwhalFleet fields, see [SLO and role control](../reference/configuration/role-control.md).

## Roles and splits

Narwhal divides engines between prefill (processing incoming prompts) and decode (generating output tokens). A split counts the engines in each role. At each evaluation, the role controller shifts at most one engine, keeps at least one engine in each role, and compares the current split against its adjacent splits (one engine away).

Each evaluation ends in one of three results:

- Switches one engine to an adjacent split with a better [score](#split-score).
- Keeps the current split (`held`, with reason) because demand is too low, every adjacent split fails [eligibility rules](#rules-that-admit-a-move), or a proposal needs more [confirmations](#confirmations).
- Admits a move that a [guard](#guards-on-the-move) blocks (cooldown, dwell time, or pin), recording `blocked`.

The backend controls how role changes apply:

- **Router-assigned roles**: The router updates the role locally without contacting the engine (vLLM, TensorRT-LLM, llama.cpp).
- **Engine-held roles**: The router asks the engine to switch roles (SGLang).

Engines with `pin` set in the fleet file stay in their assigned role.

## Opening split

A router starting or taking over without a [state handoff](../reference/files/router-state.md#state-handoff) shifts decode engines to prefill once to reach an opening split:

- If `controller.opening_prefill` is above 0, that value sets the prefill count.
- Otherwise, the router evaluates 256-token outputs at the shortest, geometric mean, and longest prompt lengths within all profiles' overlapping range (or 1,024 tokens without measured ranges). Using profiles and the TPOT target, it picks the split maximizing worst-case throughput share relative to each prompt's optimal split.

The router counts unavailable engines in the split, respects `min_prefill` and `min_decode`, and waits for verified engines and any restart wave. It picks engines first from the URL host holding the fewest prefill engines (or in fleet-file order on Kubernetes, where every engine URL has its own host). Later evaluations adjust splits left short by unavailable engines or [guards](#guards-on-the-move). In advisory mode, only the first move is recorded.

The router keeps the fleet file's roles when:

- The fleet file already defines at least as many prefill engines as the opening split.
- Engines share a device, or every available decode engine is pinned.
- `opening_prefill` is `0` and any engine doesn't have a profile, measured ranges don't overlap, a reference request falls outside a profile, or engines can't meet the TPOT target.

## Evaluation timing

The monitoring loop invokes the controller every `controller.monitor_interval_s`. Regular evaluations run on the first pass of each `controller.reactive.step_s` interval. [Urgent evaluations](#urgent-recovery) can run between regular passes.

## Demand

The controller tracks arrivals over `controller.reactive.window_s` seconds (prompt length and requested output length) and actual output lengths from completions over four windows.

From that history, it converts each phase's workload into engine equivalents:

- **Prefill work**: Predicted prefill seconds for window arrivals divided by window duration, scaled by the prefill engines' median [prefill correction](placement.md#prefill-correction). Cached prefixes lower prompt estimates.
- **Decode work**: Expected decode requests per second divided by the per-engine [request rate](profiles.md#decode-plane) meeting `slo.tpot_s` (accounting for prompt length, expected output length, and slot time). Clamped to at least the fleet's mean resident decode load over the window.

Expected output length scales requested output by the delivery fraction seen across completed requests of similar prompt and output length (once three completions exist for that bucket). For requests without an output limit, the controller uses the median output of completions with similar prompt lengths.

If the window includes unsized arrivals, the controller scales both estimates by total arrivals divided by sized arrivals.

Demand is complete when at least one engine has a profile, the window contains a sized arrival (or zero unsized ones), and decode profiles cover every arrival's expected output. With incomplete demand, the controller relies on observed load instead: every available engine needs a profile, and moving an engine requires observed load of at least `controller.thresholds.expand` in the gaining role. While requests wait for prefill, observed prefill load is at least resident and queued prefill seconds divided by `prefill_engines * slo.ttft_s`.

The controller records `held` (checked in this order) when:

- A role has configured engines but zero available for placement (`fleet health is changing`).
- Window arrivals fall below `controller.reactive.min_arrivals`.
- Complete demand (prefill plus decode work) falls below `controller.reactive.demand_floor` engines.
- Incomplete demand shows observed load below `controller.thresholds.expand` in both roles, or any available engine is missing a profile.

## Split score

A split's score is the worst of three ratios, where `1.0` means the phase uses its full target:

- **TTFT ratio**: Prefill work divided by the split's prefill capacity.
- **TPOT ratio**: Decode work divided by the split's decode capacity.
- **Decode wait ratio**: Projected decode-slot wait divided by remaining time before `slo.ttft_s`.

The score uses these formulas:

```text
ttft_ratio = prefill_work / (prefill_engines * controller.reactive.utilization)
tpot_ratio = decode_work / (decode_engines * controller.reactive.utilization)
objective  = max(ttft_ratio, tpot_ratio, decode_wait_ratio)
```

Work already running sets lower bounds on both ratios. The TTFT ratio is at least [corrected](placement.md#prefill-correction) resident and queued prefill seconds divided by `prefill_engines * slo.ttft_s`. The TPOT ratio is at least the profile-predicted ratio for each decode engine's resident tokens. Both are also bounded below by each role's observed load scaled to the split's engine count. Only decode engines count toward observed decode load.

If decode profiles don't cover the workload a split would assign each decode engine, that split's TPOT ratio is infinite.

For example, ignoring lower bounds and decode wait, take four engines at 2:2 with `controller.reactive.utilization: 0.8`, `0.3` engines of prefill work, and `2.0` engines of decode work:

| Split (prefill:decode) | TTFT ratio | TPOT ratio | Objective |
| --- | --- | --- | --- |
| 2:2, current | 0.3 / (2 * 0.8) = 0.19 | 2.0 / (2 * 0.8) = 1.25 | 1.25 |
| 1:3 | 0.3 / (1 * 0.8) = 0.38 | 2.0 / (3 * 0.8) = 0.83 | 0.83 |
| 3:1 | 0.3 / (3 * 0.8) = 0.13 | 2.0 / (1 * 0.8) = 2.50 | 2.50 |

At 2:2, decode exceeds target. The controller proposes 1:3, cutting the objective by `0.42`, subject to [eligibility rules](#rules-that-admit-a-move).

## Rules that admit a move

A regular evaluation admits a move to an adjacent split that passes all these checks:

- The split keeps `controller.min_prefill` and `controller.min_decode` among available engines.
- The decode profiles cover the work of the split.
- For a move to prefill, the tokens on each remaining decode engine fit the KV capacity in the profiles.
- The objective improves by at least `controller.reactive.movement_margin`.
- The losing role stays within its pressure limit.
- For a move to prefill, the [demand evidence](#demand-evidence) allows it.

The controller records in `eligibility_rule` the first rule whose condition is met:

| Rule | Condition |
| --- | --- |
| `projected_ttft_recovery` | An urgent evaluation responds to a request projected to miss `slo.ttft_s`. |
| `early_decode_recovery` | An urgent evaluation responds to a request refused for decode slot wait. |
| `mixed_pressure` | To prefill: observed prefill load at or above `controller.thresholds.expand` and resulting decode ratio above `controller.thresholds.shrink`. To decode outside a leading departure: decode ratio at or above `expand` and resulting TTFT ratio above `shrink`. |
| `settled_departure` | The move is the first move of a [departure](#recent-demand). Later moves of the same departure record `source_shrink`. |
| `steady_demand` | Demand evidence is closed, and recent demand has matched window demand for `controller.reactive.evidence_span_s`. The losing role's projected ratio is above `shrink` and at most `expand`. |
| `source_shrink` | No other rule applies. |

The losing role's pressure limit is a projected ratio of at most `shrink`, or `expand` for later departure moves. The controller lifts that limit:

- During a surge.
- For `steady_demand` or `mixed_pressure` moves.
- For a later departure move in either direction that qualifies as `mixed_pressure` on recent demand.

Every `mixed_pressure` move needs profiles for all available engines and a positive objective improvement.

A surge lets the controller expand the pressured role while the losing role stays at or below `expand`:

- **Prefill surge**: The TTFT ratio exceeds `controller.thresholds.expand` on recent demand (or window demand outside a departure). During a departure, two recent arrivals suffice if the window TTFT ratio exceeds `shrink`. When a decode leg misses its calibrated first-token limit, the `risk` gate blocks prefill surges.
- **Decode surge**: The window or recent decode ratio exceeds `expand`.

On `settled_departure`, the controller waits one confirmation period before lifting the losing role's pressure limit, unless the move leaves decode load above `expand`.

### Recent demand

Recent demand covers one confirmation period:

```text
confirmation period = controller.reactive.step_s * max(controller.reactive.confirmations, controller.thresholds.sustained_intervals)
```

Two demand estimates match when they differ by at most `controller.reactive.demand_rise_tolerance` of the larger one.

A split is settled while every adjacent split improves the objective by less than the movement margin. When the split has been settled for `controller.reactive.evidence_span_s`, and recent demand stops matching the window demand and favors an adjacent split by the margin, the controller starts a departure in that direction. A departure that reverses every reactive move of the last `window_s + evidence_span_s` needs one confirmation period less of settled time.

While a departure leads, the controller:

- Scores the first move on recent demand, and later moves once one confirmation period passes (or at once if the departure reverses recent reactive moves).
- Blocks the reverse move after the first move, with a reason such as `departure toward decode holds the reverse move`. The controller still allows moves to prefill in a prefill surge or [projected TTFT](#projected-ttft) evaluation.

A departure ends `controller.reactive.window_s` after it starts, or earlier if recent demand stops favoring its direction before the first move. After the first move, the departure keeps leading even with fewer than `controller.reactive.min_arrivals` recent arrivals. It stops leading once recent demand favors the reverse direction or matches window demand for `controller.reactive.step_s`.

### Confirmations

A move needs the same proposal in several consecutive evaluations:

```text
confirmations = max(controller.reactive.confirmations, controller.thresholds.sustained_intervals)
```

Until then, the decision is `held` with the reason `waiting for sustained demand`. One evaluation is enough in these cases:

- The rule is `projected_ttft_recovery` or `early_decode_recovery`.
- The rule is `settled_departure`, and the move keeps the losing role at or below `shrink` or leaves decode load above `expand`.
- The rule is `source_shrink` with complete demand, the losing role is at most `controller.thresholds.shrink`, and the gaining role is at or above `controller.thresholds.expand`.
- The move is a later departure move at least one confirmation period plus `controller.reactive.step_s` into the departure. On recent demand alone, the split one step past the target split must score at least `controller.reactive.movement_margin` lower, with its losing role at most `expand`.

## Demand evidence

A move to prefill removes decode capacity that rising decode demand would need back, so the controller requires evidence first.

Evidence counts arrivals since the latest restart event, up to `controller.reactive.evidence_max_span_s`. Either a decode leg missing its calibrated [first-token limit](kv-handoff.md#first-token-limit) or an engine moving to decode restarts collection. The evidence is closed when one of these is true:

- The arrivals span at least `controller.reactive.evidence_span_s` and number at least `controller.reactive.evidence_min_arrivals`.
- The arrivals span `evidence_max_span_s`.
- The latest restart event is at least `evidence_max_span_s` old.

`blocked_gate` in the `demand_evidence` state identifies the gate that blocks a move to prefill:

- **`evidence`**: The evidence is still collecting, and no restart event has occurred.
- **`risk`**: The evidence is collecting again after a restart event.
- **`trend`**: The evidence is closed, the last `controller.reactive.evidence_span_s` has at least `evidence_min_arrivals` arrivals, and the decode work over that span exceeds the window estimate by more than the fraction `controller.reactive.demand_rise_tolerance`.
- **`none`**: The evidence allows the move.

For a move to prefill scored on window demand, the controller uses the larger of the two decode estimates. In a regular evaluation, demand gates do not block a move to prefill when window or recent TTFT ratio exceeds `controller.thresholds.shrink`. The one exception is a `risk` gate triggered by a decode leg missing its calibrated first-token limit.

## Guards on the move

Once a move is admitted, the controller picks the engine that changes role. It prefers an engine that already carries work of the other phase, then the engine with the least resident work. These guards can still block the move, with the result `blocked`:

| Guard | Effect |
| --- | --- |
| `controller.thresholds.cooldown_s` | Blocks a move to decode for this time after the previous move to decode and after the router starts. |
| `controller.thresholds.panic_ratio` | When above zero, lets a move to decode skip the cooldown. Decode load must be at least `panic_ratio * expand` and prefill load at most `shrink` for `sustained_intervals` consecutive controller calls. |
| `controller.thresholds.dwell_s` | Keeps an engine in its role for this time after its last change or its join. |
| `controller.thresholds.flip_resident_guard` | When above zero, blocks a move to prefill when the chosen decode engine has more requests than this. |
| Role minimums | Keep `controller.min_prefill` and `controller.min_decode` available engines, and never take the last available engine of a role. |
| Pins | Exclude every pinned engine. |

With `controller.advisory` enabled, the controller records proposed moves as `advisory` without changing roles.

## Applying a role change

On router-assigned backends, switches take effect immediately: new requests follow the updated split, resident requests finish, and the router records drain duration in `drained_s`.

On engine-held backends, engines must be idle before switching. If every source-role engine is busy, the controller holds the least busy one out of new placements for `3 * controller.reactive.step_s` (renewing while busy) and records `blocked`. Once idle, the router sends the switch request and keeps the engine out of placement until confirmed:

- **Engine refuses or times out:** Ejects the engine with cause `role_switch`.
- **Router hits file-descriptor or memory exhaustion:** Holds the engine under `holds.role_switch` ([Holds](../reference/http-api/state.md#holds)) and retries after 1, 2, 4, 8, and then every 15 s until confirmed. Other role changes wait during retries. Retries cancel if the engine drains, leaves, switches roles, gets ejected, or the router loses its lease.

## Role floors

`controller.min_prefill` and `controller.min_decode` set minimum engine counts per role. Idle engines transitioning into a role (including those under `holds.role_switch`) count toward that minimum, though ejections can still push a role below its floor.

- If available decode engines drop below `min_decode`, the monitoring pass moves one prefill engine to decode and skips evaluation for that pass. This bypasses cooldown while never dropping prefill below `min_prefill`.
- If available prefill engines drop below `min_prefill`, the controller moves the least-loaded unpinned decode engine to prefill at the start of its next call and returns immediately. This bypasses cooldown and dwell time while never dropping decode below `min_decode`.

`below_floor` and `decode_floor` in state report floor status. Journal events `below_floor` and `below_floor_recovered` (with duration) track prefill drops and recoveries.

## Urgent recovery

Both urgent evaluations record `held` if any available engine is missing a profile.

### Projected TTFT

On arrival, the controller projects TTFT starting from the oldest waiting request, choosing the prefill engine finishing earliest after corrected resident work. If projected TTFT exceeds `slo.ttft_s`, it schedules an urgent evaluation.

During urgent evaluation, the controller re-projects the worst waiting request and proceeds only while it still exceeds `slo.ttft_s`. It evaluates moving one decode engine to prefill and admits the move (inside or outside a [departure](#recent-demand)) after one evaluation when:

- Adding a prefill engine lowers projected TTFT regardless of which decode engine switches.
- Resulting decode ratio stays at or below `controller.thresholds.shrink`, or the objective improves.
- Role floors hold, decode profiles cover the split, and remaining decode engines fit within KV capacity.
- [Demand evidence](#demand-evidence) isn't blocked by any gate.

After switching, the controller re-projects and schedules another urgent evaluation if the breach persists.

### Decode slot wait

`controller.reactive.decode_recovery` enables a second urgent evaluation. When [admission](admission.md) refuses a request with `slot_wait`, the controller evaluates moving one prefill engine to decode between monitoring passes. It ignores the refusal while cooldown or dwell blocks moves to decode, or when the latest refusal is older than `controller.reactive.step_s`.

The move is admitted when:

- The worse of TPOT ratio and decode wait ratio decreases.
- Resulting TTFT ratio stays at or below `controller.thresholds.shrink`, or (outside a leading departure) the objective improves.
- Role floors hold and decode profiles cover the split.
- No engine switched to prefill during the last confirmation period.

At most one such evaluation runs per `controller.reactive.step_s`. For one confirmation period afterward, `source_shrink` moves back to prefill stay blocked unless allowed by a prefill surge.

## What the operator observes

- In `GET /narwhal/state`, `control.last_decision` holds the latest decision: proposed split, `result` (`applied`, `held`, `blocked`, or `advisory`), `reason`, `eligibility_rule`, and ratios. See [State route](../reference/http-api/state.md).
- `flips` lists executed role changes (engine, new role, carried work). `flips_refused` lists recent blocked moves and reasons.
- Every decision appends a `controller_decision` event to the journal ([Request journal](../reference/files/journal.md)).
- For Prometheus metrics, see [Role control metrics](../reference/telemetry/control-metrics.md).
