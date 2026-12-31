# Track 5: Live Dynamo SLA Planner vs. Narwhal In-Place `TP2` Role Switching (`Qwen3-235B-A22B-FP8`)

Status: **Complete** (Task 6, `#1388`).

## Experimental setup

Track 5 evaluates live P/D rescaling on `Qwen/Qwen3-235B-A22B-FP8` (`222.6 GiB` FP8 checkpoint, `22B` active MoE parameters, `treeSha256: 6dff57f82af38c95d33a4fd3c7a353894d0cc95829eb526a82ef0416ee23c604`) across four `TP2` engines (`TP2 x 4`, `111.3 GiB` weights per GPU) on one 8x NVIDIA B200 node (`183,359 MiB` HBM3e per GPU, NVLink fabric, `1 Hz` DCGM hardware joule counter and utilization sampling).

- **Engine rootfs & runtime parity:** Both stacks run the pinned `nvcr.io/nvidia/ai-dynamo/vllm-runtime:1.8.0` engine rootfs (`sha256:1f14c8c30c9d67b1d34ffd9df2b56749280c3387614360c5a83105b56788f315`; Narwhal adds a `USER 0:0` wrapper layer `sha256:a021e4913270a0071b04c8435cf5deb9bc2d559ccb86e70842216639c7c9af62` with zero package changes) at `--tensor-parallel-size 2`, `--max-model-len 32768`, `--max-num-seqs 128`, `--block-size 128`, `--gpu-memory-utilization 0.90`, `--enable-prefix-caching`, `NCCL_NVLS_ENABLE=0`, `TORCH_SYMM_MEM_DISABLE_MULTICAST=1`, and `VLLM_FLASHINFER_ALLREDUCE_BACKEND=trtllm`.
- **Preflight & KV transport:** Narwhal passes all `12 / 12` directed `TP2` `narwhal-check` KV transfer pairs over NVLink `cuda_ipc` (`0.0014 s` median router overhead). Each `8.8K`-token request carries `1.70 GiB` of `Qwen3-235B` GQA KV state (`94` layers).
- **Live Dynamo SLA Planner (`dynamo.planner`):** Runs `python3 -m dynamo.planner` (`optimization_target="sla"`, `AIConfigurator 0.12.0` on `b200_sxm` `vllm` at `tp=2`, `min_gpu_budget=8`, `max_gpu_budget=8`, `prefill_engine_num_gpu=2`, `decode_engine_num_gpu=2`, `prefill_min_endpoint=1`, `decode_min_endpoint=1`, `throughput_adjustment_interval_seconds=30`, `ttft_ms=2500.0`, `itl_ms=70.0`, `environment="virtual"`) connected to live Prometheus (`dynamo.frontend` metrics) and per-worker `DYN_FPM_TRACE=1` ZMQ forward-pass telemetry. A `VirtualConnectorClient` actuator receives Planner `(num_prefill, num_decode)` scaling decisions, drains and stops excess `TP2` `dynamo.vllm` workers, verifies GPU memory release via `nvidia-smi`, spawns replacement `TP2` workers, waits for `/health` (`HTTP 200`), and calls `client.complete(event)`.
- **SLO targets & cold-start isolation:** Primary scoring uses `TTFT <= 2.5 s` and interactive `TPOT <= 35 ms` (`>= 28.6 tok/s/user`); relaxing `TPOT` to `70 ms` (`dynamo.planner`'s `itl_ms`) is also verified below. Every run starts from a verified `0 MiB` state across all 8 GPUs and an 8-request warmup (`HTTP 200 x 8`), with zero manual restarts during the 45-minute trace.

---

## Stationary capacity calibration (`TP2 x 4`, `TTFT <= 2.5 s`, `TPOT <= 35 ms`)

Open-loop Poisson calibration runs (`75 s` for `p8k_1k` and `agentic`, `160 s` for `d1k_8k`, `60 s` for `burst`) map the steady-state envelope of each `TP2 x 4` configuration:

| Workload (`in/out` prompt words / max tokens) | Configuration | Target Rate (`req/s`) | Within SLO (`%`) | Goodput (`req/s`) | `p50` / `p99` TTFT (ms) | `p50` / `p99` TPOT (ms) | `Wh / 1k` Goodput Tok | End Split / Note |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| **`p8k_1k`** (`5,655`w / `1,024`t, `~8K/1K`) | **Narwhal Adaptive** | `3.30` | **`98.3%`** | `3.05` | `414` / `689` | `20.2` / `21.9` | `0.604` | `2P/2D` |
| `p8k_1k` | Dynamo `2/2` Static | `3.30` | `100.0%` | `3.11` | `385` / `662` | `20.4` / `22.0` | `0.598` | Static `2P/2D` |
| `p8k_1k` | Dynamo `4x TP2` Agg | `3.30` | `100.0%` | `3.11` | `316` / `343` | `19.9` / `22.9` | `0.697` | `+15.4%` energy vs. Narwhal |
| **`d1k_8k`** (`700`w / `8,192`t, `~1K/8K`) | **Narwhal Adaptive** | `0.95` | **`96.8%`** | `0.96` | `97` / `179` | `18.6` / `19.5` | `0.352` | Flips `2P/2D -> 1P/3D` (`100.0%` at `0.80`) |
| `d1k_8k` | Dynamo `2/2` Static | `0.95` | `100.0%` | `0.99` | `102` / `162` | `21.7` / `22.8` | `0.306` | Static `2P/2D` (`100.0%` at `0.80`) |
| `d1k_8k` | Dynamo `4x TP2` Agg | `0.95` | `100.0%` | `0.99` | `84` / `97` | `18.1` / `19.3` | `0.381` | `+21.3%` energy at `0.80` (`0.427` vs. `0.352`) |
| **`agentic`** (`8,500`w, `80%` prefix / `512`t) | **Narwhal Adaptive** | `4.40` / `5.00` | **`98.1%`** / **`95.3%`** | `4.23` / `4.81` | `627` / `1,817` | `20.8` / `21.8` | `0.828` | `2P/2D` (latencies shown at `5.00 req/s`) |
| `agentic` | Dynamo `2/2` Static | `4.40` / `5.00` | `94.4%` / `100.0%` | `4.07` / `5.05` | `271` / `3,069` | `19.4` / `21.9` | `0.818` | `3.07 s` `p99` TTFT tail at `4.40 req/s` |
| `agentic` | Dynamo `4x TP2` Agg | `4.40` / `5.00` | `100.0%` / `100.0%` | `4.31` / `5.05` | `288` / `671` | `19.6` / `27.9` | `0.938` | `27.9 ms` `p99` TPOT at `4.40 req/s` |
| **`burst`** (`10,900`w / `256`t, `~16K/256`) | **Narwhal Adaptive** | `2.40` / `3.00` | **`96.3%`** / **`93.7%`** | `2.17` / `2.72` | `810` / `1,943` | `16.4` / **`21.5`** | `2.541` | Flips `-> 3P/1D` (`21.0–21.5 ms` `p99` TPOT) |
| `burst` | Dynamo `2/2` Static | `2.40` / `3.00` | **`82.2%`** / **`60.3%`** | `1.85` / `1.75` | `1,794` / `5,264` | `12.7` / `17.3` | `3.969` | Prefill saturates at `2P` (`5.26 s` `p99` TTFT) |
| `burst` | Dynamo `4x TP2` Agg | `2.40` / `3.00` | `100.0%` / **`92.5%`** | `2.25` / `2.68` | `805` / `1,488` | `18.3` / **`40.7`** | `2.625` | **`40.7 ms` `p99` TPOT** at `3.00` (`1.89x` Narwhal) |

---

## Continuous 45-minute (`2,700 s`) multi-phase workload traces

Using the calibrated `TP2 x 4` capacity envelope, the continuous 45-minute trace drives four consecutive Poisson phases (`7,422` offered requests, `seed = 42`, `request_timeout_s = 420 s`):

1. **`p8k_1k` (`0–660 s`):** `3.00 req/s`, `~8K` input / `1,024` output tokens (`1,966` offered)
2. **`d1k_8k` (`660–1,380 s`):** `0.85 req/s`, `~1K` input / `8,192` output tokens (`598` offered)
3. **`agentic` (`1,380–2,040 s`):** `4.50 req/s`, `~12K` input (`80%` shared prefix across `64` sessions) / `512` output tokens (`3,064` offered)
4. **`burst` (`2,040–2,700 s`):** `2.70 req/s`, `~16K` input / `256` output tokens (`1,794` offered)

### Aggregate comparison across all 45-minute `Qwen3-235B-A22B-FP8` (`TP2 x 4`) runs

`Dynamo + Live SLA Planner` was tested under all three colocated KV transport regimes: (A) default NVLink `cuda_ipc` without peer recycling (which deadlocks worker respawn after the first prefill scale-down), (B) NVLink `cuda_ipc` with automatic peer recycling (`--release-pinned-peers`) so Planner keeps full `900 GB/s` NVLink bandwidth and `0.90` HBM across all 45 minutes, and (C) non-pinning `UCX_TLS=tcp,sm,self,cuda_copy`.

| Configuration (`TP2 x 4`) | Role Changes | Offered | Within SLO (`%`) | Goodput (`req/s`) | `HTTP 200` | `HTTP 429` | `HTTP 5xx` | `404` / Timeouts | `p50` / `p99` TTFT (ms) | `p50` / `p99` TPOT (ms) | `Wh / 1k` Goodput Tok | Mean GPU Power (W) | GPU Busy (`%`) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Narwhal Adaptive (`NVLink cuda_ipc`)** | **`3` in-place** | `7,422` | `6,638` (**`89.44%`**) | **`2.46`** | `6,639` | `783` | **`0`** | **`0` / `0`** | `622` / `2,013` | **`20.0` / `23.2`** | **`0.548`** | `749.9` | `76.5` |
| **Dynamo `4x TP2` Aggregated** | `0` | `7,422` | `7,396` (`99.65%`) | `2.74` | `7,422` | `0` | `0` | `0` / `0` | `319` / `1,087` | `20.6` / **`31.4`** | `0.577` | `858.2` | `99.4` |
| **Dynamo `2/2` Static (`NVLink cuda_ipc`)** | `0` | `7,422` | `3,951` (`53.23%`) | `1.46` | `7,422` | `0` | `0` | `0` / `0` | `2,044` / `129,765` | `23.0` / `32.4` | `0.591` | `714.7` | `71.5` |
| **Dynamo + Live SLA Planner (`NVLink cuda_ipc` + peer recycle)** | `4` restarts | `7,422` | `967` (**`13.03%`**) | **`0.36`** | `3,117` | `0` | **`511`** | `3,201` / `593` | `71,511` / `284,847` | `18.0` / `25.1` | `0.694` | `545.6` | `52.3` |
| **Dynamo + Live SLA Planner (`cuda_copy`, non-pinning)** | `1` restart | `7,422` | `0` (**`0.00%`**) | `0.00` | `1,090` | `0` | `5` | `0` / `7,109` | `321,023` / `404,483` | `18.7` / `35.9` | `n/a` | `339.9` | `22.8` |
| **Dynamo + Live SLA Planner (default `cuda_ipc`, unassisted)** | `1` (blocked) | — | **Respawn blocked** | — | — | — | — | — | — | — | — | — | — |

- **Relaxing `TPOT` to `70 ms` (`dynamo.planner` `itl_ms` target):** On `Dynamo + Live SLA Planner (NVLink cuda_ipc + peer recycle)`, `0` requests missed `TPOT` (`tpot_exceeded = 0`, `both_exceeded = 0`); all `6,455` misses came from `ttft_exceeded` (`2,150`), `HTTP 404` during worker teardown (`3,201`), client timeouts (`593`), and `HTTP 503`/`500` worker restart errors (`511`). Scoring at `TPOT <= 70 ms` leaves `Dynamo + Live SLA Planner` unchanged at **`13.03%`** (`967 / 7,422`) vs. Narwhal Adaptive's **`89.44%`** (`6.83x` higher SLO goodput on Narwhal), and shifts `Dynamo 2/2 Static` by only `2` requests (`53.23% -> 53.26%`).
- **Admitted request precision on Narwhal:** Out of `6,639` admitted `HTTP 200` requests on Narwhal Adaptive, **`6,638` (`99.985%`)** met both `TTFT <= 2.5 s` and `TPOT <= 35 ms`, with `0` `HTTP 5xx` errors and `0` timeouts.
- **Decode tail isolation vs. `Dynamo 4x TP2` Aggregated:** `Dynamo 4x TP2` Aggregated consumes `+14.4%` higher mean board power (`858.2 W` vs. `749.9 W` per GPU, `+5.3%` higher `Wh / 1k` overall and `+10.3%` to `+16.5%` higher `Wh / 1k` on `burst`, `d1k_8k`, and `p8k_1k`) while chunked prefills push `p99` TPOT to `31.4 ms` (`33.5 ms` in `agentic` and `31.8 ms` in `burst`, vs. `23.6 ms` and `21.8 ms` on Narwhal). Track 6 (`06-sla-cliff-and-unit-economics.md`) quantifies how this `p99` TPOT gap separates the two stacks at `TPOT <= 20–25 ms`.

### Per-phase breakdown (`TTFT <= 2.5 s`, `TPOT <= 35 ms`)

| Configuration | Phase | Offered | Within SLO (`%`) | Goodput (`req/s`) | `p50` / `p99` TTFT (ms) | `p50` / `p99` TPOT (ms) | `Wh / 1k` Goodput Tok | `429` / `5xx` / `404`+Timeouts |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| **Narwhal Adaptive** (`2P/2D`) | `p8k_1k` | `1,966` | **`98.6%`** | `2.94` | `417` / `822` | `20.5` / `22.2` | `0.558` | `27` / `0` / `0` |
| **Narwhal Adaptive** (`-> 1P/3D`) | `d1k_8k` | `598` | **`93.1%`** | `0.77` | `141` / `195` | `19.9` / `21.1` | `0.331` | `41` / `0` / `0` |
| **Narwhal Adaptive** (`-> 2P/2D`) | `agentic` | `3,064` | **`77.9%`** | `3.62` | `711` / `2,131` | `20.2` / `23.6` | `1.015` | `676` / `0` / `0` |
| **Narwhal Adaptive** (`-> 3P/1D`) | `burst` | `1,794` | **`97.8%`** | `2.66` | `824` / `1,967` | `18.5` / **`21.8`** | **`2.279`** | `39` / `0` / `0` |
| **Dynamo `2/2` Static** | `p8k_1k` | `1,966` | `100.0%` | `2.98` | `405` / `855` | `20.5` / `23.2` | `0.553` | `0` / `0` / `0` |
| **Dynamo `2/2` Static** | `d1k_8k` | `598` | `99.8%` | `0.83` | `170` / `286` | `27.2` / `28.5` | `0.263` | `0` / `0` / `0` |
| **Dynamo `2/2` Static** | `agentic` | `3,064` | **`0.2%`** | `0.01` | `82,827` / `130,718` | `25.5` / `37.7` | `470.061` | `0` / `0` / `0` |
| **Dynamo `2/2` Static** | `burst` | `1,794` | `77.1%` | `2.10` | `1,675` / `25,352` | `12.4` / `24.3` | `3.199` | `0` / `0` / `0` |
| **Dynamo `4x TP2` Agg** | `p8k_1k` | `1,966` | `100.0%` | `2.98` | `318` / `541` | `20.0` / `24.1` | `0.650` | `0` / `0` / `0` |
| **Dynamo `4x TP2` Agg** | `d1k_8k` | `598` | `100.0%` | `0.83` | `91` / `104` | `18.2` / `27.6` | `0.380` | `0` / `0` / `0` |
| **Dynamo `4x TP2` Agg** | `agentic` | `3,064` | `99.3%` | `4.61` | `192` / `750` | `22.3` / **`33.5`** | `0.869` | `0` / `0` / `0` |
| **Dynamo `4x TP2` Agg** | `burst` | `1,794` | `99.7%` | `2.71` | `663` / `1,264` | `17.3` / **`31.8`** | `2.513` | `0` / `0` / `0` |
| **Dynamo + SLA Planner (`cuda_ipc`)** | `p8k_1k` | `1,966` | `17.8%` | `0.53` | `695` / `3,283` | `18.9` / `21.2` | `1.525` | `0` / `24` / `1,550` |
| **Dynamo + SLA Planner (`cuda_ipc`)** | `d1k_8k` | `598` | **`100.0%`** | `0.83` | `142` / `196` | `21.3` / `22.7` | `0.314` | `0` / `0` / `0` |
| **Dynamo + SLA Planner (`cuda_ipc`)** | `agentic` | `3,064` | `0.7%` | `0.03` | `114,816` / `280,027` | `19.1` / `25.3` | `125.070` | `0` / `487` / `1,111` |
| **Dynamo + SLA Planner (`cuda_ipc`)** | `burst` | `1,794` | `0.0%` | `0.00` | `215,093` / `292,433` | `9.4` / `10.2` | `n/a` | `0` / `0` / `1,133` |

---

## Rescaling mechanics: `0.2 ms` in-place `TP2` flip vs. `191.6–574.9 s` worker-restart rescaling

### 1. Narwhal in-place `TP2` role-switch timeline (`narwhal_adaptive_tp2_fwd`)

Narwhal keeps all four `TP2` `Qwen3-235B-A22B-FP8` engines (`8 / 8` GPUs, `890 GiB` total loaded weights) resident in HBM3e across the entire 45-minute run and switches `TP2` engines between prefill and decode over HTTP once active requests on the target engine drain:

| Trace Elapsed (`s`) | Triggering Phase | Engine (`2` GPUs) | Transition | Split Change | Post-Drain Flip Time (`s`) | Weight Reload (`GiB`) | Active GPUs During Flip |
| ---: | --- | --- | --- | --- | ---: | ---: | ---: |
| `0.01` | `p8k_1k` (opening) | — | — | `2P/2D` | — | `0` | `8 / 8` |
| `667.36` | `d1k_8k` (`+7.36 s`) | `n1` | `prefill -> decode` | `2P/2D -> 1P/3D` | **`0.0002`** (`0.2 ms`) | `0` | `8 / 8` |
| `1,687.37` | `agentic` | `n1` | `decode -> prefill` | `1P/3D -> 2P/2D` | **`0.0000`** (`< 0.1 ms`) | `0` | `8 / 8` |
| `2,131.90` | `burst` (`+91.90 s`) | `n4` | `decode -> prefill` | `2P/2D -> 3P/1D` | **`0.0000`** (`< 0.1 ms`) | `0` | `8 / 8` |

### 2. Live Dynamo SLA Planner (`VirtualConnector`) resize timeline

`dynamo.planner` (`AIConfigurator 0.12.0` + `VirtualConnector`) changes the P/D ratio within a fixed 8-GPU budget by terminating a 2-GPU `TP2` worker and launching a new `TP2` worker with `--disaggregation-mode prefill` or `decode`, reloading `222.6 GiB` of FP8 weights and recapturing CUDA graphs on every transition:

| Regime & Decision | Trace Elapsed (`s`) | Split Change | CUDA IPC Peer Pinning | Stop & Free (`s`) | `223 GiB` Weight Reload & Boot (`s`) | Degraded Window (`s`) | Active GPUs During Resize |
| --- | ---: | --- | --- | ---: | ---: | ---: | ---: |
| **Default `cuda_ipc` (unassisted)** `decision_id=0` | `32.6` | `2P/2D -> 1P/3D` | **`45,666 MiB`/GPU pinned on GPUs `2, 3`** | `98.73` (timeout) | **Blocked** (`< 138 GiB` free vs. `170 GiB` needed) | **Permanent** | `6 / 8` |
| **`cuda_copy` (non-pinning)** `decision_id=0` | `62.7` | `2P/2D -> 1P/3D` | None (`4 MiB` left) | `24.65` | `183.96` | **`208.61`** (`3.48 min`) | `6 / 8` |
| **`cuda_ipc` + peer recycle** `decision_id=0` | `57.8` | `2P/2D -> 1P/3D` | `45,666 MiB` -> recycled `[2, 3]` | `53.94` | `518.53` | **`572.59`** (`9.54 min`) | `2 / 8` |
| **`cuda_ipc` + peer recycle** `decision_id=1` | `1,593.4` | `1P/3D -> 2P/2D` | **None** (stopped decode consumer `Slot 3`) | `15.65` | **`175.95`** | **`191.59`** (`3.19 min`) | `6 / 8` |
| **`cuda_ipc` + peer recycle** `decision_id=2` | `1,893.5` | `2P/2D -> 1P/3D` | `45,666 MiB` -> recycled `[1, 2]` | `50.99` | `523.76` | **`574.86`** (`9.58 min`) | `2 / 8` |
| **`cuda_ipc` + peer recycle** `decision_id=3` | `2,613.8` | `1P/3D -> 2P/2D` | **None** (stopped decode consumer `Slot 3`) | `17.13` | **`174.97`** | **`192.10`** (`3.20 min`) | `6 / 8` |

Three structural findings stand out from the live `dynamo.planner` traces:

1. **Even when `cuda_ipc` pinning does not occur (`decision_id = 1` and `3`, `1P/3D -> 2P/2D`), a single `TP2` `235B` worker restart degrades the 8-GPU node to `6 / 8` GPUs for `191.6–192.1 s` (`3.2 minutes`).** Reloading `222.6 GiB` of FP8 weights (`175–176 s`) plus worker drain (`15.6–17.1 s`) is `9.6 x 10^5` times slower than Narwhal's `0.2 ms` post-drain HTTP role switch (`170.5 s` even in an unloaded idle smoke test).
2. **Colocated NVLink `cuda_ipc` pins `45,666 MiB` (`44.6 GiB`/GPU) of a stopped prefill producer's KV slab inside surviving decode consumers.** Without peer recycling, the replacement `TP2` decode worker cannot allocate `0.90 x 183,359 = 165,023 MiB` on GPUs `2, 3`. With automatic peer recycling, freeing those handles restarts the decode consumers and expands the `2P/2D -> 1P/3D` resize window to `572.6–574.9 s` (`9.55 minutes`), leaving the cluster in degraded rescaling states for `1,531.1 s` (`56.7%` of the 45-minute run). Once `1P/3D` finished booting before `d1k_8k`, `Dynamo + Live SLA Planner` served `d1k_8k` at **`100.0%` SLO attainment** (`598 / 598`, `196 ms` `p99` TTFT, `0.314 Wh / 1k`), confirming that steady-state `dynamo.vllm` NVLink serving works cleanly and that the `13.03%` aggregate score comes directly from worker-restart rescaling transitions.
3. **Switching UCX off `cuda_ipc` (`UCX_TLS=tcp,sm,self,cuda_copy`) eliminates peer HBM pinning (`4 MiB` residual, `208.6 s` single-worker resize) but collapses `235B` disaggregated throughput (`0.00%` SLO attainment, `321 s` `p50` TTFT)** because transferring `1.70 GiB` of KV cache per `8.8K`-token request (`5.1 GiB/s` at `3.0 req/s`) saturates host-staged copy transport.

---

## Live elastic active-GPU scaling (`TP2 x 2..4`, `v0.67.0`)

`Narwhal` `v0.67.0` (`d328f64d8`) extends in-place role switching to elastic active-GPU scaling between `4` and `8` GPUs (`TP2 x 2..4`). A `1,200 s` trace (`1,579` requests) runs `quiet_low_1` (`0.60 req/s`), `peak_d1k_8k` (`0.85 req/s`), `peak_p8k_1k` (`3.15 req/s`), and `quiet_low_2` (`0.60 req/s`). The fleet opens at `1P/1D` on `4` GPUs (`n1` and `n3`), keeping the other `4` GPUs stopped at `0 MiB`.

| Trace Elapsed (`s`) | Event | Engines & Roles | Actuation / Free Time (`s`) | Active GPUs | Stopped GPU HBM |
| ---: | --- | --- | ---: | ---: | --- |
| `0.00` | Opening `1P/1D` pool | `n1`, `n3` active | `0.000` | `4 / 8` | `4` GPUs at `0 MiB` |
| `298.13` | `POST /narwhal/engines` scale-out (`e3`) | `e3 -> decode` (profile reuse) | **`1.098`** | `6 / 8` | `2` GPUs at `0 MiB` |
| `299.23` | `POST /narwhal/engines` scale-out (`e4`) | `e4 -> prefill` (profile reuse) | **`1.258`** | `8 / 8` | `0` stopped GPUs |
| `918.60` | `POST /narwhal/engines/scale-in` + stop | Drain prefill `e4` (`0.041 s`), `n2` (`10.568 s`), stop `2` containers | **`10.609`** | `4 / 8` | Releasing CUDA IPC |
| `929.28` | `PeerRelease` HBM unmap complete | Surviving peers release stopped `TP2` handles | **`10.680`** | `4 / 8` | **`4` GPUs at `4 MiB`** |

Homogeneous profile reuse admits unseen engine IDs `e3` and `e4` directly into `decode` and `prefill` in `1.10` to `1.26 s` without recalibration. At `t = 918.60 s`, `POST /narwhal/engines/scale-in` drains prefill engines first and flips replacement engines so decode streams stay uninterrupted. After `docker stop`, `PeerRelease` frees all four GPUs from `170,024 MiB` to **`4 MiB` in `10.68 s`** (`3` unmap `HTTP 504`s). Across `1,200 s`, `Narwhal` attains **`90.37%` SLO** (`1,427 / 1,579`) with `24.69 ms` `p99` TPOT. Elastic sizing uses **`6.06` mean active GPUs** (`-24.3%` GPU-hours) at **`$2.97 / 1M`** TCO.

---

## Reproduction commands

### 1. Narwhal `TP2 x 4` deployment (`narwhal-fleet.yaml` excerpt)

```yaml
spec:
  engines:
    image: "sha256:a021e4913270a0071b04c8435cf5deb9bc2d559ccb86e70842216639c7c9af62"
    model:
      name: "Qwen/Qwen3-235B-A22B-FP8"
      treeSha256: "6dff57f82af38c95d33a4fd3c7a353894d0cc95829eb526a82ef0416ee23c604"
    gpusPerEngine: 2
    nodes:
      - node: "node-1"
      - node: "node-1"
      - node: "node-1"
      - node: "node-1"
    launch:
      - name: "NARWHAL_ENGINE_BACKEND"
        value: "vllm"
      - name: "NARWHAL_CONTEXT_LENGTH"
        value: "32768"
      - name: "NARWHAL_MAX_SEQUENCES"
        value: "128"
      - name: "NARWHAL_BLOCK_SIZE"
        value: "128"
      - name: "NARWHAL_ENGINE_ARGS"
        value: '["--gpu-memory-utilization", "0.90"]'
      - name: "NARWHAL_ENGINE_ENV"
        value: '{"VLLM_SERVER_DEV_MODE": "1", "UCX_PROTO_INFO": "y", "NCCL_NVLS_ENABLE": "0", "TORCH_SYMM_MEM_DISABLE_MULTICAST": "1", "VLLM_FLASHINFER_ALLREDUCE_BACKEND": "trtllm"}'
  slo:
    ttftS: "2.5"
    tpotS: "0.070"
    routerOverheadS: "0.05"
  controller:
    minPrefill: 1
    minDecode: 1
    openingPrefill: 2
    advisory: false
```

### 2. Dynamo `v1.8.0` + Live SLA Planner configuration (`planner_config.json`)

```json
{
  "environment": "virtual",
  "namespace": "dynamo",
  "backend": "vllm",
  "mode": "disagg",
  "model_name": "Qwen/Qwen3-235B-A22B-FP8",
  "optimization_target": "sla",
  "pre_deployment_sweeping_mode": "none",
  "enable_throughput_scaling": true,
  "enable_load_scaling": false,
  "throughput_adjustment_interval_seconds": 30,
  "load_predictor": "constant",
  "min_gpu_budget": 8,
  "max_gpu_budget": 8,
  "prefill_min_endpoint": 1,
  "decode_min_endpoint": 1,
  "prefill_engine_num_gpu": 2,
  "decode_engine_num_gpu": 2,
  "ttft_ms": 2500.0,
  "itl_ms": 70.0,
  "metric_pulling_prometheus_endpoint": "http://127.0.0.1:9091",
  "ais_perf_model": [
    {"model": "/model", "system": "b200_sxm", "backend": "vllm", "worker_type": "prefill", "tp": 2, "moe_tp_size": 2, "moe_ep_size": 1},
    {"model": "/model", "system": "b200_sxm", "backend": "vllm", "worker_type": "decode", "tp": 2, "moe_tp_size": 2, "moe_ep_size": 1}
  ]
}
```

### 3. 45-minute `Qwen3-235B-A22B-FP8` phase schedule (`phases-q235-forward.json`)

```json
{
  "schema": 1,
  "endpoint": "/v1/chat/completions",
  "seed": 42,
  "request_timeout_s": 420.0,
  "slo": {"ttft_s": 2.5, "tpot_s": 0.035, "share": 0.95},
  "phases": [
    {"name": "p8k_1k", "duration_s": 660.0, "rate_rps": 3.0, "input_tokens": 5655, "output_tokens": 1024, "arrival": "poisson"},
    {"name": "d1k_8k", "duration_s": 720.0, "rate_rps": 0.85, "input_tokens": 700, "output_tokens": 8192, "arrival": "poisson"},
    {"name": "agentic", "duration_s": 660.0, "rate_rps": 4.5, "input_tokens": 8500, "output_tokens": 512, "prefix_tokens": 6800, "sessions": 64, "arrival": "poisson"},
    {"name": "burst", "duration_s": 660.0, "rate_rps": 2.7, "input_tokens": 10900, "output_tokens": 256, "arrival": "poisson"}
  ]
}
```

Run and score each configuration with `tools/measurement/benchmark_runner.py` and `tools/measurement/phase_trace.py` (`--gpu-exporters gpu-exporters-tp2.json`) as shown in [03-live-workload-shifts.md](03-live-workload-shifts.md).
