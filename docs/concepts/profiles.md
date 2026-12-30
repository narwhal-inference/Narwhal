---
description: Fit prefill and decode latency curves, validate measurement error, calibrate first-token timeouts, estimate TTFT budgets, and derive SLO targets.
type: concept
---

# Profiles and cost models

Each engine profile stores fitted latency models for prefill and decode. The router uses these models to predict request latency within the token and concurrency ranges measured during profiling. TTFT includes prefill time, and TPOT is decode time per output token. The scheduler uses profiles for placement and SLO admission, and the role controller uses them to score splits (see [Placement](placement.md) and [Role control](role-control.md)).

For measurement commands, see [Profiling engines](../measure/profiling.md) and [Running preflight and calibration](../measure/preflight.md). For JSON schemas, see [Profile and calibration files](../reference/files/profiles.md).

## Prefill curve

`narwhal-profile` measures cold prefill latency across several prompt lengths and fits a quadratic curve with non-negative coefficients to each length's median duration:

```text
prefill_time = ttft_a * tokens^2 + ttft_b * tokens + ttft_c
```

At runtime, the scheduler adds this predicted duration to resident prefill work and scales the sum by the engine's [prefill correction](placement.md#prefill-correction).

Some engines incur a fixed penalty when a prompt spans multiple KV blocks and ends mid-block. `narwhal-profile` adds this step as `ttft_split` (and stores block size in `ttft_block_tokens`) when all three conditions hold:

- The sweep covers at least six prompt lengths.
- At least two lengths end inside a block, and at least two align with block boundaries.
- Including `ttft_split` cuts mean fit error by more than half.

`narwhal-profile` rejects the prefill fit if mean relative error exceeds 20% or relative error at any single length exceeds 50%.

Warm prefills reuse a cached prefix and compute only the suffix. `narwhal-profile` stores a separate warm-prefill curve when all three conditions hold:

- The engine exports a prefix-cache hit counter.
- The warm sweep covers at least two prefix lengths, two suffix lengths, and five cases within engine context.
- Leave-one-out error across cases stays at or below 20%.

The warm curve is:

```text
cached_prefill_time = cached_ttft_a * (2 * prefix * suffix + suffix^2)
                    + cached_ttft_b * suffix
                    + cached_ttft_d * prefix
                    + cached_ttft_c
```

The scheduler adds `ttft_split` whenever the suffix ends mid-block. If a request falls outside the measured prefix or suffix range (or the profile has no warm fit), the scheduler uses the cold curve. See [Prefix residency](prefix-residency.md).

When an engine enables host-RAM KV tiering, `narwhal-profile` primes prefixes into host memory and verifies residency through `/v1/residency`. It fits `host_cached_ttft_*` with the same four-feature model and 20% cross-validation limit. On untiered engines, `narwhal-profile` skips extra probing and omits all `host_cached_*` fields. `narwhal-check` validates `host_cached_cv_mape`, domain span, and monotonicity between GPU-warm and cold predictions whenever those fields are present.

### Queue time

Single-prompt sweeps miss the batching overhead added when prompts queue on a busy engine. After the cold sweep, `narwhal-profile` runs concurrent bursts:

- It sends `--prefill-repeats` bursts of 16 concurrent cold prompts and times each burst until all 16 complete. Each prompt uses a distinct prefix so bursts do not hit the prefix cache.
- It tests the shortest sweep length and the longest sweep length within four times the shortest.
- To avoid KV preemption skew, it skips any length where 16 prompts exceed reported KV capacity. When an engine does not report KV capacity, `narwhal-profile` tests only the shortest length.

From each length's median burst duration, `narwhal-profile` fits the per-prompt queue overhead added after the first prompt:

```text
burst time = prefill_time(length) + 15 * (prefill_time(length) - ttft_c + queue time)
queue time = ttft_queue_c + ttft_queue_b * length
```

