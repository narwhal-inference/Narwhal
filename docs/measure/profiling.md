---
description: Measure engine prefill and decode curves with narwhal-profile, then refit, merge, or copy the resulting profiles.
type: guide
---

# Profiling engines

`narwhal-profile` measures running engines, merges profile stores, refits saved samples, or copies an existing profile to a compatible engine. Only live measurement sends inference load to engines:

| Task | Mode | Sends load | Reads | Writes |
| --- | --- | :---: | --- | --- |
| [Measure running engines](#measure-running-engines) | Default (`--only` selects specific engines) | Yes | Router fleet file | Profile store and `.samples.json` sidecar |
| [Merge profile stores](#merge-profile-stores) | `--merge` | No | Two or more stores with their sidecars | Combined fleet store |
| [Refit the prefill curves](#refit-the-prefill-curves) | `--refit-samples` | No | `.samples.json` sidecar | Updated profile store |
| [Copy a profile to a new engine](#copy-a-profile-to-a-new-engine) | `--copy-from` | No | Store at `profiles.path` with its sidecar, plus the new engine's attestation and KV capacity | Store containing the new engine's profile |

`narwhal deploy run` runs `narwhal-profile` during the `profile` stage. Run `narwhal-profile` directly to reprofile modified engines or profile a manually deployed fleet. To export redacted `.card.json` files for offline CPU simulation, see [Exporting and sharing profile cards](profile-cards.md).

For router cost-model details, see [Profiles and cost models](../concepts/profiles.md). For all CLI flags, see [`narwhal-profile`](../reference/cli/narwhal-profile.md).

## Prerequisites

- A [router fleet file](../reference/configuration/router-fleet-file.md) listing the engines (see [Running a router with existing engines](../deploy/manual.md)).
- Running, healthy engines when running a sweep (all profiled engines must be idle) or when copying to a new engine. Copy requires the new engine and its attestation sidecar, and does not contact the source engine.
- On SSH hosts, run commands inside `narwhal deploy shell --role router`. The router loads `runs/deploy/<run id>/stages/fleet-limits/attempt-<n>/fleet.json` (which sets `profiles.path`), and the profiling limits file is `runs/deployment/profiling-limits.json`.

## Measure running engines

### Profile every engine

Profile every engine listed in the fleet file:

```bash
narwhal-profile --fleet fleet.json
```

For each engine, `narwhal-profile` checks health, queries the live context limit, and skips points above that limit. It measures cold and cached-prefix prefill latencies, concurrent prompt bursts at one or two short lengths, and decode token intervals across input lengths and concurrencies. It then fits one profile per engine.

`narwhal-profile` measures engines on dedicated devices concurrently in separate processes so reading one token stream does not skew another engine's timing. It measures engines that share devices sequentially.

By default, `narwhal-profile` writes profiles to `profiles.path` (`runs/profiles.json` if unset) and raw samples to the matching `.samples.json` sidecar. It fails if either file already exists unless you pass `--out <path>` or `--overwrite`.

`narwhal-profile` prints each engine's fitted TTFT and TPOT coefficients, decode fit error, and phase durations (also recorded under `seconds` in `.samples.json`), ending with `wrote <count> profile(s) to <path>`. It exits with status 1 if any engine fails its health check or if it rejects a fit. See [Profile and calibration files](../reference/files/profiles.md).

`narwhal-profile` rejects a decode fit when training-sample MAPE exceeds `profiles.max_decode_fit_mape` or cross-validation MAPE exceeds `profiles.max_decode_cv_mape` in the fleet file ([`spec.profiles`](../reference/configuration/measurement.md#specprofiles) in `NarwhalFleet`). Both limits are fractions (`0.05` means 5%).

`narwhal-profile` retries a rejected fit up to twice when both conditions hold:

- Both MAPE values are at most twice their configured limits.
- The sweep covers more than one request count and more than one KV token count.

Each retry reruns only the decode sweep and prefill-share measurement while reusing cold- and cached-prefill samples. If the engine's process generation changed, `narwhal-profile` reruns the full sweep. `narwhal-profile` keeps the first passing fit and records failed attempts in `rejected_measurements`. When retry conditions do not hold, `narwhal-profile` stops immediately and records the error beside the engine's samples.

To retry after a failure, rerun `narwhal deploy run` (which resumes at `profile`) or pass `--overwrite` to `narwhal-profile`.

### Change the sweep

Pass comma-separated lists to customize sweep points:

| Option | Sets |
| --- | --- |
| `--prefill-lens` | Input token counts for the prefill sweep |
| `--decode-input-lens` | Input token counts for the decode sweep |
| `--decode-concurrency` | Simultaneous decode stream counts |

Pass `--decode-repeats` to set measurements per decode point (default 3). During deployment, `spec.profiling.decodeRepeats` overrides this value. When unset, `narwhal deploy run` uses 1 repeat on SGLang and 3 on other backends. In SGLang tests, 1-repeat and 3-repeat fits differed by at most 0.004, while fewer than 3 repeats on vLLM and TensorRT-LLM exceeded `profiles.max_decode_fit_mape`.

After dropping points above an engine's live context limit, the sweep requires at least three prefill lengths and two decode input lengths. Pass shorter lengths for short-context models:

```bash
narwhal-profile --fleet fleet.json --prefill-lens 256,512,1024,2048 --decode-input-lens 512,1024
```

Pass `--limits` to supply a profiling limits file containing each engine's `max_num_seqs` (see [Profile and calibration files](../reference/files/profiles.md)). `narwhal-profile` drops concurrency points above `max_num_seqs` and adds `max_num_seqs` itself.

Each decode point requires at least twice as many token intervals as active streams, measured while all streams decode concurrently. If a point captures fewer intervals, `narwhal-profile` retries up to three times with longer outputs so all streams overlap. If overlapping all streams requires more output tokens than fit, `narwhal-profile` drops the point and records it under `decode_skipped` in `.samples.json` in two cases:

- The overlap fits the context limit, but exceeds the KV cache.
- The overlap exceeds the context limit, and `--limits` confirms the point is within `max_num_seqs`.

`narwhal-profile` also drops any decode input length left with fewer than two concurrency points, and stops if fewer than two decode input lengths remain.

`narwhal-profile` fails with `insufficient complete-cohort intervals` on any other point with too few concurrent intervals. That includes streams that never overlap, unreadable join or leave timestamps, and overlap past the context limit without `--limits`. When zero intervals had all streams active together, such as a point above `max_num_seqs` without `--limits` (unless skipped for KV cache capacity), `narwhal-profile` suggests `--limits`.

### Reprofile selected engines

Pass `--only <engine>` (repeatable) to sweep specific engines, and write to a separate path so you preserve `profiles.path`:

```bash
narwhal-profile --fleet fleet.json --only n3 --out profiles-n3.json
```

Combining `--only` with `--overwrite` writes a partial store containing only the selected engines. Keep your full store so you can [merge](#merge-profile-stores) the partial store into it.

On backends that run prefill and decode concurrently (such as SGLang), `narwhal-profile` pairs each engine with a peer, switches both roles, and restores them afterward. On these backends, `--only` requires either `--router-url` or `--no-router`:

- Pass `--router-url <url>` (with `NARWHAL_ROUTER_TOKEN` set) to query `/narwhal/engines` and `/narwhal/lifecycle` on the lease-holding router. `narwhal-profile` fails unless every selected engine and peer is drained or outside the fleet, so [drain them first](../operate/drain.md).
- Pass `--no-router` when no router is serving the fleet.

Profile one drained engine on a live fleet:

```bash
narwhal-profile --fleet fleet.json --only n3 --out profiles-n3.json --router-url http://127.0.0.1:8000
```

## Work with saved profiles and samples

### Merge profile stores

Pass `--merge` two or more times to combine measured stores into one fleet store. Each input store must sit beside its `.samples.json` sidecar. Later `--merge` arguments override earlier profiles for the same engine, and `narwhal-profile` drops engines absent from the fleet file.

Replace `n3` in an existing full store:

```bash
narwhal-profile --fleet fleet.json --merge profiles.json --merge profiles-n3.json --out profiles-merged.json
```

`narwhal-profile` fails if the merged result does not cover every engine in the fleet file. Update `profiles.path` to point to the merged store afterward.

### Refit the prefill curves

Pass `--refit-samples` to refit prefill curves offline from a `.samples.json` sidecar while preserving existing decode fits. `narwhal-profile` refits `ttft_queue_b` and `ttft_queue_c` from saved burst samples, or omits them when burst samples are absent and the cold curve changed. The sidecar must cover every engine in the fleet file, and `--out` must specify a new path:

```bash
narwhal-profile --fleet fleet.json --refit-samples profiles.samples.json --out profiles-refit.json
```

`narwhal-profile` prints each engine's prefill fit error.

### Copy a profile to a new engine

Pass `--copy-from <source>` with `--only <target>` to reuse a measured profile for a new engine configured with identical launch settings:

```bash
narwhal-profile --fleet fleet.json --copy-from n1 --only n5 --out profiles-n5.json
```

`narwhal-profile` queries the new engine's attestation and KV capacity and refuses the copy unless every condition holds:

- The fleet file defines a complete `engine_contract`.
- The store at `profiles.path` contains a measured profile for the source engine (not measured in a shared-device group) and none for the new engine.
- Both engines attest the same `engine_contract`, launch settings, and model files.
- The new engine reports the same KV capacity recorded in the source profile.

Merge the output into the full store as shown in [Merge profile stores](#merge-profile-stores).

A copied profile uses the source engine's measured curves instead of sweeping the new engine directly. Across eight identical engines (matching hardware, images, and launch settings), single-request decode intervals varied by up to 15%. Largest-cohort decode intervals varied by up to 5%, and 512-token TTFT predictions varied by up to 23%.

## Check the profiles

Run `narwhal-check` against the fleet file to verify the `profile` gate passes for every running engine process. See [Running preflight and calibration](preflight.md).
