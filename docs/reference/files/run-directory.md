---
description: Run directory layout and per-stage evidence files for SSH hosts, Kubernetes, and the local target.
type: reference
---

# Run directory

A run directory holds one fleet's run record (`run.json`) and the evidence files from every deployment stage. For `run.json` and `deployment-status.json` field schemas, see [Run record and deployment status](run-record.md). For stage definitions, see [Deployment stages](../stages.md).

## Location

Pass `--run` to set the run directory path. `narwhal deploy run` creates the directory with mode `0700`.

| Target | Default path |
| --- | --- |
| SSH hosts | `.narwhal/runs/<name>`, where `<name>` is `spec.ssh.monitoring.fleetName` |
| Kubernetes | `.narwhal/runs/<namespace>`, where `<namespace>` is `metadata.namespace` |
| Local | `runs/dev` |

When the fleet file omits a valid fleet name or namespace, SSH hosts and Kubernetes fall back to `.narwhal/runs/first-fleet`.

Each run directory belongs to a single target. The stage runner rejects non-empty directories without a `run.json` file and directories initialized for a different target.

## Locate the files of a failed stage

`narwhal deploy status` prints each stage entry from `run.json`, including its key, status, latest attempt number, and attempt directory. For failed stages, it also prints the error message and a recovery documentation URL. On an interactive terminal, the SSH target renders a table. Otherwise, the command prints one entry per line.

For example, when `slo.tpotS` is lower than the engines' decode speed, `preflight` fails on router host `node-1`:

```text
preflight[node-1]: failed, attempt 8, <run directory>/stages/preflight/node-1/attempt-8
  node-1: run preflight exited 1: 8 gate(s) failed, 0 skipped; inspect <run directory>/stages/preflight/node-1/attempt-8/logs/node-1.log
  Recovery: https://docs.narwhal-inference.com/measure/preflight/#run-preflight
```

`narwhal deploy status` formats that output from the matching `stages` entry in `run.json`:

```json
"preflight[node-1]": {
  "status": "failed",
  "attempt": 8,
  "directory": "stages/preflight/node-1/attempt-8",
  "failure": {
    "message": "node-1: run preflight exited 1: 8 gate(s) failed, 0 skipped; inspect <run directory>/stages/preflight/node-1/attempt-8/logs/node-1.log",
    "recovery": "measure/preflight.md#run-preflight",
    "context": {
      "host": "node-1",
      "exit_status": 1,
      "log": "<run directory>/stages/preflight/node-1/attempt-8/logs/node-1.log"
    }
  }
}
```

To inspect failure evidence from `run.json`:

- Read `failure.context`. Host-image failures record `host`, `exit_status`, and `log`. Failed SSH commands record `host`, `operation`, `log`, and (on timeout) `budget_seconds`.
- List the attempt directory (`directory`, relative to the run directory). Failed attempts have an empty `outputs` list in `run.json`, while earlier attempts retain their files (for example, `stages/preflight/node-1/attempt-7`).
- Open the stage files listed in your target's table below. For `preflight` on SSH hosts, command output goes to `logs/<host>.log`, and `narwhal-check` writes `host/preflight-evidence.json` with `"status": "failed"` when gates fail.

## Common layout

Every target uses this directory layout (placed under `run-<id>/launch/` on the local target):

| Entry | Content |
| --- | --- |
| `run.json` | Run record. |
| `run.lock` | Lock file held exclusively while the runner executes. |
| `run.salt` | Secret salt used to key digests in `run.json`. |
| `stages/<stage>/attempt-<n>/` | Attempt directory for a fleet-wide stage. |
| `stages/<stage>/<instance>/attempt-<n>/` | Attempt directory for a stage scoped per host, engine, cache group, edge, or router host. |

The runner creates each attempt directory with mode `0700` and records every file from the latest attempt in `run.json` with its keyed digest, byte size, and permissions mode.

Alongside stage-specific evidence, an attempt directory can include:

| File | Content |
| --- | --- |
| `command.log` | Combined output from a stage that runs a single local command. |
| `<log>.<token>.stage.json` | Record for a supervised helper process (command, time budget, PIDs, state, and cleanup). |
| `<log>.<token>.stdout`, `<log>.<token>.stderr`, `<log>.<token>.result.json` | Standard streams and exit record for that supervised helper. |

