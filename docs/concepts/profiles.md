---
description: Fit prefill and decode latency curves, validate measurement error, calibrate first-token timeouts, estimate TTFT budgets, and derive SLO targets.
type: concept
---

# Profiles and cost models

An engine profile stores fitted latency models for prefill and decode. The router relies on these models to estimate request latency before placement, valid only within the ranges measured during profiling. See [Profiling engines](../measure/profiling.md) and [Running preflight and calibration](../measure/preflight.md) for commands, and [Profile and calibration files](../reference/files/profiles.md) for file fields.

Profile estimates drive both routing and role control. The scheduler uses them to pick engines and evaluate admission against the SLO, while the role controller uses them to estimate each candidate split's capacity. TTFT includes prefill time, and TPOT is decode time per output token (see [Placement](placement.md) and [Role control](role-control.md)).

## Prefill curve

The prefill curve predicts how many seconds an engine takes to prefill a given prompt length. The scheduler adds that duration to resident work and scales the sum by the engine's [prefill correction](placement.md#prefill-correction).

`narwhal-profile` measures cold prefill latency across several prompt lengths and fits a quadratic to each length's median. Every coefficient is zero or greater:

```text
prefill_time = ttft_a * tokens^2 + ttft_b * tokens + ttft_c
```

Some engines incur a fixed penalty when a prompt spans more than one block and ends mid-block. The fit adds this step as `ttft_split` (recording block size in `ttft_block_tokens`) when all three conditions hold:

- The sweep covers at least six prompt lengths.
- At least two lengths end inside a block and at least two align with block boundaries.
- Adding the step cuts mean fit error by more than half.

Fitting fails if mean relative error exceeds 20% or error at any single length exceeds 50%.

Warm prefills reuse a cached prefix and compute only the suffix. A profile stores a separate warm-prefill fit when:

- The engine exports a prefix-cache hit counter.
- The warm sweep covers at least two prefix lengths, two suffix lengths, and five cases within engine context.
- Leave-one-out error across cases stays at or below 20%.

The warm fit is:

```text
cached_prefill_time = cached_ttft_a * (2 * prefix * suffix + suffix^2)
                    + cached_ttft_b * suffix
                    + cached_ttft_d * prefix
                    + cached_ttft_c
```

Predictions add `ttft_split` whenever the suffix ends mid-block. If a request falls outside the measured prefix or suffix range (or no warm fit exists), the scheduler falls back to the cold curve. See [Prefix residency](prefix-residency.md).

### Queue time

Single-prompt sweeps miss the overhead added when prompts queue on a busy engine. After the cold sweep, `narwhal-profile` runs concurrent bursts:

- Sends `--prefill-repeats` bursts of 16 cold prompts concurrently and times each burst until all 16 complete.
- Tests the shortest sweep length plus the longest length within 4× of the shortest.
- Skips any length where 16 prompts exceed reported KV capacity so preemption doesn't skew results (if KV capacity isn't reported, tests only the shortest length).
- Gives each prompt in a burst a distinct text prefix to prevent prefix-cache hits.

From each length's median burst duration, `narwhal-profile` fits the extra queue overhead each prompt after the first adds beyond its non-constant prefill time:

```text
burst time = prefill_time(length) + 15 * (prefill_time(length) - ttft_c + queue time)
queue time = ttft_queue_c + ttft_queue_b * length
```

With two lengths, the fit draws a line through both medians with non-negative coefficients. With one length, `ttft_queue_c` is zero and `ttft_queue_b` carries the full queue time. A queue time equal to `ttft_c` means the engine prefills a queue at single-prompt speed, while zero means a queue pays the constant once.

