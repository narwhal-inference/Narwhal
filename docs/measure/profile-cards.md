---
description: Export redacted narwhal.profile-card files from measured engines, verify sample refits and roofline bounds on CPU, and contribute cards to Narwhal.
type: guide
---

# Exporting and sharing profile cards

A profile card (`.card.json`, schema `narwhal.profile-card`) packages one engine's measured service curves, KV handoff timing, hardware metadata, and sanitized raw samples for offline CPU simulation in [`narwhal what-if`](what-if.md). Use `narwhal-profile --export-card` to share reproducible performance curves without exposing private hostnames, IP addresses, paths, or process digests, and `narwhal-profile --verify-card` to check any card on CPU.

!!! note

    `narwhal-serve` and `narwhal-check` reject `narwhal.profile-card` files. Live routers load `narwhal.profiles` stores whose `generation_digest` binds each row to an attested running engine process. Profile cards strip `generation_digest` and engine IDs and apply only to offline simulation.

For live profiling sweep options, see [Profiling engines](profiling.md) and [`narwhal-profile`](../reference/cli/narwhal-profile.md). For the live store schema, see [Profile and calibration files](../reference/files/profiles.md).

## Prerequisites

- **To export a card:** A router fleet file, a measured non-colocated `profiles.json` store, and its matching `profiles.samples.json` sidecar from `narwhal-profile` or the `profile` stage of `narwhal deploy run`.
- **To verify a card:** `narwhal-inference` installed on any CPU machine and the `.card.json` file. No GPU, fleet file, or running engine is needed.

## Export a profile card from a measured engine

1. Measure an idle engine on dedicated GPUs if you do not already have a profile store and sample sidecar:

    ```bash
    narwhal-profile --fleet fleet.json
    ```

    `--export-card` refuses nominal rows, profiles missing a `.samples.json` sidecar, and `--colocated` shared-device rows.

2. Export one engine's profile and samples into a `.card.json` file. Substitute `<engine>` with the engine ID in `fleet.json` (you can omit `--only` when the store has a single engine) and `<slug>` with a lowercase kebab-case name:

    ```bash
    narwhal-profile \
      --fleet fleet.json \
      --only <engine> \
      --gpu-model "NVIDIA B200" \
      --export-card <slug>.card.json
    ```

    When `fleet.json` sits inside a deployment run directory with `discover` evidence, `narwhal-profile` reads the GPU model, memory capacity, driver version, tensor-parallel size, and KV bytes per token automatically. Outside a deployment run directory, pass `--gpu-model`, `--gpu-memory-gib`, `--driver-version`, or `--kv-bytes-per-token` to record hardware fields that `fleet.json` omits.

    During export, `narwhal-profile` performs three steps before writing `<slug>.card.json`:

    - Strips `iid`, `generation_digest`, `generation_evidence`, `limits_path`, raw `decode_intervals`, phase wall-clock `seconds`, URLs, IPv4 and IPv6 addresses, GPU UUIDs, credentials, and local filesystem checkpoint paths (normalizing model paths to `<org>/<model>` or `<model>` identifiers).
    - Keeps only the numeric sweep samples (`prefill`, `prefill_queue`, `decode`, `cached_prefill`, and `prefill_share`) needed to refit every coefficient deterministically.
    - Runs full `--verify-card` validation on the assembled document and exits with status `2` if any privacy, refit, or roofline check fails.

    On success, the command prints `exported profile card to <slug>.card.json` and exits with status `0`.

## Verify a profile card on CPU

Run `narwhal-profile --verify-card` to audit a card downloaded from a colleague or submitted in a pull request:

```bash
narwhal-profile --verify-card <slug>.card.json
```

Pass `--format json` before `--verify-card` when validating cards in CI pipelines. The command prints `verified profile card <slug>.card.json` and exits with status `0` only when all four checks pass:

1. **Contract and privacy scan:** The document matches `narwhal.profile-card` version `1`, contains only finite numbers and allowed keys, uses a public `<org>/<model>` or `<model>` identifier rather than a filesystem path, and contains zero URLs, IP addresses, `host:port` endpoints, GPU UUIDs, private keys, or credential tokens.
2. **Deterministic sample refit:** Refitting cold prefill, burst queue overhead, decode plane, cached-prefix prefill, and prefill-share slowdown directly from `samples` reproduces every coefficient in `profile` within `1e-9`, with `decode_fit_mape` and `decode_cv_mape` at or below `0.20`.
3. **Hardware roofline and memory bounds:** On recognized GPU SKUs (`B200`, `GB200`, `H200`, `GH200`, `H100`, `A100`, `L40S`, and `MI300X`), measured decode step bandwidth and prefill throughput stay within physical HBM bandwidth and peak FLOPs ceilings across `tp_size` GPUs. When `kv_bytes_per_token` is recorded, `kv_capacity_tokens * kv_bytes_per_token` must also fit inside `tp_size * gpu_memory_gib`.
4. **Domain consistency:** Prompt, decode concurrency, KV batch, and cached-prefix `min` and `max` bounds are ordered and non-empty, and `decode_max_kv_tokens` does not exceed `kv_capacity_tokens`.

## Contribute a profile card to Narwhal

Bundled cards live under [`src/narwhal/simulation/cards/`](https://github.com/narwhal-inference/Narwhal/tree/main/src/narwhal/simulation/cards) and ship inside the `narwhal-inference` wheel so operators can evaluate hardware and models offline immediately after installation.

1. Name the file `<gpu>-tp<tp>-<backend>-<model>-<precision>.card.json` using lowercase ASCII letters, digits, and hyphens, such as `h200-tp2-vllm-qwen3-235b-a22b-fp8.card.json`.
2. Measure an idle engine on dedicated GPUs with at least three distinct `--prefill-lens` values and two `--decode-concurrency` values, then export the card directly into `src/narwhal/simulation/cards/`.
3. Verify the card and run the bundled catalog test suite on CPU:

    ```bash
    narwhal-profile --verify-card src/narwhal/simulation/cards/<slug>.card.json
    pytest tests/profiling/test_bundled_cards.py
    ```

    `test_bundled_cards.py` verifies sample refits, privacy invariants, wheel and sdist packaging, and the `200 KB` catalog budget across all shipped cards.

4. Confirm that `narwhal what-if` lists and replays your new card cleanly:

    ```bash
    narwhal what-if --list-cards
    narwhal what-if --card <slug> --shape steady --no-interactive
    ```

5. Open a pull request adding the `.card.json` file and include the GPU SKU, driver version, engine container image tag, and tensor-parallel size in the pull request description.
