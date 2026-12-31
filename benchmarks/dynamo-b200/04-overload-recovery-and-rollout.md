# Track 4: Overload Protection, Worker `SIGKILL` Recovery, and Live Rolling Upgrades

Status: **Complete** (Task 5, `#1370`).

## 1. 15-minute open-loop overload step (`0.7x -> 1.4x -> 0.7x` capacity)

Each stack runs from a cold server start (`0 MiB` verified across all 8 B200 GPUs) through `tools/measurement/benchmark_runner.py` and `tools/measurement/phase_trace.py` on the `p8k_1k` workload (`5,655` prompt words / `1,024` output tokens, `~8K/1K`, Poisson arrivals, `TTFT <= 2.1 s`, `TPOT <= 45 ms`, `1 Hz` DCGM hardware joule counter sampling) across three continuous 300-second windows (`900 s` total, `28,311` offered requests, zero server restarts):

1. **`baseline_0p7x` (`0–300 s`):** `23.5 req/s` (`0.7x` of `4P/4D` steady capacity, `7,067` offered)
2. **`spike_1p4x` (`300–600 s`):** `47.0 req/s` (`1.4x` of `4P/4D` steady capacity, `14,127` offered)
3. **`recover_0p7x` (`600–900 s`):** `23.5 req/s` (`7,117` offered; `recovery_to_ttft_slo_s` measures elapsed time from `t = 600 s` until 5 consecutive completed requests achieve `TTFT <= 2.1 s`)

### Summary comparison

| Configuration | `1.4x` Spike SLO Goodput (`req/s`) | Admitted `p50` / `p99` TTFT in Spike (ms) | `HTTP 429` Count (Spike / Total) | Timeout / `5xx` Count | Recovery Time to `< 2.1 s` TTFT (s) | Post-Spike `0.7x` Attainment (`%`) | 15-Min Total Goodput (`req/s`) | 15-Min `Wh / 1k` Goodput Tok |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Narwhal (predictive admission)** | **`19.99`** (`42.4%`) | **`1,949` / `3,709`** | `3,813` / `4,135` | **`0` / `0`** | **`0.44`** | **`95.5%`** (`1,350 ms` `p99` TTFT) | **`22.06`** (`70.1%`) | **`0.073`** |
| **Dynamo `8x` Aggregated** | `8.54` (`18.1%`) | `5,026` / `8,707` | `0` / `0` | `0` / `0` | `11.34` | `96.4%` (`5,972 ms` `p99` TTFT) | `18.32` (`58.2%`) | `0.102` |
| **Dynamo `4/4` Disaggregated** | `1.98` (`4.2%`) | `38,313` / `74,112` | `0` / `0` | `0` / `0` | `194.07` | `35.3%` (`73,181 ms` `p99` TTFT) | `11.31` (`35.9%`) | `0.149` |

### Per-phase breakdown

