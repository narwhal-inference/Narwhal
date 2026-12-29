---
description: Configure NIXL, Mooncake, UCX over TCP or RDMA, NVLink peers, and file-backed KV transfers across Narwhal fleets.
type: guide
---

# KV transfer and fabrics

Prefill engines transfer prompt KV caches directly to decode engines without sending cache data through the router. Each fleet pairs a KV connector (the transfer protocol between engines) with a transport (Ethernet, RDMA, intra-node GPU links, or a shared directory).

See [KV handoff](../concepts/kv-handoff.md) for handoff phases and timeouts, and [Qualifying the transfer fabric](../deploy/fabric.md) to re-qualify a multi-host network.

## Choose a KV connector

Every engine in a fleet runs the same backend and connector. Set `NARWHAL_ENGINE_CONNECTOR` in `spec.engines.launch` (or `engine.connector` in a router fleet file) only when overriding a backend's default:

| Connector | Backends | Transfer pattern | Lease default | Notes |
| --- | --- | --- | --- | --- |
| `nixl` | [vLLM](vllm.md) (default), [TensorRT-LLM](trtllm.md) | Sequential | 30 s on vLLM, 60 s on TensorRT-LLM | Decode pulls KV blocks from metadata returned by prefill. Requires `nixl` or `nixl-rocm` in the vLLM image. |
| `mooncake` | [SGLang](sglang.md) (default) | Concurrent | None | Prefill and decode start together using a bootstrap address and room ID. Requires `mooncake-transfer-engine`. |
| `ucx` | [TensorRT-LLM](trtllm.md) (default) | Sequential | 60 s | Native Unified Communication X (UCX) transfer between context and generation calls. |
| `slot-file` | [llama.cpp](llamacpp.md) (default) | Sequential, staged | None | Saves and restores engine slots through a shared filesystem directory. |

For example, to switch a TensorRT-LLM fleet from `ucx` to `nixl`:

```yaml
spec:
  engines:
    launch:
      - name: NARWHAL_ENGINE_BACKEND
        value: trtllm
      - name: NARWHAL_ENGINE_CONNECTOR
        value: nixl
```

## Choose a transfer transport

On vLLM, SGLang, and TensorRT-LLM fleets, `discover` picks the UCX transport from the host topology:

- `discover` selects `ucx_rdma` when engines span multiple hosts and every engine host has an active remote direct memory access (RDMA) host channel adapter (HCA) port.
- `discover` selects `ucx_tcp` on single-host fleets or when any engine host doesn't have an active HCA port.

Override the selection with `--transport ucx_tcp` or `--transport ucx_rdma` during `narwhal deploy init`, or set `NARWHAL_TRANSFER_TRANSPORT` in `spec.engines.launch`.

## Configure UCX over TCP (`ucx_tcp`)

With `ucx_tcp`, the launcher sets `UCX_TLS` to `tcp,sm,self,<gpu_tls>` to move KV blocks over Ethernet interfaces.

### Select the fabric interface

Set `spec.engines.fabricInterface` (or `spec.engines.nodes[].fabricInterface` per engine) to a dedicated high-bandwidth NIC when the default route uses a slower management network. Do not select a bridge interface such as `docker0`, because UCX ignores bridge devices.

### Reserve ports and open firewalls

Each engine requires a KV side-channel port (`5600 + n` by default) and a 100-port UCX TCP listener range (`20000 + 100*(n - 1)` by default).

1. On SSH engine hosts, check whether the UCX TCP range overlaps `net.ipv4.ip_local_port_range`. Reserve overlapping UCX ports in `net.ipv4.ip_local_reserved_ports` so outbound sockets cannot take them. See [Keep the UCX ports out of the ephemeral range](../deploy/ssh-hosts.md#keep-the-ucx-ports-out-of-the-ephemeral-range).
2. Allow TCP traffic between engine hosts on the side-channel ports, the UCX TCP ranges, and the fabric test port (`spec.fabric.testPort`, `5201` by default).
3. On multi-host fleets, `fabric-edge` qualifies every directed host pair with `iperf3` using one stream per tensor-parallel rank.

## Configure UCX over RDMA (`ucx_rdma`)

With `ucx_rdma`, the launcher sets `UCX_TLS` to `rc,sm,self,<gpu_tls>` to run over InfiniBand or RDMA over Converged Ethernet (RoCE) v1/v2.

### Host and Kubernetes requirements

- On SSH hosts, each engine host needs an `ACTIVE` HCA port with a verbs device under `/dev/infiniband`. Grant the engine user direct read and write permissions on those device nodes without POSIX access control lists.
- On Kubernetes, install an RDMA device plugin on every engine node and set its extended resource name in `spec.engines.resources.rdma`. Allow the `privileged` Pod Security level on the fleet namespace so engine pods and fabric Jobs can run on the host network with `IPC_LOCK`.

### Override HCA devices, RoCE mode, or GID index

Discovery picks an active HCA, verbs device, and matching global identifier (GID) index automatically. Override them when a host exposes multiple HCAs or custom RoCE settings:

```yaml
spec:
  engines:
    resources:
      rdma: rdma/rdma_shared_device_a
    fabricInterface: eth1
    rdma:
      roceMode: v2
      gidIndex: 3
    launch:
      - name: NARWHAL_TRANSFER_NET_DEVICES
        value: mlx5_0:1
      - name: NARWHAL_TRANSFER_DEVICES
        value: '["/dev/infiniband/uverbs0"]'
```

Set per-engine `fabricInterface` or `rdma` values in `spec.engines.nodes[]` when hosts differ. On multi-host fleets, `fabric-edge` tests every directed host edge with `ib_write_bw` using 1 MiB messages over a reliable connection. It verifies the device, link layer, and GID index against the link probe. See [Directed edges and samples](../concepts/fabric-qualification.md#directed-edges-and-samples).

## Intra-node interconnects and GPU transports

When prefill and decode engines share a host, KV transfers stay inside the machine. The launcher selects the UCX GPU transport (`gpu_tls`) from the hardware and deployment target:

| Hardware | `ucx_tcp` on SSH or local | `ucx_rdma` or Kubernetes pods |
| --- | --- | --- |
| NVIDIA CUDA | `cuda` (default) or `cuda_copy` | `cuda_copy` |
| AMD ROCm | `rocm` | `rocm_copy` |

- On single-host SSH fleets using `gpu_tls: cuda` without `shared_device`, the launcher appends peer GPU IDs to `CUDA_VISIBLE_DEVICES` after the engine's own GPUs.
- When an SGLang fleet on a single SSH host uses `ucx_tcp`, `cuda` transport, NVLink peers, and no `shared_device`, the launcher sets `MOONCAKE_PROTOCOL=nvlink_intra`, `SGLANG_MOONCAKE_CUSTOM_MEM_POOL=INTRA_NODE_NVLINK`, and `MC_INTRANODE_NVLINK=1`.
- When vLLM 0.34.0+ detects an NVIDIA Internode Memory Exchange (IMEX) channel, it uses an extensible KV cache unless `NARWHAL_ENGINE_ARGS` includes `--no-enable-extensible-kv-cache`.

See [Transfer settings](../reference/configuration/engine-launch.md#transfer) for all launch-document transfer fields.
