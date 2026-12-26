# Track 3: Live Workload Phase Shifts & Energy Efficiency

Status: **Complete** (Task 4, `#1369`).

## Experimental setup

Open-loop phase-shift tests run `tools/measurement/phase_trace.py` inside `tools/measurement/benchmark_runner.py` against one 8x NVIDIA B200 node serving `Qwen/Qwen4-35B-A3B-FP8` (`TP1 x 8`, `nvcr.io/nvidia/ai-dynamo/vllm-runtime@sha256:bdee49fcb3fd1b44a3b2f398f8e5f5ad86565ae9584f96c06a589053bd71a809`) with `1 Hz` DCGM hardware joule counter and utilization sampling (`DCGM_FI_DEV_TOTAL_ENERGY_CONSUMPTION`, `DCGM_FI_DEV_GPU_UTIL`).

- **SLO target:** `TTFT <= 2.1 s` and `TPOT <= 45 ms` (`slo.share = 0.95` for stationary pass/fail). Requests exceeding either bound, shedding with `HTTP 429`, or timing out (`request_timeout_s = 420 s`) count as SLO misses (`goodput = within_slo / duration_s`).
- **Energy metric:** `Wh / 1k goodput tokens` divides total 8-GPU DCGM energy (`energy_j / 3600`) across each window by the output tokens produced by requests that met both TTFT and TPOT targets (`goodput_output_tokens / 1000`).
- **Transport parity:** Dynamo's `NixlConnector` keeps peer CUDA IPC handles persistently mapped across transfers (`engine_ttl` unset). Both stacks run with persistent NVLink CUDA IPC handle caching enabled (`NARWHAL_ENGINE_ENV: '{"VLLM_SERVER_DEV_MODE": "1", "UCX_PROTO_INFO": "y"}'`) so long 45-minute runs (`71,565+` requests) measure scheduling and role allocation on identical NIXL transport settings. Single-host colocated rolling upgrades require `UCX_CUDA_IPC_CACHE=n` (`engine_ttl: 60` peer eviction), which triggers an upstream UCX CUDA IPC remap slowdown after roughly 4,300 evicted transfers; Track 4 (`04-overload-recovery-and-rollout.md`) evaluates `UCX_CUDA_IPC_CACHE=n` separately for `SIGKILL` recovery and `narwhal deploy roll`.
- **Cold-start isolation:** Every 45-minute continuous run starts from a full teardown, verified `0 MiB` across all 8 GPUs, a fresh server boot, and an 8-request warmup (`HTTP 200 x 8`). Zero server restarts occur between phases inside a 45-minute trace.

## `AIConfigurator` cross-check and stationary split sweep

### `AIConfigurator 0.12.0` offline estimator

Running `aiconfigurator 0.12.0` (`b200_sxm`, `vllm`) directly on `Qwen/Qwen4-35B-A3B-FP8` fails with `ValueError: Qwen4MoeForConditionalGeneration is not supported` because its offline lookup tables do not yet include `Qwen4` (Track 5 evaluates live Dynamo SLA Planner actuation on `Qwen/Qwen3-235B-A22B-FP8` at `TP2 x 4`, where `AIConfigurator 0.12.0` runs natively). Using `Qwen3_5MoeForConditionalGeneration` (`35B-A3B` FP8 on `8x b200_sxm`, `TTFT <= 2,100 ms`, `TPOT <= 45 ms`) as an offline proxy recommends:

- **`8K/1K` prefill-heavy:** `4P/4D` (`46.8 seq/s` predicted ceiling)
- **`1K/8K` decode-heavy:** `1P/7D` (`13.6 seq/s`), followed by `2P/6D` (`13.0 seq/s`)
- **`16K/256` prompt burst:** `7P/1D` (`41.2 seq/s`), followed by `6P/2D` (`35.3 seq/s`)

### Stationary capacity sweep across TP1 splits

Poisson open-loop sweeps across the four phase shapes (`p8k_1k` for `75 s`, `burst_16k_256` for `60 s`, `d1k_8k` for `180 s`, and `agentic_12k_512` with an `80%` shared prefix across `64` sessions for `75 s`) confirm that no single static disaggregated split passes all four workloads:

