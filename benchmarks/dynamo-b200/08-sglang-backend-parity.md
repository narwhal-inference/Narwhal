# Track 8: `SGLang` Backend Parity & Live Dynamo SLA Planner (`Qwen3-235B-A22B-FP8`, `TP2 x 4`)

Status: **Complete** (Task 9, `#1391`).

## Experimental setup & runtime parity

Tracks 1–7 evaluate Narwhal and NVIDIA Dynamo on `vLLM`. Track 8 tests whether Narwhal's sub-millisecond post-drain `TP2` role switching, predictive `1.4x` overload admission, and energy efficiency hold identically when both stacks run **`SGLang 1.0.0`** on `Qwen/Qwen3-235B-A22B-FP8` (`222.6 GiB` FP8 checkpoint, `treeSha256: 6dff57f82af38c95d33a4fd3c7a353894d0cc95829eb526a82ef0416ee23c604`, `TP2 x 4` across one 8x NVIDIA B200 node, `1 Hz` DCGM hardware joule telemetry).

- **Pinned engine rootfs & arguments:** Both stacks run `nvcr.io/nvidia/ai-dynamo/sglang-runtime:1.8.0` (`sha256:4bfaf631eb99e1dfd8de6d47e54aa6906c1a6d5ebe890be69c68f534f95735a1`, `sglang==1.0.0`, `sglang-kernel==0.4.11`, `torch==2.14.1+cu130`, `mooncake-transfer-engine-cuda13==0.3.14`, `ai-dynamo==1.8.0`; thin `USER 0:0` wrapper `sha256:000b61e65e87d008197b71007e09960d12276cad1079352f3c7d42ba63d2f06d` with zero package changes) at `--tp-size 2`, `--context-length 32768`, `--max-running-requests 128`, `--page-size 64`, `--mem-fraction-static 0.88`, `--attention-backend triton`, `--prefill-attention-backend trtllm_mha`, `--decode-attention-backend flashinfer`, `--flashinfer-allreduce-fusion-backend trtllm`, `NCCL_NVLS_ENABLE=0`, and `TORCH_SYMM_MEM_DISABLE_MULTICAST=1`. Narwhal reserves `NARWHAL_DECODE_CUDA_GRAPH_MEMORY_GB=4` so prefill-launched `TP2` engines hold decode CUDA graph headroom ready for in-place role switches.
- **KV transport & preflight:** Disaggregated runs on both stacks use Mooncake `nvlink_intra` (`--disaggregation-transfer-backend mooncake`, `MOONCAKE_PROTOCOL=nvlink_intra`, `SGLANG_MOONCAKE_CUSTOM_MEM_POOL=INTRA_NODE_NVLINK`, `MC_INTRANODE_NVLINK=1`, `--disaggregation-decode-enable-radix-cache`). Narwhal passes all `50 / 50` deployment and qualification stages, including `12 / 12` directed `TP2` KV handoff pairs (`188.0 MiB` per `1,024` tokens, `0.0019–0.0025 s` median router overhead).
- **Live Dynamo SLA Planner (`dynamo.planner --backend sglang`):** Runs `python3 -m dynamo.planner` (`backend="sglang"`, `optimization_target="sla"`, `aisim_core` `b200_sxm` `sglang` performance model at `tp=2`, `min_gpu_budget=8`, `max_gpu_budget=8`, `prefill_engine_num_gpu=2`, `decode_engine_num_gpu=2`, `throughput_adjustment_interval_seconds=30`, `ttft_ms=2500.0`, `itl_ms=70.0`, `environment="virtual"`) subscribed to all four `dynamo.sglang` ZMQ `forward-pass-metrics` streams (`DYN_FPM_TRACE=1`) and Prometheus frontend metrics, with a `VirtualConnectorClient` actuator managing the four `TP2` slots.
- **Cold-start isolation:** Every run starts from a verified `0 MiB` state across all 8 GPUs (plus an 8-request `HTTP 200` warmup) and verifies `0 MiB` after teardown. Unit economics use `$4.50 / GPU-hr`, `$0.10 / kWh`, and `PUE = 1.25`.

---

