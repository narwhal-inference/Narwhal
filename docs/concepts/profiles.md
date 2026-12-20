---
description: Fitted prefill and decode curves of an engine, their validation, first-token calibration, the budget estimate and derived SLO targets.
type: concept
---

# Profiles and cost models

An engine profile contains fitted latency models for prefill and decode. The router uses these models to estimate request latency before placement. Predictions are valid only within the ranges measured during profiling. For the steps, see [Profiling engines](../measure/profiling.md) and [Running preflight and calibration](../measure/preflight.md). For the file fields, see [Profile and calibration files](../reference/files/profiles.md).

Profile estimates guide request placement and role changes. The scheduler uses them to choose engines and evaluate admission against the SLO. The role controller uses them to estimate capacity for each proposed role split. TTFT includes prefill time; TPOT is decode time per output token. See [Placement](placement.md) and [Role control](role-control.md).

## Prefill curve

The prefill curve predicts how many seconds an engine needs to prefill a prompt of a given length. The scheduler adds that duration to the engine's active work and multiplies the sum by its [prefill correction](placement.md#prefill-correction) to calculate the prefill price.

`narwhal-profile` measures cold prefill time at several prompt lengths and fits a quadratic to the median time at each length. Every coefficient is zero or greater:

```text
prefill_time = ttft_a * tokens^2 + ttft_b * tokens + ttft_c
```

Some engines take a fixed extra time for a prompt that is longer than one block and ends inside a block. The fit adds this step as `ttft_split`, with the block size in `ttft_block_tokens`, when all of these are true:

- The sweep has at least six lengths.
- At least two lengths end inside a block and at least two do not.
- The step reduces the mean error of the fit to less than half.

The fit fails when its mean relative error is above 20% or the error at any one length is above 50%.

A warm prefill reuses a cached prefix and computes only the suffix. The profile includes a separate warm-prefill fit when the following conditions are met:

- The engine exports a prefix-cache hit counter.
- The warm sweep has at least two prefix lengths, two suffix lengths and five cases within the engine context.
- The error of the fit, with each case predicted from a fit of the others, is at most 20%.

The warm fit is:

```text
cached_prefill_time = cached_ttft_a * (2 * prefix * suffix + suffix^2)
                    + cached_ttft_b * suffix
                    + cached_ttft_d * prefix
                    + cached_ttft_c
```

The prediction adds `ttft_split` when the suffix ends inside a block. If the request falls outside the measured prefix or suffix range, or the profile has no warm fit, the scheduler uses the cold curve. See [Prefix residency](prefix-residency.md).

### Queue time

Single-prompt curves do not capture the overhead each prompt adds when prompts queue on a busy engine. After the cold sweep, `narwhal-profile` measures concurrent bursts:

- It sends `--prefill-repeats` bursts of 16 cold prompts concurrently and times each burst until all 16 finish.
- It tests the shortest sweep length, plus the longest sweep length within 4x of the shortest.
- It skips any length where 16 prompts exceed reported KV capacity, so preemption doesn't skew queue time. If the engine doesn't report KV capacity, it only tests the shortest length.
- It uses a different text prefix for each prompt in a burst to avoid prefix-cache hits.

From the median burst at each length, `narwhal-profile` fits the queue overhead each prompt after the first adds beyond its non-constant prefill time:

```text
burst time = prefill_time(length) + 15 * (prefill_time(length) - ttft_c + queue time)
queue time = ttft_queue_c + ttft_queue_b * length
```

With two lengths, the fit draws a line through both medians with non-negative coefficients. With one length, `ttft_queue_c` is zero and `ttft_queue_b` carries the full queue time. A queue time equal to `ttft_c` means the engine prefills a queue at single-prompt speed, while zero means a queue pays the constant once.