| Configuration | Phase (`300 s`) | Offered | Within SLO (`%`) | Goodput (`req/s`) | `HTTP 200` | `HTTP 429` | `HTTP 5xx` | `p50` / `p99` TTFT (ms) | `p50` / `p99` TPOT (ms) | `Wh / 1k` Goodput Tok |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Narwhal** | `baseline_0p7x` | `7,067` | `100.0%` | `23.56` | `7,067` | `0` | `0` | `299` / `727` | `9.5` / `10.9` | `0.068` |
| **Narwhal** | `spike_1p4x` | `14,127` | **`42.4%`** | **`19.99`** | `10,314` | `3,813` | `0` | `1,949` / `3,709` | `11.4` / `12.4` | **`0.091`** |
| **Narwhal** | `recover_0p7x` | `7,117` | **`95.5%`** | `22.65` | `6,795` | `322` | `0` | `314` / `1,350` | `9.3` / `9.8` | **`0.068`** |
| **Dynamo `8x` Agg** | `baseline_0p7x` | `7,067` | `100.0%` | `23.56` | `7,067` | `0` | `0` | `133` / `196` | `8.7` / `14.7` | `0.079` |
| **Dynamo `8x` Agg** | `spike_1p4x` | `14,127` | `18.1%` | `8.54` | `14,127` | `0` | `0` | `5,026` / `8,707` | `21.5` / `21.9` | `0.261` |
| **Dynamo `8x` Agg** | `recover_0p7x` | `7,117` | `96.4%` | `22.87` | `7,117` | `0` | `0` | `141` / `5,972` | `8.8` / `15.8` | `0.079` |
| **Dynamo `4/4` Disagg** | `baseline_0p7x` | `7,067` | `100.0%` | `23.56` | `7,067` | `0` | `0` | `196` / `296` | `9.5` / `11.4` | `0.068` |
| **Dynamo `4/4` Disagg** | `spike_1p4x` | `14,127` | `4.2%` | `1.98` | `14,127` | `0` | `0` | `38,313` / `74,112` | `13.3` / `14.0` | `1.207` |
| **Dynamo `4/4` Disagg** | `recover_0p7x` | `7,117` | `35.3%` | `8.38` | `7,117` | `0` | `0` | `16,555` / `73,181` | `13.0` / `13.6` | `0.196` |

Even though `Dynamo 8x` Aggregated has higher raw stationary capacity (`40+ req/s`), accepting all `14,127` `47.0 req/s` requests without admission control queued every request behind the spike, dropping SLO goodput during the spike to `8.54 req/s` (`2.34x` below Narwhal's `19.99 req/s`) and requiring `11.34 s` (`25.9x` longer than Narwhal's `0.44 s`) to drain back under `2.1 s` TTFT. On `Dynamo 4/4` Disaggregated, unbounded prefill queueing collapsed spike goodput to `1.98 req/s` (`10.1x` below Narwhal) and spilled `3.23 minutes` (`194.07 s`) into the `0.7x` recovery phase.

### Mixed `P0` and `P2` priority admission and decode preemption (`v0.67.0`)

`Narwhal` `v0.67.0` (`d328f64d8`) separates traffic into `P0` (`critical`), `P1` (`standard`), and `P2` (`background`) queues using the `x-narwhal-priority` request header. To measure priority isolation under `1.4x` overload, the `900 s` `p8k_1k` schedule ran with `50%` `P0` (`14,156`) and `50%` `P2` (`14,155`) requests. This shared `Qwen4-35B` deployment kept `--kv-offloading-size 64` enabled across all `8` engines.

| Priority Class | Phase (`300 s`) | Offered | Within SLO (`%`) | Goodput (`req/s`) | `HTTP 200` | `HTTP 429` | Preempted | `HTTP 5xx` | `p50` / `p99` TTFT (ms) | `p50` / `p99` TPOT (ms) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **`P0` (`critical`)** | `baseline_0p7x` | `3,534` | **`94.71%`** | **`11.16`** | `3,443` | `91` | **`0`** | **`0`** | `1,117` / `2,307` | **`8.37` / `14.89`** |
| **`P0` (`critical`)** | `spike_1p4x` | `7,063` | **`43.73%`** | **`10.30`** | `3,853` | `3,182` | **`0`** | `1` | `1,789` / `2,831` | **`9.15` / `19.74`** |
| **`P0` (`critical`)** | `recover_0p7x` | `3,559` | **`90.67%`** | **`10.76`** | `3,350` | `195` | **`0`** | `14` | `1,178` / `2,588` | **`8.74` / `15.70`** |
| **`P2` (`background`)** | `baseline_0p7x` | `3,533` | `36.26%` | `4.27` | `3,224` | `120` | `119` | `70` | `1,359` / `2,744` | `47.93` / `90.85` |
| **`P2` (`background`)** | `spike_1p4x` | `7,064` | `7.38%` | `1.74` | `2,364` | `3,675` | **`1,022`** | `3` | `2,208` / `3,770` | `43.08` / `98.32` |
| **`P2` (`background`)** | `recover_0p7x` | `3,558` | `35.19%` | `4.17` | `2,947` | `256` | `338` | `17` | `1,416` / `2,896` | `45.08` / `74.80` |

