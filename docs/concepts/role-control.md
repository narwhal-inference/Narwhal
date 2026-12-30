---
description: Rebalance prefill and decode engines using opening splits, demand estimates, split scoring, eligibility rules, role floors, and urgent recovery.
type: concept
---

# Role control

The role controller moves engines between prefill and decode to match live traffic. The keys below come from the router fleet file (for example, `controller.reactive.step_s`). For defaults and NarwhalFleet fields, see [SLO and role control](../reference/configuration/role-control.md).

## Roles and splits

Prefill engines process incoming prompts, and decode engines generate output tokens. A split is the engine count in each role. On each evaluation, the controller compares the current split against adjacent splits one engine away. It moves at most one engine per pass and keeps at least one engine in each role.

Every evaluation produces one of three outcomes:

- The controller switches one engine to an adjacent split with a lower [score](#split-score) (`applied`).
- The controller keeps the current split (`held`, with a reason) when demand is too low, neither adjacent split passes [eligibility rules](#rules-that-admit-a-move), or a proposal needs more [confirmations](#confirmations).
- The controller admits a move that a [guard](#guards-on-the-move) then blocks (`blocked`), such as cooldown, dwell time, or a pin.

Backends apply role switches in two ways. On vLLM, TensorRT-LLM, and llama.cpp (router-assigned roles), the router updates the role locally without contacting the engine. On SGLang (engine-held roles), the router sends a switch request to the engine. Engines with `pin` set in the fleet file stay in their assigned role.

## Opening split

When a router starts or takes over without a [state handoff](../reference/files/router-state.md#state-handoff), it shifts decode engines to prefill once to establish an opening split:

- When `controller.opening_prefill` is above `0`, the router uses that prefill engine count.
- When `controller.opening_prefill` is `0`, the router evaluates 256-token outputs across three prompt lengths. It uses the shortest, geometric mean, and longest lengths in all profiles' overlapping range (or 1,024 tokens without measured ranges). Using the profiles and TPOT target, it picks the split that maximizes worst-case throughput share relative to each prompt length's optimal split.

Before applying the opening split, the router waits for engine verification and any active restart wave. It includes unavailable engines in the split count and obeys `min_prefill` and `min_decode`. The router picks decode engines from the node (`engines[].node`, or the `url` host when `node` is empty) with the fewest prefill engines first. This spreads prefill and decode across nodes on Kubernetes and SSH hosts alike. On a mixed-capacity fleet, the router chooses which engine shapes move to prefill based on profiled prefill and decode rates. Within each chosen shape, it picks engines from the node with the fewest prefill engines first. If unavailable engines or [guards](#guards-on-the-move) leave the opening split short, later evaluations adjust it. In advisory mode, the router records only the first move.

The router keeps the fleet file's initial roles when any of these conditions holds:

- The fleet file already assigns at least as many prefill engines as the opening split.
- Engines share a device, or every available decode engine is pinned.
- `controller.opening_prefill` is `0`, and any engine doesn't have a profile, measured profile ranges do not overlap, a reference prompt falls outside a profile, or engines cannot meet the TPOT target.

## Evaluation timing

The monitoring loop invokes the controller every `controller.monitor_interval_s`. Regular evaluations run on the first call of each `controller.reactive.step_s` interval. [Urgent evaluations](#urgent-recovery) can run on intermediate calls between regular passes.

## Demand

The controller records prompt lengths and requested output limits for arrivals over `controller.reactive.window_s`, and tracks actual output lengths from completions across four windows.

The controller estimates expected output length by scaling the requested limit by the delivery fraction of similar completed requests. It buckets completions by prompt and output length once a bucket reaches three completions. For requests without an output limit, the controller uses the median output length of completions with similar prompt lengths.

From this history, the controller expresses each phase's demand in engine equivalents:

| Phase | Engine-equivalent demand |
| --- | --- |
| Prefill work | Predicted prefill seconds for window arrivals divided by `window_s`, multiplied by the median [prefill correction](placement.md#prefill-correction) across prefill engines. Cached GPU and host-RAM prefixes lower predicted prefill time. |
| Decode work | Expected decode requests per second divided by the per-engine [request rate](profiles.md#decode-plane) that meets `slo.tpot_s` (using prompt length, expected output length, and slot time). The controller clamps decode work to at least the fleet's mean resident decode load over the window. |

When the window includes unsized arrivals, the controller scales both estimates by total arrivals divided by sized arrivals.

Demand is complete when at least one engine has a profile and decode profiles cover every arrival's expected output. If the window contains unsized arrivals, it must also contain at least one sized arrival. When demand is incomplete, the controller uses observed load instead. Every available engine must then have a profile, and moving an engine requires observed load of at least `controller.thresholds.expand` in the gaining role. While requests wait for prefill, observed prefill load is at least resident and queued prefill seconds divided by `prefill_engines * slo.ttft_s`.

Before scoring splits, the controller checks four hold conditions in order and records `held` on the first match:

1. A role has configured engines, but none are available for placement (`fleet health is changing`).
2. Window arrivals are below `controller.reactive.min_arrivals`.
3. Demand is complete, and prefill plus decode work is below `controller.reactive.demand_floor` engines.
4. Demand is incomplete, and either an available engine doesn't have a profile or observed load is below `controller.thresholds.expand` in both roles.

## Split score

The controller scores each split by the highest of three ratios, where `1.0` means a phase is at its target utilization:

```text
ttft_ratio = prefill_work / (prefill_engines * controller.reactive.utilization)
tpot_ratio = decode_work / (decode_engines * controller.reactive.utilization)
objective  = max(ttft_ratio, tpot_ratio, decode_wait_ratio)
```

`decode_wait_ratio` is projected decode-slot wait divided by the time remaining before `slo.ttft_s`. If decode profiles do not cover the per-engine workload of a split, the controller sets `tpot_ratio` to infinity.

Active work sets lower bounds on `ttft_ratio` and `tpot_ratio`:

- `ttft_ratio` is at least [corrected](placement.md#prefill-correction) resident and queued prefill seconds divided by `prefill_engines * slo.ttft_s`.
- `tpot_ratio` is at least the profile-predicted ratio for each decode engine's resident tokens.
- Both ratios are at least their role's observed load scaled to the split's engine count. The controller counts only decode engines toward observed decode load.

For example, ignoring lower bounds and decode wait, suppose four engines run at 2:2 with `controller.reactive.utilization: 0.8`, `0.3` engines of prefill work, and `2.0` engines of decode work:

| Split (prefill:decode) | TTFT ratio | TPOT ratio | Objective |
| --- | --- | --- | --- |
| 2:2, current | 0.3 / (2 * 0.8) = 0.19 | 2.0 / (2 * 0.8) = 1.25 | 1.25 |
| 1:3 | 0.3 / (1 * 0.8) = 0.38 | 2.0 / (3 * 0.8) = 0.83 | 0.83 |
| 3:1 | 0.3 / (3 * 0.8) = 0.13 | 2.0 / (1 * 0.8) = 2.50 | 2.50 |

At 2:2, decode exceeds target (`1.25`). Moving to 1:3 drops the objective by `0.42` to `0.83`, so the controller proposes 1:3 if it passes [eligibility rules](#rules-that-admit-a-move).

### Mixed-capacity fleets

When engine profiles differ across a fleet, the controller evaluates role moves by profiled capacity instead of engine count.

- Prefill demand uses the harmonic mean of profiled prefill rates across the fleet. Resident decode sampling weights each engine by its profiled token headroom.
- Observed pool load weights each engine by its profiled prefill or decode capacity.
- For each move direction, the controller scores one lowest-cost eligible donor per distinct engine profile shape. Each candidate uses the resulting pools' profiled capacity, KV headroom, and decode slot count.
- When candidate scores in the same direction differ by at most 1 percent, the controller picks the donor with the least resident work. Confirmations continue across consecutive proposals in the same direction whose candidate capacity differs by at most 10 percent.

## Rules that admit a move

A regular evaluation admits a move to an adjacent split when all six conditions hold:

- Available engines still satisfy `controller.min_prefill` and `controller.min_decode`.
- Decode profiles cover the split's workload.
- For a move to prefill, resident tokens on each remaining decode engine fit within the profile's KV capacity.
- The objective drops by at least `controller.reactive.movement_margin`.
- The losing role stays within its pressure limit.
- For a move to prefill, [demand evidence](#demand-evidence) allows the move.

The controller sets `eligibility_rule` to the first matching rule:

| Rule | Condition |
| --- | --- |
| `projected_ttft_recovery` | An urgent evaluation responds to a request projected to miss `slo.ttft_s`. |
| `early_decode_recovery` | An urgent evaluation responds to a request refused for decode slot wait. |
| `mixed_pressure` | Move to prefill: observed prefill load is at or above `controller.thresholds.expand`, and resulting decode ratio is above `controller.thresholds.shrink`. Move to decode outside a leading departure: decode ratio is at or above `expand`, and resulting TTFT ratio is above `shrink`. |
| `settled_departure` | First move of a [departure](#recent-demand). Later moves of the same departure record `source_shrink`. |
| `steady_demand` | Demand evidence is closed, recent demand has matched window demand for `controller.reactive.evidence_span_s`, and the losing role's projected ratio is above `shrink` and at most `expand`. |
| `source_shrink` | Default rule when no other rule matches. |

By default, the losing role's pressure limit caps its projected ratio at `shrink` (or `expand` on later departure moves). The controller lifts that pressure limit in three cases:

- During a surge, which lets the controller expand the pressured role while the losing role stays at or below `expand`.
- On `steady_demand` or `mixed_pressure` moves. Every `mixed_pressure` move requires profiles on all available engines and a positive objective improvement.
- On a later departure move in either direction that meets `mixed_pressure` conditions on recent demand.

Two conditions trigger a surge. A prefill surge starts when the TTFT ratio exceeds `controller.thresholds.expand` on recent demand (or on window demand outside a departure). During a departure, two recent arrivals suffice when the window TTFT ratio exceeds `shrink`, though a `risk` gate from a missed calibrated first-token limit blocks prefill surges. A decode surge starts when either the window or recent decode ratio exceeds `expand`.

On `settled_departure`, the controller waits one confirmation period before lifting the losing role's pressure limit, unless the move leaves decode load above `expand`.

### Recent demand

Recent demand covers arrivals over one confirmation period:

```text
confirmation period = controller.reactive.step_s * max(controller.reactive.confirmations, controller.thresholds.sustained_intervals)
```

Two demand estimates match when they differ by at most `controller.reactive.demand_rise_tolerance` times the larger estimate.

A split is settled while every adjacent split lowers the objective by less than `controller.reactive.movement_margin`. Suppose the split stays settled for `controller.reactive.evidence_span_s`. If recent demand then stops matching window demand and favors an adjacent split by the movement margin, the controller starts a departure. A departure that reverses every reactive move from the last `window_s + evidence_span_s` requires one confirmation period less of settled time.

While a departure leads, the controller changes scoring and direction rules:

- It scores the first move on recent demand, and scores later moves on recent demand once one confirmation period passes (or immediately when reversing recent reactive moves).
- After the first move, it blocks moves in the reverse direction (such as `departure toward decode holds the reverse move`), except moves to prefill during a prefill surge or [projected TTFT](#projected-ttft) recovery.

A departure expires `controller.reactive.window_s` after starting, or earlier if recent demand stops favoring its direction before the first move. Once the first move runs, the departure keeps leading even if recent arrivals drop below `controller.reactive.min_arrivals`. It stops leading when recent demand favors the reverse direction or matches window demand for `controller.reactive.step_s`.

### Confirmations

By default, a move must repeat the same proposal across consecutive evaluations:

```text
confirmations = max(controller.reactive.confirmations, controller.thresholds.sustained_intervals)
```

Earlier evaluations record `held` with `waiting for sustained demand`. A single evaluation is enough in four cases:

- The rule is `projected_ttft_recovery` or `early_decode_recovery`.
- The rule is `settled_departure`, and the move either keeps the losing role at or below `shrink` or leaves decode load above `expand`.
- The rule is `source_shrink` with complete demand, the losing role is at most `controller.thresholds.shrink`, and the gaining role is at or above `controller.thresholds.expand`.
- The move is a later departure move at least one confirmation period plus `controller.reactive.step_s` after the departure starts. On recent demand alone, the split one step past the target split must also score at least `controller.reactive.movement_margin` lower while keeping its losing role at most `expand`.

## Demand evidence

Moving an engine to prefill removes decode capacity that rising decode traffic would need back. Before allowing a move to prefill, the controller collects arrival evidence since the latest restart event, up to `controller.reactive.evidence_max_span_s`. Two restart events reset collection: an engine moving to decode, or a decode leg missing its calibrated [first-token limit](kv-handoff.md#first-token-limit).

The controller marks evidence closed when any of these conditions holds:

- Arrivals span at least `controller.reactive.evidence_span_s` and reach at least `controller.reactive.evidence_min_arrivals`.
- Arrivals span `evidence_max_span_s`.
- At least `evidence_max_span_s` has elapsed since the latest restart event.

In `demand_evidence`, `blocked_gate` reports which gate blocks moves to prefill:

| `blocked_gate` | Condition |
| --- | --- |
| `evidence` | The controller is still collecting initial evidence, with no restart event yet. |
| `risk` | The controller is collecting evidence again after a restart event. |
| `trend` | Evidence is closed, the last `controller.reactive.evidence_span_s` has at least `evidence_min_arrivals` arrivals, and decode work over that span exceeds the window estimate by more than `controller.reactive.demand_rise_tolerance`. |
| `none` | Demand evidence allows moves to prefill. |

When scoring a move to prefill on window demand, the controller uses the larger of the two decode estimates. In regular evaluations, the controller bypasses demand gates when the window or recent TTFT ratio exceeds `controller.thresholds.shrink`. It still enforces a `risk` gate triggered by a missed calibrated first-token limit.

## Guards on the move

After admitting a move, the controller picks an engine to switch. On mixed-capacity fleets, scoring selects the donor shape before guards run. Within that pool, it prefers an engine carrying target-phase work or the least resident work. When prefill candidates tie on active work, it picks the one with fewer unbacked GPU prefix blocks. If a guard blocks the move, the controller records `blocked`:

| Guard | Behavior |
| --- | --- |
| `controller.thresholds.cooldown_s` | The controller blocks moves to decode for this duration after startup or after a previous move to decode. |
| `controller.thresholds.panic_ratio` | When above `0`, the controller skips the decode cooldown once decode load stays at or above `panic_ratio * expand` and prefill load stays at or below `shrink` for `sustained_intervals` consecutive calls. |
| `controller.thresholds.dwell_s` | The controller keeps an engine in its role for this duration after joining or switching roles. |
| `controller.thresholds.flip_resident_guard` | When above `0`, the controller blocks a move to prefill if the chosen decode engine has more resident requests than this limit. |
| Role minimums | The controller maintains `controller.min_prefill` and `controller.min_decode` available engines and never moves the last available engine out of a role. |
| Pins | The controller excludes every engine with `pin` set. |

When `controller.advisory` is enabled, the controller records proposed moves as `advisory` without changing roles.

## Applying a role change

On router-assigned backends, a role change applies immediately. The router places new requests under the updated split, lets resident requests finish, and records drain time in `drained_s`.

On engine-held backends, an engine must finish active work before switching roles. When every engine in the source role is busy, the controller withholds new placements from the least-loaded one for `3 * controller.reactive.step_s`, renews that hold while work remains, and records `blocked`. Once the engine is idle, the router withholds placements and sends the switch request:

- If the engine refuses or times out, the router ejects it with cause `role_switch`.
- If the router hits file-descriptor or memory exhaustion, it places the engine under `holds.role_switch` (see [Holds](../reference/http-api/state.md#holds)). It retries after 1, 2, 4, 8, and then every 15 s until confirmed. Other role changes wait during retries. The router cancels retries if the engine drains, leaves, switches roles, or gets ejected, or if the router loses its lease.

## Role floors

`controller.min_prefill` and `controller.min_decode` set minimum available engine counts per role. Idle engines transitioning into a role (including engines under `holds.role_switch`) count toward that floor, though ejections can still drop a role below its minimum:

- If available decode engines fall below `min_decode`, the monitoring pass moves one prefill engine to decode, bypasses cooldown, and skips regular evaluation for that pass. It never drops prefill below `min_prefill`.
- If available prefill engines fall below `min_prefill`, the controller moves the least-loaded unpinned decode engine to prefill at the start of its next call. It bypasses cooldown and dwell time, returns immediately, and never drops decode below `min_decode`.

In router state, `below_floor` and `decode_floor` report floor status. For prefill drops, the router appends `below_floor` and `below_floor_recovered` (with breach duration) to the journal.

## Urgent recovery

Both urgent paths run between regular passes and record `held` if any available engine doesn't have a profile.

### Projected TTFT

When a request arrives, the controller projects TTFT starting from the oldest waiting request, assigning each to the prefill engine that finishes earliest after corrected resident work. If projected TTFT exceeds `slo.ttft_s`, the controller schedules an urgent evaluation.

During that evaluation, the controller re-projects the worst waiting request and stops if it now fits within `slo.ttft_s`. Otherwise, the controller admits a move of one decode engine to prefill after one evaluation (inside or outside a [departure](#recent-demand)) when all four conditions hold:

- Adding a prefill engine lowers projected TTFT (across every decode donor on uniform fleets, or for the scored donor on mixed-capacity fleets).
- Either the resulting decode ratio stays at or below `controller.thresholds.shrink`, or the objective improves.
- Role floors hold, decode profiles cover the split, and remaining decode engines fit within KV capacity.
- No gate in [demand evidence](#demand-evidence) blocks the move.

After switching, the controller re-projects waiting requests and schedules another urgent evaluation if projected TTFT still exceeds `slo.ttft_s`.

### Decode slot wait

`controller.reactive.decode_recovery` enables urgent recovery on decode slot waits. When [admission](admission.md) refuses a request with `slot_wait`, the controller evaluates moving one prefill engine to decode before the next regular pass. It ignores the refusal when cooldown or dwell blocks moves to decode, or when the latest `slot_wait` refusal is older than `controller.reactive.step_s`.

The controller admits the move when all four conditions hold:

- The worse of the TPOT ratio and decode wait ratio decreases.
- Either the resulting TTFT ratio stays at or below `controller.thresholds.shrink`, or (outside a leading departure) the objective improves.
- Role floors hold, and decode profiles cover the split.
- No engine switched to prefill during the last confirmation period.

At most one decode-recovery evaluation runs per `controller.reactive.step_s`. For one confirmation period afterward, the controller blocks `source_shrink` moves back to prefill unless a prefill surge overrides the block.

## What the operator observes

- In `GET /narwhal/state`, `control.last_decision` reports the proposed split, `result` (`applied`, `held`, `blocked`, or `advisory`), `reason`, `eligibility_rule`, and ratios. `flips` lists executed role switches (engine, target role, and carried work), and `flips_refused` lists recent blocked moves and reasons. See [State route](../reference/http-api/state.md).
- On every evaluation, the controller appends a `controller_decision` event to the journal (see [Request journal](../reference/files/journal.md)) and updates [Role control metrics](../reference/telemetry/control-metrics.md).
