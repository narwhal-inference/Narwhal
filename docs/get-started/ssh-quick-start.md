---
description: Deploy a fleet to SSH hosts with narwhal deploy run, send a request, and stop the fleet.
type: guide
---

# SSH quick start

Deploy a fleet to your SSH hosts, send a request through its router, and stop the fleet. Every command in this guide runs on the management workstation. For fleet configuration, router pairs, and stage details, see [Deploying to SSH hosts](../deploy/ssh.md).

## Prerequisites

- Complete [SSH host preparation](../deploy/ssh-hosts.md) to prepare each host and record its SSH host key in a known-hosts file on the workstation. Every engine host needs the same GPU model, and `run` connects only to hosts listed in that file.
- Complete [Get started](index.md) on the workstation. The workstation needs OpenSSH 8.5 or later.
- Install cosign v3 on the workstation. `run` checks the signature of the release manifest with it. See [Verifying a release](../deploy/release.md).

## Deploy the fleet

On the management workstation, run this command from a directory without `narwhal-fleet.yaml` or `narwhal-fleet-secrets.yaml`. Pass the SSH destination of each engine host with `--hosts`, the known-hosts file with `--known-hosts`, and the Hugging Face Hub repository with `--model`:

```bash
narwhal deploy run \
  --hosts deploy@host-a,deploy@host-b \
  --known-hosts ssh.known_hosts \
  --model hf://<owner>/<name>
```

`run` writes `narwhal-fleet.yaml` alongside `narwhal-fleet-secrets.yaml` (mode 0600, with a generated router token). To build those files, it pulls the release host image on each host to inspect hardware and fetches the model once into `runs/models` on the workstation.

`run` sizes the layout automatically (two engines on a single host, or one per host across multiple hosts) and places the router on the first engine host.

`run` then checks Docker and listening ports on each host and runs every stage through `monitoring`, saving the run record in `.narwhal/runs/first-fleet`. In a terminal, it prints progress for each stage and finishes with `first-fleet is serving`, the router, Prometheus, and Grafana addresses, and the commands to check and reach the fleet.

When a host check or stage fails, `run` stops and prints the stage name, a recovery link, and its evidence directory. Fix the cause and run `narwhal deploy run` again without the first-run flags. It reads the existing fleet file and resumes at the failed stage. For common causes, see [Deployment stages](../troubleshooting/deploy.md).

## Check the fleet

```bash
narwhal deploy status
```

`status` prints each stage's state and evidence from the run record, then checks on the hosts whether every process started by the run is still up.

## Send a request

The `run` summary includes a `narwhal deploy tunnel` command that forwards local port 18000 to the router. Run it in a second terminal and leave it open:

```bash
narwhal deploy tunnel --remote-address <router address> --forward 18000:8000
```

The served model name is the last part of the `--model` source. Send a chat completion through the tunnel:

```bash
curl http://127.0.0.1:18000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model": "<name>", "messages": [{"role": "user", "content": "What is the capital of France?"}], "max_tokens": 64}'
```

The router returns the completion as one JSON object. For the request and response fields, see [Completion routes](../reference/http-api/completions.md).

## Stop the fleet

```bash
narwhal deploy down
```

`down` stops the monitoring stack, router, sidecars, and engines started by the run, printing each as stopped or not running. Run `narwhal deploy run` again to bring the fleet back up from the same fleet file.
