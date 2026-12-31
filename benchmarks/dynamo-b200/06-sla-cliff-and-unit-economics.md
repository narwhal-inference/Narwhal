# Track 6: Interactive `TPOT` SLA Cliff & Standardized GPU Unit Economics

Status: **Complete** (Task 7, `#1389`).

## Standardized unit-economics definitions

`tools/measurement/phase_trace.py` (`sweep-slo`) scores every recorded request trace and `1 Hz` NVIDIA DCGM hardware joule trace (`DCGM_FI_DEV_TOTAL_ENERGY_CONSUMPTION`) across an interactive `TTFT` x `TPOT` SLA grid (`TTFT in {1.0, 1.5, 2.1, 2.5} s`, `TPOT in {12, 15, 20, 25, 30, 35, 45, 70} ms`) without synthetic smoothing:

1. **SLO Goodput per GPU (`goodput_tok_per_s_per_gpu`):** Output tokens produced by completed `HTTP 200` requests that met **both** `ttft_s <= TTFT` and `tpot_s <= TPOT`, divided by `(duration_s * gpus)`. Tokens emitted by requests that breached either bound, shed with `HTTP 429`, failed with `HTTP 5xx`, or timed out contribute `0` goodput tokens.
2. **Fleet Size Multiplier (`fleet_size_multiplier`):** `goodput_tok_per_s(Narwhal Adaptive) / goodput_tok_per_s(stack)` at the same `(TTFT, TPOT)` SLA. A value above `1.00x` is the price-independent factor by which a cluster must scale GPU count on that stack to match Narwhal's SLO-compliant token output.
3. **TCO per 1M Goodput Tokens (`tco_per_1m_goodput_tokens`):**
   $$\text{TCO}_{1\text{M}} = \frac{N_{\text{GPU}} \cdot (T / 3600) \cdot C_{\text{GPU-hr}} + (E_{\text{J}} / 3.6 \times 10^6) \cdot \text{PUE} \cdot C_{\text{kWh}}}{G_{\text{tok}} / 10^6}$$
   Evaluated at $N_{\text{GPU}} = 8$, facility $\text{PUE} = 1.25$, electricity $C_{\text{kWh}} = \$0.10/\text{kWh}$, and GPU hourly rate $C_{\text{GPU-hr}} \in \{\$3.00, \$4.50, \$6.50\}$ (`$4.50/GPU-hr` primary amortized/reserved B200 baseline).
   For elastic pools (`--state-timeline`), `phase_trace.py` replaces $N_{\text{GPU}} \cdot (T / 3600)$ with time-weighted `active_gpu_hours` from `1 Hz` `/narwhal/state` samples.
4. **Energy per 1k Goodput Tokens (`wh_per_1k_goodput_tokens`):** `(E_J / 3600) / (G_tok / 1000)` directly from `1 Hz` DCGM board-energy counters.
5. **Effective GPU Availability & `MTTR`:** Active serving GPU fraction and Mean Time to Recovery (`recovery_to_ttft_slo_s` after `1.4x` overload spikes, `PeerRelease` HBM unmap + readmission after `SIGKILL`, and degraded GPU-seconds during live P/D rescaling).

---

## 1. `Qwen/Qwen4-35B-A3B-FP8` (`TP1 x 8`) interactive `TPOT` SLA cliff (`TTFT <= 2.1 s`)

Disaggregating prefill from decode keeps Narwhal's `p99` TPOT at `11.5–11.8 ms` across all three 45-minute forward repetitions (`71,565` offered requests each). On `Dynamo 8x` Aggregated, co-scheduling `8K–16K` chunked prefills onto active decode batches inflates `p99` TPOT to `21.2–21.3 ms` (`22.4 ms` during the `16K` burst). Tightening `TPOT` from loose chat (`45 ms`, `22.2 tok/s/user`) to interactive coding (`15 ms`, `66.7 tok/s/user`) and high-speed agentic coding (`12 ms`, `83.3 tok/s/user`) exposes the exact crossover cliff:

