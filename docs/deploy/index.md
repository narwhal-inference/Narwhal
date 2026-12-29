---
description: Choose a deployment target and start a fleet on SSH hosts, Kubernetes, a local machine, or existing engines.
type: guide
---

# Deploy

Choose a deployment target based on where your engines run. `narwhal deploy` starts and verifies engines and routers on SSH hosts, Kubernetes, or a local machine based on `--target`. If you already manage your own engines, start `narwhal-serve` manually instead. See [`narwhal deploy`](../reference/cli/deploy.md) for all CLI options.

## Targets

| Starting point | `--target` | Where the fleet runs | Guide |
| --- | --- | --- | --- |
| GPU hosts reachable over SSH from a management workstation | `ssh` (default) | On those hosts | [SSH host preparation](ssh-hosts.md), then [Deploying to SSH hosts](ssh.md) |
| A Kubernetes cluster with GPU nodes | `kubernetes` | Inside the cluster, managed by the Helm chart controller | [Helm chart installation](helm-chart.md), then [Deploying to Kubernetes](kubernetes.md) |
| One Linux, WSL2, or Apple silicon macOS machine | `local` | Local processes from a dev template | [Running a local fleet](local.md) |
| Engines managed by your own automation | None | Existing engines behind a manually started `narwhal-serve` router | [Running a router with existing engines](manual.md) |

## Guides

<div class="grid cards" markdown>

-   [Rerunning a deployment](rerun.md)

    ---

    Edit fleet inputs, rerun affected stages, and reuse profiles from earlier runs.

-   [Qualifying the transfer fabric](fabric.md)

    ---

    Run `transfer-measure`, `cache-groups`, and `fabric` standalone and read their verdicts.

-   [Gateway API and Istio](../integrations/gateway.md)

    ---

    Expose a Kubernetes fleet with an `HTTPRoute` or a Gateway API Inference Extension pool.

-   [Verifying a release](release.md)

    ---

    Verify release manifests, signatures, and provenance, or deploy custom container images.

</div>
