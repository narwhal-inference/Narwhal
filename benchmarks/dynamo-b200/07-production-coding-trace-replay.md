# Track 7: Production `256K` Coding-Agent Trace Replay (`cc-traces-weka-062126-256k`)

Status: **Complete** (Task 8, `#1390`).

## Experimental setup & block-hashed trace replay methodology

Tracks 3–6 drive controlled Poisson phase schedules with stationary arrival rates per window. Track 7 evaluates Narwhal `v0.64.0`+ and NVIDIA Dynamo `v1.8.0` on unmodified timestamped production coding-agent sessions from `semianalysisai/cc-traces-weka-062126-256k` (`traces.jsonl`), capturing Zipf prompt growth up to `256K` tokens, multi-turn prefix reuse, concurrent subagent fan-outs, and sub-minute arrival micro-bursts on one 8x NVIDIA B200 node (`183,359 MiB` HBM3e per GPU, NVLink `cuda_ipc`, `1 Hz` DCGM hardware joule telemetry).

- **Deterministic `64`-token `hash_ids` reconstruction (`tools/measurement/coding_trace_replay.py`):** Each turn in `cc-traces-weka-062126-256k` records its arrival timestamp `t`, `input_tokens`, `output_tokens`, `agent_id` (main coding session vs. spawned subagent), and an array of `64`-token block `hash_ids`. `coding_trace_replay.py` maps each `hash_id` deterministically to a `64`-word block drawn from `32` single-BPE-token English words (`SINGLE_TOKEN_WORDS`), preserving exact `64`-token and `128`-token KV cache page alignment across multi-turn edits and subagent branches without requiring private prompt text. Cancelled trace turns with `in == 0` or `out == 0` are filtered deterministically before scheduling.
- **Timestamp fidelity & session headers:** Inter-request timestamps within every session run verbatim, with multi-hour human idle breaks capped at `--max-idle-gap-s 60.0` so sub-minute tool-call bursts and parallel subagent fan-outs remain intact. Dynamo runs pass `--send-session-header` (`x-correlation-id` and `x-dynamo-session-id` set to `session_id`) so `dynamo.frontend --router-mode kv` receives full session affinity. Narwhal runs omit sticky session headers and route dynamically across elastic prefill and decode pools.
- **Cold-start isolation & unit-economics baseline:** All `16` runs start from a verified `0 MiB` state across all `8` B200 GPUs (followed by an `8`-request warmup before measurement) and verify `0 MiB` across all `8` GPUs after teardown. Unit economics use `$4.50 / GPU-hr` (`$36.00 / hr` for the 8-GPU node), `$0.10 / kWh`, and `PUE = 1.25`, matching [06-sla-cliff-and-unit-economics.md](06-sla-cliff-and-unit-economics.md).

---

## Part 1: `Qwen/Qwen3-235B-A22B-FP8` (`TP2 x 4`, `32K` context subset, `TTFT <= 2.5 s`, `TPOT <= 35 ms`)

Both stacks run the pinned `nvcr.io/nvidia/ai-dynamo/vllm-runtime:1.8.0` rootfs (`sha256:1f14c8c30c9d67b1d34ffd9df2b56749280c3387614360c5a83105b56788f315`; Narwhal `USER 0:0` wrapper `sha256:a021e4913270a0071b04c8435cf5deb9bc2d559ccb86e70842216639c7c9af62`) at `--tensor-parallel-size 2`, `--max-model-len 32768`, `--max-num-seqs 128`, `--block-size 128`, `--gpu-memory-utilization 0.90`, and `--enable-prefix-caching` across four `TP2` engines (`111.3 GiB` weights and `~54 GiB` KV cache per GPU), including live `dynamo.planner` (`AIConfigurator 0.12.0`, `VirtualConnector` + `--release-pinned-peers` over NVLink `cuda_ipc`).

### 1. Peak multi-subagent fan-out (`144` sessions, `600 s`, `1,973` turns: `409` main + `1,564` subagents)

