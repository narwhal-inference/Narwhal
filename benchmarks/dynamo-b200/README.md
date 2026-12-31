# Narwhal vs. NVIDIA Dynamo on 8x NVIDIA B200

Evaluation record for Milestone 50 comparing Narwhal `v0.64.0`+ and NVIDIA Dynamo `v1.8.0` across `35B`, `235B`, and `671B` models on `vLLM` and `SGLang` over one 8x NVIDIA B200 node (`183,359 MiB` HBM3e per GPU, NVLink intra-node fabric, NVIDIA driver `580.159.03`, `1 Hz` DCGM hardware joule counters).

## Executive summary across all 9 tracks

| Regime & Workload (8x NVIDIA B200) | Narwhal (`v0.64.0`+) | Dynamo Aggregated (`v1.8.0`) | Dynamo Static Disaggregated | Dynamo + Live SLA Planner |
| --- | --- | --- | --- | --- |
| **`35B` `TP1 x 8` (`vLLM`) Interactive Shifts** (`TTFT <= 2.1 s`, `TPOT <= 12 / 15 ms`, `3x` median) | **`95.47%` / `95.80%`** (`3,129` / `3,134 tok/s/GPU`, **`$0.41 / 1M`**, `0.065 Wh/1k`, `11.5 ms` `p99` TPOT) | `55.18%` (`1.30x` fleet) / `85.06%` (`21.3 ms` `p99` TPOT; `15.6%` on `16K` burst at `12 ms`) | `54.11%` (`2.02x` fleet) fwd; `22.90–24.80%` (`3.66–5.10x` fleet) rev | Incompatible (`Qwen4` hybrid attention/Mamba cache) |
| **`35B` `TP1 x 8` (`vLLM`) `1.4x` Spike, `SIGKILL` & Rollout** (`TTFT <= 2.1 s`, `TPOT <= 15 / 45 ms`) | **`2,558 tok/s/GPU`** (`19.99 req/s`) spike, **`0.44 s` MTTR**, `PeerRelease -> 6 MiB` (`8/8` restored), **`99.65%` `deploy roll`** | `0.0 tok/s/GPU` (`15 ms`) / `1,093` (`45 ms`, `2.34x` fleet), `11.34 s` MTTR | `253 tok/s/GPU` (`10.11x` fleet), `194.1 s` MTTR, `~165 GiB` pinned OOM on crash | — |
| **`235B` `TP2 x 4` (`vLLM`) 45-Min Shifts** (`TTFT <= 2.5 s`, `TPOT <= 25 / 35 ms`) | **`89.41%` / `89.44%`** (`380.5 tok/s/GPU`, **`$3.35 / 1M`**, `0.548 Wh/1k`, `23.2 ms` `p99` TPOT, `<= 0.2 ms` post-drain flip) | `84.91%` (`$3.43 / 1M`, `0.640 Wh/1k`) / `99.65%` (`31.4 ms` `p99` TPOT) | `46.62%` (`2.51x` fleet, `$8.40 / 1M`) / `53.23%` (`129.8 s` `p99` TTFT) | `13.02%` / `13.03%` (`1.57x` tok / `6.83x` req fleet, `511` `5xx`, `3.2–9.6 min` weight-reload resizes) |
| **`235B` `TP2 x 4` (`vLLM`) `256K` Coding Traces** (`144` sessions, `TTFT <= 2.5 s`, `TPOT <= 35 ms`) | **`89.05%`** (`257.5 tok/s/GPU`, **`$4.94 / 1M`**, `0.660 Wh/1k`, `30.6 ms` `p99` TPOT) | `74.30%` (`1.14x` fleet, `$5.66 / 1M`, `0.872 Wh/1k`, `61.9 ms` `p99` TPOT) | `73.49%` (`1.18x` fleet, `$5.81 / 1M`, `12.8 s` `p99` TTFT) | `75.16%` (`1.15x` fleet, `$5.69 / 1M`, `12.3 s` `p99` TTFT) |
| **`235B` `TP2 x 4` (`SGLang`) Shifts & `1.4x` Spike** (`TTFT <= 2.5 s`, `TPOT <= 25 / 35 ms`) | **`69.98%` (`25 ms`) / `89.00%` (15m overload)** (`315.3 tok/s/GPU`, **`3.21 req/s`** spike, **`0.11 s` MTTR**, `0.2–0.3 ms` flip) | `43.36%` (`1.30x` fleet at `25 ms`) / `64.51%` (`1.38x` fleet, `1.18 req/s` spike) | `36.76%` (`3.09x` fleet at `25 ms`) / `50.46%` (`1.76x` fleet, `72.9 s` MTTR) | `49.06%` (`1.46x` fleet) / `64.34%` (`739` `5xx`; `34.45%` unassisted Mooncake pin) |
| **`671B` `TP4 x 2` (`vLLM` `NVFP4`) Shifts, `1.4x` Spike & `SIGKILL`** (`TTFT <= 2.5 s`, `TPOT <= 35 ms`) | `95.65%` shifts (`0.786 Wh/1k`, **`9.8 ms` `16K` burst `p99` TPOT**); **`74.57%` (`316.2 tok/s/GPU`, `0.07 s` MTTR)** overload; **`0` `5xx`** on `TP4` `SIGKILL` | **`99.40%`** shifts (`0.914 Wh/1k`, `22.3 ms` burst `p99` TPOT); `32.44%` (`2.30x` fleet, **`0.00 req/s` spike**, `126.9 s` MTTR) overload | `94.00%` shifts (`7.22 s` `p99` TTFT); `22.27%` (`3.35x` fleet, `0.0%` recovery) overload; **`239.7 GiB` pinned OOM (`403` `5xx`)** on `TP4` `SIGKILL` | Not applicable (`N = 2` engines on one 8-GPU node) |

