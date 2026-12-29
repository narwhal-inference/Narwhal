---
description: Diagnose and recover from SSH deployment failures reported by narwhal deploy run, indexed by stage message.
type: troubleshooting
---

# Deployment stages

When `narwhal deploy run` stops on SSH hosts, check whether any stage started:

- If `run` printed `narwhal: deploy run: <host>: <problem>` and exited before the first stage, see [`run` stops before the first stage](#run-stops-before-the-first-stage).
- If `run` printed `<stage>[<instance>] <status>`, see [A stage stops the run](#a-stage-stops-the-run) and the matching stage section below.
- If `narwhal deploy status` exited with status 3 on a deployed fleet, see [`status` reports a degraded fleet](#status-reports-a-degraded-fleet).

For stage execution order, see [Deployment stages](../reference/stages.md). For cluster deployments, see [Kubernetes fleets](kubernetes.md).

## `run` stops before the first stage

Before starting the first stage, `run` checks each host's Docker daemon, ports, and clock. `run` also checks the backend, model dtype, KV cache dtype, and per-engine `launch` entries against `discover` rules. On failure, `run` writes one line per problem to stderr and exits with status 1:

```text
narwhal: deploy run: <host>: <problem>
```

`run` omits `<host>` for `discover would refuse` problems. Pre-stage failures write no failed stage record or `Evidence` directory, so `narwhal deploy status` does not list them.

| Problem starts with | Action |
| --- | --- |
| `port <number>, where <process> will listen, is held by` | Stop the process holding the port, or configure a different listener port. |
| `port <number>: <first> and <second> would both listen on it on this host` | Assign a different port to one of the two processes. |
| `the model directory <path>` | Stage the checkpoint in `<path>`, or set a checkpoint source in the fleet file. |
| `the engine image <image>, which <roles> run, is not on this host` | Pull or load `<image>` on the host, or set an image already present on the host. |
| `this host's clock runs at least <seconds>s` | Synchronize clocks across the router and witness hosts. |
| `discover would refuse` | Update the fleet file or checkpoint to satisfy the reported constraint. |
| `<role>'s UCX TCP port range` | Choose a range outside `net.ipv4.ip_local_port_range` that does not overlap other engines on the host. |

For host prerequisites, see [SSH host preparation](../deploy/ssh-hosts.md).

## A stage stops the run

`run` stops at the first failing stage and prints a `<stage>[<instance>] <status>` panel with the failure cause and `Log`, `Evidence`, `Recovery`, and `Resume` rows. Without an interactive terminal, `run` writes these lines to stderr:

```text
narwhal: deploy run: <stage>[<instance>] <status>: <message>
Recovery: <link>
Evidence: <attempt directory>
```

| Exit status | Meaning |
| :---: | --- |
| 1 | A stage check failed, a stage command exited with status 1, or a fabric edge measured below its bandwidth budget. |
| 4 | A command could not start, exited with a non-zero status other than 1, or exceeded the stage time limit. |
| 130 | A signal or operator interrupted the run. |

1. Open the `Log` file (also listed after `inspect` in `<message>`) to review each host script, exit status, and command output.
2. Inspect the artifacts in the `Evidence` directory. See [Run directory](../reference/files/run-directory.md).
3. Fix the failure cause and run the command in the `Resume` row. `run` skips stages whose recorded results still hold and resumes from the failed stage.

To reprint the recorded state of every stage, run:

```bash
narwhal deploy status
```

`status` exits with status 1 while any stage is `failed` or `timeout`. For record fields, see [Run record and deployment status](../reference/files/run-record.md).

## A command on a host fails

`run` reports direct SSH operations (such as `management access` or `pull the release images`) as `<host>: blocked at <operation>: <cause>; inspect <log>`. `run` reports operations inside the host image (such as `check the image and plan`, `start the engine and wait for its health endpoint`, or `run preflight`) as `<host>: <operation> exited <status>: <cause>; inspect <log>`.

1. Read `<cause>`. After `blocked at`, `<cause>` is the last operator-facing line printed by the script (if any). After `exited`, `<cause>` is the last line of stderr, or stdout when stderr is empty.
2. Open `<log>` and find `[<stage>: <operation>]` to inspect the script, `exit=<status>`, and full output.
3. Fix the problem and run `narwhal deploy run` again.

| SSH error | Action |
| --- | --- |
| `the host key differs from the spec.ssh.knownHosts file or is missing from it` | Compare the host's key fingerprint against a trusted source, then add the current key to `spec.ssh.knownHosts`. |
| `the SSH connection failed before the command started` | Check the host address, jump host, and credentials in the fleet file and secrets file from the management workstation. See [SSH target](../reference/configuration/ssh.md). |

## A stage exceeds its time limit

On a stage timeout, `run` sets the stage status to `timeout` and reports `<host>: <operation> exceeded the <limit>s <stage> time limit; inspect <log>`. The stage log records `timeout=<limit>s; the host did not answer` if the host stopped responding, or `timeout=<limit>s; the host stopped the command` if the command ran past `<limit>`.

1. If the host did not answer, check SSH reachability from the management workstation.
2. If a slow operation timed out (such as staging a large checkpoint in `model` or running `profile`), raise its timeout in `spec.timeouts.stages` or raise `spec.timeouts.defaultSeconds`. See [NarwhalFleet](../reference/configuration/narwhalfleet.md).
3. Run `narwhal deploy run` again.

If `engine-start` fails with `the engine-start stage limit leaves no time for readiness; raise it above <seconds> seconds`, set the `engine-start` timeout above `<seconds>`.

<a id="another-runner-holds-the-run"></a>

## Another runner is using the run

Only one `narwhal deploy run` process can lock a run directory at a time. A second runner exits with `<run directory>: another runner holds this run: pid <pid> of <user> on <hostname> (<command>)`. Wait for that process to finish (or stop it), then run `narwhal deploy run` again.

`narwhal deploy status` still reads a locked run directory and appends `; reporting without recording restarts` to the lock notice. If an earlier `run` exited without releasing its lock, the next `run` takes over automatically and prints `this run found a stale lock of <owner>, which stopped without releasing the run; its owner is kept in the record's stale_locks`.

## The run was interrupted

On interruption, `run` marks the active stage `interrupted` or `cancelled` and exits with status 130. Rerun the same `narwhal deploy run` command to continue. `run` logs `resumes interrupted attempt <number>` when resuming.

## `images` refuses a host

| Message | Action |
| --- | --- |
| `the images stage needs the release manifest spec.release pins; run with --release-manifest FILE for a pre-release or air-gapped deploy` | Pass `--release-manifest FILE`. See [Verifying a release](../deploy/release.md). |
| `<host>: <name> <reference> has image ID <id> on <platform>, which the release manifest does not record` | Remove that image on `<host>` and rerun, or pin the release manifest that matches `<id>`. |
| `<host>: <name> <reference>: the host reported no image ID` | Inspect `[images: pull the release images]` in the stage log for the image pull error. |

## `fabric-edge` measures below the budget

`fabric-edge` fails with `measured <rate> Gbit/s, below the <budget> Gbit/s budget of <role>; see <link>` and `run` exits with status 1 when KV transfer bandwidth between two engine hosts falls below the role's first-token target.

1. Read the transfer sample files for that edge in the `Evidence` directory.
2. Fix the network path between the two hosts.
3. Rerun the fabric stages as described in [Qualifying the transfer fabric](../deploy/fabric.md).

For how Narwhal computes the bandwidth budget, see [Fabric qualification](../concepts/fabric-qualification.md).

## `witness-start` cannot read the lease

`witness-start` fails with `<host> cannot read the lease at <witness URL>: <error>; let both router hosts reach the witness port on <witness host>, as in <link>`. Open the witness port on `<witness host>` to both router hosts, then run `narwhal deploy run` again.

## `router-start` finds no router in control

`router-start` fails with `no router of the pair controlled the fleet within <seconds>s; read each router's /ready reason` when neither router acquires the lease and reports ready in time.

1. Request `/ready` on each router and read `reason`.
2. Resolve that `reason` using [Routers and failover](routers.md#ready-returns-http-503).
3. Run `narwhal deploy run` again.

`router-start` also fails when router forwarding overhead exceeds the fleet limit. In that case, the error message ends with `; the terms are in overhead.json`, saved in the `Evidence` directory.

## `load-balancer` does not start

| `start HAProxy` failure | Action |
| --- | --- |
| `HAProxy refused its rendered configuration, or Docker could not run it` | Check the stage log for the HAProxy validation error and fix `spec.haproxy` in the fleet file. |
| `Docker could not start the HAProxy container` | Check the stage log for the Docker daemon error. |

## `status` reports a degraded fleet

`narwhal deploy status` exits with status 3 when no stage is `failed` or `timeout`, yet at least one live check reports a state other than `holds`, `restarted and checked`, or `not recorded`. See [Check the deployment](../operate/state.md#check-the-deployment) for each state definition.

- For `restarted, not checked` or `not observed`, wait for the active `narwhal deploy` command to finish and run `status` again.
- For any other state, run `narwhal deploy run` to restart missing or changed processes. See [Rerunning a deployment](../deploy/rerun.md).

If an interrupted or failed start leaves an untracked container behind, `status` prints `<container> on <host>, the <name>: <running|exited>, from a start the run never recorded; the next narwhal deploy run or down removes it`.
