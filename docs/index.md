---
description: Serve LLMs with adaptive disaggregated inference on a role-free fleet, and find the right guide for your setup.
type: guide
hide:
  - toc
---

# Narwhal

<div class="narwhal-hero">
  <img src="assets/social-card.png#only-light" alt="The dithered Narwhal logo beside the name Narwhal and the line &quot;Adaptive disaggregated inference on a role-free fleet&quot;">
  <img src="assets/social-card-dark.png#only-dark" alt="The dithered Narwhal logo beside the name Narwhal and the line &quot;Adaptive disaggregated inference on a role-free fleet&quot;">
</div>

Narwhal serves large language model (LLM) requests on separate prefill and decode engines. The router sends each request to a prefill engine to process the prompt, then to a decode engine that pulls the prompt's KV cache and generates the reply. When traffic shifts, engines switch roles without reloading model weights.

| Component | Description |
| --- | --- |
| Router | One router, or a pair for failover. Serves `/v1/completions` and `/v1/chat/completions`. |
| Engines | vLLM, SGLang, TensorRT-LLM, or llama.cpp servers. |

## Role changes without a reload

A fixed prefill/decode split fits only one traffic mix. When prompts or replies grow longer, the controller measures the workload and reassigns an engine to the other role. Model weights stay in memory, so the switch takes effect with no restart. In the diagram, one decode engine switches to prefill, shifting the split from 2:2 to 3:1.

<div class="narwhal-figure">
  <img src="assets/architectures/hotswap.svg" alt="A controller reads load telemetry and relabels one engine from decode to prefill while its weights stay loaded, which changes the split from 2:2 to 3:1.">
</div>

[Architecture](concepts/architecture.md) compares this design with aggregated serving, fixed splits, and restart-based resizing. [Role control](concepts/role-control.md) explains how the controller decides when to switch. [Technical FAQ](concepts/faq.md) covers KV fabrics, fleet constraints, and regimes where disaggregation does not help.

## One command to a running fleet

`narwhal deploy run` deploys a fleet to SSH hosts from a management workstation. It inspects hosts, starts and profiles engines, launches the router, and prints the router, Prometheus, and Grafana addresses. The recording ends with `narwhal fleet watch` showing engines switching roles under load.

<div class="narwhal-figure narwhal-figure--banner">
  <img src="assets/demo/narwhal-deploy.gif" alt="A terminal session in fast forward. pip installs Narwhal, then narwhal deploy run takes a fleet of eight engines on one SSH host through every stage from Discover to Serve and measure, and its summary shows the router, Prometheus and Grafana addresses. narwhal fleet watch then shows the controller switching three engines from prefill to decode under load.">
</div>

To run it on your own hosts, see the [SSH quick start](get-started/ssh-quick-start.md). On Kubernetes, the chart's controller deploys the fleet from one NarwhalFleet resource: see the [Kubernetes quick start](get-started/kubernetes-quick-start.md).

## Try it on one machine

After you [install Narwhal](get-started/index.md) on Linux, WSL2, or Apple silicon macOS, run this command to start four llama.cpp engines and a router, then shift load to trigger role changes:

```bash
narwhal dev demo
```

It runs on an NVIDIA GPU, an Apple silicon GPU, or the CPU alone. The [local quick start](get-started/local-quick-start.md) covers the rest.

## Documentation

<div class="grid cards" markdown>

-   [Get started](get-started/index.md)

    ---

    Install Narwhal and launch your first fleet on a workstation, SSH hosts, or Kubernetes.

-   [Deploy](deploy/index.md)

    ---

    Deploy a fleet on each target, rerun a deployment, and verify a release.

-   [Integrations](integrations/index.md)

    ---

    Configure vLLM, SGLang, TensorRT-LLM, llama.cpp, KV transports, OpenAI clients, gateways, monitoring, and model storage.

-   [Measure](measure/index.md)

    ---

    Profile engines, run preflight and calibration, and run a capacity trial.

-   [Observe](observe/index.md)

    ---

    Set up Prometheus and Grafana, and inspect live fleet views and dashboards.

-   [Operate](operate/index.md)

    ---

    Check fleet state, drain and restart engines, recover a router, and upgrade a fleet.

-   [Troubleshooting](troubleshooting/index.md)

    ---

    Diagnose a failed deployment stage, an ejected engine, an unready router, or a refused request.

-   [Concepts](concepts/index.md)

    ---

    Learn how role control, placement, admission, KV handoff, and router failover work.

-   [Reference](reference/index.md)

    ---

    Look up commands, configuration fields, HTTP routes, metrics, and generated files.

-   [Contribute](contribute/style-guide.md)

    ---

    Write and review Narwhal documentation.

</div>
