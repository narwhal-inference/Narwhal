---
description: Run day-two operations on a live fleet, with the CLI command or HTTP route and prerequisites for each task.
type: guide
hide:
  - toc
---

# Operate

These guides are for a fleet that already serves on SSH hosts or on Kubernetes. To bring a fleet up, see [Deploy](../deploy/index.md). To find the cause of a failure, see [Troubleshooting](../troubleshooting/index.md).

## Commands and routes

`narwhal fleet` sends each request to the lease-holding router. Run commands from the directory containing the fleet file, or pass `--fleet FILE`. On SSH hosts, it connects to each router through an SSH forward and reads the control token from the secrets file. On Kubernetes, the fleet controller runs the request in a Job. For the options, see [`narwhal fleet`](../reference/cli/fleet.md).

Three operations are HTTP-only and have no CLI command. Send them to the lease-holding router with the control token as a bearer token.

Inspect state without changing the fleet:

| Task | Command | Prerequisites |
| --- | --- | --- |
| Read routers, lease state, and engines | `narwhal fleet status` | A fleet file, or `--router` |
| Read deployment stages and live checks | `narwhal deploy status` | The run directory of `narwhal deploy run` |

Take an engine out of placement and return it (keeping membership):

| Task | Command or route | Prerequisites |
| --- | --- | --- |
| Drain one engine, readmit it | `narwhal fleet drain`, `narwhal fleet readmit` | `individual` restart policy, a complete engine contract, no other engine out of service |
| Drain every engine as one wave | `POST /narwhal/lifecycle/drain` | A complete engine contract |
| Readmit a wave | `narwhal fleet readmit` with every engine of the wave | A drained or blocked wave whose engines run new processes |

Change live router membership (leaving the fleet file unchanged):

| Task | Command or route | Prerequisites |
| --- | --- | --- |
| Add one engine | `POST /narwhal/engines` | `individual` restart policy, a complete engine contract, no engine out of service, a profile for the new engine |
| Remove one engine | `DELETE /narwhal/engines/<engine>` | `individual` restart policy, a complete engine contract, no other engine out of service |
| Return the fleet to its fleet file | `narwhal fleet reset` | The run directory of `narwhal deploy run` |

Restart, upgrade, and collect diagnostics:

| Task | Command | Prerequisites |
| --- | --- | --- |
| Restart engines, start a stopped router, upgrade | `narwhal deploy run` | The run directory of `narwhal deploy run` |
| Collect a diagnostic bundle | `narwhal diagnostics collect` | A router reachable from your workstation |

Under the `individual` restart policy, drain one engine and readmit it before draining another. The router rejects a drain while any other engine is out of service. See [Draining and readmitting engines](drain.md).

On Kubernetes, the workstation needs write access to the NarwhalFleet, as in [Helm chart installation](../deploy/helm-chart.md#grant-write-access-to-the-fleet). `narwhal fleet watch` and `drain --wait` work on SSH hosts only.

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

    Verify standby takeover, restart a router, and recover a fenced router.

-   [Upgrading a fleet](upgrade.md)

    ---

    Move a fleet to a new release, and upgrade the Helm chart and its custom resource definition (CRD).

-   [Collecting diagnostics](diagnostics.md)

    ---

    Save router snapshots and run files to a redacted bundle, or open a shell or tunnel to a host.

</div>