### Focused `v0.67.0` capability updates (`d328f64d8`, 8x NVIDIA B200)

| `v0.67.0` Capability & Workload | Measured Result on 8x NVIDIA B200 | Baseline Comparison | Report |
| --- | --- | --- | --- |
| **Host-RAM KV tiering (`35B` `TP1 x 8`, `256K` steady, `64 GiB`/engine)** | **`99.93%` SLO** (`4,578 / 4,581`), **`0` `kv_capacity` `429`s**, `499.5 tok/s/GPU`, **`$2.54 / 1M`**, **`0.264 Wh/1k`**, **`7.59 ms` `p99` TPOT**, `318.5M` host-cached tokens | Up from `92.71%` and `96.73%` untiered (`-13.2%` energy vs. sticky Dynamo `8x` Agg without session headers) | [Track 7](07-production-coding-trace-replay.md) |
| **Host-RAM KV tiering (`235B` `TP2 x 4`, `32K` peak, `128 GiB`/engine)** | **`90.12%` SLO** (`1,778 / 1,973`, **`100.00%` of admitted `200`s**), **`261.0 tok/s/GPU`**, **`$4.87 / 1M`**, **`0.643 Wh/1k`**, `1.26M` host-cached tokens | Up from `89.05%` / `257.5 tok/s/GPU` / `$4.94 / 1M` untiered (`1.15x` to `1.19x` vs. Dynamo modes) | [Track 7](07-production-coding-trace-replay.md) |
| **Live elastic active-GPU scaling (`235B` `TP2 x 2..4` & `35B` `TP1 x 2..8`)** | **`90.37%` SLO** on **`6.06` mean GPUs** (**`-24.3%` GPU-hrs**, **`$2.97 / 1M`**) on `235B`, **`5.16` mean GPUs** (**`-35.5%` GPU-hrs**, **`-35.1%` TCO**) on `35B` | `$2.97` vs. `$3.90 / 1M` fixed-8 on `235B`, `1.10` to `2.38 s` profile-reuse joins, `8.43` to `10.68 s` `PeerRelease` to `4` to `6 MiB` | [Track 5](05-dynamo-sla-planner.md), [Track 6](06-sla-cliff-and-unit-economics.md) |
| **`P0`/`P2` priority admission & preemption (`35B` `TP1 x 8`, `1.4x` spike)** | **`0` `P0` preempted (`0 / 14,156`)** vs. **`1,479` `P2` preempted**, **`10.30 req/s` `P0` spike goodput**, **`19.74 ms` `P0` `p99` TPOT**, **`0.21 s` TTFT recovery** | **`5.92x` higher `P0` vs. `P2` spike goodput** (`10.30` vs. `1.74 req/s`, `43.73%` vs. `7.38%` spike attainment) | [Track 4](04-overload-recovery-and-rollout.md) |

