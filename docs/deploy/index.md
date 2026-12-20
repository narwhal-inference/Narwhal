---
description: Choose a deployment target and bring up a fleet on SSH hosts, Kubernetes, a local machine, or existing engines.
type: guide
---

# Deploy

Pick a deployment method based on your infrastructure. `narwhal deploy` brings up engines and routers on one of three targets selected with `--target`. For engines you already run, start the router manually. See [`narwhal deploy`](../reference/cli/deploy.md) for the full option reference.

## Targets

| Starting point | `--target` | Where the fleet runs | Guide |
| --- | --- | --- | --- |
| GPU hosts reachable over SSH from your workstation | `ssh` (default) | On those hosts | [SSH host preparation](ssh-hosts.md), then [Deploying to SSH hosts](ssh.md) |
| A Kubernetes cluster with GPU nodes | `kubernetes` | Inside the cluster, managed by the controller installed by the Helm chart | [Helm chart installation](helm-chart.md), then [Deploying to Kubernetes](kubernetes.md) |
| One Linux, WSL2, or Apple silicon macOS machine | `local` | As local processes from a dev template | [Running a local fleet](local.md) |
| Engines managed by your own automation | None | On those engines behind a manually started `narwhal-serve` router | [Running a router with existing engines](manual.md) |

Each `narwhal deploy` guide covers the full lifecycle, from provisioning through shutdown.

## Guides

Additional guides cover reruns, fabric qualification, gateways, and release verification:

<div class="grid cards" markdown>

-   [Rerunning a deployment](rerun.md)

    ---

    Change an input, rerun affected stages, and reuse eligible results from earlier runs.

-   [Qualifying the transfer fabric](fabric.md)

    ---

    Run `transfer-measure`, `cache-groups`, and `fabric` standalone and read their results.

-   [Gateway API and Istio](../integrations/gateway.md)

    ---

    Expose a Kubernetes fleet with an `HTTPRoute` or a Gateway API Inference Extension pool.

-   [Verifying a release](release.md)

    ---

    Verify release manifests and signatures, or build custom container images.

</div>
