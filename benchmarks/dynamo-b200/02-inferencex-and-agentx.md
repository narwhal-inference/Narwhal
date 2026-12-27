# Track 2: SemiAnalysis `InferenceX` (`fixed-seq` Pareto & `AgentX`)

Status: **Complete** (Task 3, `#1368`).

## Pinned benchmark harness

| Component | Package / Repository | Version / Commit |
| --- | --- | --- |
| `InferenceX` harness | `SemiAnalysisAI/InferenceX` | `a7d5629ba49b5cf54ba25c3c1b8c49046ebeea09` |
| `AgentX` replay client | `agentx-harness` | `1.0.15` |
| `AgentX` trace dataset | `semianalysisai/cc-traces-weka-062126-256k` (`semianalysis_cc_traces_weka_062126_256k`) | `8fecd2fc56694469f758f0afbbb6335ad3043740` |
| Power & utilization telemetry | NVIDIA `dcgm-exporter` (`DCGM_FI_DEV_POWER_USAGE`, `DCGM_FI_DEV_GPU_UTIL`) | `4.5.3-4.8.2` (`1 Hz` continuous sampling) |

## `infx.bench fixed-seq` (`--request-rate inf`, `--ignore-eos`, `2x` warmup)

Closed-loop sweeps run unmodified `python3 -m infx.bench fixed-seq srt-sweep` (`--backend openai`, `--dataset-name random`, `--random-range-ratio 0.8`, `--use-chat-template`, `--trust-remote-code`, `2x` concurrency warmups, `10x` concurrency measured prompts). Per Fairness Rule 2, Narwhal runs with `spec.serving.admission: "open"` so closed-loop sweeps measure raw throughput and per-user interactivity without TTFT admission shedding.

Narwhal completed all `18,481` warmup and measured requests with `HTTP 200` (`0` `HTTP 429`, `0` `HTTP 5xx`, `0` engine ejections) while executing `7` live in-place P/D role shifts (`4P/4D -> 2P/6D` on `1K/1K`, `2P/6D -> 4P/4D` on `8K/1K`, and `4P/4D -> 1P/7D` on `1K/8K`).

### `1K/1K` concurrency sweep

| Concurrency | Stack | Total `tok/s/GPU` | Output `tok/s/GPU` | `tok/s/user` (`1 / median TPOT`) | Median TTFT (ms) | `p99` TTFT (ms) | Median ITL (ms) | `p99` ITL (ms) | Mean GPU power (W) | Mean GPU util (%) |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 8 | Narwhal Adaptive | 602.8 | 301.7 | 338.7 | 52.7 | 118.7 | 2.95 | 4.42 | 354.8 | 42.3 |
| 8 | Dynamo `8x` Agg | 645.0 | 322.8 | 350.8 | 29.3 | 45.4 | 2.87 | 4.05 | 406.0 | 59.7 |
| 8 | Dynamo `4/4` Disagg | 547.0 | 273.8 | 291.0 | 47.4 | 76.6 | 3.58 | 4.62 | 331.6 | 36.5 |
| 16 | Narwhal Adaptive | 967.9 | 481.3 | 245.0 | 56.0 | 105.8 | 4.04 | 5.24 | 369.9 | 45.7 |
| 16 | Dynamo `8x` Agg | 1148.9 | 571.3 | 300.2 | 30.9 | 51.6 | 3.00 | 4.55 | 478.6 | 77.6 |
| 16 | Dynamo `4/4` Disagg | 968.2 | 481.5 | 248.5 | 49.3 | 82.7 | 4.02 | 5.04 | 370.5 | 45.7 |
| 32 | Narwhal Adaptive | 1590.2 | 796.4 | 207.7 | 61.5 | 179.0 | 4.79 | 6.38 | 397.4 | 46.5 |
| 32 | Dynamo `8x` Agg | 1894.8 | 949.0 | 247.0 | 32.2 | 66.4 | 4.00 | 5.24 | 524.5 | 86.9 |
| 32 | Dynamo `4/4` Disagg | 1604.0 | 803.3 | 209.6 | 55.2 | 133.2 | 4.72 | 5.92 | 400.6 | 47.1 |
| 64 | Narwhal Adaptive | 2604.2 | 1300.1 | 167.3 | 69.2 | 283.4 | 5.89 | 8.38 | 441.1 | 48.1 |
| 64 | Dynamo `8x` Agg | 3186.5 | 1590.8 | 211.7 | 33.0 | 104.1 | 4.61 | 6.72 | 583.9 | 91.7 |
| 64 | Dynamo `4/4` Disagg | 2581.6 | 1288.8 | 169.4 | 61.7 | 212.2 | 5.85 | 7.88 | 439.4 | 47.8 |
| 128 | Narwhal Adaptive | 4202.6 | 2095.9 | 143.4 | 86.0 | 1519.8 | 6.98 | 13.15 | 501.0 | 53.6 |
| 128 | Dynamo `8x` Agg | 5081.3 | 2534.2 | 166.9 | 36.0 | 180.8 | 5.80 | 22.04 | 642.5 | 92.0 |
| 128 | Dynamo `4/4` Disagg | 4156.2 | 2072.8 | 137.4 | 71.9 | 369.6 | 7.29 | 9.74 | 486.2 | 49.7 |
| 256 | Narwhal Adaptive | 6692.6 | 3343.9 | 118.2 | 321.3 | 1995.6 | 8.84 | 39.31 | 589.4 | 65.2 |
| 256 | Dynamo `8x` Agg | 7916.1 | 3955.3 | 129.4 | 42.1 | 364.3 | 7.30 | 23.45 | 709.7 | 92.8 |
| 256 | Dynamo `4/4` Disagg | 6491.8 | 3243.6 | 106.3 | 87.4 | 639.0 | 9.37 | 13.76 | 538.9 | 52.4 |