### Multi-run 3-repetition aggregate table (`fwd`, `TTFT <= 2.1 s`, `$4.50 / GPU-hr`)

Values for 3-repetition configurations report the **3-run median** alongside `[min–max]` repeatability bounds:

| Configuration (`TP1 x 8`) | `TPOT` Ceiling (`min tok/s/user`) | SLO Attainment (`%`) | SLO Goodput (`tok/s/GPU`) | Fleet Size Multiplier | `TCO / 1M` Goodput Tok (`$4.50/hr`) | `TCO / 1M` (`$3.00` / `$6.50`) | `Wh / 1k` Goodput Tok | `16K` Burst Attainment (`%`) | `16K` Burst Fleet Mult. |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Narwhal Adaptive (`3x`)** | **`<= 12 ms`** (`83.3`) | **`95.47%`** `[95.45–96.11]` | **`3,128.5`** `[3,092.9–3,163.2]` | **`1.00x`** | **`$0.4076`** `[$0.4032–$0.4124]` | `$0.2715` / `$0.5788` | **`0.0647`** | **`98.8%`** | **`1.00x`** |
| **Dynamo `8x` Agg (`3x`)** | **`<= 12 ms`** (`83.3`) | `55.18%` `[54.85–55.25]` | `2,447.3` `[2,438.8–2,453.0]` | **`1.30x`** | `$0.5224` `[$0.5212–$0.5242]` | `$0.3534` / `$0.7520` | `0.0932` | **`15.6%`** | **`6.34x`** |
| **Dynamo `4/4` Disagg (`3x`)** | **`<= 12 ms`** (`83.3`) | `54.11%` `[53.11–54.50]` | `1,564.6` `[1,545.4–1,623.3]` | **`2.02x`** | `$0.8158` `[$0.7863–$0.8259]` | `$0.5495` / `$1.1709` | `0.1347` | `1.5%` | `66.0x` |
| **Narwhal Adaptive (`3x`)** | **`<= 15 ms`** (`66.7`) | **`95.80%`** `[95.63–96.18]` | **`3,133.7`** `[3,095.1–3,164.1]` | **`1.00x`** | **`$0.4070`** `[$0.4031–$0.4121]` | `$0.2714` / `$0.5787` | **`0.0645`** | **`99.0%`** | **`1.00x`** |
| **Dynamo `8x` Agg (`3x`)** | **`<= 15 ms`** (`66.7`) | `85.06%` `[85.03–85.07]` | `3,159.2` `[3,159.1–3,159.3]` | `1.00x` | `$0.4047` `[$0.4047–$0.4047]` | `$0.2728` / `$0.5806` | `0.0721` | **`52.1%`** | **`1.90x`** |
| **Dynamo `4/4` Disagg (`3x`)** | **`<= 15 ms`** (`66.7`) | `55.69%` `[55.59–56.00]` | `1,893.7` `[1,839.9–1,899.2]` | **`1.67x`** | `$0.6740` `[$0.6721–$0.6937]` | `$0.4540` / `$0.9674` | `0.1113` | `1.5%` | `66.1x` |
| **Narwhal Adaptive (`3x`)** | `<= 20 ms` (`50.0`) | `95.81%` `[95.64–96.18]` | `3,133.8` `[3,095.2–3,164.1]` | `1.00x` | `$0.4069` `[$0.4031–$0.4121]` | `$0.2714` / `$0.5787` | **`0.0645`** | **`99.0%`** | **`1.00x`** |
| **Dynamo `8x` Agg (`3x`)** | `<= 20 ms` (`50.0`) | `97.51%` `[97.42–97.72]` | `3,264.9` `[3,264.1–3,266.7]` | `0.97x` | `$0.3916` `[$0.3914–$0.3917]` | `$0.2640` / `$0.5617` | `0.0698` | `92.0%` | `1.08x` |
| **Narwhal Adaptive (`3x`)** | `<= 45 ms` (`22.2`) | `95.82%` `[95.64–96.18]` | `3,134.1` `[3,095.2–3,164.1]` | `1.00x` | `$0.4069` `[$0.4031–$0.4121]` | `$0.2714` / `$0.5787` | **`0.0645`** | `99.0%` | `1.00x` |
| **Dynamo `8x` Agg (`3x`)** | `<= 45 ms` (`22.2`) | `100.00%` `[100.00–100.00]` | `3,286.0` `[3,286.0–3,286.0]` | `0.96x` | `$0.3891` `[$0.3891–$0.3891]` | `$0.2623` / `$0.5581` | `0.0694` | `100.0%` | `0.99x` |
| **Narwhal Fixed `4/4`** (`0` flips) | `<= 15–45 ms` | `89.03%` (`85.52%` at `12 ms`) | `3,015.4` (`2,122.2` at `12 ms`) | `1.05x` (`1.49x`) | `$0.4225` (`$0.6003` at `12 ms`) | `$0.2845` / `$0.6066` | `0.0636` | `79.3%` | `1.25x` |
| **Dynamo `2/6` Disagg** (`1x`) | `<= 15–45 ms` | `39.65%` (`38.91%` at `12 ms`) | `1,825.1` (`1,812.1` at `12 ms`) | **`1.73x`** | `$0.7002` (`$0.7052` at `12 ms`) | `$0.4719` / `$1.0046` | `0.1220` | `0.2%` | `553.6x` |
| **Dynamo `6/2` Disagg** (`1x`) | `<= 15–45 ms` | `27.30%` (`26.44%` at `12 ms`) | `299.3` (`243.8` at `12 ms`) | **`10.57x`** | `$4.2427` (`$5.2094` at `12 ms`) | `$2.8508` / `$6.0986` | `0.5351` | `85.4%` | `1.16x` |

