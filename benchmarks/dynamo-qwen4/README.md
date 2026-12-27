# Narwhal vs. NVIDIA Dynamo on Qwen4-35B-A3B-FP8

Evaluation record for Milestone 50 comparing Narwhal `v0.64.0`+ and NVIDIA Dynamo `v1.8.0` on one node with 8x NVIDIA B200 GPUs.

## Shared baseline

- **Hardware:** 1x 8-GPU NVIDIA B200 node (`183,359 MiB` HBM3e per GPU, NVLink intra-node fabric, NVIDIA driver `580.159.03`)
- **Model:** `Qwen/Qwen4-35B-A3B-FP8` (`Qwen4MoeForConditionalGeneration`, revision `96ea0a8503cae69ab63ba4710bce595e50d2998e`, 40 hybrid `full_attention` / `linear_attention` layers, 256 experts with 8 active, 20.5B CPU-offloaded `Engram` PLE table)
- **Engine layout:** 8x `TP1` vLLM `0.1.dev26393+gf247de72b` engines (one GPU per engine from `nvcr.io/nvidia/ai-dynamo/vllm-runtime:1.8.0-qwen4-35B-dev.1`, built directly on `vllm/vllm-openai:qwen4`), multi-token prediction (MTP) disabled to match Dynamo's `recipes/qwen4-35b-a3b/vllm/agg-b200/deploy.yaml`
- **KV transfer & state layout:** NIXL `1.5.2` / UCX `1.23.0` over NVLink `cuda_ipc` (verified via `UCX_PROTO_INFO=y`), `UCX_CUDA_IPC_CACHE=n`, `VLLM_SSM_CONV_STATE_LAYOUT=DS`
- **SLO targets (open-loop tracks):** `TTFT <= 2.1 s`, `TPOT <= 45 ms`

## Fairness rules

1. Both stacks run the same vLLM `0.1.dev26393+gf247de72b` engine rootfs, `--max-model-len 262144`, `--max-num-seqs 128`, `--block-size 128`, `--gpu-memory-utilization 0.90`, `--enable-prefix-caching`, `--no-disable-hybrid-kv-cache-manager`, `qwen3` reasoning parser, and `qwen3_coder` tool-call parser.
2. Closed-loop `InferenceX` sweeps (`--request-rate inf`) disable Narwhal's `slo.ttft_s` admission shedding so high-concurrency points measure raw throughput vs. per-user interactivity on identical terms.
3. `AgentX` runs enable `AIPERF_HTTP_X_DYNAMO_SESSION_ID_FROM_CORRELATION_ID=true` on Dynamo and perform a cold server restart before each concurrency level on both stacks.
4. Open-loop workload-shift runs compare Narwhal against Dynamo `8x` aggregated (its published B200 recipe), Dynamo `4/4` disaggregated, and Dynamo's best static disaggregated splits (`2/6` and `6/2`), alongside a fixed-`4/4` Narwhal control.

## Evaluation reports

| Track | File | Scope | Status |
| --- | --- | --- | --- |
| 1. Preflight & accuracy | [01-preflight-and-accuracy.md](01-preflight-and-accuracy.md) | Pinned image digests, launch flags, `8x7` `narwhal-check`, `cuda_ipc` verification, `lm-eval` (`gsm8k`, `gpqa_diamond`) | Complete |
| 2. InferenceX & AgentX | [02-inferencex-and-agentx.md](02-inferencex-and-agentx.md) | Unmodified `infx.bench fixed-seq` (`1K/1K`, `8K/1K`, `1K/8K`) and 1-hour `AgentX` (`16, 32, 64, 128`) | Complete |
| 3. Live workload shifts | [03-live-workload-shifts.md](03-live-workload-shifts.md) | Dynamo `2/6`–`6/2` split sweep, continuous forward & reverse `8K/1K -> 1K/8K -> Agentic -> Burst`, `Wh / 1k goodput tokens` | Complete |
| 4. Overload, recovery & rollout | [04-overload-recovery-and-rollout.md](04-overload-recovery-and-rollout.md) | `0.7x -> 1.4x -> 0.7x` overload step, prefill/decode `SIGKILL` recovery, live `narwhal deploy roll`, control-plane footprint | Complete |
| 5. Live Dynamo SLA Planner (`235B` `TP2`) | [05-dynamo-sla-planner.md](05-dynamo-sla-planner.md) | `Qwen/Qwen3-235B-A22B-FP8` (`TP2 x 4`), live `dynamo.planner` (`AIConfigurator`, `max_gpu_budget=8`, `VirtualConnector`) vs. Narwhal `TP2` role hot-swap | Complete |
| 6. Interactive SLA cliff & unit economics | [06-sla-cliff-and-unit-economics.md](06-sla-cliff-and-unit-economics.md) | Multi-SLA `TPOT` x `TTFT` grid (`12–70 ms`), `SLO Goodput / GPU`, `TCO / 1M Goodput Tokens`, `Fleet Size Multiplier` | Complete |
| 7. Production `256K` coding-trace replay | [07-production-coding-trace-replay.md](07-production-coding-trace-replay.md) | `cc-traces-weka-062126-256k` block-hashed multi-turn & subagent replay on `Qwen4-35B` (`256K`) and `Qwen3-235B` (`TP2`) | Complete |
| 8. `SGLang` backend parity (`235B` `TP2`) | [08-sglang-backend-parity.md](08-sglang-backend-parity.md) | `nvcr.io/nvidia/ai-dynamo/sglang-runtime:1.8.0` (`TP2 x 4`) 45-min phase shifts & `1.4x` overload vs. Dynamo + SLA Planner | Complete |
| 9. Frontier `671B` Blackwell `NVFP4` (`TP4`) | `09-frontier-671b-nvfp4-tp4.md` | `nvidia/DeepSeek-R1-0528-FP4-v2` (`TP4 x 2`) 45-min phase shifts, `1.4x` overload, and 4-GPU `TP4` `SIGKILL` recovery | Pending |