| Workload (`in/out` prompt words / max tokens) | Configuration | Highest Passing Rate (`>= 95%` SLO) | Goodput at Max Passing (`req/s`) | `p50` / `p99` TTFT (ms) | `p99` TPOT (ms) | `Wh / 1k` goodput tok | Next Step Behavior |
| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |
| **`p8k_1k`** (`5,655`w / `1,024`t, `~8K/1K`) | **Narwhal Adaptive** (`4P/4D`) | **`34.0 req/s`** (`97.8%`) | `33.16` | `1,230` / `2,206` | `11.8` | `0.057` | `40.0`: `66.3%` (`26.80 rps`, `327` `HTTP 429`, `3.4 s` `p99` TTFT) |
| `p8k_1k` | Dynamo `4/4` Disagg | **`34.0 req/s`** (`100.0%`) | `33.92` | `313` / `499` | `12.4` | `0.056` | `40.0`: `73.0%` (`29.52 rps`, `4.6 s` `p99` TTFT) |
| `p8k_1k` | Dynamo `2/6` Disagg | `22.0 req/s` (`100.0%`) | `21.27` | `237` / `574` | `7.4` | `0.080` | `28.0`: `93.9%`; `34.0`: `13.4%` (`16.8 s` `p99` TTFT) |
| `p8k_1k` | Dynamo `6/2` Disagg | `16.0 req/s` (`100.0%`) | `15.64` | `174` / `221` | `11.5` | `0.075` | `22.0`: `42.8%` (`9.11 rps`, `8.3 s` `p99` TTFT) |
| `p8k_1k` | Dynamo `8x` Aggregated | **`40.0 req/s`** (`100.0%`) | `40.41` | `250` / `609` | `15.1` | `0.050` | Highest tested rate passed |
| **`d1k_8k`** (`700`w / `8,192`t, `~1K/8K`) | **Narwhal Adaptive** (`-> 1P/7D`) | **`5.8 req/s`** (`99.1%`) | `5.64` | `863` / `2,070` | `10.0` | `0.045` | `7.2`: `71.6%` (`5.03 rps`, `105` `HTTP 429`, `3.4 s` `p99` TTFT) |
| `d1k_8k` | Dynamo `2/6` Disagg | **`7.2 req/s`** (`100.0%`) | `7.02` | `263` / `455` | `11.7` | `0.037` | `8.6`: `82.5%` (`6.87 rps`, `20.5 s` `p99` TTFT) |
| `d1k_8k` | Dynamo `4/4` Disagg | `4.2 req/s` (`100.0%`) | `4.12` | `141` / `176` | `11.0` | `0.046` | `5.8`: `80.8%` (`4.59 rps`, `20.6 s` `p99` TTFT) |
| `d1k_8k` | Dynamo `6/2` Disagg | `2.2 req/s` (`100.0%`) | `2.18` | `97` / `120` | `10.9` | `0.061` | `4.2`: `34.5%` (`1.42 rps`, `80.8 s` `p99` TTFT) |
| `d1k_8k` | Dynamo `8x` Aggregated | **`8.6 req/s`** (`100.0%`) | `8.33` | `320` / `642` | `11.4` | `0.036` | Highest tested rate passed |
| **`agentic_12k_512`** (`8,500`w, `80%` prefix / `512`t) | **Narwhal Adaptive** (`-> 5P/3D`) | **`40.0 req/s`** (`100.0%`) | `40.56` | `628` / `1,561` | `11.9` | `0.064` | `50.0`: `88.2%` (`44.60 rps`, `161` `HTTP 429`, `2.4 s` `p99` TTFT) |
| `agentic_12k_512` | Dynamo `4/4` Disagg | **`50.0 req/s`** (`100.0%`) | `50.59` | `191` / `297` | `11.9` | `0.060` | Highest tested rate passed |
| `agentic_12k_512` | Dynamo `2/6` Disagg | **`50.0 req/s`** (`100.0%`) | `50.59` | `171` / `303` | `8.9` | `0.068` | Highest tested rate passed |
| `agentic_12k_512` | Dynamo `6/2` Disagg | `30.0 req/s` (`100.0%`) | `30.27` | `144` / `292` | `13.3` | `0.067` | `40.0`: `19.0%` (`7.69 rps`, `13.6 s` `p99` TTFT) |
| `agentic_12k_512` | Dynamo `8x` Aggregated | **`50.0 req/s`** (`100.0%`) | `50.59` | `83` / `193` | `9.4` | `0.065` | Highest tested rate passed |
| **`burst_16k_256`** (`10,900`w / `256`t, `~16K/256`) | **Narwhal Adaptive** (`-> 6P/2D`) | **`42.0 req/s`** (`100.0%`) | `41.83` | `606` / `1,546` | **`12.6`** | `0.199` | Highest tested rate passed |
| `burst_16k_256` | Dynamo `6/2` Disagg | **`42.0 req/s`** (`100.0%`) | `41.83` | `473` / `1,446` | `11.7` | `0.199` | Highest tested rate passed |
| `burst_16k_256` | Dynamo `4/4` Disagg | `22.0 req/s` (`100.0%`) | `21.55` | `95` / `453` | `5.3` | `0.235` | `30.0`: `82.5%` (`24.28 rps`, `2.6 s` `p99` TTFT) |
| `burst_16k_256` | Dynamo `2/6` Disagg | `12.0 req/s` (`100.0%`) | `11.58` | `306` / `718` | `3.1` | `0.465` | `22.0`: `5.2%` (`1.12 rps`, `31.2 s` `p99` TTFT, `7.78 Wh/1k`) |
| `burst_16k_256` | Dynamo `8x` Aggregated | **`42.0 req/s`** (`100.0%`) | `41.83` | `176` / `545` | **`36.3`** | `0.180` | `2.9x` higher `p99` TPOT than Narwhal / `6/2` |