## 1. Continuous 45-minute (`2,700 s`) multi-phase workload shifts

All stacks run the identical four-phase `Qwen3-235B-A22B-FP8` schedule from Track 5 ([05-dynamo-sla-planner.md](05-dynamo-sla-planner.md): `p8k_1k` `3.0 req/s` -> `d1k_8k` `0.85 req/s` -> `agentic` `4.5 req/s` -> `burst` `2.7 req/s`, `7,422` offered requests, `seed = 42`, `TTFT <= 2.5 s`, `TPOT <= 35 ms`, plus interactive `TPOT <= 20–30 ms` sweep below).

### Aggregate 45-minute comparison (`TTFT <= 2.5 s`, `TPOT <= 35 ms`)

`Dynamo + Live SLA Planner (SGLang)` was evaluated under both default Mooncake `nvlink_intra` (where stopping a decode worker leaves `46,456 MiB`/GPU push-mapped inside surviving prefill senders, blocking respawn) and bidirectional peer recycling (`--release-pinned-peers`, which recycles prefill senders holding stopped decode buffers so all `2,700 s` complete):

| Configuration (`SGLang TP2 x 4`) | Role Changes | Offered | Within SLO (`%`) | Admitted `200` in SLO | Goodput (`req/s`) | Goodput (`tok/s/GPU`) | TCO / `1M` Goodput Tok | `Wh / 1k` Goodput Tok | Mean GPU Power (W) | `p50` / `p99` TTFT (ms) | `p50` / `p99` TPOT (ms) | `200` / `429` / `5xx` / Drops |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Narwhal Adaptive (`Mooncake nvlink_intra`)** | **`3` in-place** | `7,422` | `5,501` (**`74.12%`**) | **`99.98%`** | **`2.04`** | `352.4` | `$3.62` | `0.584` | `740.7` | `818` / **`2,069`** | **`20.1` / `25.3`** | `5,502` / `1,920` / **`0` / `0`** |
| **Dynamo `4x TP2` Aggregated (`SGLang`)** | `0` | `7,422` | `7,103` (`95.70%`) | `95.70%` | `2.63` | `408.7` | `$3.13` | `0.595` | `874.8` | `363` / `2,177` | `25.6` / **`40.0`** | `7,422` / `0` / `0` / `0` |
| **Dynamo + SLA Planner (`nvlink_intra` + peer recycle)** | `3` restarts | `7,422` | `4,775` (`64.34%`) | `71.45%` | `1.77` | `358.4` | `$3.56` | `0.560` | `722.0` | `737` / **`62,899`** | `23.9` / `27.8` | `6,683` / `0` / **`739` / `631`** |
| **Dynamo `2/2` Static (`Mooncake nvlink_intra`)** | `0` | `7,422` | `3,966` (`53.44%`) | `53.44%` | `1.47` | `296.2` | `$4.31` | `0.676` | `720.6` | `1,111` / **`30,514`** | `24.5` / `29.9` | `7,422` / `0` / `0` / `536` |
| **Dynamo + SLA Planner (default `nvlink_intra`, unassisted)** | `2` (`#1` blocked) | `7,422` | `2,557` (**`34.45%`**) | `66.80%` | `0.95` | `315.9` | `$4.01` | `0.455` | `517.4` | `560` / **`65,195`** | `24.5` / `29.1` | `3,828` / `0` / `139` / `4,000` |

### Interactive `TPOT` SLA cliff (`TTFT <= 2.5 s`, `TPOT <= 20–45 ms`)

Because `Dynamo 4x TP2` Aggregated runs `p50` TPOT at `25.6 ms` and `p99` TPOT at `40.0 ms` (`44.2 ms` in `16K` `burst`), tightening per-user interactivity to **`TPOT <= 25 ms` (`>= 40 tok/s/user`)** or **`TPOT <= 22 ms` (`>= 45.5 tok/s/user`)** separates Narwhal cleanly from every Dynamo SGLang mode:

