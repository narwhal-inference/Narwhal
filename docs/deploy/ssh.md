---
description: Generate SSH fleet and secrets files, configure checkpoints and optional router pairs, and deploy, check, or stop the fleet.
type: guide
---

# Deploying to SSH hosts

Deploy engines, a single router or router pair, and monitoring on remote SSH hosts with `narwhal deploy`, then verify and stop the fleet.

See [`narwhal deploy`](../reference/cli/deploy.md) for all CLI flags and [NarwhalFleet](../reference/configuration/narwhalfleet.md) for fleet file fields.

## Prerequisites

- Install Narwhal on a management workstation with OpenSSH 8.5 or later (see [Get started](../get-started/index.md)).
- Complete [SSH host preparation](ssh-hosts.md) on every host and record their keys in a known-hosts file.
- Install cosign v3 on the workstation and allow HTTPS access to GitHub and Sigstore (see [Verifying a release](release.md)).
- Run every command from one working directory, where Narwhal stores the fleet, secrets, and run files.

## Write the fleet file

### Configure the fleet

`narwhal deploy init` verifies the release manifest, connects to each host over SSH, pulls the release host image, and inspects GPUs, network interfaces, and the model checkpoint. It then writes `narwhal-fleet.yaml` and `narwhal-fleet-secrets.yaml` and exits if either file already exists.

Required flags:

| Option | Value |
| --- | --- |
| `--hosts` | SSH destination per host, such as `deploy@host-a`. Repeat or separate with commas. |
| `--known-hosts` | Known-hosts file containing every host's SSH key. |
| `--model` | Checkpoint directory on engine hosts, or a remote source. See [Configure the checkpoint source](#configure-the-checkpoint-source). |

Optional flags:

| Option | Effect |
| --- | --- |
| `--name NAME` | Fleet and run directory name (default `first-fleet`). |
| `--jump DESTINATION` | Connects via an SSH jump host. |
| `--router-pair` | Adds a standby router, HAProxy, and the lease witness. See [Add a router pair](#add-a-router-pair). |
| `--engine-key` | Generates an engine API key in the secrets file. Always generated for SGLang. |
| `--gpus-per-engine N` | Assigns `N` GPUs per engine and packs engines per host accordingly. |
| `--interface NAME` | Network interface to bind on each host (default: default-route interface). |
| `--backend NAME` | Engine backend. See [Engine backends](../reference/backends.md). |
| `--transport` | Sets KV handoff transport to `ucx_tcp` or `ucx_rdma` (otherwise derived by `discover`). |

To supply a local release manifest instead of downloading from GitHub, see [Verifying a release](release.md).

### Configure the checkpoint source

`--model` accepts three source formats:

| Value | Checkpoint |
| --- | --- |
| Absolute path | Existing directory at that path on every engine host (see [Stage the checkpoint](ssh-hosts.md#stage-the-checkpoint)). `init` reads `config.json` and hashes the tree on each host. |
| `hf://<owner>/<name>` | Hugging Face Hub repository. `init` pins the `main` HEAD commit in `spec.engines.model.fetch.revision`. |
| `s3://<bucket>/<prefix>` | All objects under the prefix in an S3-compatible bucket. |

For `hf://` and `s3://` sources, `init` downloads the checkpoint once into `runs/models` on the workstation and computes its digest. During `run`, the `model` stage copies the checkpoint to `~/narwhal/models/<name>` on each engine host and skips hosts that already match.

For private sources, export the credential on the workstation and pass the variable name to `--model-token-env`. Supply a raw token for Hugging Face, or `<access key ID>:<secret access key>` (plus `:<session token>` for temporary credentials) for S3. `init` writes the credential as `modelToken` in the secrets file.

For all sources, `init` records the digest in `spec.engines.model.treeSha256`, and engines reject mismatched checkpoints. See [Engines and model](../reference/configuration/engines.md) for S3 endpoint, region, and cache fields.

### Run init

Generate the fleet file for two engine hosts serving `/srv/models/served-model`:

```bash
narwhal deploy init \
  --hosts deploy@host-a,deploy@host-b \
  --known-hosts ssh.known_hosts \
  --model /srv/models/served-model
```

This command configures a single router on the first engine host (for a router pair, follow [Add a router pair](#add-a-router-pair) instead). `init` prints the discovered GPUs, engine layout, transport, model and context length, engine image, router URL, pinned release, generated secret names, and the next `narwhal deploy plan` command.

`init` annotates each field with its source and leaves `slo.ttftS` and `slo.tpotS` unset so `fleet-limits` derives them from profiling and calibration. Edit `narwhal-fleet.yaml` to override values (see [NarwhalFleet](../reference/configuration/narwhalfleet.md)).

!!! warning

    If the router URL uses a public address, `init` prints a warning: the router, engines, and sidecars bind to that interface. Restrict those ports with a firewall, or delete both files and rerun `init` with `--interface`.

### Keep the secrets file private

`init` writes `routerToken` and `attestationKey` to `narwhal-fleet-secrets.yaml` with mode `0600`, plus `engineKey` (for SGLang or `--engine-key`) and `modelToken` (for `--model-token-env`). Subsequent commands reject the file if another user owns it or if it grants group or other permissions. Narwhal mounts the control token and engine key into containers as read-only files so `docker inspect` hides them. See [Credentials in containers](../concepts/security.md#credentials-in-containers).

For password-only SSH hosts, see [Record the host keys](ssh-hosts.md#record-the-host-keys). For secrets schema details, see [SSH target](../reference/configuration/ssh.md#secrets-file).

## Add a router pair

Skip to [Deploy the fleet](#deploy-the-fleet) to run a single router.

With at least three hosts, pass `--router-pair` to `init` instead of the command in [Run init](#run-init) to add these sections to `narwhal-fleet.yaml`:

| Section | Process | Default host |
| --- | --- | --- |
| `spec.ssh.standby` | Standby router | A host other than the primary router host |
| `spec.ssh.loadBalancer` | HAProxy for client traffic | A GPU-less host if available, otherwise a host running neither router |
| `spec.ssh.lease.witnessHost` | `narwhal-witness` lease arbiter | The load balancer host |

Initialize a three-host fleet with HAProxy and the witness on the third host:

```bash
narwhal deploy init \
  --hosts deploy@host-a,deploy@host-b,deploy@host-c \
  --known-hosts ssh.known_hosts \
  --model /srv/models/served-model \
  --router-pair
```

By default, routers bind port 8000, HAProxy binds port 8080, and the witness binds port 8470. HAProxy forwards completion routes, `/v1/models`, `/health`, `/ready`, and `/narwhal/targets` to a healthy router, and returns HTTP 404 elsewhere. `/narwhal/targets` requires the control token that Prometheus sends. Both SSH HAProxy listeners accept HTTP/1.0 and HTTP/1.1 only. Clients sending an HTTP/2 preface receive `HTTP/1.1 405 Method Not Allowed`.

`init` adds a comment above `spec.ssh.standby` listing which host failures the fleet survives. To move a role, change its `host` to another name in `spec.ssh.hosts` and run `narwhal deploy plan` to inspect updated fault tolerance. See [Router lease and failover](../concepts/router-failover.md) for primary election.

### Serve over TLS

HAProxy serves HTTP at `spec.ssh.loadBalancer.url`. To enable TLS, copy a PEM file with the certificate, chain, and private key to the load balancer host. Make the file readable by the SSH user and add `tls` in `narwhal-fleet.yaml`:

```yaml
spec:
  ssh:
    loadBalancer:
      host: host-c
      url: http://192.0.2.30:8080
      tls:
        url: https://inference.example.com:8443
        certificate: /etc/narwhal/tls.pem
```

HAProxy binds the host and port from `tls.url`, accepts TLS 1.2 and newer, and advertises only `http/1.1` via ALPN. Clients offering `h2` alongside `http/1.1` negotiate HTTP/1.1, while `h2`-only clients (such as Go HTTP/2 or gRPC) fail ALPN negotiation. Clients sending an HTTP/2 preface receive HTTP 405.

The TLS listener forwards the same routes as the HTTP listener except `/narwhal/targets`, which returns HTTP 404. After renewing the certificate, run `docker restart narwhal-<run id>-load-balancer`. The `load-balancer` stage probes `/ready` at `tls.url` and validates the certificate against that hostname.

If `tls.url` does not resolve to the load balancer's interface address (for example behind NAT), set `tls.bind` (such as `0.0.0.0:8443`). The `load-balancer` stage then probes `/ready` at `tls.bind` (or loopback for wildcard addresses) while validating the certificate against `tls.url`.

Monitoring and deployment stages continue to use the HTTP listener. Expose only the TLS port to external clients (see [Open the firewall](ssh-hosts.md#open-the-firewall)).

## Deploy the fleet

### Preview the run

`plan` reads the fleet and secrets files without starting processes. It connects over SSH to check Docker, ports, model directories, engine images, and router-pair clocks:

```bash
narwhal deploy plan
```

`plan` prints warnings, lists whether each stage will run or skip with its reason, and exits with status 1 if a check fails. Fix any reported host issue and rerun `plan`.

### Run the stages

```bash
narwhal deploy run
```

`run` repeats host checks, executes stages in order, streams per-instance status, and writes the run record and evidence under `.narwhal/runs/<name>` (`spec.ssh.monitoring.fleetName`).

Stages run in these groups:

| Stages | Purpose |
| --- | --- |
| `access`, `images`, `model`, `discover`, `roles` | Verify SSH access, pull release images, stage checkpoints, derive layout, and copy role files |
| `engine-inspect` to `engine-probe`, `cache-capture` | Check engine hosts, start engines, verify HTTP endpoints, and capture cache layouts |
| `transfer-measure`, `cache-groups`, `fabric-budget`, `fabric-edge` | Qualify the transfer fabric across engine hosts |
| `fleet-inventory`, `attest-capture`, `sidecar-start`, `sidecar-verify`, `finalize-fleet` | Attest engines and start sidecars |
| `profile`, `calibrate`, `fleet-limits`, `preflight` | Profile idle engines, calibrate TTFT deadline, derive SLOs, and run preflight |
| `witness-start`, `router-start`, `load-balancer`, `monitoring` | Start the witness, routers, HAProxy, and monitoring |

`model` runs only for remote checkpoint sources. `witness-start` and `load-balancer` run only for router pairs. See [Deployment stages](../reference/stages.md).

In an interactive terminal, a passing run prints `<name> is serving` with the endpoint, SLO targets, run directory, and status and tunnel commands. When piped, `run` prints `Run <id> reached <stage>; <count> stage instances ran.`

On failure, `run` stops and prints the failed stage, cause, evidence directory, and recovery link. Fix the cause and rerun `narwhal deploy run` to resume at that stage. See [Deployment stages](../troubleshooting/deploy.md) and [Rerunning a deployment](rerun.md).

### Validate the router fleet file

`fleet-limits` writes the router's `fleet.json` into its evidence directory using engine URL variables from `discover`'s `config/deployment.env`. Load those variables to validate `fleet.json` for `first-fleet`:

```bash
(. .narwhal/runs/first-fleet/stages/discover/attempt-1/config/deployment.env &&
  narwhal config validate --fleet .narwhal/runs/first-fleet/stages/fleet-limits/attempt-1/fleet.json)
```

`validate` prints `Validated <file>: <count> engines`, or reports the first error and exits with status 2. See [Router fleet file](../reference/configuration/router-fleet-file.md).

### Check the fleet

```bash
narwhal deploy status
```

`status` prints each stage's state, attempt, and evidence directory from the run record, then checks every recorded process over SSH. It exits with status 1 for failed or timed-out stages, and status 3 if any process differs from its recorded state.

See [Checking fleet state](../operate/state.md) for live router-reported roles.

### Send a request

Routers bind to their host interface address, while Prometheus and Grafana bind `127.0.0.1` on the primary router host by default. Run the tunnel command printed by `narwhal deploy run` to forward local port 18000 to a single router (replace `<router address>`):

```bash
narwhal deploy tunnel --remote-address <router address> --forward 18000:8000
```

Keep that terminal open (press Ctrl-C to close the tunnel). For router pairs, `run` prints the tunnel command with `--role load-balancer` and HAProxy's address and port.

From a second terminal, send a chat completion using `spec.engines.model.name`:

```bash
curl http://127.0.0.1:18000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model": "served-model", "messages": [{"role": "user", "content": "What is the capital of France?"}]}'
```

See [Completion routes](../reference/http-api/completions.md) and [Setting up monitoring](../observe/monitoring.md).

## Stop the fleet

```bash
narwhal deploy down
```

`down` stops monitoring, HAProxy, routers, the witness, sidecars, and engines in order. It stops only processes whose recorded identities still match and prints each as stopped or not running.

`down` keeps the run directory, fleet file, and secrets file. Run `narwhal deploy run` again to start the fleet from the same run record.
