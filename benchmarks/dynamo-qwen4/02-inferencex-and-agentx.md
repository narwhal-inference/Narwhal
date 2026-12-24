# Track 2: SemiAnalysis `InferenceX` (`fixed-seq` Pareto & `AgentX`)

Status: **Pending execution** (Task 3, `#1368`).

## `infx.bench fixed-seq` (`--request-rate inf`, `--ignore-eos`, `2x` warmup)

Narwhal `slo.ttft_s` admission shedding is disabled for closed-loop sweeps.

| Shape (`ISL/OSL`) | Concurrency | Stack | `tok/s/GPU` | `tok/s/user` (`1 / median TPOT`) | Median TTFT (ms) | `p99` TTFT (ms) | Median ITL (ms) | `p99` ITL (ms) |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `1K/1K` | TBD | Narwhal / Dynamo `8x` Agg / Dynamo `4/4` | TBD | TBD | TBD | TBD | TBD | TBD |
| `8K/1K` | TBD | Narwhal / Dynamo `8x` Agg / Dynamo `4/4` | TBD | TBD | TBD | TBD | TBD | TBD |
| `1K/8K` | TBD | Narwhal / Dynamo `8x` Agg / Dynamo `4/4` | TBD | TBD | TBD | TBD | TBD | TBD |

## `AgentX` (`agentx-harness==1.0.15`, `semianalysis_cc_traces_weka_062126_256k`, seed `42`, 1 h / point)

Cold server restart before each concurrency point; `AIPERF_HTTP_X_DYNAMO_SESSION_ID_FROM_CORRELATION_ID=true` enabled on Dynamo.

| Concurrency | Stack | Output `tok/s/GPU` | Prefix-cache hit (%) | Median TTFT (ms) | `p99` TTFT (ms) | Median ITL (ms) | `p99` ITL (ms) | Mean GPU power (W) |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 16 | Narwhal / Dynamo `8x` Agg / Dynamo `4/4` | TBD | TBD | TBD | TBD | TBD | TBD | TBD |
| 32 | Narwhal / Dynamo `8x` Agg / Dynamo `4/4` | TBD | TBD | TBD | TBD | TBD | TBD | TBD |
| 64 | Narwhal / Dynamo `8x` Agg / Dynamo `4/4` | TBD | TBD | TBD | TBD | TBD | TBD | TBD |
| 128 | Narwhal / Dynamo `8x` Agg / Dynamo `4/4` | TBD | TBD | TBD | TBD | TBD | TBD | TBD |
