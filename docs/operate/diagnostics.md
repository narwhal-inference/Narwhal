---
description: Collect a redacted diagnostic bundle with narwhal diagnostics collect, export Kubernetes evidence, and access SSH hosts with deploy shell and deploy tunnel.
type: guide
---

# Collecting diagnostics

Two tasks use these commands:

- **Save evidence**: Collect a redacted diagnostic bundle containing router state and deployment artifacts with `narwhal diagnostics collect`. See [Collect a bundle](#collect-a-bundle). For a Kubernetes fleet, also [copy its evidence](#copy-the-evidence-of-a-kubernetes-fleet) from the cluster.
- **Access an SSH deployment host**: `narwhal deploy shell` opens a shell, and `narwhal deploy tunnel` forwards a router port. See [Access an SSH deployment host](#access-an-ssh-deployment-host).

For the options, see [`narwhal`](../reference/cli/narwhal.md) and [`narwhal deploy`](../reference/cli/deploy.md). For bundle contents and redaction rules, see [Diagnostic bundle](../reference/files/diagnostic-bundle.md).

## Prerequisites

To collect a bundle:

- Ensure the workstation can reach the router over HTTP. On SSH hosts, [forward the router port](#forward-a-router-port).
- Set `NARWHAL_ROUTER_TOKEN` to the fleet control token.

## Collect a bundle

### Run the collection

This command saves snapshots from the router at `http://127.0.0.1:18000`, the fleet file, and an SSH fleet's run record into a new `bundle` directory:

```bash
narwhal diagnostics collect --router http://127.0.0.1:18000 --out bundle \
  --fleet narwhal-fleet.yaml --artifact .narwhal/runs/<name>/run.json
```

`collect` creates `--out` and writes the redacted bundle inside it. The parent directory must exist, while `--out` must not. `manifest.json` records the result for each source.

The bundle includes these sources:

| Source | Option |
| --- | --- |
| Router `/health`, `/ready`, `/narwhal/state`, `/narwhal/lifecycle`, and `/metrics` responses | `--router` |
| Fleet file | `--fleet` |
| Logs, stage records, and engine files from one run (`runs/dev/run-<id>` locally, or an SSH/Kubernetes run directory) | `--run` |
| Local fleet instance, lifecycle, fleet, and current-run files | `--instance`, instead of `--run` |
| Any other regular file | `--artifact`, repeated per file |

From an SSH or Kubernetes run directory, `--run` collects `run.json`, `deployment-status.json`, and `.json`, `.log`, `.stdout`, and `.stderr` files under `stages/`. Pass any other run file with `--artifact`.

`collect` sends diagnostic requests, so a standby returns its own `/narwhal/state` and `/narwhal/lifecycle` documents. To compare both routers in a pair, collect one bundle from each.

### Read the result

`collect` prints a JSON object with the `status` and the `bundle` directory. For each source, `manifest.json` records the outcome, the size and the SHA-256.

| `status` | Exit status | Meaning |
| --- | :---: | --- |
| `success` | 0 | Every source was read. Redacted logs can be incomplete. |
| `partial` | 3 | At least one source failed, timed out, was excluded or exceeded the configured byte limit. `manifest.json` lists it. |

A router that is not ready returns HTTP 503 for `/ready`, so its bundle is `partial`.

Default timeouts are 5 seconds per source and 30 seconds overall. Each source is capped at 8 MiB, keeping the first 8 MiB if larger. Override with `--source-timeout`, `--timeout`, and `--max-source-bytes`.

### Check the bundle before you share it

`collect` replaces sensitive values with `[REDACTED]` in every collected file: credential field values, bearer and basic credentials, credentials in URLs, and credential environment variable values. In non-JSON files, `collect` drops everything after the first detected credential or request content, so keep your original logs.

`collect` skips credential files (secrets files, `.env` files, private keys), strips prompts, messages, and completions, and excludes `journal.jsonl`, `journal.jsonl.1`, and `completion.json`.

!!! warning

    `--include-request-content` keeps the request journal and the prompt and completion fields in the bundle. Use it only when the recipient is authorized to read client request content.

Redaction uses pattern matching and leaves host names, addresses, and commands intact. Review the bundle before sharing it externally.

## Copy the evidence of a Kubernetes fleet

On Kubernetes, the run directory lives on the cluster's state volume. `narwhal deploy status` copies the run record and finished attempts into your local run directory:

```bash
narwhal deploy status --target kubernetes
```

The fleet controller runs an export Job for each copy. Exports replace only the run record and stop if a local file shares the same name with different content. `narwhal deploy run --target kubernetes` copies evidence the same way while following the fleet.

For the directory layout, see [Run directory](../reference/files/run-directory.md).

## Access an SSH deployment host

### Open a shell on a host

`shell` opens an interactive shell on an SSH fleet host by role. `--role` selects the role, such as `router` or `engine-1`:

```bash
narwhal deploy shell --role router
```

If the run directory contains a run record, the shell opens inside the host image at the deployment directory with the role environment loaded. Otherwise it opens a login shell on the host.

### Forward a router port

`tunnel` forwards local `127.0.0.1` ports to a role host until interrupted. Each `--forward` takes a local port and a remote port. `--role` defaults to `router`, and `--role standby-router` selects the other router in a pair.

A router listens on the address in its URL. Copy the address and port from `narwhal fleet status`, passing the IP address (not a hostname) as `--remote-address`:

```bash
narwhal deploy tunnel --forward 18000:<router port> --remote-address <router address>
```

`tunnel` prints `Keep this terminal open; Ctrl-C closes its forwards. SSH errors appear here.` and holds the forward open, exposing the router at `http://127.0.0.1:18000`.

Every router route except completion routes, `/v1/models`, `/health`, and `/ready` requires the control token as a bearer token. See [Authentication](../reference/http-api/control.md#authentication).