With two lengths, `narwhal-profile` fits a line with non-negative coefficients through both medians. With one length, it sets `ttft_queue_c` to `0` and puts the full queue time into `ttft_queue_b`. A queue time of `0` means a queued batch pays `ttft_c` once, while a queue time equal to `ttft_c` means queued prompts run at single-prompt speed.

If a burst fails, exceeds KV capacity, or hits the prefix cache, `narwhal-profile` omits `ttft_queue_b` and `ttft_queue_c`, and the scheduler estimates queues with a single shared constant. See [Placement](placement.md#queue-time).

## Decode plane

Output-token intervals grow with active requests and resident KV tokens. `narwhal-profile` measures intervals across decode batches and fits a linear plane:

```text
token_interval = tpot_slope * kv_tokens + tpot_request_slope * requests + tpot_intercept
```

Using this plane and `slo.tpot_s`, the scheduler finds the largest batch that stays within the TPOT target ([decode headroom](placement.md#decode-price)). The role controller caps an engine's request rate at the smaller of batch size divided by generation time or [request limit](#measured-domain) divided by slot time. Slot time spans [decode placement](kv-handoff.md#connectors), [KV transfer](admission.md#ttft-check), and token generation.

When `serving.prefill_on_decode` is enabled, `narwhal-profile` also measures decode intervals during concurrent prefill. It records `decode_prefill_slowdown` (extra decode seconds per second of concurrent prefill) and `decode_prefill_max_share` (the highest measured prefill time share).

## Measured domain

The router applies fitted curves only inside their measured bounds. Each profile records `prefill_min_tokens`, `prefill_max_tokens`, `decode_min_requests`, `decode_max_requests`, `decode_min_kv_tokens`, `decode_max_kv_tokens`, `decode_min_output_tokens`, and `decode_max_output_tokens`. `decode_max_requests` records concurrency at the highest-KV measured point, which can sit below the sweep's peak concurrency. The scheduler caps decode batches at `min(kv_capacity_tokens, decode_max_kv_tokens)` and `decode_max_requests`.

For example, when `decode_max_requests` is `8`, a ninth concurrent stream falls outside the measured domain. The scheduler sees zero headroom for nine streams, so no decode estimate meets budget. The role controller assigns an infinite TPOT ratio to splits requiring nine streams per decode engine (see [Role control](role-control.md#split-score)). Re-profile with a wider sweep to serve higher concurrency (see [Profiling engines](../measure/profiling.md)).

When multiple engines share a GPU, each engine keeps one profile per group role mix and engine role, and the router selects the profile matching the group's live split.

## Validation

Profiles store two decode-fit error fractions (for example, `0.05` for 5%): in-sample mean absolute percentage error (`decode_fit_mape`) and leave-one-out cross-validation error (`decode_cv_mape`). `narwhal-profile` and `narwhal-check` reject a profile when any of these conditions holds:

- `decode_fit_mape` exceeds `profiles.max_decode_fit_mape`.
- `decode_cv_mape` exceeds `profiles.max_decode_cv_mape`.
- The decode sweep tests only one request count or only one KV token count.

See [Router fleet file](../reference/configuration/router-fleet-file.md) for both limit fields.

When a decode sweep exceeds an error limit, `narwhal-profile` retries decode up to twice if both errors remain within double their limits. Retries reuse prefill and warm-prefill samples while the engine stays on the same process generation, and re-run the full sweep if the engine restarted. See [Profile every engine](../measure/profiling.md#profile-every-engine).

## Generation

Each measured profile binds to a specific engine launch through `generation_digest`. When the fleet file sets `engine_contract`, `generation_digest` matches the attestation's `launch_digest` (or `attestation_digest` when no launch record exists, as covered in [Engine attestation](attestation.md)). Without `engine_contract`, `generation_digest` hashes the engine version and process start time.

On startup and readmission, the router verifies every profile digest against its live engine. A missing or mismatched profile blocks startup or readmission until you re-profile the engine. With `engine_contract`, every attestation pass also checks the digest and ejects any engine whose digest differs (see [Engine lifecycle and membership](engine-lifecycle.md)).

Local fleets using direct engines can run with nominal profiles generated from a few short requests without a sweep or generation digest. Fleets enforcing `engine_contract` reject nominal profiles.

## First-token calibration

On each decode leg, the router waits at least `engine.first_token_timeout_s` for the first token (see [First token limit](kv-handoff.md#first-token-limit)). `narwhal-check --calibrate-first-token` sends `--samples` completions across every directed producer-consumer pair at each calibration length. A complete calibration collects at least 10 samples per pair-length group and computes a candidate deadline for each group:

```text
candidate_deadline_s = max(maximum, 1.2 * p99) + 0.5
```

The fleet candidate is the maximum across all groups, and the `fleet-limits` stage sets `engine.first_token_timeout_s` to that candidate plus `spec.firstTokenMarginS`.

When `engine.first_token_calibration_path` is set, the router validates the calibration file at startup and aborts if:

- Any directed pair or calibration input length is missing.
- The calibrated model, engine contract, or engine addresses differ from the fleet.
- Any engine runs a different generation than calibrated.
- `engine.first_token_timeout_s` is not greater than the candidate deadline.

When `engine.first_token_calibration_path` is unset, the router starts and logs an uncalibrated-deadline warning.

Engines calibrated on their running process are labeled `measured`, and engines restarted under the same launch record are labeled `reused`. Reusing calibration across a restart requires `engine_contract`, because uncontracted digests include process start time and block startup after any restart.

## First-token budget estimate

Before running deployment stages on SSH, `narwhal deploy plan` and `narwhal deploy run` estimate the first-token latency budget from the model's `config.json` (`narwhal deploy plan --model` runs the same estimate on Kubernetes). If `config.json` is missing or omits a required model dimension, the command prints a note and skips the estimate. Using the longest prompt length in `spec.calibration.inputTokens`, the command evaluates:

```text
first_token  = fixed_delay + (tokens * kv_bytes_per_token + window_bytes + kv_fixed_bytes) / byte_rate
window_bytes = sum over window layers of min(tokens, window) * the layer's KV bytes per token
deadline     = 1.2 * first_token + 0.5 + spec.firstTokenMarginS
budget       = deadline + prefill + router overhead
```

### KV payload and layer layouts

The estimator breaks a prompt's KV state into three components:

| Component | How the estimator counts bytes |
| --- | --- |
| `kv_bytes_per_token` | Full-attention layers store KV for every token. A compressed layer with ratio `R` stores one entry per `R` tokens. |
| `window_bytes` | Each window layer retains up to the prompt length, capped at `sliding_window` (for sliding-window and compressed layers) or `attention_chunk_size` (for chunked-attention layers). When configured, sliding-window layers use `swa_num_key_value_heads` KV heads of dimension `swa_head_dim`. |
| `kv_fixed_bytes` | Prompt-independent state for each linear-attention or Mamba layer. |

When `index_head_dim` is set, full-retention layers add `index_head_dim` bytes of FP8 index keys per token plus a 4-byte scale per 128 dimensions. Compressed layers with ratio `4` add `index_head_dim` values at the checkpoint's `torch_dtype` width per four tokens.

The estimator counts 1 byte per KV element when `NARWHAL_KV_CACHE_DTYPE` in `spec.engines.launch` is `fp8` or `fp8_e4m3`. When `NARWHAL_KV_CACHE_DTYPE` is `auto`, it counts 2 bytes per element (`bfloat16` or `float16`), even if `torch_dtype` is 8-bit. Index keys and `kv_fixed_bytes` keep their byte width regardless of `NARWHAL_KV_CACHE_DTYPE`. Under `auto`, an engine can still run an 8-bit KV cache when `quantization_config` in `config.json` or `quantization` in `hf_quant_config.json` sets either condition:

- `kv_cache_quant_algo` is `FP8`.
- `kv_cache_scheme` is `static`, or `num_bits` is `8`.

For those checkpoints, both commands warn that the budget estimate may be high.

The estimator reads the layer layout from `config.json`:

| Layout | Fields |
| --- | --- |
| Per-layer list | `layer_types`, `layers_block_type`, or `hybrid_override_pattern` |
| Linear-attention hybrid | `full_attention_interval` or `linear_attn_config` |
| Sliding-window hybrid | `sliding_window` with `sliding_window_pattern` |
| Compressed attention | `compress_ratios` with `sliding_window` |

The final `num_kv_shared_layers` layers reuse earlier layers' KV caches and allocate zero extra KV storage. Checkpoints whose architecture or `model_type` starts with `Longcat` or `longcat` have two attention layers, two dense MLPs (`ffn_hidden_size`), and `moe_topk` active experts (`expert_ffn_hidden_size`) per decoder layer. On LongCat models, `num_layers` counts decoder layers, `num_hidden_layers` (when set) counts attention layers, and the estimator counts active parameters from those widths.

If `config.json` omits all fields in the layout table, the estimator assumes full attention unless any of these unrecognized-layout markers is present:

- `sliding_window` is set, and `use_sliding_window` is not `false`.
- `attn_type_list` contains a value other than `1`.
- Any field name starts with `mamba`, `mb_per_layer`, `ssm_`, `linear_`, `lru`, `attn_layer_`, `attention_chunk`, `attention_window`, `block_types`, `hybrid_layer`, or `swa_`.

A matched layout also falls back as unrecognized when:

- A per-layer list's length differs from the layer count, or names a type outside `full_attention`, `attention`, `sliding_attention`, `chunked_attention`, `linear_attention`, `mamba`, `mlp`, and `moe`.
- `hybrid_override_pattern` contains characters other than `*`, `M`, `-`, or `E`.
- In `linear_attn_config`, `full_attn_layers` and `kda_layers` omit or duplicate any 1-based layer number up to the layer count.
- `compress_ratios` is shorter than the layer count or contains an entry that is not a non-negative integer.
- Required window size, chunk size, or state fields are missing.

For an unrecognized layout, the estimator models every layer as full attention using `max(num_key_value_heads, swa_num_key_value_heads)`, `max(head_dim, swa_head_dim)`, and `index_head_dim` (when set). It then checks for recurrence indicators:

- `config.json` sets `full_attention_interval`, or `attn_type_list` contains a value other than `1`.
- Any field name starts with `mamba`, `mb_per_layer`, `ssm_`, `linear_`, `lru`, or `conv`.
- A layer list or `block_types` contains `linear_attention`, `mamba`, `M`, `conv`, `recurrent`, or `hybrid`.

Without recurrence indicators, the command reports an upper bound. With recurrence indicators, it warns that omitting recurrent state can underestimate the total.

### Prefill and KV transfer rates

When estimating prefill without profiles, full-attention layers count every prompt token, and sliding-window or chunked-attention layers cap at the window or chunk size. Compressed layers add one entry per compression-ratio token group to the window term, while linear-attention and Mamba layers contribute no token-attention term.

The command picks the first available prefill estimate, prints it, and writes its name to `prefill_source`:

| `prefill_source` | How the command estimates prefill time |
| --- | --- |
| `profile` | On SSH hosts, uses the slowest engine's profiled prefill time when a passing `profile` stage matches the current definition, outputs, and checked inputs across all engines. |
| `gpu_model` | On SSH hosts, detects the GPU model via the release's host image and applies its per-GPU rate to the engine with the fewest GPUs. If the host doesn't have that image and `spec.slo.ttftS` is set, the command queries `nvidia-smi` instead and defaults unset cross-host transports to `ucx_tcp`. |
| `default` | Applies 100 TFLOPS per GPU on the engine with the fewest GPUs (used on Kubernetes, when GPU detection is unavailable, or for unlisted GPU models). |

Each listed GPU family uses 40% of its slowest variant's dense BF16 peak. B200 engines prefilled a 16,382-token prompt on a 27B hybrid model at 38% to 44% of B200 peak:

| GPU model name | Dense BF16 peak | Prefill rate for each GPU |
| --- | --- | --- |
| `B200` or `GB200` | 2,250 TFLOPS | 900 TFLOPS |
| `H100`, `H200`, or `GH200` | 756 TFLOPS | 302.4 TFLOPS |
| `A100` | 312 TFLOPS | 124.8 TFLOPS |

The command estimates KV transfer duration from these transport defaults:

| Transfer path | Fixed delay | Rate |
| --- | :---: | --- |
| `ucx_rdma` | 0.05 s | 10 GB/s |
| `ucx_tcp` | 0.3 s | 1.6 GB/s |
| `ucx_tcp`, every engine on one SSH host | 0.05 s | 3 GB/s |
| `ucx_tcp`, every engine on one SSH host with NVLink between their GPUs | 0.04 s | 12 GB/s |

On SSH hosts, the command checks NVLink connectivity across engine hosts like `discover` and records `nvlink`. If `nvidia-smi` does not return an NVLink topology matrix, the command uses the non-NVLink rate. The NVLink defaults come from single-host B200 calibrations on vLLM and SGLang. Those calibrations drop each pair's first transfer (up to 0.17 s), round the highest delay up, and round the lowest rate down.

For single-host `ucx_tcp` fleets, the command replaces those defaults with a delay-and-rate fit over the slowest pair deadlines from [first-token calibration](#first-token-calibration) when all three conditions hold:

- The `calibrate` stage passed with unchanged definition, output files, and inputs.
- Calibration is complete, and its engines and model match the fleet file.
- Calibration covers at least two prompt lengths up to at least the longest entry in `spec.calibration.inputTokens`.

Under calibrated transfer rates, the longest fitting prompt reported never exceeds the longest calibrated length. For changes detected only at runtime (such as a new GPU layout from `discover`), the command reuses the existing calibration until `calibrate` reruns.

### Budget comparison

The command compares the estimated budget against `spec.slo.ttftS`:

| Verdict | Condition and behavior |
| --- | --- |
| `fits` | Budget is at or below `spec.slo.ttftS`. |
| `close` | Budget exceeds `spec.slo.ttftS` by 25% or less. The command prints a warning and continues. |
| `exceeds` | Budget exceeds `spec.slo.ttftS` by more than 25%. The command fails and reports the longest calibration length that fits. |
| `derived` | `spec.slo.ttftS` is unset. The command skips comparison and reports the target `fleet-limits` will derive (about 1.25 times the estimate). |

The longest prompt that fits reserves 2 tokens of context for output within [`CONTEXT_LENGTH`](../reference/configuration/engine-launch.md#launch-inputs) (or the model's context capped at 16,384 tokens when unset). Across tested fleets, measured budgets landed between 0.8 and 1.0 times the estimate. On large models where prefill dominates, the 100 TFLOPS `default` rate pushed estimates more than 25% above measured budgets.

## Derived SLO targets

Set both `spec.slo.ttftS` and `spec.slo.tpotS`, or leave both unset. When unset, `fleet-limits` derives targets from the slowest engine measurements and writes them with their basis to `slo-targets.json`:

```text
slo.ttft_s = 1.25 * (engine.first_token_timeout_s + prefill_time(longest calibration length) + slo.router_overhead_s)
slo.tpot_s = 1.25 * token_interval
```

`prefill_time` uses the highest prediction across all engine profiles, and `token_interval` uses the highest interval predicted at either the smallest or largest measured decode batch. The `1.25` factor absorbs the 20% prefill-fit error margin. See [SLO and role control](../reference/configuration/role-control.md) for SLO fields.
