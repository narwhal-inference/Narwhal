<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/narwhal-inference/Narwhal/main/docs/assets/social-card-dark.png">
    <img src="https://raw.githubusercontent.com/narwhal-inference/Narwhal/main/docs/assets/social-card.png" alt="The dithered Narwhal logo beside the name Narwhal and the line &quot;Adaptive disaggregated inference on a role-free fleet&quot;" width="100%">
  </picture>
</p>

<p align="center">
  <a href="https://pypi.org/project/narwhal-inference/"><img src="https://img.shields.io/pypi/v/narwhal-inference" alt="Latest PyPI version"></a>
  <img src="https://img.shields.io/badge/license-Apache--2.0-blue" alt="Apache-2.0 license">
  <a href="https://scorecard.dev/viewer/?uri=github.com/narwhal-inference/Narwhal"><img src="https://api.scorecard.dev/projects/github.com/narwhal-inference/Narwhal/badge" alt="OpenSSF Scorecard"></a>
  <a href="https://docs.narwhal-inference.com/"><img src="https://img.shields.io/badge/Documentation-0f766e" alt="Documentation"></a>
</p>

## What is Narwhal?

Narwhal is a disaggregated inference framework for large language models. It works with vLLM, SGLang, TensorRT-LLM, and llama.cpp. Long prompts need more prefill capacity. Long replies need more decode capacity. As traffic shifts, Narwhal switches engines between prefill and decode without reloading model weights.