The peak `32K`-context coding window schedules `1,973` turns (`3.29 req/s` mean offered rate, `63.78%` corpus `64`-token block reuse across `196,563 / 308,211` blocks) with heavy concurrent subagent fan-out (`79.3%` subagent turns):

| Configuration (`TP2 x 4`) | Role Changes | Offered | Within SLO (`%`) | Goodput (`tok/s/GPU`) | Fleet Mult. | TCO / `1M` Goodput Tok | `Wh / 1k` Goodput Tok | Prefix Hit (`%`) | `p50` / `p95` / `p99` TTFT (ms) | `p50` / `p95` / `p99` TPOT (ms) | Main / Subagent `p99` TPOT (ms) | `200` / `429` / `5xx` |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Narwhal Adaptive + Host KV (`128 GiB`, `v0.67.0`)** | **`3` in-place** | `1,973` | `1,778` (**`90.12%`**) | **`261.0`** | **`0.99x`** | **`$4.87`** | **`0.643`** | `47.8` | `279` / `1,349` / `1,782` | **`19.8` / `30.5` / `31.3`** | **`31.6` / `31.1`** | `1,778` / `195` / **`0`** |
| **Narwhal Adaptive (`NVLink cuda_ipc`)** | **`3` in-place** | `1,973` | `1,757` (**`89.05%`**) | **`257.5`** | **`1.00x`** | **`$4.94`** | **`0.660`** | `47.2` | `245` / `1,397` / `1,776` | **`19.4` / `29.8` / `30.6`** | **`31.9` / `30.3`** | `1,759` / `214` / **`0`** |
| **Dynamo + Live SLA Planner (`cuda_ipc`)** | `0` triggered | `1,973` | `1,483` (`75.16%`) | `223.2` | `1.15x` | `$5.69` | `0.736` | `53.7` | `265` / `10,545` / **`12,299`** | `22.2` / `33.9` / `35.6` | `38.2` / `35.0` | `1,973` / `0` / `0` |
| **Dynamo `4x TP2` Aggregated** | `0` | `1,973` | `1,466` (`74.30%`) | `225.4` | `1.14x` | `$5.66` | **`0.872`** | `58.2` | `141` / `820` / `1,305` | `16.5` / `47.4` / **`61.9`** | **`88.5`** / `52.7` | `1,973` / `0` / `0` |
| **Dynamo `2/2` Static (`cuda_ipc`)** | `0` | `1,973` | `1,450` (`73.49%`) | `218.8` | `1.18x` | `$5.81` | `0.753` | `53.1` | `258` / `11,318` / **`12,822`** | `22.6` / `34.2` / `35.7` | `35.7` / `35.7` | `1,973` / `0` / `0` |

Key findings from the `Qwen3-235B` peak coding replay:

1. **Narwhal leads every Dynamo operating mode on SLO attainment, per-GPU goodput, TCO, tail TPOT, and energy simultaneously.** Out of `1,759` admitted `HTTP 200` requests on Narwhal Adaptive, **`1,757` (`99.89%`)** met both `TTFT <= 2.5 s` and `TPOT <= 35 ms` (`2` `ttft_exceeded`, `0` `tpot_exceeded`, `0` `HTTP 5xx`). Predictive admission shed `214` micro-burst turns with immediate `HTTP 429` (`117` `kv_capacity`, `91` `queue`, `6` `tpot`), delivering **`+14.3%` to `+17.7%` higher SLO goodput per GPU** (`1.14x`–`1.18x` Dynamo fleet size multiplier) and **`13.0%`–`15.0%` lower TCO per `1M` goodput tokens** (`$4.94` vs. `$5.66`–`$5.81`).
2. **Aggregated serving degrades foreground coding interactivity during subagent bursts.** On `Dynamo 4x TP2` Aggregated, `0` requests missed `TTFT`, yet `507` requests missed `TPOT <= 35 ms` because concurrent subagent prefills stalled active decode batches. Aggregate `p99` TPOT jumped to **`61.9 ms`** (`2.02x` higher than Narwhal's `30.6 ms`), and foreground `main_turns` fell to **`57.46%` SLO attainment** (`235 / 409`) with **`88.5 ms` `p99` TPOT** (`2.77x` higher than Narwhal's `31.9 ms`), while consuming **`+32.1%` more energy per goodput token** (`0.872` vs. `0.660 Wh/1k`, `707.5 W` vs. `611.9 W` mean GPU power).
3. **Sub-millisecond post-drain `TP2` flips track sub-minute coding bursts that `dynamo.planner` cannot actuate.** During the `600 s` window, `dynamo.planner` (`30 s` control interval) issued `0` resize events, leaving `2P/2D` prefill queues backed up to `12.3 s` `p99` TTFT (`456` `ttft_exceeded`, `33` `both_exceeded`). Narwhal executed **`3` in-place `TP2` role switches** with `0 GiB` weight reloads and all `8 / 8` GPUs remaining online:

