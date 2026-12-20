---
description: Submit a synthetic workload at fixed rates with deploy run --trial or the load trial module and check latency thresholds.
type: guide
---

# Running a capacity trial

A capacity trial submits a synthetic workload to a running fleet at fixed request rates and checks whether each rate meets the configured latency and attainment thresholds. `narwhal deploy run --trial` runs the trial as the final stage of an SSH deployment and checks the routers and monitoring stack alongside it. Use `python -m narwhal.deployment.load_trial` to run the load client standalone against a router.

For the trial, workload, and result file formats, see [Capacity trial files](../reference/files/capacity-trial.md). For the options, see [`narwhal deploy`](../reference/cli/deploy.md) and [Module commands](../reference/cli/modules.md).

## Prerequisites

- A running fleet. Keep other client traffic off the fleet during the trial. The trial waits for an idle router before sending load, and on SSH hosts it fails a rate if the routers served any external requests.
- For `--trial`, an SSH fleet deployed by `narwhal deploy run` with its monitoring stack. See [Deploying to SSH hosts](../deploy/ssh.md).
- For `--trial`, prefix caching turned off on every engine. Set `NARWHAL_PREFIX_CACHING` to `false` in `spec.engines.launch`, as in [Engine launch settings](../reference/configuration/engine-launch.md). `narwhal deploy run --trial` refuses to start if any engine sets another value, and the stage fails if an engine's runtime check reports prefix caching enabled.

## Pass criteria

A request passes if it succeeds and meets both the TTFT limit (`ttft_s`) and the TPOT limit (`tpot_s`). A single-token response skips TPOT and only needs to meet `ttft_s`. Any failed or unsent request counts as a failure.

A rate passes if the share of offered requests that pass is at least `attainment` and every request was sent on schedule. With 200 requests and an attainment of 0.95, at least 190 requests must pass.

## Run the trial stage

### Write the trial file

Write a `narwhal.capacity-trial` JSON file specifying the prompt and output lengths, request count per rate, ascending rates, and latency thresholds:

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

Choose `input_tokens` and `output_tokens` within your engines' profiled ranges. The maximum output length comes from `decode_max_output_tokens` in `profiles.json` (64 tokens in the default sweep). The trial fails before sending traffic if either length is outside a profiled range or if a single request exceeds the profiled resident KV cache limit.

### Run the stage

```bash
narwhal deploy run --trial trial.json
```

With `--trial`, the run continues past `monitoring` to the `trial` stage. It sends load from your workstation over SSH forwards to either the router pair's load balancer or the single router. For each rate, in order, it:

1. Sends `requests` requests at the rate and records each request's TTFT and TPOT.
2. Compares client records against router request journals and counters.
3. Checks that the same router controlled the fleet before and after the rate.

Each rate is judged by the [pass criteria](#pass-criteria). A rate also fails if fleet control changes or client and router records don't reconcile. The stage prints `trial: rate-<rate>: <count> of <offered> offers within the limits` for each rate and stops at the first failure.

After the last rate, the stage queries Prometheus for these required series:

- Every engine target up at every scrape.
- Requests served and decode tokens observed by the routers.
- Prompt and output tokens computed by the engines.
- Role and pool load series from the lease-holding router at every scrape.

It then runs `narwhal-check --ring` on the primary router host and `narwhal-check --check-output` on the lease-holding router host. When every check passes, it prints `trial: every rate, the reconciliation, the series, the KV ring and the output check passed`.

### Read the result

The stage directory contains `trial-result.json` (one row per rate) and a `rate-<rate>` directory holding each rate's request records and summary. Each summary separates offered rate, achieved throughput, and attainment:

| Figure | Field | Meaning |
| --- | --- | --- |
| Offered rate | `offered_rate_rps` | Requests per second scheduled by the client, matching the trial file regardless of how many completed. |
| Achieved throughput | `completed_rps_including_drain` | Completed requests per second from the first offer through the end of drain. `qualified_rps_including_drain` counts only passing requests. |
| Attainment | `attainment` | Passing requests divided by offered requests. This value decides whether the rate passes. |

A fleet can keep up with the offered rate and still fail if too many requests miss a latency limit.

When the stage fails, `narwhal deploy run` reports the cause and the file to inspect. See [Run directory](../reference/files/run-directory.md).

To rerun the trial with different rates or thresholds, edit the trial file and repeat the command. Changing the file reruns only the `trial` stage.

## Run the load client independently

`narwhal.deployment.load_trial` is the load client behind the `trial` stage. Each run tests one rate and checks only the client side.

### Prepare the workload

`prepare` queries the router's served model, requests a seed completion, and writes `workload.json` and `seed-response.json` to a new directory:

```bash
python -m narwhal.deployment.load_trial prepare --base http://127.0.0.1:8000 \
  --input-tokens 4096 --output-tokens 128 --out trial/workload
```

Pass the fleet's backend with `--backend` to both `prepare` and `run`. The default is `vllm`. The backend determines the workload's token pool and how `run` counts output tokens:

| Backend | Token pool | Output token count |
| --- | --- | --- |
| `vllm`, `sglang` | Token IDs from the seed response | Token IDs in each stream event |
| `trtllm` | Fixed token IDs 1000 to 1999 | One token per streamed choice |

`run` fails any request whose count differs from the server's reported `completion_tokens`. The client rejects `llamacpp`, which doesn't support either counting method. For each backend's request fields, see [Capacity trial files](../reference/files/capacity-trial.md).

This command prepares the workload for a TensorRT-LLM fleet:

```bash
python -m narwhal.deployment.load_trial prepare --base http://127.0.0.1:8000 \
  --backend trtllm --input-tokens 4096 --output-tokens 128 --out trial/workload
```

### Offer one rate

`run` waits until the router is idle, sends one warmup request, and then sends `--requests` requests at `--rate` requests per second.

Set `NARWHAL_ROUTER_TOKEN` to the router control token, then run:

```bash
python -m narwhal.deployment.load_trial run --base http://127.0.0.1:8000 \
  --workload trial/workload/workload.json --router-token-env NARWHAL_ROUTER_TOKEN \
  --rate 0.5 --requests 200 --ttft 2.0 --tpot 0.0333 --attainment 0.95 \
  --out trial/rate-0.5
```

The command writes per-request records to `requests.jsonl` and the summary to `summary.json` in `--out`, then prints the summary. It reports offered rate, achieved throughput, attainment, outcome counts, and p50, p95, and p99 TTFT and TPOT for completed requests. See [Read the result](#read-the-result) for how the first three metrics differ.

The client skips any request that is more than `--max-lag` seconds late or arrives while `--max-inflight` requests are active. Each skip counts as a schedule miss, and a single miss fails the run.

| Exit status | Meaning |
| :---: | --- |
| 0 | Attainment reached `--attainment` and the client stayed on schedule. |
| 2 | Attainment fell below `--attainment`, or the client missed its schedule. |
| 1 | The run couldn't start or finish, for example because warmup failed or the router didn't become idle. |

If `--base` points to a load balancer that forwards only serving routes, pass the router URL with `--state-base` so the client can query `/narwhal/state` using the token in `--router-token-env`. If the serving endpoint requires a separate bearer token, pass its environment variable name with `--api-key-env`.
