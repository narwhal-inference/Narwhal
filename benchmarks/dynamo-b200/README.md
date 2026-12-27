# Narwhal vs. NVIDIA Dynamo on 8x NVIDIA B200

Evaluation record for Milestone 50 comparing Narwhal `v0.64.0`+ and NVIDIA Dynamo `v1.8.0` across `35B`, `235B`, and `671B` models on `vLLM` and `SGLang` over one 8x NVIDIA B200 node.

## Shared baseline

- **Hardware:** 1x 8-GPU NVIDIA B200 node (`183,359 MiB` HBM3e per GPU, NVLink intra-node fabric, NVIDIA driver `580.159.03`, `1 Hz` DCGM hardware joule counters)
- **Models & tensor-parallel topologies:**
  - `Qwen/Qwen4-35B-A3B-FP8` (`TP1 x 8`, `262,144`-token context, 40 hybrid `full_attention` / `linear_attention` layers, 256 experts with 8 active, 20.5B CPU-offloaded `Engram` PLE table)
  - `Qwen/Qwen3-235B-A22B-FP8` (`TP2 x 4`, `32,768`-token context, `222.6 GiB` FP8 MoE checkpoint across both `vLLM` and `SGLang`, including live `dynamo.planner` SLA rescaling)
  - `nvidia/DeepSeek-R1-0528-FP4-v2` (`TP4 x 2`, `32,768`-token context, `671B` total / `37B` active MLA MoE, `385.0 GiB` Blackwell `NVFP4` weights with `FP8` MLA KV cache)
- **Pinned container digests:**
  - `Qwen4-35B-A3B-FP8` (`vLLM`): `nvcr.io/nvidia/ai-dynamo/vllm-runtime:1.8.0-qwen4-35B-dev.1` (`vllm 0.1.dev26393+gf247de72b`)
  - `Qwen3-235B-A22B-FP8` and `DeepSeek-R1-0528-FP4-v2` (`vLLM`): `nvcr.io/nvidia/ai-dynamo/vllm-runtime@sha256:1f14c8c30c9d67b1d34ffd9df2b56749280c3387614360c5a83105b56788f315` (`vllm 0.35.0`)
  - `Qwen3-235B-A22B-FP8` (`SGLang`): `nvcr.io/nvidia/ai-dynamo/sglang-runtime@sha256:4bfaf631eb99e1dfd8de6d47e54aa6906c1a6d5ebe890be69c68f534f95735a1` (`sglang 1.0.0`)
- **KV transfer & state layout:** NIXL / UCX over intra-node NVLink `cuda_ipc` on `vLLM` (`UCX_PROTO_INFO=y`, `UCX_CUDA_IPC_CACHE=n`) and Mooncake `nvlink_intra` (`INTRA_NODE_NVLINK`) on `SGLang`
- **Unit economics:** `$4.50 / GPU-hr` baseline (`$3.00` and `$6.50 / GPU-hr` sensitivity), `$0.10 / kWh`, `PUE = 1.25`

## Fairness rules

1. Both stacks run identical container root filesystems, context lengths, `--max-num-seqs` / `--max-running-requests`, page sizes, KV cache dtypes, GPU memory fractions, and prefix-caching settings on each track.
2. Every open-loop run starts from a verified `0 MiB` state across all 8 GPUs, completes an 8-request `HTTP 200` warmup before timed traffic, and confirms `0 MiB` across all 8 GPUs on teardown.
3. Closed-loop `InferenceX` sweeps (`--request-rate inf`) disable Narwhal's `slo.ttft_s` admission shedding so high-concurrency points measure raw throughput vs. per-user interactivity on identical terms.
4. `AgentX` and `cc-traces-weka-062126-256k` coding-trace runs pass session-affinity headers (`x-dynamo-session-id`) when targeting Dynamo so `dynamo.frontend --router-mode kv` exercises sticky KV routing.
5. Open-loop workload-shift runs compare Narwhal against Dynamo aggregated, Dynamo static disaggregated splits, and (on `Qwen3-235B` `TP2 x 4`) live `dynamo.planner` SLA rescaling on both `vLLM` and `SGLang`.

## Evaluation reports

| Track | File | Scope | Status |
| --- | --- | --- | --- |
| 1. Preflight & accuracy (`35B` `TP1`) | [01-preflight-and-accuracy.md](01-preflight-and-accuracy.md) | Pinned image digests, launch flags, `8x7` `narwhal-check`, `cuda_ipc` verification, `lm-eval` (`gsm8k`, `gpqa_diamond`) | Complete |
| 2. InferenceX & AgentX (`35B` `TP1`) | [02-inferencex-and-agentx.md](02-inferencex-and-agentx.md) | Unmodified `infx.bench fixed-seq` (`1K/1K`, `8K/1K`, `1K/8K`) and 1-hour `AgentX` (`16, 32, 64, 128`) | Complete |
| 3. Live workload shifts (`35B` `TP1`) | [03-live-workload-shifts.md](03-live-workload-shifts.md) | Dynamo `2/6`–`6/2` split sweep, continuous forward & reverse `8K/1K -> 1K/8K -> Agentic -> Burst`, `Wh / 1k goodput tokens` | Complete |
| 4. Overload, recovery & rollout (`35B` `TP1`) | [04-overload-recovery-and-rollout.md](04-overload-recovery-and-rollout.md) | `0.7x -> 1.4x -> 0.7x` overload step, prefill/decode `SIGKILL` recovery, live `narwhal deploy roll`, control-plane footprint | Complete |
| 5. Live Dynamo SLA Planner (`235B` `TP2` `vLLM`) | [05-dynamo-sla-planner.md](05-dynamo-sla-planner.md) | `Qwen/Qwen3-235B-A22B-FP8` (`TP2 x 4`), live `dynamo.planner` (`AIConfigurator`, `max_gpu_budget=8`, `VirtualConnector`) vs. Narwhal `TP2` role hot-swap | Complete |
| 6. Interactive SLA cliff & unit economics | [06-sla-cliff-and-unit-economics.md](06-sla-cliff-and-unit-economics.md) | Multi-SLA `TPOT` x `TTFT` grid (`12–70 ms`), `SLO Goodput / GPU`, `TCO / 1M Goodput Tokens`, `Fleet Size Multiplier` | Complete |
| 7. Production `256K` coding-trace replay | [07-production-coding-trace-replay.md](07-production-coding-trace-replay.md) | `cc-traces-weka-062126-256k` block-hashed multi-turn & subagent replay on `Qwen4-35B` (`256K`) and `Qwen3-235B` (`TP2`) | Complete |
| 8. `SGLang` backend parity (`235B` `TP2`) | [08-sglang-backend-parity.md](08-sglang-backend-parity.md) | `nvcr.io/nvidia/ai-dynamo/sglang-runtime:1.8.0` (`TP2 x 4`) 45-min phase shifts & `1.4x` overload vs. Dynamo + SLA Planner | Complete |
| 9. Frontier `671B` Blackwell `NVFP4` (`TP4`) | [09-frontier-671b-nvfp4-tp4.md](09-frontier-671b-nvfp4-tp4.md) | `nvidia/DeepSeek-R1-0528-FP4-v2` (`TP4 x 2`) 45-min phase shifts, `1.4x` overload, and 4-GPU `TP4` `SIGKILL` recovery | Complete |