### `8K/1K` concurrency sweep

| Concurrency | Stack | Total `tok/s/GPU` | Output `tok/s/GPU` | `tok/s/user` (`1 / median TPOT`) | Median TTFT (ms) | `p99` TTFT (ms) | Median ITL (ms) | `p99` ITL (ms) | Mean GPU power (W) | Mean GPU util (%) |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 8 | Narwhal Adaptive | 2831.6 | 318.1 | 361.2 | 187.4 | 755.4 | 2.66 | 3.96 | 424.0 | 59.7 |
| 8 | Dynamo `8x` Agg | 3022.5 | 339.6 | 382.9 | 91.4 | 965.4 | 2.61 | 2.83 | 486.0 | 81.2 |
| 8 | Dynamo `4/4` Disagg | 2661.6 | 299.0 | 336.0 | 118.7 | 1002.3 | 2.98 | 3.22 | 377.3 | 45.5 |
| 16 | Narwhal Adaptive | 4183.8 | 463.3 | 249.8 | 193.3 | 655.9 | 4.01 | 6.33 | 413.3 | 60.9 |
| 16 | Dynamo `8x` Agg | 5339.2 | 591.3 | 325.9 | 94.4 | 991.7 | 3.00 | 3.54 | 529.1 | 87.7 |
| 16 | Dynamo `4/4` Disagg | 4274.3 | 473.3 | 261.8 | 125.8 | 1008.0 | 3.75 | 4.32 | 389.9 | 48.6 |
| 32 | Narwhal Adaptive | 6910.6 | 772.3 | 213.4 | 206.1 | 960.1 | 4.56 | 12.97 | 452.6 | 59.7 |
| 32 | Dynamo `8x` Agg | 8190.8 | 915.4 | 249.8 | 98.8 | 1039.4 | 3.78 | 5.05 | 548.9 | 88.9 |
| 32 | Dynamo `4/4` Disagg | 6922.2 | 773.6 | 213.0 | 132.0 | 1084.8 | 4.60 | 5.75 | 435.0 | 49.7 |
| 64 | Narwhal Adaptive | 11096.0 | 1230.3 | 172.8 | 220.5 | 1600.5 | 5.52 | 22.75 | 505.5 | 60.4 |
| 64 | Dynamo `8x` Agg | 13027.4 | 1444.4 | 195.6 | 100.7 | 1068.1 | 4.60 | 25.14 | 620.2 | 90.7 |
| 64 | Dynamo `4/4` Disagg | 11027.3 | 1222.7 | 166.3 | 138.1 | 1109.2 | 5.82 | 20.73 | 478.1 | 50.1 |
| 128 | Narwhal Adaptive | 16915.0 | 1873.1 | 135.1 | 269.9 | 3367.6 | 6.93 | 38.41 | 580.0 | 61.8 |
| 128 | Dynamo `8x` Agg | 19466.7 | 2155.7 | 143.7 | 103.8 | 1132.2 | 5.88 | 52.69 | 671.2 | 88.7 |
| 128 | Dynamo `4/4` Disagg | 17366.5 | 1923.1 | 129.6 | 153.6 | 1949.4 | 7.34 | 22.31 | 551.5 | 54.9 |
| 256 | Narwhal Adaptive | 23965.8 | 2663.1 | 99.4 | 482.2 | 5725.7 | 9.23 | 69.89 | 626.9 | 62.5 |
| 256 | Dynamo `8x` Agg | 28226.4 | 3136.5 | 103.2 | 111.0 | 2270.2 | 7.50 | 60.97 | 745.3 | 88.2 |
| 256 | Dynamo `4/4` Disagg | 26221.8 | 2913.8 | 97.9 | 179.4 | 3753.2 | 9.51 | 25.02 | 635.1 | 60.0 |