## Continuous 45-minute (`2,700 s`) multi-phase workload traces

From the stationary calibration envelope, the continuous 45-minute trace drives four back-to-back Poisson phases at `~90%` of the per-regime adaptive disaggregated ceiling without server restarts:

1. **`p8k_1k` (`0–660 s`):** `31.0 req/s`, `~8K` input / `1,024` output tokens (`20,708` offered requests forward)
2. **`d1k_8k` (`660–1,380 s`):** `5.5 req/s`, `~1K` input / `8,192` output tokens (`3,836` offered requests forward)
3. **`agentic` (`1,380–2,040 s`):** `37.0 req/s`, `~12K` input (`80%` shared prefix across `64` sessions) / `512` output tokens (`24,652` offered requests forward)
4. **`burst` (`2,040–2,700 s`):** `34.0 req/s`, `~16K` input / `256` output tokens (`22,369` offered requests forward)

The reverse trace runs `burst -> agentic -> d1k_8k -> p8k_1k` (`71,623` offered requests over `2,700 s`) to test phase-order hysteresis when a heavy `16K` prompt burst arrives first.

### Aggregate results across all 18 continuous 45-minute runs

| Configuration & Order | Role Shifts | Offered | Within SLO (`%`) | Goodput (`req/s`) | `HTTP 200` | `HTTP 429` | `HTTP 5xx` | Timeouts (`420 s`) | `p50` / `p99` TTFT (ms) | `p50` / `p99` TPOT (ms) | `Wh / 1k` goodput tok | Mean GPU Power (W) | GPU Busy (`%`) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Narwhal Adaptive (`fwd rep1`)** | `8` | `71,565` | `68,577` (**`95.82%`**) | **`25.40`** | `69,203` | `2,362` | **`0`** | **`0`** | `515` / `2,064` | `10.4` / `11.8` | `0.065` | `727.5` | `75.7` |
| **Narwhal Adaptive (`fwd rep2`)** | `8` | `71,565` | `68,830` (**`96.18%`**) | **`25.49`** | `69,273` | `2,292` | **`0`** | **`0`** | `521` / `1,941` | `10.4` / `11.5` | `0.064` | `731.0` | `76.4` |
| **Narwhal Adaptive (`fwd rep3`)** | `8` | `71,565` | `68,443` (**`95.64%`**) | **`25.35`** | `69,048` | `2,517` | **`0`** | **`0`** | `499` / `2,068` | `10.3` / `11.5` | `0.066` | `731.6` | `76.5` |
| *Narwhal Adaptive `fwd` `max - min` spread* | *`0`* | *`0`* | *`387` (`0.54` pp)* | *`0.14`* | *`225`* | *`225`* | *`0`* | *`0`* | *`22` / `127`* | *`0.1` / `0.3`* | *`0.002`* | *`4.1`* | *`0.8`* |
| **Narwhal Fixed `4/4` (`minP=4, minD=4`, `fwd`)** | `0` | `71,565` | `63,711` (`89.03%`) | `23.60` | `65,344` | `6,221` | **`0`** | **`0`** | `976` / `2,277` | `8.8` / `12.2` | `0.064` | `689.0` | `72.3` |
| **Narwhal Fixed `1/7` (`advisory=true`, `fwd`)** | `0` | `71,565` | `36,361` (`50.81%`) | `13.47` | `40,468` | `31,097` | **`0`** | **`0`** | `536` / `2,227` | `5.9` / `10.6` | `0.082` | `661.2` | `89.8` |
| **Dynamo `8x` Aggregated (`fwd rep1`)** | `0` | `71,565` | `71,565` (`100.00%`) | `26.51` | `71,565` | `0` | `0` | `0` | `180` / `627` | `11.7` / `21.3` | `0.069` | `820.1` | `99.7` |
| **Dynamo `8x` Aggregated (`fwd rep2`)** | `0` | `71,565` | `71,565` (`100.00%`) | `26.51` | `71,565` | `0` | `0` | `0` | `180` / `598` | `11.7` / `21.3` | `0.069` | `819.5` | `99.8` |
| **Dynamo `8x` Aggregated (`fwd rep3`)** | `0` | `71,565` | `71,565` (`100.00%`) | `26.51` | `71,565` | `0` | `0` | `0` | `180` / `582` | `11.7` / `21.2` | `0.069` | `819.7` | `99.8` |
| *Dynamo `8x` Agg `fwd` `max - min` spread* | *`0`* | *`0`* | *`0` (`0.00` pp)* | *`0.00`* | *`0`* | *`0`* | *`0`* | *`0`* | *`0` / `45`* | *`0.0` / `0.1`* | *`0.000`* | *`0.6`* | *`0.1`* |
| **Dynamo `4/4` Disagg (`fwd rep1`)** | `0` | `71,565` | `40,076` (`56.00%`) | `14.84` | `71,475` | `0` | `0` | `90` | `354` / `125,741` | `9.1` / `15.0` | `0.111` | `656.4` | `67.2` |
| **Dynamo `4/4` Disagg (`fwd rep2`)** | `0` | `71,565` | `39,785` (`55.59%`) | `14.74` | `71,474` | `0` | `0` | `91` | `362` / `125,675` | `9.2` / `15.4` | `0.111` | `655.9` | `67.0` |
| **Dynamo `4/4` Disagg (`fwd rep3`)** | `0` | `71,565` | `39,851` (`55.69%`) | `14.76` | `71,477` | `0` | `0` | `88` | `358` / `125,580` | `9.1` / `15.1` | `0.115` | `656.7` | `67.0` |
| *Dynamo `4/4` Disagg `fwd` `max - min` spread* | *`0`* | *`0`* | *`291` (`0.41` pp)* | *`0.10`* | *`3`* | *`0`* | *`0`* | *`3`* | *`8` / `161`* | *`0.1` / `0.4`* | *`0.004`* | *`0.8`* | *`0.2`* |
| **Dynamo `2/6` Disagg (`fwd rep1`)** | `0` | `71,565` | `28,377` (`39.65%`) | `10.51` | `62,016` | `0` | `0` | `9,549` | `11,704` / `265,352` | `7.0` / `12.4` | `0.122` | `696.6` | `87.8` |
| **Dynamo `6/2` Disagg (`fwd rep1`)** | `0` | `71,565` | `19,534` (`27.30%`) | `7.23` | `55,267` | `0` | `0` | `16,298` | `40,639` / `309,389` | `12.8` / `16.7` | `0.535` | `575.9` | `49.0` |
| **Narwhal Adaptive (`reverse`)** | `10` | `71,623` | `67,391` (**`94.09%`**) | **`24.96`** | `68,528` | `3,095` | **`0`** | **`0`** | `511` / `2,382` | `9.8` / `14.2` | `0.068` | `729.0` | `77.6` |
| **Dynamo `8x` Aggregated (`reverse`)** | `0` | `71,623` | `71,592` (`99.96%`) | `26.52` | `71,623` | `0` | `0` | `0` | `178` / `1,125` | `11.7` / `21.4` | `0.069` | `820.6` | `99.7` |
| **Dynamo `6/2` Disagg (`reverse`)** | `0` | `71,623` | `24,306` (`33.94%`) | `9.00` | `59,634` | `0` | `0` | `11,989` | `11,632` / `379,051` | `12.6` / `15.1` | `0.445` | `530.3` | `43.2` |
| **Dynamo `4/4` Disagg (`reverse`)** | `0` | `71,623` | `17,763` (`24.80%`) | `6.58` | `70,749` | `0` | `0` | `874` | `36,805` / `129,717` | `9.3` / `15.3` | `0.243` | `709.0` | `75.1` |
| **Dynamo `2/6` Disagg (`reverse`)** | `0` | `71,623` | `13,724` (`19.16%`) | `5.08` | `56,990` | `0` | `0` | `14,633` | `44,799` / `286,036` | `8.3` / `13.8` | `0.122` | `664.9` | `81.6` |

