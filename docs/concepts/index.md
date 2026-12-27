---
description: Explore how Narwhal's router, engines, and deployment commands work, organized by request path and fleet lifecycle.
type: concept
---

# Concepts

Follow a completion request through the router, then follow an engine through its lifecycle. Each step links to its explanation below, and [Reference](../reference/index.md) lists exact settings, routes, fields, and metrics.

## One request and one engine

A completion request meets the mechanisms in this order:

| Step | Mechanism |
| --- | --- |
| Ingress counts the request against the in-flight limit and rejects it if the router is saturated. | Admission |
| The router records prompt length and requested output as demand, then admits or queues the request. | Role control, admission |
| The router tokenizes the prompt and counts cached leading prefix blocks on each engine. | Prefix residency |
| The scheduler estimates prefill latency on each engine and picks one. In `predictive` mode, the router refuses requests projected to miss TTFT or wait without a decode slot. | Placement, admission |
| The prefill engine builds the KV cache, the scheduler picks a decode engine, and the decode engine pulls the cache over the KV connector. | Placement, KV handoff |
| Failed legs count against their engine, and the router can retry on other engines. | Engine health, admission |

On fleets with an engine contract, each engine attests through its sidecar before receiving work. The role controller then shifts engines between prefill and decode while model weights stay loaded. Failed legs, missed liveness sweeps, and decode drift can hold, place on probation, or eject an engine until a readmission check returns it. Drains, joins, and leaves update fleet membership. One lease-holding router coordinates these mechanisms using latency estimates from deployment profiles.

## Serving

These pages explain the mechanisms that handle each request.

<div class="grid cards" markdown>

-   [Architecture](architecture.md)

    ---

    See which processes make up a fleet and trace a single request through the router.

-   [Role control](role-control.md)

    ---

    The role controller scores prefill/decode splits and switches engine roles to match demand.

-   [Placement](placement.md)

    ---

    The scheduler estimates per-engine latency and picks the best prefill and decode engines for each request.

-   [Prefix residency](prefix-residency.md)

    ---

    Prefix caches let the router route repeated prompts to engines that already hold their leading blocks.

-   [Admission and retries](admission.md)

    ---

    Admission checks cap in-flight work, refuse requests projected to miss the SLO, and govern retries after failures.

-   [KV handoff](kv-handoff.md)

    ---

    Prefill engines transfer each request's KV cache to decode engines using the fleet's KV connector.

-   [Engine health](engine-health.md)

    ---

    The router ejects, holds, verifies, and readmits failing or slow engines.

</div>

## Fleet and deployment

These pages cover fleet membership, router failover, and pre-serving deployment checks.

<div class="grid cards" markdown>

-   [Engine lifecycle and membership](engine-lifecycle.md)

    ---

    Engines drain, pass readmission checks, join, and leave a running fleet without stopping healthy peers.

-   [Router lease and failover](router-failover.md)

    ---

    A shared lease keeps one router in control and lets the standby take over after a failure.

-   [Engine attestation](attestation.md)

    ---

    Each engine's sidecar proves its running process, launch settings, and fleet contract.

-   [Profiles and cost models](profiles.md)

    ---

    Narwhal turns measured prefill and decode curves into latency estimates for routing and role decisions.

-   [Fabric qualification](fabric-qualification.md)

    ---

    Deployment checks verify that the KV transfer network can sustain the planned handoff rate.

-   [Deployment stages and reuse](deployment-stages.md)

    ---

    The stage graph orders each deployment and skips stages whose inputs and outputs haven't changed.

-   [Kubernetes controller](kubernetes-controller.md)

    ---

    The controller reconciles a NarwhalFleet resource into a running fleet using gate Jobs.

-   [Security model](security.md)

    ---

    Control tokens, engine keys, media URL validation, and cluster policies protect a fleet.

-   [Technical FAQ](faq.md)

    ---

    Answer common questions on role switching, KV fabrics, homogeneous fleets, router failover, and workloads where disaggregation adds little.

</div>
