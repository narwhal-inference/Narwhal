# Track 5: Live Dynamo SLA Planner vs. Narwhal In-Place `TP2` Role Switching (`Qwen3-235B-A22B-FP8`)

Status: **Pending execution** (Task 6, `#1388`).

## Continuous 45-minute open-loop workload shifts (`Qwen/Qwen3-235B-A22B-FP8`, `TP2 x 4` on 8x NVIDIA B200)

| Configuration (`TP2 x 4`, 8 GPUs) | Resize / Role-Switch Events | Degraded-GPU Window (`< 8` GPUs) | Within SLO (`%`) | Goodput (`req/s`) | `p50` / `p99` TTFT (ms) | `p50` / `p99` TPOT (ms) | `Wh / 1k` goodput tok | `HTTP 5xx` / Timeouts |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Narwhal Adaptive (`1P/3D <-> 2P/2D <-> 3P/1D`) | TBD | `0 s` (`8/8` GPUs resident) | TBD | TBD | TBD | TBD | TBD | TBD |
| Dynamo + SLA Planner (`AIConfigurator`, `max_gpu_budget=8`, `VirtualConnector`) | TBD | TBD | TBD | TBD | TBD | TBD | TBD | TBD |
| Dynamo `2/2` (`TP2 x 4`) Static Disaggregated | `0` | `0 s` | TBD | TBD | TBD | TBD | TBD | TBD |
| Dynamo `4x TP2` Aggregated | `0` | `0 s` | TBD | TBD | TBD | TBD | TBD | TBD |
