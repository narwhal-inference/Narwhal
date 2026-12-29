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

Narwhal serves large language model (LLM) requests across separate prefill and decode engines. The router sends each prompt to a prefill engine. A decode engine then pulls the prompt's KV cache and generates the reply.

| Component | Description |
| --- | --- |
| Router | Single router, or a primary and standby pair for failover. Serves `/v1/completions` and `/v1/chat/completions`. |
| Engines | vLLM, SGLang, TensorRT-LLM, or llama.cpp model servers. |

## Role changes without a reload

A fixed prefill/decode split fits only one traffic mix. When prompts or replies grow longer, the role controller measures demand and reassigns an engine to the bottleneck role. Model weights stay in memory, so the engine switches roles without a restart. In the diagram, one decode engine switches to prefill and changes the split from 2:2 to 3:1.

<div class="narwhal-figure">
  <img src="assets/architectures/hotswap.svg" alt="A controller reads load telemetry and relabels one engine from decode to prefill while its weights stay loaded, which changes the split from 2:2 to 3:1.">
</div>

See [Architecture](concepts/architecture.md) to compare this design with aggregated serving, fixed splits, and restart-based resizing. See [Role control](concepts/role-control.md) for switching logic, and the [Technical FAQ](concepts/faq.md) for KV fabrics, fleet limits, and workloads where disaggregation does not help.

## One command to a running fleet

`narwhal deploy run` deploys a fleet to SSH hosts from a management workstation. It inspects hosts, starts and profiles engines, and starts the router and monitoring. When finished, it prints the router, Prometheus, and Grafana addresses. In the recording below, `narwhal fleet watch` then shows engines switching roles under load.

<div class="narwhal-figure narwhal-figure--banner">
  <img src="assets/demo/narwhal-deploy.gif" alt="A terminal session in fast forward. pip installs Narwhal, then narwhal deploy run takes a fleet of eight engines on one SSH host through every stage from Discover to Serve and measure, and its summary shows the router, Prometheus and Grafana addresses. narwhal fleet watch then shows the controller switching three engines from prefill to decode under load.">
</div>

To deploy on your own hosts, follow the [SSH quick start](get-started/ssh-quick-start.md). On Kubernetes, deploy a fleet from one NarwhalFleet resource with the [Kubernetes quick start](get-started/kubernetes-quick-start.md).

## Try it on one machine

[Install Narwhal](get-started/index.md) on Linux, WSL2, or Apple silicon macOS, then run the local demo:

```bash
narwhal dev demo
```

`demo` starts four llama.cpp engines and a router, then shifts traffic to trigger role changes. It runs on an NVIDIA GPU, Apple silicon GPU, or CPU. Follow the [local quick start](get-started/local-quick-start.md) to send prompts and clean up.

## Documentation

<div class="grid cards" markdown>

-   [Get started](get-started/index.md)

    ---

    Install Narwhal and start your first fleet on a workstation, SSH hosts, or Kubernetes.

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

    Configure Prometheus and Grafana, and inspect live fleet views and dashboards.

-   [Operate](operate/index.md)

    ---

    Inspect fleet state, drain and restart engines, recover a router, and upgrade a fleet.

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