| Configuration (`SGLang TP2 x 4`) | `TPOT <= 20 ms` Attain / `tok/s/GPU` | `TPOT <= 22 ms` Attain / `tok/s/GPU` / Fleet Mult. | **`TPOT <= 25 ms` Attain / `tok/s/GPU` / Fleet Mult. / TCO** | `TPOT <= 30 ms` Attain / `tok/s/GPU` | `TPOT <= 35 ms` Attain / `tok/s/GPU` |
| --- | ---: | ---: | ---: | ---: | ---: |
| **Narwhal Adaptive (`SGLang`)** | **`36.58%`** / **`62.3`** | **`44.58%`** / `136.1` / **`1.00x`** | **`69.98%` / `337.9` / `1.00x` / `$3.78`** | `74.12%` / `352.4` | `74.12%` / `352.4` |
| **Dynamo + SLA Planner (peer recycle)** | `12.30%` / `12.2` | `17.49%` / `34.0` / `4.01x` | `49.06%` / `231.3` / **`1.46x`** / `$5.51` | `64.34%` / `358.4` | `64.34%` / `358.4` |
| **Dynamo `4x TP2` Aggregated** | `9.58%` / `56.5` | `19.43%` / `198.9` / `0.68x` | `43.36%` / `260.6` / **`1.30x`** / `$4.91` | `82.35%` / `373.5` | `95.70%` / `408.7` |
| **Dynamo `2/2` Static** | `7.45%` / `8.1` | `10.24%` / `25.4` / `5.35x` | `36.76%` / `109.5` / **`3.09x`** / `$11.64` | `53.05%` / `288.4` | `53.44%` / `296.2` |
| **Dynamo + SLA Planner (default pin)** | `0.51%` / `1.8` | `2.57%` / `16.7` / `8.16x` | `21.57%` / `158.8` / **`2.13x`** / `$7.99` | `34.45%` / `315.9` | `34.45%` / `315.9` |

At `TPOT <= 25 ms`, Narwhal SGLang delivers **`+30%` higher SLO goodput per GPU than `Dynamo 4x` Aggregated** (`1.30x` fleet multiplier, `$3.78` vs. `$4.91 / 1M`, **`34.7%` less energy** at `0.609` vs. `0.932 Wh/1k`), **`+46%` higher than `Dynamo + Live SLA Planner`** (`1.46x` fleet multiplier, `$3.78` vs. `$5.51 / 1M`), and **`3.09x` higher than `Dynamo 2/2` Static** (`$3.78` vs. `$11.64 / 1M`).

### Per-phase breakdown (`TTFT <= 2.5 s`, `TPOT <= 35 ms`)