## Standardized unit-economics metrics & fleet TCO calculator

All open-loop runs are scored directly from recorded request timestamps and `1 Hz` NVIDIA DCGM board-energy counters (`tools/measurement/phase_trace.py sweep-slo`):

- **SLO Goodput per GPU (`goodput_tok_per_s_per_gpu`):** Output tokens from completed `HTTP 200` responses meeting both `TTFT` and `TPOT` bounds, divided by `(duration_s * 8)`. Out-of-SLO responses, `HTTP 429` sheds, and `HTTP 5xx` errors contribute `0` goodput tokens.
- **Fleet Size Multiplier (`M`):** `goodput_tok_per_s(Narwhal) / goodput_tok_per_s(baseline)` on the identical offered trace and `(TTFT, TPOT)` target (`price-independent` hardware ratio).
- **TCO per 1M Goodput Tokens (`tco_per_1m_goodput_tokens`):**
  $$\text{TCO}_{1\text{M}} = \frac{N_{\text{GPU}} \cdot (T / 3600) \cdot C_{\text{GPU-hr}} + (E_{\text{J}} / 3.6 \times 10^6) \cdot \text{PUE} \cdot C_{\text{kWh}}}{G_{\text{tok}} / 10^6}$$
  Evaluated at `$4.50 / GPU-hr` (`$3.00` and `$6.50 / GPU-hr` sensitivity in [Track 6](06-sla-cliff-and-unit-economics.md)), `$0.10 / kWh`, and `PUE = 1.25`.
- **Parameterized `N`-GPU fleet projection:** For a cluster of $N$ GPUs at hourly rate $C_{\text{GPU-hr}}$ ($\text{Annual Baseline} = N \times 8,760 \times C_{\text{GPU-hr}}$, e.g., `$394.2M / yr` for `10,000` B200s at `$4.50 / GPU-hr`), replacing a baseline with measured multiplier $M > 1$ either reduces required GPUs to $N / M$ (**Cost Cut:** saving $(1 - 1/M) \times \text{Annual Baseline}$) or yields $(M - 1) \times N$ equivalent GPUs of additional SLO-compliant token capacity on the existing cluster (**Capacity Expansion**).

## Confidence & scope boundaries

1. **Multi-run repeatability (`Qwen4-35B` `3x` forward traces):** Across three cold-restarted 45-minute runs (`71,565` requests each), Narwhal Adaptive varied by `<= 0.66` percentage points (`[95.45%–96.11%]` at `12 ms` TPOT; `[95.64%–96.18%]` at `45 ms`) and `Dynamo 8x` Aggregated varied by `<= 0.40` points (`[54.85%–55.25%]` at `12 ms`).
2. **Where aggregated or sticky-router baselines lead:**
   - **Loose-TPOT (`35–45 ms`), sub-saturation (`<= 1.0x`) traffic:** When per-user token streaming speed is unconstrained and traffic never exceeds steady capacity, Dynamo Aggregated pools all GPUs for both phases and delivers `4–8%` higher raw goodput (`M = 0.92x–0.96x`) at `+5–16%` higher `Wh / 1k` and `1.36x–2.28x` higher `p99` TPOT.
   - **Single-regime `256K` `35B` sticky prefix sessions (`Track 7`):** A `36 GiB` model leaves `~125 GiB` of HBM free per GPU. With `x-dynamo-session-id` headers, static Dynamo reaches `99.4%` to `100%` attainment vs. `83.5%` to `96.7%` on untiered Narwhal (`2.2x` tighter `p99` TPOT). Enabling `--kv-offloading-size 64` in `v0.67.0` raises non-sticky `Narwhal` steady attainment to `99.93%` (`$2.54 / 1M`, `0` `kv_capacity` `429`s). On `235B` `TP2 x 4`, KV pressure causes aggregated thrashing and Narwhal leads (`90.12%` vs. `73.49%` to `75.16%`).
   - **Two-engine single-node `TP4 x 2` (`Track 9`):** Because `controller.min_prefill = 1` and `controller.min_decode = 1`, a 2-engine node holds `1P/1D` (`0` role flips) and lacks a surviving peer producer (`N >= 3` required) for `PeerRelease` HBM unmapping if the sole prefill engine crashes; multi-node `TP4` fleets (`N >= 3` engines across hosts) are required to unlock dynamic `TP4` pool resizing and automatic `PeerRelease` unmapping.