Across `15` minutes, the router preempted **`0` of `14,156` `P0` requests** and aborted **`1,479` `P2` decode streams** (`1,022` during `spike_1p4x`). During the `47.0 req/s` spike, `P0` achieved **`5.92x` higher SLO goodput** than `P2` (`10.30` vs. `1.74 req/s`) and **`19.74 ms` `p99` TPOT**. When load returned to `23.5 req/s` at `t = 600 s`, aggregate TTFT recovered under `2.1 s` in **`0.21 s`** (`90.67%` `P0` attainment). Continuous `--kv-offloading-size 64` host-cache block writes added background PCIe traffic under `47.0 req/s` `8K/1K` prefills on this shared deployment.

---

## 2. Mid-flight worker `SIGKILL` recovery under steady `0.7x` load

Both stacks run on the colocated 8x B200 host with `UCX_CUDA_IPC_CACHE=n` under steady `0.7x` `p8k_1k` open-loop load (`23.5 req/s`, `8K/1K`). At `t = 30.3 s` (`t = 30.1 s` on Dynamo), one active prefill engine (`1` of `4`) and, in a separate cold-restarted run, one active decode engine (`1` of `4`) receives `SIGKILL` (`docker kill -s KILL` on Narwhal; `kill -9` on the target worker process tree under a per-worker auto-respawn supervisor on Dynamo `4/4`):

| Configuration | Killed Role (Engine / GPU) | Offered | Within SLO (`%`) | Crash-Instant `5xx` / Stream Drops | Colocated IPC Unmap `504`s | Time to Eject (s) | Dead GPU HBM Freed (`MiB` Left) | Time to Readmit After Restart (s) | End-to-End Kill to `8/8` Active (s) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Narwhal (`individual` policy)** | Prefill (`n1` / GPU `0`) | `9,913` (`420 s`) | **`98.1%`** | **`0` `5xx` / `0` drops** | `166` (`7.9 s` window) | `13.07` | **`91.99 s` (`6 MiB`)** | **`287.45`** | **`379.44`** (`8/8` `4P/4D`) |
| **Narwhal (`individual` policy)** | Decode (`n5` / GPU `4`) | `9,859` (`420 s`) | **`96.4%`** | **`0` `5xx` / `58` active streams** | `177` (`8.1 s` window) | `11.52` | **`90.17 s` (`6 MiB`)** | **`290.07`** | **`380.25`** (`8/8` `3P/5D`) |
| **Dynamo `4/4` Disagg (supervised)** | Prefill (`worker-0` / GPU `0`) | `6,992` (`300 s`) | `99.9%` (at `3P/4D`) | `4` `HTTP 503` / `0` drops | `0` (never unmapped) | `0.02` | **Never (`166,084 MiB` pinned)** | **Failed (`3x` OOM `rc=1`)** | **Never readmitted (`7/8` GPUs)** |
| **Dynamo `4/4` Disagg (supervised)** | Decode (`worker-4` / GPU `4`) | `6,987` (`300 s`) | `99.9%` (at `4P/3D`) | `6` `HTTP 503` / `0` drops | `0` (never unmapped) | `0.02` | **Never (`164,634 MiB` pinned)** | **Failed (`3x` OOM `rc=1`)** | **Never readmitted (`7/8` GPUs)** |

### Cause of the single-host CUDA IPC recovery difference