- **Reverse-order hysteresis (`burst -> agentic -> d1k_8k -> p8k_1k`, `TTFT <= 2.1 s`):** When the `16K` burst arrives first, Narwhal Adaptive delivers **`87.55%`** attainment (`2,863.7 tok/s/GPU`, `$0.4454 / 1M`) at `TPOT <= 12 ms` and **`94.05%`** (`2,974.7 tok/s/GPU`, `$0.4287 / 1M`) at `TPOT <= 15 ms`, whereas `Dynamo 8x` Aggregated drops to `53.23%` (`2,370.1 tok/s/GPU`, `1.21x` fleet multiplier) at `12 ms` and `79.20%` at `15 ms`, and `Dynamo 4/4` Disaggregated collapses to `22.90–24.80%` (`561.8–813.7 tok/s/GPU`, **`3.66x–5.10x` fleet multiplier**, `$1.5667–$2.2691 / 1M`).

### `1.4x` overload spike unit economics (`Qwen4-35B`, `TTFT <= 2.1 s`, `$4.50 / GPU-hr`)

During the 300-second `1.4x` traffic spike (`47.0 req/s` `p8k_1k`, `14,127` offered requests) and across the full 15-minute `0.7x -> 1.4x -> 0.7x` trace:

| Configuration | `TPOT` Ceiling | `1.4x` Spike Attainment (`%`) | Spike Goodput (`tok/s/GPU`) | Spike Fleet Multiplier | Spike `TCO / 1M` (`$4.50/hr`) | 15-Min Goodput (`tok/s/GPU`) | 15-Min Fleet Multiplier | 15-Min `TCO / 1M` | `MTTR` to `< 2.1 s` TTFT (`s`) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Narwhal (predictive admission)** | **`<= 15 ms`** | **`42.44%`** | **`2,558.3`** | **`1.00x`** | **`$0.5000`** | **`2,824.2`** (`70.14%`) | **`1.00x`** | **`$0.4517`** | **`0.44`** |
| **Dynamo `8x` Aggregated** | **`<= 15 ms`** | **`0.00%`** | **`0.0`** | **$\infty$** (`0` goodput) | **$\infty$** (`0` goodput) | `1,971.9` (`48.97%`) | **`1.43x`** | `$0.6491` | `11.34` |
| **Dynamo `4/4` Disaggregated** | **`<= 15 ms`** | `4.20%` | `253.0` | **`10.11x`** | `$5.0914` | `1,447.1` (`35.94%`) | **`1.95x`** | `$0.8824` | `194.07` |
| **Narwhal (predictive admission)** | `<= 45 ms` | **`42.44%`** | **`2,558.3`** | **`1.00x`** | **`$0.5000`** | **`2,824.2`** (`70.14%`) | **`1.00x`** | **`$0.4517`** | **`0.44`** |
| **Dynamo `8x` Aggregated** | `<= 45 ms` | `18.13%` | `1,092.7` | **`2.34x`** | `$1.1766` | `2,345.0` (`58.24%`) | **`1.20x`** | `$0.5458` | `11.34` |
| **Dynamo `4/4` Disaggregated** | `<= 45 ms` | `4.20%` | `253.0` | **`10.11x`** | `$5.0914` | `1,447.1` (`35.94%`) | **`1.95x`** | `$0.8824` | `194.07` |

