---
description: Run day-two operations on a live fleet, with the CLI command or HTTP route and prerequisites for each task.
type: guide
hide:
  - toc
---

# Operate

Inspect, drain, resize, restart, upgrade, and debug a running fleet on SSH hosts, Kubernetes, or a local workstation. See [Deploy](../deploy/index.md) to deploy a new fleet, or [Troubleshooting](../troubleshooting/index.md) to diagnose failures.

## Commands and routes

`narwhal fleet` sends control requests to the router controlling the fleet (the lease holder in a router pair, or the single router). Run commands from the directory containing `narwhal-fleet.yaml`, or pass `--fleet FILE`.

| Target | How `narwhal fleet` connects |
| --- | --- |
| SSH hosts | Opens an SSH forward to each router host and loads the control token from the secrets file. Pass `--router URL` to query a reachable router directly. |
| Kubernetes | Pass `--target kubernetes` (or rely on target inference). Requires write access to `NarwhalFleet` (see [Helm chart installation](../deploy/helm-chart.md#grant-write-access-to-the-fleet)). The controller runs requests in a cluster Job. |
| Local fleets | Uses `runs/dev` automatically when `runs/dev` holds a local fleet and `narwhal-fleet.yaml` is absent, or when you pass `--target local`. |

`narwhal fleet watch`, `drain --wait`, `drain --wave --wait`, and `remove --wait` support SSH, Kubernetes, and `--target local` fleets. `narwhal fleet restart` supports SSH and Kubernetes fleets and rejects `--target local`. For all flags, see [`narwhal fleet`](../reference/cli/fleet.md).

### Inspect state, logs, and traffic

| Task | Command | Prerequisites |
| --- | --- | --- |
| Read routers, lease epoch, and engine placement | `narwhal fleet status` | A fleet file, local run, or `--router` |
| Explain controller split scores and guards | `narwhal fleet explain` | A running router on SSH, Kubernetes, or local |
| Watch live roles, latency, and switches | `narwhal fleet watch` | A running fleet on SSH, Kubernetes, or local |
| Stream redacted router and engine logs | `narwhal fleet logs`, `narwhal deploy logs` | A run directory or Kubernetes namespace |
| Send a test prompt or concurrency burst | `narwhal fleet ask` | A running fleet on SSH, Kubernetes, or local |
| Read deployment stages and host checks | `narwhal deploy status` | The run directory from `narwhal deploy run` |

### Drain and readmit engines (membership unchanged)

The primary drains one engine at a time under `individual` (see [Draining and readmitting engines](drain.md)):

| Task | Command | Prerequisites |
| --- | --- | --- |
| Drain one engine and return it | `narwhal fleet drain`, `narwhal fleet readmit` | `individual` policy, complete engine contract, all other engines active |
| Drain every engine as one wave | `narwhal fleet drain --wave` | Complete engine contract |
| Readmit a restarted wave | `narwhal fleet readmit <all engines>` | A drained or blocked wave running new processes |

### Change live router membership

| Task | Command | Prerequisites |
| --- | --- | --- |
| Add one engine | `narwhal fleet join` | `individual` policy, complete contract, all members active, profile for the candidate |
| Remove one engine | `narwhal fleet remove` | `individual` policy, complete contract, all other members active |
| Reconcile membership to the fleet file | `narwhal fleet reset` | The run directory from `narwhal deploy run` |

### Restart, upgrade, and collect diagnostics

| Task | Command | Prerequisites |
| --- | --- | --- |
| Restart one engine in place | `narwhal fleet restart` | `individual` policy, complete contract, no CUDA IPC KV peers on the host |
| Restart one router | `narwhal fleet restart --role` | Ready peer router in a pair, or `--allow-outage` for a single router |
| Restart engines, start a stopped router, or upgrade | `narwhal deploy run` | The run directory from `narwhal deploy run` |
| Forward router or monitoring ports | `narwhal deploy tunnel --service router` | An SSH or Kubernetes fleet |
| Summarize or tail request journals | `narwhal journal summary`, `narwhal journal tail` | A router `journal.jsonl` file or run directory |
| Collect a redacted diagnostic bundle | `narwhal diagnostics collect` | A router reachable from your workstation |

<div class="grid cards" markdown>

-   [Checking fleet state](state.md)

    ---

    Inspect routers, lease state, membership, and deployment stages.

-   [Draining and readmitting engines](drain.md)

    ---

    Take an engine out of placement and return it after readmission checks pass.

-   [Restarting engines](restart-engines.md)

    ---

    Restart one engine or the whole fleet under each restart policy.

-   [Adding and removing engines](membership.md)

    ---

    Add or remove engines on a running router and reconcile back to the fleet file.

-   [Recovering a router](routers.md)

    ---

    Check standby takeover, restart a router, and recover a fenced router.

-   [Upgrading a fleet](upgrade.md)

    ---

    Move a fleet to a new release, and upgrade the Helm chart and its custom resource definition (CRD).

-   [Managing multiple fleets](multiple-fleets.md)

    ---

    Save short fleet names, watch fleets together, and balance requests behind one local HAProxy endpoint.

-   [Collecting diagnostics](diagnostics.md)

    ---

    Save router snapshots and run files to a redacted bundle, or open a shell or tunnel to a host.

</div>
