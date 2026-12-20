---
description: Prepare Docker, GPUs, host keys, images, model directories, ports, and fabric interfaces on SSH hosts before narwhal deploy init.
type: guide
---

# SSH host preparation

Prepare each SSH host before running `narwhal deploy init`, then record host keys on the management workstation. Package installs, firewall rules, and sysctl changes require root. Deployment itself runs over SSH as an unprivileged user.

Once hosts are ready, see [Deploying to SSH hosts](ssh.md).

## Requirements

| Requirement | Supported |
| --- | --- |
| Docker | Docker Engine running as root, with user namespace remapping off |
| SSH user | One user per host with passwordless access to Docker (no `sudo`) |
| Home directory | A separate home directory for that user on each host |
| GPUs | Identical GPU model across all engine hosts, with at least two engines total |
| GPU access from containers | Docker exposes host GPUs inside containers |
| Host keys | A workstation known-hosts file listing all deployment hosts and any jump host |
| Images | Registry access for release images, or images pre-loaded locally |
| Checkpoint | A directory at the same absolute path on every engine host, or a fetchable remote source |
| Ports | Ports from [Required ports](#required-ports) free on each host and reachable across hosts |
| Network interface | One interface per host with an address reachable from the other hosts |
| Clock | Synchronized clocks across router hosts and the lease witness host |

## Where each step runs

Every step runs on the target hosts except the last, which creates the known-hosts file on the management workstation.

| Step | Runs on | Needs root |
| --- | --- | :---: |
| [Install Docker Engine](#install-docker-engine) | Each host | Yes |
| [Configure Docker access](#configure-docker-access) | Each host | Yes |
| [Configure GPU access for containers](#configure-gpu-access-for-containers) | Each engine host | Yes, to change Docker or a device node |
| [Provide the images](#provide-the-images) | Each host | No |
| [Stage the checkpoint](#stage-the-checkpoint) | Each engine host, unless fetched automatically | No, in a writable directory |
| [Keep the UCX ports out of the ephemeral range](#keep-the-ucx-ports-out-of-the-ephemeral-range) | Each engine host | Yes |
| [Open the firewall](#open-the-firewall) | Each host | Yes |
| [Check the network interface](#check-the-network-interface) | Each host | No |
| [Synchronize the clocks](#synchronize-the-clocks) | Router hosts and lease witness host | Yes |
| [Verify the host](#verify-the-host) | Each host, as the SSH user | No |
| [Record the host keys](#record-the-host-keys) | Management workstation | No |

## Choose the hosts

Every host with GPUs runs engines, and the first one also hosts the router. Without an explicit engine count, Narwhal places two engines on a single host, or one engine per host across multiple hosts.

Containers or VMs passing through GPUs from one physical machine work as separate hosts, provided no two engines share a GPU. `init` rejects hosts reporting duplicate GPU UUIDs. `discover` rejects them only if engines on both hosts would claim the same GPU. Select distinct GPUs via `NARWHAL_NODE_<n>_GPU_IDS` in `spec.engines.launch`, or remove one host.

A router pair requires at least three hosts: the standby router runs on a second host, while HAProxy and the lease witness run on a third. That third host needs only Docker (no GPU or checkpoint required).

## Prepare Docker

### Install Docker Engine

Each host-side deployment step runs inside the release host image with `/var/run/docker.sock` mounted. Install Docker Engine as root and run the daemon as root. Rootless Docker and user namespace remapping are rejected.

### Configure Docker access

As root, add the SSH deployment user to the `docker` group on every host. Narwhal runs `docker` directly as that user and never calls `sudo`.

### Configure GPU access for containers

Narwhal inspects engine hosts from a container started with host GPUs. On NVIDIA hosts, it runs `docker run --gpus all`, so Docker must support that flag.

On ROCm hosts, the container mounts `/dev/kfd` and `/dev/dri`. Unless those devices allow access for all users, the engine image user must belong to the matching host group (`render` or `video`).

GPU device nodes must grant the engine user access through standard owner, group, or other mode bits. Transfer devices for remote direct memory access (RDMA) must follow the same rule. `engine-inspect` rejects devices with POSIX access control lists.

## Provide the images

`init` pulls the release host image on every host. The `images` stage pulls the remaining images matching each host's role:

- Tested engine image on engine hosts
- HAProxy on the load balancer host
- Prometheus, Grafana, and the Grafana image renderer on the primary router host

Both commands pull only missing images and fail if any loaded image ID differs from the release manifest.

Ensure each host can reach the registry, or load images manually beforehand. Custom engine images outside the release manifest are never pulled, so pre-load them on every engine host before running `plan`.

See [Verifying a release](release.md) for release images and build steps.

## Stage the checkpoint

Supply the model checkpoint in one of two ways:

- **Local host directory**: Place the checkpoint at the same absolute path on every engine host, with `config.json` at the root. Avoid `:` and `,` in the path. `init` hashes the directory on every host and stops if any host differs.
- **Remote source**: The workstation fetches an `hf://` or `s3://` source once, and the `model` stage copies it to every engine host. Over slow workstation links, pre-stage the checkpoint manually or use shared storage.

To download a Hugging Face checkpoint manually at the same path on each engine host:

```bash
hf download "$MODEL_REPO_ID" --revision "$MODEL_REVISION" --local-dir "$MODEL_DIR"
```

Set `MODEL_REVISION` to the full commit SHA. Do not point Narwhal at a Hugging Face cache `snapshots/<revision>` directory because its symlinks resolve outside that folder.

## Required ports

`plan` checks that each port below is free on its host. Engine `n` counts from 1.

| Process | Host | Default port |
| --- | --- | --- |
| Engine `n` | Its engine host | `8000 + n` |
| Attestation sidecar for engine `n` | Its engine host | `9000 + n` |
| KV side channel for engine `n` | Its engine host | `5600 + n` |
| NCCL rendezvous for SGLang engine `n` | Its engine host | `5700 + n` |
| UCX listeners for engine `n` over `ucx_tcp` | Its engine host | `20000 + 100 (n - 1)` plus the next 99 ports |
| Fabric test listener | Every engine host in multi-host fleets | 5201 |
| Router | Each router host | 8000 |
| HAProxy | Load balancer host (router pair) | 8080 |
| Lease witness | Witness host (router pair) | 8470 |
| Prometheus | Primary router host | 9090 on `127.0.0.1` |
| Grafana and image renderer | Primary router host | 3000 and 8081 on `127.0.0.1` |

See [Engines and model](../reference/configuration/engines.md) and [SSH target](../reference/configuration/ssh.md) to change defaults.

### Keep the UCX ports out of the ephemeral range

`plan` rejects a UCX TCP port range overlapping `net.ipv4.ip_local_port_range`. Outbound connections draw source ports from that range and hold them in TIME-WAIT for about a minute after engines stop. If the UCX ports overlap, reserve them as root on each affected engine host:

!!! warning

    This command replaces the entire reserved port list. Include any ports already shown by `sysctl net.ipv4.ip_local_reserved_ports` so you do not drop existing reservations.

```bash
sudo sysctl -w net.ipv4.ip_local_reserved_ports=20000-20199
```

This example reserves default ranges for engines 1 and 2. Persist the setting across reboots under `/etc/sysctl.d/`.

### Open the firewall

| From | To | Ports |
| --- | --- | --- |
| Router hosts | Engine hosts | Each engine port and attestation port |
| Engine hosts | Each other | KV side-channel ports and UCX TCP port ranges |
| Engine hosts | Each other, on fabric addresses | Fabric test port |
| Router hosts and load balancer host | Router hosts | Both router ports |
| Clients | Router host (single-router fleet) | Router port |
| Clients | Load balancer host | Load balancer port, or only the TLS port when `spec.ssh.loadBalancer.tls` is set |
| Primary router host | Load balancer host | Load balancer port (scraped by monitoring) |
| Router hosts | Witness host | Witness port, restricted to both router hosts |

No firewall rule is needed for an SGLang engine's NCCL port because only that engine's own processes connect to it.

## Check the network interface

Routers, HAProxy, engines, and sidecars bind to one interface address per host. By default, Narwhal picks the default-route interface, so every host needs a default route unless `--interface` overrides it. That interface needs a single global address, or one matching the default route's IP family.

List interfaces and addresses on a host:

```bash
ip -brief -4 address
```

The KV handoff transport adds one requirement:

- **`ucx_tcp`**: Avoid bridge interfaces such as `docker0`. UCX does not recognize bridges as TCP devices.
- **`ucx_rdma`**: Each engine host needs an `ACTIVE` host channel adapter (HCA) port with a verbs device.

## Synchronize the clocks

For router pairs, run NTP or chrony on both router hosts and the witness host. The witness rejects requests signed more than 30 s away from its clock, and `plan` flags any router host drifting that far.

## Verify the host

As the SSH deployment user, print the Docker platform:

```bash
docker version --format '{{.Server.Os}}/{{.Server.Arch}}'
```

This confirms Docker access and prints the daemon OS and architecture.

Print the daemon security options:

```bash
docker info --format '{{json .SecurityOptions}}'
```

The output must exclude `name=rootless` and `name=userns`.

On NVIDIA engine hosts, list GPUs:

```bash
nvidia-smi --query-gpu=index,name,uuid,memory.total,memory.used --format=csv
```

All engine hosts must report the same GPU name.

## Record the host keys

Run this on the management workstation from your deployment directory. Narwhal reads only `--known-hosts` and ignores other known-hosts files.

Collect each host's key:

```bash
ssh-keyscan -t ed25519 <host> >> ssh.known_hosts
```

Pass `-p <port>` for non-default SSH ports, and include any jump host key.

Inspect the fingerprints and verify them against a trusted source such as your provider console:

```bash
ssh-keygen -lf ssh.known_hosts
```

If your SSH key has a passphrase, load it into `ssh-agent`. `init` and the first `run --hosts` cannot prompt for passwords. For password-only hosts, write the fleet and secrets files manually and populate `sshPasswords` (see [SSH target](../reference/configuration/ssh.md)).