- **Dynamo `4/4` Disaggregated:** Even with `UCX_CUDA_IPC_CACHE=n` exported, Dynamo's `NixlConnector` configures no peer `engine_ttl` and runs no peer-release sweep. Surviving peers (`worker-4..7` or `worker-0..3`) keep the dead worker's `164.6–166.1 GiB` CUDA IPC HBM allocation mapped indefinitely. Every respawn attempt (`attempt=2, 3, 4` at `5 s` intervals) exits `rc=1` on startup because GPU `0` (or GPU `4`) has `< 18 GiB` free HBM, leaving the node permanently degraded at `7/8` GPUs until all 8 workers restart together.
- **Narwhal:** Setting `UCX_CUDA_IPC_CACHE=n` enables `engine_ttl: 60` on vLLM's `NixlConnector`, and the router's `PeerRelease` loop actively probes live consumers after ejection so expired CUDA IPC handles unmap (`122,984 MiB -> 6 MiB` in `90.2–92.0 s`). During the ~8-second kernel driver unmap of `123 GiB` HBM3e (`t = 109.4–117.3 s` on prefill, `t = 107.7–115.8 s` on decode), colocated NVLink transfers pause past `first_token_timeout_s = 1.47 s` (`166` and `177` `HTTP 504`s; `0` `5xx` outside that 8-second driver unmap window). Once freed to `6 MiB`, `narwhal deploy run` restarts only the dead container and the router's automatic readmission verification returns the engine to `8/8` active serving.

---

## 3. Live 8-engine rolling upgrade (`narwhal deploy roll`)

Starting from a clean 8-engine deployment on `sha256:a9100101b17974bd0c03e449db40971529a894639cc9d2af8a86ce7f18b217b7`, `narwhal deploy roll` upgraded every engine one at a time on SSH host `node-1` to `sha256:284e067c6a600e9c5f1bb55e0c75c590f3a900300095f22fb622b23cfa9ad61c` (`build c315ae1f28b3f85a`) while an open-loop client drove continuous `8K/512` streaming traffic at `3.0 req/s` (`~0.7x` of the single-prefill dual-build transition floor, `12,688` offered requests over `4,200 s`):

| Operation | Engines Rolled & Promoted | Rollout Order | Offered Requests | Within SLO (`%`) | `HTTP 200` Completed (`0` Drops) | Colocated IPC Unmap `HTTP 504` | `p50` / `p99` TTFT (ms) | `p50` / `p99` TPOT (ms) | Rollout Wall Time (s) |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `narwhal deploy roll` (SSH host `node-1`) | **`8 / 8`** (`promoted: true`) | `n1, n5` (pair) `-> n2 -> n3 -> n6 -> n7 -> n4 -> n8` | `12,688` | **`99.65%`** (`12,644`) | **`12,644 / 12,644`** (`0` `incomplete_stream`) | `44` (`0` across final `6` engines) | **`139.3` / `238.9`** | **`3.07` / `4.70`** | `4,591` |

- **Zero dropped streams across 8 container replacements:** All `12,644` admitted `HTTP 200` streaming requests drained cleanly to `[DONE]` (`0` `incomplete_stream`).
- **Single-host CUDA IPC unmap note:** All `44` `HTTP 504` responses (`0.35%` of offered) occurred during the initial candidate-pair setup (`27` in `t = 144.3–152.1 s` when `246 GiB` of colocated CUDA IPC memory unmapped in the kernel driver for `(n1, n5)`, and `17` in `t = 944.1–948.8 s` when `(n1, n5)` calibrated and joined `c315ae1f28b3f85a`). Rolling the remaining six engines (`n2`, `n3`, `n6`, `n7`, `n4`, `n8`) and promoting `c315ae1f28b3f85a` recorded **`0` `HTTP 5xx` responses** across the final 55 minutes.

---

## 4. Control-plane operational footprint (single-node / SSH multi-host)

