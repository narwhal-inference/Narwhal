# Track 1: Preflight, NIXL `cuda_ipc` Verification, and Accuracy Parity

Status: **Complete** (Task 2, `#1367`).

## Pinned artifacts

`vllm/vllm-openai:v0.35.0` and `nvcr.io/nvidia/ai-dynamo/vllm-runtime:1.8.0` predate `Qwen4MoeForConditionalGeneration`. Dynamo's B200 Qwen4 recipe (`recipes/qwen4-35b-a3b/vllm/agg-b200/deploy.yaml`) specifies `nvcr.io/nvidia/ai-dynamo/vllm-runtime:1.8.0-qwen4-35B-dev.1`, built directly `FROM vllm/vllm-openai:qwen4` (`vllm 0.1.dev26393+gf247de72b`). Both stacks run this exact runtime image so vLLM, PyTorch, FlashInfer CuTe-DSL (`sm100a`), DeepGEMM, NIXL, and UCX binaries match bit-for-bit.

| Component | Image / Repository | Digest / Revision |
| --- | --- | --- |
| Model checkpoint | `Qwen/Qwen4-35B-A3B-FP8` | HF `96ea0a8503cae69ab63ba4710bce595e50d2998e`, `treeSha256` `487e3a0641fe1b938ae219ecc253b6c930668aaf9456e400eb3fbcc676f55dcb` (`54` files, `60,201,776,979` B) |
| Narwhal revision | `narwhal-inference/Narwhal` | `v0.64.0` + `#1366` + `#1367` (`ade1eed074d40a0f07d8ea54333695c5dbbf3bf4`) |
| Upstream vLLM base image | `vllm/vllm-openai:qwen4` | `sha256:63a160daa7b2c7eac713d2097c6d84d52d4ccf9a935788acdd610a563d39d286` (`vllm 0.1.dev26393+gf247de72b`, `torch 2.14.0+cu132`, `transformers 5.24.1`) |
| NVIDIA Dynamo runtime image | `nvcr.io/nvidia/ai-dynamo/vllm-runtime:1.8.0-qwen4-35B-dev.1` | `sha256:bdee49fcb3fd1b44a3b2f398f8e5f5ad86565ae9584f96c06a589053bd71a809` (`ai-dynamo 1.8.0`, commit `e11d92ee44055cd09b620b5426d198527b927b3d`, `nixl 1.5.2`, `ucx 1.23.0`) |
| Narwhal root-user wrapper | `FROM nvcr.io/nvidia/ai-dynamo/vllm-runtime@sha256:bdee49fc...` (`USER 0:0`, `ENV HOME=/root`) | `sha256:a9100101b17974bd0c03e449db40971529a894639cc9d2af8a86ce7f18b217b7` |
| Dynamo `nats` image | `nats` | `sha256:c8cd23806eef5b74ae49275e02282590800738cc8d90bfe094d5fe1298ac9fbb` |
| Dynamo `etcd` image | `bitnamilegacy/etcd` | `sha256:99b408c1527228ce83d47fd664c25402817151587f84caa81287613b3c0206fc` |
| SemiAnalysis `InferenceX` | `SemiAnalysisAI/InferenceX` | `a7d5629ba49b5cf54ba25c3c1b8c49046ebeea09` |
| `lm-evaluation-harness` | `EleutherAI/lm-evaluation-harness` | `b315ef3b05176acc9732bb7fdec116abe1ecc476` |

## Matched engine and router configuration

Each engine uses 1x NVIDIA B200 GPU (`183,359 MiB` HBM3e). Model weights occupy `36.27 GiB` per GPU (the 20.5B FP8 `Engram` PLE table offloads to pinned host DRAM), leaving `122.08 GiB` free KV cache per GPU (`5,387` hybrid blocks x `1,152` LCM tokens/block across 4 `MambaManager` groups, 1 `CircularBufferManager` group, and 1 `FullAttentionManager` group).

### Shared vLLM engine parameters

- `--model <model-dir> --served-model-name Qwen/Qwen4-35B-A3B-FP8 --trust-remote-code`
- `--tensor-parallel-size 1 --max-model-len 262144 --max-num-seqs 128 --block-size 128`
- `--gpu-memory-utilization 0.90 --enable-prefix-caching --no-disable-hybrid-kv-cache-manager`
- Reasoning parser `qwen3`, tool-call parser `qwen3_coder`, multi-token prediction (MTP) disabled
- Environment: `VLLM_SSM_CONV_STATE_LAYOUT=DS`, `UCX_CUDA_IPC_CACHE=n`, `UCX_PROTO_INFO=y`

### Stack-specific flags

- **Narwhal (`8x TP1`, adaptive `4P/4D` opening):**
  - `NARWHAL_ENGINE_ARGS`: `["--gpu-memory-utilization", "0.90", "--no-disable-hybrid-kv-cache-manager", "--reasoning-parser", "qwen3", "--enable-auto-tool-choice", "--tool-call-parser", "qwen3_coder"]`
  - `NARWHAL_ENGINE_ENV`: `{"VLLM_SERVER_DEV_MODE": "1", "UCX_CUDA_IPC_CACHE": "n", "UCX_PROTO_INFO": "y"}` (`Narwhal` sets `VLLM_SSM_CONV_STATE_LAYOUT=DS` and `NixlConnector` automatically)
  - `spec.slo`: `ttftS: "2.1"`, `tpotS: "0.045"`, `routerOverheadS: "0.05"`, `firstTokenMarginS: "0.8"`
  - `spec.profiling`: `prefillLens: [1024, 1300, 2300, 4096, 4300, 8192, 8300, 12300, 16384]`, `decodeInputLens: [4096, 8192, 16384]`, `decodeConcurrency: [16, 48, 128]`