| Trace Elapsed (`s`) | Engine (`2` GPUs) | Transition | Split Change | Post-Drain Flip Actuation (`s`) | Weight Reload (`GiB`) |
| ---: | --- | --- | --- | ---: | ---: |
| `0.01` | — | Opening split | `2P/2D` | — | `0` |
| `341.03` | `n2` | `prefill -> decode` | `2P/2D -> 1P/3D` | **`0.0002`** (`0.2 ms`) | `0` |
| `400.89` | `n4` | `decode -> prefill` | `1P/3D -> 2P/2D` | **`0.0000`** (`< 0.1 ms`) | `0` |
| `581.34` | `n1` | `prefill -> decode` | `2P/2D -> 1P/3D` | **`0.0002`** (`0.2 ms`) | `0` |

### 2. Steady day-shift (`104` sessions, `1,200 s`, `1,012` turns: `226` main + `786` subagents)

At moderate day-shift load (`0.84 req/s` mean offered rate, `67.64%` corpus block reuse across `127,731 / 188,827` blocks), disaggregated `2P/2D` pools have ample headroom (`0` role switches triggered on Narwhal or Dynamo SLA Planner), isolating steady-state decode tail latency and energy efficiency:

| Configuration (`TP2 x 4`) | Offered | Within SLO (`%`) | Goodput (`tok/s/GPU`) | TCO / `1M` Goodput Tok | `Wh / 1k` Goodput Tok | Prefix Hit (`%`) | `p50` / `p99` TTFT (ms) | `p50` / `p99` TPOT (ms) | Main-Turn `p99` TPOT (ms) | `200` / `429` / `5xx` |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Narwhal Adaptive (`2P/2D`)** | `1,012` | `993` (`98.12%`) | `58.8` | `$21.46` | `1.774` | `55.0` | `191` / `1,511` | **`12.2` / `18.9`** | **`18.9`** | `993` / `19` / `0` |
| **Dynamo `4x TP2` Aggregated** | `1,012` | `998` (`98.62%`) | `59.2` | `$21.34` | **`1.917`** | `59.5` | `116` / `1,308` | `10.3` / **`38.5`** | **`77.0`** | `1,012` / `0` / `0` |
| **Dynamo + Live SLA Planner** | `1,012` | `1,012` (`100.00%`) | `59.3` | `$21.31` | `1.741` | `59.0` | `157` / `1,554` | `12.2` / `19.4` | `20.5` | `1,012` / `0` / `0` |
| **Dynamo `2/2` Static** | `1,012` | `1,012` (`100.00%`) | `59.3` | `$21.31` | `1.735` | `59.5` | `158` / `1,435` | `12.2` / `19.7` | `19.7` | `1,012` / `0` / `0` |

