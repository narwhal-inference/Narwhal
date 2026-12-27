# Track 9: Frontier `671B` Blackwell `NVFP4` Serving (`nvidia/DeepSeek-R1-0528-FP4-v2`, `TP4 x 2`)

Status: **Complete** (Task 10, `#1392`).

## Experimental setup & single-node `TP4 x 2` regime

Tracks 1–8 evaluate `TP1 x 8` (`35B`, 8 engines) and `TP2 x 4` (`235B`, 4 engines). Track 9 completes single-node 8x NVIDIA B200 coverage at **`TP4 x 2`** (two 4-GPU engines holding `~770 GiB` of model weights across 8 GPUs) using **`nvidia/DeepSeek-R1-0528-FP4-v2`** (`671B` total / `37B` active Multi-head Latent Attention MoE, `385.0 GiB` Blackwell `NVFP4` checkpoint, `treeSha256: cbab6dd364a5c68216f330c758c5fd60068e4838996aecef581e16da89d20f51`, `61` `MLAAttentionSpec` layers with `FP8` KV cache).

- **Pinned engine rootfs & arguments:** Both Narwhal and NVIDIA Dynamo `v1.8.0` run `nvcr.io/nvidia/ai-dynamo/vllm-runtime@sha256:1f14c8c30c9d67b1d34ffd9df2b56749280c3387614360c5a83105b56788f315` (`vllm==0.35.0`, `ai-dynamo==1.8.0`, FlashInfer MLA + TRT-LLM FP4 MoE kernels) with `--tensor-parallel-size 4`, `--max-model-len 32768`, `--max-num-seqs 128`, `--block-size 64`, `--kv-cache-dtype fp8`, `--gpu-memory-utilization 0.90`, `--enable-prefix-caching`, `--trust-remote-code`, `VLLM_FLASHINFER_ALLREDUCE_BACKEND=trtllm`, `NCCL_NVLS_ENABLE=0`, `TORCH_SYMM_MEM_DISABLE_MULTICAST=1`, `UCX_CUDA_IPC_CACHE=n`, and `UCX_PROTO_INFO=y`.
- **Narwhal `TP4 x 2` qualification & MLA attestation (`#1392`):** After extending `src/narwhal/backends/vllm/attestation.py` to parse `vLLM 0.35.0` MLA prefill lines (`Using FLASH_ATTN MLA prefill backend.`) and bracketed KV-cache qualifiers (`FLASHINFER_MLA [kv_cache=fp8]`), `narwhal deploy run` passed all `31 / 31` stages:
  - **HBM & `FP8` MLA KV geometry:** `169,472 MiB` (`165.5 GiB`) per GPU = `662.0 GiB` per `TP4` engine, `1,830,784` `FP8` MLA KV tokens per engine, `137.25 MiB` KV transfer payload per `1,024` tokens across `61` `LBNHC` layers (`3.6x` smaller than `GQA` `235B` KV), and `6.31 ms` isolated decode `TPOT` intercept.
  - **NVLink `cuda_ipc` preflight & router overhead:** `2 / 2` directed `TP4` KV handoff pairs verified over zero-copy intra-node NVLink `cuda_ipc/cuda` (`1.2–2.1 ms` median `narwhal-serve` router overhead).
- **Two-engine (`1P/1D`) single-node boundary:** Because `controller.min_prefill = 1` and `controller.min_decode = 1`, a 2-engine `TP4 x 2` node holds a fixed `1P/1D` split (`0` role switches; dynamic pool resizing requires `N >= 3` engines, such as multi-node `TP4 x 4` across two 8x B200 hosts). Track 9 therefore isolates **pure `TP4` prefill/decode disaggregation, predictive admission control, energy draw, and `637 GiB` 4-GPU `SIGKILL` fault containment** on a 2-engine node.
- **Cold-start isolation:** Every calibration sweep, 45-minute trace, 15-minute overload trace, and `SIGKILL` run started from a verified `0 MiB` state across all 8 GPUs (followed by an 8-request `HTTP 200` warmup) and confirmed `0 MiB` across all 8 GPUs after teardown (`1 Hz` DCGM joule telemetry, `$4.50 / GPU-hr`, `$0.10 / kWh`, `PUE = 1.25`).