### Per-phase breakdown (forward trace: `p8k_1k -> d1k_8k -> agentic -> burst`)

Values for 3-repetition configurations show `rep2` (median repetition) alongside the 3-run range where applicable:

| Configuration | Phase | Offered | Within SLO (`%`) | Goodput (`req/s`) | `p50` / `p99` TTFT (ms) | `p50` / `p99` TPOT (ms) | `Wh / 1k` goodput tok | `HTTP 429` / Timeouts |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Narwhal Adaptive** (`rep2`, `3x` range) | `p8k_1k` | `20,708` | **`98.2%`** (`95.0–98.2%`) | `30.80` | `790` / `1,802` | `11.0` / `11.6` | `0.056` | `347` / `0` |
| **Narwhal Adaptive** | `d1k_8k` | `3,836` | **`96.3%`** (`93.0–96.3%`) | `5.13` | `772` / `2,141` | `9.2` / `11.7` | `0.042` | `95` / `0` |
| **Narwhal Adaptive** | `agentic` | `24,652` | **`91.9%`** (`91.9–94.6%`) | `34.34` | `449` / `2,397` | `10.5` / `11.6` | `0.074` | `1,623` / `0` |
| **Narwhal Adaptive** | `burst` | `22,369` | **`99.0%`** (`97.2–99.0%`) | `33.55` | `354` / `1,137` | `9.4` / `11.1` | `0.217` | `227` / `0` |
| **Narwhal Fixed `4/4`** (`0` flips) | `p8k_1k` | `20,708` | `96.9%` | `30.40` | `959` / `2,039` | `10.9` / `11.6` | `0.057` | `513` / `0` |
| **Narwhal Fixed `4/4`** | `d1k_8k` | `3,836` | `90.9%` | `4.84` | `1,019` / `2,536` | `12.1` / `12.5` | `0.037` | `231` / `0` |
| **Narwhal Fixed `4/4`** | `agentic` | `24,652` | `90.9%` | `33.97` | `343` / `2,407` | `8.7` / `11.9` | `0.079` | `1,824` / `0` |
| **Narwhal Fixed `4/4`** | `burst` | `22,369` | `79.3%` | `26.88` | `1,985` / `2,345` | `5.3` / `6.5` | `0.262` | `3,653` / `0` |
| **Dynamo `8x` Aggregated** (`rep2`) | `p8k_1k` | `20,708` | `100.0%` | `31.38` | `224` / `680` | `12.3` / `13.5` | `0.060` | `0` / `0` |
| **Dynamo `8x` Aggregated** | `d1k_8k` | `3,836` | `100.0%` | `5.33` | `158` / `356` | `8.8` / `10.9` | `0.045` | `0` / `0` |
| **Dynamo `8x` Aggregated** | `agentic` | `24,652` | `100.0%` | `37.35` | `83` / `630` | `7.1` / `12.5` | `0.088` | `0` / `0` |
| **Dynamo `8x` Aggregated** | `burst` | `22,369` | `100.0%` | `33.89` | `186` / `528` | `14.8` / **`22.4`** | `0.227` | `0` / `0` |
| **Dynamo `4/4` Disagg** (`rep1`, `3x` range) | `p8k_1k` | `20,708` | `100.0%` (`100.0%`) | `31.38` | `294` / `686` | `11.3` / `12.1` | `0.056` | `0` / `0` |
| **Dynamo `4/4` Disagg** | `d1k_8k` | `3,836` | `33.5%` (`30.0–34.4%`) | `1.78` | `13,792` / `50,931` | `12.4` / `13.7` | `0.109` | `0` / `0` |
| **Dynamo `4/4` Disagg** | `agentic` | `24,652` | `72.0%` (`70.6–72.0%`) | `26.89` | `148` / `64,549` | `9.0` / `15.2` | `0.102` | `0` / `0` |
| **Dynamo `4/4` Disagg** | `burst` | `22,369` | `1.5%` (`1.5%`) | `0.51` | `65,266` / `128,327` | `5.3` / `6.2` | `18.123` | `0` / `90` |
| **Dynamo `2/6` Disagg** (`rep1`) | `p8k_1k` | `20,708` | `3.2%` | `1.01` | `43,073` / `66,149` | `8.3` / `8.5` | `2.689` | `0` / `582` |
| **Dynamo `2/6` Disagg** | `d1k_8k` | `3,836` | `83.4%` | `4.44` | `328` / `128,578` | `10.5` / `12.4` | `0.050` | `0` / `0` |
| **Dynamo `2/6` Disagg** | `agentic` | `24,652` | `99.3%` | `37.08` | `130` / `1,575` | `6.8` / `12.7` | `0.085` | `0` / `0` |
| **Dynamo `2/6` Disagg** | `burst` | `22,369` | `0.2%` | `0.06` | `180,759` / `279,829` | `3.0` / `3.9` | `140.594` | `0` / `8,967` |
| **Dynamo `6/2` Disagg** (`rep1`) | `p8k_1k` | `20,708` | `1.3%` | `0.42` | `83,229` / `103,723` | `13.2` / `14.0` | `4.579` | `0` / `5,884` |
| **Dynamo `6/2` Disagg** | `d1k_8k` | `3,836` | `4.1%` | `0.22` | `148,014` / `313,647` | `12.3` / `13.3` | `0.792` | `0` / `938` |
| **Dynamo `6/2` Disagg** | `agentic` | `24,652` | `0.0%` | `0.00` | `102,483` / `390,196` | `13.0` / `16.3` | `n/a` | `0` / `9,476` |
| **Dynamo `6/2` Disagg** | `burst` | `22,369` | `85.4%` | `28.94` | `314` / `40,043` | `10.1` / `16.9` | `0.253` | `0` / `0` |

