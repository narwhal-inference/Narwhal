---
description: Measure engine prefill and decode curves with narwhal-profile, then refit, merge, or copy the resulting profiles.
type: guide
---

# Profiling engines

`narwhal-profile` can measure running engines, merge existing profile stores, refit saved samples or copy a profile to a compatible engine. Only measuring sends load to the engines:

| Task | Mode | Sends load | Reads | Writes |
| --- | --- | :---: | --- | --- |
| [Measure running engines](#measure-running-engines) | None. `--only` selects a subset of engines | Yes | The fleet file | A profile store and its sample sidecar |
| [Merge profile stores](#merge-profile-stores) | `--merge` | No | One or more stores with their sidecars | A new store that covers the fleet |
| [Refit the prefill curves](#refit-the-prefill-curves) | `--refit-samples` | No | A sample sidecar | A new store |
| [Copy a profile to a new engine](#copy-a-profile-to-a-new-engine) | `--copy-from` | No | The store at `profiles.path` with its sidecar, and the new engine's attestation and KV capacity | A store containing the new engine's profile |

The `profile` stage of `narwhal deploy run` runs the same command. Use this guide to reprofile after an engine changes or to profile a manually deployed fleet.

For how the router uses a profile, see [Profiles and cost models](../concepts/profiles.md). For the complete option reference, see [`narwhal-profile`](../reference/cli/narwhal-profile.md).

## Prerequisites

- A [router fleet file](../reference/configuration/router-fleet-file.md) that lists the engines. [Running a router with existing engines](../deploy/manual.md) shows how to write one.
- For a sweep, all engines in the fleet file must be running and passing health checks, and the profiled engines must be idle because the sweep sends load to them.
- For a merge or refit, the saved stores and sample sidecars. Neither contacts an engine.
- On SSH hosts, run commands inside `narwhal deploy shell --role router`. The router loads `runs/deploy/<run id>/stages/fleet-limits/attempt-<n>/fleet.json`, whose `profiles.path` points to the deployment's profile store. The limits file is `runs/deployment/profiling-limits.json`.
- For a copy, the store at `profiles.path` with its sample sidecar, plus the new engine running with its attestation sidecar. The source engine isn't contacted.

## Measure running engines

### Profile every engine

This command profiles all engines listed in the fleet file:

```bash
narwhal-profile --fleet fleet.json
```

For each engine, the command checks health, reads the context limit, and skips points above it. It then measures cold prefill latency across input lengths, concurrent prompt bursts at one or two short lengths, decode token intervals across input lengths and concurrencies, and cached-prefix prefill latency, and fits one profile.

Engines on dedicated devices are profiled concurrently in separate processes so reading one engine's token stream doesn't skew another's timing. Engines sharing devices are profiled sequentially.

By default, profiles go to `profiles.path`, or `runs/profiles.json` if unset, and raw samples go to the matching `.samples.json` sidecar. The command errors if either file already exists. Pass `--out` to choose a new path, or `--overwrite` to replace both files.

For each engine, the command prints the fitted TTFT and TPOT coefficients, decode fit error, and measurement phase durations. It finishes with `wrote <count> profile(s) to <path>`. It exits with status 1 when an engine fails its health check or when a fit is rejected. The sample sidecar records the phase durations in each engine's `seconds` field. See [Profile and calibration files](../reference/files/profiles.md).

The command rejects a decode fit when its training-sample MAPE exceeds `profiles.max_decode_fit_mape` or its cross-validation MAPE exceeds `profiles.max_decode_cv_mape` in the fleet file. Both limits are fractions: `0.05` means 5%. A NarwhalFleet file sets them in [`spec.profiles`](../reference/configuration/measurement.md#specprofiles).

If both errors stay at or below twice their limits and the sweep covers more than one request count and more than one KV token count, the command retries up to twice. Each retry reruns only the decode sweep and prefill-share measurement, reusing cold- and cached-prefill samples as long as the engine's process generation is unchanged (otherwise it reruns the full sweep). It keeps the first passing measurement and logs rejected attempts in `rejected_measurements`. Any other rejection fails immediately, recording the error next to the failed engine's samples.

After a rejected fit in a deployment, run `narwhal deploy run` again, which resumes at the `profile` stage. With `narwhal-profile`, pass `--overwrite`.

### Change the sweep

These options set the sweep points. Each takes a comma-separated list:

| Option | Sets |
| --- | --- |
| `--prefill-lens` | Input token counts for the prefill sweep |
| `--decode-input-lens` | Input token counts for the decode sweep |
| `--decode-concurrency` | Simultaneous decode stream counts |

`--decode-repeats` sets measurements per decode point (default 3). During deployment, `spec.profiling.decodeRepeats` overrides it. When unset, deployment uses 1 repeat on SGLang and 3 on other backends. In the SGLang comparison, one-repeat and three-repeat fits differed by at most 0.004. On vLLM and TensorRT-LLM, fewer than three repeats exceeded `profiles.max_decode_fit_mape`.

After dropping points above an engine's live context limit, the sweep needs at least three prefill lengths and two decode input lengths. For a short-context model, pass smaller lengths:

```bash
narwhal-profile --fleet fleet.json --prefill-lens 256,512,1024,2048 --decode-input-lens 512,1024
```

Each decode point needs twice as many token intervals as it has streams, timed while all of its streams decode together. When a point has fewer, the sweep measures it again with outputs long enough for its streams to overlap, up to three times. If its streams would overlap only after more output tokens than fit, the sweep drops the point and lists it in `decode_skipped` of the sample sidecar in these cases:

- The overlap fits the context but not the KV cache.
- The overlap exceeds the context, and the point is within the engine's sequence limit from `--limits`.

The sweep also drops an input length left with fewer than two points, and stops when fewer than two input lengths remain.

For any other point from `--decode-concurrency` or `--limits` with too few intervals, the sweep stops with `insufficient complete-cohort intervals`. This covers points whose streams never overlap, points with unreadable join and leave times, or points overlapping past context without a known sequence limit. If zero intervals had all streams decoding together, the sweep hints to pass `--limits`.

`--limits` supplies a profiling limits file containing each engine's `max_num_seqs`. The sweep drops concurrency points above that limit and adds the limit itself. Without `--limits`, a point above an engine's `max_num_seqs` can never run all streams together, so the sweep fails with the `--limits` hint unless overlap fits context but not the KV cache. See [Profile and calibration files](../reference/files/profiles.md).

### Reprofile selected engines

`--only` selects which engines to sweep (repeat it for multiple engines). Because `profiles.path` already exists, write to a separate path:

```bash
narwhal-profile --fleet fleet.json --only n3 --out profiles-n3.json
```

Using `--only` with `--overwrite` writes a partial store containing only the selected engines. Keep the full store so you can [merge](#merge-profile-stores) the partial store back in.

On connectors that run prefill and decode concurrently (such as SGLang), the sweep pairs each engine with a peer, switches both roles, and restores them afterward. Running `--only` on such a fleet requires one of these options:

- **`--router-url URL`**: Reads `/narwhal/engines` and `/narwhal/lifecycle` from the lease-holding router using `NARWHAL_ROUTER_TOKEN`. Fails unless the selected engines and their peers are drained or outside the fleet. Drain them first (see [Draining and readmitting engines](../operate/drain.md)).
- **`--no-router`**: Declares that no router is serving this fleet.

This command profiles one drained engine of a running fleet:

```bash
narwhal-profile --fleet fleet.json --only n3 --out profiles-n3.json --router-url http://127.0.0.1:8000
```

## Work with saved profiles and samples

These modes skip the sweep. Merge and refit read only local files, while copy reads the new engine's attestation and KV capacity.

### Merge profile stores

`--merge` combines measured stores into a new store covering the fleet. Each input store must sit beside its sample sidecar. Later stores override earlier profiles for the same engine, and engines outside the fleet file are dropped.

This command replaces `n3` in the full store:

```bash
narwhal-profile --fleet fleet.json --merge profiles.json --merge profiles-n3.json --out profiles-merged.json
```

The command fails if the combined stores don't cover every engine in the fleet file. Point `profiles.path` at the merged store afterward.

### Refit the prefill curves

`--refit-samples` refits prefill curves offline from a saved sample sidecar while keeping existing decode fits. It refits `ttft_queue_b` and `ttft_queue_c` from saved bursts, or omits them if the sidecar omits burst samples and the cold curve changed. The sidecar must cover every engine in the fleet file, and `--out` must be a new path:

```bash
narwhal-profile --fleet fleet.json --refit-samples profiles.samples.json --out profiles-refit.json
```

The command prints each engine's prefill fit error.

### Copy a profile to a new engine

`--copy-from` copies a measured profile to the engine selected by `--only` without running a sweep. Use it when adding an engine with the same launch settings as an already-profiled one.

```bash
narwhal-profile --fleet fleet.json --copy-from n1 --only n5 --out profiles-n5.json
```

The command reads the new engine's attestation and KV capacity and refuses the copy unless all of these hold:

- The fleet file defines a complete `engine_contract`.
- The store at `profiles.path` contains a measured profile for the source engine and not for the new engine.
- The source profile wasn't measured in a shared-device group.
- Both engines attest the same engine contract, launch settings, and model files.
- The new engine reports the same KV capacity recorded in the source profile.

Merge the copy into the full store as in [Merge profile stores](#merge-profile-stores).

A copied profile predicts performance from the source engine's measurements, whereas deployment profiles each engine individually. In eight-engine tests with matching hardware, images, and launch settings, predicted decode intervals varied by up to 15% at one active request and 5% at the largest tested cohort. Predicted first-token times for a 512-token prompt varied by up to 23%.

## Check the profiles

Run preflight on the fleet file. Its `profile` gate checks that each engine has a valid profile measured on its currently running process. See [Running preflight and calibration](preflight.md).
