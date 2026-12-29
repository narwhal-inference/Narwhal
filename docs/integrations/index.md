---
description: Connect Narwhal to inference engines, KV transfer fabrics, OpenAI clients, gateways, monitoring stacks, and model storage.
type: guide
hide:
  - toc
---

# Integrations

Choose an engine backend and KV transfer fabric for your fleet, then connect clients, Kubernetes gateways, monitoring, and model storage.

## Inference engines

Narwhal routes prefill and decode requests across four engine backends. Every engine in a fleet runs the same backend and KV connector. See [Engine backends](../reference/backends.md) for tested image digests, capability flags, and request limits.

| Engine | Default connector | Role switching | Cache events | Targets | Supported features |
| --- | --- | --- | :---: | --- | --- |
| [vLLM](vllm.md) | `nixl` | Router-assigned | Yes | SSH, Kubernetes, local | Default GPU backend on CUDA and ROCm, image inputs, GGUF checkpoints |
| [SGLang](sglang.md) | `mooncake` | Engine-held (idle only) | Yes | SSH, Kubernetes, local | Concurrent KV transfer, admin-key role switches, intra-node NVLink pooling |
| [TensorRT-LLM](trtllm.md) | `ucx` (`nixl` optional) | Router-assigned | No | SSH, Kubernetes, local | `xgrammar` guided decoding, single-leg routing for one-token replies |
| [llama.cpp](llamacpp.md) | `slot-file` | Router-assigned | No | Local, Kubernetes `directEngines`, manual | File-backed KV handoffs on CPU, Apple silicon Metal, and local CUDA |

## KV transfer and fabrics

Prefill engines transfer prompt KV blocks directly to decode engines over Unified Communication X (UCX) on TCP or RDMA, intra-node NVLink, or shared `slot-file` storage. See [KV transfer and fabrics](kv-transfer.md) to select a connector, reserve UCX ports, and configure RDMA or intra-node GPU links.

## Clients, gateways, monitoring, and storage

<div class="grid cards" markdown>

-   [OpenAI-compatible clients](clients.md)

    ---

    Connect OpenAI SDKs and HTTP clients, handle mid-stream errors and retries, and follow backend request limits.

-   [Gateway API and Istio](gateway.md)

    ---

    Expose a Kubernetes fleet with an `HTTPRoute` to HAProxy or an Inference Extension `InferencePool` and endpoint picker.

-   [Prometheus Operator and DCGM](monitoring.md)

    ---

    Connect to `kube-prometheus-stack`, route alerts to Alertmanager, and scrape NVIDIA DCGM GPU metrics.

-   [Model storage](model-storage.md)

    ---

    Fetch checkpoints from Hugging Face Hub or S3-compatible buckets, verify digests, and configure Kubernetes model volumes.

</div>