---

## 2. `Qwen/Qwen3-235B-A22B-FP8` (`TP2 x 4`) SLA cliff & unit economics (`TTFT <= 2.5 s`)

On the `222.6 GiB` `235B` model (`TP2 x 4`), Narwhal's `p99` TPOT stays at `23.2 ms` (`21.8 ms` during the `16K` burst), while `Dynamo 4x TP2` Aggregated rises to `31.4 ms` (`33.5 ms` in `agentic` and `31.8 ms` in `burst`):

| Configuration (`TP2 x 4`) | `TPOT` Ceiling (`min tok/s/user`) | SLO Attainment (`%`) | SLO Goodput (`tok/s/GPU`) | Fleet Size Multiplier | `TCO / 1M` Goodput Tok (`$4.50/hr`) | `TCO / 1M` (`$3.00` / `$6.50`) | `Wh / 1k` Goodput Tok | `Agentic` / `Burst` Attainment (`%`) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Narwhal Adaptive (`TP2 x 4`)** | **`<= 25 ms`** (`40.0`) | **`89.41%`** | **`380.5`** | **`1.00x`** | **`$3.3536`** | **`$2.2586` / `$4.8137`** | **`0.5481`** | **`77.8%` / `97.8%`** |
| **Dynamo `4x TP2` Aggregated** | **`<= 25 ms`** (`40.0`) | `84.91%` | `372.9` | `1.02x` | `$3.4325` | `$2.3150` / `$4.9225` | `0.6400` (`+16.8%`) | `71.1%` / `89.5%` |
| **Dynamo `2/2` Static (`TP2 x 4`)** | **`<= 25 ms`** (`40.0`) | `46.62%` | `151.7` | **`2.51x`** | `$8.4042` | `$5.6574` / `$12.0666` | `1.3102` | `0.0%` / `77.1%` |
| **Dynamo + Live SLA Planner (`cuda_ipc`)** | **`<= 25 ms`** (`40.0`) | `13.02%` | `242.2` | **`1.57x`** (`6.87x` req) | `$5.2478` | `$3.5275` / `$7.5416` | `0.6940` | `0.7%` / `0.0%` |
| **Narwhal Adaptive (`TP2 x 4`)** | `<= 35 ms` (`28.6`) | **`89.44%`** | **`380.6`** | **`1.00x`** | **`$3.3532`** | `$2.2583` / `$4.8131` | **`0.5480`** | `77.9%` / `97.8%` |
| **Dynamo `4x TP2` Aggregated** | `<= 35 ms` (`28.6`) | `99.65%` | `413.3` | `0.92x` | `$3.0963` | `$2.0882` / `$4.4403` | `0.5773` | `99.3%` / `99.7%` |
| **Dynamo `2/2` Static (`TP2 x 4`)** | `<= 35 ms` (`28.6`) | `53.23%` | `336.1` | **`1.13x`** (`1.68x` req) | `$3.7927` | `$2.5531` / `$5.4455` | `0.5913` | `0.2%` / `77.1%` |
| **Dynamo + Live SLA Planner (`cuda_ipc`)** | `<= 35–70 ms` | `13.03%` | `242.2` | **`1.57x`** (`6.83x` req) | `$5.2478` | `$3.5274` / `$7.5416` | `0.6940` | `0.7%` / `0.0%` |