Both fields are omitted if a burst fails, exceeds KV capacity, or hits the prefix cache. When omitted, the scheduler estimates queues with one shared constant. See [Placement](placement.md#queue-time).

## Decode plane

The decode plane predicts the interval between output tokens for a given batch size and KV token count. The scheduler uses it to calculate the largest batch that satisfies `slo.tpot_s`.

Output-token intervals grow with decode batch work. `narwhal-profile` measures intervals across multiple batches and fits a plane over KV tokens and request count:

```text
token_interval = tpot_slope * kv_tokens + tpot_request_slope * requests + tpot_intercept
```

Using that plane and `slo.tpot_s`, the scheduler finds the largest batch staying within the TPOT target ([decode headroom](placement.md#decode-price)). An engine's request rate is the smaller of batch size divided by generation time, or its [request limit](#measured-domain) divided by slot time (spanning [decode placement](kv-handoff.md#connectors) through [KV transfer](admission.md#ttft-check) and generation).

With `serving.prefill_on_decode` enabled, the sweep also measures decode during concurrent prefill. The profile stores `decode_prefill_slowdown` (extra decode time per second of concurrent prefill) and `decode_prefill_max_share` (the highest prefill time share measured).

## Measured domain

Fits apply only inside measured bounds, so each profile records `prefill_min_tokens`, `prefill_max_tokens`, `decode_min_requests`, `decode_max_requests`, `decode_min_kv_tokens`, `decode_max_kv_tokens`, `decode_min_output_tokens`, and `decode_max_output_tokens`. `decode_max_requests` reflects concurrency at the highest-KV measured point, which may sit below the sweep's peak concurrency. Decode batches cap at `min(kv_capacity_tokens, decode_max_kv_tokens)` and `decode_max_requests`.

For example, when `decode_max_requests` is 8, a ninth concurrent request falls outside the measured domain. The profile offers zero headroom for that batch, no decode estimate meets budget, and role control assigns splits requiring nine streams an infinite TPOT ratio (see [Role control](role-control.md#split-score)). Re-profile with a wider sweep to serve that concurrency (see [Profiling engines](../measure/profiling.md)).

Engines sharing a GPU keep one profile per group role mix and engine role, selected dynamically by the group's live split.

## Validation

Profiles record two decode-fit errors as fractions (for example, `0.05` means 5%): `decode_fit_mape` (in-sample mean absolute percentage error) and `decode_cv_mape` (leave-one-out cross-validation error). `narwhal-profile` and `narwhal-check` reject a profile when:

- `decode_fit_mape` exceeds `profiles.max_decode_fit_mape`.
- `decode_cv_mape` exceeds `profiles.max_decode_cv_mape`.
- The decode sweep contains only one request count or only one KV token count.

`narwhal-profile` enforces these limits per measurement and retries decode up to twice if both errors stay within double their limits. Retries reuse prefill and warm-prefill samples as long as the engine stays on the same process generation, and re-measure everything otherwise. See [Profile every engine](../measure/profiling.md#profile-every-engine).

See [Router fleet file](../reference/configuration/router-fleet-file.md) for both limit fields.

## Generation

Each measured profile ties to a single engine launch via `generation_digest`:

- **With `engine_contract`**: Equals the attestation's `launch_digest`, or `attestation_digest` if no launch record exists (see [Engine attestation](attestation.md)).
- **Without `engine_contract`**: Covers engine version and process start time.

On startup and readmission, the router verifies every profile digest against its live engine. Missing or mismatched profiles block startup or readmission until you re-profile. With `engine_contract`, every attestation also checks the digest and ejects mismatches (see [Engine lifecycle and membership](engine-lifecycle.md)).

Nominal profiles come from a few short requests with no sweep or generation digest. Local fleets using direct engines run with nominal profiles, while fleets enforcing `engine_contract` reject them.

## First-token calibration

On each decode leg, the router waits at least `engine.first_token_timeout_s` for the first token (see [First token limit](kv-handoff.md#first-token-limit)). `narwhal-check --calibrate-first-token` measures baseline latency by sending `--samples` completions across every directed producer-consumer pair at each calibration length. A complete calibration collects at least 10 samples per group. Each pair-length group produces a candidate deadline:

```text
candidate_deadline_s = max(maximum, 1.2 * p99) + 0.5
```

The fleet candidate is the maximum across all groups. The `fleet-limits` stage sets `engine.first_token_timeout_s` to that candidate plus `spec.firstTokenMarginS`.

When `engine.first_token_calibration_path` is set, startup validates the calibration file and aborts if:

- Any directed pair or input length is missing.
- Model, engine contract, or any engine address differs from the fleet.
- Any engine runs a different generation than calibrated.
- `engine.first_token_timeout_s` isn't greater than the candidate deadline.

Without a calibration path, the router starts with a warning that the deadline is uncalibrated.

Engines calibrated on their current process are labeled `measured`. Engines restarted under the same launch record are labeled `reused`, which requires `engine_contract` (without it, generation hashes process start time, blocking startup after any restart).

## First-token budget estimate

On SSH, `narwhal deploy plan` and `narwhal deploy run` estimate the first-token budget from the model's `config.json` before running any stage (`narwhal deploy plan --model` does the same on Kubernetes). If `config.json` is missing or omits a model dimension, the command prints a note and skips the estimate. Calculations use the longest entry in `spec.calibration.inputTokens`:

```text
first_token  = fixed_delay + (tokens * kv_bytes_per_token + window_bytes + kv_fixed_bytes) / byte_rate
window_bytes = sum over window layers of min(tokens, window) * the layer's KV bytes per token
deadline     = 1.2 * first_token + 0.5 + spec.firstTokenMarginS
budget       = deadline + prefill + router overhead
```

The estimate splits the KV of a prompt into three parts:

- **`kv_bytes_per_token`**: Full-attention layers store KV for every token. A compressed layer with compression ratio R stores one entry per R tokens. If the model sets `index_head_dim`, the estimator also counts the index keys. In a layer that retains every token, each token adds `index_head_dim` bytes of FP8 keys plus a 4-byte scale per 128 dimensions. In a compressed layer with ratio 4, each group of four tokens adds `index_head_dim` values at the element width of the checkpoint's `torch_dtype`.
- **`window_bytes`**: For each window layer, the estimator counts the tokens the layer retains, up to the prompt length. The limit is `sliding_window` for sliding-window and compressed layers and `attention_chunk_size` for chunked-attention layers. When configured, a sliding-window layer uses `swa_num_key_value_heads` KV heads, each with dimension `swa_head_dim`.
- **`kv_fixed_bytes`**: The state of each linear-attention or Mamba layer, which does not grow with the prompt.

`narwhal deploy plan` and `narwhal deploy run` assume 1 byte per KV element when `NARWHAL_KV_CACHE_DTYPE` in `spec.engines.launch` is `fp8` or `fp8_e4m3`. When `NARWHAL_KV_CACHE_DTYPE` is `auto`, they assume 2 bytes per element (matching `bfloat16` and `float16`), even if the model's `torch_dtype` is 8-bit. Index keys and `kv_fixed_bytes` use the same byte width regardless of `NARWHAL_KV_CACHE_DTYPE`. Under `auto`, an engine can still run with an 8-bit KV cache if `quantization_config` in `config.json` or `quantization` in `hf_quant_config.json` sets either of these:

- `kv_cache_quant_algo` is `FP8`.
- `kv_cache_scheme` is `static`, or `num_bits` is `8`.

For these checkpoints, both commands warn that the estimate may be high.

The estimate reads the layer layout from these `config.json` fields:

| Layout | Fields |
| --- | --- |
| Per-layer list | `layer_types`, `layers_block_type` or `hybrid_override_pattern` |
| Linear-attention hybrid | `full_attention_interval` or `linear_attn_config` |
| Sliding-window hybrid | `sliding_window` with `sliding_window_pattern` |
| Compressed attention | `compress_ratios` with `sliding_window` |

The final `num_kv_shared_layers` layers reuse KV from earlier layers and allocate zero extra KV storage.

The estimator treats a model as LongCat if its architecture or `model_type` starts with `Longcat` or `longcat`. Each decoder layer contains two attention layers, two dense MLPs of width `ffn_hidden_size` and `moe_topk` experts of width `expert_ffn_hidden_size`. The estimator uses these sizes to count active parameters. `num_layers` counts decoder layers. If present, `num_hidden_layers` counts attention layers.

If `config.json` omits the layout fields from the layout table, the estimator assumes full attention. Any of the following settings makes the layout unrecognized instead.

- It sets `sliding_window`, and `use_sliding_window` is not `false`.
- `attn_type_list` holds a value other than 1.
- It has a field whose name starts with `mamba`, `mb_per_layer`, `ssm_`, `linear_`, `lru`, `attn_layer_`, `attention_chunk`, `attention_window`, `block_types`, `hybrid_layer` or `swa_`.

The estimator also uses the fallback below when any of the following conditions applies.

- The per-layer list has a different number of entries from the layer count.
- The list names a layer type other than `full_attention`, `attention`, `sliding_attention`, `chunked_attention`, `linear_attention`, `mamba`, `mlp` or `moe`.
- `hybrid_override_pattern` contains a character other than `*`, `M`, `-` or `E`.
- In `linear_attn_config`, the combined `full_attn_layers` and `kda_layers` lists omit a layer number or list one more than once. Layer numbers start at 1 and end at the layer count.
- The `compress_ratios` list is shorter than the layer count or has an entry that is not a non-negative integer.
- The window size, chunk size or state fields of the layout are missing.

For an unrecognized layout, the estimator treats every layer as full attention. It uses the larger of the two KV head counts (`num_key_value_heads`, `swa_num_key_value_heads`) and the larger of the two head dimensions (`head_dim`, `swa_head_dim`). If `index_head_dim` is set, it includes index keys in every layer. Without signs of recurrence, the command reports an upper bound. With signs of recurrence, it warns that omitting recurrent state can underestimate the total.

The estimator checks for the following signs of recurrence.

- A field name starts with `mamba`, `mb_per_layer`, `ssm_`, `linear_`, `lru` or `conv`.
- The configuration contains `full_attention_interval`.
- `attn_type_list` contains a value other than 1.
- A layer list or `block_types` contains `linear_attention`, `mamba`, `M`, `conv`, `recurrent` or `hybrid`.

The prefill estimate depends on the layer type. Full attention counts every prompt token. Sliding-window and chunked attention count at most the window or chunk size. Compressed attention counts the window contribution plus one entry per compression-ratio group of tokens. Linear-attention and Mamba layers contribute no token-attention term.

The command estimates prefill time from the first applicable source, prints it in the output message, and writes it to `prefill_source`:

- **`profile`**: On SSH hosts, the command uses profiles from a passing `profile` stage if its definition, outputs, and checked inputs match the current run. Every engine needs a profile, and the command uses the slowest engine's prefill time.
- **`gpu_model`**: On SSH hosts, the command detects the GPU model using the release's host image. It applies that model's rate to each GPU on the engine with the fewest GPUs. If a host doesn't have that image yet and `spec.slo.ttftS` is set, the command queries GPUs with `nvidia-smi` instead. When using `nvidia-smi`, it defaults any unset transport between hosts to `ucx_tcp`.
- **`default`**: The command applies 100 TFLOPS to each GPU on the engine with the fewest GPUs. It uses this rate on Kubernetes, when it cannot read a GPU model, or for unlisted GPU models.

Each GPU model uses 40% of its slowest variant's dense BF16 peak. B200 engines prefilled a 16,382-token prompt of a 27B hybrid model at 38% to 44% of the B200 peak.

| GPU model name | Dense BF16 peak | Prefill rate for each GPU |
| --- | --- | --- |
| `B200` or `GB200` | 2,250 TFLOPS | 900 TFLOPS |
| `H100`, `H200` or `GH200` | 756 TFLOPS | 302.4 TFLOPS |
| `A100` | 312 TFLOPS | 124.8 TFLOPS |

The command estimates KV transfer time using these transport defaults:

| Transfer path | Fixed delay | Rate |
| --- | :---: | --- |
| `ucx_rdma` | 0.05 s | 10 GB/s |
| `ucx_tcp` | 0.3 s | 1.6 GB/s |
| `ucx_tcp`, every engine on one SSH host | 0.05 s | 3 GB/s |
| `ucx_tcp`, every engine on one SSH host with NVLink between their GPUs | 0.04 s | 12 GB/s |

On SSH hosts, the command checks NVLink connectivity across engine hosts, just like `discover`, and records the result in `nvlink`. If `nvidia-smi` doesn't return an NVLink topology matrix, the command estimates transfer time without NVLink. The NVLink numbers come from first-token calibrations on single-host B200 fleets running vLLM and SGLang. Those calibrations drop each pair's first transfer (up to 0.17 s) and take the highest fitted delay (rounded up) and lowest rate (rounded down).

For single-host `ucx_tcp` fleets, the command estimates transfer time from the run's [first-token calibration](#first-token-calibration) instead whenever all of the following hold:

- The `calibrate` stage passed, and its definition, output files, and inputs haven't changed.
- The calibration is complete, and its engines and model match the fleet file.
- The calibration covers at least two prompt lengths, up to at least the maximum length in `spec.calibration.inputTokens`.

At each calibrated length, the command takes the slowest deadline across engine pairs and fits one delay and rate covering every point. The longest fitting prompt it reports never exceeds the longest calibrated length. For changes only detected at runtime (such as a new GPU layout from `discover`), the command uses the old calibration until `calibrate` reruns.

The command compares the budget with `spec.slo.ttftS`:

- **`fits`**: The budget is at or below the target.
- **`close`**: The budget is above the target by 25% or less. The command prints a warning and continues.
- **`exceeds`**: The budget is above the target by more than 25%. The command fails and reports the longest calibration length that fits.

The longest prompt that fits reserves 2 tokens of context for output. The engine context comes from [`CONTEXT_LENGTH`](../reference/configuration/engine-launch.md#launch-inputs), or defaults to the model's context capped at 16,384 tokens.

When `spec.slo.ttftS` is unset, the verdict is `derived`: the command skips comparison and reports the target `fleet-limits` will derive (about 1.25× the estimate).

Measured budgets fell between 0.8× and 1.0× of the estimate. For large models where prefill dominates, the default prefill rate pushed estimates more than 25% above measured budgets.

## Derived SLO targets

Set both `spec.slo.ttftS` and `spec.slo.tpotS`, or leave both unset. When unset, `fleet-limits` derives targets from the slowest engines' measurements:

```text
slo.ttft_s = 1.25 * (engine.first_token_timeout_s + prefill_time(longest calibration length) + slo.router_overhead_s)
slo.tpot_s = 1.25 * token_interval
```

`prefill_time` uses the highest prediction across all engine profiles. `token_interval` uses the highest interval predicted at either the smallest or largest measured decode batch. The 1.25 factor absorbs the 20% prefill-fit error margin. `fleet-limits` writes the targets and their basis to `slo-targets.json`. See [SLO and role control](../reference/configuration/role-control.md) for SLO fields.
