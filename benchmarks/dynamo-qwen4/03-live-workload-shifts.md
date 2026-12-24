# Track 3: Live Workload Shifts vs. Static Dynamo Topologies

Status: **Pending execution** (Task 4, `#1369`).

## Static P/D split sweep on Dynamo (`2/6`, `4/4`, `6/2`, cross-checked with `AIConfigurator`)

| Regime | Dynamo `2P/6D` | Dynamo `4P/4D` | Dynamo `6P/2D` | Dynamo `8x` Agg | Selected best static split |
| --- | ---: | ---: | ---: | ---: | --- |
| Prefill-heavy (`8K/1K`) | TBD | TBD | TBD | TBD | TBD |
| Decode-heavy (`1K/8K`) | TBD | TBD | TBD | TBD | TBD |

## Continuous ~45-minute open-loop phase-shift trace (no server restarts)

Phases: `8K/1K -> 1K/8K -> Agentic -> Burst` (forward) and `Burst -> Agentic -> 1K/8K -> 8K/1K` (reverse). SLO: `TTFT <= 2.1 s`, `TPOT <= 45 ms`.

| Order | Configuration | Offered SLO goodput (%) | Range (`max - min` spread) | `p50` / `p99` TTFT (ms) | `p50` / `p99` TPOT (ms) | HTTP `200` / `429` / `5xx` | Role switches | `Wh / 1k goodput tokens` |
| --- | --- | ---: | --- | --- | --- | --- | ---: | ---: |
| Forward | Narwhal Adaptive (opens `4/4`) | TBD | TBD | TBD | TBD | TBD | TBD | TBD |
| Forward | Narwhal Fixed `4/4` | TBD | TBD | TBD | TBD | TBD | 0 | TBD |
| Forward | Dynamo `8x` Aggregated | TBD | TBD | TBD | TBD | TBD | — | TBD |
| Forward | Dynamo `4/4` Disaggregated | TBD | TBD | TBD | TBD | TBD | — | TBD |
| Forward | Dynamo Best Static (`6/2` / `2/6`) | TBD | TBD | TBD | TBD | TBD | — | TBD |
| Reverse | Narwhal Adaptive (opens `4/4`) | TBD | TBD | TBD | TBD | TBD | TBD | TBD |
| Reverse | Dynamo `8x` Aggregated | TBD | TBD | TBD | TBD | TBD | — | TBD |
| Reverse | Dynamo Best Static (`6/2` / `2/6`) | TBD | TBD | TBD | TBD | TBD | — | TBD |
