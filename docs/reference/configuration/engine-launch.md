---
description: Reference for spec.engines.launch inputs and the generated narwhal.engine-launch document across vLLM, SGLang, and TensorRT-LLM.
type: reference
---

# Engine launch settings

Operators configure vLLM, SGLang, and TensorRT-LLM engine startup through `spec.engines.launch` in a [NarwhalFleet](narwhalfleet.md). Discovery resolves those inputs into a `narwhal.engine-launch` document with one entry per engine, and `narwhal-engine` turns each entry into process arguments and environment variables. For other `spec.engines` fields, see [Engines and model](engines.md). For backend capabilities, see [Engine backends](../backends.md).

## Launch inputs

`spec.engines.launch` accepts up to 64 unique `{name, value}` string pairs:

| Field | Values | Meaning |
| --- | --- | --- |
| `name` | `NARWHAL_` followed by uppercase letters, digits, and underscores (at most 128 characters) | Launch input name. |
| `value` | Printable text (at most 4096 characters) | Launch input value. |

```yaml
spec:
  engines:
    launch:
      - name: NARWHAL_ENGINE_BACKEND
        value: sglang
      - name: NARWHAL_DECODE_CUDA_GRAPH_MEMORY_GB
        value: "2"
      - name: NARWHAL_NODE_2_GPU_IDS
        value: "1"
```

`NARWHAL_<input>` applies to every engine. `NARWHAL_NODE_<n>_<input>` applies to engine `<n>` (counted from 1) and overrides the fleet-wide value.

Discovery parses each string value into typed fields in the launch document. For example, `NARWHAL_CONTEXT_LENGTH: "8192"` becomes `runtime.context_length: 8192` on every engine.

| Input | Default | Backends | Meaning |
| --- | --- | --- | --- |
| `ENGINE_BACKEND` | `vllm` | All | Engine backend (`vllm`, `sglang`, or `trtllm`). Fleet-wide only. |
| `ENGINE_CONNECTOR` | `nixl` for vLLM, `mooncake` for SGLang, `ucx` for TensorRT-LLM | All | Backend KV connector. Fleet-wide only. |
| `GPU_IDS` | Host GPUs assigned by discovery | All | Comma-separated GPU indices or UUIDs for the engine. |
| `TENSOR_PARALLEL_SIZE` | Engine GPUs / `DATA_PARALLEL_SIZE` | All | Tensor-parallel size. |
| `DATA_PARALLEL_SIZE` | `1` | All | Data-parallel attention replicas. `DATA_PARALLEL_SIZE * TENSOR_PARALLEL_SIZE` must equal engine GPUs. |
| `EXPERT_PARALLEL` | `false` | All | `true` or `false`. Shards experts across `DATA_PARALLEL_SIZE * TENSOR_PARALLEL_SIZE` ranks. |
| `DWDP` | `false` | All | `true` or `false`. Enables distributed weight data parallelism. Requires `EXPERT_PARALLEL=true`. |
| `DCP_SIZE` | `1` | All | Decode context-parallel degree inside tensor-parallel ranks. Must divide `TENSOR_PARALLEL_SIZE`. |
| `MODEL_DTYPE` | Checkpoint dtype, or `bfloat16` when unset | All | Model weight dtype (`bfloat16` or `float16`). |
| `KV_CACHE_DTYPE` | `auto` | All | KV cache dtype: `auto`, `fp8`, or `fp8_e4m3` on vLLM, `auto` or `fp8_e4m3` on SGLang, and `auto` or `fp8` on TensorRT-LLM. Fleet-wide only. |
| `CONTEXT_LENGTH` | Checkpoint `max_position_embeddings`, capped at 16384 | All | Context length in tokens (`runtime.context_length`). |
| `MAX_SEQUENCES` | `64` for vLLM, unset for SGLang and TensorRT-LLM | All | Concurrent sequence limit (`runtime.max_sequences`). |
| `BLOCK_SIZE` | `128` for vLLM. `64` for SGLang 1.0.0 and later on Blackwell GPUs, unset otherwise | vLLM, SGLang | KV cache block size in tokens (`runtime.block_size`). |
| `PREFIX_CACHING` | Unset | All | `true` or `false`, written to `runtime.prefix_caching`. |
| `KV_EVENTS` | Unset | vLLM, SGLang | `true` or `false`, written to `runtime.kv_events`. TensorRT-LLM accepts only `false`. |
| `TOKENIZER` | Unset, or `/model` for a GGUF model on vLLM | All | Tokenizer path (`runtime.tokenizer`). |
| `LANGUAGE_MODEL_ONLY` | Unset | vLLM | `true` or `false`. On multimodal GGUF models, discovery adds `--language-model-only` unless set to `false`. Fleet-wide only. |
| `GUIDED_DECODING` | Unset | TensorRT-LLM | `true` or `false`, written to `runtime.guided_decoding`. |
| `ENGINE_ARGS` | `["--gpu-memory-utilization", "0.9"]` for vLLM (plus `"--enforce-eager"` for GGUF models), `[]` otherwise | All | JSON array written to `runtime.extra_args`. |
| `ENGINE_ENV` | `{}` | All | JSON object of variables overriding the environment inherited from the engine image. |
| `DECODE_CUDA_GRAPH_MEMORY_GB` | None (required). `narwhal deploy init` writes `2` for SGLang | SGLang | GPU memory in GB reserved for decode CUDA graphs (`runtime.decode_cuda_graph_memory_gb`). |
| `GGUF_PLUGIN_PYTHON_SHA256`, `GGUF_PLUGIN_EXTENSION_SHA256` | None (required for GGUF models) | vLLM | 64-digit hex SHA-256 digests of the GGUF plugin files. |
| `TRANSFER_TRANSPORT` | `ucx_rdma` when engines span hosts that each have an active host channel adapter (HCA) port, `ucx_tcp` otherwise | All | KV transfer transport (`ucx_tcp` or `ucx_rdma`). |
| `TRANSFER_NET_DEVICES` | Engine fabric interface for `ucx_tcp`, or discovered HCA and port for `ucx_rdma` | All | Device string written to `transfer.net_devices`. |
| `TRANSFER_DEVICES` | `[]`, or discovered HCA verbs device for `ucx_rdma` | All | JSON array written to `transfer.devices`. |
| `MODEL_CONFIG_SHA256` | Unset | All | Expected SHA-256 digest of the checkpoint's `config.json`. Discovery fails on mismatch. |

