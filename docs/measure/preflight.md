---
description: Run preflight gates with narwhal-check, save and verify directed KV evidence, calibrate the first-token deadline, and check split-request output.
type: guide
---

# Running preflight and calibration

`narwhal-check` supports preflight checks, directed KV transfer evidence collection, first-token calibration, and output checks. All four operations require a router fleet file and running engines:

| Operation | Options besides `--fleet` | Result | Rerun when |
| --- | --- | --- | --- |
| [Preflight](#run-preflight) | None. Reads the profile store at `profiles.path` | One line per check and the exit status | A router is about to start, or the fleet file, profiles, or an engine changed |
| [Directed KV evidence](#save-directed-kv-evidence) | `--evidence-out` with a new path. Needs `engine_contract` and attestation sidecars | Evidence file | `--verify-evidence` fails after a change to the fleet file, profile store, engine contract, eligible pairs, an engine process, or its attestation |
| [First-token calibration](#calibrate-the-first-token-deadline) | `--calibrate-first-token`, `--input-tokens`, `--observation-timeout-s`, and `--calibration-out` with a new path | Calibration file with `candidate_deadline_s` | An engine restarts or joins. Use `--calibration-base` to remeasure only affected groups |
| [Output check](#check-the-output-of-split-requests) | `--check-output`, `--router-url`, and `--journal` | One line per step and the exit status | The engine image, model, or KV transport changed |

The `calibrate` and `preflight` stages of `narwhal deploy run` run `narwhal-check`. The `trial` stage runs `narwhal.deployment.load_trial`, then calls `narwhal-check --ring` and `narwhal-check --check-output` at the end. Use these commands to repeat checks, recalibrate after an engine restart, or validate a manually deployed fleet.

For the complete option and gate reference, see [`narwhal-check`](../reference/cli/narwhal-check.md). For the files the command writes, see [Profile and calibration files](../reference/files/profiles.md) and [Attestation and fabric evidence](../reference/files/evidence.md).

## Prerequisites

- A [router fleet file](../reference/configuration/router-fleet-file.md) that lists the engines. `narwhal-check --print-example-config` prints an annotated example.
- All engines listed in the fleet file must be running.
- A profile store at `profiles.path`, from [Profiling engines](profiling.md).
- For directed KV evidence, an `engine_contract` in the fleet file and an attestation sidecar for each engine.
- Stop client traffic before running preflight or calibration. Both send their own requests and switch engine roles on backends where engines track their own role. The command restores roles when it exits.

## Run preflight

```bash
narwhal-check --fleet fleet.json
```

The command prints the fleet size, model, and SLO targets, then a heading per gate with one line per check. Each line starts with `ok`, `FAIL`, `SKIP`, or `WARN`. Gates run in this order:

| Gate | Checks |
| --- | --- |
| `reach` | Each engine's health route returns HTTP 200. |
| `calibration` | The calibration file at `engine.first_token_calibration_path` applies to the configured fleet and running engine processes. Warns if unset. |
| `contract` | Each engine's version and attestation match `engine_contract`. Without `engine_contract`, compares engine versions only. |
| `profile` | Each engine has a valid profile measured on its currently running process. |
| `model` | Each engine serves the fleet file's model. |
| `pace` | The faster of two timed prefills stays within 1.5 times the fleet median (when three or more engines respond) and within 1.5 times the engine's own profile prediction. |
| `tokenize` | Each engine returns an exact token count. |
| `hca` | Each engine with a sidecar publishing host channel adapter (HCA) port counters exposes readable counters when sharing a host with a KV peer. |
| `produce` | A prefill probe on each engine returns handoff parameters. |
| `consume` | KV transfers between eligible engine pairs produce decoded output tokens on the receiving engine. |
| `slo` | Each profiled engine meets `slo.tpot_s` at its measured bounds, and the first-token deadline, slowest prefill, and `slo.router_overhead_s` together fit within `slo.ttft_s`. |

If an engine fails `contract`, `model`, or `pace`, or has a profile from a different engine process, `narwhal-check` skips `hca`, `produce`, and `consume`.

The last line reads `all gates pass`, `all gates pass, <count> skipped`, or `<count> gate(s) failed, <count> skipped`. Exit status is 1 if any gate fails.

### Choose the pairs of the consume gate

By default, `consume` probes every directed engine pair allowed by role pins, so each engine both produces for and consumes from every other. These options narrow or repeat the probes:

- **`--ring`**: Tests a ring of directed pairs where every engine acts as both producer and consumer.
- **`--repeats N`**: Probes each pair `N` times.
- **`--no-kv`**: Skips `hca`, `produce`, and `consume`.

Before probing each consumer, `consume` sends one warm-up handoff without enforcing the first-token deadline and logs its first-token time on a `warm` line. Because the deadline reflects warm engines, the first handoff after a restart or role switch to decode can take longer. Warm-up results don't affect the gate.

For engines sharing a host whose sidecars publish HCA port counters, `consume` also verifies that each handoff sent bytes over the producer's HCA. A ring can omit such a pair, in which case the command reports the untested shared-host transfer path as skipped.

This command checks the engines without a KV transfer:

```bash
narwhal-check --fleet fleet.json --no-kv
```

## Save directed KV evidence

`--evidence-out` writes the pair results of a full-mesh preflight to a new file. It cannot be combined with `--ring` or `--no-kv`.

```bash
narwhal-check --fleet fleet.json --evidence-out preflight-evidence.json
```

The file records each probe with both engine processes' attested identities before and after, plus SHA-256 digests of the fleet file and profile store. Its `status` is `passed` only when zero gates fail or are skipped. The command exits with status 1 if any gate is skipped, an eligible pair didn't pass a probe, or the fleet file, profile store, or an engine process changed during the run.

### Verify saved evidence

`--verify-evidence` checks a saved evidence file against the current fleet without sending completion requests.

```bash
narwhal-check --fleet fleet.json --verify-evidence preflight-evidence.json
```

It reports a problem if the fleet file, profile store, engine contract, eligible pairs, or any engine process or attestation changed after the evidence was written. Each problem prints on a `FAIL` line with exit status 1. When everything still matches, it prints `directed KV evidence matches the current fleet, profiles, and processes`.

## Calibrate the first-token deadline

`engine.first_token_timeout_s` sets the base [first-token limit](../concepts/kv-handoff.md#first-token-limit) from dispatching a decode leg to receiving its first token. Calibration measures that latency across every directed engine pair and proposes a deadline above the slowest pair.

### Measure every pair

`--calibrate-first-token` requires input lengths, an observation timeout, and a new output path. Set `--observation-timeout-s` above `engine.first_token_timeout_s` and at most `serving.request_timeout_s`. Each input length plus two output tokens must fit every engine's live context limit.

```bash
narwhal-check --fleet fleet.json --calibrate-first-token \
  --input-tokens 512,4096 --observation-timeout-s 30 \
  --calibration-out first-token-calibration.json
```

A group is one directed pair at one input length. The command sends `--samples` handoffs for each group, 10 by default. It runs the first handoff of each group alone, then runs the others in rounds in which several pairs transfer at the same time.

Calibration takes longer as you add groups or increase `--samples`. Solo handoffs run one group at a time, and each additional sample requires another set of rounds. At each input length, a fleet of n engines has n(n - 1) directed engine pairs. Backends such as SGLang also spend time switching engine roles between rounds.

For each group, the candidate deadline is the larger of the slowest sample and 1.2 times the 99th percentile, plus 0.5 s. `candidate_deadline_s` takes the largest group candidate. The command prints each group's completed and failed sample counts, then `candidate deadline: above <seconds>s`.

Calibration is `complete` when `--samples` is at least 10, every sample of every group completed, every group was measured, no engine process changed during the run, and the candidate is below `serving.request_timeout_s`. Otherwise the file is marked `incomplete` and the command exits with status 1. It also exits with status 1 if it can't restore engine roles.

### Calibrate a running fleet

!!! warning

    The fleet stops serving requests during this procedure.

This procedure applies to manually started engines with a launch record in each attestation.

1. Set `NARWHAL_ROUTER_TOKEN` to the router control token.
2. Start a [whole-wave drain](../operate/restart-engines.md#request-the-wave-drain).
3. Wait until `wave.ready_to_stop` is `true` in `/narwhal/lifecycle`.
4. Restart all engines with the same launch settings.
5. Run calibration with `--router-url <router URL>`, pointing at the lease-holding router.
6. [Readmit the wave](../operate/restart-engines.md#readmit-the-wave).

### Set the deadline

Set `engine.first_token_timeout_s` above the candidate and point `engine.first_token_calibration_path` at the calibration file. In a deployment, the `fleet-limits` stage sets the deadline to the candidate plus the fleet file's margin. See [Profiling, calibration and fabric](../reference/configuration/measurement.md).

### Extend an earlier calibration

Pass an earlier calibration file with `--calibration-base`. `narwhal-check` reuses every complete group whose two engines still match their recorded address, process generation, and start time, then measures the rest. The model, engine contract, `--input-tokens`, and `--samples` must match the base file.

This command remeasures only the groups for engines restarted since `first-token-calibration.json` was written:

```bash
narwhal-check --fleet fleet.json --calibrate-first-token \
  --input-tokens 512,4096 --observation-timeout-s 30 \
  --calibration-base first-token-calibration.json \
  --calibration-out first-token-calibration-2.json
```

`--pairs-with IID` measures only groups that include that engine and leaves the remaining groups unmeasured. The resulting file is `incomplete`, ready to be passed as `--calibration-base` to a follow-up run.

## Check the output of split requests

Use `--check-output` to verify that responses stay accurate when prefill and decode run on different engines. Each prompt embeds a random code that the response must repeat. Supported on vLLM, SGLang, and TensorRT-LLM.

Set `engine.first_token_calibration_path` in the fleet file, export the router control token in `NARWHAL_ROUTER_TOKEN`, and run the command on the lease-holding router's host:

```bash
narwhal-check --fleet fleet.json --check-output \
  --router-url http://127.0.0.1:8000 --journal journal.jsonl
```

1. `narwhal-check` sends 300 prompts to a single prefill engine. If any response omits its code, it reports an invalid run because the model or engine failed even without a KV transfer. On SGLang, this step can take several minutes because a prefill engine returns one token per request.
2. Next, it sends 300 prompts through the router and reads the journal to check which engines served each request. Only unretried requests split across two engines count. It replaces any others with new prompts for up to three more rounds.

Prompts use four lengths: one token below a KV block boundary, on the boundary, one token above it, and the longest length that leaves room for the response within the calibrated length. `narwhal-check` retries on HTTP 429 or HTTP 503, and exits with status 1 if any response omits its code or fewer than 300 split requests count.

## Check the result

Run preflight again with the calibrated fleet file. The `calibration` gate prints the candidate and deadline, and `slo` checks the sum of the deadline, slowest prefill, and router overhead against `slo.ttft_s`.
