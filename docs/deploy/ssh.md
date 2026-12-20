---
description: Generate SSH fleet and secrets files, configure checkpoints and optional router pairs, and deploy, check, or stop the fleet.
type: guide
---

# Deploying to SSH hosts

Use `narwhal deploy` to run engines, a router or router pair, and monitoring on remote SSH hosts, then inspect and stop the fleet.

See [`narwhal deploy`](../reference/cli/deploy.md) for all flags and [NarwhalFleet](../reference/configuration/narwhalfleet.md) for schema details.

## Prerequisites

- Complete [Get started](../get-started/index.md) on the workstation with OpenSSH 8.5 or later.
- Complete [SSH host preparation](ssh-hosts.md) on every host.
- Install cosign v3 on the workstation and allow HTTPS access to GitHub and Sigstore.
- Run every command from one directory. Fleet, secrets, and run files live relative to it.

## Write the fleet file

### Configure the fleet

`init` connects over SSH, pulls the release host image, and inspects GPUs, network interfaces, and the model checkpoint. It writes `narwhal-fleet.yaml` and `narwhal-fleet-secrets.yaml`, refusing to overwrite either.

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

`init` fetches and verifies the installed release's manifest. See [Verifying a release](release.md) to supply a local manifest.

### Configure the checkpoint source

`--model` accepts:

| Value | Checkpoint |
| --- | --- |
| Absolute path | Existing directory at that path on every engine host. `init` reads `config.json` and hashes the tree on each host. |
| `hf://<owner>/<name>` | Hugging Face Hub repository. `init` pins the `main` HEAD commit in `spec.engines.model.fetch.revision`. |
| `s3://<bucket>/<prefix>` | Every object under the prefix in an S3-compatible bucket. |

`init` downloads `hf://` or `s3://` sources once into `runs/models` on the workstation and computes the digest. During `run`, the `model` stage copies it to `~/narwhal/models/<name>` on each engine host, skipping hosts that already match.

For private sources, export the token on the workstation and pass its variable name to `--model-token-env`. Use a raw token for Hugging Face, or `<access key ID>:<secret access key>` (plus `:<session token>` for temporary credentials) for S3. `init` writes it as `modelToken` in the secrets file.

Either way, `init` records the digest in `spec.engines.model.treeSha256`, and engines reject mismatched checkpoints. See [Engines and model](../reference/configuration/engines.md) for endpoint, region, and cache fields.

### Run init

Generate the fleet file for two engine hosts serving `/srv/models/served-model`:

```bash
narwhal deploy init \
  --hosts deploy@host-a,deploy@host-b \
  --known-hosts ssh.known_hosts \
  --model /srv/models/served-model
```

