---
description: Submit a synthetic workload at fixed rates with deploy run --trial or the load trial module and check latency thresholds.
type: guide
---

# Running a capacity trial

A capacity trial sends synthetic traffic to a running fleet at fixed request rates and checks each rate against latency and attainment thresholds. Run `narwhal deploy run --trial` at the end of an SSH deployment to verify the fleet, routers, and monitoring stack together. To test a router directly, run `python -m narwhal.deployment.load_trial`.

For trial, workload, and result schemas, see [Capacity trial files](../reference/files/capacity-trial.md). For CLI flags, see [`narwhal deploy`](../reference/cli/deploy.md) and [Module commands](../reference/cli/modules.md).

## Prerequisites

- An idle running fleet with no external traffic. The trial waits for an idle router before starting, and `--trial` fails a rate if routers serve any external request.
- For `--trial`, an SSH fleet deployed by `narwhal deploy run` with its monitoring stack (see [Deploying to SSH hosts](../deploy/ssh.md)).
- For `--trial`, prefix caching disabled on every engine. Set `NARWHAL_PREFIX_CACHING` to `false` under `spec.engines.launch` (see [Engine launch settings](../reference/configuration/engine-launch.md)). `narwhal deploy run --trial` refuses to start if any engine sets another value and fails if an engine reports prefix caching enabled at runtime.

## Pass criteria

A request passes when it succeeds within both `ttft_s` and `tpot_s` (a single-token response skips TPOT and checks only `ttft_s`). Failed or unsent requests count as failures.

A rate passes when the client sends every request on schedule and the share of passing requests reaches `attainment`. At 200 requests and `0.95` attainment, at least 190 requests must pass.

## Run the trial stage

### Write the trial file

Create a `narwhal.capacity-trial` JSON file with prompt and output lengths, request count per rate, ascending request rates, and latency thresholds:

```json
{
  "schema": "narwhal.capacity-trial",
  "schema_version": 1,
  "input_tokens": 4096,
  "output_tokens": 64,
  "seed": 1729,
  "requests": 200,
  "rates_rps": [0.5, 1, 2],
  "ttft_s": 2.0,
  "tpot_s": 0.0333,
  "attainment": 0.95
}
```

Choose `input_tokens` and `output_tokens` within your engines' profiled bounds. `decode_max_output_tokens` in `profiles.json` sets the maximum output length (64 tokens in the default sweep). The trial fails before sending traffic if either length falls outside a profiled range or if one request exceeds the profiled resident KV cache limit.

### Run the stage

```bash
narwhal deploy run --trial trial.json
```

Passing `--trial` continues `narwhal deploy run` past `monitoring` into the `trial` stage. From your management workstation, `narwhal` forwards load over SSH to the router pair's load balancer or the single router. For each rate in `rates_rps`, the stage:

1. Sends `requests` requests at that rate and records per-request TTFT and TPOT.
2. Reconciles client records against router request journals and counters.
3. Confirms the same router held fleet control before and after the rate.

The stage prints `trial: rate-<rate>: <count> of <offered> offers within the limits` for each rate and stops on the first rate that misses [pass criteria](#pass-criteria), loses router control continuity, or fails journal reconciliation.

After the final rate passes, the stage queries Prometheus for four required metric groups:

- Every engine target up at every scrape.
- Requests served and decode tokens observed by the routers.
- Prompt and output tokens computed by the engines.
- Role and pool load series from the lease-holding router at every scrape.

It then runs `narwhal-check --ring` on the primary host and `narwhal-check --check-output` on the lease-holding router host. When all checks pass, it prints `trial: every rate, the reconciliation, the series, the KV ring and the output check passed`.

### Read the result

The stage directory writes `trial-result.json` (one row per rate) and a `rate-<rate>` subdirectory containing per-request records and a summary. Each summary distinguishes three metrics:

| Metric | Field | Definition |
| --- | --- | --- |
| Offered rate | `offered_rate_rps` | Requests per second scheduled by the client from the trial file, regardless of completions. |
| Achieved throughput | `completed_rps_including_drain` | Completed requests per second from first offer through drain (`qualified_rps_including_drain` counts only passing requests). |
| Attainment | `attainment` | Passing requests divided by offered requests (determines whether the rate passes). |

A fleet can match the offered rate in `completed_rps_including_drain` and still fail if `attainment` falls below target.

When the stage fails, `narwhal deploy run` prints the failure reason and the file path to inspect (see [Run directory](../reference/files/run-directory.md)). Edit `trial.json` and rerun `narwhal deploy run --trial trial.json` to test new rates or thresholds. Changing `trial.json` reruns only the `trial` stage.

## Run the load client independently

`python -m narwhal.deployment.load_trial` runs the standalone load client behind the `trial` stage. Each invocation tests one request rate from the client side.

### Prepare the workload

Run `prepare` to query the router's served model, request a seed completion, and write `workload.json` and `seed-response.json` to a new directory:

```bash
python -m narwhal.deployment.load_trial prepare --base http://127.0.0.1:8000 \
  --input-tokens 4096 --output-tokens 128 --out trial/workload
```

Pass `--backend` to both `prepare` and `run` (default `vllm`). The backend selects the prompt token pool and output token counting rule:

| Backend | Token pool | Output token count |
| --- | --- | --- |
| `vllm`, `sglang` | Token IDs from the seed response | Token IDs in each stream event |
| `trtllm` | Fixed token IDs 1000 to 1999 | One token per streamed choice |

`run` fails any request whose streamed token count disagrees with the server's `completion_tokens`. The client rejects `llamacpp`, which supports neither counting rule. See [Capacity trial files](../reference/files/capacity-trial.md) for backend request fields.

Prepare a workload for a TensorRT-LLM fleet:

```bash
python -m narwhal.deployment.load_trial prepare --base http://127.0.0.1:8000 \
  --backend trtllm --input-tokens 4096 --output-tokens 128 --out trial/workload
```

### Offer one rate

`run` waits for the router to become idle, sends one warmup request, and sends `--requests` requests at `--rate` requests per second.

Export the router control token in `NARWHAL_ROUTER_TOKEN` and run:

```bash
python -m narwhal.deployment.load_trial run --base http://127.0.0.1:8000 \
  --workload trial/workload/workload.json --router-token-env NARWHAL_ROUTER_TOKEN \
  --rate 0.5 --requests 200 --ttft 2.0 --tpot 0.0333 --attainment 0.95 \
  --out trial/rate-0.5
```

`load_trial run` writes `requests.jsonl` and `summary.json` into `--out` and prints the summary. The summary reports offered rate, achieved throughput, attainment, outcome counts, and p50, p95, and p99 TTFT and TPOT for completed requests.

The client skips any request delayed by more than `--max-lag` seconds or scheduled while `--max-inflight` requests remain active. Any skipped request records a schedule miss and fails the run:

| Exit status | Condition |
| :---: | --- |
| 0 | Attainment met `--attainment` and the client stayed on schedule. |
| 2 | Attainment fell below `--attainment`, or the client missed its schedule. |
| 1 | The run failed to start or finish (for example, warmup failed or the router stayed busy). |

When `--base` points to a load balancer that exposes only serving routes, pass the direct router URL with `--state-base`. The client uses `--state-base` and `--router-token-env` to poll `/narwhal/state`. If the serving route requires a separate bearer token, pass its environment variable name with `--api-key-env`.
