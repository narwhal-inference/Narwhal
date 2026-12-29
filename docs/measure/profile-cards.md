---
description: Export redacted narwhal.profile-card files from measured engines, verify sample refits and roofline bounds on CPU, and contribute cards to Narwhal.
type: guide
---

# Exporting and sharing profile cards

A profile card (`.card.json`, schema `narwhal.profile-card`) packages one engine's service curves, handoff timing, hardware metadata, and numeric sweep samples for offline simulation in [`narwhal what-if`](what-if.md). Use `narwhal-profile --export-card` to export a redacted card from a measured store, and `narwhal-profile --verify-card` to validate cards on CPU.

!!! note

    `narwhal-serve` and `narwhal-check` reject `narwhal.profile-card` files. Live routers load `narwhal.profiles` stores whose `generation_digest` binds each profile to an attested engine process. Profile cards omit `generation_digest` and engine IDs and work only with `narwhal what-if`.

For live sweep options, see [Profiling engines](profiling.md) and [`narwhal-profile`](../reference/cli/narwhal-profile.md). For live store schemas, see [Profile and calibration files](../reference/files/profiles.md).

## Prerequisites

- To export a card: a router fleet file, a measured `profiles.json` store from dedicated GPUs, and its `profiles.samples.json` sidecar.
- To verify a card: `narwhal-inference` on CPU and the `.card.json` file (no GPU or fleet file required).

## Export a profile card from a measured engine

1. If you do not already have a measured store and `.samples.json` sidecar, profile an idle engine on dedicated GPUs (see [Profiling engines](profiling.md)):

    ```bash
    narwhal-profile --fleet fleet.json
    ```

    `--export-card` rejects nominal rows, profiles missing a `.samples.json` sidecar, and `--colocated` shared-device rows.

2. Export one engine's profile to `<slug>.card.json`. Replace `<engine>` with the engine ID in `fleet.json` (optional for single-engine stores) and `<slug>` with a lowercase kebab-case name:

    ```bash
    narwhal-profile \
      --fleet fleet.json \
      --only <engine> \
      --gpu-model "NVIDIA B200" \
      --export-card <slug>.card.json
    ```

    Inside a deployment run directory with `discover` evidence, `narwhal-profile` populates GPU model, memory, driver version, tensor-parallel size, and KV bytes per token automatically. Outside a run directory, pass `--model`, `--gpu-model`, `--gpu-memory-gib`, `--driver-version`, or `--kv-bytes-per-token` for fields absent from `fleet.json`.

    Before writing `<slug>.card.json`, `narwhal-profile`:

    - Removes `iid`, `generation_digest`, `generation_evidence`, `limits_path`, raw `decode_intervals`, phase `seconds`, URLs, IP addresses, GPU UUIDs, and credentials.
    - Converts local checkpoint paths in `model` to `<org>/<model>` or `<model>` identifiers (or uses `--model`).
    - Retains only numeric sweep samples (`prefill`, `prefill_queue`, `decode`, `cached_prefill`, and `prefill_share`) and runs all `--verify-card` checks.

    On success, `narwhal-profile` prints `exported profile card to <slug>.card.json` and exits with status `0`.

## Verify a profile card on CPU

Audit a downloaded or contributed card on CPU:

```bash
narwhal-profile --verify-card <slug>.card.json
```

In CI pipelines, pass `--format json` before `--verify-card`. `narwhal-profile` prints `verified profile card <slug>.card.json` and exits with status `0` when all four checks pass:

| Check | Requirement |
| --- | --- |
| Contract and privacy | Validates `narwhal.profile-card` v1 with finite numbers, a public model identifier, and zero URLs, IPs, endpoints, GPU UUIDs, or secrets. |
| Sample refit | Refits prefill, queue, decode, cached-prefix, and slowdown curves from `samples` within `1e-9` of `profile` (`MAPE <= 0.20`). |
| Roofline and memory | Confirms throughput stays within GPU HBM and FLOPs ceilings and `kv_capacity_tokens * kv_bytes_per_token` fits within `tp_size * gpu_memory_gib`. |
| Domain bounds | Confirms prompt, decode concurrency, KV batch, and cached-prefix bounds are ordered, with `decode_max_kv_tokens <= kv_capacity_tokens`. |

## Contribute a profile card to Narwhal

Bundled cards live under [`src/narwhal/simulation/cards/`](https://github.com/narwhal-inference/Narwhal/tree/main/src/narwhal/simulation/cards) and ship inside the `narwhal-inference` wheel.

1. Name the file `<gpu>-tp<tp>-<backend>-<model>-<precision>.card.json` in lowercase kebab-case (for example, `h200-tp2-vllm-qwen3-235b-a22b-fp8.card.json`).
2. Profile an idle engine on dedicated GPUs across at least three `--prefill-lens` values and two `--decode-concurrency` values, then export the card into `src/narwhal/simulation/cards/`.
3. Verify the card and run the bundled catalog test suite on CPU:

    ```bash
    narwhal-profile --verify-card src/narwhal/simulation/cards/<slug>.card.json
    pytest tests/profiling/test_bundled_cards.py
    ```

    `test_bundled_cards.py` checks card verification, wheel and sdist packaging, and the `200 KB` compressed wheel budget across all shipped cards.

4. Confirm `narwhal what-if` lists and simulates the card:

    ```bash
    narwhal what-if --list-cards
    narwhal what-if --card <slug> --shape steady --no-interactive
    ```

5. Open a pull request with the `.card.json` file and include the GPU SKU, driver version, engine image tag, and tensor-parallel size in the pull request description.
