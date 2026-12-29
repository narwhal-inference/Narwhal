---
description: Prepare Docker, GPUs, host keys, images, model directories, ports, and fabric interfaces on SSH hosts before narwhal deploy init.
type: guide
---

# SSH host preparation

Prepare each SSH host before running `narwhal deploy init`, then record every host's SSH key on the management workstation. Package installation, firewall rules, and `sysctl` changes require root on the hosts. `narwhal deploy` runs over SSH as an unprivileged user.

Once your hosts are ready, continue to [Deploying to SSH hosts](ssh.md).

<a id="where-each-step-runs"></a>

## Requirements

| Requirement | Supported |
| --- | --- |
| Docker | Docker Engine running as root, with user namespace remapping disabled |
| SSH user | One unprivileged user per host with a separate home directory and passwordless Docker access (no `sudo`) |
| GPUs | Identical GPU model across all engine hosts, with at least two engines total and container GPU access |
| Host keys | A known-hosts file on the management workstation listing all deployment hosts and any jump host |
| Images | Registry access for release images on each host, or pre-loaded local images |
| Checkpoint | A directory at the same absolute path on every engine host, or a remote `hf://` or `s3://` source |
| Network and ports | One routable interface per host, with the [Required ports](#required-ports) free and open across hosts |
| Clocks | Synchronized clocks across router hosts and the lease witness host |

## Choose the hosts

Every host with GPUs runs engines, and the first host also runs the primary router. Without an explicit engine count, Narwhal runs two engines on a single host, or one engine per host across multiple hosts.

A router pair needs at least three hosts: primary on the first, standby on a second, and HAProxy plus witness on a third. A dedicated load-balancer and witness host needs only Docker (no GPU or checkpoint).

Containers or VMs passing through GPUs from one physical machine can act as separate hosts if no two engines share a GPU. `init` rejects hosts reporting duplicate GPU UUIDs. `discover` rejects duplicate UUIDs only when engines on both hosts claim the same GPU. Pin distinct GPUs via `NARWHAL_NODE_<n>_GPU_IDS` in `spec.engines.launch`, or remove one host.

## Prepare Docker

### Install Docker Engine

Narwhal runs host-side deployment steps inside the release host container with `/var/run/docker.sock` mounted. Install Docker Engine as root and run the daemon as root on every host. Narwhal rejects rootless Docker and user namespace remapping.

### Configure Docker access

As root, add the SSH deployment user to the `docker` group on every host. Narwhal runs `docker` directly as that user and never calls `sudo`.

### Configure GPU access for containers

Narwhal inspects engine hosts from a container with host GPU access. On NVIDIA hosts, Docker must support `docker run --gpus all`.

On ROCm hosts, the container mounts `/dev/kfd` and `/dev/dri`. Unless those device nodes allow access for all users, the engine image user must belong to the owning host group (`render` or `video`).

Grant the engine user access to GPU and remote direct memory access (RDMA) device nodes through standard owner, group, or other mode bits. `engine-inspect` rejects device nodes with POSIX access control lists (ACLs).

## Provide the images

Allow each host to pull release images from the registry, or pre-load the images needed for that host's roles before deployment:

- Release host image on every host (pulled during `init`)
- Tested engine image on engine hosts
- HAProxy on the load balancer host
- Prometheus, Grafana, and the Grafana image renderer on the primary router host

`init` and the `images` stage pull only missing release images and fail if any loaded image ID differs from the release manifest. Narwhal never pulls custom engine images outside the release manifest, so pre-load custom images on every engine host before running `plan`. See [Verifying a release](release.md).

## Stage the checkpoint

Skip this step if you will pass an `hf://` or `s3://` source to `narwhal deploy init --model` and let Narwhal copy the checkpoint from your workstation (see [Configure the checkpoint source](ssh.md#configure-the-checkpoint-source)). Over slow workstation links, stage the checkpoint directly on the engine hosts or on shared storage instead.

Place the checkpoint directory at the same absolute path on every engine host, with `config.json` at its root and no `:` or `,` in the path.

To download a Hugging Face Hub checkpoint onto each engine host:

```bash
hf download "$MODEL_REPO_ID" --revision "$MODEL_REVISION" --local-dir "$MODEL_DIR"
```

Set `MODEL_REVISION` to the full commit SHA. Do not point Narwhal at a Hugging Face cache `snapshots/<revision>` directory, because its symlinks resolve outside that directory.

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

`plan` rejects any UCX TCP port range overlapping `net.ipv4.ip_local_port_range`. Outbound connections draw source ports from that range and hold them in `TIME-WAIT` for about a minute after engines stop. Reserve overlapping UCX ports as root on each affected engine host:

!!! warning

    This command replaces the entire reserved port list. Include any ports already shown by `sysctl net.ipv4.ip_local_reserved_ports` so you do not drop existing reservations.

```bash
sudo sysctl -w net.ipv4.ip_local_reserved_ports=20000-20199
```

This example reserves the default ranges for engines 1 and 2. Save the setting under `/etc/sysctl.d/` so it persists across reboots.

### Open the firewall

| From | To | Ports |
| --- | --- | --- |
| Router hosts | Engine hosts | Each engine port and attestation port |
| Engine hosts | Each other | KV side-channel ports and UCX TCP port ranges |
| Engine hosts | Each other, on fabric addresses | Fabric test port |
| Router hosts and load balancer host | Router hosts | Both router ports |
| Clients | Router host (single-router fleet) | Router port |
| Clients | Load balancer host | Load balancer port, or only the TLS port when you configure `spec.ssh.loadBalancer.tls` |
| Primary router host | Load balancer host | Load balancer port (scraped by monitoring) |
| Router hosts | Witness host | Witness port, restricted to both router hosts |

You do not need a firewall rule for an SGLang engine's NCCL port because only local processes of that engine connect to it.

## Check the network interface

Routers, HAProxy, engines, and sidecars bind one interface address per host. By default, Narwhal picks the default-route interface, so every host needs a default route unless you pass `--interface`. The selected interface needs a single global address, or one global address matching the default route's IP family.

List IPv4 interfaces and addresses on a host:

```bash
ip -brief -4 address
```

Check the transport requirement for KV handoffs:

- `ucx_tcp`: Do not pick a bridge interface such as `docker0`. UCX does not recognize bridges as TCP devices.
- `ucx_rdma`: Each engine host needs an `ACTIVE` host channel adapter (HCA) port with a verbs device.

## Synchronize the clocks

For router pairs, run NTP or `chrony` on both router hosts and the witness host. The witness rejects requests signed more than 30 s away from its clock, and `plan` flags any router host drifting that far.

## Verify the host

As the SSH deployment user, check Docker access and print the daemon OS and architecture:

```bash
docker version --format '{{.Server.Os}}/{{.Server.Arch}}'
```

Print the daemon security options:

```bash
docker info --format '{{json .SecurityOptions}}'
```

Confirm the output excludes `name=rootless` and `name=userns`.

On NVIDIA engine hosts, list the GPUs:

```bash
nvidia-smi --query-gpu=index,name,uuid,memory.total,memory.used --format=csv
```

Every engine host must report the same GPU name.

## Record the host keys

Run these commands on the management workstation from your deployment directory. Narwhal reads only `--known-hosts` and ignores default SSH known-hosts files.

Collect each host's key:

```bash
ssh-keyscan -t ed25519 <host> >> ssh.known_hosts
```

Add `-p <port>` for non-default SSH ports, and include any jump host key.

Inspect the fingerprints and verify them against a trusted source such as your provider console:

```bash
ssh-keygen -lf ssh.known_hosts
```

If your SSH key has a passphrase, load it into `ssh-agent`. `init` and the first `run --hosts` require key-based authentication and cannot prompt for passwords. For password-only hosts, write the fleet and secrets files manually and populate `sshPasswords` (see [SSH target](../reference/configuration/ssh.md)).

## Limit outbound engine traffic

On SSH hosts, engine containers run with `--network host` so RDMA and UCX transports can use host interfaces directly. `narwhal deploy` connects as an unprivileged user without `sudo`, so it does not edit host `nftables` or `iptables` tables. Apply outbound rules as root on dedicated engine hosts to limit the addresses containers can reach, including `spec.serving.mediaDomains`.

The example IPv4 `nftables` policy allows loopback traffic, established connections, DNS, NTP clock sync, and fleet peers. It also allows HTTP and HTTPS to approved external hosts. Replace the placeholder sets with your real addresses before loading the table.

!!! warning

    Loading a default-drop output policy with missing DNS, peer, registry, or model-store addresses cuts off outbound traffic and can break running workloads. Keep a root console open while testing. Inbound SSH replies match `ct state established,related accept`, but new outbound SSH connections are dropped unless you add an allow rule.

```text
table ip narwhal_egress {
  set fleet_peers {
    type ipv4_addr
    elements = { 192.0.2.11, 192.0.2.12 }
  }

  set dns_servers {
    type ipv4_addr
    elements = { 192.0.2.53 }
  }

  set allowed_external {
    type ipv4_addr
    elements = { 198.51.100.10, 203.0.113.20 }
  }

  chain output {
    type filter hook output priority 0; policy drop;
    oif "lo" accept
    ct state established,related accept
    ip daddr @dns_servers udp dport 53 accept
    ip daddr @dns_servers tcp dport 53 accept
    udp dport 123 accept
    ip daddr @fleet_peers accept
    ip daddr @allowed_external tcp dport { 80, 443 } accept
    reject with icmpx type admin-prohibited
  }
}
```

Include witness, monitoring, registry, and model-store addresses when they run on separate hosts. Refresh `@allowed_external` when DNS records for allowed domains rotate. On dual-stack or IPv6 hosts, add a matching `table ip6` policy that allows ICMPv6 neighbor discovery instead of using `table inet` with IPv4-only sets. See [Network policy](../concepts/security.md#network-policy) for what IP-based rules do not cover.
