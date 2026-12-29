---
description: How Narwhal's router, engines, and deployment commands work across the request path and fleet lifecycle.
type: concept
---

# Concepts

Start with [Architecture](architecture.md) to inspect the processes in a fleet and trace one completion request end to end. The pages below cover live request serving, fleet operations, and deployment gates. For exact settings, routes, files, and metrics, see [Reference](../reference/index.md).

<a id="one-request-and-one-engine"></a>

## Serving

<div class="grid cards" markdown>

-   [Architecture](architecture.md)

    ---

    Trace a completion request across the router, prefill engine, and decode engine, and inspect the monitoring loop.

-   [Role control](role-control.md)

    ---

    The role controller scores prefill and decode splits against live demand and switches engine roles without reloading weights.

-   [Placement](placement.md)

    ---

    The scheduler estimates per-engine prefill and decode costs, enforces phase seats, and lends prefill capacity from decode engines.

-   [Prefix residency](prefix-residency.md)

    ---

    Attestation sidecars index KV cache events so the router sends repeated prefixes to warm engines.

-   [Admission and retries](admission.md)

    ---

    The router caps in-flight work, refuses requests projected to miss the SLO, and bounds retries with a shared budget.

-   [KV handoff](kv-handoff.md)

    ---

    Prefill engines transfer prompt KV caches directly to decode engines within connector lease and first-token bounds.

-   [Engine health](engine-health.md)

    ---

    The router classifies leg failures, tracks decode drift, and holds, probes, ejects, or readmits degraded engines.

</div>

## Fleet and deployment

<div class="grid cards" markdown>

-   [Engine lifecycle and membership](engine-lifecycle.md)

    ---

    Operators drain, restart, validate, add, and remove engines without stopping healthy peers.

-   [Router lease and failover](router-failover.md)

    ---

    A shared lease keeps one primary router in control and lets the standby take over from signed state handoffs.

-   [Engine attestation](attestation.md)

    ---

    Each engine's sidecar signs its live process identity, launch record, and fleet contract for router verification.

-   [Profiles and cost models](profiles.md)

    ---

    Measured prefill curves, decode planes, and first-token calibrations supply the latency models for placement and role control.

-   [Fabric qualification](fabric-qualification.md)

    ---

    Deployment stages measure directed host-pair bandwidth to confirm the network can sustain the KV handoff budget.

-   [Deployment stages and reuse](deployment-stages.md)

    ---

    The stage graph orders deployment checks and skips stages whose inputs and outputs still match.

-   [Kubernetes controller](kubernetes-controller.md)

    ---

    The controller reconciles each NarwhalFleet resource into router, witness, and engine workloads gated by measurement Jobs.

-   [Security model](security.md)

    ---

    Control tokens, attestation keys, engine API keys, media URL policies, and cluster policies protect fleet boundaries.

-   [Technical FAQ](faq.md)

    ---

    Answers on weight-resident role switching, KV interconnects, fleet homogeneity, router failover overhead, and disaggregation limits.

</div>
