# Narwhal vs. NVIDIA Dynamo on Qwen4-35B-A3B-FP8

Evaluation record for Milestone 50 comparing Narwhal `v0.64.0`+ and NVIDIA Dynamo `v1.8.0` on one node with 8x NVIDIA B200 GPUs.

## Shared baseline

- **Hardware:** 1x 8-GPU NVIDIA B200 node (NVLink intra-node fabric)
- **Model:** `Qwen/Qwen4-35B-A3B-FP8` (`Qwen4MoeForConditionalGeneration`, 40 hybrid `full_attention` / `linear_attention` layers, 256 experts / 8 active, 20.5B PLE table)
- **Engine layout:** 8x `TP1` vLLM `0.35.0` engines (one GPU per engine), multi-token prediction (MTP) disabled to match Dynamo's `recipes/qwen4-35b-a3b/vllm/agg-b200/deploy.yaml`
- **KV transfer & state layout:** NIXL over NVLink `cuda_ipc` (verified via `UCX_PROTO_INFO=y`), `UCX_CUDA_IPC_CACHE=n`, `VLLM_SSM_CONV_STATE_LAYOUT=DS`
- **SLO targets (open-loop tracks):** `TTFT <= 2.1 s`, `TPOT <= 45 ms`

## Fairness rules

1. Both stacks use matched vLLM `0.35.0` engine flags, context length, KV cache dtype, and GPU memory utilization.
2. Closed-loop `InferenceX` sweeps (`--request-rate inf`) disable Narwhal's `slo.ttft_s` admission shedding so high-concurrency points measure raw throughput vs. per-user interactivity on identical terms.
3. `AgentX` runs enable `AIPERF_HTTP_X_DYNAMO_SESSION_ID_FROM_CORRELATION_ID=true` on Dynamo and perform a cold server restart before each concurrency level on both stacks.
4. Open-loop workload-shift runs compare Narwhal against Dynamo `8x` aggregated (its published B200 recipe), Dynamo `4/4` disaggregated, and Dynamo's best static disaggregated splits (`2/6` and `6/2`), alongside a fixed-`4/4` Narwhal control.

## Evaluation reports

| Track | File | Scope | Status |
| --- | --- | --- | --- |
| 1. Preflight & accuracy | [01-preflight-and-accuracy.md](01-preflight-and-accuracy.md) | Pinned image digests, launch flags, `8x7` `narwhal-check`, `cuda_ipc` verification, `lm-eval` (`gsm8k`, `gpqa_diamond`) | Pending |
| 2. InferenceX & AgentX | [02-inferencex-and-agentx.md](02-inferencex-and-agentx.md) | Unmodified `infx.bench fixed-seq` (`1K/1K`, `8K/1K`, `1K/8K`) and 1-hour `AgentX` (`16, 32, 64, 128`) | Pending |
| 3. Live workload shifts | [03-live-workload-shifts.md](03-live-workload-shifts.md) | Dynamo `2/6`–`6/2` split sweep, continuous forward & reverse `8K/1K -> 1K/8K -> Agentic -> Burst`, `Wh / 1k goodput tokens` | Pending |
| 4. Overload, recovery & rollout | [04-overload-recovery-and-rollout.md](04-overload-recovery-and-rollout.md) | `0.7x -> 1.4x -> 0.7x` overload step, prefill/decode `SIGKILL` recovery, live `narwhal deploy roll`, control-plane footprint | Pending |
