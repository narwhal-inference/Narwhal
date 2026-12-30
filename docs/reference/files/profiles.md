---
description: Schemas for profiles.json, its .samples.json sidecar, first-token-calibration.json, and profiling-limits.json.
type: reference
---

# Profile and calibration files

Narwhal stores engine performance measurements and sweep constraints in four JSON files:

| File | Contents | Written by | Read by |
| --- | --- | --- | --- |
| [`profiles.json`](#profilesjson) | Fitted cost model per engine | `narwhal-profile` (and local `profile` stage for nominal rows) | Router, `narwhal-check`, `narwhal-profile` |
| [`profiles.samples.json`](#profilessamplesjson) | Raw prefill and decode samples behind each row | `narwhal-profile` | `narwhal-profile` (`--refit-samples`, `--merge`, `--copy-from`), `narwhal-check` |
| [`first-token-calibration.json`](#first-token-calibrationjson) | First-token transfer latencies for every directed engine pair | `narwhal-check --calibrate-first-token`, `calibrate` stage | Router, `narwhal-check` |
| [`profiling-limits.json`](#profiling-limitsjson) | Per-engine sequence limit | `roles` stage on SSH hosts, `discover` stage on Kubernetes | `narwhal-profile --limits` |

The router does not read `profiles.samples.json`. Keep `profiles.samples.json` next to `profiles.json`. `narwhal-profile --refit-samples` refits prefill coefficients from those samples without a new sweep, and `--merge` and `--copy-from` reject any `profiles.json` row missing a matching `profile` entry in the sidecar.

For how the router scores placement and admission from these files, see [Profiles and cost models](../../concepts/profiles.md).

## `profiles.json`

| | |
| --- | --- |
| Schema | `narwhal.profiles`, version 1 |
| Path | `profiles.path` in the [router fleet file](../configuration/router-fleet-file.md), or `narwhal-profile --out` |

`narwhal-profile` rewrites the file as it adds each profile (see [Profiling engines](../../measure/profiling.md)). On a local fleet whose engines start directly, the `profile` stage writes nominal rows.

| Field | Type | Meaning |
| --- | --- | --- |
| `schema`, `schema_version` | string, integer | File contract (`narwhal.profiles`, `1`). |
| `meta` | object | Writer build metadata (`package`, `version`, `git`, and `source`), matching the metadata row in the [request journal](journal.md). |
| `profiles` | list | One row per engine, or one row per role mix and target role on shared-device engines. |

Readers reject unknown top-level or row fields, non-finite numbers, and duplicate row identities.

### Profile row

Every row requires `iid`, `ttft_a`, `ttft_b`, `ttft_c`, `tpot_slope`, `tpot_intercept`, and the decode fields marked required in the table below. Other fields are optional and default to `null` unless noted. Integer fields must be at least `1`, other numeric fields must be `0` or greater, and each `*_min_*` value cannot exceed its matching `*_max_*` value.

| Field | Type | Meaning |
| --- | --- | --- |
| `iid` | string | Engine ID. |
| `generation_digest` | string or null | `sha256:` digest binding the profile to the measured engine process generation. |
| `nominal` | boolean | Written only when `true`. Marks predefined values used in place of live measurements. Nominal rows omit `generation_digest`. |
| `ttft_a`, `ttft_b`, `ttft_c` | float | Cold prefill time coefficients (`>= 0`). |
| `ttft_block_tokens` | integer | Token block size for the split-step term. Set together with `ttft_split`. |
| `ttft_split` | float | Seconds added to prefill when a prompt ends inside a block. |
| `ttft_queue_b`, `ttft_queue_c` | float | Per-token (`ttft_queue_b`) and per-prompt (`ttft_queue_c`) queue overhead added by each prompt after the first, beyond its non-constant prefill time. Non-negative, set together, and written only when measured. |
| `prefill_min_tokens`, `prefill_max_tokens` | integer | Shortest and longest measured prompts in tokens. |
| `tpot_slope` | float | Seconds per output token added per KV token in the decode batch. When `0`, `decode_max_requests` and `decode_max_kv_tokens` must be set. |
| `tpot_request_slope` | float | Seconds per output token added per request in the decode batch (`0.0` when unset). |
| `tpot_intercept` | float | Base seconds per output token for an empty decode batch. |
| `decode_min_requests` | integer | Lowest measured decode concurrency. Required. |
| `decode_max_requests` | integer | Concurrency at the measured decode point with the most KV tokens. Can be below the highest concurrency tested if higher concurrencies ran only with shorter inputs. Required. |
| `decode_min_kv_tokens`, `decode_max_kv_tokens` | integer | Smallest and largest measured KV token batches. Required. |
| `decode_min_output_tokens`, `decode_max_output_tokens` | integer | Shortest and longest measured outputs in tokens. |
| `decode_fit_mape`, `decode_cv_mape` | float | Mean absolute percentage error (MAPE) and cross-validated MAPE of the decode fit. Required. |
| `kv_capacity_tokens` | integer | Engine KV cache capacity in tokens (at least `decode_max_kv_tokens`). |
| `cached_ttft_a`, `cached_ttft_b`, `cached_ttft_c`, `cached_ttft_d` | float | Prefill time coefficients with a cached prefix. |
| `cached_cv_mape` | float | Cross-validated MAPE of the cached prefill fit. |
| `cached_min_prefix_tokens`, `cached_max_prefix_tokens` | integer | Shortest and longest measured cached prefixes. |
| `cached_min_suffix_tokens`, `cached_max_suffix_tokens` | integer | Shortest and longest measured uncached suffixes. |
| `host_cached_ttft_a`, `host_cached_ttft_b`, `host_cached_ttft_c`, `host_cached_ttft_d` | float | Host-RAM or chip-to-chip (C2C) warm prefill time coefficients. Omitted on engines without host KV tiering. |
| `host_cached_cv_mape` | float | Cross-validated MAPE of the host-RAM warm prefill fit. |
| `host_cached_min_prefix_tokens`, `host_cached_max_prefix_tokens` | integer | Shortest and longest measured host-cached prefixes. |
| `host_cached_min_suffix_tokens`, `host_cached_max_suffix_tokens` | integer | Shortest and longest measured suffixes for host-warm prefills. |
| `decode_prefill_slowdown` | float | Decode slowdown factor while the engine also runs prefill. Written only when measured, together with `decode_prefill_max_share`. |
| `decode_prefill_max_share` | float | Largest prefill share measured for `decode_prefill_slowdown` (above `0` and below `1`). |
| `colocated_group` | string | Shared-device group name. |
| `colocated_target_role` | string | Engine role measured in this row: `prefill` or `decode`. |
| `colocated_prefill_engines`, `colocated_decode_engines` | integer | Prefill and decode engine counts in the shared-device group (sum is at least `2`). |
| `colocated_prefill_rps`, `colocated_decode_rps` | float | Neighbor prefill and decode request rates during measurement. |

Writers set all nine `cached_*` fields together, all nine `host_cached_*` fields together when host-RAM KV tiering is measured, and all six `colocated_*` fields together.

The router predicts prefill and decode times from each row, clamping any negative result to zero. Below, `x` is prompt tokens (raised to at least `prefill_min_tokens`), `p` is cached prefix tokens, and `s` is uncached suffix tokens:

```text
prefill_time(x)            = ttft_a * x^2 + ttft_b * x + ttft_c + split_step(x)
cached_prefill(p, s)       = cached_ttft_a * (2 * p * s + s^2) + cached_ttft_b * s + cached_ttft_d * p + cached_ttft_c + split_step(s)
host_cached_prefill(g,h,s) = host_cached_ttft_a * (2 * (g + h) * s + s^2) + host_cached_ttft_b * s + host_cached_ttft_d * h + gpu_linear * g + host_cached_ttft_c + split_step(s)
token_interval             = tpot_slope * batch_tokens + tpot_request_slope * batch_requests + tpot_intercept
```

Here `gpu_linear` is `min(cached_ttft_d, host_cached_ttft_d)` when `cached_ttft_d` is set and `0` otherwise. The router uses `cached_prefill` or `host_cached_prefill` (with GPU prefix `g` and host prefix `h`) only when the prefix and suffix fall within the measured ranges.

## `profiles.samples.json`

`narwhal-profile` writes the sample sidecar alongside the profile store by replacing the store file's suffix with `.samples.json`. The sidecar has no `schema` field. Live sweeps, `--refit-samples`, `--copy-from`, and `--merge` all write `method_version` `3`:

| Field | Type | Meaning |
| --- | --- | --- |
| `method_version` | integer | Measurement method version (`3`). Deployments rerun profiling when this version changes. |
| `meta` | object | Writer build metadata. Written by a live sweep. |
| `model` | string | Served model name. Written by a live sweep. |
| `sweep` | object | Requested sweep parameters: `prefill_lens`, `decode_concurrency`, `decode_tokens`, `prefill_repeats`, `decode_input_lens`, `decode_repeats`, `cached_prefix_lens`, `cached_suffix_lens`, `cached_repeats`, and `warmup_requests` (when above zero). Written by a live sweep. |
| `observation_timeout_s` | float or null | Sweep observation timeout. Written by a live sweep. |
| `prefill_refit_source` | string | Source sidecar path refitted by `--refit-samples`, which preserves all other fields from that sidecar. |
| `engines` | object | Per-engine sample evidence, keyed by engine ID. |

Each entry under `engines` contains:

| Field | Type | Meaning |
| --- | --- | --- |
| `max_model_len` | integer | Engine context limit in tokens. |
| `sweep` | object | Sweep parameters after clamping to context and sequence limits. |
| `max_num_seqs`, `limits_path` | integer, string | Applied sequence limit and path to the profiling limits file. Present when `--limits` was used. |
| `generation_evidence` | object | Process generation document of the measured engine. |
| `peer` | string | Peer engine ID in a paired measurement. |
| `prefill` | list | Cold prefill samples as `[prompt_tokens, seconds]` pairs. |
| `prefill_fit_points`, `prefill_fit_mape`, `prefill_block_tokens` | list, float, integer or null | Fit points, MAPE, and detected block size for the cold prefill fit. |
| `decode`, `decode_intervals` | list | Decode samples and their underlying token intervals. |
| `decode_skipped` | list | Skipped decode points. Present only when points were skipped. |
| `prefix_cache_hit_tokens` | integer or null | Prompt tokens served from prefix cache during the cold sweep (`null` when the engine exposes no hit counter). |
| `prefill_share` | object | `samples` with `slowdown` and `max_share`, or `reason` when left unfitted. |
| `prefill_queue` | object | Burst `samples` (`[count, mean_length, seconds]`), fitted `queue_b` and `queue_c` (or `reason` if unfitted), KV-fitting `lengths`, and reported `kv_capacity_tokens` (`null` if unknown). `seconds.prefill` includes burst measurements. |
| `cached_prefill` | object | `samples` with the cached fit, or `reason` when the engine kept a cold fit. |
| `host_cached_prefill` | object | `samples` with the host-RAM warm fit, or `reason` when omitted. Present only on engines with host KV tiering. |
| `colocated_load` | object | Neighbor load parameters during a shared-device measurement. |
| `kept_prefill` | boolean | True when cold, cached, and host-cached prefill samples were reused from the immediately preceding rejected measurement. |
| `rejected_measurements` | list of strings | Rejection messages from earlier attempts on this engine during the same run. Written after a decode fit rejection. |
| `seconds` | object | Elapsed seconds per phase (`warmup`, `prefill`, `decode`, `cached_prefill`, `host_cached_prefill`, `fits`, `prefill_share`, `role_switch`), plus `engine` for total per-engine wall time including orchestration and role switching. Phase timings are per engine and do not sum across concurrent engine sweeps. |
| `profile` | object | Fitted profile row produced by the sweep. |
| `error` | string | Failure message written instead of `profile` when a sweep fails. |
| `copied_from` | object | Source provenance written by `--copy-from`: source `iid`, source store path `profiles`, `profiles_sha256`, and `kv_capacity_tokens`. |

When `--merge` combines stores, the output sidecar records `sources` with one entry per input store (`profiles` and `samples` paths relative to the output directory, plus `profiles_sha256` and `samples_sha256`). Readers follow each referenced sidecar and reject any source whose digest does not match.

## `first-token-calibration.json`

| | |
| --- | --- |
| Schema | `narwhal.first-token-calibration`, version 1 |
| Path | `engine.first_token_calibration_path` in the router fleet file |

`narwhal-check --calibrate-first-token` and the `calibrate` deployment stage generate this file (see [Running preflight and calibration](../../measure/preflight.md)).

| Field | Type | Meaning |
| --- | --- | --- |
| `captured_at_unix` | float | Unix timestamp of the capture. |
| `duration_s` | float | Total calibration duration in seconds. |
| `seconds` | object | Run seconds spent on role switches (`role_switch`), prompt sizing and prefill (`prefill`), and first-token decode (`decode`). Empty when no group was measured. |
| `calibration_base` | string or null | Path or identifier of an earlier calibration whose groups this run reused. |
| `status` | string | `complete` or `incomplete`. |
| `model` | string | Served model name. |
| `contract_fingerprint` | string or null | Engine contract fingerprint calibrated by the top-level document. |
| `engine_urls` | object | Engine URLs keyed by engine ID. |
| `generations` | object | Engine process generation digests captured at run start. |
| `process_starts` | object | Engine process start timestamps. |
| `changed_generations` | list of strings | Engines whose process changed during the run. |
| `generation_errors` | list of strings | Engines whose process generation could not be read at run end. |
| `input_tokens` | list of integers | Target prompt lengths in tokens. |
| `samples_per_group` | integer | Attempts per `(producer, consumer, prompt length)` group. |
| `observation_timeout_s` | float or null | Observation timeout for the run. |
| `configured_deadline_s` | float | `engine.first_token_timeout_s` active during the run. |
| `candidate_deadline_s` | float or null | Maximum `candidate_deadline_s` across all groups. |
| `groups` | list | One summary object per `(producer, consumer, prompt length)` group. |
| `unmeasured_groups` | list | Unmeasured `[producer, consumer, prompt_length]` triples. |
| `attempts` | list | Individual calibration attempts. |
| `builds` | object | Optional calibration documents for additional engine builds, keyed by contract fingerprint. Each entry uses the top-level fields with `contract_fingerprint` matching its key. |

Each `groups` entry records `producer`, `consumer`, `target_input_tokens`, `actual_input_tokens_min`, `actual_input_tokens_max`, `completed`, `failed`, and `captured_at_unix`. Groups with at least one completed attempt also include `p99_seconds`, `maximum_seconds`, and `candidate_deadline_s`:

```text
candidate_deadline_s = max(maximum_seconds, 1.2 * p99_seconds) + 0.5
```

Each `attempts` entry records `producer`, `consumer`, `target_input_tokens`, `requested_output_tokens`, `attempt`, `round`, and `status` (`completed`, `request_expired`, `observation_expired`, `failed_sizing`, `failed_prefill`, or `failed_transfer`). Attempts that reached the engines add `actual_input_tokens`, `prefill_seconds`, and `first_token_seconds`. Failed attempts add `error`.

The writer sets `status` to `complete` only when all of these conditions hold:

- `samples_per_group` is at least `10` and `unmeasured_groups` is empty.
- Every attempt in every group completed.
- No engine process changed (`changed_generations` is empty) and every end-of-run generation check succeeded (`generation_errors` is empty).
- `candidate_deadline_s` is strictly below `serving.request_timeout_s`.

Readers accept a calibration document when:

- `status` is `complete`.
- `model`, `contract_fingerprint`, and `engine_urls` match the fleet.
- Every directed engine pair is covered at every target prompt length.
- Group summaries match `attempts`, and `engine.first_token_timeout_s` exceeds `candidate_deadline_s`.

At runtime, the router and `narwhal-check` also verify that each engine's live process generation matches `generations`.

For each build, the router reads the top-level document when `contract_fingerprint` matches, and looks up `builds[<fingerprint>]` otherwise so a promoted build keeps its calibration. While two builds are accepted, each build's document covers only pairs within that build, and the router enforces the larger `candidate_deadline_s`. Before a pair join, build promotion, or next-build join or readmission, the router runs the reader checks against the next build's document. On readmission, the router runs these checks after attestation and refuses the request if any next-build engine fails. See [Engine builds](../../concepts/engine-lifecycle.md#engine-builds).

## `profiling-limits.json`

| | |
| --- | --- |
| Schema | `narwhal.profiling-limits`, version 1 |
| Path | `~/Narwhal-deploy/<run_id>/runs/deployment/profiling-limits.json` on each SSH router host, and `package/profiling-limits.json` in the Kubernetes `discover` attempt directory (see [Run directory](run-directory.md)) |

| Field | Type | Meaning |
| --- | --- | --- |
| `schema` | string | `narwhal.profiling-limits`. |
| `schema_version` | integer | `1`. |
| `engines` | object | Positive integer sequence limit per engine, keyed by engine ID, derived from each engine's launch settings. |

`engines` must list every engine in the fleet and no extra IDs. `narwhal-profile --limits` caps each engine's decode concurrency sweep at this limit, or for SGLang and TensorRT-LLM at the lower of this limit and the engine's attested sequence limit. See [Sequence limit](../../concepts/attestation.md#sequence-limit).