### Per-phase breakdown (reverse trace: `burst -> agentic -> d1k_8k -> p8k_1k`)

| Configuration | Phase | Offered | Within SLO (`%`) | Goodput (`req/s`) | `p50` / `p99` TTFT (ms) | `p50` / `p99` TPOT (ms) | `Wh / 1k` goodput tok | `HTTP 429` / Timeouts |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Narwhal Adaptive** (`reverse`) | `burst` | `22,545` | **`99.7%`** | `34.05` | `348` / `1,940` | `9.7` / `11.1` | `0.216` | `67` / `0` |
| **Narwhal Adaptive** | `agentic` | `24,516` | **`96.3%`** | `35.78` | `455` / `1,558` | `10.6` / `14.3` | `0.067` | `903` / `0` |
| **Narwhal Adaptive** | `d1k_8k` | `3,995` | **`86.0%`** | `4.77` | `1,123` / `2,958` | `9.2` / `11.5` | `0.047` | `214` / `0` |
| **Narwhal Adaptive** | `p8k_1k` | `20,567` | **`86.9%`** | `27.07` | `955` / `2,861` | `9.3` / `10.1` | `0.065` | `1,911` / `0` |
| **Dynamo `8x` Aggregated** (`reverse`) | `burst` | `22,545` | `100.0%` | `34.16` | `185` / `484` | `15.3` / **`22.9`** | `0.227` | `0` / `0` |
| **Dynamo `8x` Aggregated** | `agentic` | `24,516` | `100.0%` | `37.15` | `80` / `220` | `7.0` / `8.0` | `0.086` | `0` / `0` |
| **Dynamo `8x` Aggregated** | `d1k_8k` | `3,995` | `100.0%` | `5.55` | `163` / `300` | `9.0` / `15.1` | `0.046` | `0` / `0` |
| **Dynamo `8x` Aggregated** | `p8k_1k` | `20,567` | `99.8%` | `31.12` | `247` / `1,639` | `12.4` / `16.7` | `0.062` | `0` / `0` |
| **Dynamo `6/2` Disagg** (`reverse`) | `burst` | `22,545` | `100.0%` | `34.16` | `266` / `563` | `9.6` / `10.9` | `0.216` | `0` / `0` |
| **Dynamo `6/2` Disagg** | `agentic` | `24,516` | `6.3%` | `2.35` | `25,731` / `46,972` | `14.5` / `15.3` | `1.335` | `0` / `512` |
| **Dynamo `6/2` Disagg** | `d1k_8k` | `3,995` | `5.2%` | `0.29` | `145,638` / `317,046` | `12.4` / `12.6` | `0.655` | `0` / `769` |
| **Dynamo `6/2` Disagg** | `p8k_1k` | `20,567` | `0.0%` | `0.00` | `184,553` / `403,224` | `12.9` / `14.0` | `n/a` | `0` / `10,708` |
| **Dynamo `4/4` Disagg** (`reverse`) | `burst` | `22,545` | `1.0%` | `0.35` | `64,130` / `129,752` | `5.3` / `5.7` | `31.785` | `0` / `281` |
| **Dynamo `4/4` Disagg** | `agentic` | `24,516` | `60.9%` | `22.63` | `169` / `126,380` | `9.2` / `15.6` | `0.133` | `0` / `593` |
| **Dynamo `4/4` Disagg** | `d1k_8k` | `3,995` | `25.2%` | `1.40` | `22,476` / `94,529` | `12.4` / `12.9` | `0.151` | `0` / `0` |
| **Dynamo `4/4` Disagg** | `p8k_1k` | `20,567` | `7.7%` | `2.41` | `49,849` / `133,629` | `13.2` / `13.7` | `0.718` | `0` / `0` |
| **Dynamo `2/6` Disagg** (`reverse`) | `burst` | `22,545` | `0.2%` | `0.07` | `170,537` / `290,521` | `3.0` / `3.9` | `139.586` | `0` / `9,035` |
| **Dynamo `2/6` Disagg** | `agentic` | `24,516` | `38.7%` | `14.39` | `5,229` / `289,341` | `8.2` / `14.7` | `0.256` | `0` / `5,172` |
| **Dynamo `2/6` Disagg** | `d1k_8k` | `3,995` | `100.0%` | `5.55` | `275` / `371` | `10.4` / `12.3` | `0.040` | `0` / `0` |
| **Dynamo `2/6` Disagg** | `p8k_1k` | `20,567` | `0.9%` | `0.28` | `37,804` / `65,967` | `8.3` / `12.9` | `7.814` | `0` / `426` |

