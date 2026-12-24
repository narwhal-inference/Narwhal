# Track 1: Preflight, NIXL `cuda_ipc` Verification, and Accuracy Parity

Status: **Pending execution** (Task 2, `#1367`).

## Pinned artifacts

| Component | Image / Commit | Digest / Version |
| --- | --- | --- |
| Model checkpoint | `Qwen/Qwen4-35B-A3B-FP8` | TBD |
| Narwhal release | `narwhal-inference` | `v0.64.0`+ |
| Narwhal vLLM engine image | `vllm/vllm-openai` | TBD |
| NVIDIA Dynamo runtime image | `nvcr.io/nvidia/ai-dynamo/vllm-runtime` | TBD |
| SemiAnalysis `InferenceX` | `SemiAnalysisAI/InferenceX` | TBD |
| `lm-evaluation-harness` | `EleutherAI/lm-evaluation-harness` | `b315ef3b0` |

## Qualification checklist

- [ ] Narwhal `profile`, `calibrate`, and `preflight` (`8x7` directed engine pairs) pass on 8x `TP1` `Qwen/Qwen4-35B-A3B-FP8`.
- [ ] `UCX_PROTO_INFO=y` logs confirm `cuda_ipc` KV transfer on disaggregated requests for Narwhal.
- [ ] `UCX_PROTO_INFO=y` logs confirm `cuda_ipc` KV transfer on disaggregated requests for Dynamo.
- [ ] `/v1/completions` and `/v1/chat/completions` verified on both stacks.

## Accuracy parity (`infx.bench eval`)

| Stack | Topology | `gsm8k` | `gpqa_diamond` |
| --- | --- | ---: | ---: |
| Narwhal | Adaptive (`4/4` opening) | TBD | TBD |
| NVIDIA Dynamo | `8x` Aggregated | TBD | TBD |
| NVIDIA Dynamo | `4/4` Disaggregated | TBD | TBD |
