---
description: Engineering FAQ on weight-resident role switching, disaggregation trade-offs, KV fabrics, fleet homogeneity, and router failover.
type: concept
---

# Technical FAQ

Review the hardware requirements, runtime guarantees, and workload boundaries of Narwhal's disaggregated serving model.

## How does Narwhal switch an engine's role without reloading weights?

Each engine loads the model checkpoint once at startup and keeps weights in GPU memory across role changes. Active requests finish on their current engine while new arrivals follow the updated split.

On `vllm`, `trtllm`, and `llamacpp`, engines start ready for either phase, so the router updates pool assignments locally without calling the engine. On `sglang` with `mooncake`, the router stops new placements until active requests on the engine finish, then calls its role-switch endpoint in place. See [Role control](role-control.md#applying-a-role-change) and [Engine backends](../reference/backends.md#role-models).

## How does Narwhal compare with aggregated serving, fixed splits, and restart-based planners?

Across identical GPUs, each layout trades phase isolation against resize speed:

| Approach | Prefill and decode isolation | Response to workload shifts | Weight reload during resize |
| --- | --- | --- | --- |
| Aggregated serving | None. Long prompts share compute with active decode batches. | Every engine runs both phases at all times. | None. |
| Static disaggregation | Dedicated prefill and decode pools protect decode step times. | Fixed at launch. One pool can saturate while the other idles. | Manual redeploy. |
| Restart-based planners | Dedicated pools per phase. | Stops and respawns engines in the gaining pool over minutes. | Full reload on each moved engine. |
| Narwhal role hot-swap | Dedicated pools per phase, with optional bounded lending. | Reassigns running engines as prompt and output ratios shift. | None (`0 GiB` reloaded). |

See [Architecture](architecture.md#disaggregated-serving-with-role-changes) for request flow diagrams and [Placement](placement.md#prefill-on-decode-engines) for prefill lending rules.

## What network or GPU interconnect does KV handoff require?

Prefill engines transfer prompt KV blocks directly to decode engines without sending cache bytes through `narwhal-serve`:

| Fleet topology | Transport | Interconnect and constraints |
| --- | --- | --- |
| Single-host GPUs | `ucx_tcp` with peer GPU IPC | Uses NVLink (`cuda_ipc` on vLLM and TensorRT-LLM, or intra-node NVLink on SGLang Mooncake) and host shared memory. |
| Multi-host RDMA | `ucx_rdma` | Selected automatically when engines span hosts and every host has an active InfiniBand or RoCE host channel adapter (HCA) port. |
| Multi-host Ethernet | `ucx_tcp` | Selected when any host doesn't have an active RDMA HCA port. `narwhal deploy init` caps context at `8,192` tokens unless overridden. |
| Local `llamacpp` | `slot-file` | Saves and restores engine prompt slots through a shared local directory. |

Before traffic opens, `fabric-budget`, `fabric-edge`, and `preflight` verify that every directed host and engine pair meets the transfer budget. See [KV handoff](kv-handoff.md), [KV transfer and fabrics](../integrations/kv-transfer.md), and [Fabric qualification](fabric-qualification.md).

## Can one fleet mix backends, models, quantization formats, or tensor-parallel sizes?

Every serving fleet requires one backend, one model checkpoint, and one quantization layout:

- One model checkpoint digest (`treeSha256`), model dtype, and KV cache dtype (`NARWHAL_KV_CACHE_DTYPE`).
- One engine backend (`vllm`, `sglang`, `trtllm`, or `llamacpp`) and one KV connector (`nixl`, `mooncake`, `ucx`, or `slot-file`).

On SSH hosts and Kubernetes (`spec.engines.nodes[].gpus`), one fleet can mix tensor-parallel sizes when every pair satisfies connector rules. On vLLM NIXL, larger sizes must divide evenly by smaller ones and stay within KV head count. Prefill and decode engines must also use equal KV block sizes whenever the prefill engine has a larger tensor-parallel size. SGLang Mooncake requires divisibility, and TensorRT-LLM requires power-of-two sizes. `narwhal deploy plan` rejects unsupported pairs before starting engines.

At runtime, each engine's `narwhal-attest` sidecar verifies the live process, container digest, and KV layout contract before the router places work there.

The one temporary exception is a rolling image upgrade (`narwhal deploy roll`). Two attested builds of the same backend and model serve side by side while the router fences KV handoffs and prefix state per build. See [Engine attestation](attestation.md), [Engine lifecycle and membership](engine-lifecycle.md#engine-builds), [Engine backends](../reference/backends.md#checkpoint-and-kv-cache-formats), and [Upgrading a fleet](../operate/upgrade.md).

## Is the router in the KV data path, and how does router failover work?

No. `narwhal-serve` handles HTTP admission, prompt sizing, engine placement, and SSE token relay without touching KV cache tensors. Intra-host checks measure about `1` to `3 ms` of median per-request HTTP overhead.

For high availability, run a primary and standby `narwhal-serve` pair behind a health-checking load balancer. Both routers share one lease store (`narwhal-witness`, a Kubernetes `Lease`, or a shared lease file), and the standby pulls HMAC-SHA256 signed state handoffs from the primary. If the primary loses lease contact, it stops controlling the fleet one `--lease-safety-margin` before expiry. Once the lease expires, the standby acquires the next epoch, fences sidecars against stale role writes, restores the handoff, and takes over. See [Router lease and failover](router-failover.md) and [Architecture](architecture.md#path-of-one-request).

## When does disaggregation or dynamic role switching give little or no gain?

Disaggregation and role switching help when prefill stalls active decode batches or when prompt-to-output ratios shift over time. Expect little or no gain in four cases:

| Workload or layout | Why disaggregation or role switching adds little |
| --- | --- |
| Short prompts and short replies | Prefill finishes in a few milliseconds without stalling decode batches, so aggregated engines avoid KV transfer overhead. |
| Stationary traffic or small models with sticky prefixes | Fixed splits already match stationary ratios. Small models with large free KV pools and sticky multi-turn sessions favor aggregated prefix caches unless strict `TPOT` applies. |
| Two-engine fleets (`1:1`) | Default `min_prefill` and `min_decode` floors (`1` each) lock two engines at `1:1`. Decode isolation and predictive admission still run, while pool resizing requires `3` or more engines. |
| Under-provisioned cross-host Ethernet | When cross-host TCP cannot carry KV blocks within the first-token budget, `fabric-edge` or `preflight` fails and single-host aggregated engines fit better. |

See [Role control](role-control.md#roles-and-splits), [Fabric qualification](fabric-qualification.md), and [Running a capacity trial](../measure/capacity-trial.md) to test a workload against your latency targets.