### `1K/8K` concurrency sweep

| Concurrency | Stack | Total `tok/s/GPU` | Output `tok/s/GPU` | `tok/s/user` (`1 / median TPOT`) | Median TTFT (ms) | `p99` TTFT (ms) | Median ITL (ms) | `p99` ITL (ms) | Mean GPU power (W) | Mean GPU util (%) |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 8 | Narwhal Adaptive | 337.3 | 299.7 | 334.0 | 98.8 | 168.0 | 3.00 | 4.40 | 371.8 | 48.7 |
| 8 | Dynamo `8x` Agg | 365.2 | 324.5 | 345.5 | 30.6 | 45.4 | 2.91 | 4.27 | 425.0 | 65.2 |
| 8 | Dynamo `4/4` Disagg | 319.8 | 284.2 | 292.0 | 52.4 | 69.0 | 3.17 | 4.55 | 340.4 | 40.1 |
| 16 | Narwhal Adaptive | 544.0 | 483.3 | 241.7 | 103.7 | 779.3 | 4.05 | 5.60 | 374.5 | 48.1 |
| 16 | Dynamo `8x` Agg | 627.4 | 557.4 | 287.1 | 32.2 | 56.5 | 3.21 | 4.62 | 478.3 | 80.3 |
| 16 | Dynamo `4/4` Disagg | 524.1 | 465.6 | 235.2 | 54.8 | 85.2 | 4.32 | 5.03 | 364.6 | 46.3 |
| 32 | Narwhal Adaptive | 880.2 | 782.9 | 208.1 | 110.7 | 1204.9 | 4.75 | 6.50 | 397.2 | 47.3 |
| 32 | Dynamo `8x` Agg | 1082.3 | 962.7 | 249.3 | 33.5 | 71.6 | 4.04 | 5.21 | 540.5 | 95.6 |
| 32 | Dynamo `4/4` Disagg | 895.7 | 796.7 | 206.2 | 58.4 | 122.7 | 4.87 | 5.93 | 399.4 | 48.4 |
| 64 | Narwhal Adaptive | 1512.6 | 1344.4 | 172.5 | 121.0 | 1239.2 | 5.73 | 8.31 | 455.4 | 56.8 |
| 64 | Dynamo `8x` Agg | 1792.7 | 1593.4 | 206.8 | 34.2 | 107.3 | 4.82 | 6.21 | 598.6 | 96.9 |
| 64 | Dynamo `4/4` Disagg | 1463.5 | 1300.8 | 168.3 | 65.5 | 232.3 | 5.91 | 7.49 | 433.4 | 49.1 |
| 128 | Narwhal Adaptive | 2692.3 | 2391.9 | 157.9 | 151.3 | 1627.7 | 6.28 | 11.57 | 595.2 | 80.7 |
| 128 | Dynamo `8x` Agg | 2927.9 | 2601.2 | 167.7 | 37.2 | 184.1 | 5.90 | 7.74 | 661.0 | 97.6 |
| 128 | Dynamo `4/4` Disagg | 2318.8 | 2060.2 | 135.8 | 75.4 | 340.5 | 7.40 | 9.82 | 468.2 | 49.0 |
| 256 | Narwhal Adaptive | 4161.2 | 3698.5 | 123.5 | 319.6 | 3065.0 | 9.32 | 27.81 | 648.6 | 81.8 |
| 256 | Dynamo `8x` Agg | 4604.9 | 4092.9 | 132.8 | 43.1 | 473.5 | 7.43 | 11.04 | 728.3 | 97.2 |
| 256 | Dynamo `4/4` Disagg | 3632.1 | 3228.3 | 103.7 | 90.3 | 751.9 | 9.56 | 13.56 | 513.2 | 49.7 |