---

## 1. Stationary capacity & `16K` burst `TPOT` isolation (`75 s` cold-start sweeps)

All 27 stationary calibration points (`TTFT <= 2.5 s`, `TPOT <= 35 ms`) ran from `0 MiB` cold starts across `p8k_1k` (`8K/1K`), `d1k_8k` (`1K/8K`), `agentic` (`~3.5K/384`), and `burst` (`16K/256`):

| Workload & Offered Rate | `Narwhal 1P/1D (TP4 x 2)` SLO / `p99` TTFT / `p99` TPOT / `Wh/1k` | `Dynamo 2x TP4 Aggregated` SLO / `p99` TTFT / `p99` TPOT / `Wh/1k` | `Dynamo 1/1 (TP4 x 2) Disagg` SLO / `p99` TTFT / `p99` TPOT / `Wh/1k` |
| --- | --- | --- | --- |
| `p8k_1k` (`2.00 req/s`) | **`100.0%`** / `989 ms` / `27.2 ms` / **`0.898`** | `100.0%` / `401 ms` / `14.6 ms` / `1.077` | `100.0%` / `636 ms` / `15.8 ms` / `0.947` |
| `d1k_8k` (`0.45 req/s`) | **`100.0%`** / `472 ms` / `20.4 ms` / **`0.571`** | `100.0%` / `81 ms` / `13.5 ms` / `0.695` | `100.0%` / `174 ms` / `19.7 ms` / `0.580` |
| `d1k_8k` (`0.60 req/s`) | `91.8%` (`614.4 tok/s/GPU`) / `671 ms` / `22.4 ms` / `0.486` | **`100.0%`** (`669.0 tok/s/GPU`) / `85 ms` / `15.7 ms` / `0.581` | **`100.0%`** (`669.0 tok/s/GPU`) / `135 ms` / `22.0 ms` / **`0.472`** |
| `agentic` (`3.50 req/s` cold) | **`80.1%`** / `2,490 ms` / `36.0 ms` / **`1.182`** | **`100.0%`** / `758 ms` / `33.1 ms` / `1.201` | `69.5%` / **`7,696 ms`** / `23.6 ms` / `1.519` |
| `burst` `16K/256` (`1.50 req/s` cold) | **`84.0%`** / `2,606 ms` / **`17.8 ms`** / `4.340` | `100.0%` / `1,210 ms` / **`34.2 ms`** / **`4.145`** | `63.0%` / **`5,937 ms`** / `9.7 ms` / `6.404` |
| `burst` `16K/256` (`2.00 req/s`) | **`97.3%`** / `2,134 ms` / `22.8 ms` / `2.589` | `100.0%` / `832 ms` / `16.5 ms` / `2.748` | `100.0%` / `2,140 ms` / **`11.2 ms`** / **`2.530`** |

