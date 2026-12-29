---
description: Reproduce the 8-GPU NVIDIA B200 comparison between Narwhal and NVIDIA Dynamo across vLLM, SGLang, workload shifts, coding traces, overload spikes, and fault recovery.
type: guide
---

# Comparing Narwhal with NVIDIA Dynamo

Reproduce the 8-GPU NVIDIA B200 benchmark suite comparing Narwhal and NVIDIA Dynamo `v1.8.0`. The suite tests static throughput, prefill-to-decode workload shifts, `256K`-context coding traces, `1.4x` overload spikes, engine crash recovery, rolling upgrades, and unit economics.

Raw result tables and phase summaries are in the [8x B200 Dynamo benchmark directory](https://github.com/narwhal-inference/Narwhal/blob/main/benchmarks/dynamo-b200/README.md).

## Prerequisites

- One Linux host with 8x NVIDIA B200 GPUs (183,359 MiB HBM3e per GPU) connected over intra-node NVLink. Install NVIDIA driver 580.159.03 or newer and Docker with the NVIDIA Container Toolkit.
- NVIDIA Data Center GPU Manager (DCGM) Exporter running on the GPU host. `tools/measurement/benchmark_runner.py` scrapes 1 Hz hardware joule counters (`DCGM_FI_DEV_TOTAL_ENERGY_CONSUMPTION`) and streaming multiprocessor (SM) occupancy.
- A management workstation with `narwhal` v0.64.0 or newer, Python 3.12 or newer, and SSH access to the GPU host.
- Local model checkpoints staged on NVMe storage:
    - `Qwen/Qwen4-35B-A3B-FP8` (TP1 x 8, hybrid full and linear attention mixture-of-experts (MoE), 262,144-token context)
    - `Qwen/Qwen3-235B-A22B-FP8` (TP2 x 4, 222.6 GiB FP8 MoE, 32,768-token context)
    - `nvidia/DeepSeek-R1-0528-FP4-v2` (TP4 x 2, 671B Blackwell NVFP4 Multi-head Latent Attention (MLA) MoE, 32,768-token context)

## Fairness and isolation rules

Apply identical images, runtime settings, cold-start cleanup, and client headers across both stacks:

1. Run both stacks on the same pinned container image for each track:
    - `Qwen4-35B-A3B-FP8` (vLLM): `nvcr.io/nvidia/ai-dynamo/vllm-runtime:1.8.0-qwen4-35B-dev.1`
    - `Qwen3-235B-A22B-FP8` and `DeepSeek-R1-0528-FP4-v2` (vLLM): `nvcr.io/nvidia/ai-dynamo/vllm-runtime@sha256:1f14c8c30c9d67b1d34ffd9df2b56749280c3387614360c5a83105b56788f315`
    - `Qwen3-235B-A22B-FP8` (SGLang): `nvcr.io/nvidia/ai-dynamo/sglang-runtime@sha256:4bfaf631eb99e1dfd8de6d47e54aa6906c1a6d5ebe890be69c68f534f95735a1`
2. Match tensor parallelism, `--max-model-len`, `--max-num-seqs` (or `--max-running-requests`), page size, KV cache dtype, memory fraction, and prefix caching across Narwhal and Dynamo.
3. Stop all containers before every run and confirm `0 MiB` used memory across all 8 GPUs:

    ```bash
    nvidia-smi --query-gpu=index,memory.used --format=csv,noheader
    ```

    Wait until all 8 rows report `0 MiB`. After launching the next configuration, send 8 warmup requests before starting timed measurements.
4. Forward session affinity on stateful Dynamo runs (`dynamo.frontend --router-mode kv`) by setting `AIPERF_HTTP_X_DYNAMO_SESSION_ID_FROM_CORRELATION_ID=true` on `AgentX` and passing `--send-session-header` on coding-trace replays.
5. Raise `slo.ttftS` above closed-loop queue times only during unbounded `InferenceX` sweeps (`--request-rate inf`). Restore the target `slo.ttftS` before every open-loop SLO run.

## Step 1: Qualify the Narwhal fleet and verify KV transport

1. Write a `NarwhalFleet` manifest for the model and tensor-parallel width. Set `gpusPerEngine` to `1` (TP1 x 8 on `Qwen4-35B`), `2` (TP2 x 4 on `Qwen3-235B`), or `4` (TP4 x 2 on `DeepSeek-R1-0528-FP4-v2`). This example configures four TP2 `Qwen3-235B-A22B-FP8` engines on vLLM:

    ```yaml
    apiVersion: narwhal-inference.com/v1alpha1
    kind: NarwhalFleet
    metadata:
      name: fleet
    spec:
      engines:
        image: "nvcr.io/nvidia/ai-dynamo/vllm-runtime@sha256:1f14c8c30c9d67b1d34ffd9df2b56749280c3387614360c5a83105b56788f315"
        model:
          name: "Qwen/Qwen3-235B-A22B-FP8"
          treeSha256: "<checkpoint-tree-sha256>"
        gpusPerEngine: 2
        nodes:
          - node: "node-1"
          - node: "node-1"
          - node: "node-1"
          - node: "node-1"
        launch:
          - name: "NARWHAL_ENGINE_BACKEND"
            value: "vllm"
          - name: "NARWHAL_CONTEXT_LENGTH"
            value: "32768"
          - name: "NARWHAL_MAX_SEQUENCES"
            value: "128"
          - name: "NARWHAL_BLOCK_SIZE"
            value: "128"
          - name: "NARWHAL_ENGINE_ARGS"
            value: '["--gpu-memory-utilization", "0.90"]'
          - name: "NARWHAL_ENGINE_ENV"
            value: '{"UCX_PROTO_INFO": "y", "UCX_CUDA_IPC_CACHE": "n"}'
      slo:
        ttftS: "2.5"
        tpotS: "0.070"
        routerOverheadS: "0.05"
      controller:
        minPrefill: 1
        minDecode: 1
        openingPrefill: 2
        advisory: false
    ```

    Replace `<checkpoint-tree-sha256>` with the digest that `narwhal deploy init` generates for your staged checkpoint directory.

    For SGLang, set `NARWHAL_ENGINE_BACKEND` to `"sglang"`, `NARWHAL_BLOCK_SIZE` to `"64"`, `NARWHAL_DECODE_CUDA_GRAPH_MEMORY_GB` to `"4"`, and `NARWHAL_ENGINE_ARGS` to `'["--mem-fraction-static", "0.88"]'`. For `DeepSeek-R1-0528-FP4-v2` (TP4 x 2), set `gpusPerEngine` to `4` with two `node-1` entries and set `NARWHAL_KV_CACHE_DTYPE` to `"fp8"`.

2. Deploy and qualify the fleet:

    ```bash
    narwhal deploy run
    ```

    Confirm `preflight` passes every directed KV transfer pair (`56 / 56` on TP1 x 8, `12 / 12` on TP2 x 4, and `2 / 2` on TP4 x 2). Check engine logs for `cuda_ipc` on vLLM NIXL or `INTRA_NODE_NVLINK` on SGLang Mooncake.

## Step 2: Launch the NVIDIA Dynamo baselines

Start `nats-server -js` (`127.0.0.1:4222`) and `etcd` (`127.0.0.1:2379`), then launch `dynamo.frontend` and engine processes inside the same pinned runtime image.

### Aggregated mode

For 8x TP1, 4x TP2, or 2x TP4 aggregated fleets, start `python3 -m dynamo.frontend --http-port 8600 --router-mode kv`. Launch each engine with `python3 -m dynamo.vllm` (or `python3 -m dynamo.sglang`) without `--disaggregation-mode` so engines publish ZeroMQ (ZMQ) KV events to the router.

### Static disaggregated mode

For fixed splits (`4/4`, `2/6`, `6/2`, `2/2`, or `1/1`), pass `--disaggregation-mode prefill` with `kv_role: kv_producer` to prefill engines (or `--disaggregation-transfer-backend mooncake` on SGLang). Pass `--disaggregation-mode decode` with `kv_role: kv_consumer` to decode engines. List each engine's assigned GPU indices first in `CUDA_VISIBLE_DEVICES`, followed by peer GPU indices, so intra-node NVLink CUDA inter-process communication (IPC) resolves peer handles.

### Live Dynamo SLA Planner

For the live Dynamo service-level agreement (SLA) Planner on TP2 x 4 `Qwen3-235B`, start Prometheus scraping `dynamo.frontend` and set `DYN_FPM_TRACE=1` on every engine. Attach a `VirtualConnectorClient` actuator on namespace `dynamo` with `--release-pinned-peers` to recycle colocated CUDA IPC peer mappings when stopping engines. Then run `python3 -m dynamo.planner` with `optimization_target: "sla"`, `min_gpu_budget: 8`, `max_gpu_budget: 8`, `prefill_engine_num_gpu: 2`, and `decode_engine_num_gpu: 2`.

## Step 3: Run closed-loop throughput and 1-hour AgentX suites

1. Check model accuracy with `lm_eval` (`gsm8k` 5-shot and `gpqa_diamond` 0-shot) against `/v1/completions` and `/v1/chat/completions` before starting performance sweeps.
2. Run unmodified `InferenceX` `fixed-seq` (`1K/1K`, `8K/1K`, `1K/8K`) across concurrencies `4, 8, 16, 32, 64, 128` to map the raw throughput vs. per-user interactivity (`tok/s/user`) Pareto frontier.
3. Cold-restart the serving stack before each concurrency point (`16, 32, 64, 128`). Run 1-hour `AgentX` multi-turn tool-use sessions (`3,600 s` per point) to verify long-horizon stream completion and prefix-cache stability.

## Step 4: Run multi-phase workload shifts, overload spikes, and fault recovery

### 45-minute continuous workload shifts

Write a 2,700 s four-phase JSON schedule for `tools/measurement/phase_trace.py` (`p8k_1k -> d1k_8k -> agentic -> burst`, plus the reverse phase order on `Qwen4-35B`). Run it with `tools/measurement/benchmark_runner.py` to sample 1 Hz DCGM energy and utilization:

```bash
PYTHONPATH=src:. python3 tools/measurement/benchmark_runner.py \
  --base http://127.0.0.1:8000 \
  --router-token-env NARWHAL_ROUTER_TOKEN \
  --model Qwen/Qwen3-235B-A22B-FP8 \
  --plan plan-phase-shift.json \
  --out results/narwhal-phase-shift
```

For Dynamo endpoints on vLLM, replace `--base` and `--router-token-env` with `--endpoint-url http://127.0.0.1:8600 --backend vllm`. Repeat `--engine-metrics http://127.0.0.1:<port>/metrics` for each engine's `DYN_SYSTEM_PORT` (for example, `8681` and `8682`).

When inspecting Narwhal role switches in `/narwhal/state`, report both timing figures separately:

| Metric | Definition | Observed B200 range |
| --- | --- | --- |
| Post-drain flip (`drained_s`) | Time to switch an idle engine's role once active requests finish | `0.0` to `0.3 ms` over local HTTP (`0 GiB` weight reload) |
| End-to-end phase reaction | Time from a phase boundary until the first switched engine serves its new role. Covers demand hysteresis and in-flight request drain while all 8 GPUs keep serving. | `7.4` to `7.6 s` |

### 15-minute 1.4x overload spike

Run three consecutive 300 s `p8k_1k` windows (`900 s` total) at `0.7x -> 1.4x -> 0.7x` of steady capacity. `phase_trace.py score` reports `recovery_to_ttft_slo_s` (mean time to recovery (MTTR) after traffic returns to `0.7x`), HTTP 429 admission rejections, and `Wh / 1k` goodput tokens during the spike.

### Mid-flight engine SIGKILL and rolling upgrade

Under steady `0.7x` open-loop traffic, send `SIGKILL` to one active prefill engine or decode engine (`1` GPU on TP1 x 8, or `4` GPUs on TP4 x 2):

- On fleets with 3 or more engines, `PeerRelease` prompts surviving peers to unmap colocated CUDA IPC handles down to `6 MiB`. The restarted engine then rejoins automatically.
- On a 2-engine TP4 x 2 fleet, killing the sole prefill engine ejects it with zero HTTP 5xx errors. The router logs `no producer; recover with a whole-wave restart` instead of hitting out-of-memory (OOM) crash-loops over pinned HBM.

On SSH hosts, run `narwhal deploy roll` under continuous traffic to verify zero-drop rolling image promotion.

## Step 5: Replay unmodified 256K production coding traces

Replay timestamped multi-turn coding sessions and concurrent subagent fan-outs from `semianalysisai/cc-traces-weka-062126-256k` (`traces.jsonl`) with `tools/measurement/coding_trace_replay.py`:

```bash
PYTHONPATH=src:. python3 tools/measurement/coding_trace_replay.py run \
  --base http://127.0.0.1:8000 \
  --api-key-env NARWHAL_ROUTER_TOKEN \
  --model Qwen/Qwen3-235B-A22B-FP8 \
  --traces cc-traces-weka-062126-256k/traces.jsonl \
  --duration-s 600 \
  --max-sessions 144 \
  --max-total-tokens 32768 \
  --max-idle-gap-s 60 \
  --ttft-s 2.5 \
  --tpot-s 0.035 \
  --out results/coding-replay-narwhal
```

Add `--send-session-header` when targeting Dynamo at `http://127.0.0.1:8600`. For full `256K`-context runs on `Qwen4-35B-A3B-FP8`, set `--max-total-tokens 262144`, `--ttft-s 4.0`, and `--tpot-s 0.025`.

## Step 6: Score multi-SLA cliffs and unit economics

Run `phase_trace.py sweep-slo` on recorded `requests.jsonl` and `gpu-samples.json` files across TPOT thresholds from `12 ms` to `70 ms`. The command computes SLO goodput per GPU, fleet size multiplier, and `Wh / 1k` goodput tokens. It also computes total cost of ownership (TCO) per `1M` goodput tokens at a configured facility power usage effectiveness (PUE):

```bash
PYTHONPATH=src:. python3 tools/measurement/phase_trace.py sweep-slo \
  --phases phases.json \
  --requests results/dynamo-agg/phase/requests.jsonl \
  --reference-requests results/narwhal-phase-shift/phase/requests.jsonl \
  --gpu-samples results/dynamo-agg/gpu-samples.json \
  --gpu-exporters gpu-exporters.json \
  --gpus 8 \
  --gpu-hour-usd 4.50 \
  --kwh-usd 0.10 \
  --pue 1.25 \
  --ttft-grid 1.5,2.1,2.5 \
  --tpot-grid 0.012,0.015,0.020,0.025,0.035,0.045,0.070 \
  --out results/dynamo-agg/slo-cliff.json
```

`sweep-slo` counts tokens toward `goodput_tok_per_s_per_gpu` only from HTTP 200 completions that meet both TTFT and TPOT targets. It divides Narwhal's goodput by each baseline's goodput on the identical trace to report the price-independent `fleet_size_multiplier`.
