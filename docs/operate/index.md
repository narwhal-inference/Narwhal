---
description: Run day-two operations on a live fleet, with the CLI command or HTTP route and prerequisites for each task.
type: guide
hide:
  - toc
---

# Operate

These guides cover fleets already serving on SSH hosts or Kubernetes. To deploy a fleet, see [Deploy](../deploy/index.md). To diagnose a failure, see [Troubleshooting](../troubleshooting/index.md).

## Commands and routes

`narwhal fleet` sends each request to the lease-holding router. Run commands from the fleet file's directory, or pass `--fleet FILE`. On SSH hosts, `narwhal fleet` forwards to each router over SSH and reads the control token from the secrets file. On Kubernetes, the fleet controller runs the request in a Job. For all options, see [`narwhal fleet`](../reference/cli/fleet.md).

Inspect state without changing the fleet:

| Task | Command | Prerequisites |
| --- | --- | --- |
| Read routers, lease state, and engines | `narwhal fleet status` | A fleet file or `--router` |
| Read deployment stages and live checks | `narwhal deploy status` | The run directory of `narwhal deploy run` |

Take an engine out of placement and return it while keeping membership:

| Task | Command | Prerequisites |
| --- | --- | --- |
| Drain one engine, readmit it | `narwhal fleet drain`, `narwhal fleet readmit` | `individual` restart policy, a complete engine contract, no other engine out of service |
| Drain every engine as one wave | `narwhal fleet drain --wave` | A complete engine contract |
| Readmit a wave | `narwhal fleet readmit` with every wave member | A drained or blocked wave running new processes |

Change live router membership without editing the fleet file:

| Task | Command | Prerequisites |
| --- | --- | --- |
| Add one engine | `narwhal fleet join` | `individual` policy, complete contract, all members in service, a profile for the candidate |
| Remove one engine | `narwhal fleet remove` | `individual` policy, complete contract, no other member out of service |
| Return the fleet to its fleet file | `narwhal fleet reset` | The run directory of `narwhal deploy run` |

Restart, upgrade, and collect diagnostics:

| Task | Command | Prerequisites |
| --- | --- | --- |
| Restart one engine | `narwhal fleet restart` | `individual` policy, complete contract, no host CUDA IPC KV sharing |
| Restart engines, start a stopped router, upgrade | `narwhal deploy run` | The run directory of `narwhal deploy run` |
| Collect a diagnostic bundle | `narwhal diagnostics collect` | A router reachable from your workstation |

Under `individual`, drain and readmit one engine before draining another. The router rejects a drain while another engine is out of service. See [Draining and readmitting engines](drain.md).

On Kubernetes, the workstation requires write access to the NarwhalFleet (see [Helm chart installation](../deploy/helm-chart.md#grant-write-access-to-the-fleet)). `narwhal fleet watch` supports SSH and `--target local` fleets, while `drain --wait` and `remove --wait` support SSH hosts only.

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

    Add or remove engines on a running router and sync back to the fleet file.

-   [Recovering a router](routers.md)

    ---

    Check standby takeover, restart a router, and recover a fenced router.

-   [Upgrading a fleet](upgrade.md)

    ---

    Move a fleet to a new release, and upgrade the Helm chart and its custom resource definition (CRD).

-   [Collecting diagnostics](diagnostics.md)

    ---

    Save router snapshots and run files to a redacted bundle, or open a shell or tunnel to a host.

</div>