[Run the CPU demo](#try-it-out) · [Open in GitHub Codespaces](https://codespaces.new/narwhal-inference/Narwhal?quickstart=1) · [Compare Narwhal v0.1.0 with Dynamo Planner and Ray Serve LLM](#how-it-compares)

You can run Narwhal on a [single GPU](https://docs.narwhal-inference.com/deploy/local/) or [across multiple hosts](https://docs.narwhal-inference.com/deploy/).

<p align="center">
  <img src="https://raw.githubusercontent.com/narwhal-inference/Narwhal/main/docs/assets/demo/narwhal-dev-roles.gif" alt="Live view of narwhal dev demo running four llama.cpp engines (two prefill, two decode). Long replies shift one engine from prefill to decode. Long prompts then shift two engines to prefill, leaving three prefill and one decode engine after five role switches." width="100%">
</p>

## Try it out

Run it on Linux, WSL2, or an Apple silicon Mac with Python 3.11 or newer. You don't need a GPU:

```bash
python -m pip install narwhal-inference
narwhal dev demo
```

`demo` downloads the engine and a model under 1 billion parameters (0.3 GB on the CPU, 1.0 GB with CUDA 12). It starts four llama.cpp engines and a router, sends long replies for 30 seconds, then sends long prompts for 30 seconds. The live view shows engines switching roles as the workload shifts.

<p align="center">
  <a href="https://codespaces.new/narwhal-inference/Narwhal?quickstart=1"><img src="https://github.com/codespaces/badge.svg" alt="Open in GitHub Codespaces"></a>
</p>

To skip the install, open a codespace with Narwhal already installed and run the same command on the CPU.

Send a prompt, then shut the fleet down when you're done. `--delete` also removes `runs/dev` and its logs:

```bash
narwhal dev ask "What is the capital of France?"
narwhal deploy down --target local --delete
```

To run vLLM, SGLang, or TensorRT-LLM engines on one NVIDIA GPU instead, see [Installed templates](https://docs.narwhal-inference.com/reference/configuration/local/#installed-templates).

If you found Narwhal useful, [drop a star](https://github.com/narwhal-inference/Narwhal)!

## How it compares

The [evaluation](https://athrael.net/posts/evaluating-narwhal/) ran Narwhal v0.1.0, Dynamo Planner, and Ray Serve LLM on identical six-engine hardware under rapidly changing workloads.

<table width="100%">
  <thead>
    <tr>
      <th align="left" width="40%">Workload</th>
      <th align="left" width="20%">Narwhal</th>
      <th align="left" width="20%">Dynamo Planner</th>
      <th align="left" width="20%">Ray Serve LLM</th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <td>Chat and documents</td>
      <td><b>76.2%</b></td>
      <td>56.8%</td>
      <td>51.7%</td>
    </tr>
    <tr>
      <td>Mixed</td>
      <td><b>45.6%</b></td>
      <td>21.7%</td>
      <td>37.1%</td>
    </tr>
  </tbody>
  <tfoot>
    <tr>
      <td colspan="4">Share of offered requests that met the SLO, with prefix caching on: a first token within 2.1 s and at most 45 ms per output token.</td>
    </tr>
  </tfoot>
</table>

### Role control vs. aggregated serving across backends

Eight `Qwen/Qwen3.8-27B` bfloat16 engines (one GPU each, 32,768-token context) ran on one 8x NVIDIA B200 node. The benchmark runner compared role control (starting at 4/4), a fixed 4/4 split, and eight tuned aggregated engines. Each cell is the highest request rate (req/s) reaching 90% SLO attainment (2.1 s first token, 45 ms per output token):

| Backend | Configuration | Azure code | Azure conversation | BurstGPT | Mooncake conversation |
| --- | --- | --- | --- | --- | --- |
| vLLM v0.34.0 | Role control | **23.81** | **68.77** | **445.36** | **12.71** |
| vLLM v0.34.0 | Fixed split (4/4) | 14.27 | **68.77** | **445.36** | 10.38 |
| vLLM v0.34.0 | Aggregated | 6.82 | 56.15 | **445.36** | 10.38 |
| SGLang 1.0.0 | Role control | **17.48** | **56.15** | **296.91** | **12.71** |
| SGLang 1.0.0 | Fixed split (4/4) | 11.65 | **56.15** | **296.91** | 8.47 |
| SGLang 1.0.0 | Aggregated | 5.18 | 45.85 | **296.91** | 1.67 |
| TensorRT-LLM 1.4.0rc5 | Role control | **26.21** | 56.15 | **363.64** | **12.71** |
| TensorRT-LLM 1.4.0rc5 | Fixed split (4/4) | 14.27 | **68.77** | **363.64** | 10.38 |
| TensorRT-LLM 1.4.0rc5 | Aggregated | 6.34 | 56.15 | 296.91 | 8.47 |

Role control reached a higher rate than aggregated serving, beyond the multi-run spread, on three traces for vLLM and SGLang, and on two for TensorRT-LLM.

## What it does

<table width="100%" align="center">
  <thead>
    <tr>
      <th align="left" width="18%">Capability</th>
      <th align="left" width="52%">Behavior</th>
      <th align="left" width="30%">Guide</th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <td>Role hot-swap</td>
      <td>Reassigns prefill and decode roles across a GPU fleet, with NIXL key-value (KV) transfer between them</td>
      <td><a href="https://docs.narwhal-inference.com/concepts/"><img src="https://img.shields.io/badge/docs-Core%20concepts-0f766e" alt="Core concepts documentation"></a></td>
    </tr>
    <tr>
      <td>Serving</td>
      <td>Serves completion and chat requests, streamed or buffered, with latency-aware admission</td>
      <td><a href="https://docs.narwhal-inference.com/reference/#http-api"><img src="https://img.shields.io/badge/docs-HTTP%20API%20reference-0f766e" alt="HTTP API reference documentation"></a></td>
    </tr>
    <tr>
      <td>Fault tolerance</td>
      <td>Fails over to a warm-standby router, readmits engines using their live process generation, and adds or removes engines without a restart</td>
      <td><a href="https://docs.narwhal-inference.com/operate/"><img src="https://img.shields.io/badge/docs-Operating%20Narwhal-0f766e" alt="Operating Narwhal documentation"></a></td>
    </tr>
    <tr>
      <td>Measurement</td>
      <td>Profiles engines, runs ordered benchmark points, and saves evidence from each point</td>
      <td><a href="https://docs.narwhal-inference.com/measure/"><img src="https://img.shields.io/badge/docs-Measuring%20a%20fleet-0f766e" alt="Measuring a fleet documentation"></a></td>
    </tr>
    <tr>
      <td>Observability</td>
      <td>Exports router and engine metrics to Prometheus and a provisioned Grafana dashboard</td>
      <td><a href="https://docs.narwhal-inference.com/observe/monitoring/"><img src="https://img.shields.io/badge/docs-Setting%20up%20monitoring-0f766e" alt="Setting up monitoring documentation"></a></td>
    </tr>
    <tr>
      <td>Operator tooling</td>
      <td>Checks fleet files offline and collects private diagnostic bundles</td>
      <td><a href="https://docs.narwhal-inference.com/reference/#cli"><img src="https://img.shields.io/badge/docs-CLI%20reference-0f766e" alt="CLI reference documentation"></a></td>
    </tr>
    <tr>
      <td>Development mode</td>
      <td>Runs two to eight engines on one workstation under Linux, WSL2, or Apple silicon macOS, on a GPU or the CPU</td>
      <td><a href="https://docs.narwhal-inference.com/get-started/local-quick-start/"><img src="https://img.shields.io/badge/docs-Narwhal%20dev-0f766e" alt="Narwhal dev documentation"></a></td>
    </tr>
  </tbody>
</table>

## How engines change roles

The role controller scores the current role split alongside each neighboring split that differs by one engine, using measured engine profiles, offered demand, and resident work. It switches an engine only when the worst projected SLO ratio improves and every role, lifecycle, and resident-work guard passes. New requests use the updated split. Resident requests finish on their assigned engines.

<p align="center">
  <a href="https://docs.narwhal-inference.com/concepts/role-control/"><img src="https://img.shields.io/badge/docs-Role%20control%20and%20capacity%20floors-0f766e" alt="Role control and capacity floors documentation"></a>
</p>

![Role controller changing engine roles with weights resident.](https://raw.githubusercontent.com/narwhal-inference/Narwhal/main/docs/assets/architectures/hotswap.svg)

## Installing

Install on Linux or WSL2, or on an Apple silicon Mac for the local target, with Python 3.11 or newer:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install narwhal-inference
narwhal-serve --version
narwhal --help
```

The wheel installs `narwhal`, `narwhal-engine`, `narwhal-serve`, `narwhal-attest`, `narwhal-profile`, `narwhal-check`, and `narwhal-witness`. See [Get started](https://docs.narwhal-inference.com/get-started/#install-the-package) and the [CLI reference](https://docs.narwhal-inference.com/reference/#cli).

## Bringing up a fleet

On SSH hosts, `narwhal deploy init` generates a NarwhalFleet file for your hosts and model. Run `narwhal deploy run` from a management workstation to deploy to those hosts. On Kubernetes, the chart's controller reconciles a single NarwhalFleet resource across the cluster stages. [Get started](https://docs.narwhal-inference.com/get-started/) walks through both paths, and the [documentation site](https://docs.narwhal-inference.com/) covers everything else.

<p align="center">
  <img src="https://raw.githubusercontent.com/narwhal-inference/Narwhal/main/docs/assets/demo/narwhal-deploy.gif" alt="A fast-forward terminal recording. pip installs Narwhal, then narwhal deploy run deploys eight engines on one SSH host and prints the router, Prometheus, and Grafana addresses. narwhal fleet watch shows three engines switch from prefill to decode under load." width="100%">
</p>

## Contributing

<p align="center">
  <a href="https://github.com/narwhal-inference/Narwhal/discussions"><img src="https://img.shields.io/badge/community-Discussions-0f766e" alt="Discussions"></a>
  <a href="https://github.com/narwhal-inference/Narwhal/blob/main/CONTRIBUTING.md"><img src="https://img.shields.io/badge/community-Contributing-0f766e" alt="Contributing"></a>
  <a href="https://github.com/narwhal-inference/Narwhal/blob/main/CODE_OF_CONDUCT.md"><img src="https://img.shields.io/badge/community-Code%20of%20conduct-0f766e" alt="Code of conduct"></a>
  <a href="https://github.com/narwhal-inference/Narwhal/blob/main/SECURITY.md"><img src="https://img.shields.io/badge/community-Security%20policy-0f766e" alt="Security policy"></a>
</p>

## Sponsors

Sponsor Narwhal on [GitHub Sponsors](https://github.com/sponsors/athrael-soju) to fund GPU hours for fleet tests, backend compatibility testing across new engine releases, and reproducible multi-node evaluations. Organizations that sponsor at $100 a month or more get their logo in this section and on [narwhal-inference.com](https://narwhal-inference.com).

<p align="center">
  <a href="https://github.com/sponsors/athrael-soju"><img src="https://img.shields.io/badge/sponsor-GitHub%20Sponsors-0f766e" alt="Sponsor Narwhal on GitHub Sponsors"></a>
</p>