When `spec.engines.gpusPerEngine` is set, each `GPU_IDS` entry must list that exact number of IDs. All GPUs assigned to one engine must be the same GPU product, and engines on the same host cannot share a GPU. `narwhal deploy plan` validates mixed tensor-parallel sizes against the backend connector's rules before starting engines:

- vLLM NIXL requires one size to divide the other and the larger size to stay within the model's KV heads. When the prefill engine is larger, block sizes must match. Role switching applies both directions.
- SGLang Mooncake requires one size to divide the other.
- TensorRT-LLM requires each size in a mixed pair to be a power of two.

On Kubernetes, `spec.engines.nodes[].gpus` selects per-engine GPU counts and tensor-parallel sizes, and the controller groups matching sizes into per-shape StatefulSets.

Discovery also adds backend flags automatically:

- For custom model or tokenizer code, discovery adds the backend's trust-remote-code flag.
- For GGUF checkpoints on vLLM, discovery adds `--load-format gguf` and `--hf-config-path /model`.
- On SGLang 0.5.23+, discovery adds `--decode-attention-backend flashinfer`. On 1.0.0+, discovery sets `--prefill-attention-backend` to `trtllm_mha` on [Blackwell GPUs](../../integrations/sglang.md#attention-backends-and-page-size) and `flashinfer` elsewhere or at `BLOCK_SIZE` `1`.
- For convolution or state-space models, discovery sets `VLLM_SSM_CONV_STATE_LAYOUT=DS` on vLLM. On SGLang before 0.5.23, discovery adds `--mamba-radix-cache-strategy no_buffer`, plus `--disable-overlap-schedule` when prefix caching is on.

Narwhal rejects a `spec.engines.launch` entry when:

- Another fleet field sets the variable (for example `NARWHAL_ENGINE_IMAGE` or `NARWHAL_MODEL_DIR`). See [Environment variables](environment.md).
- The variable name contains `SECRET`, `PASSWORD`, `TOKEN`, or `KEY`. Use `spec.engines.apiKeySecret`, `spec.controlTokenSecret`, or the secrets file instead.

## The `narwhal.engine-launch` document

On SSH hosts, the `discover` stage writes the launch document to `engine-launch.local.json` in the `--config` directory. To write one by hand for pre-existing engines, start from `config/engine-launch.example.json` and follow [Running a router with existing engines](../../deploy/manual.md).

| Field | Values | Meaning |
| --- | --- | --- |
| `schema` | `narwhal.engine-launch` | Schema name. |
| `schema_version` | `1` | Schema version. |
| `engines` | Object | Launch entries keyed by engine role (`engine-<n>`). |

### Launch entry

| Field | Required | Values | Meaning |
| --- | --- | --- | --- |
| `accelerator` | Yes | Nonempty string | GPU product name. Must equal `hardware.accelerator` or the engine's `engines[].hardware.accelerator` in the router fleet file. |
| `gpu_ids` | Yes | One or more distinct GPU indices or UUIDs | GPUs assigned to the engine. |
| `tensor_parallel_size` | Yes | Integer from 1 to the length of `gpu_ids` | Tensor-parallel size. |
| `data_parallel_size` | No | Integer, at least 1 | Data-parallel replicas (omitted when `1`). |
| `expert_parallel` | No | `true` or `false` | Expert-parallel sharding across all ranks (omitted when `false`). |
| `dwdp` | No | `true` or `false` | Distributed weight data parallelism. Requires `expert_parallel: true` (omitted when `false`). |
| `dcp_size` | No | Divisor of `tensor_parallel_size` | Decode context-parallel degree inside tensor-parallel ranks (omitted when `1`). |
| `gpu_visibility_env` | Yes | `CUDA_VISIBLE_DEVICES` or `ROCR_VISIBLE_DEVICES` | Environment variable that selects the GPUs and determines CUDA vs. ROCm rules in [Transfer](#transfer). |
| `accelerator_devices` | Yes | Paths under `/dev` | Device nodes mounted into the engine container. ROCm engines require `/dev/kfd` and at least one `/dev/dri` path. |
| `network_mode` | Yes | `host` | Container network mode. |
| `transfer` | Yes | Object | KV transfer settings. See [Transfer](#transfer). |
| `sources` | Yes | Object | Nonempty provenance strings (`allocation`, `devices`, and `transfer`) recording how derived values were chosen. |
| `runtime` | Yes | Object | Engine process settings. See [Runtime](#runtime). |
| `nvlink_peers` | No | GPU indices and UUIDs | GPUs reachable over NVLink from every GPU of this engine. Populated by discovery. |
| `shared_device` | No | Object | Memory budget when multiple engines share one GPU. See [Shared device](#shared-device). |

In the router fleet file, each engine's `engines[].hardware` (or top-level `hardware`) must match its `gpu_ids` count and `tensor_parallel_size`. Any `data_parallel`, `expert_parallel`, `dwdp`, or `dcp_size` settings must also match.

### Transfer

| Field | Required | Values | Meaning |
| --- | --- | --- | --- |
| `transport` | Yes | `ucx_tcp` or `ucx_rdma` | KV transfer transport (including on Kubernetes). |
| `net_devices` | Yes | `${NARWHAL_FABRIC_INTERFACE}` or literal UCX device names | `UCX_NET_DEVICES` value. `ucx_tcp` takes interface names without colons. `ucx_rdma` takes `<HCA>:<port>`. |
| `devices` | Yes | Paths under `/dev` | Transport device nodes mounted into the engine container. `ucx_rdma` requires at least one. |
| `gpu_tls` | No | Allowed value for the transport and GPU platform | UCX GPU transport. Defaults to the first value listed for the engine's transport and platform. |

| Transport | CUDA | ROCm |
| --- | --- | --- |
| `ucx_tcp` | `cuda` or `cuda_copy` | `rocm` |
| `ucx_rdma`, and every engine pod | `cuda_copy` | `rocm_copy` |

The launcher sets `UCX_TLS` to `tcp,sm,self,<gpu_tls>` for `ucx_tcp` and `rc,sm,self,<gpu_tls>` for `ucx_rdma`.

### Shared device

`shared_device` requires all four fields below, `CUDA_VISIBLE_DEVICES`, one GPU, `tensor_parallel_size` `1`, and default parallel settings. Kubernetes engines cannot use `shared_device`.

| Field | Values | Meaning |
| --- | --- | --- |
| `group` | Nonempty string | Name of the engine group sharing the GPU. |
| `gpu_uuid` | Nonempty string | UUID of the shared GPU. |
| `device_allowance` | Above 0, at most 1 | Maximum fraction of GPU memory the group may use. |
| `gpu_memory_utilization` | Above 0, at most `device_allowance` | Fraction of GPU memory allocated to this engine. Must match the memory flag in `runtime.extra_args`. |

The corresponding memory flag is `--gpu-memory-utilization` for vLLM, `--mem-fraction-static` for SGLang, and `--free_gpu_memory_fraction` for TensorRT-LLM.

### Runtime

All three backends share these `runtime` fields:

| Field | Values | Meaning |
| --- | --- | --- |
| `backend` | `vllm`, `sglang`, or `trtllm` | Engine backend. Defaults to `vllm`. |
| `connector` | Backend-specific | KV connector name. |
| `expected_packages` | Object mapping package names to version strings | Required package versions in the image. A pin without a local label (`2.13.0`) matches builds with or without one (`2.13.0+cu130`). Labeled pins must match verbatim. |
| `model_dtype` | `bfloat16` or `float16` | Model weight dtype. |
| `kv_cache_dtype` | See [`KV_CACHE_DTYPE`](#launch-inputs) | KV cache dtype. |
| `context_length` | Integer, at least 1 | Context length in tokens. |
| `max_sequences` | Integer, at least 1 | Concurrent sequence limit. |
| `block_size` | Integer | Tokens per KV cache block. |
| `prefix_caching` | `true` or `false` | Enable prefix caching. Defaults to `true` when omitted. |
| `kv_events` | `true` or `false` | Publish KV cache events. `true` requires prefix caching. |
| `tokenizer` | Path | Tokenizer path. Cannot start with `-`. |
| `environment` | Object mapping variable names to single-line strings | Environment variables passed to the engine process. |
| `extra_args` | Array of strings | Additional CLI arguments from the backend's allowed options. |

`narwhal deploy` rejects a launch document whose engines differ in `backend`, `model_dtype`, or `kv_cache_dtype`.

`extra_args` cannot repeat a flag managed by another launch field. Each `environment` entry maps an uppercase `[A-Z][A-Z0-9_]*` key to a single-line string. Keys must be `LD_LIBRARY_PATH` or `PYTHONPATH`, or start with `UCX_`, `NIXL_`, `NCCL_`, `PYTORCH_`, `TORCH_SYMM_MEM_`, `SAFETENSORS_`, or a backend prefix. Keys cannot contain `PASSWORD`, `TOKEN`, `SECRET`, `API_KEY`, or `SSH`. The launcher reserves `CUDA_VISIBLE_DEVICES`, `UCX_NET_DEVICES`, `UCX_TLS`, `UCX_SHM_DEVICES`, `UCX_TCP_PORT_RANGE`, and `ROCR_VISIBLE_DEVICES` (on vLLM).

#### vLLM

`expected_packages` requires `vllm` plus either `nixl` or `nixl-rocm`.

| Field | Default | Values | Launch flag |
| --- | --- | --- | --- |
| `block_size` | Required | At least 1 | `--block-size` |
| `context_length` | Backend default | At least 1 | `--max-model-len` |
| `max_sequences` | Backend default | At least 1 | `--max-num-seqs` |
| `tokenizer` | Backend default | Path | `--tokenizer` |
| `prefix_caching` | On | `true` or `false` | `--enable-prefix-caching` or `--no-enable-prefix-caching` |
| `kv_events` | On | `true` or `false` | `--kv-events-config`, with `buffer_steps` set to `1000` when `true` |
| `media_domains` | Empty | Array of lowercase hostnames | `--allowed-media-domains` |
| `kv_lease_s` | `30` | Integer, at least 6 | `kv_lease_duration` on the NIXL connector |
| `gguf_plugin_python_sha256`, `gguf_plugin_extension_sha256` | Absent | 64 hex digits each (set both or neither) | SHA-256 pins for the GGUF plugin |

| `extra_args` | Options |
| --- | --- |
| With a value | `--gpu-memory-utilization`, `--max-num-batched-tokens`, `--reasoning-parser`, `--tool-call-parser`, `--attention-backend`, `--hf-config-path`, `--load-format`, `--speculative-config`, `--kv-offloading-size`, `--kv-offloading-backend` |
| Flags | `--trust-remote-code`, `--enable-auto-tool-choice`, `--language-model-only`, `--enforce-eager`, `--async-scheduling`, `--no-disable-hybrid-kv-cache-manager`, `--disable-hybrid-kv-cache-manager`, `--no-enable-extensible-kv-cache` |

With `--kv-offloading-size` (positive GiB, requires prefix caching), the launcher wraps `NixlConnector` and `OffloadingConnector` in `MultiConnector`. Pass `--kv-offloading-backend native` only with `--kv-offloading-size`.

On vLLM 0.34.0+, the engine expands KV cache capacity after warm-up when an NVIDIA IMEX channel is available. Without IMEX, NIXL keeps capacity fixed. Pass `--no-enable-extensible-kv-cache` to keep capacity fixed on every host.

Allowed `environment` prefixes are `VLLM_`, `ROCM_`, `HIP_`, `HSA_`, and `AITER_` (any variable containing `SKIP_COMPAT` is rejected). The vLLM launcher also reserves `NIXL_HOST_IP`, `VLLM_NIXL_SIDE_CHANNEL_HOST`, `VLLM_NIXL_SIDE_CHANNEL_PORT`, `VLLM_API_KEY`, `VLLM_MEDIA_CONNECTOR`, and `VLLM_MEDIA_URL_ALLOW_REDIRECTS`.

Discovery populates `media_domains` from `spec.serving.mediaDomains`. In hand-written launch files, copy `serving.media_domains` from the fleet file. The launcher sets `VLLM_MEDIA_CONNECTOR=http` for domain checks and `VLLM_MEDIA_URL_ALLOW_REDIRECTS=0` to block redirects. See [Media URLs](../../concepts/security.md#media-urls).

Single-file checkpoints must end in `.gguf` and include `vllm-gguf-plugin` in `expected_packages`.

#### SGLang

`connector` must be `mooncake`. `expected_packages` requires `sglang` and `mooncake-transfer-engine` (which may carry a CUDA build suffix such as `-cuda13`). The launcher rejects `runtime.role` because the router assigns roles at runtime.

| Field | Default | Values | Launch flag |
| --- | --- | --- | --- |
| `decode_cuda_graph_memory_gb` | Required | Above 0 | GPU memory in GB reserved when an engine switches to decode |
| `block_size` | `1` | `1`, `16`, `32`, `64`, or `128` | `--page-size` |
| `max_sequences` | `256` | 1 to 256 | `--max-running-requests` |
| `context_length` | Backend default | At least 1 | `--context-length` |
| `tokenizer` | Backend default | Path | `--tokenizer-path` |
| `prefix_caching` | On | `true` or `false` | `--disable-radix-cache` when `false` |
| `kv_events` | On | `true` or `false` | `--kv-events-config`, with `buffer_steps` set to `1000` when `true` |

SGLang may cap running requests below `max_sequences`. See [Sequence limit](../../concepts/attestation.md#sequence-limit).

| `extra_args` | Options |
| --- | --- |
| With a value | `--mem-fraction-static`, `--chunked-prefill-size`, `--max-total-tokens`, `--max-prefill-tokens`, `--reasoning-parser`, `--tool-call-parser`, `--load-format`, `--disaggregation-ib-device`, `--mamba-ssm-dtype`, `--max-mamba-cache-size`, `--mamba-radix-cache-strategy`, `--decode-attention-backend`, `--prefill-attention-backend`, `--speculative-algorithm`, `--speculative-num-steps`, `--speculative-eagle-topk`, `--speculative-num-draft-tokens`, `--hicache-ratio`, `--hicache-size`, `--hicache-io-backend`, `--hicache-mem-layout`, `--hicache-write-policy`, `--flashinfer-allreduce-fusion-backend`, `--nccl-port` |
| Flags | `--trust-remote-code`, `--disable-decode-cuda-graph`, `--disable-prefill-cuda-graph`, `--enable-mixed-chunk`, `--disable-overlap-schedule`, `--enable-hierarchical-cache`, `--enforce-disable-flashinfer-allreduce-fusion` |

Each `extra_args` option may appear at most once. Allowed `environment` prefixes are `SGLANG_`, `MOONCAKE_`, and `MC_`. The SGLang launcher also reserves `SGLANG_HOST_IP`, `SGLANG_DISAGGREGATION_BOOTSTRAP_TIMEOUT`, `NARWHAL_SGLANG_BOOTSTRAP_HOST`, `NARWHAL_SGLANG_BOOTSTRAP_PORT`, and `NARWHAL_SGLANG_API_KEY`.

Narwhal rejects these SGLang flag combinations before launch:

- `--chunked-prefill-size` not divisible by `block_size`.
- `--mamba-radix-cache-strategy no_buffer` with `block_size` above `1`.
- Attention backends incompatible with `block_size`, such as `trtllm_mha` at `block_size` `1`.
- `--flashinfer-allreduce-fusion-backend` with `--enforce-disable-flashinfer-allreduce-fusion`.
- `--enable-hierarchical-cache` without prefix caching, or `--hicache-*` without `--enable-hierarchical-cache`.
- `--hicache-ratio` at or below `0`, or non-integer or negative `--hicache-size`.

SGLang requires a model directory.

SGLang requires an admin key to switch roles, so Narwhal passes the engine API key to both `--api-key` and `--admin-api-key`. Set `engineKey` in the secrets file on SSH hosts. On Kubernetes, the controller generates a key when `spec.engines.apiKeySecret` is unset.

#### TensorRT-LLM

`connector` accepts `ucx` (default) or `nixl`. `expected_packages` requires `tensorrt_llm`.

| Field | Default | Values | Launch flag or setting |
| --- | --- | --- | --- |
| `context_length` | Required | At least 1 | `--max_seq_len` |
| `max_sequences` | `64` | At least 1 | `--max_batch_size` |
| `block_size` | Backend default | `8`, `16`, `32`, `64`, or `128` | `kv_cache_config.tokens_per_block` in the engine configuration file |
| `tokenizer` | Backend default | Path | `--tokenizer` |
| `prefix_caching` | On | `true` or `false` | `--set kv_cache_config.enable_block_reuse=true` or `=false` |
| `kv_events` | Off | `false` | None (TensorRT-LLM does not publish KV cache events) |
| `kv_lease_s` | `60` | Integer, at least 6 | `kv_transfer_timeout_ms` in the engine configuration file |
| `memory_reserve_mib` | `8192` | Integer, at least 1 | Reserved GPU memory in MiB when `shared_device` or `bound_kv_cache` is set |
| `guided_decoding` | `true` | `true` or `false` | `guided_decoding_backend` in the engine configuration file (`xgrammar` when `true`) |
| `bound_kv_cache` | `false` | `true` or `false` | `true` requires `--free_gpu_memory_fraction` once in `extra_args` (above 0, at most 1) |

| `extra_args` | Options |
| --- | --- |
| With a value | `--free_gpu_memory_fraction`, `--max_num_tokens`, `--reasoning_parser`, `--tool_parser`, `--chat_template` |
| Flags | `--trust_remote_code` |

The launcher passes `--max_num_tokens 8192` unless `extra_args` sets `--max_num_tokens`. Allowed `environment` prefixes are `TRTLLM_` and `TLLM_`. The TensorRT-LLM launcher also reserves `TRTLLM_UCX_INTERFACE`, `NARWHAL_TRTLLM_TRANSFER_HOST`, `NARWHAL_TRTLLM_TRANSFER_PORT`, and `NARWHAL_TRTLLM_API_KEY`.

Structured output requires `guided_decoding: true`. If `xgrammar` does not support the model's tokenizer, or the model directory is missing a tokenizer, the engine fails to start. Set `guided_decoding` to `false` for those models. The engine then ignores `response_format`.

TensorRT-LLM requires a model directory.

<a id="launch-record-of-one-engine"></a>

## Per-engine launch record

`narwhal deploy` renders a standalone launch record for each engine from its launch document entry. `narwhal-engine inspect-host` and `narwhal-engine prepare` read that file from `NARWHAL_ENGINE_LAUNCH_CONFIG`. Each record includes all fields of the launch entry plus:

| Field | Meaning |
| --- | --- |
| `schema`, `schema_version` | `narwhal.engine-launch` and `1`. |
| `role` | Engine role (`engine-<n>`). |
| `transfer.gpu_tls` | Resolved UCX GPU transport. |
| `transfer.net_devices` | Resolved device names with `${NARWHAL_FABRIC_INTERFACE}` expanded. |
| `environment` | `gpu_visibility_env` (set to comma-joined `gpu_ids`) and `UCX_NET_DEVICES`. |

On SSH hosts, CUDA engines on the same host with `gpu_tls` set to `cuda` append peer engines' GPUs after their own in `CUDA_VISIBLE_DEVICES`. Engines configured with `shared_device` list only their own GPU.

In a single-host SSH fleet, Narwhal injects three extra `environment` variables into SGLang engines when every engine sets `gpu_tls` to `cuda`, omits `shared_device`, and lists all peer GPUs in `nvlink_peers`:

- `MOONCAKE_PROTOCOL=nvlink_intra`
- `SGLANG_MOONCAKE_CUSTOM_MEM_POOL=INTRA_NODE_NVLINK`
- `MC_INTRANODE_NVLINK=1`

If any engine already defines one of those variables in `runtime.environment`, Narwhal omits all three.

For the remaining variables `narwhal-engine` reads, see [Environment variables](environment.md#engine-role-environment).