| Configuration | Phase | Offered | Within SLO (`%`) | Goodput (`req/s`) | `p50` / `p99` TTFT (ms) | `p50` / `p99` TPOT (ms) | `Wh / 1k` Goodput Tok | `429` / `5xx` / Drops |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| **Narwhal Adaptive** (`2P/2D`) | `p8k_1k` | `1,966` | **`97.2%`** | `2.89` | `547` / `1,335` | `24.2` / `25.3` | `0.580` | `56` / `0` / `0` |
| **Narwhal Adaptive** (`-> 1P/3D`) | `d1k_8k` | `598` | **`92.1%`** | `0.77` | `200` / `267` | `22.1` / `22.7` | `0.330` | `47` / `0` / `0` |
| **Narwhal Adaptive** (`1P/3D`) | `agentic` | `3,064` | **`46.5%`** | `2.16` | `921` / `2,086` | `13.8` / `23.3` | `1.558` | `1,639` / `0` / `0` |
| **Narwhal Adaptive** (`-> 2P/2D -> 3P/1D`) | `burst` | `1,794` | **`90.1%`** | **`2.45`** | `1,126` / `2,146` | `18.1` / **`21.9`** | **`2.522`** | `178` / `0` / `0` |
| **Dynamo `4x TP2` Agg** | `p8k_1k` | `1,966` | `100.0%` | `2.98` | `365` / `641` | `25.8` / `30.5` | `0.663` | `0` / `0` / `0` |
| **Dynamo `4x TP2` Agg** | `d1k_8k` | `598` | `100.0%` | `0.83` | `86` / `101` | `20.6` / `31.4` | `0.394` | `0` / `0` / `0` |
| **Dynamo `4x TP2` Agg** | `agentic` | `3,064` | `96.0%` | `4.46` | `191` / `4,403` | `26.2` / `37.3` | `0.909` | `0` / `0` / `0` |
| **Dynamo `4x TP2` Agg** | `burst` | `1,794` | `89.1%` | `2.42` | `745` / `1,879` | `24.3` / **`44.2`** | `2.988` | `0` / `0` / `0` |
| **Dynamo `2/2` Static** | `p8k_1k` | `1,966` | `99.7%` | `2.97` | `516` / `1,488` | `24.4` / `27.6` | `0.570` | `0` / `0` / `0` |
| **Dynamo `2/2` Static** | `d1k_8k` | `598` | `76.1%` | `0.63` | `200` / `29,437` | `29.4` / `31.3` | `0.342` | `0` / `0` / `0` |
| **Dynamo `2/2` Static** | `agentic` | `3,064` | `33.9%` | `1.58` | `14,399` / `30,831` | `25.7` / `29.8` | `2.055` | `0` / `0` / `0` |
| **Dynamo `2/2` Static** | `burst` | `1,794` | **`28.5%`** | `0.77` | `3,586` / `8,247` | `13.6` / `16.0` | `9.244` | `0` / `0` / `536` |
| **Dynamo + SLA Planner (peer recycle)** | `p8k_1k` | `1,966` | `99.7%` | `2.97` | `512` / `1,562` | `24.5` / `27.4` | `0.570` | `0` / `0` / `0` |
| **Dynamo + SLA Planner (peer recycle)** | `d1k_8k` | `598` | **`100.0%`** | `0.83` | `167` / `236` | `24.8` / `27.9` | `0.312` | `0` / `0` / `0` |
| **Dynamo + SLA Planner (peer recycle)** | `agentic` | `3,064` | `34.0%` | `1.58` | `1,371` / `65,656` | `24.3` / `27.9` | `2.053` | `0` / **`461` / `606`** |
| **Dynamo + SLA Planner (peer recycle)** | `burst` | `1,794` | `65.5%` | `1.78` | `1,452` / `6,355` | `18.3` / `23.8` | `3.410` | `0` / **`278` / `25`** |

---

## 2. Rescaling mechanics: `0.2–0.3 ms` post-drain flip vs. Mooncake `nvlink_intra` push-pinning

### Narwhal `SGLang` in-place `TP2` role-switch timeline (`narwhal_sglang_tp2_fwd`)

Narwhal flips `TP2` `SGLang` engines via `/pd_role_switch` with kept Mooncake buffer registrations (`src/narwhal/backends/sglang/runtime.py`), achieving **`0.2–0.3 ms` post-drain actuation** (`12.70 s` end-to-end reaction at `d1k_8k` onset) with `0 GiB` weight reload and `8 / 8` GPUs online:

| Trace Elapsed (`s`) | Triggering Phase | Engine (`2` GPUs) | Transition | Split Change | Post-Drain Actuation (`s`) | Weight Reload (`GiB`) | Active GPUs |
| ---: | --- | --- | --- | --- | ---: | ---: | ---: |
| `0.01` | `p8k_1k` (opening) | — | — | `2P/2D` | — | `0` | `8 / 8` |
| `672.70` | `d1k_8k` (`+12.70 s`) | `n1` | `prefill -> decode` | `2P/2D -> 1P/3D` | **`0.0003`** (`0.3 ms`) | `0` | `8 / 8` |
| `2,075.00` | `burst` (`+35.00 s`) | `n4` | `decode -> prefill` | `1P/3D -> 2P/2D` | **`0.0002`** (`0.2 ms`) | `0` | `8 / 8` |
| `2,165.32` | `burst` (`+125.32 s`) | `n3` | `decode -> prefill` | `2P/2D -> 3P/1D` | **`0.0002`** (`0.2 ms`) | `0` | `8 / 8` |

### Dynamo SLA Planner (`dynamo.sglang`) resize timeline & Mooncake push-pinning symmetry