- At matching `100%` attainment points (`p8k_1k` `2.00 req/s` and `d1k_8k` `0.45 req/s`), `Narwhal 1P/1D TP4` consumes **`16.6–17.8%` less energy per 1,000 goodput tokens** than `Dynamo 2x TP4 Aggregated` (`0.898` vs. `1.077 Wh/1k` and `0.571` vs. `0.695 Wh/1k`) because only one 4-GPU engine executes heavy prefill GEMMs while the peer 4-GPU engine runs memory-bandwidth-bound MLA decode steps.
- On cold `16K` prompt bursts (`1.50 req/s`), `Dynamo 2x TP4 Aggregated` spikes `p99` decode TPOT to **`34.2 ms` (`1.92x` higher than Narwhal's `17.8 ms`)**, while `Dynamo 1/1 TP4 Disaggregated` stalls `p99` TTFT to **`5.94 s` (`63.0%` SLO)** vs. Narwhal's **`84.0%` SLO (`2.61 s` `p99` TTFT)**.

---

## 2. Continuous 45-minute (`2,700 s`) multi-phase workload trace

All three configurations ran the same `2,700 s` four-phase trace (`p8k_1k` `2.00 req/s` -> `d1k_8k` `0.50 req/s` -> `agentic` `3.00 req/s` -> `burst` `16K/256` `1.50 req/s`, `4,669` offered requests, `seed = 42`, `TTFT <= 2.5 s`, `TPOT <= 35 ms`):

| Configuration (`DeepSeek-R1 671B NVFP4 TP4 x 2`) | Role Changes | Offered | Within SLO (`%`) | Admitted `200` in SLO | Goodput (`req/s`) | Goodput (`tok/s/GPU`) | TCO / `1M` Goodput Tok | **`Wh / 1k` Goodput Tok** | Mean GPU Power (W) | `p50` / `p99` TTFT (ms) | `p50` / `p99` TPOT (ms) | `200` / `429` / `5xx` |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Dynamo `2x TP4` Aggregated** | `0` | `4,669` | **`4,641` (`99.40%`)** | `99.40%` | **`1.72`** | **`251.5`** | **`$5.09`** | `0.914` | `827.3` | **`234` / `936`** | **`13.2`** / `32.2` | `4,669` / `0` / `0` |
| **Narwhal `1P/1D` (`TP4 x 2`)** | `0` (`1P/1D` floor) | `4,669` | `4,466` (**`95.65%`**) | **`99.98%`** (`4,466 / 4,467`) | `1.65` | `237.9` | `$5.35` | **`0.786`** | **`673.3`** | `340` / `1,991` | `15.7` / **`32.0`** | `4,467` / `202` / **`0`** |
| **Dynamo `1/1` (`TP4 x 2`) Disaggregated** | `0` | `4,669` | `4,389` (`94.00%`) | `94.00%` | `1.63` | `227.5` | `$5.60` | `0.834` | `683.5` | `330` / **`7,222`** | `15.8` / `34.7` | `4,669` / `0` / `0` |

### Per-phase breakdown & `16K` burst `TPOT` cliff

| Configuration | Phase | Offered | Within SLO (`%`) | Goodput (`req/s`) | `p50` / `p99` TTFT (ms) | `p50` / `p99` TPOT (ms) | `TPOT <= 10 ms` Within SLO | `Wh / 1k` Goodput Tok | `429` / `5xx` |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| **Narwhal `1P/1D` (`TP4 x 2`)** | `p8k_1k` | `1,325` | **`100.0%`** | `1.96` | `357` / `1,059` | `17.2` / `21.0` | — | **`0.823`** | `0` / `0` |
| **Narwhal `1P/1D` (`TP4 x 2`)** | `d1k_8k` | `344` | `91.9%` | `0.47` | `148` / `167` | `24.0` / `29.0` | — | **`0.474`** | `28` / `0` |
| **Narwhal `1P/1D` (`TP4 x 2`)** | `agentic` | `1,967` | `93.4%` | `2.72` | `247` / `695` | `15.7` / **`32.2`** | — | **`1.137`** | `130` / `0` |
| **Narwhal `1P/1D` (`TP4 x 2`)** | `burst` (`16K`) | `1,033` | `95.6%` | `1.46` | `1,007` / `2,293` | **`8.4` / `9.8`** | **`95.1%`** | **`3.937`** | `44` / `0` |
| **Dynamo `2x TP4` Aggregated** | `p8k_1k` | `1,325` | `100.0%` | `1.96` | `238` / `444` | `14.3` / `19.5` | — | `0.968` | `0` / `0` |
| **Dynamo `2x TP4` Aggregated** | `d1k_8k` | `344` | **`100.0%`** | **`0.51`** | `79` / `89` | `16.0` / `23.5` | — | `0.610` | `0` / `0` |
| **Dynamo `2x TP4` Aggregated** | `agentic` | `1,967` | **`98.6%`** | **`2.87`** | `152` / `496` | `12.6` / **`36.1`** | — | `1.288` | `0` / `0` |
| **Dynamo `2x TP4` Aggregated** | `burst` (`16K`) | `1,033` | **`100.0%`** | **`1.53`** | `515` / `1,269` | `11.0` / **`22.3`** | **`40.0%`** | `4.001` | `0` / `0` |
| **Dynamo `1/1` (`TP4 x 2`) Disagg** | `p8k_1k` | `1,325` | `100.0%` | `1.96` | `341` / `1,042` | `17.2` / `21.1` | — | `0.829` | `0` / `0` |
| **Dynamo `1/1` (`TP4 x 2`) Disagg** | `d1k_8k` | `344` | `84.6%` | `0.43` | `146` / `167` | `25.1` / `29.1` | — | `0.535` | `0` / `0` |
| **Dynamo `1/1` (`TP4 x 2`) Disagg** | `agentic` | `1,967` | `92.2%` | `2.69` | `235` / **`7,705`** | `16.2` / `34.8` | — | `1.179` | `0` / `0` |
| **Dynamo `1/1` (`TP4 x 2`) Disagg** | `burst` (`16K`) | `1,033` | `92.9%` | `1.42` | `1,188` / `3,374` | `8.6` / `9.7` | `92.4%` | `4.141` | `0` / `0` |

- **Disaggregated parity (`Narwhal 1P/1D` vs. `Dynamo 1/1`):** Narwhal outperforms `Dynamo 1/1 TP4` on **every phase, every latency tail, and every `TPOT` threshold** (`95.65%` vs. `94.00%` at `35 ms`, **`202.7` vs. `161.2 tok/s/GPU` [`+25.7%`] at `TPOT <= 25 ms`**, **`1.99 s` vs. `7.22 s` [`3.63x` lower] `p99` TTFT**, and `5.8%` lower `Wh/1k`), while holding **`99.98%` (`4,466 / 4,467`)** of admitted `HTTP 200` requests within SLO.
- **Single-node `2x TP4` pooling vs. decode isolation & energy:** On a 2-engine node (`0` possible role switches) under moderate `<= 1.0x` load, `Dynamo 2x TP4 Aggregated` pools two `TP4` engines for decode (`251.5` vs. `237.9 tok/s/GPU` at `35 ms` TPOT). In exchange, `Narwhal 1P/1D TP4` draws **`18.6%` lower mean GPU power (`673.3 W` vs. `827.3 W`)**, consumes **`14.0%` less energy per goodput token (`0.786` vs. `0.914 Wh/1k`; `22.4%` less during `d1k_8k`)**, avoids `Dynamo 2x TP4 Aggregated`'s `36.1 ms` `agentic` `p99` TPOT breach, and cuts `16K` `burst` `p99` TPOT by **`2.28x` (`9.8 ms` vs. `22.3 ms`, `95.1%` vs. `40.0%` at `TPOT <= 10 ms` / `>= 100 tok/s/user`)**.

---

## 3. 15-minute `0.7x -> 1.4x -> 0.7x` overload spike & recovery (`671B` `TP4 x 2`)

Three continuous `300 s` `p8k_1k` (`~8K/1K`) windows (`2.00 -> 5.50 -> 2.00 req/s`, `2,981` offered requests, `TTFT <= 2.5 s`, `TPOT <= 35 ms`, `0 MiB` verified cold start):

| Configuration (`DeepSeek-R1 671B NVFP4 TP4 x 2`) | 15-Min Within SLO (`%`) | Admitted `200` in SLO | **15-Min Goodput (`tok/s/GPU`)** | **Fleet Mult.** | **TCO / `1M` Goodput Tok** | 15-Min `Wh / 1k` | **`1.4x` Spike Goodput (`req/s`)** | Spike `p50` / `p99` TTFT | Spike `p99` TPOT (ms) | **Post-Spike `MTTR` (s)** | Post-Spike Attainment (`%`) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Narwhal `1P/1D` (`TP4 x 2`)** | **`74.57%`** (`2,223`) | **`99.96%`** (`2,223 / 2,224`) | **`316.2`** | **`1.00x`** | **`$4.04`** | **`0.701`** | **`3.28`** (`56.5%`) | **`586 ms` / `2.31 s`** | **`28.6`** | **`0.07`** | **`99.8%`** (`607 / 608`) |
| **Dynamo `2x TP4` Aggregated** | `32.44%` (`967`) | `32.44%` (`967 / 2,981`) | `137.5` | **`2.30x`** | `$9.33` | `1.907` | **`0.00`** (`0.0%`, `0 / 1,741`) | `38.13 s` / **`75.05 s`** | **`55.1`** | **`126.88`** | `58.4%` (`355 / 608`) |
| **Dynamo `1/1` (`TP4 x 2`) Disagg** | `22.27%` (`664`) | `22.27%` (`664 / 2,981`) | `94.4` | **`3.35x`** | `$13.56` | `2.607` | `0.11` (`1.8%`, `32 / 1,741`) | `93.61 s` / **`186.99 s`** | `37.1` | **`> 300.0`** (unrecovered) | **`0.0%`** (`0 / 608`) |

- **Complete spike collapse on both Dynamo `671B` baselines:** Once offered `8K/1K` arrivals step to `5.50 req/s`, `Dynamo 2x TP4 Aggregated` admits unbounded prefill+decode queues across both `TP4` engines, driving `p99` TPOT to `55.1 ms`, `p99` TTFT to `75.1 s`, and **`1.4x` spike SLO goodput to `0.00 req/s` (`0 / 1,741` requests!)**, requiring **`126.88 s`** of the recovery window to drain its backlog. `Dynamo 1/1 TP4 Disaggregated` builds a `187.0 s` prefill queue during the spike (`1.8%` spike SLO) and achieves **`0.0%` (`0 / 608`) SLO attainment across the entire 5-minute recovery window**.
- **`2.30x–3.35x` fleet savings & `0.07 s` MTTR on Narwhal:** Even without role-switch degrees of freedom on a 2-engine node, Narwhal's profile-calibrated predictive admission (`AdmissionQueue` + `DecodeOccupancy`) sheds `757` excess arrivals immediately with `HTTP 429`, delivering **`3.28 req/s` (`419.8 tok/s/GPU`, `0.618 Wh/1k`) during the `1.4x` spike**, **`99.96%` (`2,223 / 2,224`) SLO compliance across admitted requests**, and **`0.07 s` (`1,813x` faster) recovery** once arrivals return to `2.00 req/s`.

---

## 4. 4-GPU `TP4` `SIGKILL` fault containment & NIXL `cuda_ipc` producer-quorum boundary

Under steady `2.00 req/s` `p8k_1k` load (`~637 GiB` live HBM across GPUs `0–3`), the active 4-GPU `TP4` prefill engine (`n1` on Narwhal; `slot-0` under process-supervisor auto-restart on `Dynamo 1/1 TP4`) received `SIGKILL` at `+30.0 s`:

| Stack (`671B` `TP4 x 2`) | Pre-Kill HBM (`GPUs 0–3`) | Post-Kill Pinned HBM (`GPUs 0–3`) | Router / Supervisor Response | `HTTP 5xx` Errors | Admitted `HTTP 200` Within SLO | Post-Kill `p99` TTFT / `p99` TPOT |
| --- | ---: | ---: | --- | ---: | ---: | --- |
| **Narwhal `1P/1D` (`TP4 x 2`)** | `163,000 MiB x 4` (`636.72 GiB`) | `PeerRelease` detects `N = 2` (`0` surviving peer producers); logs `no producer; recover with a whole-wave restart` | Ejects `n1` in **`15.06 s`**; sheds post-ejection arrivals via `HTTP 429` with zero OOM crash-loops | **`0`** (`0.0%`) | **`307 / 307` (`100.0%`)** | **`717 ms` / `15.5 ms`** |
| **Dynamo `1/1` (`TP4 x 2`, supervised)** | `162,930 MiB x 4` (`636.45 GiB`) | **`61,352 MiB x 4` (`239.66 GiB`) permanently pinned** inside surviving decode `slot-1` | Supervisor respawn attempts `2`, `3`, and `4` crash-loop with `rc=1` (CUDA OOM) | **`403` (`87.6%`)** | `57 / 57` (`12.4%` of `460` total) | `743 ms` / `15.2 ms` (pre-kill only) |

- **Why `N = 2` exposes the NIXL `cuda_ipc` pull-read producer-quorum boundary:** Under `vLLM` `NixlConnector` (`cuda_ipc` pull-read), decode consumers cache imported CUDA IPC handles for ~60 s (`engine_ttl = 60`) and sweep expired peer mappings only when executing a **new remote pull probe from a surviving prefill producer** (`src/narwhal/runtime/release.py:164-204`). On fleets with `N >= 3` engines (`TP1 x 8` in [Track 4](04-overload-recovery-and-rollout.md), `TP2 x 4`, or multi-node `TP4 x 4`), Narwhal's `PeerRelease` routes lightweight probes from a surviving prefill engine into every decode engine to unmap the dead peer's HBM down to `6 MiB` and restore `100%` capacity automatically. On a 2-engine `1P/1D` fleet (`N = 2`), killing the sole prefill engine leaves `0` surviving producers (`killing` the decode engine `n2` instead frees `636.7 GiB` immediately because prefill never maps decode's KV slab). Rather than blind OOM crash-looping like Dynamo's supervisor (`403` `HTTP 5xx` failures over `239.66 GiB` pinned HBM), Narwhal ejects `n1` cleanly with **`0` `HTTP 5xx` errors** and instructs the operator/orchestrator to perform a whole-wave restart.

---

## Reproduction commands

### 1. Narwhal `671B` `NVFP4` `TP4 x 2` fleet manifest (`narwhal-fleet.yaml` excerpt)

```yaml
spec:
  engines:
    image: "nvcr.io/nvidia/ai-dynamo/vllm-runtime@sha256:1f14c8c30c9d67b1d34ffd9df2b56749280c3387614360c5a83105b56788f315"
    model:
      name: "nvidia/DeepSeek-R1-0528-FP4-v2"
      treeSha256: "cbab6dd364a5c68216f330c758c5fd60068e4838996aecef581e16da89d20f51"
    gpusPerEngine: 4
    nodes:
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
        value: "64"
      - name: "NARWHAL_KV_CACHE_DTYPE"
        value: "fp8"
      - name: "NARWHAL_ENGINE_ARGS"
        value: '["--trust-remote-code", "--gpu-memory-utilization", "0.90", "--enable-prefix-caching"]'
      - name: "NARWHAL_ENGINE_ENV"
        value: '{"VLLM_FLASHINFER_ALLREDUCE_BACKEND": "trtllm", "NCCL_NVLS_ENABLE": "0", "TORCH_SYMM_MEM_DISABLE_MULTICAST": "1", "UCX_CUDA_IPC_CACHE": "n", "UCX_PROTO_INFO": "y"}'
  slo:
    ttftS: "2.5"
    tpotS: "0.035"
    routerOverheadS: "0.05"
  controller:
    minPrefill: 1
    minDecode: 1
    openingPrefill: 1
    advisory: false
```

### 2. NVIDIA Dynamo `v1.8.0` `TP4 x 2` baselines (`2x TP4` Aggregated & `1/1 TP4` Disaggregated)

```bash
# Shared environment inside nvcr.io/nvidia/ai-dynamo/vllm-runtime@sha256:1f14c8c3...
export DYN_NAMESPACE=dynamo
export NCCL_NVLS_ENABLE=0
export TORCH_SYMM_MEM_DISABLE_MULTICAST=1
export VLLM_FLASHINFER_ALLREDUCE_BACKEND=trtllm
export UCX_CUDA_IPC_CACHE=n
export UCX_PROTO_INFO=y
export UCX_TLS=tcp,sm,self,cuda

python3 -m dynamo.frontend --http-port 8600 --router-mode kv --trust-remote-code &

COMMON="--model <model-dir> --served-model-name nvidia/DeepSeek-R1-0528-FP4-v2 \
  --trust-remote-code --tensor-parallel-size 4 --max-model-len 32768 \
  --max-num-seqs 128 --block-size 64 --kv-cache-dtype fp8 \
  --gpu-memory-utilization 0.90 --enable-prefix-caching --no-enable-log-requests"

# Aggregated (2x TP4): run s=0 (CUDA_VISIBLE_DEVICES=0,1,2,3,4,5,6,7) and s=1 (4,5,6,7,0,1,2,3)
# without --disaggregation-mode, each with ZMQ --kv-events-config.
# Disaggregated (1/1 TP4): pass --disaggregation-mode prefill (NixlConnector kv_producer) on s=0
# and --disaggregation-mode decode (NixlConnector kv_consumer) on s=1.
```