## `AgentX` (`agentx-harness==1.0.15`, `semianalysis_cc_traces_weka_062126_256k`, 1 h / point)

Each concurrency point runs unmodified `python3 -m infx.bench agentic` for `3,600 s` (`DURATION=3600`, `--max-context-length 262144`) after a full server stop, `0 MiB` GPU memory verification, and cold server restart. Per Fairness Rule 3, Dynamo runs with `AIPERF_HTTP_X_DYNAMO_SESSION_ID_FROM_CORRELATION_ID=true` and ZMQ worker KV-cache events (`enable_kv_cache_events: true`), while Narwhal routes standard OpenAI requests without session-affinity headers and keeps `spec.slo.tpotS: "0.045"` active.

Across all four 1-hour runs (`45,654` total warmup and profiled requests, `128` live reactive P/D role switches: `22` at `c=16`, `29` at `c=32`, `65` at `c=64`, `12` at `c=128`), Narwhal recorded `0` `HTTP 5xx` errors, `0` engine ejections, and `0` `InvalidInferenceResultError` dropped records (versus `180` dropped records across Dynamo `8x` Aggregated and `182` across Dynamo `4/4` Disaggregated).

| Concurrency | Stack | Output `tok/s/GPU` | Total `tok/s/GPU` | `tok/s/user` (`1 / median TPOT`) | vLLM prefix-cache hit (%) | Theoretical cache hit (%) | Median TTFT (ms) | `p99` TTFT (ms) | Median ITL (ms) | `p99` ITL (ms) | Dropped error records | Mean GPU power (W) | Mean GPU util (%) |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 16 | Narwhal Adaptive | 103.9 | 12080.6 | 295.0 | 85.52 | 96.51 | 279.9 | 1625.4 | 3.39 | 5.77 | 0 | 278.3 | 19.8 |
| 16 | Dynamo `8x` Agg | 106.1 | 12525.1 | 358.4 | 91.98 | 96.56 | 59.7 | 1041.8 | 2.79 | 3.49 | 12 | 299.1 | 27.9 |
| 16 | Dynamo `4/4` Disagg | 107.2 | 12659.6 | 357.1 | 88.22 | 96.55 | 98.8 | 704.7 | 2.80 | 4.19 | 9 | 291.1 | 26.2 |
| 32 | Narwhal Adaptive | 178.6 | 20021.3 | 224.2 | 79.54 | 96.38 | 314.8 | 2534.4 | 4.46 | 9.55 | 0 | 304.9 | 23.9 |
| 32 | Dynamo `8x` Agg | 193.5 | 21327.1 | 357.1 | 88.06 | 96.30 | 68.7 | 1394.6 | 2.80 | 5.80 | 29 | 374.0 | 49.1 |
| 32 | Dynamo `4/4` Disagg | 190.3 | 21160.8 | 317.5 | 86.30 | 96.36 | 103.4 | 772.7 | 3.15 | 4.78 | 28 | 332.6 | 37.9 |
| 64 | Narwhal Adaptive | 407.7 | 37818.3 | 171.2 | 62.28 | 95.34 | 368.4 | 3267.4 | 5.84 | 18.38 | 0 | 419.8 | 38.9 |
| 64 | Dynamo `8x` Agg | 444.6 | 41204.3 | 267.4 | 79.16 | 95.30 | 96.6 | 1915.8 | 3.74 | 11.28 | 60 | 519.1 | 83.0 |
| 64 | Dynamo `4/4` Disagg | 432.3 | 40071.5 | 226.2 | 79.81 | 95.30 | 110.4 | 1302.3 | 4.42 | 5.68 | 49 | 384.7 | 47.8 |
| 128 | Narwhal Adaptive | 689.9 | 67987.1 | 124.5 | 48.60 | 95.55 | 557.5 | 7335.0 | 8.02 | 16.07 | 0 | 619.9 | 59.9 |
| 128 | Dynamo `8x` Agg | 763.2 | 76032.5 | 188.7 | 69.15 | 95.58 | 154.8 | 2866.0 | 5.30 | 23.58 | 79 | 635.6 | 91.1 |
| 128 | Dynamo `4/4` Disagg | 770.9 | 76983.5 | 189.8 | 68.96 | 95.58 | 138.6 | 3028.9 | 5.27 | 7.43 | 96 | 509.4 | 59.5 |

