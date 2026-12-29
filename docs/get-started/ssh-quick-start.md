---
description: Deploy a fleet to SSH hosts with narwhal deploy run, send a request, and stop the fleet.
type: guide
---

# SSH quick start

Deploy a fleet to remote GPU hosts over SSH, send a chat completion, and stop the fleet. Run every command below on your management workstation. For custom layouts, router pairs, and stage details, see [Deploying to SSH hosts](../deploy/ssh.md).

## Prerequisites

- Prepare each GPU host and save its SSH host key to a known-hosts file: see [SSH host preparation](../deploy/ssh-hosts.md). Every engine host needs the same GPU model, and `run` connects only to hosts in that file.
- Complete [Get started](index.md) on the workstation, with OpenSSH 8.5 or later.
- Install cosign v3 so `run` can check the release manifest signature. See [Verifying a release](../deploy/release.md).

## Deploy the fleet

From a directory without `narwhal-fleet.yaml` or `narwhal-fleet-secrets.yaml`, pass your engine hosts (`--hosts`), known-hosts file (`--known-hosts`), and Hugging Face model (`--model`):

```bash
narwhal deploy run \
  --hosts deploy@host-a,deploy@host-b \
  --known-hosts ssh.known_hosts \
  --model hf://<owner>/<name>
```

On the first run, `narwhal deploy run`:

1. Pulls the release host image on each host to inspect hardware and fetches the model once into `runs/models` on the workstation.
2. Writes `narwhal-fleet.yaml` and `narwhal-fleet-secrets.yaml` (mode `0600`, with a generated router token).
3. Sizes the layout (two engines on one host, or one per host) and places the router on the first.
4. Checks Docker and listening ports, runs every stage through `monitoring`, and saves the run record in `.narwhal/runs/first-fleet`.

When deployment finishes, `run` prints `first-fleet is serving` along with the router, Prometheus, and Grafana addresses and follow-up commands.

If a host check or stage fails, `run` stops and reports the failed stage, its evidence directory, and a recovery link. Fix the issue and rerun `narwhal deploy run` without flags to resume from `narwhal-fleet.yaml`. See [Deployment stages](../troubleshooting/deploy.md) for failure causes.

## Check the fleet

```bash
narwhal deploy status
```

`status` prints stage states and evidence paths from the run record, then checks over SSH that each recorded process is running.

## Send a request

In a second terminal, forward local port 18000 to the router with the tunnel command printed by `run`:

```bash
narwhal deploy tunnel --remote-address <router address> --forward 18000:8000
```

Leave the tunnel open, then send a chat completion with `<name>` set to the last segment of `--model`:

```bash
curl http://127.0.0.1:18000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model": "<name>", "messages": [{"role": "user", "content": "What is the capital of France?"}], "max_tokens": 64}'
```

The router replies with a JSON completion object. See [Completion routes](../reference/http-api/completions.md) for request and response fields.

## Stop the fleet

```bash
narwhal deploy down
```

`down` stops the monitoring stack, router, sidecars, and engines from the run and reports each process as stopped or not running. Rerun `narwhal deploy run` to restart the fleet from `narwhal-fleet.yaml`.