- **Tighter `TTFT <= 1.5 s` + `TPOT <= 25 ms` interactive SLA on `Qwen3-235B`:** Narwhal Adaptive holds **`85.26%`** attainment (`374.2 tok/s/GPU`, `$3.4098 / 1M`, `93.0%` on `16K` burst) vs. `Dynamo 4x TP2` Aggregated (`84.83%`, `372.8 tok/s/GPU`, `$3.4331 / 1M`, `89.2%` on `burst`), `Dynamo 2/2` Static (`39.26%`, `145.2 tok/s/GPU`, `2.58x` fleet multiplier, `$8.7787 / 1M`), and `Dynamo + Live SLA Planner` (`12.05%`, `239.7 tok/s/GPU`, `1.56x` fleet multiplier, `$5.3030 / 1M`).

---

## 3. Effective GPU availability, `MTTR`, and `10,000-B200` fleet TCO projections

### Operational availability & recovery comparison

| Operational Event | Narwhal (`v0.64.0`+) | NVIDIA Dynamo (`v1.8.0`) | Unit-Economics Impact |
| --- | --- | --- | --- |
| **Live `TP2` `235B` P/D role rebalance (`3–4` shifts / `45 min`)** | **`<= 0.2 ms`** post-drain HTTP flip (`8 / 8` GPUs active `100.0%` of trace) | **`191.6–574.9 s`** per resize (`1,531 s` = **`56.7%` of trace** in degraded rescaling) | **`1.57x`** token TCO (`6.83x` request goodput) advantage on Narwhal |
| **`1.4x` traffic burst (`300 s`) & recovery** | **`0.44 s` `MTTR`**, `2,558 tok/s/GPU` (`$0.50 / 1M`) at `TPOT <= 15 ms` | **`11.34 s` `MTTR`** (`0` goodput at `15 ms`, `$1.18 / 1M` at `45 ms`) on `8x` agg; **`194.1 s` `MTTR`** (`$5.09 / 1M`) on `4/4` | **`2.34x–10.11x`** lower spike GPU waste |
| **Colocated NVLink worker `SIGKILL`** | `PeerRelease` frees `123 GiB -> 6 MiB` in **`90–92 s`**, readmits **`8 / 8` GPUs** in `~380 s` | Surviving peers pin `~165 GiB` HBM indefinitely; respawns OOM (`7 / 8` GPUs until full-node restart) | Eliminates `12.5%` dead-GPU capacity leak |
| **Live 8-engine image upgrade (`deploy roll`)** | **`99.65%` SLO attainment**, `12,644 / 12,644` streams (`0` drops) | Requires external Kubernetes pod rollout (`223 GiB` reloads) | Zero drain-window outage on bare-metal SSH hosts |

### Parameterized `10,000-B200` (`1,250` x 8-GPU node) fleet projection

At `$4.50 / GPU-hr` (`8,760 h/yr` = **`$394.2M / yr`** compute baseline; `$262.8M / yr` at `$3.00 / GPU-hr`; `$569.4M / yr` at `$6.50 / GPU-hr`), applying the measured `Fleet Size Multiplier` (`M`) yields two operator options—**Option A (Cost Cut):** serve the same SLO-compliant token volume on `10,000 / M` GPUs, or **Option B (Capacity Expansion):** keep all `10,000` GPUs active and capture `(M - 1) x 10,000` equivalent GPUs of extra SLO-compliant capacity:

