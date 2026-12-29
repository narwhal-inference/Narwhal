---
description: Run preflight gates with narwhal-check, save and verify directed KV evidence, calibrate the first-token deadline, and check split-request output.
type: guide
---

# Running preflight and calibration

`narwhal-check` runs preflight gates, saves directed KV transfer evidence, calibrates the first-token deadline, and checks split-request outputs:

| Operation | Options besides `--fleet` | Output | Rerun when |
| --- | --- | --- | --- |
| [Preflight](#run-preflight) | None (reads `profiles.path`) | Gate results and exit status | Before starting a router, or after changing the fleet file, profiles, or an engine |
| [Directed KV evidence](#save-directed-kv-evidence) | `--evidence-out <new-path>` (requires `engine_contract` and attestation sidecars) | Evidence JSON file | `--verify-evidence` fails after a change to the fleet file, profile store, `engine_contract`, eligible pairs, an engine process, or its attestation |
| [First-token calibration](#calibrate-the-first-token-deadline) | `--calibrate-first-token`, `--input-tokens`, `--observation-timeout-s`, `--calibration-out <new-path>` | Calibration JSON file with `candidate_deadline_s` | An engine restarts or joins (pass `--calibration-base` to remeasure only affected groups) |
| [Output check](#check-the-output-of-split-requests) | `--check-output`, `--router-url`, `--journal` | Step results and exit status | The engine image, model, or KV transport changes |

`narwhal deploy run` calls `narwhal-check` during the `calibrate`, `preflight`, and `trial` stages (`trial` runs `--ring` and `--check-output` after the load sweep). Run `narwhal-check` directly to repeat checks, recalibrate after an engine restart, or validate a manually deployed fleet.

For all CLI options and gates, see [`narwhal-check`](../reference/cli/narwhal-check.md). For file schemas, see [Profile and calibration files](../reference/files/profiles.md) and [Attestation and fabric evidence](../reference/files/evidence.md).

## Prerequisites

- A [router fleet file](../reference/configuration/router-fleet-file.md) listing the running engines (`narwhal-check --print-example-config` prints an annotated example).
- A profile store at `profiles.path` from [Profiling engines](profiling.md).
- For `--evidence-out`, an `engine_contract` in the fleet file and a running attestation sidecar for each engine.
- Stop client traffic before running preflight or calibration. Both modes send probe requests and switch roles on backends where engines track their own role. `narwhal-check` restores roles before exiting.

## Run preflight

```bash
narwhal-check --fleet fleet.json
```

`narwhal-check` prints the fleet size, model, and SLO targets, then runs 11 gates in order and prefixes each check with `ok`, `FAIL`, `SKIP`, or `WARN`:

| Gate | Checks |
| --- | --- |
| `reach` | Each engine's health route returns HTTP 200. |
| `calibration` | The file at `engine.first_token_calibration_path` matches the configured fleet and running engine processes (warns if unset). |
| `contract` | Each engine's version and attestation match `engine_contract` (compares engine versions only when `engine_contract` is unset). |
| `profile` | Each engine has a valid profile measured on its running process. |
| `model` | Each engine serves the model configured in the fleet file. |
| `pace` | The faster of two timed prefills stays within 1.5x the fleet median (when three or more engines respond) and within 1.5x the engine's profile prediction. |
| `tokenize` | Each engine returns an exact token count. |
| `hca` | Each engine sharing a host with a KV peer exposes readable host channel adapter (HCA) port counters when its sidecar publishes them. |
| `produce` | A prefill probe on each engine returns handoff parameters. |
| `consume` | KV transfers across eligible engine pairs produce decoded tokens on the receiving engine. |
| `slo` | Each profiled engine meets `slo.tpot_s` within its measured bounds, and `slo.ttft_s` covers the sum of the first-token deadline, slowest prefill, and `slo.router_overhead_s`. |

If an engine fails `contract`, `model`, or `pace`, or its profile comes from a different engine process, `narwhal-check` skips `hca`, `produce`, and `consume`.

`narwhal-check` finishes with `all gates pass`, `all gates pass, <count> skipped`, or `<count> gate(s) failed, <count> skipped`. It exits with status 1 if any gate fails.

<a id="choose-the-pairs-of-the-consume-gate"></a>

### Select pairs for the consume gate

By default, `consume` probes every directed engine pair allowed by role pins so every engine produces for and consumes from every peer. Pass options to narrow or repeat probes:

- `--ring` tests a single ring of directed pairs where every engine acts once as producer and once as consumer.
- `--repeats N` probes each selected pair `N` times.
- `--no-kv` skips `hca`, `produce`, and `consume`.

Before probing each consumer, `consume` sends one warm-up handoff without enforcing the first-token deadline and logs its latency on a `warm` line. That warm-up absorbs initial decode setup after a restart or role switch and does not affect pass or fail status.

When two engines share a host and their sidecars publish HCA port counters, `consume` confirms that each handoff sent bytes over the producer's HCA. If `--ring` omits a shared-host pair, `narwhal-check` marks that untested shared-host path as skipped.

Run preflight without KV transfers:

```bash
narwhal-check --fleet fleet.json --no-kv
```

## Save directed KV evidence

Pass `--evidence-out <path>` to save full-mesh preflight pair results to a new file. You cannot combine `--evidence-out` with `--ring` or `--no-kv`:

```bash
narwhal-check --fleet fleet.json --evidence-out preflight-evidence.json
```

`narwhal-check` writes each probe result with both engine processes' attested identities before and after the transfer, plus SHA-256 digests of the fleet file and profile store. It sets `status` to `passed` only when every gate runs and passes. It exits with status 1 if any gate fails, if `narwhal-check` skips a gate, or if an eligible pair fails a probe. It also exits with status 1 if the fleet file, profile store, or an engine process changes during the run.

### Verify saved evidence

Pass `--verify-evidence` to check a saved evidence file against the live fleet without sending completion probes:

```bash
narwhal-check --fleet fleet.json --verify-evidence preflight-evidence.json
```

`narwhal-check` compares the evidence file against the fleet file, profile store, `engine_contract`, eligible pairs, and each engine process and attestation. If any input changed since `narwhal-check` wrote the file, it prints a `FAIL` line per mismatch and exits with status 1. When all inputs still match, it prints `directed KV evidence matches the current fleet, profiles, and processes`.

## Calibrate the first-token deadline

`engine.first_token_timeout_s` sets the base [first-token limit](../concepts/kv-handoff.md#first-token-limit) from dispatching a decode leg to receiving its first token. `--calibrate-first-token` measures that handoff latency across every directed engine pair and computes a candidate deadline above the slowest pair.

### Measure every pair

Pass `--calibrate-first-token` with `--input-tokens`, `--observation-timeout-s`, and a new `--calibration-out` path. Set `--observation-timeout-s` above `engine.first_token_timeout_s` and at most `serving.request_timeout_s`. Every input length plus two output tokens must fit within each engine's live context limit:

```bash
narwhal-check --fleet fleet.json --calibrate-first-token \
  --input-tokens 512,4096 --observation-timeout-s 30 \
  --calibration-out first-token-calibration.json
```

One directed pair at one input length forms a calibration group (`n * (n - 1)` pairs per input length across `n` engines). `narwhal-check` sends `--samples` handoffs per group (default 10). It runs the first handoff of each group alone, then runs the remaining handoffs in concurrent rounds across non-overlapping pairs. Runtime increases with fleet size, input lengths, `--samples`, and role-switch time on backends such as SGLang.

For each group, the candidate deadline is the larger of the slowest sample and 1.2 times the 99th percentile, plus 0.5 s. `candidate_deadline_s` is the maximum across all groups. `narwhal-check` prints completed and failed sample counts per group, followed by `candidate deadline: above <seconds>s`.

`narwhal-check` marks the calibration file `complete` when all five conditions hold:

- `--samples` is at least 10.
- Every eligible group in the fleet is measured.
- Every sample of every group succeeds.
- No engine process changes during the run.
- `candidate_deadline_s` stays below `serving.request_timeout_s`.

Otherwise, `narwhal-check` marks the file `incomplete` and exits with status 1. It also exits with status 1 if it cannot restore engine roles.

### Calibrate a running fleet

!!! warning

    The fleet stops serving requests during this procedure.

Use this procedure on manually started engines whose attestations include a launch record:

1. Set `NARWHAL_ROUTER_TOKEN` to the router control token.
2. Start a [whole-wave drain](../operate/restart-engines.md#request-the-wave-drain).
3. Wait until `wave.ready_to_stop` is `true` in `/narwhal/lifecycle`.
4. Restart all engines with the same launch settings.
5. Run calibration with `--router-url <router URL>` pointing at the lease-holding router.
6. [Readmit the wave](../operate/restart-engines.md#readmit-the-wave).

### Set the deadline

Set `engine.first_token_timeout_s` above `candidate_deadline_s` and set `engine.first_token_calibration_path` to the calibration file path. During `narwhal deploy run`, the `fleet-limits` stage sets the deadline to `candidate_deadline_s` plus the configured margin. See [Profiling, calibration and fabric](../reference/configuration/measurement.md).

### Extend an earlier calibration

Pass `--calibration-base <path>` to reuse completed groups whose two engines still match their recorded address, process generation, and start time, and remeasure only the remaining groups. The model, `engine_contract`, `--input-tokens`, and `--samples` must match the base file.

Remeasure only pairs affected by engine restarts since `first-token-calibration.json`:

```bash
narwhal-check --fleet fleet.json --calibrate-first-token \
  --input-tokens 512,4096 --observation-timeout-s 30 \
  --calibration-base first-token-calibration.json \
  --calibration-out first-token-calibration-2.json
```

Pass `--pairs-with IID` to measure only groups that include that engine and leave other groups unmeasured. `narwhal-check` marks the output file `incomplete` so you can pass it as `--calibration-base` in a later run.

<a id="check-the-output-of-split-requests"></a>

## Check split-request output

Pass `--check-output` on vLLM, SGLang, or TensorRT-LLM fleets to confirm responses remain accurate when prefill and decode run on separate engines. Each prompt embeds a random code that the completion must repeat.

Set `engine.first_token_calibration_path` in the fleet file, export `NARWHAL_ROUTER_TOKEN`, and run on the lease-holding router host:

```bash
narwhal-check --fleet fleet.json --check-output \
  --router-url http://127.0.0.1:8000 --journal journal.jsonl
```

1. `narwhal-check` sends 300 baseline prompts directly to a single prefill engine. If any response omits its code, the command reports an invalid run because the model or engine failed without a KV transfer. On SGLang, this step takes several minutes because a prefill engine returns one token per request.
2. `narwhal-check` sends 300 prompts through the router and reads `--journal` to verify two engines served each request without retries. It sends replacement prompts for up to three extra rounds until 300 unretried split requests complete.

`narwhal-check` tests four prompt lengths: one token below a KV block boundary, on the boundary, and one token above it. The fourth length is the maximum that fits the response within the calibrated input length. `narwhal-check` retries on HTTP 429 or HTTP 503. It exits with status 1 if any response omits its code or fewer than 300 unretried split requests complete.

## Check the result

Rerun `narwhal-check --fleet fleet.json` on the updated fleet file to verify `calibration` and `slo` pass.