| Capability | Narwhal (`v0.64.0`+) | NVIDIA Dynamo (`v1.8.0`) |
| --- | --- | --- |
| **External coordination daemons on SSH hosts** | **`0`** (in-router state + per-engine attestation sidecar) | **`2` required** (`etcd` + `NATS` JetStream) |
| **Live P/D role change mechanism** | Sub-second in-place HTTP role flip (`<= 0.3 ms` once drained, `0` weight reloads, `8/8` GPUs stay loaded) | Static role at worker launch (or worker teardown + checkpoint reload via Planner) |
| **Colocated NVLink `SIGKILL` GPU recovery** | `PeerRelease` + `engine_ttl: 60` frees dead CUDA IPC HBM to `6 MiB` (`~91 s`) and readmits to `8/8` | Surviving `NixlConnector` peers hold `~165 GiB` CUDA IPC HBM indefinitely; respawns OOM until full-node restart |
| **Live engine image upgrade without Kubernetes** | Built-in `narwhal deploy roll` (dual-build fencing, incremental calibration, automatic rollback on gate failure) | Not built-in outside Kubernetes rolling deployments |

---

## Reproduction commands

### 1. 15-minute overload step (`phases-overload.json`)

```json
{
  "schema": 1,
  "endpoint": "/v1/chat/completions",
  "seed": 42,
  "request_timeout_s": 180.0,
  "slo": {
    "ttft_s": 2.1,
    "tpot_s": 0.045,
    "share": 0.95
  },
  "phases": [
    {
      "name": "baseline_0p7x",
      "duration_s": 300.0,
      "rate_rps": 23.5,
      "input_tokens": 5655,
      "output_tokens": 1024,
      "arrival": "poisson"
    },
    {
      "name": "spike_1p4x",
      "duration_s": 300.0,
      "rate_rps": 47.0,
      "input_tokens": 5655,
      "output_tokens": 1024,
      "arrival": "poisson"
    },
    {
      "name": "recover_0p7x",
      "duration_s": 300.0,
      "rate_rps": 23.5,
      "input_tokens": 5655,
      "output_tokens": 1024,
      "arrival": "poisson"
    }
  ]
}
```

```bash
# Run against Narwhal (set x-narwhal-priority: critical and background across a 50/50 stream split for the mixed P0/P2 run):
python3 tools/measurement/benchmark_runner.py \
  --base http://127.0.0.1:8000 \
  --router-token-env NARWHAL_ROUTER_TOKEN \
  --model Qwen/Qwen4-35B-A3B-FP8 \
  --plan plan-overload.json \
  --out ./overload-narwhal

# Run against Dynamo (8x Agg or 4/4 Disagg):
python3 tools/measurement/benchmark_runner.py \
  --endpoint-url http://127.0.0.1:8600 \
  --backend vllm \
  --engine-metrics http://127.0.0.1:8681/metrics \
  --engine-metrics http://127.0.0.1:8682/metrics \
  --engine-metrics http://127.0.0.1:8683/metrics \
  --engine-metrics http://127.0.0.1:8684/metrics \
  --engine-metrics http://127.0.0.1:8685/metrics \
  --engine-metrics http://127.0.0.1:8686/metrics \
  --engine-metrics http://127.0.0.1:8687/metrics \
  --engine-metrics http://127.0.0.1:8688/metrics \
  --model Qwen/Qwen4-35B-A3B-FP8 \
  --plan plan-overload.json \
  --out ./overload-dynamo
```

### 2. Worker `SIGKILL` recovery and live rolling image upgrade

```bash
# Mid-flight SIGKILL of an active Narwhal engine (requires UCX_CUDA_IPC_CACHE=n on single-host fleets):
docker kill -s KILL <narwhal-engine-container>
# Once PeerRelease frees the dead GPU (< 1 GiB in nvidia-smi after ~90 s), restart and readmit the stopped engine:
narwhal deploy run --release-manifest narwhal-release-manifest.json
narwhal fleet status

# Live 8-engine rolling upgrade after updating spec.engines.image in narwhal-fleet.yaml:
narwhal deploy roll --format json
narwhal fleet status
```