- **NVIDIA Dynamo `8x` Aggregated:**
  - `python3 -m dynamo.frontend --http-port 8600 --router-mode kv --trust-remote-code`
  - 8x `python3 -m dynamo.vllm` workers (`--enable-multimodal --dyn-reasoning-parser qwen3 --dyn-tool-call-parser qwen3_coder --no-enable-log-requests`) publishing ZMQ KV events (`enable_kv_cache_events: true`) with `etcd` and `nats -js`
- **NVIDIA Dynamo `4/4` Disaggregated:**
  - `python3 -m dynamo.frontend --http-port 8600 --router-mode kv --trust-remote-code`
  - 4x prefill workers: `--disaggregation-mode prefill --kv-transfer-config '{"kv_connector":"NixlConnector","kv_role":"kv_producer"}'` + ZMQ KV events
  - 4x decode workers: `--disaggregation-mode decode --kv-transfer-config '{"kv_connector":"NixlConnector","kv_role":"kv_consumer"}'`
  - Container run with `--gpus all --ipc host --pid host --network host` and per-worker rotated `CUDA_VISIBLE_DEVICES` (`0,1,2,3,4,5,6,7` through `7,0,1,2,3,4,5,6`) so every worker initializes GPU `0` locally while retaining peer `cuda_ipc` visibility across all 8 GPUs.

## Qualification checklist and Narwhal preflight results

- [x] Narwhal `profile`, `calibrate`, and `preflight` (`8x7` directed engine pairs) pass on 8x `TP1` `Qwen/Qwen4-35B-A3B-FP8`.
  - **Forward-compatibility fixes (`ade1eed07`):** Updated `src/narwhal/backends/vllm/runtime.py` (`EngineCore` `collect_stats` parameter detection and vLLM `0.36` `KVCacheGroup.kv_cache_specs` / `manager_config` extraction) and `src/narwhal/backends/vllm/attestation.py` (vLLM `0.36` backend summary table regex), covered by unit tests in `tests/backends/`.
  - **Profile:** Prefill fit MAPE `2.6%–3.9%` (`16,384` tokens in `150.4 ms`); decode fit MAPE `3.92%–4.96%` (`4.97%–6.40%` CV MAPE).
  - **Calibrate (`narwhal.first-token-calibration`):** `168` groups (`56` directed pairs x `[256, 8192, 16384]` input tokens) x `10` samples = `1,680` disaggregated handoffs, `0` generation errors, `candidate_deadline_s = 0.671 s` (`1.676 s` total 16K first-token budget vs. `2.100 s` `slo.ttft_s`).
  - **Preflight (`narwhal.directed-kv-evidence`):** `56/56` directed engine pairs passed (`0.011–0.015 s` handoff first-token time, `failed: []`, `skipped: []`).
- [x] `UCX_PROTO_INFO=y` logs confirm `cuda_ipc` KV transfer on disaggregated requests for Narwhal (`2,058` disaggregated `HTTP 200` handoffs across the evaluation suite):

```text
[1798122074.851367] [<host>:2193430:0]   | 0..inf | zero-copy   | cuda_ipc/cuda                                  |
```

- [x] `UCX_PROTO_INFO=y` logs confirm `cuda_ipc` KV transfer on disaggregated requests for Dynamo `4/4` Disaggregated:

```text
[1798124075.788559] [<host>:2479746:0]   | 0..inf | zero-copy   | cuda_ipc/cuda                                  |
[1798124076.008417] [<host>:2479889:0]   | 0..inf | zero-copy   | cuda_ipc/cuda                                  |
[1798124082.617703] [<host>:2480032:0]   | 0..inf | zero-copy   | cuda_ipc/cuda                                  |
```

- [x] `/v1/completions` and `/v1/chat/completions` verified on Narwhal, Dynamo `8x` Aggregated, and Dynamo `4/4` Disaggregated.

## Accuracy parity (`infx.bench eval`)

Evaluated with `EleutherAI/lm-evaluation-harness` (`b315ef3b05176acc9732bb7fdec116abe1ecc476`) via `SemiAnalysisAI/InferenceX` `infx.bench eval` (`local-chat-completions`, `--apply_chat_template`, `num_concurrent=64`, `temperature=0`, `max_length=32768`; `gsm8k` `5-shot` `n = 1,319` with `max_tokens=16384`; `gpqa_diamond` `0-shot` `198 x 2` seeded repeats = `n = 396` with `max_tokens=28672` via `InferenceX`'s `lm_eval_sitecustomize.py`).

| Stack | Topology | `gsm8k` (`strict-match`) | `gsm8k` (`flexible-extract`) | `gpqa_diamond` (`strict-match`) |
| --- | --- | ---: | ---: | ---: |
| Narwhal | Adaptive (`4/4` opening) | `96.21% ± 0.53%` (`0.9621`) | `96.21% ± 0.53%` (`0.9621`) | `81.31% ± 1.96%` (`0.8131`) |
| NVIDIA Dynamo | `8x` Aggregated | `96.82% ± 0.48%` (`0.9682`) | `96.89% ± 0.48%` (`0.9689`) | `81.57% ± 1.95%` (`0.8157`) |
| NVIDIA Dynamo | `4/4` Disaggregated | `96.06% ± 0.54%` (`0.9606`) | `96.59% ± 0.50%` (`0.9659`) | `81.82% ± 1.94%` (`0.8182`) |

All three configurations match within `1.2x` standard error on `gsm8k` (`0.76` percentage-point spread across `1,319` items) and `0.3x` standard error on `gpqa_diamond` (`0.51` percentage-point spread, `2` items out of `396`).
