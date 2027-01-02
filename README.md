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
  <a href="https://discord.gg/FUATWZC4Px"><img src="https://img.shields.io/badge/Discord-0f766e" alt="Discord"></a>
</p>

## What is Narwhal?

Narwhal is a disaggregated inference framework for large language models. It works with vLLM, SGLang, TensorRT-LLM, and llama.cpp. 

As traffic shifts, Narwhal switches engines between prefill and decode without reloading model weights.

[Run the CPU demo](#try-it-out) · [Open in GitHub Codespaces](https://codespaces.new/narwhal-inference/Narwhal?quickstart=1) · [Compare Narwhal with NVIDIA Dynamo on NVIDIA DGX B200](#how-it-compares)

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

Using NVIDIA DGX B200, the [benchmark suite](https://github.com/narwhal-inference/Narwhal/blob/main/benchmarks/dynamo-b200/README.md) compares Narwhal and NVIDIA Dynamo on identical pinned container images:

<table width="100%">
  <thead>
    <tr>
      <th align="left" width="36%">Workload</th>
      <th align="left" width="16%">Narwhal</th>
      <th align="left" width="16%">Dynamo Aggregated</th>
      <th align="left" width="16%">Dynamo Disaggregated</th>
      <th align="left" width="16%">Dynamo + SLA Planner</th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <td>Qwen4-35B 45-minute shifts (TTFT &lt;= 2.1 s, TPOT &lt;= 12 ms)</td>
      <td><b>95.5%</b></td>
      <td>55.2%</td>
      <td>54.1%</td>
      <td>Incompatible</td>
    </tr>
    <tr>
      <td>Qwen3-235B real coding traces (TTFT &lt;= 2.5 s, TPOT &lt;= 35 ms)</td>
      <td><b>90.1%</b></td>
      <td>74.3%</td>
      <td>73.5%</td>
      <td>75.2%</td>
    </tr>
  </tbody>
  <tfoot>
    <tr>
      <td colspan="5">Share of offered requests that met both TTFT and TPOT targets on vLLM. Dynamo's SLA Planner does not support Qwen4's hybrid attention and Mamba cache.</td>
    </tr>
  </tfoot>
</table>

See the [interactive SLA cliff and TCO explorer](https://narwhal-inference.com/evals), all [benchmark reports](https://github.com/narwhal-inference/Narwhal/blob/main/benchmarks/README.md) (including SGLang, TensorRT-LLM, and 671B tracks), and the [reproduction guide](https://docs.narwhal-inference.com/measure/comparing-with-dynamo/).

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
      <td>Role hot-swap &amp; elasticity</td>
      <td>Reassigns prefill and decode roles across uniform or mixed-size GPU groups with NIXL or Mooncake KV transfer, and scales active engines elastically</td>
      <td><a href="https://docs.narwhal-inference.com/concepts/"><img src="https://img.shields.io/badge/docs-Core%20concepts-0f766e" alt="Core concepts documentation"></a></td>
    </tr>
    <tr>
      <td>Serving &amp; priority</td>
      <td>Routes across GPU and host-RAM prefix tiers with latency-aware admission, <code>P0</code> to <code>P2</code> priority queues, and low-priority decode preemption</td>
      <td><a href="https://docs.narwhal-inference.com/reference/#http-api"><img src="https://img.shields.io/badge/docs-HTTP%20API%20reference-0f766e" alt="HTTP API reference documentation"></a></td>
    </tr>
    <tr>
      <td>Fault tolerance &amp; rollouts</td>
      <td>Fails over to a standby router, rolls engine images and releases live with <code>narwhal deploy roll</code>, and adds or drains engines without a restart</td>
      <td><a href="https://docs.narwhal-inference.com/operate/"><img src="https://img.shields.io/badge/docs-Operating%20Narwhal-0f766e" alt="Operating Narwhal documentation"></a></td>
    </tr>
    <tr>
      <td>Measurement</td>
      <td>Profiles prefill, decode, and host-RAM KV curves, simulates elastic sizing with <code>narwhal what-if</code>, and records benchmark evidence</td>
      <td><a href="https://docs.narwhal-inference.com/measure/"><img src="https://img.shields.io/badge/docs-Measuring%20a%20fleet-0f766e" alt="Measuring a fleet documentation"></a></td>
    </tr>
    <tr>
      <td>Observability</td>
      <td>Streams live SLO views in <code>narwhal fleet watch</code> and <code>narwhal fleet console</code>, and exports metrics to Prometheus and Grafana</td>
      <td><a href="https://docs.narwhal-inference.com/observe/monitoring/"><img src="https://img.shields.io/badge/docs-Setting%20up%20monitoring-0f766e" alt="Setting up monitoring documentation"></a></td>
    </tr>
    <tr>
      <td>Operator tooling</td>
      <td>Guides setup with <code>narwhal deploy init</code>, validates manifests with source-caret diagnostics, repairs workspaces via <code>narwhal doctor --fix</code>, and installs shell completions</td>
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

The role controller scores the current split and each one-engine neighbor using measured profiles, offered demand, and resident work. It switches an engine only when the worst projected SLO ratio improves and every role, lifecycle, and resident-work guard passes. New requests use the updated split. Resident requests finish on their assigned engines.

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
  <a href="https://discord.gg/FUATWZC4Px"><img src="https://img.shields.io/badge/community-Discord-0f766e" alt="Discord"></a>
  <a href="https://github.com/narwhal-inference/Narwhal/blob/main/CONTRIBUTING.md"><img src="https://img.shields.io/badge/community-Contributing-0f766e" alt="Contributing"></a>
  <a href="https://github.com/narwhal-inference/Narwhal/blob/main/CODE_OF_CONDUCT.md"><img src="https://img.shields.io/badge/community-Code%20of%20conduct-0f766e" alt="Code of conduct"></a>
  <a href="https://github.com/narwhal-inference/Narwhal/blob/main/SECURITY.md"><img src="https://img.shields.io/badge/community-Security%20policy-0f766e" alt="Security policy"></a>
</p>

## Sponsors

Sponsor Narwhal on [GitHub Sponsors](https://github.com/sponsors/athrael-soju) to fund GPU hours for fleet tests, backend compatibility testing across new engine releases, and reproducible multi-node evaluations. Organizations that sponsor at $100 a month or more get their logo in this section and on [narwhal-inference.com](https://narwhal-inference.com).

<p align="center">
  <a href="https://github.com/sponsors/athrael-soju"><img src="https://img.shields.io/badge/sponsor-GitHub%20Sponsors-0f766e" alt="Sponsor Narwhal on GitHub Sponsors"></a>
</p>
