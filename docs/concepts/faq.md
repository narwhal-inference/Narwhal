---
description: Answers to common engineering questions on role hot-swapping, disaggregation trade-offs, KV transfer fabrics, fleet homogeneity, and router failover.
type: concept
---

# Technical FAQ

Answers to common engineering questions about Narwhal's serving architecture, hardware requirements, and operating boundaries. Each section links to the concept or reference page with full configuration details.

## How does Narwhal switch an engine's role without reloading weights?

Every engine loads the model checkpoint once at startup and keeps those weights in GPU memory across role changes. When the role controller moves an engine between prefill and decode, active requests finish on their current engine while new arrivals follow the updated split.

On `vllm`, `trtllm`, and `llamacpp`, each engine starts ready to serve either phase. The router updates its local pool assignment without calling a role endpoint on the engine. On `sglang` with `mooncake`, the router waits until active requests on the engine finish and then calls the engine's role-switch endpoint in place.

See [Role control](role-control.md) for demand scoring and [Engine backends](../reference/backends.md#role-models) for per-backend role models.

## How does Narwhal compare with aggregated serving, fixed splits, and restart-based planners?

The table compares four ways to serve LLM traffic across identical GPUs:

| Approach | Prefill and decode isolation | Response to workload shifts | Weight reload during resize |
| --- | --- | --- | --- |
| Aggregated serving | None. Long prompts share compute with active decode batches. | Every engine runs both phases at all times. | None. |
| Static disaggregation | Dedicated prefill and decode pools protect decode step times. | Fixed at launch. One pool can saturate while the other idles. | Manual redeploy. |
| Restart-based planners | Dedicated pools per phase. | Stops and respawns engines in the gaining pool over minutes. | Full reload on each moved engine. |
| Narwhal role hot-swap | Dedicated pools per phase, with optional bounded lending. | Reassigns running engines as prompt and output ratios shift. | None (`0 GiB` reloaded). |

See [Architecture](architecture.md#disaggregated-serving-with-role-changes) for request flow diagrams across all four layouts.

## What network or GPU interconnect does KV handoff require?

Prefill engines transfer prompt KV blocks directly to decode engines without routing cache bytes through `narwhal-serve`:

| Fleet topology | Transport | Interconnect and constraints |
| --- | --- | --- |
| Single-host GPUs | `ucx_tcp` with peer GPU IPC | Transfers KV blocks over NVLink (`cuda_ipc` on vLLM and TensorRT-LLM, or intra-node NVLink on SGLang Mooncake) and host shared memory. |
| Multi-host RDMA | `ucx_rdma` | Selected automatically when engines span hosts and every engine host has an active InfiniBand or RoCE host channel adapter (HCA) port. |
| Multi-host Ethernet | `ucx_tcp` | Selected when any engine host does not have an active RDMA HCA port. `narwhal deploy init` caps context at `8,192` tokens unless overridden. |
| Local `llamacpp` | `slot-file` | Saves and restores engine prompt slots through a shared local directory. |

Before traffic opens, `fabric-budget`, `fabric-edge`, and `preflight` verify that every directed host and engine pair meets the transfer budget. See [KV handoff](kv-handoff.md), [KV transfer and fabrics](../integrations/kv-transfer.md), and [Fabric qualification](fabric-qualification.md).

## Can one fleet mix backends, models, quantization formats, or tensor-parallel sizes?

Every serving fleet runs homogeneous engines:

- One model checkpoint digest (`treeSha256`), model dtype, and KV cache dtype (`NARWHAL_KV_CACHE_DTYPE`).
- One engine backend (`vllm`, `sglang`, `trtllm`, or `llamacpp`) and one KV connector (`nixl`, `mooncake`, `ucx`, or `slot-file`).
- One GPU count and tensor-parallel width (`gpusPerEngine`) across all engines in the fleet.

`narwhal deploy plan` rejects mixed GPU counts or tensor-parallel widths. Each engine's attestation sidecar (`narwhal-attest`) verifies the live process, container digest, and KV layout contract before the router places work on that engine.

During a rolling image upgrade (`narwhal deploy roll`), two attested builds of the same backend and model serve side by side temporarily. The router fences KV handoffs and prefix state by build until every engine completes the upgrade. See [Engine attestation](attestation.md), [Engine backends](../reference/backends.md#checkpoint-and-kv-cache-formats), and [Upgrading a fleet](../operate/upgrade.md).

## Is the router in the KV data path, and how does router failover work?

`narwhal-serve` handles HTTP admission, prompt tokenization sizing, engine selection, and streamed SSE token relay. It never touches KV cache tensors and adds about `1` to `3 ms` of median per-request HTTP overhead on intra-host checks.

For router high availability, run a primary and standby `narwhal-serve` pair behind a health-checking load balancer:

- Both routers share one lease store (`narwhal-witness`, a Kubernetes `Lease`, or a shared lease file).
- After each monitoring pass and urgent role switch, the standby fetches an HMAC-SHA256 signed state handoff from the primary.
- If the primary loses lease contact, it stops controlling the fleet one `--lease-safety-margin` before lease expiry.
- Once the lease expires, the standby acquires the next epoch, fences sidecars against stale role writes, loads the latest handoff, and takes over.

See [Router lease and failover](router-failover.md) and [Architecture](architecture.md#path-of-one-request).

## When does disaggregation or dynamic role switching give little or no gain?

Disaggregation and role switching help when prefill stalls active decode batches or when prompt-to-output ratios shift over time. Expect little or no gain in four cases:

| Workload or layout | Why disaggregation or role switching adds little |
| --- | --- |
| Short prompts and short replies | Prefill finishes in a few milliseconds without stalling decode batches, so aggregated engines avoid KV transfer overhead. |
| Stationary traffic or small models with sticky prefixes | Fixed splits already match stationary ratios. Small models with large free KV pools and sticky multi-turn sessions favor aggregated prefix caches unless strict decode `TPOT` applies. |
| Two-engine fleets (`1:1`) | Default `min_prefill` and `min_decode` floors (`1` each) keep two engines fixed at `1:1`. Decode isolation and predictive admission still run, while pool resizing needs `3` or more engines. |
| Under-provisioned cross-host Ethernet | When inter-host TCP bandwidth cannot carry KV blocks within the first-token budget, `fabric-edge` or `preflight` rejects the layout and single-host aggregated engines fit better. |

See [Role control](role-control.md#roles-and-splits), [Fabric qualification](fabric-qualification.md), and [Running a capacity trial](../measure/capacity-trial.md) to test a workload against your latency targets.
