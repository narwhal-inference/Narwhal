---
description: Export redacted narwhal.profile-card files from measured engines, verify sample refits and roofline bounds on CPU, and contribute cards to Narwhal.
type: guide
---

# Exporting and sharing profile cards

A profile card (`.card.json`, schema `narwhal.profile-card`) packages an engine's service curves, handoff timing, hardware metadata, and sanitized samples for [`narwhal what-if`](what-if.md). Run `narwhal-profile --export-card` to export curves without private hostnames, IPs, paths, or digests, and `narwhal-profile --verify-card` to validate cards on CPU.

!!! note

    `narwhal-serve` and `narwhal-check` reject `narwhal.profile-card` files. Live routers load `narwhal.profiles` stores whose `generation_digest` binds each row to an attested running engine process. Profile cards strip `generation_digest` and engine IDs and apply only to offline simulation.

For live profiling sweep options, see [Profiling engines](profiling.md) and [`narwhal-profile`](../reference/cli/narwhal-profile.md). For the live store schema, see [Profile and calibration files](../reference/files/profiles.md).

## Prerequisites

- Exporting a card requires a router fleet file, a measured non-colocated `profiles.json` store, and its `profiles.samples.json` sidecar.
- Verifying a card requires only `narwhal-inference` on CPU and the `.card.json` file, with no GPU or fleet file.

## Export a profile card from a measured engine

1. Measure an idle engine on dedicated GPUs if you do not already have a profile store and sample sidecar:

    ```bash
    narwhal-profile --fleet fleet.json
    ```

    `--export-card` refuses nominal rows, profiles missing a `.samples.json` sidecar, and `--colocated` shared-device rows.

2. Export one engine's profile into a `.card.json` file. Substitute `<engine>` with the engine ID in `fleet.json` (optional for single-engine stores) and `<slug>` with a lowercase kebab-case name:

    ```bash
    narwhal-profile \
      --fleet fleet.json \
      --only <engine> \
      --gpu-model "NVIDIA B200" \
      --export-card <slug>.card.json
    ```

    Inside a deployment run directory with `discover` evidence, `narwhal-profile` reads GPU model, memory, driver, tensor-parallel size, and KV byte width automatically. Outside a run directory, pass `--model`, `--gpu-model`, `--gpu-memory-gib`, `--driver-version`, or `--kv-bytes-per-token` to supply fields that `fleet.json` omits.

    Before writing `<slug>.card.json`, `narwhal-profile` cleans and checks the document in three steps:

    - Strips `iid`, `generation_digest`, `generation_evidence`, `limits_path`, raw `decode_intervals`, phase `seconds`, URLs, IP addresses, GPU UUIDs, and credentials.
    - Normalizes local checkpoint paths in `model` to public `<org>/<model>` or `<model>` identifiers, or uses `--model` when provided.
    - Keeps only numeric sweep samples (`prefill`, `prefill_queue`, `decode`, `cached_prefill`, and `prefill_share`) and runs full `--verify-card` checks before writing.

    On success, `narwhal-profile` prints `exported profile card to <slug>.card.json` and exits with status `0`.

## Verify a profile card on CPU

Run `narwhal-profile --verify-card` to audit a card downloaded from a colleague or submitted in a pull request:

```bash
narwhal-profile --verify-card <slug>.card.json
```

Pass `--format json` before `--verify-card` in CI pipelines. `narwhal-profile` prints `verified profile card <slug>.card.json` and exits `0` when all four checks in this table pass:

| Check | Requirement |
| --- | --- |
| Contract and privacy | Matches `narwhal.profile-card` v1 with finite numbers, a public model identifier, and zero URLs, IPs, endpoints, GPU UUIDs, or secrets. |
| Sample refit | Refitting prefill, queue, decode, cached-prefix, and slowdown curves from `samples` matches `profile` within `1e-9` (`MAPE <= 0.20`). |
| Roofline and memory | Throughput stays within GPU HBM and FLOPs ceilings, and `kv_capacity_tokens * kv_bytes_per_token` fits inside `tp_size * gpu_memory_gib`. |
| Domain bounds | Prompt, decode concurrency, KV batch, and cached-prefix bounds are ordered, with `decode_max_kv_tokens <= kv_capacity_tokens`. |

## Contribute a profile card to Narwhal

Bundled cards live under [`src/narwhal/simulation/cards/`](https://github.com/narwhal-inference/Narwhal/tree/main/src/narwhal/simulation/cards) and ship in the `narwhal-inference` wheel so operators can simulate hardware offline after installation.

1. Name the file `<gpu>-tp<tp>-<backend>-<model>-<precision>.card.json` in lowercase kebab-case, such as `h200-tp2-vllm-qwen3-235b-a22b-fp8.card.json`.
2. Measure an idle engine on dedicated GPUs across at least three `--prefill-lens` values and two `--decode-concurrency` values. Export the resulting card into `src/narwhal/simulation/cards/`.
3. Verify the card and run the bundled catalog test suite on CPU:

    ```bash
    narwhal-profile --verify-card src/narwhal/simulation/cards/<slug>.card.json
    pytest tests/profiling/test_bundled_cards.py
    ```

    `test_bundled_cards.py` verifies sample refits, privacy rules, wheel and sdist packaging, and the `200 KB` compressed wheel budget across shipped cards.

4. Confirm that `narwhal what-if` lists and replays your new card cleanly:

    ```bash
    narwhal what-if --list-cards
    narwhal what-if --card <slug> --shape steady --no-interactive
    ```

5. Open a pull request with the `.card.json` file. List the GPU SKU, driver version, engine image tag, and tensor-parallel size in the pull request description.
