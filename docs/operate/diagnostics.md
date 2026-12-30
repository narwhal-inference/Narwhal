---
description: Collect a redacted diagnostic bundle with narwhal diagnostics collect, export Kubernetes evidence, and access SSH hosts with deploy shell and deploy tunnel.
type: guide
---

# Collecting diagnostics

When investigating an incident or deployment failure, use `narwhal diagnostics collect` to package redacted router state and run files into a directory. You can also export cluster run evidence from Kubernetes with `narwhal deploy status`, or inspect SSH fleet hosts directly with `narwhal deploy shell` and `narwhal deploy tunnel`.

For command flags, see [`narwhal`](../reference/cli/narwhal.md) and [`narwhal deploy`](../reference/cli/deploy.md). For bundle contents and redaction rules, see [Diagnostic bundle](../reference/files/diagnostic-bundle.md).

## Prerequisites

To collect a bundle from a router:

- Confirm that your workstation can reach the router over HTTP. On SSH hosts, [forward the router port](#forward-a-router-port).
- Set `NARWHAL_ROUTER_TOKEN` to the fleet control token.

## Collect a bundle

### Run the collection

Collect snapshots from a router at `http://127.0.0.1:18000`, the fleet file, and an SSH run record into a new `bundle` directory:

```bash
narwhal diagnostics collect --router http://127.0.0.1:18000 --out bundle \
  --fleet narwhal-fleet.yaml --artifact .narwhal/runs/<name>/run.json
```

`collect` creates `--out` and writes the redacted bundle inside it. The parent directory must already exist, and `--out` must not exist yet.

Pass one or more source flags to select what `collect` includes:

| Source | Option |
| --- | --- |
| Router `/health`, `/ready`, `/narwhal/state`, `/narwhal/lifecycle`, and `/metrics` responses | `--router` |
| Fleet file | `--fleet` |
| Logs, stage records, and engine files from one run (`runs/dev/run-<id>` locally, or an SSH or Kubernetes run directory) | `--run` |
| Local fleet instance, lifecycle, fleet, and current-run files | `--instance`, instead of `--run` |
| Any other regular file | `--artifact`, repeated per file |

When you pass an SSH or Kubernetes run directory to `--run`, `collect` copies `run.json`, `deployment-status.json`, and `.json`, `.log`, `.stdout`, and `.stderr` files under `stages/`. Pass `--artifact` for any other file in the run directory.

`collect` queries diagnostic routes directly, so a standby returns its own `/narwhal/state` and `/narwhal/lifecycle` responses. To compare both routers in a pair, collect a separate bundle from each router.

### Read the result

`collect` prints a summary table of the bundle path, overall `status`, and collected sources, and records outcomes, byte sizes, and SHA-256 digests in `manifest.json`. Pass `--format json` for a JSON command result.

| `status` | Exit status | Meaning |
| --- | :---: | --- |
| `success` | 0 | `collect` read every source. Redacted logs can still be truncated. |
| `partial` | 3 | At least one source failed, timed out, was excluded, or exceeded the size limit. Check `manifest.json` for details. |

A router that is not ready returns HTTP 503 for `/ready`, which marks the bundle `partial`.

`collect` times out after 5 seconds per source and 30 seconds overall, and truncates any source larger than 8 MiB to its first 8 MiB. Override these limits with `--source-timeout`, `--timeout`, and `--max-source-bytes`.

### Check the bundle before you share it

`collect` replaces credential fields, bearer and basic credentials, URL credentials, and credential environment variables with `[REDACTED]` in collected files. In non-JSON files, `collect` drops all content after the first detected credential or request payload, so keep your original logs.

`collect` skips credential files (secrets files, `.env` files, and private keys), strips prompts, messages, and completions, and excludes `journal.jsonl`, `journal.jsonl.1`, and `completion.json`.

!!! warning

    Passing `--include-request-content` keeps the request journal and the prompt and completion fields in the bundle. Use this flag only when the recipient is authorized to read client request content.

`collect` redacts values by pattern matching and leaves hostnames, addresses, and commands intact. Review the bundle before sharing it externally.

<a id="copy-the-evidence-of-a-kubernetes-fleet"></a>

## Export Kubernetes run evidence

On Kubernetes, the run directory lives on the cluster's state volume. Run `narwhal deploy status` to copy the run record and completed stage attempts into your local run directory:

```bash
narwhal deploy status --target kubernetes
```

The controller runs an export Job for each copy. `status` overwrites only the run record and stops if another local file has the same name with different content. `narwhal deploy run --target kubernetes` exports evidence the same way while watching the fleet.

For the directory layout, see [Run directory](../reference/files/run-directory.md).

## Access an SSH deployment host

### Open a shell on a host

Open an interactive shell on an SSH fleet host by passing a role such as `router` or `engine-1` to `--role`:

```bash
narwhal deploy shell --role router
```

If the local run directory contains a run record, `shell` starts inside the host image container at the deployment directory with the role environment loaded. Otherwise, `shell` opens a login shell on the host.

### Forward a router port

`tunnel` forwards local `127.0.0.1` ports to an SSH fleet host until interrupted. Pass `<local>:<remote>` to each `--forward` flag. By default, `tunnel` connects to `router`. Pass `--role standby-router` to target the standby router in a pair.

Each router listens on the address in its URL. Copy the router IP address and port from `narwhal fleet status`, and pass the IP address (not a hostname) to `--remote-address`:

```bash
narwhal deploy tunnel --forward 18000:<router port> --remote-address <router address>
```

`tunnel` prints `Keep this terminal open; Ctrl-C closes its forwards. SSH errors appear here.` and forwards `http://127.0.0.1:18000` to the router until you stop it.

Every router route except completion routes, `/v1/models`, `/health`, and `/ready` requires the control token as a bearer token. See [Authentication](../reference/http-api/control.md#authentication).