## Shared baseline & fairness rules

1. Both stacks run identical pinned `nvcr.io/nvidia/ai-dynamo/{vllm,sglang}-runtime:1.8.0` container digests, context lengths, `--max-num-seqs` / `--max-running-requests`, page sizes, KV dtypes, memory fractions, and prefix-caching flags on every track.
2. Every open-loop run starts from a verified `0 MiB` state across all 8 GPUs, runs an 8-request `HTTP 200` warmup, samples `1 Hz` DCGM hardware joules, and confirms `0 MiB` across all 8 GPUs on teardown.
3. Closed-loop `InferenceX` sweeps (`--request-rate inf`) disable Narwhal's `slo.ttft_s` admission shedding; `AgentX` and `cc-traces-weka-062126-256k` runs enable Dynamo `x-dynamo-session-id` headers.

## Evaluation reports

| Track | File | Scope | Status |
| --- | --- | --- | --- |
| 1. Preflight & accuracy (`35B` `TP1`) | [01-preflight-and-accuracy.md](01-preflight-and-accuracy.md) | Pinned image digests, launch flags, `8x7` `narwhal-check`, `cuda_ipc` verification, `lm-eval` (`gsm8k`, `gpqa_diamond`) | Complete |
| 2. InferenceX & AgentX (`35B` `TP1`) | [02-inferencex-and-agentx.md](02-inferencex-and-agentx.md) | Unmodified `infx.bench fixed-seq` (`1K/1K`, `8K/1K`, `1K/8K`) and 1-hour `AgentX` (`16, 32, 64, 128`) | Complete |
| 3. Live workload shifts (`35B` `TP1`) | [03-live-workload-shifts.md](03-live-workload-shifts.md) | Dynamo `2/6`–`6/2` split sweep, continuous forward & reverse `8K/1K -> 1K/8K -> Agentic -> Burst`, `Wh / 1k goodput tokens` | Complete |
| 4. Overload, recovery & rollout (`35B` `TP1`) | [04-overload-recovery-and-rollout.md](04-overload-recovery-and-rollout.md) | `0.7x -> 1.4x -> 0.7x` overload step, mixed `P0`/`P2` decode preemption, prefill/decode `SIGKILL` recovery, live `narwhal deploy roll` | Complete |
| 5. Live Dynamo SLA Planner (`235B` `TP2` `vLLM`) | [05-dynamo-sla-planner.md](05-dynamo-sla-planner.md) | `Qwen/Qwen3-235B-A22B-FP8` (`TP2 x 4`), live `dynamo.planner` vs. Narwhal `TP2` role hot-swap and `TP2 x 2..4` elastic active-GPU scaling | Complete |
| 6. Interactive SLA cliff & unit economics | [06-sla-cliff-and-unit-economics.md](06-sla-cliff-and-unit-economics.md) | Multi-SLA `TPOT` x `TTFT` grid (`12` to `70 ms`), `SLO Goodput / GPU`, `TCO / 1M`, `Fleet Size Multiplier`, `--state-timeline` elastic GPU-hours | Complete |
| 7. Production `256K` coding-trace replay | [07-production-coding-trace-replay.md](07-production-coding-trace-replay.md) | `cc-traces-weka-062126-256k` block-hashed multi-turn & subagent replay on `Qwen4-35B` (`256K`) and `Qwen3-235B` (`TP2`), including `MultiConnector` host-RAM KV tiering | Complete |
| 8. `SGLang` backend parity (`235B` `TP2`) | [08-sglang-backend-parity.md](08-sglang-backend-parity.md) | `nvcr.io/nvidia/ai-dynamo/sglang-runtime:1.8.0` (`TP2 x 4`) 45-min phase shifts & `1.4x` overload vs. Dynamo + SLA Planner | Complete |
| 9. Frontier `671B` Blackwell `NVFP4` (`TP4`) | [09-frontier-671b-nvfp4-tp4.md](09-frontier-671b-nvfp4-tp4.md) | `nvidia/DeepSeek-R1-0528-FP4-v2` (`TP4 x 2`) 45-min phase shifts, `1.4x` overload, and 4-GPU `TP4` `SIGKILL` recovery | Complete |