| Serving Regime Replaced by Narwhal Adaptive | Measured Fleet Multiplier (`M`) | Option A: GPUs Needed for Same Goodput (`GPUs Saved`) | Option A: Annual / 3-Year TCO Saved (`@ $4.50/GPU-hr`) | Option B: Extra Equivalent B200 Capacity on `10,000` GPUs |
| --- | ---: | ---: | ---: | ---: |
| **Dynamo `8x` Aggregated** (`Qwen4-35B`, high-speed `TPOT <= 12 ms` coding SLA) | **`1.30x`** (`1.28x` `3x` med.) | `7,692–7,813` (**`2,187–2,308` saved**) | **`$86.2M–$91.0M / yr`** (**`$258.7M–$272.9M / 3 yr`**) | **`+2,800 to +3,000` eq. B200s** (`+28–30%` revenue capacity) |
| **Dynamo `8x` / `4x` Aggregated** (`1.4x` burst windows, `TPOT <= 45 ms`) | **`1.20x` (15m) – `2.34x` (spike)** | `4,274–8,333` (**`1,667–5,726` saved**) | **`$65.7M / yr`** (15m) – **`$225.7M / yr`** (spike sizing) | **`+2,000` (15m) to `+13,400` (spike) eq. B200s** |
| **Dynamo + Live SLA Planner** (`Qwen3-235B` `TP2 x 4`, `TPOT <= 25–70 ms`) | **`1.57x` tok** (**`6.83x` req**) | `6,369` tok / `1,464` req (**`3,631` tok GPUs saved**) | **`$143.1M / yr`** (**`$429.4M / 3 yr`**) | **`+5,700` eq. B200s** (token goodput) |
| **Dynamo Static Disaggregated** (`4/4` `Qwen4` `1.67–2.02x`; `2/2` `235B` `25 ms` `2.51x`) | **`1.67x – 2.51x`** | `3,984–5,988` (**`4,012–6,016` saved**) | **`$158.2M–$237.2M / yr`** (**`$474.5M–$711.5M / 3 yr`**) | **`+6,700 to +15,100` eq. B200s** |

*Note on loose-SLA batch/chat workloads:* When decode interactivity is unconstrained (`TPOT <= 35–45 ms`) and traffic stays below `1.0x` steady capacity with zero overload spikes, `Dynamo` Aggregated delivers `4%–8%` higher raw token throughput (`M = 0.92x–0.96x`) at `+5.3%` to `+7.6%` higher `Wh / 1k` and `1.36x–1.85x` higher `p99` TPOT. Narwhal's TCO advantage targets production deployments that require disaggregated `TPOT` interactivity (`<= 12–25 ms`), burst resilience, or multi-phase P/D elasticity.

---

## 4. Elastic active-GPU scaling unit economics (`v0.67.0`, `--state-timeline`)

Elastic scaling (`d328f64d8`) shrinks active GPU-hours during low-traffic windows and scales back to `8` GPUs via `POST /narwhal/engines` profile reuse. Both `1,200 s` diurnal runs start on `4` GPUs (`Qwen3-235B` `TP2 x 2`) or `2` GPUs (`Qwen4-35B` `TP1 x 2`). Each pool scales out to `8` GPUs around `t = 300 s` and scales back in after `t = 900 s`.