Even at `0.84 req/s`, `Dynamo 4x TP2` Aggregated exhibits **`38.5 ms` aggregate `p99` TPOT** and **`77.0 ms` `p99` TPOT on foreground `main_turns`** (`4.07x` higher than Narwhal's `18.9 ms`, dropping main-turn attainment to `94.69%`) while drawing `+8.1%` more energy (`1.917` vs. `1.774 Wh/1k`). On Narwhal, **`100.0%` (`993 / 993`)** of admitted `HTTP 200` requests met SLO.

### 3. Three-tier host-RAM KV cache tiering (`v0.67.0`, `--kv-offloading-size 128`)

Passing `--kv-offloading-size 128` configures `128 GiB` of CPU DRAM per `TP2` engine through vLLM `MultiConnector` (`NixlConnector` plus `OffloadingConnector`). Startup profiling fits `host_cached_ttft` curves (`3.56` to `3.79 us/tok`), and the attestation sidecar indexes `128`-token `CPU` blocks.

On the `1,973`-turn `32K` peak replay (`d328f64d8`), SLO attainment increases from `89.05%` to **`90.12%`** (`1,778 / 1,973`). Every admitted `HTTP 200` response meets both `TTFT <= 2.5 s` and `TPOT <= 35 ms` (`1,778 / 1,778`, `0` `5xx`). Three-tier routing serves `77` host-RAM hit turns (`1,258,752` host-cached tokens) alongside `398` HBM hit turns (`8,774,016` GPU-cached tokens). Offloaded prefix hits lower `kv_capacity` `HTTP 429` refusals from `117` to `76` (`195` total `429`s across all admission gates). Per-GPU goodput rises to **`261.0 tok/s/GPU`** at **`$4.87 / 1M`** goodput tokens and **`0.643 Wh/1k`** (`604.1 W` mean GPU power). The role controller runs `3` in-place `TP2` flips (`2P/2D -> 1P/3D -> 2P/2D -> 1P/3D`) in `0.0` to `0.5 ms` post-drain.

---

## Part 2: `Qwen/Qwen4-35B-A3B-FP8` (`TP1 x 8`, full `262,144`-token context, `TTFT <= 4.0 s`, `TPOT <= 25 ms`)

Part 2 replays the full `256K`-context `cc-traces-weka-062126-256k` corpus (`p50` `~99K` input tokens, `p99` `~247K` input tokens) on `Qwen/Qwen4-35B-A3B-FP8` (`TP1 x 8`, `--max-model-len 262144`, `--max-num-seqs 128`, `--block-size 128`, `--gpu-memory-utilization 0.90`). Because an uncached `256K`-token prompt prices at `6.74 s` on the quadratic solo prefill curve before prefix-cache hits are observed, Narwhal's `slo.ttftS` admission ceiling is set to `8.0 s` so full `256K` turns are admitted, while scoring enforces strict `TTFT <= 4.0 s` and `TPOT <= 25 ms` (`>= 40 tok/s/user`, plus `TTFT <= 2.5 s` in the multi-SLA grid below).

### 1. Steady `256K` replay (`64` sessions, `1,200 s`, `4,581` turns) & 2-run repeatability spread

The `64`-session `256K` window offers `4,581` turns (`3,178` main + `1,403` subagents, `3.82 req/s`, `95.99%` corpus `64`-token block reuse across `7,487,496 / 7,800,641` blocks):

| Configuration (`TP1 x 8`, `256K`) | Role Flips | Within SLO (`%`) | Admitted `200` in SLO | Goodput (`tok/s/GPU`) | TCO / `1M` Goodput Tok | `Wh / 1k` Goodput Tok | Mean GPU Power (W) | Prefix Hit (`%`) | `p50` / `p95` / `p99` TTFT (ms) | `p50` / `p95` / `p99` TPOT (ms) | `200` / `429` / `5xx` |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Narwhal Adaptive + Host KV (`64 GiB`, `v0.67.0`)** | **`2`** (`4P->6P`) | **`99.93%`** (`4,578`) | **`99.96%`** | **`499.5`** | **`$2.54`** | **`0.264`** | `474.8` | `66.3` | `342` / `2,022` / `2,857` | **`5.56` / `6.91` / `7.59`** | `4,580` / **`1`** / `0` |
| **Narwhal Adaptive (Rep 1)** | **`5`** (`4P->7P`) | **`96.73%`** (`4,431`) | **`99.93%`** | `486.0` | `$2.61` | **`0.266`** | `465.8` | `67.8` | `313` / `1,986` / `2,901` | **`5.22` / `7.10` / `7.42`** | `4,434` / `147` / `0` |
| **Narwhal Adaptive (Rep 2)** | **`5`** (`4P->7P`) | **`92.71%`** (`4,247`) | **`99.98%`** | `466.7` | `$2.71` | **`0.276`** | `464.1` | `67.2` | `319` / `2,051` / `2,892` | **`5.14` / `7.09` / `7.54`** | `4,248` / `333` / `0` |
| **Dynamo `8x` Aggregated (Rep 1)** | `0` | `99.85%` (`4,574`) | `99.85%` | `500.6` | `$2.53` | `0.304` | `547.1` | `82.0` | `150` / `1,095` / `1,911` | `4.01` / `6.80` / **`10.83`** | `4,581` / `0` / `0` |
| **Dynamo `8x` Aggregated (Rep 2)** | `0` | `99.83%` (`4,573`) | `99.83%` | `500.6` | `$2.54` | `0.304` | `548.6` | `81.7` | `149` / `1,094` / `1,907` | `4.00` / `6.78` / **`11.00`** | `4,581` / `0` / `0` |
| **Dynamo `4/4` Static Disagg** | `0` | `100.00%` (`4,581`) | `100.00%` | `500.6` | `$2.53` | `0.229` | `412.8` | `83.5` | `148` / `418` / `1,030` | `4.65` / `5.42` / `5.78` | `4,581` / `0` / `0` |

### 2. Peak `256K` burst (`96` sessions, `600 s`, `4,818` turns: `3,243` main + `1,575` subagents)

At `8.03 req/s` (`94.44%` corpus block reuse across `6,600,370 / 6,989,129` blocks):

| Configuration (`TP1 x 8`, `256K`) | Role Flips | Within SLO (`%`) | Goodput (`tok/s/GPU`) | TCO / `1M` Goodput Tok | `Wh / 1k` Goodput Tok | Prefix Hit (`%`) | `p50` / `p95` / `p99` TTFT (ms) | `p50` / `p95` / `p99` TPOT (ms) | Main / Subagent `p99` TPOT (ms) | `200` / `429` / `5xx` |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Narwhal Adaptive** | **`2`** (`4P->6P`) | `83.52%` (`4,024`) | `826.7` | `$1.54` | `0.257` | `47.1` | `1,048` / `3,356` / `4,219` | **`6.39` / `7.32` / `8.39`** | **`8.07` / `9.43`** | `4,102` / `716` / `0` |
| **Dynamo `8x` Aggregated** | `0` | `99.40%` (`4,789`) | `1,006.6` | `$1.27` | `0.199` | `74.2` | `196` / `1,414` / `2,130` | `5.89` / `11.72` / **`18.50`** | **`20.68` / `18.21`** | `4,818` / `0` / `0` |
| **Dynamo `4/4` Static Disagg** | `0` | `100.00%` (`4,818`) | `1,006.9` | `$1.26` | `0.144` | `73.3` | `172` / `645` / `1,213` | `6.02` / `6.99` / `7.78` | `7.85` / `7.52` | `4,818` / `0` / `0` |

### 3. Architectural analysis: sticky prefix affinity on `35B` vs. elastic KV capacity on `235B`

Comparing Part 1 (`Qwen3-235B` `TP2 x 4`) and Part 2 (`Qwen4-35B` `TP1 x 8`) highlights a clear boundary condition for production deployments:

- **Why sticky `x-dynamo-session-id` favors static `35B` pools on `256K` single-regime coding traffic:** `Qwen4-35B-A3B-FP8` occupies only `~36 GiB` of weights per `183 GiB` B200 GPU, leaving `~125 GiB`/GPU of hybrid KV/Mamba cache. When `94.4%`–`96.0%` of `256K`-context tokens repeat prior session prefixes and the client supplies sticky `x-dynamo-session-id` headers, `Dynamo`'s KV router pins each coding session to one worker (`73.3%`–`83.5%` prefix-cache hit rate), reducing effective prefill compute by `4x`–`6x` so `4` static prefill GPUs stay unsaturated even at `8.03 req/s`. Because Narwhal load-balances dynamically without sticky session headers and expands its prefill pool in-place (`4P/4D -> 5P/3D -> 6P/2D -> 7P/1D`, `5` flips in both Rep 1 and Rep 2, every post-drain actuation `0.0–0.2 ms`), newly flipped prefill engines start with cold prefix caches (`67.2%`–`67.8%` steady hit rate, `47.1%` peak hit rate, producing the `4.02 pp` Rep 1–Rep 2 `kv_capacity` admission spread vs. `0.02 pp` on `Dynamo 8x` Aggregated). Even so, Narwhal isolates decode tail latency to **`7.4–7.5 ms` steady** and **`8.39 ms` peak `p99` TPOT** (`2.21x` tighter than `Dynamo 8x` Aggregated's `18.50 ms` peak and `2.56x` tighter on main turns at `8.07 ms` vs. `20.68 ms`), and uses **`10.2%`–`14.3%` less energy** (`0.266–0.276` vs. `0.304 Wh/1k`) on the `1,200 s` steady trace.
- **Why `235B` `TP2` reverses the result completely:** On `Qwen3-235B-A22B-FP8` (`111.3 GiB` weights/GPU, `~54 GiB`/GPU KV headroom), prefix-cache hit rates converge (`47.2%` on Narwhal vs. `53.1%`–`58.2%` on Dynamo) because `144` concurrent sessions evict cached blocks across `54 GiB` pools. Once uncached prefills and subagent fan-outs hit tight HBM budgets, static `2P/2D` and `Dynamo + Live SLA Planner` build `12.3–12.8 s` TTFT queues (`73.5%`–`75.2%` SLO) and `Dynamo 4x TP2` Aggregated spikes to `61.9 ms` `p99` TPOT (`88.5 ms` main turns, `74.3%` SLO), while Narwhal's `0.2 ms` in-place `TP2` flips hold **`89.05%` SLO** at **`$4.94 / 1M`**.

