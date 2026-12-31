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

Narwhal is a disaggregated inference framework for large language models. It works with vLLM, SGLang, TensorRT-LLM, and llama.cpp. 

As traffic shifts, Narwhal switches engines between prefill and decode without reloading model weights.

[Run the CPU demo](#try-it-out) · [Open in GitHub Codespaces](https://codespaces.new/narwhal-inference/Narwhal?quickstart=1) · [Compare Narwhal with NVIDIA Dynamo on 8x B200](#how-it-compares)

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

The [8x NVIDIA B200 benchmark suite](https://github.com/narwhal-inference/Narwhal/blob/main/benchmarks/dynamo-b200/README.md) ([reproduction guide](https://docs.narwhal-inference.com/measure/comparing-with-dynamo/)) compares Narwhal `v0.67.0` and NVIDIA Dynamo `v1.8.0` on identical `vLLM` and `SGLang` container images. Every run starts from `0 MiB` across all eight GPUs and samples `1 Hz` DCGM hardware joule counters across `35B`, `235B`, and `671B` models:

| Regime & Workload (8x NVIDIA B200) | Narwhal | Dynamo Aggregated | Dynamo Static P/D | Dynamo + Live SLA Planner |
| --- | --- | --- | --- | --- |
| **`235B` `TP2 x 4` (`vLLM`) 45-Min Shifts** (`TTFT <= 2.5 s`, `TPOT <= 25 / 35 ms`) | **`89.41%` / `89.44%`** (`$3.35 / 1M`, `0.548 Wh/1k`, `23.2 ms` `p99` TPOT) | `84.91%` / `99.65%` (`$3.43 / 1M`, `0.640 Wh/1k`, `31.4 ms` `p99` TPOT) | `46.62%` / `53.23%` (`2.51x` fleet, `129.8 s` `p99` TTFT) | `13.02%` / `13.03%` (`511` `5xx`, `3.2` to `9.6 min` weight-reload resizes) |
| **`235B` `TP2 x 4` (`vLLM`) Real Coding Traces** (`144` sessions, `TTFT <= 2.5 s`, `TPOT <= 35 ms`) | **`90.12%` Host KV** (`261.0 tok/s/GPU`, **`$4.87 / 1M`**, `0.643 Wh/1k`, `89.05%` untiered) | `74.30%` (`1.16x` fleet, `$5.66 / 1M`, `0.872 Wh/1k`, `61.9 ms` `p99` TPOT) | `73.49%` (`1.19x` fleet, `$5.81 / 1M`, `12.8 s` `p99` TTFT) | `75.16%` (`1.17x` fleet, `$5.69 / 1M`, `12.3 s` `p99` TTFT) |
| **`35B` `TP1 x 8` (`vLLM`) `256K` Coding + Host KV** (`64` sessions, `TTFT <= 4.0 s`, `TPOT <= 25 ms`) | **`99.93%`** (`499.5 tok/s/GPU`, **`$2.54 / 1M`**, `0.264 Wh/1k`, `0` `kv_capacity` `429`s) | `99.85%` (`$2.53 / 1M`, `0.304 Wh/1k`, `10.8 ms` `p99` TPOT, sticky header) | `100.00%` (`$2.53 / 1M`, `0.229 Wh/1k`, sticky header) | Incompatible (`Qwen4` hybrid cache) |
| **`235B` `TP2 x 2..4` & `35B` `TP1 x 2..8` Elastic GPU-Hours** (`1,200 s` diurnal traces) | **`90.37%` SLO** on **`6.06` GPUs** (**`-24.3%` GPU-hrs**, **`$2.97 / 1M`**) on `235B`, **`-35.5%` GPU-hrs** on `35B` | Fixed 8-GPU pool (`$3.90 / 1M` on `235B`) | Fixed 8-GPU pool | Engine restarts (`191.6` to `574.9 s` per `TP2` resize) |
| **`235B` `TP2 x 4` (`SGLang`) Shifts & `1.4x` Overload** (`TTFT <= 2.5 s`, `TPOT <= 25 / 35 ms`) | **`69.98%` (`25 ms`) / `89.00%` (overload)** (`3.21 req/s` spike, **`0.11 s` MTTR**) | `43.36%` (`1.30x` fleet) / `64.51%` (`1.38x` fleet, `1.18 req/s` spike) | `36.76%` (`3.09x` fleet) / `50.46%` (`1.76x` fleet, `72.9 s` MTTR) | `49.06%` (`1.46x` fleet) / `64.34%` (`739` `5xx`, `34.45%` unassisted pin) |
| **`671B` `TP4 x 2` (`vLLM` `NVFP4`) Shifts, `1.4x` Spike & `SIGKILL`** (`TTFT <= 2.5 s`, `TPOT <= 35 ms`) | `95.65%` shifts (`0.786 Wh/1k`, **`9.8 ms` `16K` burst `p99` TPOT**), **`74.57%` (`0.07 s` MTTR)** overload, **`0` `5xx`** on `SIGKILL` | **`99.40%`** shifts (`0.914 Wh/1k`, `22.3 ms` burst `p99` TPOT), `32.44%` (`2.30x` fleet, **`0.00 req/s` spike**, `126.9 s` MTTR) | `94.00%` shifts (`7.22 s` `p99` TTFT), `22.27%` (`3.35x` fleet, `0.0%` rec.), **`239.7 GiB` pinned OOM (`403` `5xx`)** | Not applicable (`N = 2` engines on 1 node) |
| **`35B` `TP1 x 8` (`vLLM`) Interactive Shifts** (`TTFT <= 2.1 s`, `TPOT <= 12 ms`, 3-run median) | **`95.47%`** `[95.45` to `96.11%]` (`3,129 tok/s/GPU`, **`$0.41 / 1M`**, `11.5 ms` `p99` TPOT) | `55.18%` `[54.85` to `55.25%]` (`1.30x` fleet, `$0.52 / 1M`, `21.3 ms` `p99` TPOT) | `54.11%` fwd / `22.90%` rev (`2.02` to `5.10x` fleet, `49` to `107 s` `p99` TTFT) | Incompatible (`Qwen4` hybrid cache) |
| **`35B` `TP1 x 8` `1.4x` Spike, `P0`/`P2`, `SIGKILL` & Rollout** (`TTFT <= 2.1 s`, `TPOT <= 45 ms`) | **`19.99 req/s`** spike (`0.44 s` MTTR), **`5.92x` `P0` vs. `P2` goodput** (`0` `P0` preempted), `PeerRelease -> 6 MiB`, **`99.65%` `deploy roll`** | `8.54 req/s` spike, `11.34 s` MTTR (`0.0 tok/s/GPU` at `15 ms` TPOT) | `1.98 req/s` spike, `194.1 s` MTTR, `~165 GiB` pinned OOM on crash | Incompatible (`Qwen4` hybrid cache) |

Once active requests finish, Narwhal switches engine roles in **`<= 0.3 ms`** (`~7.4 s` reaction from a phase shift, `0 GiB` weight reload). TCO figures assume `$4.50 / GPU-hr`, `$0.10 / kWh`, and `PUE = 1.25`. On `256K` `35B` coding sessions without host-RAM tiering, sticky Dynamo reaches `99.4%` to `100%` attainment vs. `83.5%` to `96.7%` on non-sticky Narwhal. With `--kv-offloading-size 64` host-RAM KV tiering, non-sticky Narwhal reaches **`99.93%`** steady attainment (`$2.54 / 1M`) ([Track 7](https://github.com/narwhal-inference/Narwhal/blob/main/benchmarks/dynamo-b200/07-production-coding-trace-replay.md)).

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
