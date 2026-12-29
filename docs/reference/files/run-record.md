---
description: Field schemas for the narwhal.deployment-run record in run.json and the narwhal.deployment-status document.
type: reference
---

# Run record and deployment status

`narwhal deploy run` records the latest attempt of every deployment stage in `run.json`. On SSH hosts and Kubernetes, Narwhal also writes a run summary to `deployment-status.json`. For run directory paths and stage evidence files, see [Run directory](run-directory.md). For stage invalidation and reuse rules, see [Deployment stages and reuse](../../concepts/deployment-stages.md).

| Question | File | Relevant fields |
| --- | --- | --- |
| When did each stage run, why did it run, and how did it end? | `run.json` | `started_at`, `ended_at`, `attempt`, `reasons`, and `failure` on each stage entry |
| Is the fleet deployed, and when was it last qualified, profiled, and calibrated? | `deployment-status.json` | `stages[].state`, `last_passed_at`, `qualified_at`, `profiled_at`, and `calibrated_at` |

<a id="one-stage-in-both-documents"></a>

## How `run.json` maps to `deployment-status.json`

In this example from an SSH router pair (timestamps rounded to milliseconds), `preflight` passed on `node-1` (attempt 4) and `node-2` (attempt 3). `run.json` stores full attempt metadata:

```json
"preflight[node-1]": {
  "stage": "preflight",
  "instance": "node-1",
  "status": "passed",
  "attempt": 4,
  "started_at": 1796432851.876,
  "ended_at": 1796432902.542,
  "reused": null
},
"preflight[node-2]": {
  "stage": "preflight",
  "instance": "node-2",
  "status": "passed",
  "attempt": 3,
  "started_at": 1796432902.559,
  "ended_at": 1796432958.378,
  "reused": null
}
```

The writer copies each entry into `stages[]` in `deployment-status.json` (renaming `status` to `state`) and sets `qualified_at` to the latest passed `preflight` timestamp. It omits attempt numbers, start and end timestamps, and failure payloads:

```json
{
  "qualified_at": 1796432958.378,
  "stages": [
    {"stage": "preflight", "instance": "node-1", "state": "passed"},
    {"stage": "preflight", "instance": "node-2", "state": "passed"}
  ]
}
```

## Run record

| | |
| --- | --- |
| Schema | `narwhal.deployment-run`, version 7 |
| Path | `run.json` in the run directory (`launch/run.json` on the local target), mode `0600` |
| Written by | Stage runner of `narwhal deploy run`, Kubernetes controller, and `narwhal deploy status` on SSH hosts |

The stage runner holds an exclusive `flock` on `run.lock` while executing. Any concurrent runner on the same directory stops. The runner rewrites `run.json` when opening or releasing the run, when a stage attempt starts or finishes, and when an attempt records a Kubernetes Job. On SSH hosts, `narwhal deploy status` acquires the same lock and updates `run.json` when it detects a restarted process.

This build reads schema version `7` only. If a directory contains an older version, pass a new run directory so Narwhal executes every stage fresh.

### Top-level fields

Alongside `schema` and `schema_version`, `run.json` contains exactly these fields:

| Field | Type | Meaning |
| --- | --- | --- |
| `run_id` | string | 32-digit hexadecimal run ID assigned when creating the record. |
| `target` | string | Deployment target: `dev`, `ssh`, or `kubernetes`. |
| `narwhal_version` | string | Narwhal version of the most recent runner. |
| `revision` | string | `sha256:` source digest of the most recent runner. |
| `graph_sha256` | string | `sha256:` digest of the stage dependency graph. |
| `created_at`, `updated_at` | float | Creation and last-update timestamps in epoch seconds. Runners update `updated_at` when opening or releasing a run, and `narwhal deploy status` updates it after recording a restarted process. |
| `lock` | object or null | Active lock holder (`owner` and `acquired_at`), or `null` once released. |
| `stale_locks` | list | Locks left behind by runners that exited without releasing the run (`owner`, `acquired_at`, and `found_at`). |
| `inputs` | object | Run input facts keyed by name, each storing a keyed `digest` and `source`. |
| `until` | string or null | Final stage requested for the latest run. Always set on SSH hosts (`--until`, `trial` with `--trial`, or `monitoring`). Null on the local target, and on Kubernetes when `spec.until` is unset. |
| `stages` | object | Stage entries keyed by stage or `<stage>[<instance>]`. |

Each `owner` object records `pid`, `boot_id`, `start_ticks`, `hostname`, `user`, and `argv` of the runner process.

### Digests

The run directory stores a secret per-directory salt in `run.salt` (mode `0600`). The runner hashes input fact digests (`inputs` and `input_digests`) and output file digests with salt-keyed HMAC-SHA256 over the underlying `sha256:` digest, formatted as `hmac-sha256:<hex>`. Stage-produced fact digests remain plain `sha256:` values. Compare `hmac-sha256:` digests only within the same run directory.

### Stage entries

Each key in `stages` is `<stage>` for fleet-wide stages, or `<stage>[<instance>]` for stages scoped per host, engine, cache group, edge, or router host. Every stage entry contains exactly these fields:

| Field | Type | Meaning |
| --- | --- | --- |
| `stage` | string | Stage name. |
| `scope` | string | Stage scope. See [Deployment stages](../stages.md). |
| `instance` | string | Instance identifier (empty for fleet-wide stages). |
| `status` | string | Outcome of the latest attempt. See [Status values](#status-values). |
| `attempt` | integer | 1-based attempt number of the latest run. |
| `directory` | string | Attempt directory relative to the run directory (`stages/<stage>/attempt-<n>` or `stages/<stage>/<instance>/attempt-<n>`). |
| `definition` | string | `sha256:` digest of the stage's graph definition. |
| `input_digests` | object | Digests of facts the stage depended on when the attempt started. |
| `outputs` | list | Attempt output files excluding `live_outputs`, each recording `path` (relative to the run directory), keyed `hmac_sha256`, `size` in bytes, and four-digit octal `mode`. |
| `live_outputs` | list of strings | Paths actively written by a running process and excluded from `outputs` digests. |
| `products` | object | Stage-produced facts keyed by name. |
| `processes` | list | Identities of processes started by the stage. |
| `command` | object or null | Local command record (`argv`, `cwd`, `exit_code`, and `log`) for single-command local stages (`exit_code` is `null` while running). |
| `started_at` | float | Attempt start timestamp. |
| `ended_at` | float or null | Attempt completion timestamp (`null` while running). |
| `failure` | object or null | Failure details (`message`, `recovery`, and `context`). |
| `invalidation` | string or null | Reason the attempt is not current. |
| `jobs` | list of strings | Kubernetes Jobs created by the attempt. |
| `job_uids` | object | UIDs of `jobs`, keyed by Job name. |
| `stale_jobs` | list of strings | Kubernetes Jobs from earlier attempts pending deletion. |
| `reasons` | list of strings | Reasons the attempt executed. |
| `observed_at` | object | Latest runner observation timestamp for each live product. |
| `reused` | object or null | Provenance of an attempt imported from another run. |

`failure.recovery` points to the stage's recovery documentation section, and `failure.context` holds action-specific diagnostics (such as lock owner metadata and helper processes on an interrupted attempt).

`reused` records `run_id` and `run` of the source run, the source entry's `attempt`, the original `measured_at` timestamp, and matching `digests`. See [Rerunning a deployment](../../deploy/rerun.md).

### Status values

| `status` | Meaning | `ended_at` | `failure` |
| --- | --- | --- | --- |
| `running` | The attempt is executing, or its runner exited before recording completion. | null | null |
| `passed` | The attempt succeeded. | set | null |
| `failed` | The stage action raised an error. | set | set |
| `timeout` | The stage exceeded its time budget. | set | set |
| `cancelled` | An interrupt or stop request terminated the attempt. | set | set |
| `interrupted` | A subsequent runner found the attempt stuck in `running` after its runner exited, or the action stopped mid-execution. | set | set |
| `invalidated` | A passed or interrupted attempt is stale because an upstream stage output changed, another instance of the stage changed a product, or a produced fact was consumed. | set | null |

When you remove an engine, host, or network path from a fleet, the runner marks its unfinished attempts as `invalidated`, and both `Ready` and `narwhal deploy status` ignore them.

Only `invalidated` entries populate `invalidation`, and only `passed` or `invalidated` entries can populate `reused`.

## Deployment status

| | |
| --- | --- |
| Schema | `narwhal.deployment-status`, version 1 |
| Path | `deployment-status.json` in the run directory |
| Read by | Router (`narwhal-serve --deployment-status`) on every `/metrics` scrape |

On SSH hosts, `narwhal deploy run` builds `deployment-status.json` from `run.json` when a run ends (whether passed, failed, or cancelled). Once `roles` has passed on every host, the runner uploads the file to `~/Narwhal-deploy/<run_id>/runs/deployment/deployment-status.json` on each router host. On Kubernetes, the controller writes `deployment-status.json` before and after each run and updates the `deployment-status` ConfigMap under key `deployment-status.json`.

For Prometheus metrics exported from this file, see [Deployment and process metrics](../telemetry/process-metrics.md).

| Field | Type | Meaning |
| --- | --- | --- |
| `fleet` | string | Fleet name. |
| `target` | string | `ssh` or `kubernetes`. |
| `run_id` | string | Run ID. |
| `updated_at` | float | Latest `ended_at` or `started_at` timestamp across covered stage entries. |
| `last_passed_at` | float or null | Latest stage `ended_at` once the final stage finishes and every covered entry in `stages` has passed. Otherwise retained from the prior status document. |
| `qualified_at` | float or null | Timestamp of the latest passed `preflight`. |
| `profiled_at` | float or null | Timestamp of the latest passed `profile`. |
| `calibrated_at` | float or null | Timestamp of the latest passed `calibrate`. |
| `stages` | list | Covered stage entries in execution order, excluding removed engines, hosts, and network paths. |
| `fabric` | list | Passed `fabric-edge` entries whose attempt directory contains `edge-results.json`, sorted by edge. |
| `engines` | list | Passed `attest-capture` entries, sorted by engine ID. |
| `engine_nodes` | list | Kubernetes only: `iid`, `node`, and `ready` per engine, sorted by engine ID. |

The status document covers stages through the run's target stage: `monitoring` on SSH hosts (`trial` when `until` is `trial`), and `until` on Kubernetes (`router-start` when `until` is `null`). For reused stages, the writer copies `qualified_at`, `profiled_at`, and `calibrated_at` from the source run's `measured_at` timestamp.

| Field of `stages[]` | Type | Meaning |
| --- | --- | --- |
| `stage` | string | Stage name. |
| `instance` | string | Instance identifier. |
| `state` | string | Stage `status` copied from `run.json`. |
| `reused_from` | string | Source run ID (present only on reused entries). |

| Field of `fabric[]` | Type | Meaning |
| --- | --- | --- |
| `edge` | string | Directed host edge name. |
| `measured_gbps` | float | Minimum measured bitrate across the edge's samples. |
| `budget_gbps` | float | Maximum required bitrate across the source roles in those samples. |

| Field of `engines[]` | Type | Meaning |
| --- | --- | --- |
| `iid` | string | Engine ID (`n<number>`). |
| `generation` | string | Attested engine binding (`binding` product from `attest-capture`). |
| `attested_at` | float or null | Completion timestamp of the `attest-capture` attempt. |