### 4. Host-RAM KV cache tiering on `256K` hybrid sessions (`v0.67.0`, `--kv-offloading-size 64`)

Setting `--kv-offloading-size 64` allocates `64 GiB` of host DRAM per `TP1` engine (`512 GiB` total) without sticky client session headers. On the `1,200 s` steady trace (`d328f64d8`), SLO attainment rises from `92.71%` and `96.73%` to **`99.93%`** (`4,578` of `4,581` turns). Three-tier routing serves `3,103` host-RAM hit turns (`318,450,816` host-cached tokens) and eliminates `kv_capacity` refusals (`0` `kv_capacity`, `1` `queue` `HTTP 429`).

Unit cost matches sticky `Dynamo 8x` Aggregated at **`$2.54 / 1M`** (`499.5 tok/s/GPU`) with `13.2%` lower energy (`0.264` vs. `0.304 Wh/1k`). Aggregate `p99` TPOT stays at `7.59 ms` (`7.59 ms` on main turns and `7.55 ms` on subagents). Under a stricter `TTFT <= 2.5 s` and `TPOT <= 12 ms` threshold, host-tiered `Narwhal` still reaches `97.56%` attainment (`4,469 / 4,581`).

Continuing directly into the `96`-session `256K` peak burst (`4,818` turns) without restarting engines opens from the prior `6P/2D` split. Starting at `6P/2D` leaves two decode GPUs (`11.5M` HBM KV tokens) for the `8.03 req/s` arrival jump before flipping to `5P/3D`. That warm `6P/2D` continuation attains `72.13%` (`697.1 tok/s/GPU`, `$1.83 / 1M`, `13.45 ms` `p99` TPOT, `0` `5xx`) vs. `83.52%` cold at `4P/4D`.

