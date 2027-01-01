---
description: Deploy and configure a Narwhal fleet with SGLang, Mooncake KV handoff, admin API keys, CUDA graph reserves, and NVLink pooling.
type: guide
---

# SGLang

SGLang uses the concurrent `mooncake` KV connector and publishes KV cache events for prefix-residency routing. Each SGLang process holds its own prefill or decode role, so the role controller switches an engine only when no requests are active on it.

See [Engine backends](../reference/backends.md) for tested image digests and capability flags, and [SGLang launch settings](../reference/configuration/engine-launch.md#sglang) for all launch options.

## Prerequisites

- Narwhal CLI installed. See [Get started](../get-started/index.md).
- SSH target: [SSH hosts](../deploy/ssh-hosts.md) with `cosign` v3.
- Kubernetes target: [Narwhal Helm chart](../deploy/helm-chart.md) installed in the cluster.
- Local target: pinned `sglang` and `mooncake-transfer-engine` Python packages.

## Deploy an SGLang fleet

### On SSH hosts

Pass `--backend sglang` to `narwhal deploy init`:

```bash
narwhal deploy init \
  --backend sglang \
  --hosts deploy@host-a,deploy@host-b \
  --known-hosts ssh.known_hosts \
  --model /srv/models/served-model
```

`init` writes `NARWHAL_ENGINE_BACKEND=sglang` and `NARWHAL_DECODE_CUDA_GRAPH_MEMORY_GB=2` into `spec.engines.launch` and generates `engineKey` in the secrets file. See [Deploying to SSH hosts](../deploy/ssh.md).

### On Kubernetes

Set `NARWHAL_ENGINE_BACKEND` and `NARWHAL_DECODE_CUDA_GRAPH_MEMORY_GB` in `spec.engines.launch`:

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
        value: sglang
      - name: NARWHAL_DECODE_CUDA_GRAPH_MEMORY_GB
        value: "2"
```

When you omit `spec.engines.image`, the controller uses the tested SGLang image from the release manifest. When you omit `spec.engines.apiKeySecret`, the controller creates the `narwhal-engine-key` Secret automatically. See [Deploying to Kubernetes](../deploy/kubernetes.md).

### On a local NVIDIA workstation

Start the two-engine `Qwen3.5-0.8B` local development template:

```bash
narwhal deploy init --target local --template small-cuda-sglang-v1.json
narwhal deploy run --target local
```

See [Local target and dev templates](../reference/configuration/local.md#installed-templates).

<a id="required-settings-and-role-switching"></a>
<a id="kv-transfer-nvlink-and-measurement"></a>

## KV transfer and launch settings

With the concurrent `mooncake` connector, the router places prefill and decode before sending either request. It starts prefill in the background and dispatches decode immediately with the prefill bootstrap address and generated room number.

### Role switching and ports

SGLang requires an admin API key to change roles over HTTP. The launcher passes the fleet's engine key to both `--api-key` and `--admin-api-key`. Keep `engineKey` populated in the SSH secrets file, or let the Kubernetes controller create `narwhal-engine-key` (or supply `spec.engines.apiKeySecret`).

The role controller switches an SGLang engine only when zero requests are active on it. Each switch into prefill opens a new transfer endpoint. The router tracks prefill generations and uses its `transfer_refresh` pass to cycle idle decode engines holding a stale peer endpoint. See [Stale handoff paths](../concepts/kv-handoff.md#stale-handoff-paths).

Without `--nccl-port`, SGLang picks a free port at startup, which can collide when two engines launch together on one host. The launcher sets `--nccl-port` to `5700 + n` on SSH hosts and Kubernetes unless `spec.engines.ports.nccl` overrides it. On a local workstation, it uses the port 100 above the engine's KV side-channel port. Passing `--nccl-port` in `NARWHAL_ENGINE_ARGS` overrides the planned port and must differ from the engine's other ports.

### Launch, NVLink, and measurement settings

| Setting or stage | Default | Behavior |
| --- | --- | --- |
| `NARWHAL_DECODE_CUDA_GRAPH_MEMORY_GB` | Required (`2` from `init`) | Must be greater than `0`. Reserves GPU memory in gigabytes for CUDA graphs when entering decode. |
| `NARWHAL_KV_CACHE_DTYPE` | Model dtype | Accepts `auto` or `fp8_e4m3` for 8-bit KV caches. |
| `NARWHAL_MAX_SEQUENCES` | Engine default | Accepts `1` to `256`. If SGLang enforces a lower `max_running_requests`, `attest-capture` records the live limit for the router and profiler. See [Sequence limit](../concepts/attestation.md#sequence-limit). |
| `transfer-measure` | Runs on deploy | Measures handoff payload sizes in place of `cache-capture`. Each engine needs at least one peer with matching static launch settings. See [Qualifying the transfer fabric](../deploy/fabric.md). |
| Profiling and calibration | `1` decode repeat, `6`-token shortfall | `narwhal-profile` runs 1 decode repeat unless `spec.profiling.decodeRepeats` overrides it. First-token calibration subtracts 6 tokens from the context limit. |

On single-host SSH fleets using `ucx_tcp`, `cuda` GPU transport, detected NVLink peers, and no `shared_device`, discovery enables intra-node NVLink pooling automatically. It sets `MOONCAKE_PROTOCOL=nvlink_intra`, `SGLANG_MOONCAKE_CUSTOM_MEM_POOL=INTRA_NODE_NVLINK`, and `MC_INTRANODE_NVLINK=1` unless `runtime.environment` overrides them. See [KV transfer and fabrics](kv-transfer.md#intra-node-interconnects-and-gpu-transports).

On Blackwell GPUs, tensor-parallel SGLang engines enable FlashInfer Multi-Node NVLink multicast all-reduce fusion by default. On hosts without CUDA multicast, add `"--flashinfer-allreduce-fusion-backend", "trtllm"` or `"--enforce-disable-flashinfer-allreduce-fusion"` to `NARWHAL_ENGINE_ARGS`.

## Expert-parallel and data-parallel serving

When `NARWHAL_DATA_PARALLEL_SIZE` is above `1` and `NARWHAL_EXPERT_PARALLEL` is `true`, the launcher sets `--tp-size` and `--ep-size` to `dp_size * tp_size` and passes `--attn-dp-size <dp_size>` for SGLang 1.0 (which removed `--enable-dp-attention`). Setting `NARWHAL_DATA_PARALLEL_SIZE` above `1` alone adds `--dp-size`. Setting `NARWHAL_EXPERT_PARALLEL` to `true` alone adds `--ep-size`. Tensor-parallel-only launches keep their existing flags unchanged.

SGLang 1.0 rejects `--enable-pd-role-switch` whenever `--ep-size` is above `1`. Expert-parallel SGLang engines must therefore be pinned to a fixed role (`role` and `pin: true`); Narwhal launches them directly in `--disaggregation-mode <role>`, omits `--enable-pd-role-switch`, and records `role_switch: false` in their attestation launch metadata. During profiling, calibration, and preflight, fixed-role engines are measured only in their pinned role and paired with a peer capable of serving the opposite role.

The launcher rejects `NARWHAL_DWDP=true` and `NARWHAL_DCP_SIZE` above `1` on SGLang. During `attest-capture`, Narwhal verifies `dp_size`, `attn_dp_size`, `ep_size`, `tp_size`, and `internal_states` rank counts (`dp_size * attn_dp_size`) and aggregates per-rank `max_running_requests` logs.

Role switches on unpinned engines require every data-parallel rank in `internal_states` to report the same role. Mooncake rendezvous distributes `bootstrap_room` values modulo the effective DP rank count across ranks, and `narwhal-profile` scales decode concurrency across all ranks.

SGLang Mooncake supports asymmetric fleets that combine elastic swing engines with a decode-pinned expert-parallel pool. Active pairs must share one page size, satisfy tensor-parallel divisibility, and stay within grouped-query attention KV head limits unless using Multi-head Latent Attention.

## Attention backends and page size

The launcher sets `--attention-backend triton`. SGLang falls back to Triton for prefill or decode attention whenever `--prefill-attention-backend` or `--decode-attention-backend` is unset. Discovery picks the page size and attention flags from the SGLang version and GPU model:

| SGLang release | Page size | Prefill attention | Decode attention |
| --- | --- | --- | --- |
| 1.0.0 and later, on Blackwell GPUs | 64 | `trtllm_mha` | `flashinfer` |
| 1.0.0 and later, on other GPUs | 1 | `flashinfer` | `flashinfer` |
| 0.5.23 and later, before 1.0.0 | 1 | Triton | `flashinfer` |
| Before 0.5.23 | 1 | Triton | Triton |

Discovery reads the GPU name from `nvidia-smi`. In this table, Blackwell GPUs are compute capability 10 models where SGLang defaults to `trtllm_mha` (`B100`, `B200`, `GB200`, `B300`, and `GB300`). Other Blackwell GPUs, such as the `RTX PRO 6000`, use page size `1`. Discovery treats pre-release and development builds as the preceding release. Before SGLang 0.5.23, discovery also adds `--mamba-radix-cache-strategy no_buffer` and `--disable-overlap-schedule` for convolution or state-space models with prefix caching.

Override the page size with `NARWHAL_BLOCK_SIZE` or either attention flag with `NARWHAL_ENGINE_ARGS`. For a hybrid model with prefix caching whose Mamba cache supports only `no_buffer`, set `NARWHAL_BLOCK_SIZE` to `1`. Discovery then selects `--prefill-attention-backend flashinfer`, because `trtllm_mha` requires a page size of `16`, `32`, `64`, or `128`.

On one B200 GPU with Qwen3.8-27B, SGLang 1.0.0 prefilled an uncached 30,000-token prompt in 2.574 s using Triton (page size 1). FlashInfer at page size 1 took 1.833 s, and `trtllm_mha` at page size 64 took 1.460 s. All three runs produced identical greedy output.

Narwhal rejects launch plans that violate SGLang page-size rules:

- An attention backend that requires a different page size, such as `trtllm_mha` at page size `1`.
- A `--chunked-prefill-size` value that is not a multiple of the page size.
- `--mamba-radix-cache-strategy no_buffer` at any page size above `1`.

If a decode engine connects to a prefill engine with a different page size, SGLang fails with `Page size mismatch`. The `attest-capture` stage fails if `/server_info` reports a `page_size`, `prefill_attention_backend`, or `decode_attention_backend` that differs from the launch arguments. When both backend flags match, SGLang reports that value as `attention_backend`, and `attest-capture` records it in the engine contract.

<a id="tool-parsers-and-request-limits"></a>

## Buffered tool parsers

SGLang tool parsers such as `qwen3_coder`, `pythonic`, and `deepseekv3` buffer generated tokens until an argument or tool call finishes. On chat requests with `tools` (unless `tool_choice` is `none`), the router extends decode read waits past `engine.decode_read_timeout_s` up to `serving.request_timeout_s`:

- If the [liveness sweep](../concepts/engine-health.md#liveness-sweep) ejects the engine, the router stops waiting at the next `engine.decode_read_timeout_s` interval.
- If the engine stalls while draining, or if `recovery.liveness_every` or `engine.decode_read_timeout_s` is `0`, the router waits until `serving.request_timeout_s`.

## Request limits

- SGLang requires a checkpoint directory and rejects single-file models.
- The router rejects image, audio, video, and embedding content parts on SGLang with HTTP 400.
- The router reserves `rid`, `bootstrap_host`, `bootstrap_port`, and `bootstrap_room`, and rejects `return_token_ids`, `return_prompt_token_ids`, and `return_meta_info` on `/v1/chat/completions`.

See [Completion routes](../reference/http-api/completions.md) for all request validation rules.