## SSH hosts

On SSH fleets, the primary run directory lives on the management workstation:

| Workstation entry | Content |
| --- | --- |
| `deployment-status.json` | Deployment status summary. |
| `fleet/actions.jsonl` | Log of `narwhal fleet` `drain`, `readmit`, and `reset` actions. See [Fleet action log](command-results.md#fleet-action-log). |
| `live/<instance>/<host>.log` | SSH logs from live probes run by `plan`, `status`, and `run` outside stages. |
| `logs/<host>.log` | SSH log from `narwhal deploy shell --run`. |
| `stages/.../attempt-<n>/logs/<host>.log` | SSH command logs for that stage attempt on `<host>`. |

Each remote host stores its run files under `Narwhal-deploy/<run id>/` in the SSH user's home directory:

| Remote host entry | Content |
| --- | --- |
| `runs/deployment/env/.env.<role>` | Environment file for one role on this host. Router, witness, and sidecar containers do not mount it. |
| `runs/deployment/credentials/<process>/` | One file per credential variable for `<process>`, mounted read-only into that container at `/narwhal-credentials`. |
| `runs/deployment/fleet.json` | Router fleet file copied by the `roles` stage onto router hosts. |
| `runs/deployment/attestation.key` | Fleet attestation key derived from `routerToken` on engine and router hosts. |
| `runs/deployment/profiling-limits.json` | Profiling limits on router hosts. See [Profile and calibration files](profiles.md). |
| `runs/deployment/deployment-status.json` | Deployment status on router hosts. |
| `runs/deployment-tools/` | Engine-backend helper scripts on engine hosts. |
| `config/engine-launch.<role>.json` | Launch settings per engine role on this host. |
| `runs/deploy/<run id>/stages/...` | On-host stage attempt directories, mirroring the workstation relative paths. |
| `witness/lease.json` | Lease witness state file on the witness host. See [Router state files](router-state.md#witness-state-file). |

Each engine's on-host launch directory is `runs/deploy/<run id>/stages/engine-prepare/<role>/attempt-<n>/launch`. Its `credentials/` subdirectory holds the engine API key, mounted read-only into the engine container. Each attestation sidecar mounts its own engine's launch directory. Router and witness containers do not mount engine launch directories. Later engine stages write records into the launch directory and copy the outputs listed in [SSH stage files](#files-of-each-stage) back to the workstation's attempt directory.

<a id="files-of-each-stage"></a>

### SSH stage files

`<role>` denotes an engine role such as `engine-1`. Every attempt directory also contains `logs/`.

| Stage | Instance | Files in the attempt directory |
| --- | --- | --- |
| `access` | Host | `hostname.txt` |
| `images` | Host | `images.json`: release version, platform, and each pulled image's reference and local ID |
| `model` | | `staged.json`: checkpoint tree digest and status digest for each model directory per host |
| `discover` | | `config/hosts.local.json`, `config/fleet.json`, `config/engine-launch.local.json`, `config/engine-launch.sources.json`, `config/deployment.env`, `discovery/topology.json`, `discovery/manifest.json`, `discovery/hosts.json`, `discovery/engine-launch.json`, plus per-role `discovery/<role>.json`, `discovery/<role>-checkpoint.json`, and `discovery/<role>-inputs.json` |
| `roles` | Host | `roles/<host>/` per host with `.env.<role>`, `engine-launch.<role>.json`, helper scripts, `fleet.local.json`, and `profiling-limits.json` |
| `engine-inspect` | Engine | `inspection/` containing `host-inspection.json` and `inspection.log` |
| `engine-prepare` | Engine | `launch.json` (engine launch plan) |
| `engine-check` | Engine | `checked.json`, `image-check.log` |
| `engine-start` | Engine | `container.id`, `container-start.json`, and `engine.log` if startup failed |
| `engine-probe` | Engine | `probe/` containing `probe.json`, `health.txt`, `version.json`, `models.json`, plus `metrics.txt` and `completion.json` on applicable backends |
| `cache-capture` | Engine | `cache-layout.json` |
| `transfer-measure` | Engine | `transfer/before.prom`, `transfer/after.prom`, `transfer/transfer.json` |
| `cache-groups` | | `cache-groups.json` |
| `fabric-budget` | Cache group | `budget/budget.json` alongside copies of its input files |
| `fabric-edge` | Edge | `edge-results.json`, `edge/<sample>/` |
| `fleet-inventory` | Router host | `inventory.json`: engines, model, roles, and SHA-256 of the installed fleet file |
| `attest-capture` | Engine | `published-attestation.json`, and `attestation/` with `engine-attestation.json` plus captured source files |
| `sidecar-start` | Engine | Only `logs/` on the workstation. On the host, the sidecar writes `sidecar-<number>.log` and `sidecar-<number>.env` into the attempt directory. |
| `sidecar-verify` | Engine | `check/` (sidecar verification evidence) |
| `finalize-fleet` | Router host | `host/fleet.json` (fleet file populated with the engine contract) |
| `profile` | | `fleet.json` used for the sweep, plus `host/` with `fleet.json`, `profiles.json`, and `profiles.samples.json` |
| `calibrate` | | `host/` with `fleet.json`, `first-token-calibration.json`, and `calibration-base.json` when reusing an earlier calibration |
| `fleet-limits` | | `fleet.json` loaded by the routers, plus `profiles.json`, `profiles.samples.json`, and `first-token-calibration.json` |
| `preflight` | Router host | `host/preflight-evidence.json` |
| `witness-start` | | `witness.json` |
| `router-start` | Router host | `router.json`, `overhead.json`, and router responses under `router/`. On the router host, the attempt directory also holds `journal.jsonl`, rotated `journal.jsonl.1`, `router.log`, and `router.env`. |
| `load-balancer` | | `haproxy.cfg`, plus `haproxy.log` on the host if startup failed |
| `trial` | | See [Capacity trial files](capacity-trial.md) |

For attestation, cache, fabric, and transfer schemas, see [Attestation and fabric evidence](evidence.md). For profile and calibration schemas, see [Profile and calibration files](profiles.md). For `journal.jsonl`, see [Request journal](journal.md).

## Kubernetes

The Kubernetes controller stores each fleet's run directory on its state volume at `runs/<namespace>/<fleet UID>/`, and prunes older fleet directories in the same namespace beyond `spec.retainRuns` (see [Kubernetes controller](../../concepts/kubernetes-controller.md)).

On the workstation, a run directory tracks a single fleet UID. `narwhal deploy` runs an export Job to copy `run.json` and stage attempt directories from the state volume into the workstation directory. The export Job overwrites `run.json` and leaves existing stage files untouched.

| Workstation entry | Content |
| --- | --- |
| `kubernetes-fleet.json` | Tracked fleet identity (`namespace`, `name`, `uid`, and `context`). Recreating a fleet with a new UID requires a new run directory. |
| `kubernetes-export.json` | Highest exported attempt numbers keyed by stage directory. |
| `fleet/actions.jsonl` | Log of `narwhal fleet` `drain`, `readmit`, and `reset` actions. See [Fleet action log](command-results.md#fleet-action-log). |
| `kubectl/<time>-<pid>/` | Per-invocation `kubectl` logs. |
| `live/` | Live probe logs. |
| `run.json`, `stages/` | Exported run record and stage attempt directories. |

`run.lock`, `run.salt`, `credential.json`, and `controller-key-check.json` stay on the controller state volume and are never exported. The state volume directory also holds `deployment-status.json`, `model-tree.json` (checkpoint tree digest pinned by the first `discover` run), and `stale-inventory.json`.

<a id="files-of-each-stage-1"></a>

### Kubernetes stage files

| Stage | Files in the attempt directory |
| --- | --- |
| `access` | `access.json` |
| `discover` | `inspection/` (`topology.json`, per-role `<role>.json`, `<role>-checkpoint.json`, and `<role>/` Job files), `config/` (`fleet.json`, `engine-launch.json`, `engine-launch.sources.json`, `deployment.env`, and `topology.env`), and `package/` (`fleet.json`, `profiling-limits.json`, plus per-node `<node>/` with `.env.<role>`, `engine-launch.<role>.json`, and helper scripts) |
| `engine-prepare` | `launch/` containing `launch.json` and `kubernetes.json` |
| `install` | `objects.json` (applied manifests with credentials redacted) and `statefulset.json` |
| `engine-start` | `pod.json` |
| `engine-check` | `checked.json` |
| `cache-capture` | `published/cache-layout.json`, `cache-layout.json` |
| `transfer-measure` | `transfer/` |
| `cache-groups` | `cache-groups.json` |
| `fabric-budget` | `budget/` |
| `fabric-edge` | `edge-results.json`, `edge/` |
| `attest-capture` | `attestation/` containing `engine-attestation.json` and its source captures |
| `sidecar-verify` | `verify/` (sidecar verification evidence) |
| `finalize-fleet` | `host/fleet.json` |
| `profile`, `calibrate` | `host/` |
| `fleet-limits` | `fleet.json` plus profile and calibration files |
| `preflight` | `host/preflight-evidence.json` |
| `router-start` | `objects.json`, `router.json`, `router/` with router responses, and `readmit/` when routers readmit restarted engines |

Stages that run a gate Job write the Job log to `logs/<job>.log`.

## Local target

On the local target, `--run` sets the top-level fleet directory (`runs/dev` by default). Each start from a stopped state creates a new `run-<id>/` subdirectory where `<id>` is 12 hexadecimal digits. For usage, see [Running a local fleet](../../deploy/local.md).

| Entry | Written by | Content |
| --- | --- | --- |
| `fleet.yaml` | `deploy init` | Local `NarwhalFleet` specification. |
| `assets/` | `deploy init`, `deploy run` | Downloaded engine binary and model checkpoint. |
| `lifecycle.lock` | | Lock file coordinating local lifecycle commands. |
| `instance.json`, `template.json`, `fleet.json`, `engine-launch.json` | `deploy run` | Resolved instance settings, dev template, router fleet file, and engine launch file. |
| `lifecycle.json` | `deploy run`, `deploy down` | Fleet runtime state (`schema_version`, active `run` directory, `phase`, and started `processes`). |
| `router-token` | `deploy run` | Generated router control token when `NARWHAL_ROUTER_TOKEN` is unset. |
| `attestation-key` | `deploy run` | Shared attestation key used by sidecars to sign and by the router to verify. |
| `run-<id>/` | `deploy run` | Per-start runtime and stage files. |

Each `run-<id>/` directory contains:

| Entry | Content |
| --- | --- |
| `launch/` | `run.json` and stage attempt directories in the [common layout](#common-layout). |
| `fleet.json` | Fleet file loaded by the router. |
| `journal.jsonl`, `journal.jsonl.1` | Router request journal and rotated archive. |
| `router-state.json` | Router state handoff file. |
| `teardown.json` | Teardown timestamp, stopped processes, and errors written by `deploy down`. |
| `up-memory.jsonl` | GPU memory samples recorded while starting launched engines. |

For llama.cpp fleets, `narwhal deploy run` deletes earlier `run-<id>/` directories when starting a new run. `narwhal deploy down --target local --delete` removes the entire `--run` directory.

### Local stage files

| Stage | Files in the attempt directory |
| --- | --- |
| `package` | `fleet.json`, plus `<engine>.selected.json` per launched engine |
| `engine-prepare` | `<engine>/` launch directory containing `launch.json` |
| `engine-check` | `<engine>.log`, `<engine>.command.json` |
| `engine-start` | `native-start.log` or `native-start-shared.log` with its `.command.json`, or for llama.cpp fleets `<engine>.log` and `<engine>.command.json` per engine plus `slot-files/` |
| `attest-capture` | `attest-<number>.log` and `attest-<number>.command.json` when captured by this stage (`engine-attestation.json` lives in the engine launch directory) |
| `sidecar-start` | `sidecar-<number>.log`, `sidecar-<number>.command.json` |
| `finalize-fleet` | `fleet.json` |
| `profile` | `fleet.json` and `profiles.json`. Launched engines add `profile-<p>p<d>d.fleet.json` and `profiles-<p>p<d>d.json` for each measured prefill/decode split, along with per-sweep logs and `.command.json` records. |
| `router-start` | `router.log`, `router.command.json` |
| `verify` | `routed.json` on llama.cpp fleets, or `kv.json`, `preflight.log`, `preflight.command.json`, `completion.json`, and `<name>-metrics.txt` on other backends |