## Narwhal in-place role-switch timeline

Across all six 45-minute Narwhal runs (`429,448` offered requests, `34` live in-place role flips across the four adaptive runs), Narwhal recorded `0` `HTTP 5xx` responses, `0` stream failures, and `0` engine ejections. Every engine kept its checkpoint and KV buffers loaded (`kv_role: kv_both`) and flipped roles in `<= 0.3 ms` once drained:

| Run | Elapsed (`s`) | Phase Boundary | Engine | Target Role | Drain Time (`s`) | Resulting Split |
| --- | ---: | --- | --- | --- | ---: | --- |
| `narwhal_adaptive_fwd_rep2` | `0.0` | `p8k_1k` (`0 s`) | opening | opening | `0.0000` | `4P / 4D` |
| `narwhal_adaptive_fwd_rep2` | `667.6` | `d1k_8k` (`660 s`) | `n1` | `decode` | `0.0003` | `3P / 5D` |
| `narwhal_adaptive_fwd_rep2` | `682.0` | `d1k_8k` (`660 s`) | `n2` | `decode` | `0.0003` | `2P / 6D` |
| `narwhal_adaptive_fwd_rep2` | `697.8` | `d1k_8k` (`660 s`) | `n3` | `decode` | `0.0003` | `1P / 7D` |
| `narwhal_adaptive_fwd_rep2` | `1,394.1` | `agentic` (`1,380 s`) | `n6` | `prefill` | `0.0000` | `2P / 6D` |
| `narwhal_adaptive_fwd_rep2` | `1,406.2` | `agentic` (`1,380 s`) | `n3` | `prefill` | `0.0000` | `3P / 5D` |
| `narwhal_adaptive_fwd_rep2` | `1,428.1` | `agentic` (`1,380 s`) | `n1` | `prefill` | `0.0000` | `4P / 4D` |
| `narwhal_adaptive_fwd_rep2` | `1,454.8` | `agentic` (`1,380 s`) | `n2` | `prefill` | `0.0000` | `5P / 3D` |
| `narwhal_adaptive_fwd_rep2` | `2,075.4` | `burst` (`2,040 s`) | `n7` | `prefill` | `0.0000` | `6P / 2D` |
| `narwhal_adaptive_rev_rep1` | `0.0` | `burst` (`0 s`) | opening | opening | `0.0000` | `4P / 4D` |
| `narwhal_adaptive_rev_rep1` | `17.3` | `burst` (`0 s`) | `n5` | `prefill` | `0.0000` | `5P / 3D` |
| `narwhal_adaptive_rev_rep1` | `32.5` | `burst` (`0 s`) | `n8` | `prefill` | `0.0000` | `6P / 2D` |
| `narwhal_adaptive_rev_rep1` | `796.3` | `agentic` (`660 s`) | `n1` | `decode` | `0.0003` | `5P / 3D` |
| `narwhal_adaptive_rev_rep1` | `1,331.1` | `d1k_8k` (`1,320 s`) | `n2` | `decode` | `0.0003` | `4P / 4D` |
| `narwhal_adaptive_rev_rep1` | `1,340.3` | `d1k_8k` (`1,320 s`) | `n3` | `decode` | `0.0003` | `3P / 5D` |
| `narwhal_adaptive_rev_rep1` | `1,350.7` | `d1k_8k` (`1,320 s`) | `n4` | `decode` | `0.0003` | `2P / 6D` |
| `narwhal_adaptive_rev_rep1` | `1,365.2` | `d1k_8k` (`1,320 s`) | `n5` | `decode` | `0.0003` | `1P / 7D` |
| `narwhal_adaptive_rev_rep1` | `2,076.7` | `p8k_1k` (`2,040 s`) | `n7` | `prefill` | `0.0000` | `2P / 6D` |
| `narwhal_adaptive_rev_rep1` | `2,091.5` | `p8k_1k` (`2,040 s`) | `n6` | `prefill` | `0.0000` | `3P / 5D` |
| `narwhal_adaptive_rev_rep1` | `2,718.8` | post-`p8k_1k` drain | `n1` | `prefill` | `0.0002` | `4P / 4D` |