| Model & Diurnal Trace (`1,200 s`) | `TTFT` / `TPOT` SLA | SLO Attainment (`%`) | Mean Active GPUs | Active vs. Fixed-8 GPU-Hours | Goodput (`tok/s` / Active GPU) | Elastic `TCO / 1M` | Fixed-8 `TCO / 1M` | TCO Change | `Wh / 1k` Goodput Tok |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **`Qwen3-235B` `TP2 x 2..4`** (`1,579` req) | `2.5 s` / `35 ms` | **`90.37%`** (`1,427`) | **`6.06`** | **`2.019`** vs. `2.667` (`-24.3%`) | **`429.8`** (`325.4` fixed-8) | **`$2.9695`** | `$3.9023` | **`-23.9%`** | **`0.4908`** |
| **`Qwen3-235B` `TP2 x 2..4`** (`1,579` req) | `2.5 s` / `25 ms` | **`89.74%`** (`1,417`) | **`6.06`** | **`2.019`** vs. `2.667` (`-24.3%`) | **`428.4`** (`324.4` fixed-8) | **`$2.9793`** | `$3.9151` | **`-23.9%`** | **`0.4924`** |
| **`Qwen4-35B` `TP1 x 2..8`** (`18,422` req, `64 GiB` Host KV) | `2.5 s` / `45 ms` | `71.68%` (`13,204`) | **`5.16`** | **`1.721`** vs. `2.667` (`-35.5%`) | **`1,696.5`** (`1,094.6` fixed-8) | **`$0.7497`** | `$1.1549` | **`-35.1%`** | `0.1030` |
| **`Qwen4-35B` `TP1 x 2..8`** (`18,422` req, `64 GiB` Host KV) | `2.5 s` / `25 ms` | `64.74%` (`11,927`) | **`5.16`** | **`1.721`** vs. `2.667` (`-35.5%`) | **`1,558.2`** (`1,005.3` fixed-8) | **`$0.8162`** | `$1.2574` | **`-35.1%`** | `0.1121` |
| **`Qwen4-35B` `TP1 x 2..8`** (`18,422` req, `64 GiB` Host KV) | `2.1 s` / `15 ms` | `29.33%` (`5,404`) | **`5.16`** | **`1.721`** vs. `2.667` (`-35.5%`) | **`730.7`** (`471.5` fixed-8) | **`$1.7405`** | `$2.6812` | **`-35.1%`** | `0.2391` |

During `Qwen3-235B` quiet phases (`4.14` and `4.24` mean active GPUs), elastic scaling cuts TCO from `$16.36` and `$16.00` to `$8.56 / 1M`. On `Qwen4-35B`, six unseen-ID engines (`e3` through `e8`) joined in `1.23` to `2.38 s`, placing five engines directly into `decode`. At `t = 932.89 s`, six scale-in drains finished in `0.42` to `3.05 s`, and `PeerRelease` freed six GPUs to `6 MiB` in `8.43 s`. In `Qwen4-35B` quiet windows (`2.14` and `2.81` GPUs), `45 ms` TCO drops from `$1.87` and `$2.08` to `$0.51` and `$0.74 / 1M`. The `Qwen4-35B` run reused the `--kv-offloading-size 64` deployment, so continuous PCIe host-cache writes raised peak-phase `p50` TPOT to `15.6` and `17.5 ms`.

---

## Reproduction command

```bash
python3 tools/measurement/phase_trace.py sweep-slo \
  --phases phases-forward.json \
  --requests ./run-dynamo-agg/<point-id>/phase/requests.jsonl \
  --reference-requests ./run-narwhal-adaptive/<point-id>/phase/requests.jsonl \
  --gpu-samples ./run-dynamo-agg/<point-id>/gpu-samples.json \
  --gpu-exporters gpu-exporters.json \
  --gpus 8 \
  --gpu-hour-usd 4.50 \
  --kwh-usd 0.10 \
  --pue 1.25 \
  --ttft-grid 1.0,1.5,2.1,2.5 \
  --tpot-grid 0.012,0.015,0.020,0.025,0.030,0.035,0.045,0.070 \
  --out ./sla-cliff-dynamo-agg.json

# Score an elastic active-GPU run using 1 Hz /narwhal/state timeline samples:
python3 tools/measurement/phase_trace.py sweep-slo \
  --phases phases-elastic.json \
  --requests ./run-narwhal-elastic/<point-id>/phase/requests.jsonl \
  --state-timeline ./run-narwhal-elastic/<point-id>/state-timeline.jsonl \
  --gpu-samples ./run-narwhal-elastic/<point-id>/gpu-samples.json \
  --gpu-exporters gpu-exporters.json \
  --gpus 8 \
  --gpu-hour-usd 4.50 \
  --kwh-usd 0.10 \
  --pue 1.25 \
  --ttft-grid 1.5,2.1,2.5 \
  --tpot-grid 0.012,0.015,0.020,0.025,0.035,0.045,0.070 \
  --out ./sla-cliff-narwhal-elastic.json
```