---

## Multi-SLA interactive coding cliff (`TPOT` sweep)

Re-scoring the recorded traces across interactive coding-tier `TPOT` thresholds (`12 ms` = `83.3 tok/s/user` through `70 ms` = `14.3 tok/s/user`):

| Trace & Configuration | Primary `TTFT` Ceiling | `TPOT <= 12 ms` Attainment / `tok/s/GPU` | `TPOT <= 15 ms` Attainment / `tok/s/GPU` | `TPOT <= 20 ms` Attainment / `tok/s/GPU` | `TPOT <= 25 ms` Attainment / `tok/s/GPU` | `TPOT <= 35 ms` Attainment / `tok/s/GPU` | `TPOT <= 45 ms` Attainment / `tok/s/GPU` |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **`Qwen3-235B` Peak (`v0.67.0` Host KV `128 GiB`)** | `2.5 s` | `11.71%` / `40.0` | `26.25%` / `89.1` | `45.62%` / `148.2` | **`61.43%` / `191.3`** | **`90.12%` / `261.0`** | **`90.12%` / `261.0`** |
| **`Qwen3-235B` Peak — Narwhal Adaptive** | `2.5 s` | `13.74%` / `47.3` | `26.66%` / `89.7` | `47.54%` / `153.4` | **`62.09%` / `192.4`** | **`89.05%` / `257.5`** | **`89.05%` / `257.5`** |
| `Qwen3-235B` Peak — Dynamo + SLA Planner | `2.5 s` | `6.54%` / `19.4` | `25.95%` / `89.7` | `41.61%` / `136.4` | `54.64%` / `173.1` | `75.16%` / `223.2` | `75.22%` / `223.3` |
| `Qwen3-235B` Peak — Dynamo `4x TP2` Agg | `2.5 s` | `27.42%` / `90.9` | `43.18%` / `142.4` | `55.45%` / `181.5` | `61.28%` / `192.5` | `74.30%` / `225.4` | `91.99%` / `271.2` |
| `Qwen3-235B` Peak — Dynamo `2/2` Static | `2.5 s` | `6.59%` / `20.4` | `25.60%` / `87.3` | `40.80%` / `130.3` | `54.18%` / `170.4` | `73.49%` / `218.8` | `73.95%` / `219.2` |
| **`Qwen4-35B` `256K` Steady (`v0.67.0` Host KV `64 GiB`)** | `4.0 s` | **`99.87%` / `499.5`** | **`99.93%` / `499.5`** | **`99.93%` / `499.5`** | **`99.93%` / `499.5`** | **`99.93%` / `499.5`** | **`99.93%` / `499.5`** |
| **`Qwen4-35B` `256K` Steady — Narwhal (Rep 1 / 2)** | `4.0 s` | `96.59%` / `92.67%` | `96.64%` / `92.69%` | `96.66%` / `92.71%` | `96.73%` / `92.71%` | `96.73%` / `92.71%` | `96.75%` / `92.71%` |
| `Qwen4-35B` `256K` Steady — Dynamo `8x` Agg (Rep 1 / 2) | `4.0 s` | `99.21%` / `99.15%` | `99.56%` / `99.61%` | `99.80%` / `99.74%` | `99.85%` / `99.83%` | `99.89%` / `99.91%` | `99.98%` / `99.93%` |
| `Qwen4-35B` `256K` Steady — Dynamo `4/4` Disagg | `4.0 s` | `99.89%` / `500.6` | `99.93%` / `500.6` | `99.93%` / `500.6` | `100.00%` / `500.6` | `100.00%` / `500.6` | `100.00%` / `500.6` |
| **`Qwen4-35B` `256K` Peak — Narwhal Adaptive** | `4.0 s` | `83.37%` / `826.5` | `83.50%` / `826.7` | `83.52%` / `826.7` | `83.52%` / `826.7` | `83.54%` / `826.7` | `83.56%` / `826.8` |
| `Qwen4-35B` `256K` Peak — Dynamo `8x` Agg | `4.0 s` | `95.37%` / `998.2` | `97.97%` / `1,004.5` | `99.05%` / `1,006.2` | `99.40%` / `1,006.6` | `99.71%` / `1,006.8` | `99.83%` / `1,006.9` |

