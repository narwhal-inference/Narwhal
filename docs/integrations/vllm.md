---
description: Deploy and configure a Narwhal fleet with vLLM, NIXL KV handoff, image inputs, GGUF models, and CUDA or ROCm GPUs.
type: guide
---

# vLLM

vLLM is Narwhal's default engine backend for NVIDIA CUDA and AMD ROCm GPUs. Each engine uses the sequential `nixl` KV connector, publishes KV cache events for prefix-residency routing, accepts image inputs, and loads checkpoint directories or `.gguf` files.

See [Engine backends](../reference/backends.md) for tested image digests and capability flags, and [vLLM launch settings](../reference/configuration/engine-launch.md#vllm) for all launch options.

## Prerequisites

- Narwhal CLI installed. See [Get started](../get-started/index.md).
- SSH target: [SSH hosts](../deploy/ssh-hosts.md) with `cosign` v3.
- Kubernetes target: [Narwhal Helm chart](../deploy/helm-chart.md) installed in the cluster.
- Local target: pinned `vllm` and `nixl` Python packages.

## Deploy a vLLM fleet

### On SSH hosts

`narwhal deploy init` selects `vllm` and `nixl` by default:

```bash
narwhal deploy init \
  --hosts deploy@host-a,deploy@host-b \
  --known-hosts ssh.known_hosts \
  --model /srv/models/served-model
```

Pass `--backend vllm` if you want to record the backend choice explicitly. SSH vLLM fleets omit the engine API key unless you pass `--engine-key`. See [Deploying to SSH hosts](../deploy/ssh.md).

### On Kubernetes

When you omit `spec.engines.image` on a `NarwhalFleet`, the controller uses `vllm` and the tested vLLM image from the release manifest. Set launch overrides in `spec.engines.launch`:

```yaml
spec:
  engines:
    model:
      name: served-model
    modelVolume:
      persistentVolumeClaim:
        claimName: models
    launch:
      - name: NARWHAL_KV_CACHE_DTYPE
        value: fp8
      - name: NARWHAL_ENGINE_ARGS
        value: '["--gpu-memory-utilization", "0.9", "--enable-auto-tool-choice", "--tool-call-parser", "hermes"]'
```

See [Deploying to Kubernetes](../deploy/kubernetes.md).

### On a local NVIDIA workstation

Start a local vLLM fleet through `narwhal-engine` with one of the installed development templates:

- `small-cuda-v1.json` runs 2 vLLM engines serving `Qwen3.5-0.8B-GGUF-Q4_K_M`.
- `reference-v1.json` runs 4 vLLM engines serving `Qwen3.5-0.8B-GGUF-Q4_K_M`.

```bash
narwhal deploy init --target local --template small-cuda-v1.json
narwhal deploy run --target local
```

See [Local target and dev templates](../reference/configuration/local.md#installed-templates).

<a id="configure-kv-transfer-and-memory"></a>

## KV transfer and launch settings

vLLM transfers KV blocks sequentially through `nixl` over `ucx_tcp` or `ucx_rdma`. Because the router assigns prefill and decode roles per request, role switches apply immediately without draining or restarting the engine.

| Setting | Default | Behavior |
| --- | --- | --- |
| `kv_lease_s` | `30` s | Sets NIXL `kv_lease_duration`. The router dispatches decode within five-sixths of this lease. See [Handoff bound](../concepts/kv-handoff.md#handoff-bound). |
| `NARWHAL_KV_CACHE_DTYPE` | Model dtype | Accepts `auto`, `fp8`, or `fp8_e4m3` for 8-bit KV caches. |
| `NARWHAL_ENGINE_ARGS` | `["--gpu-memory-utilization", "0.9"]` | Passes extra CLI flags to vLLM. |
| `--no-enable-extensible-kv-cache` | Unset | When vLLM 0.34.0+ opens an NVIDIA Internode Memory Exchange (IMEX) channel, it expands KV cache capacity after warm-up. Add this flag to `NARWHAL_ENGINE_ARGS` to keep cache size fixed across hosts. |
| `VLLM_SSM_CONV_STATE_LAYOUT` | `DS` (hybrid models) | Discovery injects `VLLM_SSM_CONV_STATE_LAYOUT=DS` for checkpoints with convolution or state-space layers. You can also pass `--no-disable-hybrid-kv-cache-manager` or `--disable-hybrid-kv-cache-manager` in `NARWHAL_ENGINE_ARGS`. |

See [KV transfer and fabrics](kv-transfer.md) for Unified Communication X (UCX) port rules and RDMA configuration.

## Expert-parallel and data-parallel serving

Setting `NARWHAL_DATA_PARALLEL_SIZE` above `1` adds `--data-parallel-size` and a per-engine `--data-parallel-rpc-port` unless `NARWHAL_ENGINE_ARGS` sets one. Setting `NARWHAL_EXPERT_PARALLEL` to `true` adds `--enable-expert-parallel`. Setting `NARWHAL_DWDP` to `true` requires `NARWHAL_EXPERT_PARALLEL=true` and adds `--enable-dwdp`. Setting `NARWHAL_DCP_SIZE` above `1` adds `--decode-context-parallel-size`. Tensor-parallel-only launches keep their existing flags unchanged.

During `attest-capture`, each data-parallel `EngineCore` writes its cache layout and merges all `dp_size * tp_size` ranks atomically. Attestation verifies every rank and records `dp_size`, `ep_size`, and `dwdp` in `engine_contract`.

The sidecar subscribes to per-rank KV-event sockets using `--dp-size` and merges resident blocks into one snapshot stream. The router and `narwhal-profile` sum per-rank KV capacity from `/metrics`, and `narwhal-profile` scales decode concurrency across all data-parallel ranks.

vLLM NIXL supports asymmetric fleets that pair elastic swing engines with a decode-pinned wide expert-parallel engine. Swing engines use tensor-parallel (TP) or data- and expert-parallel (DEP) layouts such as TP2, DEP2, TP8, or DEP8. They pair with decode-pinned wide layouts such as DEP4, DEP36, or DEP48. `narwhal deploy plan` and live attestation check KV shard divisibility (`tensor_parallel / dcp_size`), `dcp_size` divisibility, and block sizes. They enforce grouped-query attention KV head limits and permit Multi-head Latent Attention (MLA) checkpoints across asymmetric shard counts.

## Serve image inputs

vLLM is the only backend tested with image content parts (`image_url`, `input_image`, and `image_pil`) on `/v1/chat/completions`.

By default, engines accept inline `data:` image URLs only. To let engines download remote HTTP or HTTPS image URLs, list allowed hosts in `spec.serving.mediaDomains` (or `serving.media_domains` in a router fleet file):

```yaml
spec:
  serving:
    mediaDomains:
      - media.example.com
```

The launcher passes `--allowed-media-domains` to vLLM and sets `VLLM_MEDIA_CONNECTOR=http` and `VLLM_MEDIA_URL_ALLOW_REDIRECTS=0` so allowed hosts cannot redirect engines to unlisted origins. See [OpenAI-compatible clients](clients.md#send-images-on-vllm).

## Load GGUF model files

vLLM is the only backend that loads single-file `.gguf` checkpoints alongside a tokenizer directory.

1. Set `spec.engines.model.file` to the relative `.gguf` path and `spec.engines.model.fileSha256` to its SHA-256 digest.
2. Include `vllm-gguf-plugin` in the engine image. Pin its hashes in `spec.engines.launch` with `NARWHAL_GGUF_PLUGIN_PYTHON_SHA256` and `NARWHAL_GGUF_PLUGIN_EXTENSION_SHA256`.
3. For a multimodal GGUF checkpoint, place its projector file (`mmproj-*.gguf`) next to the `.gguf` file. The plugin loads the projector even when vision is off, and discovery adds `--language-model-only` unless `NARWHAL_LANGUAGE_MODEL_ONLY` is `"false"`.

Discovery passes `--load-format gguf`, `--hf-config-path /model`, `--tokenizer /model`, and `"--enforce-eager"` automatically.

## Run on AMD ROCm GPUs

Run vLLM on AMD ROCm hosts with an engine image that provides `vllm` and `nixl-rocm`.

- On SSH hosts, Docker mounts `/dev/kfd` and `/dev/dri` into the engine container. Add the image user to the host's `render` or `video` group ID unless those device nodes are world-accessible. See [Configure GPU access for containers](../deploy/ssh-hosts.md#configure-gpu-access-for-containers).
- The launcher sets `ROCR_VISIBLE_DEVICES` and uses `rocm` GPU transport over `ucx_tcp`, or `rocm_copy` over `ucx_rdma` and on Kubernetes.
- Custom environment variables can use `ROCM_`, `HIP_`, `HSA_`, and `AITER_` prefixes in addition to `VLLM_`, `UCX_`, `NIXL_`, `NCCL_`, `PYTORCH_`, `TORCH_SYMM_MEM_`, and `SAFETENSORS_`.

<a id="request-limits-and-reserved-fields"></a>

## Request limits

- The router returns HTTP 400 if `/v1/chat/completions` sets `include_reasoning` to `false` or includes audio, video, or embedding content parts.
- The router reserves `vllm_xargs.kv_cache_report_mode`, `vllm_xargs.kv_transfer_params`, and `vllm_xargs.ec_transfer_params` for KV handoff and rejects client requests that set them.

See [Completion routes](../reference/http-api/completions.md) for all request validation rules.
