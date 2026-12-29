---
description: Run llama.cpp fleets with file-backed slot handoffs locally on CPU, Metal, or CUDA, on Kubernetes via directEngines, or behind a manual router.
type: guide
---

# llama.cpp

llama.cpp is Narwhal's lightweight backend for workstations, CI checks, and CPU or single-machine development. Each engine uses router-assigned roles and the staged `slot-file` connector, saving and restoring KV slots through a shared filesystem directory.

See [Engine backends](../reference/backends.md) for capability flags and [Staged connector](../concepts/kv-handoff.md#staged-connector) for slot claim ordering.

## Prerequisites

- Narwhal CLI installed. See [Get started](../get-started/index.md).
- Local target: Linux x86-64 (`libgomp1` and `libssl3` or `libssl3t64`), WSL2, or Apple silicon macOS. See [Running a local fleet](../deploy/local.md).
- Kubernetes `directEngines`: a `ReadWriteMany` PersistentVolumeClaim for shared slot files.

## Deploy a llama.cpp fleet

<a id="run-locally-with-narwhal-deploy---target-local"></a>
<a id="try-the-built-in-demo"></a>
<a id="choose-a-template-and-accelerator"></a>

### On a local workstation

Local `llama.cpp` deployments download a verified engine binary and GGUF model directly to your workstation.

Run the built-in demo to start four `llama.cpp` engines serving `ERNIE-4.5-0.3B` on CPU, Apple silicon Metal, or NVIDIA CUDA 12. The demo shifts request load so you can watch live role switches:

```bash
narwhal dev demo
```

To configure a persistent local fleet, choose one of the two direct-start templates:

| Template | Model | Engines | CPU memory per engine |
| --- | --- | :---: | --- |
| `direct-ernie45-03b-v1.json` (default) | `ERNIE-4.5-0.3B` | 4 | 450 MiB |
| `direct-qwen35-08b-v1.json` | `Qwen3.5-0.8B` | 4 | 700 MiB |

Select a template, engine count, and accelerator build (`auto`, `none`, `cuda12`, `cuda`, or `metal`) during `init`:

```bash
narwhal deploy init --target local \
  --template direct-qwen35-08b-v1.json \
  --engine-count 4 \
  --accelerator auto
narwhal deploy run --target local
```

Set `spec.local.engineBinary` in the local fleet file to use a pre-installed binary of the pinned `llama.cpp` build instead of downloading one.

<a id="run-on-kubernetes-with-directengines"></a>

### On Kubernetes with `directEngines`

`llama.cpp` does not use `narwhal-engine`, so the `NarwhalFleet` controller does not launch `llama.cpp` pods. Set `directEngines` in the Helm chart to render:

- A StatefulSet of `llama.cpp` engine pods started directly from their image command.
- A headless Service for engine discovery.
- A `ReadWriteMany` PersistentVolumeClaim mounted at `directEngines.sharedMount` so all pods share the `slot-file` directory.

Generate the chart values with `narwhal.deployment.provision.direct_engine_set.direct_values` and install or upgrade the chart with them. Direct engines run without launch plans or attestation sidecars. See [Direct engines](../reference/configuration/helm-values.md#direct-engines) for all `directEngines.*` fields.

<a id="run-behind-a-manual-router"></a>

### Behind a manual router

Point `narwhal-serve` at existing `llama-server` processes:

1. Start at least two `llama-server` processes serving the same GGUF model and sharing one slot save and restore directory.
2. Set `engine.backend` to `"llamacpp"` and `engine.connector` to `"slot-file"` in `fleet.json`.
3. Profile, check, and start the router. See [Running a router with existing engines](../deploy/manual.md).

<a id="limitations-compared-with-gpu-server-backends"></a>

## Request limits

- `narwhal deploy` on SSH hosts and standard Kubernetes `NarwhalFleet` resources require a backend with `narwhal-engine` (`vllm`, `sglang`, or `trtllm`).
- `cache-capture`, `transfer-measure`, and cross-host fabric qualification do not run on `llamacpp`.
- `llama.cpp` publishes no KV cache events, so prefix-residency routing is inactive.
- The router rejects image, audio, video, and embedding content parts on `llama.cpp` with HTTP 400.
- The router reserves `id_slot`, `cache_prompt`, and `n_predict` to manage slot claims and rejects client requests that set them.