Both fields are omitted if a burst fails, exceeds KV capacity, or hits the prefix cache. When omitted, the scheduler prices queues with one shared constant. See [Placement](placement.md#queue-time).

## Decode plane

The decode plane predicts the interval between output tokens for a given batch size and KV token count. The scheduler uses it to calculate the largest batch that satisfies `slo.tpot_s`.

The time between output tokens grows with the work in the decode batch. `narwhal-profile` measures the token interval at several batches and fits a plane over two axes, the KV tokens in the batch and the requests in the batch:

```text
token_interval = tpot_slope * kv_tokens + tpot_request_slope * requests + tpot_intercept
```

Using this plane and `slo.tpot_s`, the scheduler finds the largest batch an engine can decode within the TPOT target ([decode headroom](placement.md#decode-price)). The engine's request rate is the smaller of batch size divided by generation time, or its [request limit](#measured-domain) divided by slot time. Slot time runs from [decode placement](kv-handoff.md#connectors) through [KV transfer](admission.md#ttft-check) and token generation.

With `serving.prefill_on_decode` set, the sweep also measures decode under concurrent prefill, and the profile carries `decode_prefill_slowdown`, the decode time that each second of prefill on the engine adds to its streams. `decode_prefill_max_share` is the largest share of time in prefill that the sweep measured.

## Measured domain

A fit is valid only where it was measured, so the profile records the bounds of each sweep: `prefill_min_tokens` and `prefill_max_tokens`, `decode_min_requests` and `decode_max_requests`, `decode_min_kv_tokens` and `decode_max_kv_tokens`, and `decode_min_output_tokens` and `decode_max_output_tokens`. `decode_max_requests` is the concurrency of the measured point with the most KV tokens, which can be below the largest concurrency in the sweep. The profile caps a decode batch at the smaller of `kv_capacity_tokens` and `decode_max_kv_tokens`, and at `decode_max_requests`.

For example, a ninth concurrent request falls outside the measured domain when `decode_max_requests` is 8. The profile reports no headroom for that batch, so no decode price on the engine meets the budget, and the role controller scores a split that would put nine streams on the engine with an infinite TPOT ratio. See [Role control](role-control.md#split-score). To serve that workload, profile the engines again with a sweep that covers it. See [Profiling engines](../measure/profiling.md).

An engine that shares a GPU with other engines has one profile for each role mix of the group and each role of the engine. The store selects the profile by the live split of the group.

## Validation

The profile carries two decode-fit errors as fractions: `decode_fit_mape` is the mean absolute percentage error over the samples, and `decode_cv_mape` is the mean absolute percentage error when each sample is predicted from a fit of the others. For example, `0.05` is 5%. `narwhal-profile` and `narwhal-check` reject a profile when any of these is true:

- `decode_fit_mape` is above `profiles.max_decode_fit_mape`.
- `decode_cv_mape` is above `profiles.max_decode_cv_mape`.
- The decode sweep covers a single request count or a single KV token count.

`narwhal-profile` applies the limits to each measurement and measures an engine's decode again, up to twice, when both errors are at most twice their limits. A repeat keeps the prefill and cached prefill samples while the engine runs the same process generation, and measures everything again otherwise. See [Profile every engine](../measure/profiling.md#profile-every-engine).

For the two limits, see [Router fleet file](../reference/configuration/router-fleet-file.md).

## Generation

A profile describes one launch of an engine. Each measured profile carries a `generation_digest` that binds it to that launch:

- **With `engine_contract`**: The digest is the launch digest of the engine's attestation, or its attestation digest when the attestation has no launch record. See [Engine attestation](attestation.md).
- **Without `engine_contract`**: The digest covers the engine's version and its process start time.

At startup and before readmitting an engine, the router checks that each profile's digest matches the running engine. If an engine has no profile or the digest doesn't match, the router refuses to start or readmit it. Re-profile the engine to fix the mismatch. With `engine_contract`, the router also checks the digest on every attestation and ejects any engine that fails the check. See [Engine lifecycle and membership](engine-lifecycle.md).

A nominal profile is built from a few short requests and has no sweep and no generation. A local fleet whose engines start directly uses nominal profiles. A fleet with `engine_contract` rejects them.

## First-token calibration

For each decode leg, the router waits at least `engine.first_token_timeout_s` for the first token (see [First token limit](kv-handoff.md#first-token-limit)). `narwhal-check --calibrate-first-token` measures baseline first-token latency on the running fleet by sending `--samples` completions across every directed producer-consumer engine pair at each calibration input length. A complete calibration has at least 10 samples in each group. Each group of one pair and one length produces a candidate deadline:

```text
candidate_deadline_s = max(maximum, 1.2 * p99) + 0.5
```

The candidate of the fleet is the largest candidate of any group. The `fleet-limits` stage sets `engine.first_token_timeout_s` to that candidate plus `spec.firstTokenMarginS`.

When the router starts with `engine.first_token_calibration_path` set, it checks the calibration file against the fleet. It refuses to start when any of these is true:

- The file does not cover every directed pair and input length.
- The model, the engine contract or an engine address differs from the fleet.
- An engine runs another generation than the one calibrated.
- `engine.first_token_timeout_s` is not above the candidate.

Without a calibration path, the router starts and logs a warning that the deadline is uncalibrated.

The router labels each engine `measured` when its process is the one that was calibrated, and `reused` when the engine restarted since then with the same launch. `reused` needs `engine_contract`: without it, the generation covers the process start time, so the router refuses to start after an engine restarts.

## First-token budget estimate

For the SSH target, `narwhal deploy plan` and `narwhal deploy run` estimate the first-token budget from the model's `config.json` before any stage runs. For the Kubernetes target, `narwhal deploy plan --model` does. Without a `config.json`, or with one that lacks a dimension of the model, the command prints a note and makes no estimate. The estimate is for the longest length in `spec.calibration.inputTokens`:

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

For these checkpoints, both commands note that the estimate may overestimate TTFT.

The estimate reads the layer layout from these `config.json` fields:

| Layout | Fields |
| --- | --- |
| Per-layer list | `layer_types`, `layers_block_type` or `hybrid_override_pattern` |
| Linear-attention hybrid | `full_attention_interval` or `linear_attn_config` |
| Sliding-window hybrid | `sliding_window` with `sliding_window_pattern` |
| Compressed attention | `compress_ratios` with `sliding_window` |

The final `num_kv_shared_layers` layers reuse KV from earlier layers and add no KV storage.

The estimator treats a model as LongCat if its architecture or `model_type` starts with `Longcat` or `longcat`. Each decoder layer contains two attention layers, two dense MLPs of width `ffn_hidden_size` and `moe_topk` experts of width `expert_ffn_hidden_size`. The estimator uses these sizes to count active parameters. `num_layers` counts decoder layers. If present, `num_hidden_layers` counts attention layers.

If `config.json` omits the layout fields listed above, the estimator assumes full attention. Any of the following settings makes the layout unrecognized instead.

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

When `spec.slo.ttftS` is unset, the verdict is `derived`: the command makes no comparison and reports the target that `fleet-limits` will derive, about 1.25 times the estimate.

Measured budgets fell between the estimate divided by 1.25 and the estimate. For a large model whose prefill dominates the budget, the default prefill rate put the estimate more than 25% above the measured budget.

## Derived SLO targets

Set both `spec.slo.ttftS` and `spec.slo.tpotS`, or neither. With neither, the `fleet-limits` stage derives the targets from the measurements of the slowest engines:

```text
slo.ttft_s = 1.25 * (engine.first_token_timeout_s + prefill_time(longest calibration length) + slo.router_overhead_s)
slo.tpot_s = 1.25 * token_interval
```

`prefill_time` is the largest value that any engine's profile predicts. `token_interval` is the largest interval that any engine's profile predicts at the smallest or the largest decode batch that its sweep measured. The factor 1.25 leaves room for the 20% error that a prefill fit may carry. The stage records the targets with their basis in `slo-targets.json`. For the SLO fields, see [SLO and role control](../reference/configuration/role-control.md).