## Key observations

1. **Narwhal Adaptive vs. all static disaggregated Dynamo splits:** Narwhal Adaptive achieved `95.64%–96.18%` SLO attainment forward (`25.35–25.49 req/s` goodput, `0.54` pp 3-run spread) and `94.09%` reverse (`24.96 req/s`). Every static Dynamo disaggregated split collapsed once traffic left its tuned regime: `Dynamo 4/4` scored `55.59%–56.00%` forward (`14.74–14.84 req/s`, `+71.8%` higher goodput on Narwhal) and `24.80%` reverse (`6.58 req/s`, `3.79x` higher goodput on Narwhal); `Dynamo 2/6` scored `39.65%` forward and `19.16%` reverse; `Dynamo 6/2` scored `27.30%` forward and `33.94%` reverse.
2. **Isolating in-place role hot-swap from predictive admission:** Locking Narwhal to `4P/4D` (`minPrefill: 4, minDecode: 4`, `0` flips) still beat `Dynamo 4/4` (`89.03%` vs. `55.59%–56.00%`) because predictive `HTTP 429` admission prevented multi-minute queue spillover across phase boundaries (`2.28 s` vs. `125.7 s` `p99` TTFT). Enabling live in-place role switching raised attainment by another `+6.8` to `+7.2` percentage points overall (`+19.7` pp on `burst`, `79.3% -> 99.0%`) and cut `p50` TTFT nearly in half (`976 ms -> 499–521 ms`).
3. **Narwhal Adaptive vs. `Dynamo 8x` Aggregated:** Because `Qwen4-35B-A3B-FP8` takes only `36 GiB` of weights per `180 GiB` B200 GPU and activates `3B` parameters per token, `Dynamo 8x` Aggregated held `100.00%` attainment forward (`26.51 req/s`, `+4.0%` over Narwhal) and `99.96%` reverse under a `45 ms` TPOT ceiling. That single-pool throughput comes with `1.8x–1.9x` higher `p99` TPOT across the 45-minute trace (`21.2–21.4 ms` vs. `11.5–11.8 ms` on Narwhal, and `36.3 ms` vs. `12.6 ms` at `42 req/s` `16K/256` bursts), `+12.3%` higher continuous GPU power draw (`819.5–820.6 W/GPU` vs. `727.5–731.6 W/GPU`), and `+6.2%` more energy per goodput token (`0.069` vs. `0.064–0.066 Wh/1k`).