This creates a single router on the first engine host. For a standby router, follow [Add a router pair](#add-a-router-pair) instead.

`init` prints discovered GPUs, engine layout, transport, model and context length, engine image, router URL, release, and generated secrets, followed by the next `narwhal deploy plan` command.

Comments above each field explain where its value came from. `init` leaves `slo.ttftS` and `slo.tpotS` unset so `fleet-limits` derives them from measurements. Edit the file to override values (see [NarwhalFleet](../reference/configuration/narwhalfleet.md)).

!!! warning

    If the router URL uses a public address, `init` prints a warning: the router, engines, and sidecars bind to that interface. Restrict those ports with a firewall, or delete both files and rerun `init` with `--interface`.

### Keep the secrets file private

The secrets file stores `routerToken` and `attestationKey`, plus `engineKey` (for SGLang or `--engine-key`) and `modelToken` (for `--model-token-env`). `init` creates it with mode `0600`. Later commands reject files owned by another user or readable by group/others. Containers mount the control token and engine key as read-only files so `docker inspect` hides them. See [Credentials in containers](../concepts/security.md#credentials-in-containers).

`init` and the first `run --hosts` require an SSH key or agent. For password-only hosts, see [SSH host preparation](ssh-hosts.md#record-the-host-keys). For secrets schema details, see [SSH target](../reference/configuration/ssh.md#secrets-file).

## Add a router pair

Skip to [Deploy the fleet](#deploy-the-fleet) to run a single router.

Pass `--router-pair` to `init` instead of the command in [Run init](#run-init) to add three sections to the fleet file. This requires at least three hosts.

| Section | Process | Default host |
| --- | --- | --- |
| `spec.ssh.standby` | Standby router | A host other than the primary router host |
| `spec.ssh.loadBalancer` | HAProxy for client traffic | A GPU-less host if available, otherwise a host running neither router |
| `spec.ssh.lease.witnessHost` | `narwhal-witness` lease arbiter | The load balancer host |

Deploy with a third host running HAProxy and the witness:

```bash
narwhal deploy init \
  --hosts deploy@host-a,deploy@host-b,deploy@host-c \
  --known-hosts ssh.known_hosts \
  --model /srv/models/served-model \
  --router-pair
```

Routers bind port 8000, HAProxy binds port 8080, and the witness binds port 8470. HAProxy forwards completion routes, `/v1/models`, `/health`, `/ready`, and `/narwhal/targets` to a healthy router, returning HTTP 404 elsewhere. `/narwhal/targets` requires the control token used by Prometheus.

Both SSH HAProxy listeners accept HTTP/1.0 and HTTP/1.1 only. Clients sending the HTTP/2 preface receive `HTTP/1.1 405 Method Not Allowed`.

A comment above `spec.ssh.standby` notes which host failures the fleet survives. Move any role by changing its `host` to another name in `spec.ssh.hosts`, and rerun `plan` to inspect updated fault tolerance. See [Router lease and failover](../concepts/router-failover.md) for primary election.

### Serve over TLS

HAProxy serves HTTP at `spec.ssh.loadBalancer.url`. To enable TLS, copy a PEM file containing the certificate, chain, and private key onto the load balancer host, make it readable by the SSH user, and configure it in the fleet file:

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

HAProxy binds `tls.url`'s host and port, accepts TLS 1.2+, and advertises only `http/1.1` via ALPN. Clients offering `h2` and `http/1.1` negotiate HTTP/1.1, while `h2`-only clients (such as Go HTTP/2 or gRPC) fail ALPN negotiation. Clients sending the HTTP/2 preface get HTTP 405. The TLS listener forwards the same routes as HTTP except `/narwhal/targets` (HTTP 404). Restart `narwhal-<run id>-load-balancer` with `docker restart` after renewing the certificate. The `load-balancer` stage probes `/ready` at `tls.url` and validates the certificate against that hostname.

If `tls.url` doesn't resolve to the load balancer address (for example behind NAT), set `tls.bind` (such as `0.0.0.0:8443`). The stage then probes `/ready` at `tls.bind` (loopback for wildcards) and validates the certificate against `tls.url`.

Monitoring and deployment stages keep using HTTP. Expose only the TLS port to clients (see [Open the firewall](ssh-hosts.md#open-the-firewall)).

## Deploy the fleet

### Preview the run

`plan` reads the fleet and secrets files and connects to each host to verify Docker, ports, model directories, engine images, and router-pair clocks. It starts no processes.

```bash
narwhal deploy plan
```

`plan` prints warnings, lists whether each stage would run or skip (with reasons), and exits with status 1 on failure. Fix any reported host issue and rerun `plan`.

### Run the stages

```bash
narwhal deploy run
```

`run` repeats host checks, runs stages in order, streams per-instance status, and saves the run record and evidence under `.narwhal/runs/<name>` (`spec.ssh.monitoring.fleetName`).

Stages execute in these groups:

| Stages | Purpose |
| --- | --- |
| `access`, `images`, `model`, `discover`, `roles` | Log in, pull release images, stage checkpoints, derive layout, and copy role files |
| `engine-inspect` to `engine-probe`, `cache-capture` | Check engine hosts, start engines, and verify HTTP endpoints |
| `transfer-measure`, `cache-groups`, `fabric-budget`, `fabric-edge` | Qualify the transfer fabric across engine hosts |
| `fleet-inventory`, `attest-capture`, `sidecar-start`, `sidecar-verify`, `finalize-fleet` | Attest engines and start sidecars |
| `profile`, `calibrate`, `fleet-limits`, `preflight` | Profile idle engines, calibrate TTFT deadline, derive SLOs, and run preflight |
| `witness-start`, `router-start`, `load-balancer`, `monitoring` | Start witness, routers, HAProxy, and monitoring |

`model` runs only with a remote checkpoint source. `witness-start` and `load-balancer` run only with a router pair. See [Deployment stages](../reference/stages.md).

In a terminal, a passing run prints `<name> is serving` with the endpoint, SLO targets, run directory, and status/tunnel commands. Piped output prints `Run <id> reached <stage>; <count> stage instances ran.`

On failure, `run` stops with the stage, cause, evidence directory, and a recovery link. Fix the cause and rerun `narwhal deploy run` to resume at that stage. See [Deployment stages](../troubleshooting/deploy.md) and [Rerunning a deployment](rerun.md).

### Validate the router fleet file

`fleet-limits` writes the router's `fleet.json` into its evidence directory, referencing engine URLs from `discover`'s `config/deployment.env`. Load those variables and validate the first attempt for `first-fleet`:

```bash
(. .narwhal/runs/first-fleet/stages/discover/attempt-1/config/deployment.env &&
  narwhal config validate --fleet .narwhal/runs/first-fleet/stages/fleet-limits/attempt-1/fleet.json)
```

`validate` prints `Validated <file>: <count> engines`, or reports the first error with exit status 2. See [Router fleet file](../reference/configuration/router-fleet-file.md).

### Check the fleet

```bash
narwhal deploy status
```

`status` prints each stage's state, attempt, and evidence directory from the run record, then checks every recorded process over SSH. It exits with status 1 for failed or timed-out stages, and status 3 if any process differs from its recorded state.

See [Checking fleet state](../operate/state.md) for live router-reported roles.

### Send a request

Routers bind to their host address, while Prometheus and Grafana bind loopback on the primary router host by default. Use the tunnel command printed by `narwhal deploy run` to forward local port 18000 to a single router (replacing `<router address>`):

```bash
narwhal deploy tunnel --remote-address <router address> --forward 18000:8000
```

Leave that terminal open (Ctrl-C closes it). For router pairs, `run` prints the command with `--role load-balancer` and HAProxy's address and port.

Send a chat completion from a second terminal using `spec.engines.model.name`:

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

`down` stops monitoring, HAProxy, routers, witness, sidecars, and engines in order, stopping only processes whose recorded identities still match and printing each as stopped or not running.

`down` preserves the run directory, fleet file, and secrets file. Run `narwhal deploy run` again to bring the fleet back up from the same run record.
