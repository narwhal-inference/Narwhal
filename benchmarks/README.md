# Benchmarks

## Narwhal vs. NVIDIA Dynamo on 8x NVIDIA B200

The [8x B200 Dynamo suite](dynamo-b200/README.md) compares Narwhal `v0.64.0`+ and NVIDIA Dynamo `v1.8.0` across nine tracks on `35B`, `235B`, and `671B` models (`vLLM` and `SGLang`).

See [Comparing Narwhal with NVIDIA Dynamo](https://docs.narwhal-inference.com/measure/comparing-with-dynamo/) for reproduction steps and [narwhal-inference.com/evals](https://narwhal-inference.com/evals) for the interactive SLA cliff and fleet TCO explorer.

## Role control vs. aggregated serving across backends

Eight `Qwen/Qwen3.8-27B` bfloat16 engines (one GPU each, 32,768-token context) ran on one 8x NVIDIA B200 node. The benchmark runner compared role control (starting at 4/4), a fixed 4/4 split, and eight tuned aggregated engines. Each cell is the highest request rate (req/s) reaching 90% SLO attainment (2.1 s first token, 45 ms per output token):

| Backend | Configuration | Azure code | Azure conversation | BurstGPT | Mooncake conversation |
| --- | --- | --- | --- | --- | --- |
| vLLM v0.34.0 | Role control | **23.81** | **68.77** | **445.36** | **12.71** |
| vLLM v0.34.0 | Fixed split (4/4) | 14.27 | **68.77** | **445.36** | 10.38 |
| vLLM v0.34.0 | Aggregated | 6.82 | 56.15 | **445.36** | 10.38 |
| SGLang 1.0.0 | Role control | **17.48** | **56.15** | **296.91** | **12.71** |
| SGLang 1.0.0 | Fixed split (4/4) | 11.65 | **56.15** | **296.91** | 8.47 |
| SGLang 1.0.0 | Aggregated | 5.18 | 45.85 | **296.91** | 1.67 |
| TensorRT-LLM 1.4.0rc5 | Role control | **26.21** | 56.15 | **363.64** | **12.71** |
| TensorRT-LLM 1.4.0rc5 | Fixed split (4/4) | 14.27 | **68.77** | **363.64** | 10.38 |
| TensorRT-LLM 1.4.0rc5 | Aggregated | 6.34 | 56.15 | 296.91 | 8.47 |

Role control reached a higher rate than aggregated serving, beyond the multi-run spread, on three traces for vLLM and SGLang, and on two for TensorRT-LLM.