## Reproduction commands

### 1. Phase schedule (`phases-forward.json`)

```json
{
  "schema": 1,
  "endpoint": "/v1/chat/completions",
  "seed": 42,
  "request_timeout_s": 420.0,
  "slo": {
    "ttft_s": 2.1,
    "tpot_s": 0.045,
    "share": 0.95
  },
  "phases": [
    {
      "name": "p8k_1k",
      "duration_s": 660.0,
      "rate_rps": 31.0,
      "input_tokens": 5655,
      "output_tokens": 1024,
      "prefix_tokens": 0,
      "sessions": 0,
      "arrival": "poisson"
    },
    {
      "name": "d1k_8k",
      "duration_s": 720.0,
      "rate_rps": 5.5,
      "input_tokens": 700,
      "output_tokens": 8192,
      "prefix_tokens": 0,
      "sessions": 0,
      "arrival": "poisson"
    },
    {
      "name": "agentic",
      "duration_s": 660.0,
      "rate_rps": 37.0,
      "input_tokens": 8500,
      "output_tokens": 512,
      "prefix_tokens": 6800,
      "sessions": 64,
      "arrival": "poisson"
    },
    {
      "name": "burst",
      "duration_s": 660.0,
      "rate_rps": 34.0,
      "input_tokens": 10900,
      "output_tokens": 256,
      "prefix_tokens": 0,
      "sessions": 0,
      "arrival": "poisson"
    }
  ]
}
```

Reverse runs reverse the `phases` array (`burst -> agentic -> d1k_8k -> p8k_1k`).

### 2. Run and score with `benchmark_runner.py` and `phase_trace.py`

```bash
# Narwhal fleet (router at http://127.0.0.1:8000, token in NARWHAL_ROUTER_TOKEN):
python3 tools/measurement/benchmark_runner.py \
  --base http://127.0.0.1:8000 \
  --router-token-env NARWHAL_ROUTER_TOKEN \
  --model Qwen/Qwen4-35B-A3B-FP8 \
  --plan plan.json \
  --out ./run-narwhal-fwd

# External Dynamo frontend (http://127.0.0.1:8600, worker metrics on 8100..8107):
python3 tools/measurement/benchmark_runner.py \
  --endpoint-url http://127.0.0.1:8600 \
  --engine-metrics e1=http://127.0.0.1:8100/metrics \
  --engine-metrics e2=http://127.0.0.1:8101/metrics \
  --engine-metrics e3=http://127.0.0.1:8102/metrics \
  --engine-metrics e4=http://127.0.0.1:8103/metrics \
  --engine-metrics e5=http://127.0.0.1:8104/metrics \
  --engine-metrics e6=http://127.0.0.1:8105/metrics \
  --engine-metrics e7=http://127.0.0.1:8106/metrics \
  --engine-metrics e8=http://127.0.0.1:8107/metrics \
  --model Qwen/Qwen4-35B-A3B-FP8 \
  --plan plan.json \
  --out ./run-dynamo-fwd

# Score per-phase and aggregate SLO goodput + DCGM Wh / 1k goodput tokens:
python3 tools/measurement/phase_trace.py score \
  --phases phases-forward.json \
  --requests ./run-narwhal-fwd/<point-id>/phase/requests.jsonl \
  --gpu-samples ./run-narwhal-fwd/<point-id>/gpu-samples.json \
  --gpu-exporters gpu-exporters.json \
  --out ./scored.json
```
