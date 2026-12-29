---
description: Schema for narwhal.capacity-trial input files and the workload, request, summary, and result outputs of a capacity trial.
type: reference
---

# Capacity trial files

A capacity trial sends a synthetic workload to a running fleet at fixed request rates and checks each rate against latency and attainment thresholds. On SSH hosts, the `trial` stage of `narwhal deploy run --trial` invokes `python -m narwhal.deployment.load_trial` once to prepare the workload and once per rate. The stage writes [stage verdicts and reconciliation files](#files-of-the-trial-stage), while running `load_trial` directly writes only the [load client outputs](#files-of-load_trial) to `--out`. For procedures, see [Running a capacity trial](../../measure/capacity-trial.md).

## Trial file

| | |
| --- | --- |
| Schema | `narwhal.capacity-trial`, version 1 |
| Read by | `narwhal deploy run --trial FILE` on SSH hosts |

The `trial` stage copies the input file to `trial.json` in its attempt directory.

| Field | Required | Type | Default | Meaning |
| --- | --- | --- | :---: | --- |
| `schema` | yes | string | | `narwhal.capacity-trial`. |
| `schema_version` | yes | integer | | `1`. |
| `input_tokens` | yes | integer | | Input tokens per request (minimum 1). |
| `output_tokens` | yes | integer | | Output tokens per request (minimum 1). |
| `seed` | yes | integer | | Prompt generation seed (`0` or greater). |
| `requests` | yes | integer | | Requests offered at each rate (minimum 1). |
| `rates_rps` | yes | list of numbers | | Request rates in requests per second (positive and strictly increasing). |
| `ttft_s` | yes | number | | Per-request TTFT limit in seconds. |
| `tpot_s` | yes | number | | Per-request TPOT limit in seconds. |
| `attainment` | yes | number | | Fraction of offered requests that must meet both limits (above 0, at most 1). |
| `max_inflight` | no | integer | `64` | Maximum concurrent in-flight requests. |
| `max_lag_s` | no | number | `0.05` | Maximum delay in seconds between a request's scheduled and actual start. |
| `timeout_s` | no | number | `120.0` | Timeout in seconds for each request and each router drain wait. |

`narwhal deploy` rejects unknown fields.

The `trial` stage aborts before sending any requests when:

- Any engine's `checked.json` does not set `prefix_caching` to `false`.
- `input_tokens` or `output_tokens` falls outside an engine's profiled range, or their sum exceeds `decode_max_kv_tokens`. See [Profile and calibration files](profiles.md#profile-row).
- The `fleet-limits` stage produced an empty profile store.

<a id="example-of-one-request-rate"></a>

## Single-rate walkthrough

The example below comes from a passing trial on eight TensorRT-LLM engines with a router pair. The trial file tests two request rates:

```json
{
  "schema": "narwhal.capacity-trial",
  "schema_version": 1,
  "input_tokens": 1024,
  "output_tokens": 64,
  "seed": 1729,
  "requests": 200,
  "rates_rps": [2, 4],
  "ttft_s": 2.0,
  "tpot_s": 0.05,
  "attainment": 0.95
}
```

For rate `2`, the `trial` stage performs four steps:

1. Run `load_trial run` and save its log to `rate-2.log`. Alongside router, timeout, workload, and model flags, the stage passes:

    ```text
    --rate 2 --requests 200 --ttft 2 --tpot 0.05 --attainment 0.95 --max-inflight 64 --max-lag 0.05 --out <attempt directory>/rate-2
    ```

2. Read `rate-2/summary.json`, which records 200 offered requests at 2 requests/s over a 100-second window (required attainment `0.95`, measured attainment `1` with all 200 requests within limits).
3. Write `journal-rows.json`, `samples.json`, and `reconcile.json` into `rate-2/`.
4. Append a `rates` row (`rate_rps: 2`, summary fields, `passed`, `control`, and `reconciled`) to `trial-result.json`.

If rate `2` passes, the stage repeats the sequence for rate `4` in `rate-4/`.

<a id="files-of-the-trial-stage"></a>

## `trial` stage files

The `trial` stage writes these files into its attempt directory under the [run directory](run-directory.md):

| File | Content |
| --- | --- |
| `trial.json` | Copy of the input trial file. |
| `trial-result.json` | Overall trial verdict and per-rate results. |
| `prefix-caching.json` | Each engine role's `prefix_caching` setting copied from `checked.json`. |
| `workload/` | `load_trial prepare` outputs (`manifest.json`, `workload.json`, and `seed-response.json`). |
| `workload.log` | Log output from `load_trial prepare`. |
| `rate-<rate>/` | `load_trial run` outputs for one rate plus its three reconciliation files (`<rate>` formatted with `%g`). |
| `rate-<rate>.log` | Log output from `load_trial run` for that rate. |
| `rate-<rate>-samples-before.json` | Router state snapshots written for a router pair when zero or multiple routers held control before the rate started. |
| `series.json` | PromQL query, samples, and verdict for each required Prometheus series. |
| `host/ring.json` | Output of `narwhal-check --ring --format json` on the primary router host after load finishes. |
| `host/output.json` | Output of `narwhal-check --check-output --format json` on the host running the controlling router. |

### `trial-result.json`

| Field | Type | Meaning |
| --- | --- | --- |
| `passed` | boolean | True when every rate, reconciliation, Prometheus series check, KV ring check, and output check passed. |
| `rates` | list | One row per executed rate. |
| `series` | list | `series` and `passed` for each Prometheus series check (one series can have multiple checks). |
| `ring` | string or null | `passed` when the KV ring check passed. |
| `output` | string or null | `passed` when the output check passed. |
| `failure` | string | Error that stopped the trial. Present only on failure. |

Each `rates` entry copies `offered`, `within_candidate_limits`, `attainment`, `required_attainment`, `client_schedule_valid`, `ttft_s`, and `tpot_s` from `summary.json`, alongside `rate_rps` and:

| Field | Type | Meaning |
| --- | --- | --- |
| `passed` | boolean | True when the load client exited with status `0`. |
| `control.before`, `control.after` | object or null | Controlling router before and after the rate (`router`, `epoch`, and `holder`). |
| `reconciled` | boolean | True when client records match router journals and metric counters. |

A rate fails when attainment falls below `attainment`, the client misses its send schedule, or records fail to reconcile. It also fails if fleet control changes hands or is not held by a single router. The stage stops at the first failed rate.

### Reconciliation files

The `trial` stage adds three files to each `rate-<rate>/` directory:

| File | Content |
| --- | --- |
| `journal-rows.json` | Rows matching the rate's `run_id` from every router's [request journal](journal.md). |
| `samples.json` | State and metrics sampled from each router before and after the rate. |
| `reconcile.json` | Comparison of client records against router journal rows and counter deltas. |

`reconcile.json` contains `point`, client totals in `client`, journal totals in `journal`, `counter_deltas_by_run`, `role_timeline`, and `diagnostics`. Each `diagnostics` entry carries a `kind` describing one mismatch. A rate reconciles when `diagnostics` is empty, which requires all router traffic during that rate to come from the trial.

### `series.json`

Each entry records `series`, `meaning`, the PromQL `query`, returned `samples`, `passed`, and `problem` (on failure). Every series below must pass across the trial window:

| `series` | Requirement |
| --- | --- |
| `engine` | Every engine scrape target stayed up across all scrapes. |
| `request` | Routers served requests. |
| `token` | Routers observed decode tokens, and engines computed prompt tokens and generated output tokens. |
| `role` | The controlling router reported every engine in a pool on every scrape. |
| `pool-load` | The controlling router reported prefill and decode pool loads on every scrape. |

<a id="files-of-load_trial"></a>

## `load_trial` files

`load_trial prepare` and `load_trial run` each create `--out` (which must not already exist) and write every file inside with mode `0600`.

### `manifest.json`

Both subcommands write `manifest.json` first:

| Field | Type | Meaning |
| --- | --- | --- |
| `host` | string | Client hostname. |
| `narwhal_version`, `revision`, `source_sha256` | string | Narwhal version, `git describe` output (`null` outside a Narwhal checkout), and source digest. |
| `helper_sha256` | string | SHA-256 digest of the `load_trial` module file. |
| `python`, `httpx` | string | Python and `httpx` versions. |
| `command` | list of strings | Full command line. |
| `started_at` | float | Start timestamp. |
| `run_id` | string | 32-digit hex invocation ID, sent in each request's `x-request-id` header. |
| `settings` | object | Resolved CLI options and values. |
| `workload_sha256` | string or null | SHA-256 digest of the `--workload` file. |

### `workload.json`

`prepare` queries the router for its served model and requests a 32-token completion on a fixed seed prompt, handling `--backend` as follows:

- `vllm` and `sglang`: streams carry token IDs, so `prepare` builds the token pool from the reply's prompt token IDs (or output token IDs if prompt IDs are omitted).
- `trtllm`: streams omit token IDs, so `prepare` uses token IDs `1000` through `1999` and verifies that usage reports 32 completion tokens.
- `llamacpp`: rejected because stream chunks may carry multiple tokens.

`prepare` writes the seed reply to `seed-response.json` and the generated workload to `workload.json`. `run` copies `workload.json` into its own `--out` directory.

| Field | Type | Meaning |
| --- | --- | --- |
| `schema` | integer | `1`. |
| `kind` | string | `synthetic-token-length`, or `shared-prefix-token-ids` when `--prefix-tokens` and `--families` are set. |
| `model` | string | Served model name. |
| `input_tokens` | integer | Prompt token count per request. |
| `output_tokens` | integer | Output token count per request. |
| `seed` | integer | Prompt generation seed. |
| `token_pool` | list of integers | Candidate token IDs for prompts. Shared-prefix workloads require at least 16 distinct IDs. |
| `token_pool_source` | string | `seed` when built from the seed reply, or `fixed` for token IDs `1000` through `1999`. |
| `seed_prompt` | string | Seed completion prompt. |
| `recipe` | string | Sampling formula used to draw each prompt from `token_pool`. |
| `prefix_tokens` | integer | Shared-prefix workloads only: prefix length in tokens (at least 1 and below `input_tokens`). |
| `families` | integer | Shared-prefix workloads only: count of distinct prefixes (`0` gives every prompt a unique prefix). |

`run` sends each prompt as a streamed `/v1/completions` request containing `input_tokens` token IDs:

- Every request sets `max_tokens` and `min_tokens` to `output_tokens`, `ignore_eos` to `true`, `add_special_tokens` to `false`, `temperature` to `0`, and enables stream usage.
- On backends that stream token IDs, requests also set `return_token_ids` to `true` and `stream_interval` to `1`. `run` counts streamed token IDs on those backends, or events carrying a choice on `trtllm`, and requires the total to match `completion_tokens` in usage.
- `synthetic-token-length` draws each token with `random.Random(seed + sequence).choice(token_pool)`. `shared-prefix-token-ids` concatenates a `prefix_tokens`-token prefix with a suffix, drawing both from the seeds in `recipe`.

<a id="files-of-run"></a>

### `run` output files

`run` writes these files in order:

| File | Content |
| --- | --- |
| `manifest.json` | Invocation metadata (see [`manifest.json`](#manifestjson)). |
| `workload.json` | Copy of the input workload file. |
| `state-before.json` | `/narwhal/state` snapshot once the router is idle before warmup. |
| `warmup.json` | Request record for the single warmup request. |
| `state-after-warmup.json` | `/narwhal/state` snapshot once the router returns to idle after warmup. |
| `network-before.json` | Client `/proc/net/dev` snapshot under `proc_net_dev`. |
| `requests.jsonl` | One request record per line in completion order. |
| `state-after.json` | `/narwhal/state` snapshot once the router returns to idle after load. |
| `network-after.json` | Client `/proc/net/dev` snapshot after load. |
| `summary.json` | Run attainment, throughput, and latency percentiles. |

`run` exits with status `1` if the warmup request fails or the router does not become idle within `--timeout`.

### Request record

| Field | Type | Meaning |
| --- | --- | --- |
| `sequence` | integer | 0-based position in the send schedule. Omitted in `warmup.json`. |
| `client_rid` | string | `<run_id>-<sequence>`, sent as `x-request-id` (`<run_id>-warmup` for warmup). |
| `scheduled_mono` | float | Scheduled start on the client's monotonic clock. |
| `scheduled_at`, `started_at` | float | Scheduled and actual start wall-clock timestamps. |
| `schedule_lag_s` | float | Delay in seconds between scheduled and actual start. |
| `sent` | boolean | True when the client transmitted the request. |
| `status` | integer or null | HTTP status code. |
| `outcome` | string | Terminal outcome from the table below. |
| `output_tokens` | integer | Output tokens received. |
| `token_events` | integer | Stream events carrying tokens. |
| `batched_token_events` | integer | Events carrying more than one token (present only when nonzero). |
| `input_tokens` | integer or null | Prompt token count reported in stream usage. |
| `ttft_s` | float or null | Seconds from request start to first token. |
| `tpot_s` | float or null | Seconds from first to last token divided by `output_tokens - 1` (`null` for fewer than two tokens). |
| `elapsed_s` | float | Total request duration in seconds. |
| `error` | string | Failure message, truncated to 4096 characters. |
| `error_body` | string | First 4096 characters of an HTTP error response or stream error. |
| `invalid_token_event` | object | `choice_keys` listing keys of each choice in a stream event missing token IDs. |

A `client_schedule_miss` record contains only `sequence`, `client_rid`, `scheduled_mono`, `scheduled_at`, `schedule_lag_s`, `sent`, `outcome`, `status`, `output_tokens`, `ttft_s`, and `tpot_s`.

| `outcome` | Meaning |
| --- | --- |
| `completed` | Stream ended with `[DONE]` and finish reason `length`, exact `output_tokens`, and matching prompt and completion usage. |
| `http_error` | Router returned a non-200 HTTP status. |
| `timeout` | Request exceeded `--timeout`. |
| `transport_error` | Connection failed. |
| `invalid_stream` | Stream violated a completion check (`error` names the rule). |
| `client_schedule_miss` | Client skipped the request because start lag exceeded `--max-lag` or `--max-inflight` requests were already active. |

### `summary.json`

| Field | Type | Meaning |
| --- | --- | --- |
| `offered` | integer | Value of `--requests`. |
| `sent` | integer | Requests transmitted. |
| `terminal` | integer | Request records written. |
| `outcomes` | object | Request counts keyed by `outcome`. |
| `completed` | integer | Completed requests. |
| `within_candidate_limits` | integer | Completed requests with `ttft_s` at most `--ttft` and `tpot_s` at most `--tpot` (one-token requests check TTFT only). |
| `attainment` | float | `within_candidate_limits` divided by `offered`. |
| `required_attainment` | float | Value of `--attainment`. |
| `client_schedule_valid` | boolean | True when every offered request started within `--max-lag`. |
| `candidate_pass` | boolean | True when `client_schedule_valid` is true and `attainment` is at least `required_attainment`. |
| `offered_rate_rps` | float | Value of `--rate`. |
| `offer_window_s` | float | `offered` divided by `offered_rate_rps`. |
| `measurement_window_including_drain_s` | float | Seconds from first scheduled offer until drain completes. |
| `completed_rps_including_drain` | float | Completed requests per second across that measurement window. |
| `completed_output_tokens_per_s_including_drain` | float | Output tokens from completed requests per second across that measurement window. |
| `qualified_rps_including_drain` | float | Within-limit requests per second across that measurement window. |
| `ttft_s`, `tpot_s` | object | `p50`, `p95`, and `p99` latencies across completed requests. |
| `max_schedule_lag_s` | float | Maximum `schedule_lag_s` observed. |
| `client_cpu_s` | float | Client process CPU seconds consumed during load. |
| `client_max_rss_kib` | integer | Client process peak resident memory in KiB. |

`run` exits with status `0` when `candidate_pass` is true and `2` when it is false. Both `prepare` and `run` exit with `2` on invalid options (before creating `--out`), `1` on any other error, and `130` on an interrupt.
