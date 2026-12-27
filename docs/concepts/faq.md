---
description: Answer common engineering questions on role switching, disaggregated layouts, KV transfer fabrics, fleet homogeneity, and router failover.
type: concept
---

# Technical FAQ

Review how Narwhal switches engine roles in place, transfers KV cache blocks across hosts, enforces homogeneous fleets, and handles primary-standby router failover.

## Role switching without reloading weights

Every engine loads the model checkpoint once at startup and keeps those weights in memory across role changes. When the role controller reassigns an engine, active requests finish on their current engine. New requests follow the updated split.

On vLLM, TensorRT-LLM, and llama.cpp, each engine starts ready to serve either phase, and the router updates its local pool assignment directly. On SGLang with Mooncake, the role controller holds the chosen engine out of new placements until active requests finish. Once the engine is idle, the router calls its role-switch endpoint in place.

See [Role control](role-control.md) for demand scoring and [Engine backends](../reference/backends.md#role-models) for per-backend role models.

## Comparison with other serving layouts

Four layouts serve large language model (LLM) traffic across identical engines:

| Layout | Prefill and decode isolation | Response to workload shifts | Weight reload during resize |
| --- | --- | --- | --- |
| Aggregated serving | None. Long prompts share compute with active decode batches. | Every engine runs both phases at all times. | None. |
| Static disaggregation | Dedicated prefill and decode pools protect decode step times. | Fixed at launch. One pool can saturate while the other idles. | Manual redeploy. |
| Restart-based planners | Dedicated pools per phase. | Stops and respawns engines in the gaining pool over minutes. | Full reload on each moved engine. |
| Narwhal role hot-swap | Dedicated pools per phase, with optional bounded lending. | Reassigns running engines as prompt and output ratios shift. | None (0 GiB reloaded). |

See [Architecture](architecture.md#disaggregated-serving-with-role-changes) for request flow diagrams across all four layouts.

## Interconnects for KV handoff

Prefill engines transfer prompt KV blocks directly to decode engines without passing cache bytes through `narwhal-serve`. GPU fleets use Unified Communication X (UCX) over Transmission Control Protocol (TCP) or remote direct memory access (RDMA), while llama.cpp uses shared files:

| Layout | Setting | Interconnect and constraints |
| --- | --- | --- |
| Single-host SSH GPUs | `ucx_tcp` | `discover` selects `ucx_tcp` with GPU transport `cuda` or `rocm` over NVLink or host memory. Without NVLink, `narwhal deploy init` caps context at 8,192 tokens. |
| Single-host Kubernetes GPUs | `ucx_tcp` | Engine pods set GPU transport to `cuda_copy` or `rocm_copy` with `UCX_SHM_DEVICES=none` and copy KV blocks through host memory. |
| Multi-host RDMA | `ucx_rdma` | `discover` selects `ucx_rdma` when every engine host has an active InfiniBand or RDMA over Converged Ethernet (RoCE) host channel adapter (HCA) port. |
| Multi-host Ethernet | `ucx_tcp` | `discover` selects `ucx_tcp` when any engine host doesn't have an active HCA port. `narwhal deploy init` caps context at 8,192 tokens unless overridden. |
| llama.cpp shared storage | `slot-file` | The router saves and restores prompt slots through a shared local directory or a Kubernetes `ReadWriteMany` volume. |

On SSH and Kubernetes GPU fleets, `fabric-budget` and `fabric-edge` verify cross-host transfer bitrate against the workload budget. `preflight` then verifies live KV handoffs across directed engine pairs and checks `slo.ttft_s`. See [KV handoff](kv-handoff.md), [KV transfer and fabrics](../integrations/kv-transfer.md), and [Fabric qualification](fabric-qualification.md).

## Homogeneous fleet requirements

Every serving fleet runs homogeneous engines:

- One model checkpoint digest (`spec.engines.model.treeSha256`), model dtype, and KV cache dtype (`NARWHAL_KV_CACHE_DTYPE`).
- One engine backend (`vllm`, `sglang`, `trtllm`, or `llamacpp`) and one KV connector (`nixl`, `mooncake`, `ucx`, or `slot-file`).
- One GPU model, one GPU count (`spec.engines.gpusPerEngine`), and one tensor-parallel size (`NARWHAL_TENSOR_PARALLEL_SIZE`) across all engines.

`narwhal deploy plan` rejects mixed GPU models, GPU counts, or tensor-parallel sizes. Each engine's sidecar (`narwhal-attest`) serves signed process and runtime evidence. When `engine_contract` is set, `narwhal-serve` verifies that attestation against the fleet contract before placing work on the engine.

During an SSH rolling upgrade (`narwhal deploy roll`), two attested builds with the same model and KV layout serve together while roles stay locked. The router keeps KV handoffs and prefix-cache keys within each build until every engine finishes upgrading. See [Engine attestation](attestation.md), [Engine backends](../reference/backends.md#checkpoint-and-kv-cache-formats), and [Upgrading a fleet](../operate/upgrade.md).

## Router data path and failover

`narwhal-serve` handles HTTP admission, prompt tokenization, engine selection, and streamed token responses. It never touches KV cache tensors. During deployment verification, Narwhal checks that median per-request router overhead stays within `slo.routerOverheadS` (0.05 s by default on SSH and Kubernetes).

For router high availability, run a primary and standby `narwhal-serve` pair behind a health-checking load balancer:

- Both routers share one lease store (`narwhal-witness`, a Kubernetes `Lease`, or a shared lease file).
- The primary writes its control-state handoff to disk after each monitoring pass and urgent role change.
- Every `--standby-probe-interval` seconds, the standby checks `/ready` and fetches a hash-based message authentication code (HMAC-SHA256) signed handoff from `/narwhal/handoff`.
- If the primary loses lease contact, it stops controlling the fleet `--lease-safety-margin` seconds before lease expiry.
- When the primary releases the lease on shutdown or the lease expires, the standby acquires the next epoch. It restores the handoff, raises sidecar lease fences, verifies engine identities, and takes over as primary.

See [Router lease and failover](router-failover.md) and [Architecture](architecture.md#path-of-one-request).

## When disaggregation or role switching adds little

Disaggregation and role switching help when prefill stalls active decode batches or when prompt-to-output ratios shift over time. Expect little or no gain in four cases:

| Workload or layout | Why disaggregation or role switching adds little |
| --- | --- |
| Short prompts and short replies | Prefill finishes in a few milliseconds without stalling decode batches, so aggregated engines avoid KV transfer overhead. |
| Stationary traffic or small models with sticky prefixes | Fixed splits already match stationary ratios. Small models with large free KV pools and sticky multi-turn sessions favor aggregated prefix caches unless strict decode TPOT applies. |
| Two-engine fleets (1:1) | `controller.min_prefill` and `controller.min_decode` require at least 1 engine per role, fixing two engines at 1:1. Decode isolation and admission run, while resizing needs 3 or more engines. |
| Under-provisioned cross-host Ethernet | If cross-host TCP bandwidth cannot carry KV blocks within budget, `fabric-edge` fails the bitrate check or `preflight` fails `slo.ttft_s`. Single-host aggregated engines fit better. |

See [Role control](role-control.md#roles-and-splits), [Fabric qualification](fabric-qualification.md), and [Running a capacity trial](../measure/capacity-trial.md) to test a workload against your latency targets.
