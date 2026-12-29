---
description: Deploy and configure a Narwhal fleet with TensorRT-LLM, UCX or NIXL KV handoff, guided decoding, and single-leg requests.
type: guide
---

# TensorRT-LLM

TensorRT-LLM uses router-assigned role switches with the sequential `ucx` (default) or `nixl` KV connector. Deployment captures the KV cache layout via `cache-capture` and enables `xgrammar` guided decoding by default. TensorRT-LLM does not emit KV cache events, so prefix-residency routing is inactive.

See [Engine backends](../reference/backends.md) for tested image digests and capability flags, and [TensorRT-LLM launch settings](../reference/configuration/engine-launch.md#tensorrt-llm) for all launch options.

## Prerequisites

- Narwhal CLI installed. See [Get started](../get-started/index.md).
- SSH target: [SSH hosts](../deploy/ssh-hosts.md) with `cosign` v3.
- Kubernetes target: [Narwhal Helm chart](../deploy/helm-chart.md) installed in the cluster.
- Local target: pinned `tensorrt_llm` Python package.

## Deploy a TensorRT-LLM fleet

### On SSH hosts

Pass `--backend trtllm` to `narwhal deploy init`:

```bash
narwhal deploy init \
  --backend trtllm \
  --hosts deploy@host-a,deploy@host-b \
  --known-hosts ssh.known_hosts \
  --model /srv/models/served-model
```

SSH TensorRT-LLM fleets default to the `ucx` connector and omit the engine API key unless you pass `--engine-key`. See [Deploying to SSH hosts](../deploy/ssh.md).

### On Kubernetes

Set `NARWHAL_ENGINE_BACKEND` to `trtllm` and specify `NARWHAL_CONTEXT_LENGTH` in `spec.engines.launch`. Set `NARWHAL_ENGINE_CONNECTOR` only if you want `nixl` instead of the default `ucx` connector:

```yaml
spec:
  engines:
    model:
      name: served-model
    modelVolume:
      persistentVolumeClaim:
        claimName: models
    launch:
      - name: NARWHAL_ENGINE_BACKEND
        value: trtllm
      - name: NARWHAL_ENGINE_CONNECTOR
        value: ucx
      - name: NARWHAL_CONTEXT_LENGTH
        value: "8192"
```

When you omit `spec.engines.image`, the controller uses the tested TensorRT-LLM image from the release manifest. See [Deploying to Kubernetes](../deploy/kubernetes.md).

### On a local NVIDIA workstation

Start the two-engine `Qwen3.5-0.8B` local development template:

```bash
narwhal deploy init --target local --template small-cuda-trtllm-v1.json
narwhal deploy run --target local
```

See [Local target and dev templates](../reference/configuration/local.md#installed-templates).

<a id="connectors-cache-settings-and-memory"></a>

## KV transfer and launch settings

Both `ucx` and `nixl` transfer KV caches sequentially on TensorRT-LLM. The prefill engine runs a context-only call and returns handoff parameters and prompt token IDs that the decode engine uses to generate tokens.

| Setting | Default | Behavior |
| --- | --- | --- |
| `NARWHAL_ENGINE_CONNECTOR` | `ucx` | Selects `ucx` or `nixl`. |
| `NARWHAL_CONTEXT_LENGTH` (`context_length`) | Required | Sets `--max_seq_len`. |
| `kv_lease_s` | `60` s | Sets `kv_transfer_timeout_ms` in the engine configuration. The router dispatches decode within five-sixths of this lease. See [Handoff bound](../concepts/kv-handoff.md#handoff-bound). |
| `NARWHAL_KV_CACHE_DTYPE` | Model dtype | Accepts `auto` or `fp8` for 8-bit KV caches. |
| `max_sequences` / `--max_num_tokens` | `64` / `8192` | `max_sequences` sets `--max_batch_size`. The launcher passes `--max_num_tokens 8192` unless `NARWHAL_ENGINE_ARGS` sets `--max_num_tokens`. |
| `block_size` | Engine default | Sets `kv_cache_config.tokens_per_block`. Accepts `8`, `16`, `32`, `64`, or `128`. |
| Memory fraction and `memory_reserve_mib` | `8,192` MiB reserve (when bounded) | Pass `--free_gpu_memory_fraction` in `NARWHAL_ENGINE_ARGS` to tune KV cache memory. With `shared_device` or `bound_kv_cache`, `memory_reserve_mib` defaults to 8,192 MiB. |
| `NARWHAL_KV_EVENTS` | Unset (`false`) | Keep unset or `false`, because TensorRT-LLM publishes no KV cache events. |

## Guided decoding with xgrammar

The launcher enables `xgrammar` (`guided_decoding: true`) by default to support `response_format` structured output requests.

If a checkpoint is missing a tokenizer file or uses a tokenizer that `xgrammar` does not support, TensorRT-LLM fails during startup. Disable guided decoding for those models:

```yaml
spec:
  engines:
    launch:
      - name: NARWHAL_GUIDED_DECODING
        value: "false"
```

With guided decoding disabled, TensorRT-LLM starts normally and ignores `response_format` in client requests.

<a id="serving-behavior-and-request-limits"></a>

## Request limits

- TensorRT-LLM's disaggregated decode leg always generates at least two tokens. The router sends requests with `max_completion_tokens: 1` or `max_tokens: 1` to a single prefill engine without KV handoff and records `single_leg: true` in the journal. See [Sequential connectors](../concepts/kv-handoff.md#sequential-connectors).
- TensorRT-LLM emits a stream chunk on every decode step, including empty-text chunks while holding multi-byte characters or buffered tokens. The router counts every chunk toward token progress and first-token detection.
- TensorRT-LLM requires a checkpoint directory and rejects single-file models.
- Chat requests where `tool_choice` names a specific function, or where messages contain media parts, return HTTP 400.
- The router reserves `disaggregated_params` and `prompt_token_ids` and rejects client requests that set them.

See [Completion routes](../reference/http-api/completions.md) for all request validation rules.