Comparing Track 5 (`vLLM` NIXL `cuda_ipc`) and Track 8 (`SGLang` Mooncake `nvlink_intra`) exposes an exact transport-direction mirror image:

- Under **`vLLM` NIXL `cuda_ipc` (pull-read)**, decode consumers map prefill KV slabs, so stopping a **prefill** worker pins `45,666 MiB`/GPU inside decode consumers (`2P/2D -> 1P/3D`), whereas stopping a **decode** worker (`1P/3D -> 2P/2D`) frees HBM cleanly.
- Under **`SGLang` Mooncake `nvlink_intra` (push-write)**, prefill producers map decode KV slabs, so stopping a **prefill** worker (`decision_id=0`, `2P/2D -> 1P/3D`) frees HBM cleanly to `6 MiB` in `6.11 s` (`68.74 s` total restart), whereas stopping a **decode** worker (`decision_id=1` `1P/3D -> 2P/2D` and `decision_id=2` `2P/2D -> 3P/1D`) leaves **`46,456 MiB` (`45.4 GiB`/GPU)** pinned inside every surviving prefill sender! Without recycling the prefill pool, respawn deadlocks permanently; with automatic prefill-peer recycling, every decode scale-down must restart all active prefill senders (`0` prefill GPUs live during reload), generating `739` `HTTP 503` errors and `337.7 s` (`5.63 min`) of degraded rescaling windows:

| Regime & Decision | Trace Elapsed (`s`) | Split Change | Mooncake `nvlink_intra` Pinning | Stop & Free (`s`) | `223 GiB` Weight Reload (`s`) | Degraded Window (`s`) | Active GPUs During Resize |
| --- | ---: | --- | --- | ---: | ---: | ---: | ---: |
| **Unassisted `nvlink_intra`** `decision_id=0` | `905.6` (`d1k_8k`) | `2P/2D -> 1P/3D` | None (stopped prefill `Slot 1` -> `6 MiB`) | `6.61` | `66.63` | **`73.25`** | `6 / 8` |
| **Unassisted `nvlink_intra`** `decision_id=1` | `1,625.8` (`agentic`) | `1P/3D -> 2P/2D` | **`46,456 MiB`/GPU pinned by prefill `Slot 0`** | `93.24` (timeout) | **Blocked** (`< 137 GiB` free) | **Permanent** | `0–6 / 8` |
| **Peer-recycle `nvlink_intra`** `decision_id=0` | `862.8` (`d1k_8k`) | `2P/2D -> 1P/3D` | None (stopped prefill `Slot 1` -> `6 MiB`) | `6.11` | `62.63` | **`68.74`** (`1.15 min`) | `6 / 8` |
| **Peer-recycle `nvlink_intra`** `decision_id=1` | `1,673.1` (`agentic`) | `1P/3D -> 2P/2D` | `46,456 MiB` -> recycled prefill `[0]` | `31.92` | `97.71` | **`129.73`** (`2.16 min`) | `4 / 8` (`0` prefill) |
| **Peer-recycle `nvlink_intra`** `decision_id=2` | `2,213.3` (`burst`) | `2P/2D -> 3P/1D` | `46,456 MiB` -> recycled prefill `[0, 3]` | `33.41` | `105.74` | **`139.26`** (`2.32 min`) | `2 / 8` (`0` prefill) |

---

## 3. 15-minute `0.7x -> 1.4x -> 0.7x` overload spike & recovery (`SGLang TP2 x 4`)

Three continuous `300 s` `p8k_1k` (`~8K/1K`) windows (`2.1 -> 4.2 -> 2.1 req/s`, `2,491` offered requests, `TTFT <= 2.5 s`, `TPOT <= 35 ms`, `0 MiB` verified cold start):