---

## Reproduction commands

```bash
# 1. Replay Qwen3-235B-A22B-FP8 (TP2 x 4, 32K context) peak subagent fan-out against Narwhal
PYTHONPATH=src:. python3 tools/measurement/coding_trace_replay.py run \
  --base http://127.0.0.1:8000 \
  --api-key-env NARWHAL_ROUTER_TOKEN \
  --model Qwen/Qwen3-235B-A22B-FP8 \
  --traces cc-traces-weka-062126-256k/traces.jsonl \
  --duration-s 600 \
  --max-sessions 144 \
  --max-total-tokens 32768 \
  --max-idle-gap-s 60 \
  --ttft-s 2.5 \
  --tpot-s 0.035 \
  --out results/track7/q235_32k_peak_narwhal_adaptive_tp2/replay

# 2. Replay the identical trace against Dynamo v1.8.0 (attaching x-correlation-id & x-dynamo-session-id)
PYTHONPATH=src:. python3 tools/measurement/coding_trace_replay.py run \
  --base http://127.0.0.1:8600 \
  --model Qwen/Qwen3-235B-A22B-FP8 \
  --traces cc-traces-weka-062126-256k/traces.jsonl \
  --duration-s 600 \
  --max-sessions 144 \
  --max-total-tokens 32768 \
  --max-idle-gap-s 60 \
  --ttft-s 2.5 \
  --tpot-s 0.035 \
  --send-session-header \
  --out results/track7/q235_32k_peak_dynamo_planner_cuda_ipc_tp2/replay

# 3. Replay full 256K-context Qwen4-35B-A3B-FP8 (TP1 x 8) coding sessions (64 steady / 96 peak)
PYTHONPATH=src:. python3 tools/measurement/coding_trace_replay.py run \
  --base http://127.0.0.1:8000 \
  --api-key-env NARWHAL_ROUTER_TOKEN \
  --model Qwen/Qwen4-35B-A3B-FP8 \
  --traces cc-traces-weka-062126-256k/traces.jsonl \
  --duration-s 1200 \
  --max-sessions 64 \
  --max-total-tokens 262144 \
  --max-idle-gap-s 60 \
  --ttft-s 4.0 \
  --tpot-s 0.025 \
  --out results/track7/qwen4_256k_narwhal_adaptive_rep1/replay

# 4. Score recorded replay with 1 Hz DCGM hardware energy, multi-SLA grid, and Fleet Size Multiplier
PYTHONPATH=src:. python3 tools/measurement/coding_trace_replay.py score \
  --manifest results/track7/q235_32k_peak_dynamo_planner_cuda_ipc_tp2/replay/replay_manifest.json \
  --requests results/track7/q235_32k_peak_dynamo_planner_cuda_ipc_tp2/replay/requests.jsonl \
  --reference-requests results/track7/q235_32k_peak_narwhal_adaptive_tp2/replay/requests.jsonl \
  --gpu-samples results/track7/q235_32k_peak_dynamo_planner_cuda_ipc_tp2/gpu-samples.json \
  --gpu-exporters gpu-exporters-tp2.json \
  --gpus 8 \
  --gpu-hour-usd 4.50 \
  --kwh-usd 0.10 \
  --pue 1.25 \
  --ttft-grid 1.5,2.5,4.0 \
  --tpot-grid 0.012,0.015,0.020,0.025,0.035,0.045,0.070 \
  --out results/track7/q235_32k_peak_dynamo_planner_cuda_ipc_tp2/scored.json

# 5. Enable v0.67.0 MultiConnector host-RAM KV cache tiering in spec.engines.launch (128 GiB for 235B TP2, 64 GiB for 35B TP1)
# NARWHAL_ENGINE_ARGS='["--gpu-memory-utilization", "0.90", "--kv-offloading-size", "128"]'
```