## Reproduction commands

### 1. `infx.bench fixed-seq` sweep (`1K/1K`, `8K/1K`, `1K/8K`)

```bash
export PYTHONPATH=/path/to/InferenceX/inferencex-e2e
export OPENAI_API_KEY=EMPTY
export TOKENIZER=<model-dir>
export RANDOM_RANGE_RATIO=0.8
export SRT_FRONTEND_HOST=127.0.0.1
export SRT_FRONTEND_PORT=8000
export PREFILL_NUM_WORKERS=4 PREFILL_TP=1 PREFILL_PP_SIZE=1 PREFILL_PCP_SIZE=1 PREFILL_DWDP_SIZE=1
export DECODE_NUM_WORKERS=4 DECODE_TP=1 DECODE_PP_SIZE=1 DECODE_PCP_SIZE=1

for SHAPE in "1024 1024" "8192 1024" "1024 8192"; do
  read -r ISL OSL <<< "$SHAPE"
  ISL="$ISL" OSL="$OSL" CONC_LIST="8 16 32 64 128 256" \
    python3 -m infx.bench fixed-seq srt-sweep --logs-dir ./fixed-seq-logs
done
```

### 2. `infx.bench agentic` (`AgentX` 1-hour run per cold-restarted server)

```bash
# Restart the target stack from 0 MiB GPU usage before each CONC in 16 32 64 128.
export PYTHONPATH=/path/to/InferenceX/inferencex-e2e
export OPENAI_API_KEY=EMPTY
export EVAL_ONLY=false IS_MULTINODE=false PRECISION=fp8 KV_OFFLOADING=none
export GPU_COUNT=8 TP=1 EP_SIZE=1 DP_ATTENTION=false RUNNER_TYPE=b200
export MODEL=Qwen/Qwen4-35B-A3B-FP8 SERVED_MODEL_NAME=Qwen/Qwen4-35B-A3B-FP8
export TOKENIZER=<model-dir> MODEL_PREFIX=qwen4
export WEKA_LOADER_OVERRIDE=semianalysis_cc_traces_weka_062126_256k
export DURATION=3600 CONC=64
export SRT_FRONTEND_HOST=127.0.0.1 SRT_FRONTEND_PORT=8000
export ENABLE_AGENTX_POWER=0 REQUIRE_POWER=0 AIPERF_EXPERIMENTAL_FAST=0
export AIPERF_DYNAMO_SESSION_TIMEOUT_SECONDS=1800
# Set true on Dynamo, false on Narwhal:
export AIPERF_HTTP_X_DYNAMO_SESSION_ID_FROM_CORRELATION_ID=false
export AIPERF_USE_DYNAMO_CONV_AWARE_ROUTING=0
export AIPERF_MAX_CONTEXT_LENGTH=262144
export RESULT_DIR=./agentx-c64 RESULT_FILENAME=agentx_c64 AGENTIC_OUTPUT_DIR=./agentx-agg

python3 -m infx.bench agentic
```