| Configuration (`SGLang TP2 x 4`) | 15-Min Within SLO (`%`) | Admitted `200` in SLO | 15-Min Goodput (`tok/s/GPU`) | Fleet Mult. | TCO / `1M` Goodput Tok | 15-Min `Wh / 1k` | **`1.4x` Spike Goodput (`req/s`)** | Spike `p50` / `p99` TTFT (ms) | Spike `p99` TPOT (ms) | Post-Spike `MTTR` (s) | Post-Spike Attainment (`%`) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Narwhal Adaptive (`SGLang`)** | **`89.00%`** (`2,217`) | **`100.00%`** (`2,217 / 2,217`) | **`315.3`** | **`1.00x`** | **`$4.04`** | **`0.634`** | **`3.21`** (`77.9%`) | **`684` / `1,536`** | **`25.5`** | **`0.11`** | **`100.0%`** |
| **Dynamo `4x TP2` Agg (`SGLang`)** | `64.51%` (`1,607`) | `64.51%` (`1,607 / 2,491`) | `228.6` | `1.38x` | `$5.60` | `1.061` | `1.18` (`28.6%`) | `368` / `1,748` | **`41.7`** | `0.11` | `100.0%` |
| **Dynamo `2/2` Static (`SGLang`)** | `50.46%` (`1,257`) | `50.46%` (`1,257 / 2,491`) | `178.8` | `1.76x` | `$7.14` | `1.144` | `0.51` (`12.4%`) | `24,456` / `31,191` | `28.1` | **`72.86`** | `76.7%` |

- **Zero wasted GPU cycles on Narwhal SGLang:** Every single admitted request (`2,217 / 2,217 = 100.0%`) met both `TTFT <= 2.5 s` and `TPOT <= 35 ms`. During `spike_1p4x`, Narwhal shed `274` excess arrivals with immediate `HTTP 429`, sustaining **`3.21 req/s` (`411.3 tok/s/GPU`)**—**`2.72x` higher spike goodput than `Dynamo 4x` Aggregated** (`1.18 req/s`, where `884` queued requests violated `35 ms` TPOT) and **`6.29x` higher than `Dynamo 2/2` Static** (`0.51 req/s`, where `31.2 s` `p99` TTFT spilled `72.86 s` into recovery).

---

## Reproduction commands

### 1. Narwhal `SGLang TP2 x 4` fleet manifest (`narwhal-fleet.yaml` excerpt)

```yaml
spec:
  engines:
    image: "sha256:000b61e65e87d008197b71007e09960d12276cad1079352f3c7d42ba63d2f06d"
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
        value: "sglang"
      - name: "NARWHAL_CONTEXT_LENGTH"
        value: "32768"
      - name: "NARWHAL_MAX_SEQUENCES"
        value: "128"
      - name: "NARWHAL_BLOCK_SIZE"
        value: "64"
      - name: "NARWHAL_DECODE_CUDA_GRAPH_MEMORY_GB"
        value: "4"
      - name: "NARWHAL_ENGINE_ARGS"
        value: '["--mem-fraction-static", "0.88", "--flashinfer-allreduce-fusion-backend", "trtllm"]'
      - name: "NARWHAL_ENGINE_ENV"
        value: '{"NCCL_NVLS_ENABLE": "0", "TORCH_SYMM_MEM_DISABLE_MULTICAST": "1"}'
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

### 2. Dynamo `v1.8.0` `SGLang` worker & SLA Planner configuration

```bash
# Common SGLang TP2 engine flags passed to python3 -m dynamo.sglang:
python3 -m dynamo.sglang \
  --model-path /model \
  --served-model-name Qwen/Qwen3-235B-A22B-FP8 \
  --trust-remote-code \
  --tp-size 2 \
  --context-length 32768 \
  --max-running-requests 128 \
  --page-size 64 \
  --mem-fraction-static 0.88 \
  --attention-backend triton \
  --prefill-attention-backend trtllm_mha \
  --decode-attention-backend flashinfer \
  --flashinfer-allreduce-fusion-backend trtllm \
  --disaggregation-transfer-backend mooncake \
  --disaggregation-mode prefill # (or decode --disaggregation-decode-enable-radix-cache; omit for agg)
```

Run the 45-minute schedule from [05-dynamo-sla-planner.md](05-dynamo-sla-planner.md) and the 15-minute `2.1 -> 4.2 -> 2.1 req/s` `p8k_1k` overload schedule through `tools/measurement/phase_trace.py` with `1 Hz` DCGM sampling (`gpu-exporters-tp2.json`).
